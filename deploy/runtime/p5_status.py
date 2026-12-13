#!/usr/bin/env python3
"""P5 前向观察进度 v2：漏斗 + 拒单原因分布 + 数据体检 + 待签单据。

只读统计，不改任何运行状态。数据源：
  user_data/tradesv3.sqlite        引擎成交（模拟仓）
  user_data/reports/decisions.jsonl 策略决策台账（接受/拒绝及原因）
  user_data/logs/freqtrade.log     引擎侧撤单/超时/槽位占用
  reports/data_audit.json          数据体检结果
  tickets/*.json                   待签字/待执行单据
"""
import csv
import json
import os
import random
import re
import sqlite3
import sys
from datetime import datetime, timezone

DB = "/srv/ft-dryrun/user_data/tradesv3.sqlite"
FREEZE = "/srv/ft-dryrun/freeze.json"
OUTDIR = "/srv/ft-dryrun/reports"
LEDGER = "/srv/ft-dryrun/user_data/reports/decisions.jsonl"
AUDIT = "/srv/ft-dryrun/reports/data_audit.json"
TICKETS = "/srv/ft-dryrun/tickets"
FTLOG = "/srv/ft-dryrun/user_data/logs/freqtrade.log"
CSVDIR = os.environ.get("MARKET_CSV_DIR") or os.environ.get("OKX_CSV_DIR") or "/srv/okx-market/data"

PAIRS = ["BTC", "ETH", "SOL", "XRP", "DOGE", "LINK", "UNI", "NEAR", "ADA", "ARB", "BCH",
         "BNB", "ENA", "FIL", "GRAM", "HYPE", "OKB", "ONDO", "PEPE", "STX", "SUI", "TRUMP",
         "TRX", "WLD", "ZEC"]
STEP = 14400000
GATES = {"min_trades": 30, "min_weeks": 12, "window_days": 14}

REASON_ZH = {
    "paused_flag": "暂停标记（人工/风控）",
    "min_stake_above_target": "交易所最小名义高于单笔目标（3U 下不可下单）",
    "hard_cap": "超过 3.0U 硬上限",
    "clamped_by_exchange_max": "被交易所最大额下调",
    "notional_over_cap": "最终名义超上限",
    "risk_over_budget": "最终风险超 0.10U 预算",
    "entry_deviation": "入场偏离 > 0.2%",
    "stale_data": "行情陈旧（>12h）",
    "suspect_move": "单根波动异常（>25%，先怀疑数据）",
    "exception": "检查逻辑异常（按保守拒绝）",
    "accepted": "通过全部检查并下单",
    "engine_cancel_unfilled": "挂单超时未成交被撤",
    "engine_max_open_trades": "已有持仓，槽位占用",
}

TS_RE = re.compile(r"^(\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2},\d{3})")
PAT = {
    "engine_cancel_unfilled": re.compile(r"(Buy order fully cancelled|Cancelled buy order|Cancelling stale order)"),
    "engine_max_open_trades": re.compile(r"(Maximum number of open trades reached|reached the limit of open trades)"),
}


def parse_ts(s):
    try:
        return datetime.fromisoformat(str(s).replace("Z", "+00:00"))
    except Exception:
        return None


def load_freeze():
    if os.path.exists(FREEZE):
        with open(FREEZE) as f:
            return json.load(f)
    return {"frozen_at": datetime.now(timezone.utc).isoformat()}


def ema_seeded(vals, n):
    """尽量贴近 TA-Lib：前 n 根用 SMA 播种，之后递推。"""
    if len(vals) < n:
        return [None] * len(vals)
    out = [None] * (n - 1)
    prev = sum(vals[:n]) / n
    out.append(prev)
    a = 2.0 / (n + 1.0)
    for v in vals[n:]:
        prev = a * v + (1 - a) * prev
        out.append(prev)
    return out


def candidates(symbol, start_ms, end_ms):
    """离线复算 §6.1 规则在观测期内产生的候选信号（含引擎的 volume>0 条件）。"""
    p = os.path.join(CSVDIR, "%s-USDT_4H.csv" % symbol)
    if not os.path.exists(p):
        return [], 0
    ts, h, c, v = [], [], [], []
    with open(p) as f:
        rd = csv.reader(f)
        next(rd, None)
        for row in rd:
            if len(row) < 7:
                continue
            try:
                ts.append(int(row[0]))
                h.append(float(row[3]))
                c.append(float(row[5]))
                v.append(float(row[6]))
            except ValueError:
                continue
    if len(c) < 61:
        return [], 0
    e20 = ema_seeded(c, 20)
    e60 = ema_seeded(c, 60)
    slots, hits = 0, []
    for i in range(60, len(c)):
        if not (start_ms <= ts[i] < end_ms):
            continue
        if e20[i] is None or e60[i] is None:
            continue
        slots += 1
        hh = max(h[i - 20:i])
        if c[i - 1] <= hh and c[i] > hh and e20[i] > e60[i] and v[i] > 0:
            hits.append(ts[i])
    return hits, slots


def load_ledger(frozen):
    """台账按 (窗口, pair, 阶段, 原因) 去重，避免 30 秒轮询重复计数。"""
    if not os.path.exists(LEDGER):
        return []
    out, seen = [], set()
    with open(LEDGER) as f:
        for line in f:
            line = line.strip()
            if not line:
                continue
            try:
                r = json.loads(line)
            except Exception:
                continue
            dt = parse_ts(r.get("ts", ""))
            if not dt or dt < frozen:
                continue
            r["_dt"] = dt
            r["_win"] = int((dt - frozen).total_seconds() // (4 * 3600))
            key = (r["_win"], r.get("pair"), r.get("stage"), r.get("reason"))
            if key in seen:
                continue
            seen.add(key)
            out.append(r)
    return out


def scan_engine_log(frozen):
    hits = {"engine_cancel_unfilled": 0, "engine_max_open_trades": 0}
    if not os.path.exists(FTLOG):
        return hits
    seen = {k: set() for k in PAT}
    with open(FTLOG, errors="ignore") as f:
        for line in f:
            m = TS_RE.match(line)
            if not m:
                continue
            dt = parse_ts(m.group(1) + "+00:00")
            if not dt or dt < frozen:
                continue
            for k, p in PAT.items():
                if p.search(line):
                    seen[k].add(dt.strftime("%Y%m%d%H"))
    for k in PAT:
        hits[k] = len(seen[k])
    return hits


def tickets_open():
    out = []
    if not os.path.isdir(TICKETS):
        return out
    for fn in sorted(os.listdir(TICKETS)):
        if not fn.endswith(".json"):
            continue
        try:
            with open(os.path.join(TICKETS, fn)) as f:
                t = json.load(f)
        except Exception:
            continue
        if t.get("state") in ("pending", "signed"):
            out.append({"id": t.get("id"), "action": t.get("action"), "state": t.get("state"),
                        "expires_at": t.get("expires_at"),
                        "reason": (t.get("reason") or "")[:60]})
    return out


def halves_ok(closed):
    cs = sorted(closed, key=lambda x: x.get("close_date") or "")
    half = len(cs) // 2
    a = sum((r.get("close_profit_abs") or 0.0) for r in cs[:half])
    b = sum((r.get("close_profit_abs") or 0.0) for r in cs[half:])
    return a >= 0 and b >= 0


def main():
    fr = load_freeze()
    frozen_at = parse_ts(fr["frozen_at"]) or datetime.now(timezone.utc)
    now = datetime.now(timezone.utc)
    weeks = (now - frozen_at).total_seconds() / 604800.0

    rows = []
    if os.path.exists(DB):
        con = sqlite3.connect("file:%s?mode=ro" % DB, uri=True)
        con.row_factory = sqlite3.Row
        try:
            for r in con.execute("SELECT * FROM trades").fetchall():
                rows.append(dict(r))
        except sqlite3.OperationalError:
            rows = []
        con.close()
    closed = [r for r in rows if not r.get("is_open")]
    opens = [r for r in rows if r.get("is_open")]
    pnl = [(r.get("close_profit_abs") or 0.0) for r in closed]
    n = len(closed)
    total = sum(pnl)
    exp = total / n if n else 0.0
    win_rate = (sum(1 for x in pnl if x > 0) / n) if n else 0.0
    eq = peak = mdd = 0.0
    for r in sorted(closed, key=lambda x: x.get("close_date") or ""):
        eq += (r.get("close_profit_abs") or 0.0)
        peak = max(peak, eq)
        mdd = max(mdd, peak - eq)
    ci = (None, None)
    if n >= 2:
        random.seed(42)
        means = sorted(sum(pnl[random.randrange(n)] for _ in range(n)) / n for _ in range(2000))
        ci = (means[int(0.025 * 2000)], means[int(0.975 * 2000)])

    start_ms = int(frozen_at.timestamp() * 1000)
    end_ms = int(now.timestamp() * 1000)
    all_hits, slots_total = [], 0
    per_pair = {}
    for s in PAIRS:
        hits, slots = candidates(s, start_ms, end_ms)
        slots_total += slots
        per_pair[s] = {"bars": slots, "candidates": len(hits)}
        all_hits.extend([(s, t) for t in hits])
    cand_slots = len({t for _, t in all_hits})
    total_slots = max(1, int((end_ms - start_ms) // STEP))

    led = load_ledger(frozen_at)
    reasons = {}
    blocked_pairs = {}
    for r in led:
        rs = r.get("reason", "?")
        reasons[rs] = reasons.get(rs, 0) + 1
        if rs in ("min_stake_above_target", "hard_cap", "stale_data", "suspect_move",
                  "paused_flag", "entry_deviation"):
            blocked_pairs.setdefault(r.get("pair", "?"), set()).add(r["_win"])
    eng = scan_engine_log(frozen_at)
    attempted_slots = len({r["_win"] for r in led})
    rejected = sum(v for k, v in reasons.items() if k != "accepted")

    total_win = max(1, int((now - frozen_at).days) // GATES["window_days"])
    buckets_offline = {int(((t / 1000.0) - frozen_at.timestamp()) // (14 * 86400)) for _, t in all_hits}
    buckets_ledger = {int((r["_dt"] - frozen_at).total_seconds() // (14 * 86400)) for r in led}
    cov_offline = len([b for b in buckets_offline if 0 <= b < total_win]) / total_win
    cov_ledger = len([b for b in buckets_ledger if 0 <= b < total_win]) / total_win

    audit = None
    if os.path.exists(AUDIT):
        try:
            with open(AUDIT) as f:
                a = json.load(f)
            try:
                sus = sum(1 for _ in open("/srv/ft-dryrun/reports/suspects.jsonl"))
            except Exception:
                sus = 0
            frz = {}
            try:
                frz = json.load(open("/srv/ft-dryrun/freeze.json"))
            except Exception:
                frz = {}
            audit = {"status": a.get("status"), "counts": a.get("finding_counts"),
                     "suspects_lines": sus,
                     "config_drift": bool(a.get("config_sha256_now"))
                                     and a.get("config_sha256_now") != frz.get("config_sha256"),
                     "strategy_drift": bool(a.get("strategy_sha256_now"))
                                     and a.get("strategy_sha256_now") != frz.get("strategy_sha256"),
                     "findings": a.get("findings") or [],
                     "untradable": sorted(k for k, v in (a.get("pairs") or {}).items()
                                           if v.get("tradable_at_stake") is False)}
        except Exception:
            audit = None

    checks = {
        "① ≥30 笔且 ≥12 周": n >= GATES["min_trades"] and weeks >= GATES["min_weeks"],
        "② 窗口可用率 ≥95%（见撤单计数与拒单分布）": None,
        "③ ≥90% 的 14 天窗口有候选信号（离线复算）": cov_offline >= 0.90,
        "④ 期望收益 95% CI 下限 ≥0": (ci[0] is not None and ci[0] >= 0),
        "⑤ 两个不重叠半段均不净亏": None if n < 10 else halves_ok(closed),
    }
    reasons_zh = {REASON_ZH.get(k, k): v for k, v in sorted(reasons.items(), key=lambda x: -x[1])}
    reasons_zh.update({REASON_ZH.get(k, k): v for k, v in eng.items() if v})

    rep = {
        "generated_at": now.isoformat(),
        "frozen_at": frozen_at.isoformat(),
        "weeks_running": round(weeks, 2),
        "funnel": {
            "1_4H槽位（离线可评）": total_slots,
            "2_有候选信号的槽位": cand_slots,
            "3_引擎做了入场决策的槽位": attempted_slots,
            "4_被拒决策数": rejected,
            "5_通过检查并下单": reasons.get("accepted", 0),
            "6_当前持仓": len(opens),
            "7_已平仓": n,
            "候选槽位占比pct": round(cand_slots / total_slots * 100, 2),
        },
        "per_pair_candidates": per_pair,
        "reject_reasons": reasons_zh,
        "blocked_pairs_windows": {k: len(v) for k, v in sorted(blocked_pairs.items())},
        "engine_counters": eng,
        "trades_closed": n,
        "trades_open": len(opens),
        "total_profit_u": round(total, 4),
        "expectancy_u": round(exp, 5),
        "win_rate": round(win_rate, 3),
        "max_drawdown_u": round(mdd, 4),
        "bootstrap95_ci_of_mean": [round(ci[0], 5) if ci[0] is not None else None,
                                   round(ci[1], 5) if ci[1] is not None else None],
        "coverage_14d": {"total": total_win, "offline_pct": round(cov_offline * 100, 1),
                         "ledger_pct": round(cov_ledger * 100, 1)},
        "data_audit": audit,
        "tickets_open": tickets_open(),
        "gates": checks,
        "caveats": [
            "成交均为模拟：dry-run 按合成限价单成交，无排队与深度；参数扫描按收盘价成交，同区间比 freqtrade 逐笔回测高约 34%、回撤低约 26%。",
            "决策台账自 2026-11-08 起才有；更早的窗口只能靠日志与离线候选复算解释。",
        ],
    }
    rep["gate_overall"] = ("PASS" if all(v is True for v in checks.values())
                           else ("样本不足，继续观察"
                                 if n < GATES["min_trades"] or weeks < GATES["min_weeks"] else "未通过"))
    os.makedirs(OUTDIR, exist_ok=True)
    with open(os.path.join(OUTDIR, "p5_status.json"), "w") as f:
        json.dump(rep, f, ensure_ascii=False, indent=2)
    if "--json" in sys.argv:
        print(json.dumps(rep, ensure_ascii=False, indent=2))
        return

    fn = rep["funnel"]
    print("P5 前向观察 v2  %s（冻结于 %s，已运行 %.1f 周）" % (now.date(), frozen_at.date(), weeks))
    print("  漏斗：槽位 %d → 有候选 %d（%.1f%%）→ 决策槽位 %d → 拒绝 %d → 通过下单 %d → 持仓 %d → 已平 %d"
          % (fn["1_4H槽位（离线可评）"], fn["2_有候选信号的槽位"], fn["候选槽位占比pct"],
             fn["3_引擎做了入场决策的槽位"], fn["4_被拒决策数"], fn["5_通过检查并下单"],
             fn["6_当前持仓"], fn["7_已平仓"]))
    print("  每标的（候选/已评K线）：" + "  ".join("%s:%d/%d" % (k, v["candidates"], v["bars"])
                                          for k, v in per_pair.items()))
    print("  决策与拒单原因分布：")
    if not reasons_zh:
        print("    （台账与引擎计数均无记录 → 该区间引擎未产生入场决策，需查是否在等信号）")
    for k, v in reasons_zh.items():
        print("    %-38s %d" % (k, v))
    if rep["blocked_pairs_windows"]:
        print("    被挡住的标的（窗口数）：" + json.dumps(rep["blocked_pairs_windows"], ensure_ascii=False))
    print("  已平仓 %d 笔；合计 %+.4fU，期望 %.5fU/笔，胜率 %.1f%%，最大回撤 %.4fU，CI=[%s, %s]"
          % (n, total, exp, win_rate * 100, mdd,
             rep["bootstrap95_ci_of_mean"][0], rep["bootstrap95_ci_of_mean"][1]))
    print("  14 天窗口有候选：离线 %.1f%% / 台账 %.1f%%（共 %d 个窗口）"
          % (rep["coverage_14d"]["offline_pct"], rep["coverage_14d"]["ledger_pct"], total_win))
    if audit:
        cfg_ok = not audit.get("config_drift")
        stg_ok = not audit.get("strategy_drift")
        print("  数据体检：%s；3U 下不可下单：%s；人工桶待办 %d 条；配置与冻结一致：%s；策略与冻结一致：%s"
              % (audit["status"], audit["untradable"] or "无", audit.get("suspects_lines", 0),
                 "是" if cfg_ok else "否 ⚠ 漂移", "是" if stg_ok else "否 ⚠ 漂移"))
        _drift = [f for f in (audit.get("findings") or [])
                  if f.get("reason") in ("config_drift", "strategy_drift")]
        for f in _drift:
            print("    ⚠ %s：记录 %s… 实际 %s…"
                  % (f["reason"], str(f.get("expected"))[:12], str(f.get("actual"))[:12]))
    if rep["tickets_open"]:
        print("  待处理单据 %d 张：%s" % (len(rep["tickets_open"]),
              ", ".join("%s(%s,%s)" % (t["id"], t["action"], t["state"])
                        for t in rep["tickets_open"])))
    for k, v in checks.items():
        print("  %s : %s" % (k, "✅" if v is True else ("—" if v is None else "❌")))
    for cv in rep["caveats"]:
        print("  ! " + cv)
    print("  结论：%s" % rep["gate_overall"])


if __name__ == "__main__":
    main()
