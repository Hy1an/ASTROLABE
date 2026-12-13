#!/usr/bin/env python3
"""多交易所现货 K 线采集器（默认 OKX，支持 Binance / Bybit；纯标准库）。

仅拉取已收盘 K 线，向后翻页补齐历史并增量合并，校验连续性后原子写盘。
无论上游交易所命名如何，本地 CSV 统一为 <BASE>-<QUOTE>_<BAR>.csv 标准格式，
使下游 data_sync.py 与 data_audit.py 无需区分上游格式。

  full backfill : collector.py --exchange okx --inst BTC-USDT --bar 4H --start 2019-01-01
  incremental   : collector.py --exchange binance --inst BTC/USDT --bar 4H --incremental
"""
import argparse
import csv
import datetime as dt
import json
import os
import sys
import time
import urllib.parse
import urllib.request

EXCHANGE_BASE = {
    "okx": "https://www.okx.com",
    "binance": "https://api.binance.com",
    "bybit": "https://api.bybit.com",
}
BASE = EXCHANGE_BASE["okx"]
UA = "astrolabe-market-collector/0.2 (personal research; contact: local)"
FIELDS = ["ts_ms", "ts_iso", "open", "high", "low", "close",
          "vol_base", "vol_quote", "confirm"]
BAR_MS = {"1H": 3600_000, "2H": 7200_000, "4H": 14400_000, "1D": 86400_000}
BAR_BINANCE = {"1H": "1h", "2H": "2h", "4H": "4h", "1D": "1d"}
BAR_BYBIT = {"1H": "60", "2H": "120", "4H": "240", "1D": "D"}
HOME = "/srv/okx-market"
LOOKBACK_BARS = 200


def _split_symbol(raw):
    s = str(raw or "").strip().upper()
    for sep in ("/", "-", "_"):
        if sep in s:
            b, q = s.split(sep, 1)
            return b.strip(), q.strip()
    for q in ("USDT", "USDC", "FDUSD", "BUSD", "BTC", "ETH"):
        if len(s) > len(q) and s.endswith(q):
            return s[: -len(q)], q
    return s, "USDT"


def format_symbol(raw, exchange="okx"):
    ex = str(exchange or "okx").strip().lower()
    base, quote = _split_symbol(raw)
    if ex == "okx":
        return "%s-%s" % (base, quote)
    return "%s%s" % (base, quote)


def csv_stem(raw):
    base, quote = _split_symbol(raw)
    return "%s-%s" % (base, quote)


def http_json(path, params=None, retries=4, timeout=25, base_url=None, exchange="okx"):
    ex = str(exchange or "okx").strip().lower()
    root = base_url or EXCHANGE_BASE.get(ex, BASE)
    q = urllib.parse.urlencode({k: v for k, v in (params or {}).items() if v is not None})
    url = "%s%s%s" % (root, path, ("?" + q) if q else "")
    last = None
    for attempt in range(retries):
        try:
            req = urllib.request.Request(
                url, headers={"User-Agent": UA, "Accept": "application/json"})
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                doc = json.load(resp)
            if ex == "okx":
                if doc.get("code") != "0":
                    raise RuntimeError("okx code=%s msg=%s" % (doc.get("code"), doc.get("msg")))
                return doc.get("data") or []
            if ex == "bybit":
                if int(doc.get("retCode", -1)) != 0:
                    raise RuntimeError("bybit retCode=%s msg=%s" % (doc.get("retCode"), doc.get("retMsg")))
                return doc.get("result") or {}
            # Binance: list / dict（报错时返回 {"code": <int>, "msg": ...}）
            if isinstance(doc, dict) and "code" in doc and "symbol" not in doc and "symbols" not in doc:
                raise RuntimeError("binance code=%s msg=%s" % (doc.get("code"), doc.get("msg")))
            return doc
        except Exception as exc:  # noqa: BLE001 - retry any transport/parse error
            last = exc
            if attempt == retries - 1:
                break
            time.sleep(1.5 * (attempt + 1))
    raise RuntimeError("request failed: %s %s" % (url, last))


def iso(ms):
    return dt.datetime.fromtimestamp(int(ms) / 1000, dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def fetch(inst, bar, stop_ms, max_pages, pause, exchange="okx"):
    """Return ({ts_ms: row}, pages) walking backwards until stop_ms (or no data)."""
    ex = str(exchange or "okx").strip().lower()
    if ex == "okx":
        return _fetch_okx(inst, bar, stop_ms, max_pages, pause)
    if ex == "binance":
        return _fetch_binance(inst, bar, stop_ms, max_pages, pause)
    if ex == "bybit":
        return _fetch_bybit(inst, bar, stop_ms, max_pages, pause)
    raise ValueError("不支持的交易所: %s" % exchange)


def _fetch_okx(inst, bar, stop_ms, max_pages, pause):
    sym = format_symbol(inst, "okx")
    rows = {}
    for r in http_json("/api/v5/market/candles",
                       {"instId": sym, "bar": bar, "limit": 300}, exchange="okx"):
        rows[int(r[0])] = r
    after = None
    pages = 0
    while pages < max_pages:
        data = http_json("/api/v5/market/history-candles",
                         {"instId": sym, "bar": bar, "limit": 100, "after": after}, exchange="okx")
        if not data:
            break
        for r in data:
            rows[int(r[0])] = r
        pages += 1
        oldest = int(data[-1][0])
        if oldest <= stop_ms or after == oldest:
            break
        after = oldest
        time.sleep(pause)
        if pages % 20 == 0:
            print("  ...page %d oldest=%s rows=%d" % (pages, iso(oldest), len(rows)), flush=True)
    return rows, pages + 1


def _fetch_binance(inst, bar, stop_ms, max_pages, pause):
    sym = format_symbol(inst, "binance")
    interval = BAR_BINANCE[bar]
    rows = {}
    end_ms = None
    pages = 0
    while pages < max_pages:
        params = {"symbol": sym, "interval": interval, "limit": 1000}
        if end_ms is not None:
            params["endTime"] = end_ms
        data = http_json("/api/v3/klines", params, exchange="binance")
        if not data:
            break
        for r in data:
            rows[int(r[0])] = r
        pages += 1
        oldest = int(data[0][0])
        if oldest <= stop_ms or len(data) < 1000:
            break
        next_end = oldest - 1
        if next_end == end_ms:
            break
        end_ms = next_end
        time.sleep(pause)
        if pages % 20 == 0:
            print("  ...page %d oldest=%s rows=%d" % (pages, iso(oldest), len(rows)), flush=True)
    return rows, pages


def _fetch_bybit(inst, bar, stop_ms, max_pages, pause):
    sym = format_symbol(inst, "bybit")
    interval = BAR_BYBIT[bar]
    rows = {}
    end_ms = None
    pages = 0
    while pages < max_pages:
        params = {"category": "spot", "symbol": sym, "interval": interval, "limit": 1000}
        if end_ms is not None:
            params["end"] = end_ms
        res = http_json("/v5/market/kline", params, exchange="bybit")
        data = res.get("list") or [] if isinstance(res, dict) else []
        if not data:
            break
        for r in data:
            rows[int(r[0])] = r
        pages += 1
        oldest = min(int(r[0]) for r in data)
        if oldest <= stop_ms or len(data) < 1000:
            break
        next_end = oldest - 1
        if next_end == end_ms:
            break
        end_ms = next_end
        time.sleep(pause)
        if pages % 20 == 0:
            print("  ...page %d oldest=%s rows=%d" % (pages, iso(oldest), len(rows)), flush=True)
    return rows, pages


def load_existing(path):
    out = {}
    if not os.path.exists(path):
        return out
    with open(path, newline="", encoding="utf-8") as fh:
        for row in csv.DictReader(fh):
            out[int(row["ts_ms"])] = row
    return out


def normalise(raw_rows, exchange="okx", bar="4H", now_ms=None):
    ex = str(exchange or "okx").strip().lower()
    step = BAR_MS.get(bar, 14400_000)
    cur_ms = int(time.time() * 1000) if now_ms is None else int(now_ms)
    out = {}
    for ts, r in raw_rows.items():
        ts_i = int(ts)
        if ex == "okx":
            if len(r) < 9 or str(r[8]) != "1":
                continue
            out[ts_i] = {"ts_ms": ts_i, "ts_iso": iso(ts_i), "open": r[1], "high": r[2],
                         "low": r[3], "close": r[4], "vol_base": r[5],
                         "vol_quote": r[7], "confirm": "1"}
        elif ex == "binance":
            # [open_time, open, high, low, close, vol_base, close_time, vol_quote, ...]
            if len(r) < 8:
                continue
            close_time = int(r[6])
            if close_time > cur_ms:
                continue
            out[ts_i] = {"ts_ms": ts_i, "ts_iso": iso(ts_i), "open": r[1], "high": r[2],
                         "low": r[3], "close": r[4], "vol_base": r[5],
                         "vol_quote": r[7], "confirm": "1"}
        elif ex == "bybit":
            # [startTime, open, high, low, close, volume, turnover]
            if len(r) < 7 or (ts_i + step) > cur_ms:
                continue
            out[ts_i] = {"ts_ms": ts_i, "ts_iso": iso(ts_i), "open": r[1], "high": r[2],
                         "low": r[3], "close": r[4], "vol_base": r[5],
                         "vol_quote": r[6], "confirm": "1"}
    return out


def fetch_instrument_snapshot(inst, exchange="okx"):
    ex = str(exchange or "okx").strip().lower()
    sym = format_symbol(inst, ex)
    if ex == "okx":
        return http_json("/api/v5/public/instruments",
                         {"instType": "SPOT", "instId": sym}, exchange="okx")
    if ex == "binance":
        return http_json("/api/v3/exchangeInfo", {"symbol": sym}, exchange="binance")
    if ex == "bybit":
        return http_json("/v5/market/instruments-info",
                         {"category": "spot", "symbol": sym}, exchange="bybit")
    return {}


def validate(rows, bar):
    ts = sorted(rows)
    step = BAR_MS[bar]
    gaps, bad = [], []
    for i in range(1, len(ts)):
        d = ts[i] - ts[i - 1]
        if d != step:
            gaps.append((iso(ts[i - 1]), iso(ts[i]), d // step))
    for t in ts:
        r = rows[t]
        try:
            o, h, l, c = (float(r["open"]), float(r["high"]),
                          float(r["low"]), float(r["close"]))
        except Exception:
            bad.append((iso(t), "non-numeric"))
            continue
        if not all(x == x and x not in (float("inf"), float("-inf")) for x in (o, h, l, c)):
            bad.append((iso(t), "non-finite"))
        elif h < max(o, c) or l > min(o, c) or l <= 0:
            bad.append((iso(t), "ohlc-invalid"))
    return {"rows": len(ts),
            "first": iso(ts[0]) if ts else None,
            "last": iso(ts[-1]) if ts else None,
            "gaps": len(gaps), "gap_sample": gaps[:5],
            "invalid": len(bad), "invalid_sample": bad[:5]}


def write_atomic(path, rows):
    tmp = path + ".tmp"
    ts = sorted(rows)
    with open(tmp, "w", newline="", encoding="utf-8") as fh:
        w = csv.DictWriter(fh, fieldnames=FIELDS)
        w.writeheader()
        for t in ts:
            w.writerow(rows[t])
    os.replace(tmp, path)


def collect_one(inst, bar, start, incremental, max_pages, pause, home, exchange="okx"):
    ex = str(exchange or "okx").strip().lower()
    stem = csv_stem(inst)
    floor_ms = int(dt.datetime.strptime(start, "%Y-%m-%d")
                   .replace(tzinfo=dt.timezone.utc).timestamp() * 1000)
    data_dir = os.path.join(home, "data")
    meta_dir = os.path.join(home, "meta")
    os.makedirs(data_dir, exist_ok=True)
    os.makedirs(meta_dir, exist_ok=True)
    marker = os.path.join(data_dir, ".source_exchange")
    if os.path.isfile(marker):
        prev_ex = open(marker, "r", encoding="utf-8").read().strip().lower()
        if prev_ex and prev_ex != ex:
            raise RuntimeError(
                "目录 %s 已记录来源交易所 %s，拒绝混入 %s 行情（请使用独立 --home）"
                % (data_dir, prev_ex, ex)
            )
    csv_path = os.path.join(data_dir, "%s_%s.csv" % (stem, bar))

    old = load_existing(csv_path)
    stop_ms = floor_ms
    if incremental and old:
        stop_ms = max(floor_ms, max(old) - LOOKBACK_BARS * BAR_MS[bar])

    print("[%s] [%s] %s %s mode=%s stop_at=%s"
          % (iso(int(time.time() * 1000)), ex, stem, bar,
             "incremental" if incremental else "backfill", iso(stop_ms)), flush=True)
    raw, pages = fetch(inst, bar, stop_ms, max_pages, pause, exchange=ex)
    fresh = normalise(raw, exchange=ex, bar=bar)
    merged = {int(k): v for k, v in old.items()}
    merged.update(fresh)
    merged = {t: v for t, v in merged.items() if t >= floor_ms}
    print("  fetched=%d closed=%d existing=%d merged=%d pages=%d"
          % (len(raw), len(fresh), len(old), len(merged), pages), flush=True)

    stats = validate(merged, bar)
    write_atomic(csv_path, merged)
    if not os.path.isfile(marker):
        tmp_m = marker + ".tmp"
        with open(tmp_m, "w", encoding="utf-8") as fh:
            fh.write(ex + "\n")
        os.replace(tmp_m, marker)

    snap = {"captured_utc": iso(int(time.time() * 1000)), "exchange": ex,
            "instId": format_symbol(inst, ex), "stem": stem,
            "instruments": fetch_instrument_snapshot(inst, exchange=ex)}
    snap_name = ("instruments_%s_%s.json" % (dt.date.today().isoformat(), stem)
                 if ex == "okx"
                 else "instruments_%s_%s_%s.json" % (ex, dt.date.today().isoformat(), stem))
    snap_path = os.path.join(meta_dir, snap_name)
    with open(snap_path, "w", encoding="utf-8") as fh:
        json.dump(snap, fh, ensure_ascii=False, indent=1)

    report = dict(stats, exchange=ex, inst=stem, bar=bar, pages=pages, csv=csv_path,
                  snapshot=snap_path, status="ok" if stats["invalid"] == 0 else "warning")
    print("RESULT " + json.dumps(report, ensure_ascii=False), flush=True)
    return 0 if stats["invalid"] == 0 else 2


def parse_insts(inst=None, insts=None):
    out = []
    if inst:
        out.append(inst.strip())
    for raw in (insts or []):
        for part in str(raw).split(","):
            p = part.strip()
            if p and p not in out:
                out.append(p)
    return out


def _load_config_targets(config_path):
    with open(config_path, "r", encoding="utf-8") as fh:
        doc = json.load(fh)
    ex_cfg = doc.get("exchange") or {}
    ex_name = str(ex_cfg.get("name") or "").strip().lower()
    wl = ex_cfg.get("pair_whitelist") or []
    return ex_name, [str(p).strip() for p in wl if str(p).strip()]


def main(argv=None):
    default_ex = os.environ.get("ASTROLABE_EXCHANGE", "okx").strip().lower() or "okx"
    ap = argparse.ArgumentParser()
    ap.add_argument("--exchange", default=None, choices=sorted(EXCHANGE_BASE),
                    help="数据源交易所（默认从 config.json / ASTROLABE_EXCHANGE / okx 解析）")
    ap.add_argument("--config", default=None, help="可选 Freqtrade config.json 路径（自动读取 exchange 与 pair_whitelist）")
    ap.add_argument("--inst", default=None)
    ap.add_argument("--insts", nargs="+", default=None, help="批量交易对列表（空格或逗号分隔）")
    ap.add_argument("--bar", default="4H", choices=sorted(BAR_MS))
    ap.add_argument("--start", default="2019-01-01")
    ap.add_argument("--incremental", action="store_true")
    ap.add_argument("--max-pages", type=int, default=400)
    ap.add_argument("--pause", type=float, default=0.15)
    ap.add_argument("--home", default=HOME)
    a = ap.parse_args(argv)

    cfg_ex, cfg_pairs = ("", [])
    if a.config:
        cfg_ex, cfg_pairs = _load_config_targets(a.config)

    exchange = a.exchange or cfg_ex or default_ex
    if exchange not in EXCHANGE_BASE:
        ap.error("unsupported exchange: %s" % exchange)

    targets = parse_insts(a.inst, a.insts) or cfg_pairs
    if not targets:
        ap.error("must specify --inst, --insts or --config with pair_whitelist")

    worst_rc = 0
    for idx, inst in enumerate(targets):
        try:
            rc = collect_one(inst, a.bar, a.start, a.incremental, a.max_pages, a.pause, a.home, exchange=exchange)
        except Exception as exc:  # noqa: BLE001
            print("ERROR [%s] %s %s: %s" % (exchange, inst, a.bar, exc), file=sys.stderr, flush=True)
            rc = 1
        if rc > worst_rc:
            worst_rc = rc
        if idx + 1 < len(targets) and a.pause > 0:
            time.sleep(a.pause)
    return worst_rc


if __name__ == "__main__":
    sys.exit(main())
