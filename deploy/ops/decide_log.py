#!/usr/bin/env python3
"""decide_log.py —— 记录 Hermes 的自主决策（append-only，供晨报汇总与事后审计）。

为什么单独一个脚本：`reports/` 对 Hermes 是只读挂载，它没法自己写决策日志；
而「自主行动必须留痕」是让它扩权的**前提条件**。所以开一个受控写动词 `decide.log`。

用法：
    decide_log.py <action> <why> [--outcome=xxx]

写 `reports/hermes_decisions.jsonl`，一行一条。只追加、不修改、不删除。
"""
import json
import os
import sys
import time

OUT = "/srv/ft-dryrun/reports/hermes_decisions.jsonl"


def now_iso():
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


def main(argv):
    outcome = ""
    positional = []
    after_dash = False
    for a in argv:
        if not after_dash and a == "--":
            after_dash = True
            continue
        if not after_dash and a.startswith("--outcome="):
            outcome = a.split("=", 1)[1]
        else:
            positional.append(a)
    if len(positional) < 2:
        print("用法: decide_log.py <action> <why> [--outcome=xxx]", file=sys.stderr)
        return 2
    action = positional[0][:100]
    why = " ".join(positional[1:])[:400]
    if len(why.strip()) < 4:
        print("why 至少要写清楚（≥4 字）", file=sys.stderr)
        return 2
    rec = {"ts": now_iso(), "actor": "hermes", "action": action,
           "why": why, "outcome": outcome[:200]}
    line = json.dumps(rec, ensure_ascii=False)
    os.makedirs(os.path.dirname(OUT), exist_ok=True)
    with open(OUT, "a", encoding="utf-8") as f:
        f.write(line + "\n")
    try:
        os.chmod(OUT, 0o644)
    except OSError:
        pass
    print(line)
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
