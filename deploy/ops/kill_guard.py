#!/usr/bin/env python3
"""kill_guard.py —— 紧急刹车的条件闸门（Hermes 唯一被放权的高危动作）。

铁律：Hermes 不能凭「我觉得」刹车。它只能请求，**谓词由主机侧现算**，
四条硬谓词任一成立才执行；它传什么理由都不影响判定。

谓词（全部来自主机自算数据，不接受外部输入）：
  P1 引擎停摆      ：REST /show_config 的 state != running
  P2 自检有失败    ：selfcheck 的 fails 非空
  P3 止损失效      ：任一持仓 profit_ratio ≤ -0.10（3% 硬止损本该早就平掉，-10% 说明止损没生效）
  P4 行情断流持仓  ：最新 4H K 线 > 8 小时未更新 且 有持仓

触发后：ctl.sh kill → 写决策日志 → 发 critical 告警（user 一定会收到）→
       arm 6 小时 TTL，到期且 selfcheck 绿才自动 resume（`action_ttl` 的 guarded 回退）。

2026-11-24（P1 收敛）：路径常量与 REST 调用收敛到 ops/lib（common / ftapi）。
告警与决策留痕仍直接 subprocess 调用 alert.py / decide_log.py：它们需要 --force
和各自的超时，common.send_alert() 表达不了这两个参数。
"""
import argparse
import json
import os
import subprocess
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from lib.common import OPS, PY  # noqa: E402
from lib.ftapi import Client  # noqa: E402

R = "\033[0m" if sys.stdout.isatty() else ""

HARD_LOSS_RATIO = -0.10
STALE_HOURS = 8.0
TTL_SECONDS = 6 * 3600

_client = None


def api(path):
    """只读 REST；任何失败（含 .env 不可读）都返回 None，谓词按「无数据」处理。"""
    global _client
    try:
        if _client is None:
            _client = Client(timeout=10)
        return _client.get("/" + path)
    except Exception:
        return None


def selfcheck():
    try:
        out = subprocess.run([PY, os.path.join(OPS, "selfcheck.py")],
                             capture_output=True, text=True, timeout=120).stdout
        return json.loads(out)
    except Exception as exc:
        return {"ok": False, "fails": ["selfcheck 跑不了: %s" % exc], "detail": {}}


def predicates(state, sc):
    """返回 [(name, 成立?, 证据文本)]。全部数据来自主机侧现算。"""
    res = []
    cfg = api("show_config") or {}
    st = cfg.get("state")
    res.append(("P1_engine_down", st not in (None, "running"),
                "engine state=%r" % (st,)))

    fails = (sc or {}).get("fails") or []
    res.append(("P2_selfcheck_fail", bool(fails), "fails=%s" % (fails[:3],)))

    prof = api("profit") or {}
    wallet = float(prof.get("dry_run_wallet") or 0) or 100.0
    open_tr = [t for t in (api("status") or []) if isinstance(t, dict)]
    worst = min([float(t.get("profit_ratio") or 0) for t in open_tr], default=0.0)
    res.append(("P3_stop_failed", worst <= HARD_LOSS_RATIO,
                "持仓 %d 笔，最差 %.2f%%（阈值 %.0f%%）" % (len(open_tr), 100 * worst,
                                                         100 * HARD_LOSS_RATIO)))

    age = ((sc or {}).get("detail") or {}).get("candle_age_h")
    stale = isinstance(age, (int, float)) and age > STALE_HOURS and len(open_tr) > 0
    res.append(("P4_stale_with_position", stale,
                "candle_age_h=%s、持仓 %d 笔" % (age, len(open_tr))))
    return res


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--reason", required=True)
    ap.add_argument("--dry-run", action="store_true", help="只判谓词，不执行")
    a = ap.parse_args()

    sc = selfcheck()
    preds = predicates(None, sc)
    fired = [p for p in preds if p[1]]
    out = {
        "predicates": [{"name": n, "fired": bool(f), "evidence": e} for n, f, e in preds],
        "any_fired": bool(fired),
        "reason_from_caller": a.reason,
    }
    if not fired:
        out.update({"executed": False,
                    "why": "四条硬谓词都不成立，拒绝刹车（Hermes 不能凭主观判断停引擎）"})
        print(json.dumps(out, ensure_ascii=False))
        return 3
    if a.dry_run:
        out.update({"executed": False, "why": "dry-run 模式：谓词成立但不执行"})
        print(json.dumps(out, ensure_ascii=False))
        return 0

    # 执行刹车
    p = subprocess.run(["sh", os.path.join(OPS, "ctl.sh"), "kill", "hermes-kill-guard"],
                       capture_output=True, text=True, timeout=120)
    out.update({"executed": True, "rc": p.returncode,
                "stdout": (p.stdout or "")[:600], "stderr": (p.stderr or "")[:300],
                "fired": [f[0] for f in fired]})

    # 决策留痕
    try:
        subprocess.run([PY, os.path.join(OPS, "decide_log.py"), "add",
                        "--action", "ctl.kill",
                        "--why", "谓词成立: " + ", ".join(f[0] for f in fired),
                        "--outcome", (p.stdout or "")[:200] or "kill 返回 rc=%d" % p.returncode],
                       capture_output=True, text=True, timeout=30)
    except Exception:
        pass

    # critical 告警（人工一定会收到）
    try:
        subprocess.run([PY, os.path.join(OPS, "alert.py"), "kill-switch",
                        "Hermes 触发紧急刹车：%s；理由=%s"
                        % (", ".join(f[0] for f in fired), a.reason[:120]),
                        "--force"], capture_output=True, text=True, timeout=30)
    except Exception:
        pass

    # arm 6 小时 guarded 恢复
    try:
        import action_ttl
        action_ttl.arm("kill", ["sh", os.path.join(OPS, "ctl.sh"), "resume",
                                "ttl-expired-hermes-kill"],
                       why="hermes kill-guard 自动恢复（到期需 selfcheck 绿）",
                       ttl=TTL_SECONDS)
        out["ttl_armed_s"] = TTL_SECONDS
    except Exception as exc:
        out["ttl_error"] = str(exc)[:200]

    print(json.dumps(out, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())
