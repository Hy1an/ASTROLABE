#!/usr/bin/env python3
"""周报数据包（v1，2026-11-18）：每周日 19:50 CST 聚合最近 7 天，供 Hermes 生成一条周报。

为什么单独做：晨报只回答"今天要不要动手"；周报回答"这一周系统怎么样、值不值得继续"。
Hermes 只读这个 ≤10KB 的 JSON（同晨报口径），不让它去 grep 大文件。
所有缺失项一律 null，绝不编造；写盘原子替换。
"""
import gzip
import json
import os
import re
import sys
from datetime import datetime, timedelta, timezone

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import lib.packs as packs  # noqa: E402

# 产物路径与读取口径统一在 ops/lib/packs.py（APP 派生，FT_ROOT 可覆盖）
OUT = packs.WEEKLY_PACK
WINDOW_DAYS = 7


def _trades(start):
    """从逐笔信号台账统计窗口内的虚拟交易（close_date 落在窗口内）。"""
    rows = []
    try:
        with gzip.open(packs.SIGNAL_TRADES_GZ, "rt", encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                try:
                    rec = json.loads(line)
                except ValueError:
                    continue
                ts = packs.parse_ts(rec.get("close_date"))
                if ts and ts >= start:
                    rows.append(rec)
    except OSError:
        return None
    if not rows:
        return {"count": 0, "wins": 0, "profit_abs": 0.0, "winrate": None,
                "best": None, "worst": None, "exit_reasons": {}, "pairs": []}
    wins = sum(1 for r in rows if (r.get("profit_abs") or 0) > 0)
    pnl = sum((r.get("profit_abs") or 0) for r in rows)
    by_pair = {}
    reasons = {}
    for r in rows:
        p = r.get("pair") or "?"
        by_pair[p] = by_pair.get(p, 0.0) + (r.get("profit_abs") or 0)
        k = r.get("exit_reason") or "?"
        reasons[k] = reasons.get(k, 0) + 1
    best = max(by_pair.items(), key=lambda kv: kv[1])
    worst = min(by_pair.items(), key=lambda kv: kv[1])
    return {"count": len(rows), "wins": wins, "profit_abs": round(pnl, 4),
            "winrate": round(wins / len(rows), 4),
            "best": {"pair": best[0], "profit_abs": round(best[1], 4)},
            "worst": {"pair": worst[0], "profit_abs": round(worst[1], 4)},
            "exit_reasons": reasons,
            "pairs": sorted(by_pair, key=lambda p: -abs(by_pair[p]))[:5]}


def _p5():
    p = packs.load_json(packs.P5_PROGRESS)
    crit = p.get("criteria") or {}
    passed = [k for k, v in crit.items() if (v or {}).get("pass")]
    return {
        "weeks_running": p.get("weeks_running"),
        "closed_trades": p.get("closed_trades"),
        "all_pass": p.get("all_pass"),
        "passed": passed,
        "pending": p.get("pending"),
        "next_trade_milestone": p.get("next_trade_milestone"),
        "next_week_milestone": p.get("next_week_milestone"),
        "silence_days": (p.get("silence") or {}).get("days_without_new_close"),
        "silence_alerting": (p.get("silence") or {}).get("alerting"),
    }


def _farm(start):
    gaps = packs.load_json(packs.FARM_GAPS)
    props = []
    for rec in packs.load_jsonl(packs.PROPOSE_LEDGER):
        ts = packs.parse_ts(rec.get("ts"))
        if ts and ts >= start:
            props.append({"id": rec.get("id"), "action": rec.get("action"), "kind": rec.get("kind"),
                          "pairs": rec.get("pairs"), "date": rec.get("date")})
    rejected = []
    for rec in packs.load_jsonl(packs.ALERTS):
        if rec.get("tag") != "autoapply-reject":
            continue
        ts = packs.parse_ts(rec.get("ts"))
        if ts and ts >= start:
            rejected.append(packs.clip_ellipsis(rec.get("raw") or rec.get("msg"), 120))
    results = []
    for p in packs.glob_files(os.path.join(packs.FARM_RESULTS, "*.json"), 3, by="mtime"):
        results.append(os.path.basename(p).replace(".json", ""))
    top = []
    for c in (gaps.get("candidates") or [])[:2]:
        top.append({"gap_id": c.get("gap_id"), "hypothesis": packs.clip_ellipsis(c.get("hypothesis"), 80),
                    "priority": c.get("priority"), "requires_user": c.get("requires_user")})
    queue = packs.listing(packs.FARM_QUEUE)
    return {
        "gaps_as_of": gaps.get("as_of"),
        "proposals_in_window": props,
        "autoapply_rejected": rejected,
        "results_in_window": results,
        "queue": queue,
        "staging": packs.listing(packs.FARM_STAGING),
        "gaps_top": top,
    }


def _intel(start):
    days = []
    for p in packs.glob_files(os.path.join(packs.INTEL_DIR, "intel5-*.md")):
        m = re.search(r"(\d{4}-\d{2}-\d{2})\.md$", os.path.basename(p))
        if not m:
            continue
        ts = packs.parse_ts(m.group(1) + "T00:00:00+08:00")
        if not ts or ts < start:
            continue
        try:
            with open(p, encoding="utf-8") as f:
                text = f.read()
        except OSError:
            continue
        high = len(re.findall(r"## [^\n]*高风险", text))
        delta = ""
        for line in text.splitlines()[:15]:
            if "今日增量" in line:
                delta = packs.clip_ellipsis(line.replace("*", ""), 90)
        days.append({"day": m.group(1), "high_risk_sections": high, "delta": delta})
    return {"days": days, "high_risk_total": sum(d["high_risk_sections"] for d in days)}


def _alerts(start):
    by_tag, by_level, rows = {}, {}, []
    for rec in packs.load_jsonl(packs.ALERTS):
        ts = packs.parse_ts(rec.get("ts"))
        if not ts or ts < start:
            continue
        tag = rec.get("tag") or "?"
        by_tag[tag] = by_tag.get(tag, 0) + 1
        lv = rec.get("level") or "legacy"  # 2026-11-18 前的记录没有 level 字段
        by_level[lv] = by_level.get(lv, 0) + 1
        rows.append(rec)
    uf = [r for r in packs.load_jsonl(packs.UNIT_FAILS) if (packs.parse_ts(r.get("at")) or start) >= start]
    return {"total": len(rows), "by_tag": by_tag, "by_level": by_level,
            "unit_failures": len(uf),
            "unit_failures_digest": [packs.clip_ellipsis("%s %s" % (r.get("unit"), r.get("tail")), 140) for r in uf[:5]]}


def _drill_block(drill):
    """恢复演练（restore_drill.py）口径（2026-11-25 P4）。

    这个脚本部署在 PRIMARY、没有自动调用者，也不在每日链里（见 ops 审计 §4.4）。周报原先只报
    ok/elapsed_s，于是一份几周前的演练看起来和昨晚刚跑的一样新。这里补 age_days/stale：
    stale=true 表示超过 30 天没重跑，读周报的人应当把它当成"未验证"，而不是"已验证"。
    """
    if not drill:
        return None
    age_s = packs.age_seconds(packs.RESTORE_DRILL)
    age_d = None if age_s is None else age_s / 86400.0
    return {
        "ok": drill.get("ok"),
        "elapsed_s": drill.get("elapsed_s"),
        "age_days": None if age_d is None else round(age_d, 1),
        "stale": (age_d is None) or age_d > 30,
    }


def _ops():
    sc = packs.load_json(packs.SELFCHECK_JSON)
    da = packs.load_json(packs.DATA_AUDIT)
    drill = packs.load_json(packs.RESTORE_DRILL)
    snap = packs.load_json(packs.HOST_SNAPSHOT)
    disk = snap.get("disk") or {}
    return {
        "selfcheck_ok": sc.get("ok"),
        "selfcheck_fails": sc.get("fails"),
        "data_audit_status": da.get("status"),
        "restore_drill": _drill_block(drill),
        "disk": {"srv_used_pct": disk.get("srv_used_pct"), "root_used_pct": disk.get("root_used_pct")},
        "srv_free_gb": disk.get("srv_free_gb"),
        "uptime_days": snap.get("uptime_days"),
    }


def _budget(start):
    """LLM 预算（AI-2.6）：近 7 天逐日用量与当日上限，看"有没有失控"。"""
    st = packs.load_json(packs.BUDGET_STATE)
    cfg = packs.load_json(packs.BUDGET_CFG)
    per = {}
    try:
        with open(packs.MAGPIE_USAGE, encoding="utf-8") as f:
            lines = f.readlines()[-20000:]
    except OSError:
        lines = []
    for ln in lines:
        ln = ln.strip()
        if not ln:
            continue
        try:
            rec = json.loads(ln)
        except ValueError:
            continue
        ts = packs.parse_ts(rec.get("t"))
        if not ts or ts < start:
            continue
        day = ts.astimezone(packs.CST).strftime("%Y-%m-%d")
        per[day] = per.get(day, 0) + (rec.get("in") or 0) + (rec.get("out") or 0)
    return {
        "daily_limit": cfg.get("daily_tokens_limit"),
        "today": {"used": st.get("tokens_used"), "pct": st.get("pct"), "exhausted": st.get("exhausted")},
        "per_day": per,
        "week_total": sum(per.values()),
        "days_over_limit": sorted(d for d, v in per.items() if cfg.get("daily_tokens_limit") and v > cfg["daily_tokens_limit"]),
    }


def _hermes(start):
    per, total_p, total_c, runs = {}, 0, 0, 0
    for rec in packs.load_jsonl(packs.HERMES_USAGE):
        ts = packs.parse_ts(rec.get("ts"))
        if not ts or ts < start:
            continue
        jid = rec.get("job_id") or "?"
        d = per.setdefault(jid, {"runs": 0, "prompt_tokens": 0, "completion_tokens": 0,
                                 "duration_ms": 0, "errors": 0})
        d["runs"] += 1
        d["prompt_tokens"] += rec.get("prompt_tokens") or 0
        d["completion_tokens"] += rec.get("completion_tokens") or 0
        d["duration_ms"] += rec.get("duration_ms") or 0
        if rec.get("error"):
            d["errors"] += 1
        total_p += rec.get("prompt_tokens") or 0
        total_c += rec.get("completion_tokens") or 0
        runs += 1
    return {"runs": runs, "prompt_tokens": total_p, "completion_tokens": total_c,
            "total_tokens": total_p + total_c, "by_job": per}


def _daily_reviews(start):
    out = []
    for p in packs.glob_files(os.path.join(packs.DAILY_REVIEW_DIR, "*.json"), WINDOW_DAYS):
        d = packs.load_json(p)
        out.append({"file": os.path.basename(p), "ok": d.get("ok"), "notes": packs.clip_ellipsis(d.get("summary") or "", 90)})
    return out


def collect():
    now = datetime.now(packs.CST)
    start = now - timedelta(days=WINDOW_DAYS)
    start_utc = start.astimezone(timezone.utc)
    pack = {
        "as_of": now.isoformat(timespec="seconds"),
        "window": {"from": start.strftime("%Y-%m-%d"), "to": now.strftime("%Y-%m-%d"), "days": WINDOW_DAYS},
        "trades": _trades(start_utc),
        "p5": _p5(),
        "farm": _farm(start_utc),
        "intel": _intel(start_utc),
        "alerts": _alerts(start_utc),
        "ops": _ops(),
        "hermes": _hermes(start_utc),
        "budget": _budget(start_utc),
        "daily_reviews": _daily_reviews(start_utc),
    }
    return pack


def main(argv=None):
    args = argv if argv is not None else sys.argv[1:]
    pack = collect()
    if "--json" in args:
        print(json.dumps(pack, ensure_ascii=False, indent=1))
        return 0
    os.makedirs(os.path.dirname(OUT), exist_ok=True)
    tmp = OUT + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(pack, f, ensure_ascii=False)
        f.write("\n")
    os.replace(tmp, OUT)
    tr = pack.get("trades") or {}
    print("weekly_pack: %d bytes | trades=%s pnl=%s | alerts=%s | hermes_tokens=%s" % (
        os.path.getsize(OUT), tr.get("count"), tr.get("profit_abs"),
        (pack.get("alerts") or {}).get("total"), (pack.get("hermes") or {}).get("total_tokens")))
    return 0


if __name__ == "__main__":
    sys.exit(main())
