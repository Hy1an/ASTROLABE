#!/usr/bin/env python3
"""记录对单条事件的反馈（只记录，不改排序）。

用法：
  feedback.py ev_20261112_023 noise   # 这条没用/说错了
  feedback.py ev_20261112_023 useful  # 这条有用

写入 /data/intel/state/feedback.jsonl。s4 只读它做展示，排序不受影响——
反馈改变排序等于用元数据操纵议程；等积累几十条、能看出结构性规律时，
改的应该是 TYPES/TYPE_W 规则本身（走人工审阅），而不是自动调权。
"""
import json
import os
import sys
from datetime import datetime, timezone

PATH = "/data/intel/state/feedback.jsonl"


def main():
    if len(sys.argv) != 3 or sys.argv[2] not in ("noise", "useful"):
        print(__doc__)
        sys.exit(2)
    eid, verdict = sys.argv[1], sys.argv[2]
    os.makedirs(os.path.dirname(PATH), exist_ok=True)
    with open(PATH, "a", encoding="utf-8") as f:
        f.write(json.dumps({"event_id": eid, "verdict": verdict,
                            "ts": datetime.now(timezone.utc).isoformat(timespec="seconds")}) + "\n")
    print("recorded", eid, verdict)


if __name__ == "__main__":
    main()
