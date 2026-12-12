#!/usr/bin/env python3
"""把 okx-market 采集器的 CSV 行情同步成 freqtrade 回测用的 feather。

为什么需要：采集器（`/srv/okx-market/collector.py`）每小时写 CSV，而 freqtrade
回测读的是 `user_data/data/okx/*.feather`。两条链此前互不相干，feather 会一直停在
某一天（2026-11-09 审计发现它停在 11-08 07:08），导致"回测用的数据"和"实盘看到的数据"
不是同一份。

设计要点：
- 只依赖标准库 + pandas + pyarrow（容器内已有）；
- CSV 时间列是毫秒时间戳，写 feather 前转成 `datetime64[ns, UTC]`——
  （2026-11-10 修正：此前直接存整数毫秒，是错的认识；freqtrade 2026.10 的
  ArrowDataHandler 要求 date 列是 datetimelike，整数毫秒会导致
  "Can only use .dt accessor" → 整个数据集被判 No data found）；
- 校验：行数不得少于已存在的 feather（防止把好数据覆盖成坏数据）；
- 原子写：先写临时文件再 `os.replace`，避免回测读到半个文件。
"""
from __future__ import annotations

import argparse
import csv
import json
import os
import sys

CSV_DIR = os.environ.get("OKX_CSV_DIR", "/srv/okx-market/data")
FEATHER_DIR = os.environ.get("FT_FEATHER_DIR", "/freqtrade/user_data/data/okx")
TIMEFRAMES = ("4H", "1H")
PAIRS = ("BTC", "ETH", "SOL", "XRP", "DOGE", "LINK", "UNI", "NEAR", "ADA", "ARB", "BCH", "BNB",
         "ENA", "FIL", "GRAM", "HYPE", "OKB", "ONDO", "PEPE", "STX", "SUI", "TRUMP", "TRX",
         "WLD", "ZEC")

def read_csv(path):
    rows = []
    with open(path, newline="", encoding="utf-8") as f:
        rd = csv.DictReader(f)
        for r in rd:
            ts = r["ts_ms"]
            rows.append((int(ts) if ts.isdigit() else int(float(ts)),
                         float(r["open"]), float(r["high"]), float(r["low"]),
                         float(r["close"]), float(r["vol_base"])))
    return rows

def write_feather(rows, path):
    import pandas as pd
    df = pd.DataFrame(rows, columns=["date", "open", "high", "low", "close", "volume"])
    df = df.sort_values("date").drop_duplicates("date").reset_index(drop=True)
    last_ms = int(df["date"].iloc[-1])
    df["date"] = pd.to_datetime(df["date"], unit="ms", utc=True)
    tmp = path + ".tmp"
    df.to_feather(tmp, compression="lz4")
    os.replace(tmp, path)
    return len(df), last_ms

def sync_all(csv_dir=None, feather_dir=None, watermark_path=None,
             dry_run=False, force=False, pairs=None, timeframes=None, writer=None):
    """增量将 OKX CSV 同步至 Freqtrade feather；按文件 (size, mtime_ns) 水位跳过未变更标的。"""
    cdir = csv_dir or CSV_DIR
    fdir = feather_dir or FEATHER_DIR
    wmp = watermark_path or os.path.join(fdir, ".sync_watermark.json")
    tfs = tuple(timeframes) if timeframes is not None else TIMEFRAMES
    prs = tuple(pairs) if pairs is not None else PAIRS
    write_fn = writer or write_feather

    os.makedirs(fdir, exist_ok=True)
    wm = {}
    if os.path.exists(wmp):
        try:
            with open(wmp, "r", encoding="utf-8") as f:
                raw_wm = json.load(f)
            if isinstance(raw_wm, dict):
                wm = raw_wm
        except Exception:
            wm = {}

    done, skipped, failed = [], [], []
    unchanged = 0
    wm_dirty = False

    for tf in tfs:
        for pair in prs:
            src = os.path.join(cdir, "%s-USDT_%s.csv" % (pair, tf))
            dst = os.path.join(fdir, "%s_USDT-%s.feather" % (pair, tf.lower()))
            key = "%s/%s" % (pair, tf)
            if not os.path.exists(src):
                skipped.append("%s 无 CSV" % key)
                continue
            try:
                st = os.stat(src)
                sig = {
                    "size": int(st.st_size),
                    "mtime_ns": int(getattr(st, "st_mtime_ns", int(st.st_mtime * 1_000_000_000))),
                }
                prev = wm.get(key)
                if (
                    not force
                    and isinstance(prev, dict)
                    and prev.get("size") == sig["size"]
                    and prev.get("mtime_ns") == sig["mtime_ns"]
                    and os.path.exists(dst)
                ):
                    unchanged += 1
                    skipped.append("%s 水位未变" % key)
                    continue

                rows = read_csv(src)
                if len(rows) < 100:
                    failed.append("%s CSV 行数过少(%d)" % (key, len(rows)))
                    continue
                # 现有 feather 更全就不覆盖（防止 CSV 被截断时倒灌）
                if os.path.exists(dst) and writer is None:
                    try:
                        import pandas as pd
                        old = pd.read_feather(dst)
                        if len(old) > len(rows) * 1.01:
                            skipped.append("%s 现有 feather 行数更多(%d>%d)，不覆盖"
                                           % (key, len(old), len(rows)))
                            continue
                    except Exception:  # noqa: BLE001  读不了就当作该覆盖
                        pass
                if dry_run:
                    done.append("%s 将写入 %d 行" % (key, len(rows)))
                    continue
                n, last = write_fn(rows, dst)
                wm[key] = {"size": sig["size"], "mtime_ns": sig["mtime_ns"], "last_ts": last, "rows": n}
                wm_dirty = True
                done.append("%s %d 行 末根 %d" % (key, n, last))
            except Exception as exc:  # noqa: BLE001
                failed.append("%s %s" % (key, str(exc)[:120]))

    if wm_dirty and not dry_run:
        tmp_wm = wmp + ".tmp"
        with open(tmp_wm, "w", encoding="utf-8") as f:
            json.dump(wm, f, ensure_ascii=False, indent=1)
        os.replace(tmp_wm, wmp)

    return {
        "ok": not failed,
        "written": len(done),
        "skipped": len(skipped),
        "unchanged": unchanged,
        "failed": failed,
        "done_sample": done[:4],
    }


def main(argv=None):
    ap = argparse.ArgumentParser(description="CSV → freqtrade feather 同步")
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--force", action="store_true", help="忽略水位缓存强制全量重写")
    ap.add_argument("--csv-dir", default=None)
    ap.add_argument("--feather-dir", default=None)
    ap.add_argument("--pairs", default=None,
                    help="逗号分隔的基础币种（默认用内置白名单）")
    a = ap.parse_args(argv)

    pairs = tuple(p.strip() for p in (a.pairs or "").split(",") if p.strip()) or None
    summary = sync_all(csv_dir=a.csv_dir, feather_dir=a.feather_dir,
                       dry_run=a.dry_run, force=a.force, pairs=pairs)
    print(json.dumps(summary, ensure_ascii=False))
    return 1 if summary["failed"] else 0

if __name__ == "__main__":
    sys.exit(main())
