#!/usr/bin/env python3
"""action_ttl.py —— 自主动作的自动过期（放权的安全阀）。

原则
----
**给 Agent 的权力越大，越要让它的动作自己过期。**
Hermes 判断「引擎停摆」→ `ctl.pause`。如果它判断错了（或异常很快自愈），
系统就永远停在暂停态，用户第二天才发现。所以：

- `ctl.pause` → 自动 arm 一个 2 小时的自动恢复；
- 到期后如果没人（人或 Hermes）续期，自动 `ctl.sh resume` 并留痕 + 进 high 告警档；
- Hermes 若确认要长期暂停，必须重新 arm（再执行一次 pause），每次都会留痕。

存储：`/srv/ft-dryrun/opbus/ttl.json`
  {"armed": {"pause": {"expires_at": 1234.0, "revert": ["sh", ".../ctl.sh", "resume", "ttl-expired"],
                       "why": "...", "armed_at": "..."}}}

每次 save() 之后把 armed 段合并进 `reports/gate_state.json`（只读聚合，2026-11-25 P4），
让每日体检一次读齐；聚合失败只记一行 stderr，不影响 TTL 主流程。

调用点：`opbus.py --once` 每次运行先跑 `check_and_revert()`（幂等、便宜）。
"""

import contextlib
import json
import os
import subprocess
import sys
import time

try:
    import fcntl
except ImportError:  # Windows 单测环境降级
    fcntl = None

TTL_FILE = "/srv/ft-dryrun/opbus/ttl.json"
TTL_LOCK = "/srv/ft-dryrun/opbus/.ttl.lock"
AUDIT = "/srv/ft-dryrun/opbus/audit.jsonl"
ALERT = "/srv/ft-dryrun/ops/alert.py"

def _gate_ttl_seconds():
    try:
        sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
        from lib import policy as _policy
        hrs = int(_policy.evidence_gate().get("tighten_ttl_hours") or 12)
        return max(3600, hrs * 3600)
    except Exception:  # noqa: BLE001
        return 12 * 3600


DEFAULT_TTL = {
    "pause": 2 * 3600,      # 暂停入场：2 小时后自动恢复
    "gate.set": _gate_ttl_seconds(),  # 闸门阈值：与 autonomy.json tighten_ttl_hours 对齐（12 小时后回落）
}


def now():
    return time.time()


def iso(t=None):
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(t or now()))


def load():
    try:
        with open(TTL_FILE, encoding="utf-8") as f:
            return json.load(f) or {"armed": {}}
    except Exception:
        return {"armed": {}}


def save(d):
    os.makedirs(os.path.dirname(TTL_FILE), exist_ok=True)
    tmp = TTL_FILE + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(d, f, ensure_ascii=False, indent=1)
    os.replace(tmp, TTL_FILE)
    try:
        os.chmod(TTL_FILE, 0o644)
    except OSError:
        pass


def publish_gate_state(d=None):
    """把 ttl 段合并进 reports/gate_state.json（写入口单源：breadth_gate.update_gate_state）。

    聚合是加法：任何异常只记一行 stderr，不影响 TTL 写入与退出码。
    """
    try:
        sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
        from breadth_gate import update_gate_state
        armed = (d if isinstance(d, dict) else load()).get("armed") or {}
        update_gate_state("ttl", {"armed": armed, "armed_keys": sorted(armed)},
                          source=TTL_FILE, watch=TTL_FILE)
    except Exception as exc:  # noqa: BLE001
        print("gate_state ttl 段更新失败: %s" % exc, file=sys.stderr)


def audit(**kw):
    rec = {"ts": iso(), "event": "ttl"}
    rec.update(kw)
    try:
        with open(AUDIT, "a", encoding="utf-8") as f:
            f.write(json.dumps(rec, ensure_ascii=False) + "\n")
    except OSError:
        pass


def notify(tag, msg):
    try:
        subprocess.run([sys.executable, ALERT, tag, msg], timeout=45,
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    except Exception:
        pass


@contextlib.contextmanager
def _ttl_lock():
    if fcntl is None:
        yield
        return
    os.makedirs(os.path.dirname(TTL_LOCK), exist_ok=True)
    with open(TTL_LOCK, "w", encoding="utf-8") as fh:
        fcntl.flock(fh.fileno(), fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(fh.fileno(), fcntl.LOCK_UN)


def arm(key, revert_argv, why="", ttl=None):
    """给一个可逆动作装上过期自动回退（持锁防并发丢更新）。"""
    with _ttl_lock():
        t = now()
        d = load()
        d.setdefault("armed", {})[key] = {
            "armed_at": iso(t),
            "expires_at": t + (ttl or DEFAULT_TTL.get(key, 3600)),
            "revert": list(revert_argv),
            "why": (why or "")[:200],
        }
        save(d)
        audit(action="arm", key=key, ttl=ttl or DEFAULT_TTL.get(key, 3600), why=why[:120])
        publish_gate_state(d)
        return d["armed"][key]


def disarm(key, reason="manual"):
    with _ttl_lock():
        d = load()
        if key in (d.get("armed") or {}):
            d["armed"].pop(key, None)
            save(d)
            audit(action="disarm", key=key, reason=reason)
            publish_gate_state(d)
            return True
        return False


def check_and_revert(apply=True):
    """检查到期项并执行回退；回退失败时保留记录待下次重试。返回 [(key, ok, detail)]。"""
    with _ttl_lock():
        d = load()
        armed = d.get("armed") or {}
        t = now()
        done = []
        for key, item in list(armed.items()):
            if t < (item.get("expires_at") or 0):
                continue
            if not apply:
                done.append((key, None, "would revert"))
                continue
            argv = item.get("revert") or []
            ok, detail = False, ""
            if argv:
                try:
                    p = subprocess.run(argv, capture_output=True, timeout=120)
                    ok = p.returncode == 0
                    detail = ((p.stdout or b"") + (p.stderr or b"")).decode(
                        "utf-8", "replace")[:300]
                except Exception as exc:  # noqa: BLE001
                    detail = "回退异常：%s" % exc
            else:
                ok, detail = True, "无回退命令（仅记录）"
            if ok:
                armed.pop(key, None)
            else:
                item["last_error"] = detail[:200]
                item["retry_count"] = int(item.get("retry_count") or 0) + 1
            save(d)
            audit(action="revert", key=key, ok=ok, detail=detail, why=item.get("why"))
            notify("ttl-expired" if not ok else "heal-ok",
                   "自主动作到期自动回退 %s：%s（原依据：%s）"
                   % (key, "成功" if ok else "失败（保留待重试）：" + detail, (item.get("why") or "")[:80]))
            done.append((key, ok, detail))
        if apply and done:
            publish_gate_state(d)
        return done
    return done


def status():
    d = load()
    t = now()
    out = []
    for key, item in (d.get("armed") or {}).items():
        out.append({"key": key, "remaining_sec": int((item.get("expires_at") or 0) - t),
                    "why": item.get("why"), "armed_at": item.get("armed_at")})
    return out


def main():
    a = sys.argv[1:]
    if not a or a[0] == "--check":
        res = check_and_revert()
        print(json.dumps({"reverted": res}, ensure_ascii=False))
        return 0
    if a[0] == "--status":
        print(json.dumps(status(), ensure_ascii=False))
        return 0
    if a[0] == "--arm" and len(a) >= 3:
        key, revert = a[1], a[2:]
        why = os.environ.get("TTL_WHY", "")
        # TTL_SECONDS：调用方（如 evidence_gate.py）可覆盖默认时长；
        # 2026-11-26 起 evidence_gate 从 policy/autonomy.json 取（6h → 12h）
        ttl_env = os.environ.get("TTL_SECONDS")
        ttl = None
        if ttl_env:
            try:
                ttl = max(60, int(ttl_env))
            except ValueError:
                ttl = None
        print(json.dumps(arm(key, revert, why, ttl=ttl), ensure_ascii=False))
        return 0
    if a[0] == "--disarm" and len(a) >= 2:
        print("disarmed" if disarm(a[1]) else "not armed")
        return 0
    print(__doc__)
    return 2


if __name__ == "__main__":
    sys.exit(main())
