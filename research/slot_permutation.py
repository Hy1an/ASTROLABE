#!/usr/bin/env python3
"""并发槽位置换灵敏度研究（research/slot_permutation.py，离线纯测，不进实盘路径）。

背景（ASTROLABE 25 对扩面架构审视）：
  signal_ledger.py 使用 position_stacking 全量标注历史信号；实际干跑受限于
  max_open_trades = 4（最多同时持有 4 仓）。当同一 4H K 线出现 >=2 个信号且剩余空槽不足时，
  Freqtrade 按 pair_whitelist 静态顺序撮合，可能引入隐藏的标的顺序偏差。

做法：
  纯标准库读取 signal_ledger_trades.jsonl.gz（或 .jsonl），以事件驱动按 4H 柱线模拟
  max_slots 并发槽位占用，计算：
    1. 确定性字母序（alpha_asc）与逆序（alpha_desc）结果；
    2. N 次（默认 1000）随机置换同根 K 线竞争顺序的 Monte Carlo 分布及分位数（P5..P95）；
    3. 字母序基线在随机置换分布中的百分位（识别是否存在“顺序运气偏差”）。
"""
from __future__ import annotations

import argparse
import gzip
import json
import os
import random
import sys
from collections import defaultdict
from datetime import datetime, timezone

DEFAULT_INPUT = "/srv/ft-dryrun/reports/signal_ledger_trades.jsonl.gz"
DEFAULT_MAX_SLOTS = 4
DEFAULT_STAKE = 4.0
DEFAULT_ITER = 1000
DEFAULT_SEED = 42


def _parse_ts(raw):
    s = str(raw or "").strip().replace(" ", "T")
    if s.endswith("Z"):
        s = s[:-1] + "+00:00"
    if "+" not in s and len(s) >= 19:
        s += "+00:00"
    dt = datetime.fromisoformat(s)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.timestamp()


def load_trades(path=None):
    """读取 signal_ledger_trades.jsonl(.gz)，过滤缺时间字段的无效行。"""
    src = path or DEFAULT_INPUT
    opener = gzip.open if str(src).endswith(".gz") else open
    rows = []
    with opener(src, "rt", encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if not line:
                continue
            r = json.loads(line)
            if not r.get("open_date") or not r.get("close_date"):
                continue
            item = dict(r)
            item["_open_ts"] = _parse_ts(r["open_date"])
            item["_close_ts"] = max(item["_open_ts"], _parse_ts(r["close_date"]))
            rows.append(item)
    return rows


def _trade_pnl(t, stake):
    pr = t.get("profit_ratio")
    if pr is not None:
        return float(pr) * float(stake)
    pa = t.get("profit_abs")
    return float(pa or 0.0)


def _compute_metrics(realized):
    n = len(realized)
    if n == 0:
        return {
            "n_taken": 0,
            "total_pnl": 0.0,
            "win_rate": 0.0,
            "profit_factor": 0.0,
            "max_drawdown": 0.0,
        }
    realized_sorted = sorted(realized, key=lambda x: x[0])
    total_pnl = sum(p for _, p in realized_sorted)
    wins = sum(1 for _, p in realized_sorted if p > 0)
    gross_win = sum(p for _, p in realized_sorted if p > 0)
    gross_loss = abs(sum(p for _, p in realized_sorted if p < 0))
    if gross_loss > 0:
        pf = gross_win / gross_loss
    elif gross_win > 0:
        pf = 99.9
    else:
        pf = 0.0

    cum = peak = max_dd = 0.0
    for _, pnl in realized_sorted:
        cum += pnl
        if cum > peak:
            peak = cum
        dd = peak - cum
        if dd > max_dd:
            max_dd = dd

    return {
        "n_taken": n,
        "total_pnl": round(total_pnl, 4),
        "win_rate": round(wins / n, 4),
        "profit_factor": round(pf, 4),
        "max_drawdown": round(max_dd, 4),
    }


def simulate_slot_allocation(trades, max_slots=DEFAULT_MAX_SLOTS, stake=DEFAULT_STAKE,
                             priority_fn=None, rng=None):
    """事件驱动模拟并发槽位分配，返回组合绩效及槽位竞争统计。"""
    norm = []
    for t in trades:
        item = dict(t)
        if "_open_ts" not in item:
            item["_open_ts"] = _parse_ts(item["open_date"])
        if "_close_ts" not in item:
            item["_close_ts"] = max(item["_open_ts"], _parse_ts(item["close_date"]))
        norm.append(item)

    by_open = defaultdict(list)
    for t in norm:
        by_open[t["_open_ts"]].append(t)

    active = []  # [(close_ts, pair)]
    realized = []
    taken_pairs = []
    tie_bars = 0
    overflow_signals = 0

    for open_ts in sorted(by_open.keys()):
        # 在本根柱线开仓前，释放所有 close_ts <= open_ts 的已平仓槽位
        active = [(ct, pr) for ct, pr in active if ct > open_ts]
        active_pairs = {pr for _, pr in active}
        candidates = [t for t in by_open[open_ts] if t.get("pair") not in active_pairs]
        free = max(0, int(max_slots) - len(active))
        if not candidates or free == 0:
            if candidates:
                tie_bars += 1
                overflow_signals += len(candidates)
            continue

        if len(candidates) > free:
            tie_bars += 1
            overflow_signals += (len(candidates) - free)
            ordered = list(candidates)
            if priority_fn is not None:
                ordered.sort(key=priority_fn)
            elif rng is not None:
                rng.shuffle(ordered)
            chosen = ordered[:free]
        else:
            chosen = candidates

        for t in chosen:
            pnl = _trade_pnl(t, stake)
            ct = t["_close_ts"]
            pr = t.get("pair")
            active.append((ct, pr))
            realized.append((ct, pnl))
            taken_pairs.append((t.get("open_date"), pr))

    metrics = _compute_metrics(realized)
    metrics.update({
        "n_signals": len(norm),
        "n_skipped": len(norm) - metrics["n_taken"],
        "tie_break_bars": tie_bars,
        "overflow_signals": overflow_signals,
        "taken_head": taken_pairs[:10],
    })
    return metrics


def _percentile(sorted_vals, q):
    if not sorted_vals:
        return None
    if len(sorted_vals) == 1:
        return round(sorted_vals[0], 4)
    idx = (len(sorted_vals) - 1) * q
    lo = int(idx)
    hi = min(len(sorted_vals) - 1, lo + 1)
    frac = idx - lo
    val = sorted_vals[lo] * (1.0 - frac) + sorted_vals[hi] * frac
    return round(val, 4)


def run_permutation_study(trades, n_iter=DEFAULT_ITER, max_slots=DEFAULT_MAX_SLOTS,
                          stake=DEFAULT_STAKE, seed=DEFAULT_SEED):
    """运行基线对比与 N 次同柱线随机置换分布研究。"""
    alpha_asc = simulate_slot_allocation(
        trades, max_slots=max_slots, stake=stake,
        priority_fn=lambda t: str(t.get("pair", "")),
    )
    alpha_desc = simulate_slot_allocation(
        trades, max_slots=max_slots, stake=stake,
        priority_fn=lambda t: tuple(-ord(c) for c in str(t.get("pair", ""))),
    )

    rng = random.Random(int(seed))
    pnls, pfs, wrs, dds = [], [], [], []
    for _ in range(int(n_iter)):
        res = simulate_slot_allocation(trades, max_slots=max_slots, stake=stake, rng=rng)
        pnls.append(res["total_pnl"])
        pfs.append(res["profit_factor"])
        wrs.append(res["win_rate"])
        dds.append(res["max_drawdown"])

    def _dist(vals):
        s = sorted(vals)
        return {
            "mean": round(sum(s) / len(s), 4) if s else 0.0,
            "min": round(s[0], 4) if s else 0.0,
            "p5": _percentile(s, 0.05),
            "p25": _percentile(s, 0.25),
            "p50": _percentile(s, 0.50),
            "p75": _percentile(s, 0.75),
            "p95": _percentile(s, 0.95),
            "max": round(s[-1], 4) if s else 0.0,
        }

    if pnls:
        below = sum(1 for v in pnls if v <= alpha_asc["total_pnl"])
        asc_pct = round(100.0 * below / len(pnls), 1)
    else:
        asc_pct = 50.0

    return {
        "kind": "slot_permutation_study",
        "max_slots": int(max_slots),
        "stake": float(stake),
        "n_iter": int(n_iter),
        "seed": int(seed),
        "n_signals": alpha_asc["n_signals"],
        "tie_break_bars": alpha_asc["tie_break_bars"],
        "overflow_signals": alpha_asc["overflow_signals"],
        "alpha_asc": {k: v for k, v in alpha_asc.items() if k != "taken_head"},
        "alpha_desc": {k: v for k, v in alpha_desc.items() if k != "taken_head"},
        "alpha_asc_pnl_percentile": asc_pct,
        "distributions": {
            "total_pnl": _dist(pnls),
            "profit_factor": _dist(pfs),
            "win_rate": _dist(wrs),
            "max_drawdown": _dist(dds),
        },
    }


def main(argv=None):
    ap = argparse.ArgumentParser(description="并发槽位置换灵敏度研究")
    ap.add_argument("--input", default=None, help="signal_ledger_trades.jsonl(.gz) 路径")
    ap.add_argument("--iter", type=int, default=DEFAULT_ITER)
    ap.add_argument("--max-slots", type=int, default=DEFAULT_MAX_SLOTS)
    ap.add_argument("--stake", type=float, default=DEFAULT_STAKE)
    ap.add_argument("--seed", type=int, default=DEFAULT_SEED)
    ap.add_argument("--out", default=None, help="可选输出 JSON 文件路径")
    a = ap.parse_args(argv)

    src = a.input or DEFAULT_INPUT
    if not os.path.exists(src):
        print("slot_permutation: input not found: %s" % src, file=sys.stderr)
        return 2
    trades = load_trades(src)
    report = run_permutation_study(
        trades, n_iter=a.iter, max_slots=a.max_slots, stake=a.stake, seed=a.seed
    )
    report["input"] = src
    if a.out:
        os.makedirs(os.path.dirname(os.path.abspath(a.out)), exist_ok=True)
        tmp = a.out + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(report, f, ensure_ascii=False, indent=1)
        os.replace(tmp, a.out)
    print(json.dumps(report, ensure_ascii=False, indent=1))
    return 0


if __name__ == "__main__":
    sys.exit(main())
