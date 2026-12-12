#!/usr/bin/env python3
"""磁盘水位守卫 v8（2026-11-24 收敛到 ops/lib 共享层）：挂 ft-cycle 每小时。

/srv 使用率 >= 90% -> alert.py disk-high（level=high：并入整点合并汇总，不再单独刷屏）。
消息正文不含易变小数（旧版写 "%.1f%%"，水位每跳 0.1 就绕过 6h 去重）。
永远退出 0：告警投递由 alert.py 记账，不让 ft-cycle 因它标红。
"""
import os
import sys

from lib.common import SRV, send_alert

THRESH = 90.0

st = os.statvfs(SRV)
pct = round((1 - st.f_bavail / st.f_blocks) * 100, 1)
if pct >= THRESH:
    bucket = int(pct // 5) * 5  # 离散成 90/95/100 档，文字稳定，去重才有效
    send_alert("disk-high", "磁盘水位已达 %d%% 档（阈值 %d%%），请清理" % (bucket, int(THRESH)),
               level="high")
print("disk guard: %.1f%%" % pct)
sys.exit(0)
