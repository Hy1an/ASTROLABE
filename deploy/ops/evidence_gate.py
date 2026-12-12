#!/usr/bin/env python3
"""evidence_gate.py —— AUTONOMY-7 证据闸门（只收紧、可过期、可回滚）。

Hermes 只可按具体证据把广度闸门从预注册值 3 收紧到 4/5：
- value 只能 3/4/5；1/2 和 6..8 一律拒绝（放宽=加敞口，属 L1）。
- value>3 必须给 evidence（≥12 字且含可核查来源），否则拒绝。
- 收紧后 arm TTL（默认 6h，2026-11-26 起由 policy/autonomy.json 的
  evidence_gate.tighten_ttl_hours 决定，现为 12h），自动回落到 3；恢复 3 时清除 TTL。
- 每次动作写 reports/evidence_gate.jsonl（Hermes 可用 report 动词读）。
- 成功后把本次收紧的依据合并进 reports/gate_state.json（只读聚合，2026-11-25 P4）；
  聚合失败只记一行 stderr，不影响退出码与闸门写入。
"""
import json
import os
import re
import subprocess
import sys
from datetime import datetime, timezone

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from lib import policy  # noqa: E402  阈值单一真源（TTL/最大收紧步长）

ROOT = "/srv/ft-dryrun"
OPS = os.path.join(ROOT, "ops")
PY = "/usr/bin/python3"
GATE = os.path.join(OPS, "breadth_gate.py")
TTL = os.path.join(OPS, "action_ttl.py")
AUDIT = os.path.join(ROOT, "reports", "evidence_gate.jsonl")
BASE, MAX = 3, 5
TTL_HOURS = int(policy.evidence_gate().get("tighten_ttl_hours") or 6)
EVIDENCE_HINT = re.compile(
    r"(reports/|selfcheck|intel|signal_ledger|alerts|candle|replica|"
    r"decide\.log|kill|halt|drawdown|dd=|failure|失败|停摆|陈旧|回撤)",
    re.I)

def iso():
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")

def audit(value, ok, detail=""):
    os.makedirs(os.path.dirname(AUDIT), exist_ok=True)
    rec = {"at": iso(), "actor": "hermes-opbus", "verb": "gate.set",
           "value": value, "ok": bool(ok), "detail": detail[:300]}
    with open(AUDIT, "a", encoding="utf-8") as fh:
        fh.write(json.dumps(rec, ensure_ascii=False) + "\n")

def run(argv, env=None):
    p = subprocess.run(argv, capture_output=True, text=True, timeout=60, env=env)
    return p.returncode == 0, (p.stdout + p.stderr)[:300]

def publish_gate_state(payload):
    """把「证据收紧」段合并进 reports/gate_state.json。

    写入口只有 breadth_gate.update_gate_state 一处，这里按需 import，
    任何异常都咽掉——聚合是加法，写不进去不能影响闸门的退出码。
    """
    try:
        sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
        from breadth_gate import update_gate_state
        update_gate_state("evidence", payload, source=AUDIT)
    except Exception as exc:  # noqa: BLE001
        print("gate_state evidence 段更新失败: %s" % exc, file=sys.stderr)


def main():
    args = sys.argv[1:]
    if args and args[0] == "--":
        args = args[1:]
    if len(args) != 3:
        print("用法: evidence_gate.py <value 3|4|5> <evidence> <reason>")
        return 2
    try:
        value = int(args[0])
    except ValueError:
        audit("bad", False, "value 非整数")
        return 2
    evidence, reason = args[1].strip(), args[2].strip()
    if not (BASE <= value <= MAX):
        audit(value, False, "value 超出 [3,5]（只许收紧，不许放宽）")
        print("拒绝：value 须在 [3,5]；放宽或关闭闸门属 L1，需人工")
        return 2
    if value > BASE:
        if len(evidence) < 12 or not EVIDENCE_HINT.search(evidence):
            audit(value, False, "evidence 不足或无具体来源")
            print("拒绝：收紧闸门需 >=12 字且含可核查来源（reports/selfcheck/intel/...）")
            return 2
    else:
        evidence = "baseline restore (pre-registered 3)"
    ok, detail = run([PY, GATE, "on" if value == BASE else "set",
                      *([] if value == BASE else [str(value)])])
    if not ok:
        audit(value, False, "breadth_gate 写入失败: " + detail)
        print("闸门写入失败: " + detail)
        return 1
    if value == BASE:
        run([PY, TTL, "--disarm", "gate.set"])
    else:
        env = dict(os.environ)
        env["TTL_WHY"] = "evidence=%s; reason=%s" % (evidence[:120], reason[:80])
        env["TTL_SECONDS"] = str(TTL_HOURS * 3600)
        ok2, d2 = run([PY, TTL, "--arm", "gate.set", PY, GATE, "on"], env=env)
        if not ok2:
            run([PY, GATE, "on"])
            audit(value, False, "TTL arm 失败，已回滚到 3: " + d2)
            print("TTL 装配失败，已回滚到 3")
            return 1
    audit(value, True, "reason=%s | evidence=%s" % (reason[:120], evidence[:160]))
    publish_gate_state({"min_breadth": value,
                        "ttl": (None if value == BASE else "%dh -> 3" % TTL_HOURS),
                        "evidence": evidence[:160], "reason": reason[:120], "at": iso()})
    print(json.dumps({"min_breadth": value,
                      "ttl": (None if value == BASE else "%dh -> 3" % TTL_HOURS),
                      "evidence": evidence[:160], "reason": reason[:120]},
                     ensure_ascii=False))
    return 0

if __name__ == "__main__":
    sys.exit(main())
