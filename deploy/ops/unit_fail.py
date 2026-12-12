#!/usr/bin/env python3
"""systemd OnFailure 的有内容告警（v7，2026-11-18）。

替代 v6 的 ft-alert@%i -> alert.sh %i：那条路径只把实例名当消息，
TG 上只有一行 "ft-cycle.service"，没有任何可行动信息。

现在 OnFailure 走这里：
  1. 读该单元的 Result / ExecMainStatus；
  2. 取 journalctl 最后几行（真正的报错往往在最后 1-3 行）；
  3. 以 level=high 交给 alert.py：high 会在整点 drain 里与其它 high 合并成一条汇总，
     不再为同一根因连发多条；
  4. 顺手把摘要写入 reports/unit_failures.jsonl，供晨报 brief_pack 引用。

用法：unit_fail.py <unit>        （systemd 传入 %i，例如 ft-daily.service）
退出码：alert.py 的退出码（0 已送达/已落盘，1 通道失败）
"""
import json
import os
import re
import subprocess
import sys
from datetime import datetime, timezone

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import alert  # noqa: E402

RECORD = os.path.join(alert.ROOT, "reports", "unit_failures.jsonl")
JOURNAL_LINES = 40
MSG_LIMIT = 300
# journalctl 里的噪音行（systemd 自身的启动/资源统计），它们不是失败原因
NOISE = re.compile(r"^(-- |Started |Stopped |Consumed |Deactivated |Triggering |Failed to start |"
                   r"[A-Z][a-z]{2} \d{2} \d{2}:\d{2}|systemd\[)")
# 真正有信息量的行：错误/退出码/失败/追踪
INFORMATIVE = re.compile(r"rc=|FAIL|fail|rror|Traceback|drift|BLOCKED|异常|失败|refus|denied|timeout")


def _run(cmd, timeout=15):
    try:
        p = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
        return (p.stdout or "").strip()
    except Exception:  # noqa: BLE001
        return ""


def unit_facts(unit):
    out = _run(["systemctl", "show", unit,
                "-p", "Result", "-p", "ExecMainStatus", "-p", "ActiveState",
                "-p", "ExecMainExitTimestamp"])
    facts = {}
    for line in out.splitlines():
        if "=" in line:
            k, v = line.split("=", 1)
            facts[k] = v
    return facts


def journal_tail(unit):
    raw = _run(["journalctl", "-u", unit, "-n", str(JOURNAL_LINES), "--no-pager", "-o", "cat"])
    lines = [ln.strip() for ln in raw.splitlines() if ln.strip()]
    if not lines:
        return ""
    picked, fallback = [], []
    for ln in reversed(lines):
        if NOISE.search(ln):
            continue
        if len(fallback) < 3:
            fallback.append(ln)
        if len(picked) < 3 and INFORMATIVE.search(ln):
            picked.append(ln)
        if len(picked) >= 3 and len(fallback) >= 3:
            break
    chosen = picked or fallback
    chosen.reverse()
    return " / ".join(ln[:160] for ln in chosen)


def main(argv=None):
    a = argv if argv is not None else sys.argv[1:]
    if not a:
        print("用法：unit_fail.py <unit>")
        return 2
    unit = a[0].strip()
    facts = unit_facts(unit)
    result = facts.get("Result") or "unknown"
    exit_code = facts.get("ExecMainStatus") or "?"
    tail = journal_tail(unit)
    if not tail:
        tail = "journalctl 无输出（%s）" % (facts.get("ActiveState") or "状态未知")
    msg = "%s 执行失败（result=%s, exit=%s）：%s" % (unit, result, exit_code, tail)
    msg = msg[:MSG_LIMIT]
    try:
        os.makedirs(os.path.dirname(RECORD), exist_ok=True)
        rec = {"at": datetime.now(timezone.utc).isoformat(), "unit": unit, "result": result,
               "exit": exit_code, "tail": tail[:500]}
        with open(RECORD, "a", encoding="utf-8") as f:
            f.write(json.dumps(rec, ensure_ascii=False) + "\n")
    except OSError:
        pass
    return alert.send("unit-fail", msg, level="high")


if __name__ == "__main__":
    sys.exit(main())
