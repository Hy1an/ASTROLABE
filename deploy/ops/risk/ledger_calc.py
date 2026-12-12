"""ops.risk.ledger_calc —— 信号影子台账纯计算与基准统计模块。

从 `signal_ledger.py` 抽离的无容器/无写盘副作用计算逻辑：
  - 时间区间解析、K 线序列读取与净值/回撤/夏普计算
  - 等权组合基准与局部覆盖披露
  - 逐对独立窗口（independent）与全市场单流（independent_global）薄化
  - 台账 JSON 结构与逐笔明细行聚合
"""
from __future__ import annotations

import csv
import datetime
import os

BARS_PER_YEAR_4H = 2190  # 365 * 24 / 4 = 2190


def parse_timerange(timerange):
    """解析 `YYYYMMDD-` / `YYYYMMDD-YYYYMMDD` 为 UTC 毫秒闭区间 [start_ms, end_ms]。"""
    txt = (timerange or "").strip()
    if "-" not in txt:
        return None, None
    left, right = (txt.split("-", 1) + [""])[:2]

    def ms(s):
        s = s.strip()
        if not s:
            return None
        dt = datetime.datetime.strptime(s, "%Y%m%d").replace(tzinfo=datetime.timezone.utc)
        return int(dt.timestamp() * 1000)

    try:
        start, end = ms(left), ms(right)
    except ValueError:
        return None, None
    if start is not None and end is not None and end <= start:
        return start, None
    return start, end


def to_ms(raw):
    """宽容解析时间戳：秒/毫秒/ISO 字符串都能认；无法解析返回 None。"""
    txt = str(raw or "").strip()
    if not txt:
        return None
    try:
        num = float(txt)
    except ValueError:
        num = None
    if num is not None:
        return int(num if num > 1e11 else num * 1000)
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%dT%H:%M:%S", "%Y-%m-%d"):
        try:
            dt = datetime.datetime.strptime(txt[:19], fmt).replace(tzinfo=datetime.timezone.utc)
            return int(dt.timestamp() * 1000)
        except ValueError:
            continue
    return None


def load_close_series(csv_path, start_ms=None, end_ms=None):
    """读 `<SYM>-USDT_<TF>.csv` 的 (ts_ms, close) 序列；缺失/不可读返回 []。"""
    ts_keys = ("ts_ms", "ts", "ts_iso", "date", "time", "timestamp")
    rows = {}
    try:
        with open(csv_path, "r", encoding="utf-8", newline="") as fh:
            reader = csv.DictReader(fh)
            for row in reader:
                has_confirm = "confirm" in (reader.fieldnames or [])
                if has_confirm and str(row.get("confirm") or "").strip() != "1":
                    continue
                raw_ts = next((row[k] for k in ts_keys if row.get(k) not in (None, "")), None)
                ts = to_ms(raw_ts)
                try:
                    close = float(row.get("close"))
                except (TypeError, ValueError):
                    continue
                if ts is None or close != close or close in (float("inf"), float("-inf")) or close <= 0:
                    continue
                if start_ms is not None and ts < start_ms:
                    continue
                if end_ms is not None and ts > end_ms:
                    continue
                rows[ts] = close
    except (OSError, ValueError, UnicodeDecodeError):
        return []
    return sorted(rows.items())


def series_metrics(series, bars_per_year=BARS_PER_YEAR_4H):
    """由 (ts_ms, close) 序列算 total_return / max_drawdown / 年化 sharpe。"""
    pts = list(series or [])
    if len(pts) < 2:
        return None
    prices = [float(p) for _ts, p in pts]
    if prices[0] <= 0:
        return None
    total_return = prices[-1] / prices[0] - 1.0
    peak = prices[0]
    max_dd = 0.0
    for price in prices:
        peak = max(peak, price)
        if peak > 0:
            max_dd = max(max_dd, 1.0 - price / peak)
    rets = [prices[i] / prices[i - 1] - 1.0 for i in range(1, len(prices)) if prices[i - 1] > 0]
    sharpe = None
    if len(rets) >= 2:
        mean = sum(rets) / len(rets)
        var = sum((r - mean) ** 2 for r in rets) / (len(rets) - 1)
        std = var ** 0.5
        if std > 1e-12:
            sharpe = round((mean / std) * (bars_per_year ** 0.5), 4)
    return {
        "total_return": round(total_return, 6),
        "max_drawdown": round(max_dd, 6),
        "sharpe": sharpe,
        "bars": len(prices),
        "start_ts": int(pts[0][0]),
        "end_ts": int(pts[-1][0]),
    }


def build_equal_weight_series(series_by_pair):
    """把多对价格序列归一化为等权净值曲线，返回 (series, partial_coverage_pairs)。"""
    cleaned = {p: sorted(s) for p, s in (series_by_pair or {}).items() if s and len(s) >= 2}
    if not cleaned:
        return [], []
    all_ts = sorted({ts for series in cleaned.values() for ts, _c in series})
    first_ts = {p: series[0][0] for p, series in cleaned.items()}
    partial = sorted(p for p, ts in first_ts.items() if ts > min(first_ts.values()))
    last_px = {}
    base_px = {p: float(series[0][1]) for p, series in cleaned.items()}
    cursor = {p: 0 for p in cleaned}
    out = []
    for ts in all_ts:
        for pair, series in cleaned.items():
            idx = cursor[pair]
            while idx < len(series) and series[idx][0] <= ts:
                last_px[pair] = float(series[idx][1])
                idx += 1
            cursor[pair] = idx
        live = [p for p, base in base_px.items() if base > 0 and p in last_px and ts >= first_ts[p]]
        if live:
            value = sum(last_px[p] / base_px[p] for p in live) / len(live)
            out.append((ts, round(value, 8)))
    return out, partial


def compute_benchmark(pairs, timerange, csv_dir, timeframe="4H"):
    """同区间基准：BTC buy&hold + `pairs` 等权组合。纯 stdlib、零网络、绝不抛异常。"""
    pairs = [str(p).replace("/", "-").upper() for p in (pairs or [])]
    result = {
        "status": "unavailable", "reason": None, "timerange": timerange,
        "timeframe": timeframe, "csv_dir": csv_dir,
        "btc_buy_hold": None, "equal_weight": None,
        "pairs_requested": len(pairs), "pairs_loaded": 0,
        "missing_pairs": [], "partial_coverage_pairs": [], "note": None,
    }
    try:
        start_ms, end_ms = parse_timerange(timerange)

        def read(sym):
            path = os.path.join(csv_dir, "%s_%s.csv" % (sym, timeframe))
            return load_close_series(path, start_ms, end_ms)

        if not os.path.isdir(csv_dir):
            result["reason"] = "no_csv_dir"
            result["missing_pairs"] = sorted(pairs)
            return result
        btc = read("BTC-USDT")
        result["btc_buy_hold"] = series_metrics(btc)
        loaded = {}
        missing = []
        for pair in pairs:
            series = read(pair)
            if len(series) >= 2:
                loaded[pair] = series
            else:
                missing.append(pair)
        result["pairs_loaded"] = len(loaded)
        result["missing_pairs"] = sorted(missing)
        if loaded:
            curve, partial = build_equal_weight_series(loaded)
            metrics = series_metrics(curve)
            if metrics:
                metrics.update({
                    "pairs_used": len(loaded),
                    "pairs_requested": len(pairs),
                    "weighting": "等权，每对按自身首根收盘归一为 1.0，缺 bar 用前值填充",
                })
            result["equal_weight"] = metrics
            result["partial_coverage_pairs"] = partial
        if result["btc_buy_hold"] or result["equal_weight"]:
            result["status"] = "partial" if missing else "ok"
        else:
            result["reason"] = "no_csv_data"
            result["missing_pairs"] = sorted(pairs)
            result["note"] = "未检测到本地行情 CSV 数据，按 collector.py 铺好 %s 后本段将自动输出基准对比" % csv_dir
    except Exception as exc:  # noqa: BLE001
        result["status"] = "unavailable"
        result["reason"] = "error: %s" % exc
    return result


def bucket_trades(trades, keyfn):
    out = {}
    for t in trades:
        k = keyfn(t)
        b = out.setdefault(k, {"trades": 0, "wins": 0, "profit_abs": 0.0})
        b["trades"] += 1
        if t.get("profit_abs", 0) > 0:
            b["wins"] += 1
        b["profit_abs"] = round(b["profit_abs"] + t.get("profit_abs", 0.0), 4)
    return out


def thin_independent_per_pair(trades):
    """逐对独立窗口：同对品种上一笔独立交易 close_date 之后开仓才算独立样本。"""
    last_close = {}
    indep = []
    for t in sorted(trades, key=lambda t: t.get("open_date", "")):
        p = t.get("pair", "?")
        if t.get("open_date", "") >= last_close.get(p, ""):
            indep.append(t)
            last_close[p] = t.get("close_date", "")
    return indep


def thin_independent_global(trades):
    """全局单流薄化：跨对重叠窗口不再计独立样本（组合级保守上限口径）。"""
    g_last_close = ""
    g_indep = []
    for t in sorted(trades, key=lambda t: t.get("open_date", "")):
        if t.get("open_date", "") >= g_last_close:
            g_indep.append(t)
            g_last_close = t.get("close_date", "")
    return g_indep


def count_overlap_violations(indep):
    viol = 0
    lc = {}
    for t in sorted(indep, key=lambda t: t.get("open_date", "")):
        p = t.get("pair", "?")
        if t.get("open_date", "") < lc.get(p, ""):
            viol += 1
        lc[p] = max(lc.get(p, ""), t.get("close_date", ""))
    return viol


def aggregate_ledger(trades, frozen_sha, nocap_sha, timerange, fee, data_fp=None, benchmark=None):
    """把成交列表聚合为 signal_ledger 报告 dict 与逐笔明细行列表 `(payload, rows)`。"""
    trades = list(trades or [])
    per_pair = bucket_trades(trades, lambda t: t.get("pair", "?"))
    per_exit = bucket_trades(trades, lambda t: t.get("exit_reason", "?"))
    indep = thin_independent_per_pair(trades)
    g_indep = thin_independent_global(trades)
    indep_set = {id(t) for t in indep}
    g_indep_set = {id(t) for t in g_indep}
    viol = count_overlap_violations(indep)
    n, ni, ng = len(trades), len(indep), len(g_indep)

    payload = {
        "kind": "signal_ledger",
        "generated_at": datetime.datetime.now(datetime.timezone.utc).isoformat(),
        "timerange": timerange,
        "strategy_sha256": frozen_sha,
        "nocap_sha256": nocap_sha,
        "convention": (
            "freqtrade 引擎撮合口径（费用 %.4f）；position_stacking 让每个入场信号"
            "各自成为一笔虚拟交易（无组合槽位限制）；独立窗口=同对上一笔独立交易"
            "平仓后才开仓的样本，供无重叠统计" % fee
        ),
        "totals": {
            "signals": n,
            "wins": sum(1 for t in trades if t.get("profit_abs", 0) > 0),
            "profit_abs": round(sum(t.get("profit_abs", 0.0) for t in trades), 4),
        },
        "independent": {
            "signals": ni,
            "wins": sum(1 for t in indep if t.get("profit_abs", 0) > 0),
            "profit_abs": round(sum(t.get("profit_abs", 0.0) for t in indep), 4),
        },
        "independent_global": {
            "signals": ng,
            "wins": sum(1 for t in g_indep if t.get("profit_abs", 0) > 0),
            "profit_abs": round(sum(t.get("profit_abs", 0.0) for t in g_indep), 4),
            "note": "全市场单流薄化：跨对重叠窗口不再计独立样本（保守对照口径）",
        },
        "audit": {
            "thinning": "independent=逐对（同对上一笔保留交易平仓后开仓）；independent_global=全市场单流",
            "per_pair_overlap_violations": viol,
            "note": "viol>0 = 薄化实现出错，统计不可信（借鉴 Alpha validate_fold 自验证纪律）",
        },
        "per_pair": per_pair,
        "per_exit": per_exit,
    }
    payload["totals"]["winrate"] = round(payload["totals"]["wins"] / n, 4) if n else None
    payload["headline"] = {
        "convention": "independent（逐对独立窗口）——组合级结论只引这里",
        "signals": ni,
        "wins": payload["independent"]["wins"],
        "winrate": (round(payload["independent"]["wins"] / ni, 4) if ni else None),
        "profit_abs": payload["independent"]["profit_abs"],
        "per_signal_abs": round(payload["independent"]["profit_abs"] / ni, 4) if ni else None,
    }
    payload["totals"]["WARNING"] = (
        "全信号口径：含同波行情的重叠重复计数，禁止用于对外结论；组合级一律引 headline/independent"
    )
    payload["independent"]["winrate"] = round(payload["independent"]["wins"] / ni, 4) if ni else None
    payload["independent_global"]["winrate"] = round(payload["independent_global"]["wins"] / ng, 4) if ng else None
    if data_fp is not None:
        payload["data_fingerprint"] = data_fp
    if benchmark is not None:
        payload["benchmark"] = benchmark

    rows = [
        {
            "pair": t.get("pair"),
            "open_date": t.get("open_date"),
            "close_date": t.get("close_date"),
            "profit_abs": t.get("profit_abs"),
            "profit_ratio": t.get("profit_ratio"),
            "exit_reason": t.get("exit_reason"),
            "independent": id(t) in indep_set,
            "independent_global": id(t) in g_indep_set,
        }
        for t in trades
    ]
    return payload, rows
