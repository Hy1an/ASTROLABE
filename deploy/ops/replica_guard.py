#!/usr/bin/env python3
"""对账副本新鲜度自守 v8（P0-3，2026-11-24 收敛到 ops/lib 共享层）。

REP-3 之后 selfcheck 第 9 项对「陈旧」不再报故障，而 BACKUP 的 worker-nightly 是对账的
唯一触发源。若 BACKUP 全灭，对账会静默停更且无人告警，所以本脚本在 PRIMARY 本地看
/srv/incoming/audit_replica.json 的年龄，超过 30 小时就发一条告警，级别 high
（并入整点合并汇总；旧版正文写 "31 小时/32 小时"，每小时一条、实际 24 条/天）。
永远退出 0：告警由 alert.py 负责投递与记账，不让 ft-cycle 因它标红。
"""
import os
import sys
import time

from lib.common import INCOMING, is_single_node, send_alert

PATH = os.path.join(INCOMING, "audit_replica.json")
THRESH_H = 30


def alert(msg, level="high"):
    # 保留本地封装：告警失败也不改变退出码，落盘失败由下一轮再试
    if not send_alert("replica-stale", msg, level=level):
        print("replica guard: alert failed")


def main():
    if is_single_node() and not os.path.exists(PATH):
        print("replica guard: skipped (single-node mode)")
        return 0
    try:
        age_h = (time.time() - os.path.getmtime(PATH)) / 3600.0
    except OSError:
        alert("对账副本缺失：%s 不存在（BACKUP 侧审计从未回传）" % PATH)
        print("replica guard: missing -> alert sent")
        return 0
    if age_h > THRESH_H:
        alert("对账副本超过 %d 小时未更新（阈值 %dh）：BACKUP worker-nightly 可能未运行或对账失败"
              % (int(age_h // 24) * 24, THRESH_H))
        print("replica guard: stale %.1fh -> alert sent" % age_h)
    else:
        print("replica guard: fresh %.1fh" % age_h)
    return 0


if __name__ == "__main__":
    sys.exit(main())
