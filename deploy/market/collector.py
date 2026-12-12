#!/usr/bin/env python3
"""OKX spot 4H kline collector. Standard library only.

Pulls closed candles only, paginates history-candles backwards, merges with
whatever is already on disk, validates continuity and writes atomically.

  full backfill : collector.py --inst BTC-USDT --bar 4H --start 2019-01-01
  incremental   : collector.py --inst BTC-USDT --bar 4H --incremental
"""
import argparse
import csv
import json
import os
import sys
import time
import datetime as dt
import urllib.parse
import urllib.request

BASE = "https://www.okx.com"
UA = "okx-market-collector/0.1 (personal research; contact: local)"
FIELDS = ["ts_ms", "ts_iso", "open", "high", "low", "close",
          "vol_base", "vol_quote", "confirm"]
BAR_MS = {"1H": 3600_000, "2H": 7200_000, "4H": 14400_000, "1D": 86400_000}
HOME = "/srv/okx-market"
LOOKBACK_BARS = 200


def http_json(path, params, retries=4, timeout=25):
    q = urllib.parse.urlencode({k: v for k, v in params.items() if v is not None})
    url = "%s%s?%s" % (BASE, path, q)
    last = None
    for attempt in range(retries):
        try:
            req = urllib.request.Request(
                url, headers={"User-Agent": UA, "Accept": "application/json"})
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                doc = json.load(resp)
            if doc.get("code") != "0":
                raise RuntimeError("okx code=%s msg=%s" % (doc.get("code"), doc.get("msg")))
            return doc.get("data") or []
        except Exception as exc:  # noqa: BLE001 - retry any transport/parse error
            last = exc
            if attempt == retries - 1:
                break
            time.sleep(1.5 * (attempt + 1))
    raise RuntimeError("request failed: %s %s" % (url, last))


def iso(ms):
    return dt.datetime.fromtimestamp(int(ms) / 1000, dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def fetch(inst, bar, stop_ms, max_pages, pause):
    """Return ({ts_ms: row}, pages) walking backwards until stop_ms (or no data)."""
    rows = {}
    for r in http_json("/api/v5/market/candles",
                       {"instId": inst, "bar": bar, "limit": 300}):
        rows[int(r[0])] = r
    after = None
    pages = 0
    while pages < max_pages:
        data = http_json("/api/v5/market/history-candles",
                         {"instId": inst, "bar": bar, "limit": 100, "after": after})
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


def load_existing(path):
    out = {}
    if not os.path.exists(path):
        return out
    with open(path, newline="", encoding="utf-8") as fh:
        for row in csv.DictReader(fh):
            out[int(row["ts_ms"])] = row
    return out


def normalise(raw_rows):
    out = {}
    for ts, r in raw_rows.items():
        if len(r) < 9 or r[8] != "1":
            continue
        out[ts] = {"ts_ms": ts, "ts_iso": iso(ts), "open": r[1], "high": r[2],
                   "low": r[3], "close": r[4], "vol_base": r[5],
                   "vol_quote": r[7], "confirm": r[8]}
    return out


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


def collect_one(inst, bar, start, incremental, max_pages, pause, home):
    floor_ms = int(dt.datetime.strptime(start, "%Y-%m-%d")
                   .replace(tzinfo=dt.timezone.utc).timestamp() * 1000)
    data_dir = os.path.join(home, "data")
    meta_dir = os.path.join(home, "meta")
    os.makedirs(data_dir, exist_ok=True)
    os.makedirs(meta_dir, exist_ok=True)
    csv_path = os.path.join(data_dir, "%s_%s.csv" % (inst, bar))

    old = load_existing(csv_path)
    stop_ms = floor_ms
    if incremental and old:
        stop_ms = max(floor_ms, max(old) - LOOKBACK_BARS * BAR_MS[bar])

    print("[%s] %s %s mode=%s stop_at=%s"
          % (iso(int(time.time() * 1000)), inst, bar,
             "incremental" if incremental else "backfill", iso(stop_ms)), flush=True)
    raw, pages = fetch(inst, bar, stop_ms, max_pages, pause)
    fresh = normalise(raw)
    merged = {int(k): v for k, v in old.items()}
    merged.update(fresh)
    merged = {t: v for t, v in merged.items() if t >= floor_ms}
    print("  fetched=%d closed=%d existing=%d merged=%d pages=%d"
          % (len(raw), len(fresh), len(old), len(merged), pages), flush=True)

    stats = validate(merged, bar)
    write_atomic(csv_path, merged)

    snap = {"captured_utc": iso(int(time.time() * 1000)), "instId": inst,
            "instruments": http_json("/api/v5/public/instruments",
                                     {"instType": "SPOT", "instId": inst})}
    snap_path = os.path.join(meta_dir, "instruments_%s_%s.json" % (dt.date.today().isoformat(), inst))
    with open(snap_path, "w", encoding="utf-8") as fh:
        json.dump(snap, fh, ensure_ascii=False, indent=1)

    report = dict(stats, inst=inst, bar=bar, pages=pages, csv=csv_path,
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


def main(argv=None):
    ap = argparse.ArgumentParser()
    ap.add_argument("--inst", default=None)
    ap.add_argument("--insts", nargs="+", default=None, help="批量交易对列表（空格或逗号分隔）")
    ap.add_argument("--bar", default="4H", choices=sorted(BAR_MS))
    ap.add_argument("--start", default="2019-01-01")
    ap.add_argument("--incremental", action="store_true")
    ap.add_argument("--max-pages", type=int, default=400)
    ap.add_argument("--pause", type=float, default=0.15)
    ap.add_argument("--home", default=HOME)
    a = ap.parse_args(argv)

    targets = parse_insts(a.inst, a.insts)
    if not targets:
        ap.error("must specify --inst or --insts")

    worst_rc = 0
    for idx, inst in enumerate(targets):
        try:
            rc = collect_one(inst, a.bar, a.start, a.incremental, a.max_pages, a.pause, a.home)
        except Exception as exc:  # noqa: BLE001
            print("ERROR %s %s: %s" % (inst, a.bar, exc), file=sys.stderr, flush=True)
            rc = 1
        if rc > worst_rc:
            worst_rc = rc
        if idx + 1 < len(targets) and a.pause > 0:
            time.sleep(a.pause)
    return worst_rc


if __name__ == "__main__":
    sys.exit(main())
