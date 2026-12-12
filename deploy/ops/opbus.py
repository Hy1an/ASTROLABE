#!/usr/bin/env python3
"""opbus.py —— Hermes 运维请求执行总线（主机侧唯一执行体）。

为什么需要它
------------
Hermes 跑在 docker 沙箱里，**物理上碰不到主机**（只读挂载 reports/strategies/freeze，
唯一可写面是 farm/staging）。要把「中枢」做实，不能给沙箱 root shell，而是给它一个
**受控请求通道**：Hermes 往 request/ 里写 JSON → 本脚本校验+执行+写 result/。

同一条链路已经在 `farm_propose.py`（staging → queue）上跑了一个月，这里把它泛化到运维面。

协议
----
请求（`/srv/ft-dryrun/opbus/request/<id>.json`，Hermes 可写）：
    {"id": "h-20261120-2030-a1b2", "verb": "selfcheck",
     "args": {}, "reason": "用户问系统状态"}

结果（`/srv/ft-dryrun/opbus/result/<id>.json`，Hermes 只读）：
    {"id": ..., "verb": ..., "ok": true, "rc": 0,
     "started_at": ..., "finished_at": ..., "duration_ms": 812,
     "output": "…", "truncated": false}

拒绝（`/srv/ft-dryrun/opbus/rejected/<id>.json`）：带 why，同样 Hermes 可读。

安全
----
1. 只执行 `opverbs.VERBS` 里的固定 argv —— 无 shell 拼接、无字符串插值；
2. L1 动词一律拒绝；
3. WRITE 动词受速率限制（每小时 12 次、间隔 ≥30 秒），超限拒绝并告警；
4. 全部动作写 `opbus/audit.jsonl`；失败/拒绝走 `alert.py`；
5. 单实例（flock），输出截断到 8KB，超时按动词定义。

用法
----
    python3 opbus.py --once        # 扫一遍请求目录并退出（systemd 由 path unit 触发）
    python3 opbus.py --catalog     # 打印 Hermes 可用的动词清单
    python3 opbus.py --selftest    # 内置自检（不执行任何真实动作）
"""

import argparse
import fcntl
import json
import os
import re
import subprocess
import sys
import time
from datetime import datetime, timezone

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
ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}$")
MAX_REQ_BYTES = 16384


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
    """发告警。级别由 notify_policy 按 tag 决定，这里只在需要强制时传 level。"""
    if not os.path.isfile(ALERT):
        return
    cmd = [sys.executable, ALERT, tag, msg]
    if level:
        cmd += ["--level", level]
    try:
        subprocess.run(cmd, timeout=45,
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    except Exception:
        pass


def write_json(path, obj):
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(obj, f, ensure_ascii=False, indent=1)
    os.replace(tmp, path)
    try:
        os.chmod(path, 0o644)
    except OSError:
        pass


# 速率限制

def rate_check_and_consume(verb):
    """WRITE 动词限流。返回 (ok, why)。"""
    data = {}
    try:
        with open(RATE, encoding="utf-8") as f:
            data = json.load(f) or {}
    except Exception:
        data = {}
    now = time.time()
    hist = [t for t in (data.get("writes") or []) if now - t < 3600]
    last = data.get("last_write") or 0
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
    except OSError:
        pass
    return True, ""


# 执行

def run_request(req_path):
    name = os.path.basename(req_path)
    rid = name[:-5] if name.endswith(".json") else name
    if not ID_RE.match(rid):
        write_json(os.path.join(REJ, name), {"id": rid, "ok": False, "why": "非法 id"})
        os.replace(req_path, os.path.join(DONE, name))
        return

    if os.path.getsize(req_path) > MAX_REQ_BYTES:
        write_json(os.path.join(REJ, name), {"id": rid, "ok": False, "why": "请求过大"})
        os.replace(req_path, os.path.join(DONE, name))
        return

    try:
        with open(req_path, encoding="utf-8") as f:
            req = json.load(f)
        d, argv, reason, verb = opverbs.validate(req)
    except opverbs.ArgError as exc:
        write_json(os.path.join(REJ, name), {"id": rid, "ok": False, "why": str(exc),
                                             "at": now_iso()})
        audit("reject", id=rid, why=str(exc))
        if "L1" in str(exc):
            notify("opbus-l1", "Hermes 试图执行 L1 动作（%s）：%s" % (rid, exc))
        else:
            notify("opbus-reject", "Hermes 请求被拒（%s）：%s" % (rid, exc))
        os.replace(req_path, os.path.join(DONE, name))
        return
    except Exception as exc:  # noqa: BLE001
        write_json(os.path.join(REJ, name), {"id": rid, "ok": False,
                                             "why": "请求解析失败：%s" % exc, "at": now_iso()})
        audit("reject", id=rid, why="parse")
        os.replace(req_path, os.path.join(DONE, name))
        return

    # 留痕类动词永不限流：限流留痕 = 让动作没有记录，这是最坏的结果
    if d["risk"] == opverbs.WRITE and verb != "decide.log":
        ok, why = rate_check_and_consume(verb)
        if not ok:
            write_json(os.path.join(REJ, name), {"id": rid, "ok": False, "why": why,
                                                 "at": now_iso()})
            audit("ratelimit", id=rid, verb=verb, why=why)
            notify("opbus-ratelimit", "写入限流拒绝（%s / %s）：%s" % (rid, verb, why))
            os.replace(req_path, os.path.join(DONE, name))
            return

    started = now_iso()
    t0 = time.time()
    rc, out, timed_out = 1, "", False
    try:
        p = subprocess.run(argv, capture_output=True, timeout=d["timeout"])
        rc = p.returncode
        out = (p.stdout or b"").decode("utf-8", "replace")
        err = (p.stderr or b"").decode("utf-8", "replace")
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
        out = out[:MAX_OUTPUT] + "\n…（截断，共 %d 字节）" % len(out)

    res = {"id": rid, "verb": verb, "risk": d["risk"], "ok": rc == 0 and not timed_out,
           "rc": rc, "timed_out": timed_out, "argv": argv,
           "reason": reason, "started_at": started, "finished_at": now_iso(),
           "duration_ms": dur, "output": out, "truncated": truncated}
    write_json(os.path.join(RES, rid + ".json"), res)
    audit("exec", id=rid, verb=verb, risk=d["risk"], rc=rc, dur_ms=dur, reason=reason)

    if d["risk"] == opverbs.WRITE:
        # 成功不再打扰用户（QUIET-1）：进 opbus-ok(info) 只落盘，进晨报汇总；
        # 失败才升 high，进每小时合并。
        if res["ok"]:
            notify("opbus-ok", "Hermes 写操作 %s（%s）rc=0，耗时 %dms" % (verb, rid, dur))
        else:
            notify("opbus-reject", "Hermes 写操作失败 %s（%s）：rc=%s" % (verb, rid, rc))
    if not res["ok"] and d["risk"] != opverbs.WRITE:
        audit("exec-failed", id=rid, verb=verb, rc=rc)

    os.replace(req_path, os.path.join(DONE, name))


def once():
    ensure_dirs()
    n = 0
    for name in sorted(os.listdir(REQ)):
        if not name.endswith(".json"):
            continue
        p = os.path.join(REQ, name)
        try:
            run_request(p)
            n += 1
        except Exception as exc:  # noqa: BLE001
            audit("fatal", file=name, err=str(exc)[:200])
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
