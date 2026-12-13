#!/usr/bin/env python3
"""信号影子台账（shadow signal ledger —— I/O 适配与容器编排层）。

纯计算逻辑（时间区间、基准净值、独立窗口薄化、台账聚合）已抽离至
`ops/risk/ledger_calc.py`；本文件保留宿主编排、docker exec、zip 解析与落盘适配。

退出码：0=成功；1=回测失败；2=预检失败（冻结漂移/变体不一致）。
"""
import argparse
import glob
import gzip
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import zipfile

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from risk import ledger_calc as calc  # noqa: E402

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

BENCH_CSV_DIR = os.environ.get("MARKET_CSV_DIR") or os.environ.get("OKX_CSV_DIR") or "/srv/okx-market/data"
BARS_PER_YEAR_4H = calc.BARS_PER_YEAR_4H

# 向后兼容重导出（纯计算函数均在 risk/ledger_calc.py）
parse_timerange = calc.parse_timerange
_to_ms = calc.to_ms
load_close_series = calc.load_close_series
series_metrics = calc.series_metrics
build_equal_weight_series = calc.build_equal_weight_series


def compute_benchmark(pairs, timerange, csv_dir=None, timeframe="4H"):
    return calc.compute_benchmark(pairs, timerange, csv_dir=csv_dir or BENCH_CSV_DIR, timeframe=timeframe)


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
    """从冻结 EmaBreakout.py 生成 NoCap 分析变体（仅改类名 + 启用 NO_STAKE_CAP）。"""
    src = open(STRAT, encoding="utf-8").read()
    if "class EmaBreakoutNoCap" not in src and "NO_STAKE_CAP = False" in src:
        assert src.count("class EmaBreakout(") == 1, "anchor not unique: class EmaBreakout("
        assert src.count("NO_STAKE_CAP = False") == 1, "anchor not unique: NO_STAKE_CAP = False"
        src = src.replace("class EmaBreakout(", "class EmaBreakoutNoCap(", 1)
        src = src.replace("NO_STAKE_CAP = False", "NO_STAKE_CAP = True", 1)
    else:
        # 兼容旧版未解耦策略源码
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
    os.chmod(tmp, 0o644)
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
    """逐对 feather sha256 + 合并摘要（按配置交易所动态定位目录）。"""
    ex_cfg = cfg.get("exchange") or {}
    ex_name = str(ex_cfg.get("name") or os.environ.get("ASTROLABE_EXCHANGE") or "okx").strip().lower() or "okx"
    pairs = ex_cfg.get("pair_whitelist") or []
    tf = cfg.get("timeframe", "4h")
    items, digests = [], []
    for p in sorted(pairs):
        path = "%s/data/%s/%s-%s.feather" % (USER, ex_name, p.replace("/", "_"), tf)
        if not os.path.exists(path):
            items.append({"pair": p, "error": "missing"})
            continue
        d = sha256(path)
        digests.append(d)
        items.append({"pair": p, "file": os.path.basename(path),
                      "sha256_16": d[:16], "bytes": os.path.getsize(path)})
    return {
        "exchange": ex_name,
        "timeframe": tf,
        "pairs": items,
        "combined_sha256_16": hashlib.sha256("|".join(digests).encode()).hexdigest()[:16] if digests else None,
    }


def parse(zip_path, frozen_sha, cfg):
    with zipfile.ZipFile(zip_path) as z:
        member = next(n for n in z.namelist()
                      if n.endswith(".json") and "config" not in n.lower()
                      and "market_change" not in n.lower())
        d = json.loads(z.read(member))
    strat = next(v for k, v in d.get("strategy", {}).items() if isinstance(v, dict) and "trades" in v)
    trades = strat.get("trades") or []

    bench = compute_benchmark((cfg.get("exchange") or {}).get("pair_whitelist") or [], TIMERANGE)
    payload, rows = calc.aggregate_ledger(
        trades=trades,
        frozen_sha=frozen_sha,
        nocap_sha=sha256(NOCAP),
        timerange=TIMERANGE,
        fee=FEE,
        data_fp=data_fingerprint(cfg),
        benchmark=bench,
    )

    tmp = REPORT + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(payload, fh, ensure_ascii=False, indent=1)
    os.replace(tmp, REPORT)
    os.chmod(REPORT, 0o644)

    trades_path = REPORT.replace("signal_ledger.json", "signal_ledger_trades.jsonl.gz")
    gz_tmp = trades_path + ".tmp"
    with gzip.open(gz_tmp, "wt", encoding="utf-8") as f:
        for r in rows:
            f.write(json.dumps(r, ensure_ascii=False) + "\n")
    os.replace(gz_tmp, trades_path)
    os.chmod(trades_path, 0o644)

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

    if a.benchmark_only:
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
    sys.exit(main())
