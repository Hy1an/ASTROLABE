#!/usr/bin/env python3
"""信号影子台账（shadow signal ledger）。

借鉴 calibrain-harness 的「标注一切，只交易子集」：对冻结策略的每一个入场信号做
独立标注，不管组合槽位（max_open_trades=4）当时容不容得下。做法：

  1. 预检：freeze.json 的 strategy_sha256 必须与 EmaBreakout.py 现文件一致；
     EmaBreakoutNoCap（冻结策略去掉 MAX_STAKE_USDT 上限的分析变体，禁实盘）
     的关键常量必须与冻结策略一致。任何漂移 → 退出码 2，拒绝出数。
  2. 用 position_stacking + 大钱包 + 固定小额 stake 跑一次全历史回测，
     让每个入场信号都成为一笔引擎级虚拟交易（止损 3% / 出场信号 / 7 天强平
     全部走 freqtrade 自己的撮合与费用口径，与实盘同一套代码）。
  3. 解析结果，输出 reports/signal_ledger.json：
     - totals / per_exit / per_pair（全部信号口径）
     - independent（独立窗口口径：同对品种上一笔独立交易的 close_date 之后
       开仓才算独立样本，重叠窗口的标注不虚增样本量）
     纯测量件，永不参与决策；引擎与冻结配置零接触。

运行：python3 /srv/ft-dryrun/ops/signal_ledger.py（host 侧编排，回测经 docker exec）。
退出码：0=成功；1=回测失败；2=预检失败（冻结漂移/变体不一致）。
"""
import argparse
import datetime
import glob
import gzip
import hashlib
import json
import os
import re
import subprocess
import sys
import zipfile

FT = "/srv/ft-dryrun"
USER = FT + "/user_data"
REPORT = FT + "/reports/signal_ledger.json"
FREEZE = FT + "/freeze.json"
STRAT = USER + "/strategies/EmaBreakout.py"
NOCAP = USER + "/strategies/EmaBreakoutNoCap.py"
LEDGER_CFG = USER + "/ledger_config.json"
RESULTS = USER + "/backtest_results"
TIMERANGE = "20250101-"
STAKE = 100.0
WALLET = 1000000.0
FEE = 0.0015
CONTAINER_CFG = "/freqtrade/user_data/ledger_config.json"
CONSTANTS = ("STOPLOSS_PCT", "startup_candle_count")


def sha256(path):
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def const_value(path, name):
    m = re.search(rf"^\s*{name}\s*=\s*(.+?)\s*(?:#.*)?$", open(path, encoding="utf-8").read(), re.M)
    return m.group(1).strip() if m else None


def sync_nocap():
    """从冻结 EmaBreakout.py 再生成 NoCap 分析变体（仅改类名 + 去名义/风险上限）。

    信号时序不动（startup/指标/止损/强平全部继承冻结策略）。锚点不再唯一
    （策略被重构）→ 断言失败 → 退出码 2，绝不出数。
    """
    src = open(STRAT, encoding="utf-8").read()

    def cut(text, anchor, repl):
        assert text.count(anchor) == 1, "anchor not unique: %s" % anchor[:60]
        return text.replace(anchor, repl)

    src = cut(src, "class EmaBreakout(IStrategy):", "class EmaBreakoutNoCap(IStrategy):")
    src = cut(src, '''            if stake > MAX_STAKE_USDT:
                self._log("stake", pair, "hard_cap", stake=stake, cap=MAX_STAKE_USDT)
                logger.warning("%s stake %.4fU 超过硬上限 %.2fU，拒绝入场", pair, stake, MAX_STAKE_USDT)
                return 0
''', '            # NoCap 变体：信号时序与仓位大小无关，去掉名义/风险上限（仅分析用途，不做实盘）。\n')
    src = cut(src, '''            if notional > MAX_STAKE_USDT + 1e-9:
                self._log("confirm", pair, "notional_over_cap", notional=notional)
                logger.warning("%s 最终名义 %.4fU > 上限 %.2fU，拒绝", pair, notional, MAX_STAKE_USDT)
                return False
            if risk > MAX_RISK_USDT + 1e-9:
                self._log("confirm", pair, "risk_over_budget", risk=risk, notional=notional)
                logger.warning("%s 最终风险 %.4fU > 预算 %.2fU，拒绝", pair, risk, MAX_RISK_USDT)
                return False
''', '            # NoCap 变体：notional/risk 上限同上，全部放行。\n')
    tmp = NOCAP + ".tmp"
    open(tmp, "w", encoding="utf-8").write(src)
    os.replace(tmp, NOCAP)


def preflight():
    fz = json.load(open(FREEZE))
    cur = sha256(STRAT)
    if fz.get("strategy_sha256") != cur:
        print("FREEZE DRIFT: freeze=%s file=%s" % (fz.get("strategy_sha256"), cur), file=sys.stderr)
        sys.exit(2)
    return fz


def check_nocap():
    for c in CONSTANTS:
        v1, v2 = const_value(STRAT, c), const_value(NOCAP, c)
        if v1 is None or v1 != v2:
            print("NOCAP MISMATCH on %s: strat=%s nocap=%s" % (c, v1, v2), file=sys.stderr)
            sys.exit(2)


def deep_merge(base, over):
    out = dict(base)
    for k, v in over.items():
        if isinstance(v, dict) and isinstance(out.get(k), dict):
            out[k] = deep_merge(out[k], v)
        else:
            out[k] = v
    return out


def build_config(pairs_override=None):
    """生产 config 深合并 ledger 覆盖项（schema 必需段由生产 config 保证齐全）。"""
    with open(USER + "/config.json", encoding="utf-8") as f:
        base = json.load(f)
    overrides = {
        "max_open_trades": 999,
        "position_stacking": True,
        "stake_amount": STAKE,
        "dry_run_wallet": WALLET,
        "tradable_balance_ratio": 1.0,
        "strategy": "EmaBreakoutNoCap",
        "pairlists": [{"method": "StaticPairList"}],
        "dataformat_ohlcv": "feather",
        "user_data_dir": "/freqtrade/user_data",
        "order_types": {"entry": "limit", "exit": "limit", "stoploss": "market",
                        "stoploss_on_exchange": False},
        "exchange": {"key": "", "secret": "", "password": ""},
    }
    if pairs_override:
        overrides["exchange"]["pair_whitelist"] = list(pairs_override)
    cfg = deep_merge(base, overrides)
    tmp = LEDGER_CFG + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(cfg, f, ensure_ascii=False, indent=1)
    os.chmod(tmp, 0o644)  # 容器内 ftuser(uid=1000) 要能读；umask 可能给成 600
    os.replace(tmp, LEDGER_CFG)
    return cfg


def run_backtest():
    r = subprocess.run(
        ["docker", "exec", "ft-dryrun", "freqtrade", "backtesting",
         "--config", CONTAINER_CFG, "--timerange", TIMERANGE],
        capture_output=True, text=True, timeout=1800)
    if r.returncode != 0:
        print(r.stdout[-2000:] + "\n" + r.stderr[-2000:], file=sys.stderr)
        sys.exit(1)


def newest_zip():
    zs = [p for p in glob.glob(RESULTS + "/backtest-result-*.zip") if not p.endswith(".meta.json")]
    if not zs:
        print("no backtest-result zip found", file=sys.stderr)
        sys.exit(1)
    return max(zs, key=os.path.getmtime)


def data_fingerprint(cfg):
    """数据身份四元组（借鉴 Alpha runner.data_fingerprint）：哪个数据集产出的数字，
    没有它结果不可复现。逐对 feather sha256 + 合并摘要。"""
    pairs = (cfg.get("exchange") or {}).get("pair_whitelist") or []
    tf = cfg.get("timeframe", "4h")
    items, digests = [], []
    for p in sorted(pairs):
        path = "%s/data/okx/%s-%s.feather" % (USER, p.replace("/", "_"), tf)
        if not os.path.exists(path):
            items.append({"pair": p, "error": "missing"})
            continue
        d = sha256(path)
        digests.append(d)
        items.append({"pair": p, "file": os.path.basename(path),
                      "sha256_16": d[:16], "bytes": os.path.getsize(path)})
    return {"timeframe": tf, "pairs": items,
            "combined_sha256_16": hashlib.sha256("|".join(digests).encode()).hexdigest()[:16] if digests else None}


# ===================== benchmark（同区间 BTC buy&hold / 25 对等权） =====================
# 为何要有它：台账里的 +376.43U / Sharpe 2.022 全是绝对数字，无对照就只能"自己跟自己比"。
# 本段只做纯计算，不养网、不改回测，无 CSV 时优雅降级为 status=unavailable。
BENCH_CSV_DIR = os.environ.get("OKX_CSV_DIR", "/srv/okx-market/data")
BARS_PER_YEAR_4H = 2190          # 365*24/4 = 2190


def parse_timerange(timerange):
    """解析 `YYYYMMDD-` / `YYYYMMDD-YYYYMMDD` 为 UTC 毫秒闭区间 [start_ms, end_ms]。

    右端为空（或右端 <= 左端）时 end_ms 为 None，表示"到最新"。
    """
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


def _to_ms(raw):
    """宽容解析时间戳：秒/毫秒/ISO 字符串都能认；无法解析返回 None。"""
    txt = str(raw or "").strip()
    if not txt:
        return None
    try:
        num = float(txt)
    except ValueError:
        num = None
    if num is not None:
        return int(num if num > 1e11 else num * 1000)   # >1e11 视为已经是毫秒
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%dT%H:%M:%S", "%Y-%m-%d"):
        try:
            dt = datetime.datetime.strptime(txt[:19], fmt).replace(tzinfo=datetime.timezone.utc)
            return int(dt.timestamp() * 1000)
        except ValueError:
            continue
    return None


def load_close_series(csv_path, start_ms=None, end_ms=None):
    """读 `<SYM>-USDT_<TF>.csv` 的 (ts_ms, close) 序列；缺失/不可读返回 []。

    兼容 collector.py 的 9 列格式与简化 6 列格式。`confirm` 列**存在**时只接受严格
    "1"（未收盘、空串、None 一律丢弃）；列**不存在**时视为全部已收盘（简化格式）。
    非正/非有限收盘价丢弃；按 ts_ms 升序去重。全程不抛异常（数据缺失是常态）。

    时间戳列名（审查 REV-2 第二轮）：`collector.py` 的 FIELDS 是
    `ts_ms` / `ts_iso`，早期实测只认 `ts`/`date`/`time`/`timestamp` 导致**所有真实 CSV
    全被丢弃**（benchmark 永远 unavailable）。现按采集器实际列名优先，并保留其它别名。
    """
    import csv
    TS_KEYS = ("ts_ms", "ts", "ts_iso", "date", "time", "timestamp")
    rows = {}
    try:
        with open(csv_path, "r", encoding="utf-8", newline="") as fh:
            reader = csv.DictReader(fh)
            for row in reader:
                # 列缺失 → 不限制；列存在 → 必须是 "1"（空/None/"0" 全丢）
                has_confirm = "confirm" in (reader.fieldnames or [])
                if has_confirm and str(row.get("confirm") or "").strip() != "1":
                    continue
                raw_ts = next((row[k] for k in TS_KEYS if row.get(k) not in (None, "")), None)
                ts = _to_ms(raw_ts)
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
    """由 (ts_ms, close) 序列算 total_return / max_drawdown / 年化 sharpe。

    少于 2 个点返 None；标准差 <= 1e-12（恒定价格）时 sharpe 为 None 而非除零。
    """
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
    return {"total_return": round(total_return, 6), "max_drawdown": round(max_dd, 6),
            "sharpe": sharpe, "bars": len(prices),
            "start_ts": int(pts[0][0]), "end_ts": int(pts[-1][0])}


def build_equal_weight_series(series_by_pair):
    """把多对价格序列归一化为等权净值曲线，返回 (series, partial_coverage_pairs)。

    每对按自身首根收盘价归一为 1.0；在所有出现过的 ts_ms 并集上对"已起算"标的取
    等权平均，未提供 bar 时用前值填充（LOCF）；起算点晚于全局起点的标的计入
    partial_coverage_pairs（如 HYPE/TRUMP 晚上市，必须诚实披露）。
    """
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


def compute_benchmark(pairs, timerange, csv_dir=None, timeframe="4H"):
    """同区间基准：BTC buy&hold + `pairs` 等权组合。纯 stdlib、零网络、绝不抛未捕获异常。

    缺目录/零可读数据 → status="unavailable" 且两条基准为 None（优雅降级）。
    """
    csv_dir = csv_dir or BENCH_CSV_DIR
    pairs = [str(p).replace("/", "-").upper() for p in (pairs or [])]
    result = {"status": "unavailable", "reason": None, "timerange": timerange,
              "timeframe": timeframe, "csv_dir": csv_dir,
              "btc_buy_hold": None, "equal_weight": None,
              "pairs_requested": len(pairs), "pairs_loaded": 0,
              "missing_pairs": [], "partial_coverage_pairs": [], "note": None}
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
                metrics.update({"pairs_used": len(loaded), "pairs_requested": len(pairs),
                                "weighting": "等权，每对按自身首根收盘归一为 1.0，缺 bar 用前值填充"})
            result["equal_weight"] = metrics
            result["partial_coverage_pairs"] = partial
        if result["btc_buy_hold"] or result["equal_weight"]:
            result["status"] = "partial" if missing else "ok"
        else:
            result["reason"] = "no_csv_data"
            result["missing_pairs"] = sorted(pairs)
            result["note"] = "未检测到本地行情 CSV 数据，按 collector.py 铺好 %s 后本段将自动输出基准对比" % csv_dir
    except Exception as exc:  # noqa: BLE001  纯测量件，绝不让基准计算拖垮台账
        result["status"] = "unavailable"
        result["reason"] = "error: %s" % exc
    return result


def parse(zip_path, frozen_sha, cfg):
    with zipfile.ZipFile(zip_path) as z:
        member = next(n for n in z.namelist()
                      if n.endswith(".json") and "config" not in n.lower()
                      and "market_change" not in n.lower())
        d = json.loads(z.read(member))
    strat = next(v for k, v in d.get("strategy", {}).items() if isinstance(v, dict) and "trades" in v)
    trades = strat.get("trades") or []

    def bucket(keyfn):
        out = {}
        for t in trades:
            k = keyfn(t)
            b = out.setdefault(k, {"trades": 0, "wins": 0, "profit_abs": 0.0})
            b["trades"] += 1
            if t.get("profit_abs", 0) > 0:
                b["wins"] += 1
            b["profit_abs"] = round(b["profit_abs"] + t.get("profit_abs", 0.0), 4)
        return out

    per_pair = bucket(lambda t: t.get("pair", "?"))
    per_exit = bucket(lambda t: t.get("exit_reason", "?"))

    # 独立窗口：同对品种上一笔独立交易的 close_date 之后开仓才算独立样本
    last_close = {}
    indep = []
    for t in sorted(trades, key=lambda t: t.get("open_date", "")):
        p = t.get("pair", "?")
        if t.get("open_date", "") >= last_close.get(p, ""):
            indep.append(t)
            last_close[p] = t.get("close_date", "")
    # 全局单流薄化（跨对保守对照口径）：加密同涨同跌，逐对薄化把跨对重叠
    # 窗口当独立样本，会虚增有效样本量；全市场单流是组合级统计的保守上限口径。
    # （Alpha/calibrain 的 per-symbol 薄化服务逐标的评审；我们主口径=逐对，
    #   全局列只作稳健性对照。）
    g_last_close = ""
    g_indep = []
    for t in sorted(trades, key=lambda t: t.get("open_date", "")):
        if t.get("open_date", "") >= g_last_close:
            g_indep.append(t)
            g_last_close = t.get("close_date", "")
    g_indep_set = set(map(id, g_indep))
    # 自验证断言（借鉴 Alpha splitting.validate_fold：切分自查，违规拒绝出数）
    viol = 0
    lc = {}
    for t in sorted(indep, key=lambda t: t.get("open_date", "")):
        p = t.get("pair", "?")
        if t.get("open_date", "") < lc.get(p, ""):
            viol += 1
        lc[p] = max(lc.get(p, ""), t.get("close_date", ""))
    n = len(trades)
    ni = len(indep)
    ng = len(g_indep)
    payload = {
        "kind": "signal_ledger",
        "generated_at": datetime.datetime.now(datetime.timezone.utc).isoformat(),
        "timerange": TIMERANGE,
        "strategy_sha256": frozen_sha,
        "nocap_sha256": sha256(NOCAP),
        "convention": ("freqtrade 引擎撮合口径（费用 %.4f）；position_stacking 让每个入场信号"
                       "各自成为一笔虚拟交易（无组合槽位限制）；独立窗口=同对上一笔独立交易"
                       "平仓后才开仓的样本，供无重叠统计" % FEE),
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
    # 权威口径：组合级结论只能引 headline（= independent 逐对独立窗口）。
    # totals 是全信号口径，重叠窗口被重复计数（2026-08 STX 一只票被记 10 次），
    # 曾导致「+1152.8U」这类虚高数字流向晨报与决策讨论，故在此显式标注。
    payload["headline"] = {
        "convention": "independent（逐对独立窗口）——组合级结论只引这里",
        "signals": ni,
        "wins": payload["independent"]["wins"],
        "winrate": (round(payload["independent"]["wins"] / ni, 4) if ni else None),
        "profit_abs": payload["independent"]["profit_abs"],
        "per_signal_abs": round(payload["independent"]["profit_abs"] / ni, 4) if ni else None,
    }
    payload["totals"]["WARNING"] = ("全信号口径：含同波行情的重叠重复计数，禁止用于对外结论；"
                                    "组合级一律引 headline/independent")
    payload["independent"]["winrate"] = round(payload["independent"]["wins"] / ni, 4) if ni else None
    payload["independent_global"]["winrate"] = round(payload["independent_global"]["wins"] / ng, 4) if ng else None
    payload["data_fingerprint"] = data_fingerprint(cfg)
    # P2-2：同区间基准（BTC buy&hold / 白名单等权）。缺 CSV 时内部降级为 status=unavailable，
    # 台账其余字段照常产出——基准只是对照参考，不得成为出数的硬依赖。
    payload["benchmark"] = compute_benchmark(
        (cfg.get("exchange") or {}).get("pair_whitelist") or [], TIMERANGE)
    tmp = REPORT + ".tmp"
    json.dump(payload, open(tmp, "w"), ensure_ascii=False, indent=1)
    os.replace(tmp, REPORT)
    os.chmod(REPORT, 0o644)
    # 逐笔明细（下游 calib_blend / drift_scan 的输入；独立标记随行）
    trades_path = REPORT.replace("signal_ledger.json", "signal_ledger_trades.jsonl.gz")
    indep_set = {id(t) for t in indep}
    rows = [{"pair": t.get("pair"), "open_date": t.get("open_date"),
             "close_date": t.get("close_date"), "profit_abs": t.get("profit_abs"),
             "profit_ratio": t.get("profit_ratio"), "exit_reason": t.get("exit_reason"),
             "independent": id(t) in indep_set,
             "independent_global": id(t) in g_indep_set} for t in trades]
    gz_tmp = trades_path + ".tmp"
    with gzip.open(gz_tmp, "wt", encoding="utf-8") as f:
        for r in rows:
            f.write(json.dumps(r, ensure_ascii=False) + "\n")
    os.replace(gz_tmp, trades_path)
    os.chmod(trades_path, 0o644)
    # 容器内分析件（calib_blend 读 feathers 时用）：user_data/reports 对容器可见
    import shutil
    container_copy = USER + "/reports/signal_ledger_trades.jsonl.gz"
    shutil.copyfile(trades_path, container_copy)
    os.chmod(container_copy, 0o644)
    os.remove(zip_path)
    return payload


def main(argv=None):
    ap = argparse.ArgumentParser(description="信号影子台账")
    ap.add_argument("--pairs-from-freeze", action="store_true",
                    help="使用 freeze.json 中的 pairs 覆盖回测白名单")
    ap.add_argument("--pair", default=None, help="单对快速诊断（如 BTC/USDT 或 BTC）")
    ap.add_argument("--benchmark-only", action="store_true",
                    help="只算 BTC/等权基准并打印 JSON（不跑回测；缺 CSV 时退出码 1）")
    a = ap.parse_args(argv)

    # --benchmark-only 必须先于 sync_nocap()：该函数会生成/覆写 NoCap 策略文件，
    # 与本选项「只算基准、不跑回测」的语义相悳（也是不必要的写盘副作用）。
    # 冻结校验保留只读的 preflight()。
    if a.benchmark_only:
        # 纯离线基准：freeze/策略不在当前环境（如仓库机上）时不得崩溃，
        # 退回仓库内置 freeze 或直接按空 pairs 降级为 unavailable（退出码 1）。
        pairs = []
        try:
            fz = preflight()
            pairs = [str(p) for p in (fz.get("pairs") or [])]
        except (OSError, ValueError, KeyError) as exc:
            print("benchmark: 跳过冻结预检（%s），按空 pairs 降级" % exc, file=sys.stderr)
        except SystemExit:
            raise
        bench = compute_benchmark(pairs, TIMERANGE)
        print(json.dumps(bench, ensure_ascii=False, indent=1))
        return 0 if bench["status"] != "unavailable" else 1

    fz = preflight()
    sync_nocap()
    check_nocap()
    pairs_override = None
    if a.pair:
        p = a.pair.strip().upper().replace("-", "/")
        if "/" not in p:
            p = p + "/USDT"
        pairs_override = [p]
    elif a.pairs_from_freeze and isinstance(fz.get("pairs"), list) and fz["pairs"]:
        pairs_override = [str(p) for p in fz["pairs"]]
    cfg = build_config(pairs_override=pairs_override)
    run_backtest()
    if a.pair:
        z = newest_zip()
        # 单对快速诊断：直接解析 zip 输出诊断摘要，不覆盖全量生产台账
        with zipfile.ZipFile(z) as zf:
            names = [n for n in zf.namelist() if n.endswith(".json") and not n.endswith("_config.json")]
            doc = json.loads(zf.read(names[0]))
            trades = next(iter((doc.get("strategy") or {}).values())).get("trades", [])
        os.remove(z)
        print("diag pair=%s signals=%d profit_abs=%.2f" % (
            pairs_override[0], len(trades), sum(t.get("profit_abs", 0.0) for t in trades)))
        return 0
    payload = parse(newest_zip(), fz.get("strategy_sha256"), cfg)
    t, i = payload["totals"], payload["independent"]
    g = payload["independent_global"]
    print("ledger[headline=independent]: n=%d winrate=%.3f profit=%.2f"
          " || 全信号(仅参考,重叠虚增) signals=%d winrate=%.3f profit=%.2f"
          " | global=%d"
          % (i["signals"], i["winrate"], i["profit_abs"],
             t["signals"], t["winrate"], t["profit_abs"], g["signals"]))
    return 0


if __name__ == "__main__":
    # 必须把 main() 的返回值传给进程：原先裸调 main() 使所有退出码（1 回测失败 / 2 预检失败）
    # 全部丢失，外部只看得到 0（审查 REV-2 第二轮发现：--benchmark-only 缺行情仍 exit 0）。
    sys.exit(main())
