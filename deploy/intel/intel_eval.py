#!/usr/bin/env python3
"""情报 Phase 3 校准：用事件后真实收益给"影响评级"打标签（measurement_only）。

思路来自行业标准做法（RavenPack 事件情绪分即以市场反应校准，而非人工标注）：
不问模型"这条新闻重不重要"，而是问"这条新闻之后价格实际动了吗"。

对每条已评级事件：
  1. 取事件 published_at 之后第一根 4H K 线的开盘价作为入场；
  2. 算 +4H、+24H 的收益（标的 = 事件实体对应的 pair，无对应则用 BTC 作市场代理）；
  3. 与模型给的 impact / direction 对照，统计分桶表现。

只写 /data/intel/reports/eval-<day>.json，不产信号、不回写任何生产路径。
"""
import argparse
import json
import os
import re
import time
import urllib.request
from datetime import datetime, timezone

OKX = "https://www.okx.com/api/v5/market/history-candles"
UA = "Mozilla/5.0 (compatible; intel-eval/1.0)"
PAIR_IDS = {
    "BTC": "BTC-USDT", "ETH": "ETH-USDT", "SOL": "SOL-USDT", "XRP": "XRP-USDT",
    "DOGE": "DOGE-USDT", "LINK": "LINK-USDT", "UNI": "UNI-USDT", "NEAR": "NEAR-USDT",
    "ADA": "ADA-USDT", "ARB": "ARB-USDT", "BCH": "BCH-USDT", "BNB": "BNB-USDT",
    "ENA": "ENA-USDT", "FIL": "FIL-USDT", "GRAM": "GRAM-USDT", "HYPE": "HYPE-USDT",
    "OKB": "OKB-USDT", "ONDO": "ONDO-USDT", "PEPE": "PEPE-USDT", "STX": "STX-USDT",
    "SUI": "SUI-USDT", "TRUMP": "TRUMP-USDT", "TRX": "TRX-USDT", "WLD": "WLD-USDT",
    "ZEC": "ZEC-USDT",
}
CACHE = {}


def candles(inst, bar="4H", need=200):
    key = (inst, bar)
    if key in CACHE:
        return CACHE[key]
    out, after = [], ""
    for _ in range(4):
        u = "%s?instId=%s&bar=%s&limit=100" % (OKX, inst, bar)
        if after:
            u += "&after=" + after
        req = urllib.request.Request(u, headers={"User-Agent": UA})
        try:
            j = json.load(urllib.request.urlopen(req, timeout=20))
        except Exception:
            break
        data = j.get("data") or []
        if not data:
            break
        out.extend(data)
        after = data[-1][0]
        if len(out) >= need:
            break
        time.sleep(0.2)
    rows = []
    for d in out:
        try:
            rows.append({"ts": int(d[0]), "o": float(d[1]), "c": float(d[4])})
        except Exception:
            continue
    rows.sort(key=lambda r: r["ts"])
    CACHE[key] = rows
    return rows


def fwd_return(rows, t_ms, k):
    """事件后第 k 根 K 线收盘 / 入场开盘 - 1。入场 = 事件后第一根 K 线开盘。"""
    i = 0
    while i < len(rows) and rows[i]["ts"] < t_ms:
        i += 1
    if i >= len(rows) or i + k - 1 >= len(rows):
        return None
    entry = rows[i]["o"]
    exit_ = rows[i + k - 1]["c"]
    if entry <= 0:
        return None
    return exit_ / entry - 1.0


def parse_ts(s):
    try:
        return datetime.fromisoformat((s or "").replace("Z", "+00:00"))
    except Exception:
        return None


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--day", required=True)
    ap.add_argument("--scores", default=None)
    ap.add_argument("--digest", default=None)
    ap.add_argument("--out", default="/data/intel/reports")
    a = ap.parse_args()
    day = a.day
    sp = a.scores or "/data/intel/events/scores-%s.jsonl" % day
    dg = a.digest or "/data/intel/events/digest-%s.jsonl" % day
    if not os.path.exists(sp):
        print("no scores:", sp)
        return 2
    rows = [json.loads(l) for l in open(sp, encoding="utf-8") if l.strip()]
    scores = {r["event_id"]: r for r in rows if "_meta" not in r}
    evs = {json.loads(l)["event_id"]: json.loads(l)
           for l in open(dg, encoding="utf-8") if l.strip()}

    out = []
    for eid, sc in scores.items():
        ev = evs.get(eid) or {}
        dt = parse_ts(ev.get("published_at"))
        if dt is None:
            continue
        t_ms = int(dt.timestamp() * 1000)
        ent = (ev.get("entity") or "").upper()
        inst = PAIR_IDS.get(ent, "BTC-USDT")
        rows_c = candles(inst)
        r4 = fwd_return(rows_c, t_ms, 1)
        r24 = fwd_return(rows_c, t_ms, 6)
        # 异常收益：扣掉市场（BTC）同期涨跌。BTC 自身事件改用 ETH 作基准。
        bench = "ETH-USDT" if inst == "BTC-USDT" else "BTC-USDT"
        rows_b = candles(bench)
        b4 = fwd_return(rows_b, t_ms, 1)
        b24 = fwd_return(rows_b, t_ms, 6)
        a4 = None if (r4 is None or b4 is None) else r4 - b4
        a24 = None if (r24 is None or b24 is None) else r24 - b24
        s = sc.get("score") or {}
        out.append({
            "event_id": eid, "title": ev.get("title", ""), "entity": ent, "inst": inst,
            "published_at": ev.get("published_at"),
            "impact": s.get("impact"), "direction": s.get("direction"),
            "confidence": s.get("confidence"), "override": sc.get("override"),
            "ret_4h": None if r4 is None else round(r4, 5),
            "ret_24h": None if r24 is None else round(r24, 5),
            "abn_4h": None if a4 is None else round(a4, 5),
            "abn_24h": None if a24 is None else round(a24, 5),
        })

    def bucket(imp):
        xs = [o for o in out if o["impact"] == imp and o["abn_24h"] is not None]
        if not xs:
            return None
        r = sorted(o["abn_24h"] for o in xs)
        return {"n": len(xs), "mean": round(sum(r) / len(r), 5),
                "median": round(r[len(r) // 2], 5),
                "abs_mean": round(sum(abs(x) for x in r) / len(r), 5)}

    hit = tot = 0
    for o in out:
        if o["direction"] in ("bullish", "bearish") and o["ret_24h"] is not None:
            tot += 1
            if (o["direction"] == "bullish" and o["ret_24h"] > 0) or \
               (o["direction"] == "bearish" and o["ret_24h"] < 0):
                hit += 1

    # 排序有效性：importance 与真实绝对异常收益的相关性（只在实体是真实 pair 的子集上算，
    # 因为 EXCH/REG 等实体没有对应标的，其"异常收益"只是 BTC/ETH 相对波动，是噪音）
    clean = [o for o in out if o["entity"] in PAIR_IDS and o["abn_24h"] is not None]
    corr = None
    if len(clean) >= 10:
        xs = [evs[o["event_id"]].get("importance", 0) for o in clean]
        ys = [abs(o["abn_24h"]) for o in clean]
        mx, my = sum(xs) / len(xs), sum(ys) / len(ys)
        num = sum((a - mx) * (b - my) for a, b in zip(xs, ys))
        den = (sum((a - mx) ** 2 for a in xs) * sum((b - my) ** 2 for b in ys)) ** 0.5
        corr = round(num / den, 3) if den else None

    summary = {
        "kind": "intel_eval", "measurement_only": True, "never_decision_input": True,
        "day": day, "n": len(out),
        "n_clean_pair_events": len(clean),
        "importance_vs_abn_corr": corr,
        "by_impact": {k: bucket(k) for k in ("high", "mid", "low")},
        "direction_hit": {"hit": hit, "total": tot,
                          "rate": round(hit / tot, 3) if tot else None},
        "items": out,
    }
    os.makedirs(a.out, exist_ok=True)
    p = os.path.join(a.out, "eval-%s.json" % day)
    with open(p, "w", encoding="utf-8") as f:
        json.dump(summary, f, ensure_ascii=False, indent=1)
    print(json.dumps({k: summary[k] for k in ("day", "n", "by_impact", "direction_hit")},
                     ensure_ascii=False, indent=1))
    print("wrote", p)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
