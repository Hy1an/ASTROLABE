#!/usr/bin/env python3
"""notify_policy.py —— 告警分级策略（唯一事实源）。

目标（用户 2026-11-20 要求）：**没有重大问题不要通知**。
把「什么值得立刻打扰用户」写成一张表，而不是散落在一堆 `--level` 参数里。

三档
----
- CRITICAL：立刻推 TG。只有「需要人马上动手/正在亏钱/防线失效」才配进这一档。
- HIGH：进每小时的 drain 汇总（一条合并消息），不进夜间打扰。
- INFO：只落盘 + 审计，不推送。日常成功事件一律进这档。

未登记的 tag 按「保守默认」：级别 critical→CRITICAL，high→HIGH，info→INFO。
显式传 `--level` 仍然覆盖策略（人工/脚本强制优先）。
"""

CRITICAL = "critical"
HIGH = "high"
INFO = "info"

# tag -> 档位
POLICY = {
# CRITICAL：必须立刻知道
    "kill-switch": CRITICAL,        # 紧急刹车已触发（强平+停机）
    "freeze-drift": CRITICAL,       # 冻结文件被改（策略/配置被动了）
    "engine-down": CRITICAL,        # 引擎不在 running
    "replica-mismatch": CRITICAL,   # 独立复算与主账不一致（可能是我们自己算错了）
    "loss-halt": CRITICAL,          # 硬熔断触发
    "backup-failed-2x": CRITICAL,   # 连续两次备份失败（3-2-1 失效）
    "disk-critical": CRITICAL,      # 磁盘 >= 90%
    "p5-broken": CRITICAL,          # P5 判据计算失败（进度不可信）
    "opbus-l1": CRITICAL,           # Hermes 试图执行 L1 动作
    "digest": CRITICAL,             # 每日晨报（用户明确要的那一条）
    "opbus-escalate": CRITICAL,     # Hermes 主动升级：它处理不了

# HIGH：每小时合并一条
    "unit-fail": HIGH,
    "ft-daily": HIGH,
    "ft-backup": HIGH,
    "ft-cycle": HIGH,
    "ft-tests": HIGH,
    "disk-high": HIGH,
    "replica-stale": HIGH,
    "autoapply-reject": HIGH,
    "autoapply-applied": HIGH,
    "p5-milestone": HIGH,
    "intel-degraded": HIGH,
    "opbus-reject": HIGH,
    "opbus-ratelimit": HIGH,
    "heal-failed": HIGH,
    "agent": HIGH,
    "selfcheck-warn": HIGH,

# INFO：只落盘
    "opbus-write": INFO,
    "opbus-ok": INFO,
    "heal-ok": INFO,
    "heartbeat": INFO,
    "farm-done": INFO,
    "farm-propose": INFO,
    "selftest": INFO,
    "weekly": INFO,
}


def level_for(tag, default_level=None):
    """返回该 tag 应使用的级别。

    - 策略表命中 → 用表里的；
    - 未命中 → 用调用方给的 default_level（通常来自 --level 或默认 critical）；
    - 都没有 → critical（宁可多响一次，也不吞掉真事故）。
    """
    t = (tag or "").strip()
    if t in POLICY:
        return POLICY[t]
    # 前缀匹配：如 ft-daily.service / opbus-write:xxx
    for key in sorted(POLICY, key=len, reverse=True):
        if t.startswith(key):
            return POLICY[key]
    return (default_level or CRITICAL)


def describe():
    """给运维/Agent 看的一览。"""
    order = {CRITICAL: 0, HIGH: 1, INFO: 2}
    rows = sorted(POLICY.items(), key=lambda kv: (order[kv[1]], kv[0]))
    lines = []
    for tag, lv in rows:
        lines.append("%-22s %s" % (tag, lv))
    return "\n".join(lines)
