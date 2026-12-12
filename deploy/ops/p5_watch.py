#!/usr/bin/env python3
"""P5 前向观察进度看板 + 里程碑告警（p5_watch.py）。

解决的问题：P5 判据（≥12 周 且 闭合 ≥30 笔 且 CI 下限 ≥0 且两半段不亏 且基线对照）
目前只有 p5_status.py 的漏斗计数，**没人告诉你"到没到"**。本脚本每小时算一次，
在里程碑（首笔平仓 / 5 / 10 / 20 / 30 笔；4 / 8 / 12 周）首次越过时发一条告警，
平时只更新 reports/p5_progress.json 供 Hermes 晨报引用。

判据口径严格照任务书 P5（2026-11-15 WALLET-1 后按 v4.6 起算）：
  1. 连续 ≥12 周 且 闭合交易 ≥30 笔
  2. 4H 决策窗口按时有效 ≥95%
  3. 期望收益 95% CI 下限 ≥ 0（bootstrap，固定种子）
  4. 不重叠两半段均不净亏
  5. 基线对照（关机不动）——未实现，标 pending

只读：REST /api/v1/*、reports/p5_status.json、freeze.json；写 reports/p5_progress.json
与 reports/p5_watch_state.json（里程碑去重）。告警走 alert.py 的 send()。

2026-11-24（P1 收敛）：路径常量、REST 客户端、JSON 读写全部收敛到 ops/lib
（common / ftapi / jsonio）。告警投递仍直接 subprocess 调用 alert.py：它用
sys.executable 且不带 --level（沿用 alert.py 的默认等级），common.send_alert()
会固定加 --level 与 /usr/bin/python3，等级与解释器都会变。
"""
from __future__ import annotations

import os
import random
import subprocess
import sys
from datetime import datetime, timezone

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from lib import jsonio  # noqa: E402
from lib.common import APP, OPS, REPORTS  # noqa: E402
from lib.ftapi import Client  # noqa: E402

OUT = os.path.join(REPORTS, "p5_progress.json")
STATE = os.path.join(REPORTS, "p5_watch_state.json")

TRADE_MILESTONES = [1, 5, 10, 20, 30]
WEEK_MILESTONES = [4, 8, 12]
BOOTSTRAP_N = 2000
BOOTSTRAP_SEED = 42
# 静默失效判据：连续 SILENCE_DAYS 天没有新平仓且当前无持仓 → high 告警。
# 区分两种静默：候选信号为 0（行情/数据问题）vs 有候选但全被闸门拦（风控/参数问题）。
SILENCE_DAYS = 7

_client = None


def rest(path):
    """只读 REST；Bearer 由 lib.ftapi 缓存。失败照旧抛异常，由调用方按「无数据」处理。"""
    global _client
    if _client is None:
        _client = Client(timeout=20)
    return _client.get(path[len("/api/v1"):] if path.startswith("/api/v1") else path)


def save(path, doc):
    jsonio.write_atomic(path, doc, indent=1)
    os.chmod(path, 0o644)


def ci_lower(ratios, alpha=0.05):
    """单笔收益率的 bootstrap 95% CI 下限（固定种子，可复现）。"""
    if len(ratios) < 5:
        return None
    rnd = random.Random(BOOTSTRAP_SEED)
    n = len(ratios)
    means = []
    for _ in range(BOOTSTRAP_N):
        s = 0.0
        for _ in range(n):
            s += ratios[rnd.randrange(n)]
        means.append(s / n)
    means.sort()
    return means[int(alpha / 2 * BOOTSTRAP_N)]


def main():
    now = datetime.now(timezone.utc)
    freeze = jsonio.load(os.path.join(APP, "freeze.json"), {}) or {}
    p5 = jsonio.load(os.path.join(REPORTS, "p5_status.json"), {}) or {}
    state = jsonio.load(STATE, {}) or {}

    frozen_at = freeze.get("frozen_at") or p5.get("frozen_at")
    weeks = None
    if frozen_at:
        try:
            t0 = datetime.fromisoformat(str(frozen_at).replace("Z", "+00:00"))
            weeks = round((now - t0).total_seconds() / 86400 / 7, 2)
        except Exception:
            pass

    closed = 0
    ratios = []
    open_n = None
    try:
        perf = rest("/api/v1/profit")
        closed = int(perf.get("closed_trade_count") or 0)
    except Exception:
        pass
    try:
        cnt = rest("/api/v1/count")
        open_n = int(cnt.get("current")) if cnt.get("current") is not None else None
    except Exception:
        pass
    if closed:
        try:
            tr = rest("/api/v1/trades?limit=500")
            trades = tr.get("trades") or []
            ratios = [float(t.get("profit_ratio") or 0) for t in trades
                      if not t.get("is_open")]
        except Exception:
            ratios = []

    lo = ci_lower(ratios)
    halves = None
    if len(ratios) >= 4:
        h = len(ratios) // 2
        halves = [round(sum(ratios[:h]), 6), round(sum(ratios[h:]), 6)]

    criteria = {
        "1_weeks_12": {"pass": bool(weeks is not None and weeks >= 12), "value": weeks},
        "2_trades_30": {"pass": closed >= 30, "value": closed},
        "3_ci_lower_ge_0": {"pass": bool(lo is not None and lo >= 0), "value": lo},
        "4_halves_no_loss": {"pass": bool(halves and halves[0] >= 0 and halves[1] >= 0),
                             "value": halves},
        "5_baseline_compare": {"pass": False, "value": "pending（未实现关机基线对照）"},
    }
    pending = [k for k, v in criteria.items() if not v["pass"]]
    doc = {"kind": "p5_progress", "as_of": now.isoformat(timespec="seconds"),
           "frozen_at": frozen_at, "weeks_running": weeks,
           "closed_trades": closed, "n_ratios": len(ratios),
           "criteria": criteria, "all_pass": not pending,
           "pending": pending,
           "next_trade_milestone": next((m for m in TRADE_MILESTONES if closed < m), None),
           "next_week_milestone": next((m for m in WEEK_MILESTONES
                                        if weeks is not None and weeks < m), None)}
# 静默失效检测
    # 用「上次看到新平仓的时刻」做基准：closed 数变化 → 刷新基线；否则累计静默天数。
    sig = state.get("silence") or {}
    prev_closed = sig.get("last_closed")
    since = sig.get("since")
    if prev_closed is None or closed > int(prev_closed):
        sig = {"last_closed": closed, "since": now.isoformat(timespec="seconds")}
    elif since is None:
        sig["since"] = now.isoformat(timespec="seconds")
    try:
        silence_days = round((now - datetime.fromisoformat(sig["since"])).total_seconds() / 86400, 2)
    except Exception:
        silence_days = 0.0
    sig["days"] = silence_days
    sig["open_positions"] = open_n
    state["silence"] = sig

    # 候选信号（p5_status 漏斗第 2 层）：0 = 没信号，>0 = 有信号但被拦
    funnel = (p5.get("funnel") or {})
    candidates = funnel.get("2_有候选信号的槽位")
    rejected = funnel.get("4_被拒决策数")
    silent = bool(silence_days >= SILENCE_DAYS and not open_n)
    doc["silence"] = {"days_without_new_close": silence_days,
                      "open_positions": open_n,
                      "candidates": candidates, "rejected": rejected,
                      "threshold_days": SILENCE_DAYS, "alerting": silent}
    save(OUT, doc)

    # 里程碑告警（只发首次越过）
    fired = state.setdefault("fired", [])
    msgs = []
    for m in TRADE_MILESTONES:
        key = "trades-%d" % m
        if closed >= m and key not in fired:
            fired.append(key)
            msgs.append("P5 进度：闭合交易达 %d 笔（判据 30 笔，剩余 %d）" % (m, max(0, 30 - closed)))
    if weeks is not None:
        for m in WEEK_MILESTONES:
            key = "weeks-%d" % m
            if weeks >= m and key not in fired:
                fired.append(key)
                msgs.append("P5 进度：连续观察满 %d 周（判据 12 周）" % m)
    if silent:
        key = "silence-%d" % int(silence_days // SILENCE_DAYS)
        if key not in fired:
            fired.append(key)
            if not candidates:
                why = "引擎没有产生候选信号（查行情数据/数据同步）"
            elif rejected:
                why = "有候选但 %s 个被闸门拒绝（查风控状态/仓位上限）" % rejected
            else:
                why = "有候选但未成交（查交易所连通/余额）"
            msgs.append("策略静默 %d 天无新平仓（持仓 %s）：%s"
                        % (int(silence_days), open_n, why))
    if not pending and "all-pass" not in fired:
        fired.append("all-pass")
        msgs.append("P5 全部判据通过（除基线对照）——可以进入评估流程")
    state["updated_at"] = now.isoformat(timespec="seconds")
    save(STATE, state)

    for m in msgs:
        try:
            subprocess.run([sys.executable, os.path.join(OPS, "alert.py"),
                            "p5-milestone", m], capture_output=True, text=True, timeout=60)
        except Exception:
            pass

    print("p5_progress: weeks=%s closed=%d ci_lo=%s pending=%d silence=%sd%s"
          % (weeks, closed, lo, len(pending), silence_days,
             (" | 告警 %d 条" % len(msgs)) if msgs else ""))
    return 0


if __name__ == "__main__":
    sys.exit(main())
