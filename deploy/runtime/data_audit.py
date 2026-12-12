#!/usr/bin/env python3
"""数据体检 + 最小可下单额核查（"数字好得离谱，先怀疑自己的数据"）。

只读：本地 OKX 4H CSV + OKX 公开接口 + 冻结配置。不写行情、不下单、不改配置。
输出：
  /srv/ft-dryrun/reports/data_audit.json   结构化结果（被日报引用）
  /srv/ft-dryrun/reports/suspects.jsonl    人工桶：每条可疑读数一行
退出码恒为 0：诊断失败不该打断定时器。
"""
import csv
import json
import os
import urllib.request
from datetime import datetime, timezone

DATA = "/srv/okx-market/data"
CONFIG = "/srv/ft-dryrun/user_data/config.json"
OUT = "/srv/ft-dryrun/reports/data_audit.json"
CONFIG_PATH = "/srv/ft-dryrun/user_data/config.json"
FREEZE_PATH = "/srv/ft-dryrun/freeze.json"
SUSPECTS = "/srv/ft-dryrun/reports/suspects.jsonl"
HEADERS = {"User-Agent": "okx-data-audit/0.1"}

STEP = 14400000  # 行情库时间戳为毫秒
STALE_HOURS = 8.0
BIG_MOVE = 0.25
PRICE_DIV = 0.005   # 同根 K 线收盘价容差（不是活价差）
ZV_MOVE = 0.01
MAX_STAKE = 4.0     # config.json 缺失时的兜底默认值（与冻结 MAX_STAKE_USDT=4.00 一致；
                    # 正常运行时由 pairs_from_config() 从 config.json 覆盖）
RESERVE = 1.05 / 0.97
RECENT_BARS = 42      # 只有近 42 根（约 7 天）的异常才进人工桶
EXTREME_MOVE = 0.5   # 超过 50% 的单根波动算硬异常


def get(url):
    with urllib.request.urlopen(urllib.request.Request(url, headers=HEADERS), timeout=15) as r:
        return json.load(r)


def load_csv(sym):
    p = os.path.join(DATA, "%s-USDT_4H.csv" % sym)
    if not os.path.exists(p):
        return None
    out = []
    with open(p) as f:
        rd = csv.reader(f)
        next(rd, None)
        for row in rd:
            if len(row) < 9:
                continue
            try:
                out.append((int(row[0]), float(row[2]), float(row[3]), float(row[4]),
                            float(row[5]), float(row[6]), row[8]))
            except ValueError:
                continue
    return out


def pairs_from_config():
    global MAX_STAKE
    try:
        cfg = json.load(open(CONFIG))
        wl = cfg.get("exchange", {}).get("pair_whitelist", [])
        syms = [w.split("/")[0] for w in wl]
        sa = cfg.get("stake_amount")
        if isinstance(sa, (int, float)) and sa > 0:
            MAX_STAKE = float(sa)
        return syms
    except Exception:
        return []


def config_drift(findings, add):
    """配置文件必须与 freeze.json 记录的 sha256 一致；不一致 = 冻结被破坏（硬发现）。"""
    import hashlib
    try:
        raw = open(CONFIG_PATH, "rb").read()
        now = hashlib.sha256(raw).hexdigest()
        frozen = json.load(open(FREEZE_PATH)).get("config_sha256")
    except Exception as e:
        add("__system__", "freeze_check_error", {"error": str(e)})
        return None
    if frozen and frozen != now:
        add("__system__", "config_drift", {"expected": frozen, "actual": now})
    return now


def strategy_drift(findings, add):
    """策略文件必须与 freeze.json 记录的 sha256 一致；不一致 = 生产版本被改（硬发现）。

    与 config_drift 同理：只报不改。策略哈希变化可能来自合法上线，但那也必须
    先更新 freeze.json —— 否则"冻结"二字就没有意义。
    """
    import hashlib
    try:
        f = json.load(open(FREEZE_PATH))
        frozen = f.get("strategy_sha256")
        path = f.get("strategy_path") or next(
            (p for p in (os.path.join(os.path.dirname(CONFIG_PATH), "strategies", "EmaBreakout.py"),
                         "/srv/ft-dryrun/user_data/strategies/EmaBreakout.py") if os.path.exists(p)), None)
        if not path:
            add("__system__", "freeze_check_error", {"error": "找不到策略文件"})
            return None
        now = hashlib.sha256(open(path, "rb").read()).hexdigest()
    except Exception as e:
        add("__system__", "freeze_check_error", {"error": str(e)})
        return None
    if frozen and frozen != now:
        add("__system__", "strategy_drift",
            {"expected": frozen, "actual": now, "path": path,
             "detail": "策略文件与冻结记录不一致"})
    return now


def main():
    symbols = pairs_from_config()
    now = datetime.now(timezone.utc)
    findings = []
    per_pair = {}

    def add(sym, reason, detail):
        findings.append({"pair": sym, "reason": reason, **detail})

    rec_cfg = config_drift(findings, add)
    rec_stg = strategy_drift(findings, add)

    for sym in symbols:
        rows = load_csv(sym)
        rec = {"rows": 0, "gaps": 0, "invalid": 0, "dup": 0, "lag_hours": None,
               "big_moves": 0, "zero_vol_moves": 0, "price_divergence_pct": None,
               "min_stake_u": None, "tradable_at_stake": None}
        if rows is None:
            rec["error"] = "csv_missing"
            per_pair[sym] = rec
            add(sym, "csv_missing", {"detail": "%s/%s-USDT_4H.csv 不存在" % (DATA, sym)})
            continue
        confirmed = [r for r in rows if r[6] == "1"]
        rec["rows"] = len(confirmed)
        if not confirmed:
            per_pair[sym] = rec
            add(sym, "no_confirmed_bars", {})
            continue

        seen, prev = set(), None
        for r in confirmed:
            ts = r[0]
            if ts in seen:
                rec["dup"] += 1
            seen.add(ts)
            if prev is not None and ts - prev != STEP:
                rec["gaps"] += 1
            prev = ts

        recent_from = int(now.timestamp() * 1000) - RECENT_BARS * STEP
        prev_c = None
        findings_before = len(findings)
        for r in confirmed:
            ts, o, h, l, c, v, _ = r
            if h < l or min(o, h, l, c) <= 0 or not (l - 1e-12 <= c <= h + 1e-12):
                rec["invalid"] += 1
            if prev_c and prev_c > 0:
                move = abs(c / prev_c - 1.0)
                if move > BIG_MOVE:
                    rec["big_moves"] += 1
                    if ts < recent_from:
                        rec["historical_big_moves"] = rec.get("historical_big_moves", 0) + 1
                        prev_c = c
                        continue          # 历史异常只计数，不进人工桶
                    add(sym, "suspect_move", {"ts": ts,
                        "iso": datetime.fromtimestamp(ts / 1000.0, timezone.utc).isoformat(),
                        "move_pct": round(move * 100, 2), "prev_close": prev_c, "close": c,
                        "severity": "extreme" if move > EXTREME_MOVE else "watch"})
                if v == 0 and move > ZV_MOVE:
                    rec["zero_vol_moves"] += 1
                    add(sym, "zero_volume_move", {"ts": ts, "move_pct": round(move * 100, 3)})
            prev_c = c

        last_ts, last_close = confirmed[-1][0], confirmed[-1][4]
        lag = (now.timestamp() - last_ts / 1000.0) / 3600.0 - 4.0
        rec["lag_hours"] = round(lag, 2)
        if lag > STALE_HOURS:
            add(sym, "stale_data", {"lag_hours": round(lag, 2),
                "last_bar": datetime.fromtimestamp(last_ts / 1000.0, timezone.utc).isoformat()})
        if rec["invalid"]:
            add(sym, "invalid_bars", {"count": rec["invalid"]})
        if rec["gaps"]:
            add(sym, "gaps", {"count": rec["gaps"]})
        if rec["dup"]:
            add(sym, "duplicate_bars", {"count": rec["dup"]})

        try:
            tk = get("https://www.okx.com/api/v5/market/ticker?instId=%s-USDT" % sym)["data"][0]
            live = float(tk["last"])
            rec["live_last"] = live
            # 活价只作参考（盘中会自然偏离收盘价），不参与判定
            rec["live_vs_close_pct"] = round(abs(last_close / live - 1.0) * 100, 3) if live else None
            # 数据正确性检查：拿“同一根已收盘 K 线”在交易所的收盘价比，而不是把收盘价跟当前 tick 比
            hc = get("https://www.okx.com/api/v5/market/history-candles?instId=%s-USDT&bar=4H&limit=8" % sym)["data"]
            em = {int(rr[0]): float(rr[4]) for rr in hc}
            exch_close = em.get(int(last_ts))
            if exch_close:
                div = abs(last_close / exch_close - 1.0)
                rec["price_divergence_pct"] = round(div * 100, 4)
                if div > PRICE_DIV:
                    add(sym, "price_divergence", {"csv_close": last_close,
                                                  "exchange_close": exch_close,
                                                  "pct": round(div * 100, 4)})
            else:
                rec["price_divergence_pct"] = None
                rec["note"] = "该根 K 线不在交易所返回窗口内"
            ins = get("https://www.okx.com/api/v5/public/instruments?instType=SPOT&instId=%s-USDT" % sym)["data"][0]
            minsz = float(ins["minSz"])
            ft_min = minsz * live * RESERVE
            rec["minSz"] = ins["minSz"]
            rec["min_stake_u"] = round(ft_min, 4)
            rec["tradable_at_stake"] = bool(ft_min <= MAX_STAKE + 1e-9)
            if not rec["tradable_at_stake"]:
                add(sym, "not_tradable_at_stake", {"minSz": ins["minSz"], "live": live,
                    "min_stake_u": round(ft_min, 4), "stake": MAX_STAKE,
                    "price_needed": round(MAX_STAKE / (minsz * RESERVE), 6)})
        except Exception as e:
            rec["live_error"] = "%s: %s" % (type(e).__name__, str(e)[:60])

        per_pair[sym] = rec

    counts = {}
    for f in findings:
        counts[f["reason"]] = counts.get(f["reason"], 0) + 1
    hard_keys = ("stale_data", "price_divergence", "invalid_bars", "gaps", "csv_missing",
                 "no_confirmed_bars", "duplicate_bars", "config_drift", "strategy_drift",
                 "freeze_check_error")
    status = "OK" if not findings else ("WATCH" if not any(k in hard_keys for k in counts) else "SUSPECT")

    rep = {"generated_at": now.strftime("%Y-%m-%dT%H:%M:%SZ"),
           "sources": {"csv_dir": DATA, "ticker": "www.okx.com/api/v5/market/ticker",
                       "instruments": "www.okx.com/api/v5/public/instruments"},
           "thresholds": {"stale_hours": STALE_HOURS, "big_move": BIG_MOVE,
                          "price_divergence": PRICE_DIV, "reserve_factor": round(RESERVE, 4),
                          "max_stake": MAX_STAKE},
           "config_sha256_now": rec_cfg,
           "strategy_sha256_now": rec_stg,
           "pairs": per_pair, "finding_counts": counts, "findings": findings, "status": status,
           "note": "不改动任何数据；not_tradable_at_stake / suspect_move 进人工桶，处理需签字"}
    os.makedirs(os.path.dirname(OUT), exist_ok=True)
    with open(OUT, "w") as f:
        json.dump(rep, f, ensure_ascii=False, indent=2)
    if findings:
        # 人工桶 = 当前待办快照（每次重写）；历史留在 data_audit.json 与日志里
        with open(SUSPECTS, "w") as f:
            for item in findings:
                f.write(json.dumps({"ts": rep["generated_at"], **item}, ensure_ascii=False) + "\n")

    print("DATA_AUDIT status=%s pairs=%d findings=%d counts=%s"
          % (status, len(per_pair), len(findings),
             json.dumps(counts, ensure_ascii=False) if counts else "{}"))
    for r, v in sorted(per_pair.items()):
        print("  %-5s rows=%-6d gaps=%-2d inv=%-2d lag=%-6s div=%-7s min_stake=%-8s tradable=%s"
              % (r, v.get("rows", 0), v.get("gaps", 0), v.get("invalid", 0),
                 v.get("lag_hours"), v.get("price_divergence_pct"),
                 v.get("min_stake_u"), v.get("tradable_at_stake")))


if __name__ == "__main__":
    main()
