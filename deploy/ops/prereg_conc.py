#!/usr/bin/env python3
"""并发度闸门预注册测量（PREREG-CONC）。

假设：策略的边际主要来自「信号风暴」——多对同时突破代表广谱趋势启动；
平静期孤立入场是系统性放血。若成立，要求「入场时刻在场信号数 ≥ N」可显著改善
独立窗口口径的期望与 Calmar，同时不砍掉右尾。

纪律：
- 只读测量，不改生产（不进决策链）；
- 用独立窗口口径（行级 independent 标记）评估，不用全信号；
- 同时报告「砍掉多少信号量」「逆选择风险（闸门本身是否只是单 regime 拟合）」；
- 输出到 reports/prereg_conc.json 供预注册讨论，不自动应用。

并发定义：某笔信号的开仓时刻，台账中**其他作弊同方向的在场信号数**
（即 open_date <= t < close_date 的信号个数，含自身）。这是「信号密度」的代理，
与生产 max_open_trades 槽位无关（台账本身无槽位限制）。
"""
import gzip
import json
import statistics
from datetime import datetime

PATH = "/srv/ft-dryrun/reports/signal_ledger_trades.jsonl.gz"
OUT = "/srv/ft-dryrun/reports/prereg_conc.json"


def ts(s):
    try:
        return datetime.fromisoformat(str(s).replace("Z", "+00:00"))
    except Exception:
        return None


def load():
    rows = []
    with gzip.open(PATH, "rt", encoding="utf-8") as f:
        for line in f:
            if line.strip():
                r = json.loads(line)
                r["_o"] = ts(r.get("open_date"))
                r["_c"] = ts(r.get("close_date"))
                if r["_o"] and r["_c"]:
                    rows.append(r)
    return rows


def annotate_concurrency(rows):
    """对每个开仓时刻，数在场信号数（O(n log n) 用扫描线）。"""
    events = []
    for i, r in enumerate(rows):
        events.append((r["_o"], 1, i))
        events.append((r["_c"], -1, i))
    events.sort()
    live = 0
    at_open = {}
    for t, delta, i in events:
        if delta == 1:
            live += 1
            at_open[i] = live
        else:
            live -= 1
    for i, r in enumerate(rows):
        r["conc"] = at_open.get(i, 1)
    return rows


def stats(sel):
    if not sel:
        return None
    u = [float(r.get("profit_abs") or 0) for r in sel]
    tot = sum(u)
    wins = sum(1 for x in u if x > 0)
    return {"n": len(sel), "winrate": round(wins / len(sel), 4),
            "profit_abs": round(tot, 2), "per_signal": round(tot / len(sel), 4),
            "std": round(statistics.stdev(u), 3) if len(u) > 1 else None}


def main():
    rows = annotate_concurrency(load())
    indep = [r for r in rows if r.get("independent")]
    glob = [r for r in rows if r.get("independent_global")]

    print("全信号 %d 笔 | 独立窗口 %d 笔 | 全局单流 %d 笔" % (len(rows), len(indep), len(glob)))

    print("\n== 并发分桶（全信号 / 独立窗口）==")
    buckets = [(1, 1), (2, 3), (4, 6), (7, 12), (13, 999)]
    out = []
    for lo, hi in buckets:
        label = "%d" % lo if lo == hi else ("%d+" % lo if hi > 100 else "%d-%d" % (lo, hi))
        a = stats([r for r in rows if lo <= r["conc"] <= hi])
        b = stats([r for r in indep if lo <= r["conc"] <= hi])
        if not a:
            continue
        print("  并发 %-5s 全信号 n=%-5d 胜率 %5.1f%% 单笔 %+7.3fU 合计 %+9.1fU"
              % (label, a["n"], 100 * a["winrate"], a["per_signal"], a["profit_abs"]))
        if b:
            print("           独立 n=%-5d 胜率 %5.1f%% 单笔 %+7.3fU 合计 %+9.1fU"
                  % (b["n"], 100 * b["winrate"], b["per_signal"], b["profit_abs"]))
        out.append({"bucket": label, "all": a, "independent": b})

    print("\n== 闸门阈值效果（只保留 入场时并发 >= N 的信号）==")
    gate = []
    base_ind = stats(indep)
    for n in (1, 2, 3, 4, 7, 10):
        sel = [r for r in indep if r["conc"] >= n]
        s = stats(sel)
        if not s:
            continue
        kept = round(100.0 * s["n"] / base_ind["n"], 1)
        print("  >=%-3d 独立 n=%-5d (保留 %5.1f%%) 胜率 %5.1f%% 单笔 %+7.3fU 合计 %+8.1fU"
              % (n, s["n"], kept, 100 * s["winrate"], s["per_signal"], s["profit_abs"]))
        gate.append({"min_concurrency": n, "keep_pct": kept, **s})

    base = stats(rows)
    print("\n基线：全信号单笔 %+.3fU / 独立单笔 %+.3fU" % (base["per_signal"], base_ind["per_signal"]))

    doc = {"kind": "prereg_conc", "generated_at": datetime.now().astimezone().isoformat(),
           "definition": "并发 = 该信号开仓时刻在场（未平仓）的台账信号数，含自身",
           "baseline_all": base, "baseline_independent": base_ind,
           "buckets": out, "gate": gate,
           "note": "只读测量：不进决策链；是否启用需用户按预注册判据拍板"}
    with open(OUT, "w", encoding="utf-8") as f:
        json.dump(doc, f, ensure_ascii=False, indent=1)
    print("\n-> %s" % OUT)


if __name__ == "__main__":
    main()
