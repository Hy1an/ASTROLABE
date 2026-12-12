#!/usr/bin/env python3
"""农场缺口扫描器（farm_gap.py）——确定性候选生成，供 Hermes 提案者挑选。

本脚本**不产生提案**，只回答「现在值得测什么」。产物 reports/farm_gaps.json：
Hermes 读它 → 挑 ≤1 条 → 写 farm/staging/*.json → farm_propose.py 准入 → Worker 执行。

设计原则：
  - 规则全部来自台账/漂移/校准的实测字段，**不含 LLM 判断**（LLM 只负责挑和写假设）；
  - 每条候选必须带 evidence（文件 + 字段 + 数值），Hermes 的 note 必须引用它；
  - 去重：与 farm/done、queue、staging、results 的任务指纹比对，测过的不再提；
  - 配额：队列深度与当日已接纳数如实上报，满了就 candidates 为空；
  - 成功判据只有一处：farm_score.FAMILY_EXPECT。本脚本只按 gap_id 的家族引用它，
    不维护阈值副本（审计 §5.2 判据双写已收敛，2026-11-25）。

规则：
  R1 亏损对剔除   per_pair.profit_abs < 0 且 trades >= 20 → kind=compare（剔除该对）
  R2 盈利集中度   top3 对贡献 > 60% 总利润 → kind=compare（只留 top-N）
  R3 死亡区窗口   drift_scan.dead_segments 最长段 → kind=backtest（该 regime 窗口）
  R4 止损宽度     台账 per_exit.stop_loss 胜率 0 → farm 不支持参数覆写 → 标记 needs_param_variant
  R5 周期对照     1h 从未测过 → kind=backtest（1h 对照）
  R6 扩面对照     白名单外对 → requires_user=true（不自动提）
"""
from __future__ import annotations

import argparse
import json
import os
import sys
from datetime import datetime, timezone

# 判据唯一权威（farm_score.FAMILY_EXPECT）。与 farm_propose 的懒加载不同，本脚本每次生成候选都要取值，
# 所以模块级 import：正常以脚本方式运行（ops/ 在 sys.path[0]）直接可用，被其它形态装载时按本文件目录补一次。
try:
    import farm_score
except ImportError:  # pragma: no cover - 仅 sys.path 形态特殊时触发
    sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
    import farm_score

ROOT = "/srv/ft-dryrun"
REPORTS = os.path.join(ROOT, "reports")
FARM = os.path.join(ROOT, "farm")
FREEZE = os.path.join(ROOT, "freeze.json")
OUT = os.path.join(REPORTS, "farm_gaps.json")

MAX_QUEUE_DEPTH = 5
MAX_PER_DAY = 2
MIN_TRADES_FOR_PAIR = 20
TOP_N = 5


def load(path, default=None):
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return default


def task_fingerprint(t):
    """任务指纹：kind + 排序后的 pairs + timeframe + timerange。

    compare 与 backtest 走 worker 同一条执行路径（compare 只是「与基线对照」的语义标签），
    因此指纹里归一成 backtest——否则同一假设换个 kind 就能绕过去重重复烧农场周期
    （2026-11-16 实测：drop-trx 以 compare/backtest 两种标签被提了两次）。
    """
    kind = t.get("kind") or "backtest"
    if kind == "compare":
        kind = "backtest"
    pairs = sorted(t.get("pairs") or [])
    return "%s|%s|%s|%s" % (kind, ",".join(pairs), t.get("timeframe") or "4h",
                            t.get("timerange") or "")


def seen_fingerprints():
    """已测/在测的任务指纹集合（done + queue + staging + results）。"""
    seen = {}
    for sub in ("done", "queue", "staging", "results", "rejected"):
        d = os.path.join(FARM, sub)
        if not os.path.isdir(d):
            continue
        for name in sorted(os.listdir(d)):
            if not name.endswith(".json"):
                continue
            t = load(os.path.join(d, name))
            if isinstance(t, dict):
                seen[task_fingerprint(t)] = "%s/%s" % (sub, name)
    return seen


def quota_state():
    queue = [n for n in os.listdir(os.path.join(FARM, "queue")) if n.endswith(".json")] \
        if os.path.isdir(os.path.join(FARM, "queue")) else []
    today = datetime.now(timezone.utc).strftime("%Y%m%d")
    accepted_today = 0
    ledger = os.path.join(REPORTS, "propose_ledger.jsonl")
    if os.path.isfile(ledger):
        with open(ledger, encoding="utf-8") as f:
            for line in f:
                try:
                    rec = json.loads(line)
                except Exception:
                    continue
                if rec.get("result") == "accepted" and str(rec.get("at", "")).startswith(
                        "%s-%s-%s" % (today[:4], today[4:6], today[6:])):
                    accepted_today += 1
    return {"queue_depth": len(queue), "today_accepted": accepted_today,
            "max_queue": MAX_QUEUE_DEPTH, "max_per_day": MAX_PER_DAY,
            "queue_full": len(queue) >= MAX_QUEUE_DEPTH,
            "day_full": accepted_today >= MAX_PER_DAY}


# 成功判据不在本文件定义：唯一权威是 farm_score.FAMILY_EXPECT（键 = 缺口家族，见 farm_score._family）。
# 审计 §5.2 的"判据双写"＝这里的 EXPECT_BY_RULE 与 farm_propose._inject_expect 各写一遍；
# 现在两边都只调 farm_score.family_expect()，本文件不再保存阈值副本。


def cand(gap_id, rule, kind, pairs, hypothesis, evidence, priority,
         timeframe="4h", timerange="20260101-", requires_user=False, expect=None):
    # gap_id 的家族前缀（drop- / top5- / regime- / timeframe- / wfv-）决定取哪一族判据，
    # 因此 R1/R2/R3/R5/R7 → 家族的对应关系不必在本文件再抄一份。
    exp = expect if expect is not None else farm_score.family_expect(gap_id)
    return {"gap_id": gap_id, "rule": rule, "kind": kind, "pairs": pairs,
            "timeframe": timeframe, "timerange": timerange,
            "hypothesis": hypothesis, "evidence": evidence,
            "priority": round(priority, 3), "requires_user": requires_user,
            "expect": exp,
            "expect_rationale": (exp or {}).get("rationale"),
            "dedupe_key": task_fingerprint({"kind": kind, "pairs": pairs,
                                            "timeframe": timeframe, "timerange": timerange})}


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", default=OUT)
    ap.add_argument("--max-candidates", type=int, default=6)
    a = ap.parse_args()

    ledger = load(os.path.join(REPORTS, "signal_ledger.json"), {}) or {}
    drift = load(os.path.join(REPORTS, "drift_scan.json"), {}) or {}
    freeze = load(FREEZE, {}) or {}
    whitelist = sorted(freeze.get("pairs") or [])
    seen = seen_fingerprints()
    q = quota_state()

    cands, skipped = [], []

    def push(c):
        if c["dedupe_key"] in seen:
            skipped.append({"gap_id": c["gap_id"], "why": "已测或在测：%s" % seen[c["dedupe_key"]]})
            return
        cands.append(c)

    per_pair = ledger.get("per_pair") or {}
    totals = ledger.get("totals") or {}
    total_profit = totals.get("profit_abs") or 0.0

    # R1 亏损对剔除
    losers = [(p, v) for p, v in per_pair.items()
              if (v.get("trades") or 0) >= MIN_TRADES_FOR_PAIR and (v.get("profit_abs") or 0) < 0]
    for pair, v in sorted(losers, key=lambda x: x[1].get("profit_abs") or 0)[:2]:
        rest = [p for p in whitelist if p != pair]
        if not rest:
            continue
        push(cand(
            "drop-%s" % pair.split("/")[0].lower(), "R1", "backtest", rest,
            "剔除 %s（台账 %d 笔 %+.2fU）后组合是否更稳；对照 25 对基线" % (
                pair, v.get("trades") or 0, v.get("profit_abs") or 0),
            {"file": "reports/signal_ledger.json",
             "field": "per_pair.%s.profit_abs" % pair,
             "value": v.get("profit_abs"), "trades": v.get("trades")},
            0.6 + min(0.3, abs(v.get("profit_abs") or 0) / 100.0)))

    # R2 盈利集中度
    winners = sorted(((p, v) for p, v in per_pair.items() if (v.get("profit_abs") or 0) > 0),
                     key=lambda x: x[1].get("profit_abs") or 0, reverse=True)
    if winners and total_profit > 0:
        top = winners[:TOP_N]
        top_sum = sum(v.get("profit_abs") or 0 for _, v in top)
        share = top_sum / total_profit
        if share > 0.6:
            pairs = sorted(p for p, _ in top)
            push(cand(
                "top%d-concentration" % TOP_N, "R2", "backtest", pairs,
                "top%d 对贡献 %.0f%% 利润（%+.1fU/%+.1fU）——只留它们是否更优，还是过拟合" % (
                    TOP_N, share * 100, top_sum, total_profit),
                {"file": "reports/signal_ledger.json",
                 "field": "per_pair(top%d).profit_abs" % TOP_N,
                 "value": round(share, 3), "top_sum": round(top_sum, 2)},
                0.5 + min(0.3, (share - 0.6))))

    # R3 死亡区窗口（dead_segments 是各死亡窗口的结束时刻；连续多窗=同一段坏 regime）
    dead = sorted(drift.get("dead_segments") or [])
    if dead:
        from datetime import datetime as _dt

        def _d(x):
            return _dt.strptime(str(x)[:19], "%Y-%m-%d %H:%M")

        runs, cur = [], [dead[0]]
        for t in dead[1:]:
            if (_d(t) - _d(cur[-1])).days <= 30:
                cur.append(t)
            else:
                runs.append(cur)
                cur = [t]
        runs.append(cur)
        best = max(runs, key=len)
        if len(best) >= 2:
            start_ts, end_ts = best[0], best[-1]
            tr = "%s-%s" % (str(start_ts)[:10].replace("-", ""),
                            str(end_ts)[:10].replace("-", ""))
            push(cand(
                "regime-dead-%s" % tr, "R3", "backtest", whitelist,
                "死亡区 %s→%s（连续 %d 个死亡窗）单独回测：策略在该 regime 是亏还是只是不赚"
                % (str(start_ts)[:10], str(end_ts)[:10], len(best)),
                {"file": "reports/drift_scan.json", "field": "dead_segments",
                 "value": {"start": str(start_ts)[:10], "end": str(end_ts)[:10],
                           "run_windows": len(best), "total_dead": len(dead)}},
                0.7, timerange=tr))

    # R4 止损宽度（farm 不支持参数覆写，只提示）
    stop = (ledger.get("per_exit") or {}).get("stop_loss") or {}
    if (stop.get("trades") or 0) > 100 and (stop.get("wins") or 0) == 0:
        skipped.append({"gap_id": "stop-width", "rule": "R4",
                        "why": "台账 stop_loss %d 笔 0 胜 %+.1fU，值得测止损宽度；"
                               "但农场不支持参数覆写，需走 change.py 参数通道 + 用户拍板" % (
                                   stop.get("trades"), stop.get("profit_abs") or 0),
                        "needs_param_variant": True})

    # R5 周期对照
    if not any(k.startswith("backtest|") and "|1h|" in k for k in seen):
        push(cand("timeframe-1h", "R5", "backtest", whitelist,
                  "1h 周期从未测过：4h 的边际是否只是采样粗糙（1h 会放大费用与噪音，"
                  "若仍正说明信号稳健）",
                  {"file": "freeze.json", "field": "pairs", "value": len(whitelist)},
                  0.4, timeframe="1h"))

    # R6 扩面对照（需用户拍板，不自动提）
    skipped.append({"gap_id": "expand-new-pairs", "rule": "R6",
                    "why": "扩面到白名单外需用户拍板（当前 %d 对已覆盖主流现货）" % len(whitelist),
                    "requires_user": True})

    # R7 滚动样本外验证（WFV）
    if whitelist:
        push(cand(
            "wfv-baseline-25p", "R7", "wfv", whitelist,
            "滚动样本外验证（3 折时间分段 OOS 回测）：检验 25 对基准是否跨期稳定",
            {"file": "freeze.json", "field": "pairs", "value": len(whitelist)},
            0.75, timerange="20250101-"))

    cands.sort(key=lambda c: c["priority"], reverse=True)
    cands = cands[:a.max_candidates]
    if q["queue_full"] or q["day_full"]:
        for c in cands:
            skipped.append({"gap_id": c["gap_id"], "why": "配额已满（队列 %d/%d，今日 %d/%d）" % (
                q["queue_depth"], q["max_queue"], q["today_accepted"], q["max_per_day"])})
        cands = []

    doc = {"kind": "farm_gaps", "as_of": datetime.now(timezone.utc).isoformat(timespec="seconds"),
           "context": dict(q, whitelist_size=len(whitelist),
                           ledger_as_of=ledger.get("generated_at"),
                           drift_status=drift.get("status_now")),
           "candidates": cands, "skipped": skipped,
           "note": "确定性候选；Hermes 挑 ≤1 条写 staging，note 必须引用 evidence"}
    tmp = a.out + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(doc, f, ensure_ascii=False, indent=1)
    os.replace(tmp, a.out)
    os.chmod(a.out, 0o644)
    print("farm_gaps: %d 候选 / %d 跳过 -> %s" % (len(cands), len(skipped), a.out))
    for c in cands:
        print("  [%.2f] %-24s %-8s %s" % (c["priority"], c["gap_id"], c["kind"],
                                          c["hypothesis"][:60]))
    return 0


if __name__ == "__main__":
    sys.exit(main())
