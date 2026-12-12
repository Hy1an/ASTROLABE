#!/usr/bin/env python3
"""opbus.py —— Hermes 运维请求执行总线（主机侧唯一执行体）。

安全边界：
  1. 对 request/ 使用 lstat + S_ISREG + O_RDONLY|O_NOFOLLOW|O_NONBLOCK + fstat 防 FIFO 死锁与 symlink 穿透；
  2. 只执行 opverbs.VERBS 固定 argv（validate() 无写盘副作用，先限流再执行）；
  3. L1 动词（L1Error / policy）一律拒绝；WRITE 动词按 d.get("rate", True) 限流（rate.json 损坏 Fail-Closed）；
  4. 去重 id + 带时间戳 done/ 归档，防止重放覆盖历史取证；
  5. once() 在持锁期间有限次排空队列并隔离连续异常文件，防止热点死循环。
"""

import argparse
import json
import os
import re
import signal
import stat
import subprocess
import sys
import threading
import time
from datetime import datetime, timezone

try:
    import fcntl
except ImportError:  # Windows 单测环境降级
    fcntl = None

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import opverbs  # noqa: E402

ROOT = "/srv/ft-dryrun/opbus"
REQ = os.path.join(ROOT, "request")
RES = os.path.join(ROOT, "result")
REJ = os.path.join(ROOT, "rejected")
DONE = os.path.join(ROOT, "done")
AUDIT = os.path.join(ROOT, "audit.jsonl")
LOCK = os.path.join(ROOT, ".lock")
RATE = os.path.join(ROOT, "rate.json")
ALERT = "/srv/ft-dryrun/ops/alert.py"

MAX_OUTPUT = 8192
MAX_PIPE_BYTES = 131072
ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}$")
MAX_REQ_BYTES = 16384


def _read_bounded_stream(stream, limit, sink):
    chunks = []
    total = 0
    overflow = False
    try:
        while True:
            buf = stream.read(4096)
            if not buf:
                break
            total += len(buf)
            if not overflow:
                remain = limit - sum(len(c) for c in chunks)
                if remain > 0:
                    chunks.append(buf[:remain])
                if total > limit:
                    overflow = True
    finally:
        try:
            stream.close()
        except OSError:
            pass
    sink.append((b"".join(chunks), total, overflow))


def _run_bounded(argv, timeout, max_bytes=MAX_PIPE_BYTES):
    """分块受限读取子进程 stdout/stderr；POSIX 下独立进程组以便超时一并清杀后代进程。"""
    kw = {"stdout": subprocess.PIPE, "stderr": subprocess.PIPE}
    if os.name == "posix":
        kw["start_new_session"] = True
    proc = subprocess.Popen(argv, **kw)
    out_box, err_box = [], []
    t_out = threading.Thread(target=_read_bounded_stream, args=(proc.stdout, max_bytes, out_box), daemon=True)
    t_err = threading.Thread(target=_read_bounded_stream, args=(proc.stderr, max_bytes, err_box), daemon=True)
    t_out.start()
    t_err.start()
    try:
        rc = proc.wait(timeout=timeout)
    except subprocess.TimeoutExpired:
        try:
            if os.name == "posix":
                os.killpg(proc.pid, signal.SIGKILL)
            else:
                proc.kill()
        except OSError:
            proc.kill()
        proc.wait()
        t_out.join(timeout=1)
        t_err.join(timeout=1)
        raise
    t_out.join(timeout=2)
    t_err.join(timeout=2)
    raw_out, _, _ = out_box[0] if out_box else (b"", 0, False)
    raw_err, _, _ = err_box[0] if err_box else (b"", 0, False)
    return rc, raw_out, raw_err


def now_iso():
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def ensure_dirs():
    for d in (ROOT, REQ, RES, REJ, DONE):
        os.makedirs(d, exist_ok=True)
        try:
            os.chmod(d, 0o775)
        except OSError:
            pass


def audit(event, **kw):
    rec = {"ts": now_iso(), "event": event}
    rec.update(kw)
    try:
        with open(AUDIT, "a", encoding="utf-8") as f:
            f.write(json.dumps(rec, ensure_ascii=False) + "\n")
    except OSError:
        pass


def notify(tag, msg, level=None):
    """发告警（非关键场景不长阻塞主循环，短超时失败静默）。"""
    if not os.path.isfile(ALERT):
        return
    cmd = [sys.executable, ALERT, tag, msg]
    if level:
        cmd += ["--level", level]
    try:
        subprocess.run(cmd, timeout=15,
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    except Exception:
        pass


def write_json(path, obj):
    tmp = "%s.tmp.%d" % (path, os.getpid())
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(obj, f, ensure_ascii=False, indent=1)
    os.replace(tmp, path)
    try:
        os.chmod(path, 0o644)
    except OSError:
        pass


def _archive_done(req_path, name):
    stem = name[:-5] if name.endswith(".json") else name
    stamp = int(time.time() * 1000)
    dst = os.path.join(DONE, "%s.%d.json" % (stem, stamp))
    os.replace(req_path, dst)


def _read_regular_request(req_path):
    """安全读取请求常规文件（防 FIFO 死锁、symlink 逃逸、超大载荷）。"""
    st = os.lstat(req_path)
    if not stat.S_ISREG(st.st_mode):
        raise ValueError("非常规文件（禁止 symlink / FIFO / 设备文件）")
    if st.st_size > MAX_REQ_BYTES:
        raise ValueError("请求过大（%d > %d 字节）" % (st.st_size, MAX_REQ_BYTES))
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    fd = os.open(req_path, flags)
    try:
        fst = os.fstat(fd)
        if not stat.S_ISREG(fst.st_mode):
            raise ValueError("打开后检测到非常规文件")
        with os.fdopen(fd, "rb") as f:
            fd = -1
            raw = f.read(MAX_REQ_BYTES + 1)
    finally:
        if fd >= 0:
            os.close(fd)
    if len(raw) > MAX_REQ_BYTES:
        raise ValueError("请求读取超限（> %d 字节）" % MAX_REQ_BYTES)
    return raw.decode("utf-8")


# 速率限制

def rate_check_and_consume(verb):
    """WRITE 动词限流。rate.json 损坏时 Fail-Closed。返回 (ok, why)。"""
    if opverbs.RATE_MAX_PER_HOUR <= 0:
        return False, "写操作配额为 0（已禁用写动作）"
    data = {}
    if os.path.exists(RATE):
        try:
            with open(RATE, encoding="utf-8") as f:
                data = json.load(f)
            if not isinstance(data, dict):
                raise ValueError("rate.json root not dict")
        except Exception as exc:  # noqa: BLE001
            return False, "限流台账损坏（Fail-Closed）：%s" % exc
    now = time.time()
    raw_writes = data.get("writes")
    if raw_writes is not None and not isinstance(raw_writes, list):
        return False, "限流台账 writes 非列表（Fail-Closed）"
    raw_last = data.get("last_write", 0)
    if isinstance(raw_last, bool) or not isinstance(raw_last, (int, float)):
        return False, "限流台账 last_write 非数值（Fail-Closed）"
    hist = [t for t in (raw_writes or []) if not isinstance(t, bool) and isinstance(t, (int, float)) and now - t < 3600]
    last = float(raw_last or 0)
    if len(hist) >= opverbs.RATE_MAX_PER_HOUR:
        return False, "每小时写操作已达上限 %d 次" % opverbs.RATE_MAX_PER_HOUR
    if last and now - last < opverbs.RATE_MIN_GAP_SEC:
        return False, "写操作间隔需 ≥%d 秒（上次 %.0f 秒前）" % (
            opverbs.RATE_MIN_GAP_SEC, now - last)
    hist.append(now)
    data["writes"] = hist
    data["last_write"] = now
    try:
        write_json(RATE, data)
    except OSError as exc:
        return False, "限流台账写入失败（Fail-Closed）：%s" % exc
    return True, ""


# 执行

def _execute_validated(rid, d, argv, reason, verb, on_start=None):
    """已校验动词的受限执行、审计与告警共享通道（文件队列与 MCP 共用）。"""
    if d["risk"] == opverbs.WRITE and d.get("rate", True):
        ok, why = rate_check_and_consume(verb)
        if not ok:
            audit("ratelimit", id=rid, verb=verb, why=why)
            notify("opbus-ratelimit", "写入限流拒绝（%s / %s）：%s" % (rid, verb, why))
            return {"id": rid, "verb": verb, "risk": d["risk"], "ok": False, "ratelimited": True, "why": why}

    started = now_iso()
    if callable(on_start):
        on_start(rid, verb, d, reason, started)

    t0 = time.time()
    rc, out, timed_out = 1, "", False
    try:
        rc, raw_out, raw_err = _run_bounded(argv, timeout=d["timeout"])
        out = raw_out.decode("utf-8", "replace")
        err = raw_err.decode("utf-8", "replace")
        if err.strip():
            out += ("\n--- stderr ---\n" + err)
    except subprocess.TimeoutExpired:
        timed_out = True
        out = "超时（>%ss）已终止" % d["timeout"]
    except Exception as exc:  # noqa: BLE001
        out = "执行异常：%s" % exc

    dur = int((time.time() - t0) * 1000)
    truncated = len(out) > MAX_OUTPUT
    if truncated:
        out = out[:MAX_OUTPUT] + "\n…（截断，共 %d 字符 / %d 字节）" % (
            len(out), len(out.encode("utf-8", "replace")))

    res = {
        "id": rid, "verb": verb, "risk": d["risk"],
        "ok": rc == 0 and not timed_out,
        "rc": rc, "timed_out": timed_out, "argv": argv,
        "reason": reason, "started_at": started, "finished_at": now_iso(),
        "duration_ms": dur, "output": out, "truncated": truncated,
    }
    audit("exec", id=rid, verb=verb, risk=d["risk"], rc=rc, dur_ms=dur, reason=reason)

    if d["risk"] == opverbs.WRITE:
        if res["ok"]:
            notify("opbus-ok", "Hermes 写操作 %s（%s）rc=0，耗时 %dms" % (verb, rid, dur))
        else:
            notify("opbus-reject", "Hermes 写操作失败 %s（%s）：rc=%s" % (verb, rid, rc))
    if not res["ok"] and d["risk"] != opverbs.WRITE:
        audit("exec-failed", id=rid, verb=verb, rc=rc)
    return res


def execute_verb(req, rid=None):
    """直接校验并在锁内执行单条 opverbs 请求（供本地 MCP Server 直接调用，不经过临时目录）。"""
    call_id = rid or ("mcp-%d-%d" % (int(time.time() * 1000), os.getpid()))
    ensure_dirs()

    def _run():
        try:
            d, argv, reason, verb = opverbs.validate(req)
        except opverbs.L1Error as exc:
            audit("reject", id=call_id, why=str(exc))
            notify("opbus-l1", "Hermes 试图执行 L1 动作（%s）：%s" % (call_id, exc))
            return {"id": call_id, "ok": False, "rejected": True, "l1": True, "why": str(exc)}
        except opverbs.ArgError as exc:
            audit("reject", id=call_id, why=str(exc))
            notify("opbus-reject", "Hermes 请求被拒（%s）：%s" % (call_id, exc))
            return {"id": call_id, "ok": False, "rejected": True, "l1": False, "why": str(exc)}
        except Exception as exc:  # noqa: BLE001
            audit("reject", id=call_id, why="parse")
            return {"id": call_id, "ok": False, "rejected": True, "l1": False, "why": "请求解析失败：%s" % exc}
        return _execute_validated(call_id, d, argv, reason, verb)

    if fcntl is None:
        return _run()
    with open(LOCK, "w", encoding="utf-8") as lk:
        fcntl.flock(lk, fcntl.LOCK_EX)
        try:
            return _run()
        finally:
            fcntl.flock(lk, fcntl.LOCK_UN)


def run_request(req_path):
    name = os.path.basename(req_path)
    rid = name[:-5] if name.endswith(".json") else name
    if not ID_RE.match(rid):
        write_json(os.path.join(REJ, "%s.%d.json" % (re.sub(r"[^A-Za-z0-9_.-]", "_", rid)[:40] or "bad", int(time.time() * 1000))),
                   {"id": rid, "ok": False, "why": "非法 id", "at": now_iso()})
        try:
            _archive_done(req_path, name)
        except OSError:
            pass
        return

    res_p = os.path.join(RES, rid + ".json")
    rej_p = os.path.join(REJ, name)
    if os.path.exists(res_p) or os.path.exists(rej_p):
        why = "重复请求 id=%s（禁止覆盖历史取证）" % rid
        write_json(os.path.join(REJ, "%s.dup.%d.json" % (rid, int(time.time() * 1000))),
                   {"id": rid, "ok": False, "why": why, "at": now_iso()})
        audit("reject", id=rid, why="duplicate_id")
        try:
            _archive_done(req_path, name)
        except OSError:
            pass
        return

    try:
        raw_text = _read_regular_request(req_path)
    except Exception as exc:  # noqa: BLE001
        why = "非常规或非法请求文件：%s" % exc
        write_json(rej_p, {"id": rid, "ok": False, "why": why, "at": now_iso()})
        audit("reject", id=rid, why="unsafe_file")
        notify("opbus-reject", "Hermes 投递异常请求文件（%s）：%s" % (rid, exc))
        try:
            os.unlink(req_path)
        except OSError:
            pass
        return

    try:
        req = json.loads(raw_text)
        d, argv, reason, verb = opverbs.validate(req)
    except opverbs.ArgError as exc:
        write_json(rej_p, {"id": rid, "ok": False, "why": str(exc), "at": now_iso()})
        audit("reject", id=rid, why=str(exc))
        if isinstance(exc, opverbs.L1Error):
            notify("opbus-l1", "Hermes 试图执行 L1 动作（%s）：%s" % (rid, exc))
        else:
            notify("opbus-reject", "Hermes 请求被拒（%s）：%s" % (rid, exc))
        _archive_done(req_path, name)
        return
    except Exception as exc:  # noqa: BLE001
        write_json(rej_p, {"id": rid, "ok": False,
                           "why": "请求解析失败：%s" % exc, "at": now_iso()})
        audit("reject", id=rid, why="parse")
        _archive_done(req_path, name)
        return

    def _on_start(call_id, vname, vdef, vreason, started_at):
        # 执行前先持久化占坑记录，防止副作用已发生但写 result 失败导致重放再次执行
        write_json(res_p, {
            "id": call_id, "verb": vname, "risk": vdef["risk"], "status": "inflight",
            "ok": False, "started_at": started_at, "reason": vreason,
        })

    res = _execute_validated(rid, d, argv, reason, verb, on_start=_on_start)
    if res.get("ratelimited"):
        write_json(rej_p, {"id": rid, "ok": False, "why": res["why"], "at": now_iso()})
        _archive_done(req_path, name)
        return

    write_json(res_p, res)
    _archive_done(req_path, name)


def once(max_rounds=10, max_items=100):
    """持锁期间有限次排空 request/；对致命异常文件隔离计数，避免无限重扫。"""
    ensure_dirs()
    n = 0
    seen_fatal = set()
    for _ in range(max_rounds):
        batch = [x for x in sorted(os.listdir(REQ)) if x.endswith(".json") and x not in seen_fatal]
        if not batch or n >= max_items:
            break
        for name in batch:
            if n >= max_items:
                break
            p = os.path.join(REQ, name)
            try:
                run_request(p)
                n += 1
                if os.path.lexists(p):
                    seen_fatal.add(name)
            except Exception as exc:  # noqa: BLE001
                seen_fatal.add(name)
                audit("fatal", file=name, err=str(exc)[:200])
                try:
                    _archive_done(p, name)
                except OSError:
                    pass
    return n


def selftest():
    """不执行真实动作，只验证校验层。"""
    cases = [
        ({"verb": "selfcheck", "args": {}}, True),
        ({"verb": "report", "args": {"name": "p5"}}, True),
        ({"verb": "report", "args": {"name": "../../etc/passwd"}}, False),
        ({"verb": "logs", "args": {"name": "cycle", "lines": 10}}, True),
        ({"verb": "logs", "args": {"name": "cycle", "lines": 9999}}, False),
        ({"verb": "ctl.kill", "args": {}}, False),
        ({"verb": "ctl.kill", "args": {"reason": "紧急刹车条件校验"}}, True),
        ({"verb": "change.param", "args": {}}, False),
        ({"verb": "rm -rf /", "args": {}}, False),
        ({"verb": "ctl.pause", "args": {"reason": "用户要求暂停入场"}}, True),
        ({"verb": "ctl.pause", "args": {}}, False),
        ({"verb": "ctl.pause", "args": {"reason": "短"}}, False),
        ({"verb": "gate.set", "args": {"value": 99, "reason": "测试"}}, False),
        ({"verb": "gate.set", "args": {"value": 3, "reason": "恢复预注册阈值"}}, True),
        ({"verb": "logs", "args": {"name": "$(id)"}}, False),
    ]
    bad = 0
    for req, want_ok in cases:
        try:
            opverbs.validate(req)
            got = True
        except opverbs.ArgError:
            got = False
        ok = got == want_ok
        bad += 0 if ok else 1
        print("  %-4s %-52s 期望=%s 实际=%s" % ("OK" if ok else "FAIL",
                                                json.dumps(req, ensure_ascii=False)[:50],
                                                want_ok, got))
    print("\n自检：%d 例，失败 %d" % (len(cases), bad))
    return 0 if bad == 0 else 1


def main():
    ap = argparse.ArgumentParser(description="Hermes 运维请求执行总线")
    ap.add_argument("--once", action="store_true", help="扫一遍请求目录后退出")
    ap.add_argument("--catalog", action="store_true", help="打印动词清单")
    ap.add_argument("--selftest", action="store_true", help="校验层自检")
    a = ap.parse_args()

    if a.catalog:
        print(opverbs.catalog_text())
        return 0
    if a.selftest:
        return selftest()

    ensure_dirs()
    if fcntl is None:
        n = once()
    else:
        with open(LOCK, "w") as lk:
            try:
                fcntl.flock(lk, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                return 0  # 已有实例在跑
            n = once()
    if n:
        print("processed %d request(s)" % n)
    return 0


if __name__ == "__main__":
    sys.exit(main())
