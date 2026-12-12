#!/usr/bin/env python3
"""晨报数据包（v1，2026-11-18）：把 Hermes 09:05 晨报要读的十几个大文件压成一个小 JSON。

为什么要有它：改之前晨报 prompt 让它自己去读 host_snapshot / p5_progress / farm_gaps /
intel5-*.md / scores-*.json / eval-*.json / farm 队列，单次 prompt 1,468,731 tokens、
耗时 8 分 40 秒，还把当天的 credits 吃掉一大截，而且它引用的 audit_replica.json 与
digest.json 路径根本不存在（一个在 /srv/incoming 未挂载、一个是 digest_last.json），
于是每天在"读不到"上白花 token。

现在由本脚本在每日链里（08:50 CST）预先聚合，晨报只读 /srv/ft-dryrun/reports/brief_pack.json。
原则与 digest 一致：只复用已有事实，字段取不到就写 null，绝不把"没取到"渲染成"异常"。

用法：
  brief_pack.py           生成 reports/brief_pack.json
  brief_pack.py --json    只打印，不写文件
"""
import json
import os
import re
import sys
import time
from datetime import datetime, timezone

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import digest  # noqa: E402
import lib.packs as packs  # noqa: E402

# 产物路径与读取口径统一在 ops/lib/packs.py（APP 派生，FT_ROOT 可覆盖）
OUT = packs.BRIEF_PACK


def _intel():
    """情报日报：优先读机器可读的 intel5-*.json（结构化、有 risk/held/entities），
    markdown 只作兜底。给判读层的关键增量是 held_high_risk——"高风险且涉及持仓/白名单"，
    这是提案者唯一有资格据此提假设的信号（提案仍走 farm/staging → queue → 人工准入）。
    """
    path = packs.latest_intel("json")
    if not path:
        return _intel_md()
    doc = packs.load_json(path)
    day = doc.get("day") or ""
    if not day:
        m = re.search(r"(\d{4}-\d{2}-\d{2})\.json$", os.path.basename(path))
        day = m.group(1) if m else ""
    fresh = day == datetime.now(packs.CST).strftime("%Y-%m-%d")
    out = {"day": day, "fresh": fresh}
    if not fresh or not doc:
        return out
    chans = doc.get("channels") or []
    high = [c for c in chans if str(c.get("risk") or "").lower() == "high"]
    held_high = [c for c in high if c.get("held")]
    out["channels"] = [{"name": packs.clip_dot(c.get("name"), 50), "risk": c.get("risk"),
                        "held": bool(c.get("held")), "affected": packs.clip_dot(c.get("affected"), 70)}
                       for c in chans[:6]]
    out["high_risk"] = [{"name": packs.clip_dot(c.get("name"), 50), "held": bool(c.get("held")),
                         "affected": packs.clip_dot(c.get("affected"), 70),
                         "events": [packs.clip_dot(e.get("title_zh") or e.get("title"), 100)
                                    for e in (c.get("events") or [])[:2]]}
                        for c in high[:3]]
    out["held_high_risk"] = [packs.clip_dot(c.get("name"), 50) for c in held_high[:3]]
    out["events"] = [packs.clip_dot(e.get("title_zh") or e.get("title"), 100)
                     for c in chans for e in (c.get("events") or [])][:3]
    cov = doc.get("coverage") or {}
    out["cover"] = packs.clip_dot("抓取 %s → 相关 %s → 聚类 %s → 摘要池 %s" % (
        cov.get("raw"), cov.get("after_filter"), cov.get("dedup_groups"), cov.get("digest")), 100)
    nov = doc.get("novelty") or {}
    out["delta"] = packs.clip_dot("新增 %s ｜ 后续 %s ｜ 重现 %s" % (
        nov.get("new"), nov.get("followup"), nov.get("repeat")), 60)
    out["section_n"] = len(chans)
    return out


def _intel_md():
    path = packs.latest_intel("md")
    if not path:
        return None
    base = os.path.basename(path)
    m = re.search(r"(\d{4}-\d{2}-\d{2})\.md$", base)
    day = m.group(1) if m else ""
    fresh = day == datetime.now(packs.CST).strftime("%Y-%m-%d")
    out = {"day": day, "fresh": fresh}
    if not fresh:
        return out
    txt = packs.read_text(path)
    head, sections, events = {}, [], []
    for ln in txt.splitlines():
        s = ln.strip()
        plain = s.replace("**", "")
        if plain.startswith("覆盖：抓取"):
            head["cover"] = packs.clip_dot(plain.split("：", 1)[1], 120)
        elif plain.startswith("今日增量："):
            head["delta"] = packs.clip_dot(plain.split("：", 1)[1], 80)
        elif plain.startswith("当前持仓："):
            head["pos"] = packs.clip_dot(plain, 80)
        if s.startswith("## "):
            sections.append(packs.clip_dot(s[3:], 90))
        elif (s.startswith("- 【") or s.startswith("- [")) and len(events) < 3:
            events.append(packs.clip_dot(s.lstrip("- "), 130))
    high = [x for x in sections if "高" in x]
    out.update(head)
    out["sections"] = sections[:6]
    out["section_n"] = len(sections)
    out["high_risk_sections"] = high[:3]
    out["held_high_risk"] = high[:3]
    out["events"] = events
    return out


def _farm():
    gaps = packs.load_json(packs.FARM_GAPS)
    ctx = gaps.get("context") or {}
    top = []
    for c in (gaps.get("candidates") or [])[:3]:
        top.append({
            "gap_id": c.get("gap_id"),
            "kind": c.get("kind"),
            "priority": c.get("priority"),
            "requires_user": c.get("requires_user"),
            "hypothesis": packs.clip_dot(c.get("hypothesis"), 90),
            "pairs": (c.get("pairs") or [])[:3],
        })
    today = datetime.now(packs.CST).strftime("%Y%m%d")
    staging = packs.listing(packs.FARM_STAGING)
    queue = packs.listing(packs.FARM_QUEUE)
    results = []
    files = packs.glob_files(os.path.join(packs.FARM_RESULTS, "*.json"), 2, by="mtime")
    for p in files:
        d = packs.load_json(p)
        results.append({"id": os.path.basename(p).replace(".json", ""),
                        "summary": packs.clip_dot(json.dumps(d.get("summary") or d, ensure_ascii=False), 220)})
    return {
        "gaps_as_of": gaps.get("as_of"),
        # 队列深度以实际目录为准：farm_gaps.context 是 00:51 扫描时的快照，
        # 之后准入的提案不在里面（否则晨报会出现"深度 0 但队列有 1 条"的自相矛盾）。
        "queue_depth": len(queue),
        "gaps_queue_depth": ctx.get("queue_depth"),
        "queue_full": ctx.get("queue_full"),
        "day_full": ctx.get("day_full"),
        "today_accepted": ctx.get("today_accepted"),
        "staging": staging,
        "staging_today": [n for n in staging if today in n],
        "queue": queue,
        "gaps_top": top,
        "last_results": results,
        # 提案闭环：propose_ledger 的 ts 是 20261116T020756Z 紧凑格式，不能走 _jsonl_last 的时间过滤
        "feedback": [{"id": r.get("id"), "action": r.get("action"), "date": r.get("date")}
                     for r in packs.load_jsonl_tail(packs.PROPOSE_LEDGER, 5)],
    }


def _alerts(hours=24):
    rows = packs.load_jsonl_since(packs.ALERTS, hours)
    by_tag, notable, critical = {}, [], 0
    for rec in rows:
        tag = rec.get("tag") or "?"
        by_tag[tag] = by_tag.get(tag, 0) + 1
        lv = rec.get("level")
        if lv == "critical":
            critical += 1
        if len(notable) < 6 and (lv in ("critical", "high")
                                 or tag in ("digest", "kill-switch", "unit-fail")):
            raw = rec.get("raw") or rec.get("msg") or ""
            notable.append("%s(%s): %s" % (tag, lv, packs.clip_dot(raw, 110)))
    # 旧记录可能没有 level 字段，导致 notable 空着 —— 少样本时全部列出，宁可多写不要"读不到"。
    if not notable:
        for rec in rows[-3:]:
            raw = rec.get("raw") or rec.get("msg") or ""
            notable.append("%s(%s): %s" % (rec.get("tag") or "?", rec.get("level"), packs.clip_dot(raw, 110)))
    return {"total": len(rows), "by_tag": by_tag, "critical": critical, "notable": notable}


def _live():
    """freqtrade REST 的只读快照（ops/live_status.py 每 5 分钟刷新）。"""
    doc = packs.load_json(packs.LIVE_STATUS)
    if not doc:
        return {"ok": False, "error": "live_status.json 不存在（ft-live-status.timer 未运行？）"}
    age = packs.age_seconds(packs.LIVE_STATUS)
    age_min = None if age is None else round(age / 60.0, 1)
    out = {"ok": doc.get("ok"), "as_of": doc.get("as_of"), "age_min": age_min,
           "error": doc.get("error")}
    if doc.get("ok"):
        out["engine"] = doc.get("engine")
        out["trades"] = doc.get("trades")
        out["profit"] = doc.get("profit")
        out["whitelist_count"] = (doc.get("whitelist") or {}).get("count")
    return out


def _cost():
    """额度水位：magpie 的 credits 与近 7 天 token（只读 /root/.config/magpie）。"""
    out = {}
    credits = packs.load_json(packs.MAGPIE_CREDITS)
    for _key, rec in (credits or {}).items():
        if not isinstance(rec, dict):
            continue
        last = rec.get("last") or {}
        total = last.get("total")
        used = last.get("used")
        days = {k: v for k, v in (rec.get("days") or {}).items() if isinstance(v, (int, float))}
        # magpie 只在它的面板被打开时刷新 credit 采样，经常是几天前的快照；
        # 样本陈旧或天数为 1 时不给"剩余天数"这种会被误读的结论。
        age_h = None
        try:
            stamp = (last.get("at") or "").replace("Z", "+00:00")
            age_h = round((time.time() - datetime.fromisoformat(stamp).timestamp()) / 3600.0, 1)
        except (ValueError, TypeError):
            age_h = None
        avg = round(sum(days.values()) / len(days), 3) if len(days) >= 2 else None
        out["credits"] = {
            "used": used, "total": total, "since": rec.get("since"), "sample_at": last.get("at"),
            "sample_age_h": age_h, "days_recorded": len(days), "avg_per_day": avg,
            "days_left": round((total - used) / avg, 1) if (avg and used is not None and total) else None,
            "stale": bool(age_h is None or age_h > 48 or len(days) < 2),
        }
        break
    tokens = 0
    requests = 0
    cutoff = time.time() - 7 * 86400
    try:
        with open(packs.MAGPIE_USAGE, encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                try:
                    rec = json.loads(line)
                except ValueError:
                    continue
                ts = rec.get("t") or ""
                try:
                    epoch = datetime.fromisoformat(ts.replace("Z", "+00:00")).timestamp()
                except (ValueError, TypeError):
                    continue
                if epoch < cutoff:
                    continue
                requests += 1
                tokens += (rec.get("in") or 0) + (rec.get("out") or 0)
    except OSError:
        pass
    out["tokens_7d"] = tokens
    out["requests_7d"] = requests
    return out


def _budget():
    """LLM 预算（AI-2.6）：由 budget_guard.py 每 15 分钟刷新，这里只读快照。"""
    st = packs.load_json(packs.BUDGET_STATE)
    if not st:
        return {"tokens_used": None, "tokens_limit": None, "pct": None, "exhausted": None}
    return {
        "day": st.get("day"),
        "as_of": st.get("as_of"),
        "tokens_used": st.get("tokens_used"),
        "tokens_limit": st.get("tokens_limit"),
        "pct": st.get("pct"),
        "remaining_tokens": st.get("remaining_tokens"),
        "requests": st.get("requests"),
        "cache_read": st.get("cache_read"),
        "exhausted": st.get("exhausted"),
    }


def _contract(hours=24):
    """数据契约违约（ops/contract_check.py 写入）。"""
    rows = packs.load_jsonl_since(packs.CONTRACT_LOG, hours, limit=200)
    return {"violations_24h": len(rows),
            "recent": ["%s %s %s" % (r.get("pack"), r.get("kind"), packs.clip_dot(r.get("detail"), 80)) for r in rows[-3:]]}


def _unit_failures(hours=24):
    rows = packs.load_jsonl_since(packs.UNIT_FAILS, hours, limit=200)
    out = []
    for rec in rows[-5:]:
        out.append("%s result=%s: %s" % (rec.get("unit"), rec.get("result"), packs.clip_dot(rec.get("tail"), 110)))
    return {"count": len(rows), "recent": out}


def _ft_agent():
    txt = packs.read_text(packs.FT_AGENT_LATEST)
    headline, findings = "", []
    for ln in txt.splitlines():
        s = ln.strip()
        if not headline and s.startswith("**") and s.endswith("**") and "条" in s:
            headline = packs.clip_dot(s.strip("*"), 40)
        if not s.startswith("|"):
            continue
        cells = [c.strip() for c in s.strip("|").split("|")]
        if len(cells) < 3:
            continue
        if cells[0] not in ("critical", "high", "warn", "info"):
            continue
        findings.append("%s %s: %s" % (cells[0], cells[1].strip("`"), packs.clip_dot(cells[2], 70)))
    return {"headline": headline, "count": len(findings), "findings": findings[:6]}


def _hermes():
    jobs_path = packs.hermes_jobs_path()
    data = packs.load_json(jobs_path)
    job = next((j for j in (data.get("jobs") or [])
                if j.get("name") == "astrolabe-morning-brief"), None)
    ok, reason = digest._hermes_brief_healthy()
    return {
        "brief_healthy": bool(ok),
        "brief_reason": reason,
        "brief_last_run": (job or {}).get("last_run_at"),
        "brief_last_status": (job or {}).get("last_status"),
        "brief_deliver": (job or {}).get("deliver"),
    }


def _autonomy():
    """AUTONOMY-8: daily autonomy readiness for the morning brief."""
    d = packs.load_json(packs.AUTONOMY)
    if not d:
        return {"generated_at": None, "can_submit_now": None,
                "why_not": ["autonomy_readiness.json not generated"]}
    return {
        "generated_at": d.get("generated_at"),
        "channel_open": d.get("channel_open"),
        "pending_candidate": d.get("pending_candidate"),
        "submits_24h": d.get("submits_24h"),
        "can_submit_now": d.get("can_submit_now"),
        "why_not": (d.get("why_not") or [])[:4],
        "gate": d.get("gate"),
    }


def collect():
    base = digest.collect()
    p5 = packs.load_json(packs.P5_PROGRESS)
    rep = packs.load_json(packs.AUDIT_REPLICA)
    drift = packs.load_json(packs.DRIFT_SCAN)
    snap = packs.load_json(packs.HOST_SNAPSHOT)
    now = datetime.now(timezone.utc)
    rep_age = packs.age_seconds(packs.AUDIT_REPLICA)
    replica_age = None if rep_age is None else round(rep_age / 3600.0, 1)

    pack = {
        "as_of": now.isoformat(),
        "day_cst": datetime.now(packs.CST).strftime("%Y-%m-%d"),
        "selfcheck": {"ok": base.get("ok"), "fails": (base.get("fails") or [])[:6],
                      "ok_text": "正常" if base.get("ok") else "异常"},
        "engine": {
            "running": base.get("engine_running"),
            "state": base.get("engine_state"),
            "dry_run": base.get("dry_run"),
            "open_trades": base.get("open_trades"),
            "closed_trades": base.get("closed_trades"),
            "equity": base.get("starting_equity"),
            "high_water": base.get("high_water"),
            "dd_pct": base.get("dd_t_pct"),
            "candle_age_h": base.get("candle_age_h"),
        },
        "fresh": {
            "backup_age_h": base.get("backup_age_h"),
            "report_age_h": base.get("report_age_h"),
            "replica_age_h": replica_age if replica_age is not None else base.get("replica_age_h"),
        },
        "audit_replica": {
            "ok": rep.get("ok"),
            "at": rep.get("at"),
            "age_h": replica_age,
            "members": rep.get("members"),
            "diffs": len(rep.get("diffs") or []),
            "diffs_sample": [ packs.clip_dot(json.dumps(d, ensure_ascii=False), 120) for d in (rep.get("diffs") or [])[:2] ],
        },
        "audit_daily": {"status": base.get("audit_status"), "findings": base.get("audit_findings")},
        "autonomy": _autonomy(),
        "freeze": {"version": base.get("freeze_version"), "drift": base.get("drift"),
                   "pairs": len((packs.load_json(packs.FREEZE).get("pairs") or [])) or None},
        "p5": {
            # 布尔值改成人话：模型转写 true/false 时会被投递层吃成 "***"（实测 2026-11-18/20 两次），
            # 直接给它一个中文串，让它照抄。
            "all_pass_text": "全部通过" if p5.get("all_pass") else "未全部通过",
            "as_of": p5.get("as_of"),
            "weeks_running": p5.get("weeks_running"),
            "closed_trades": p5.get("closed_trades"),
            "all_pass": p5.get("all_pass"),
            "pending": p5.get("pending"),
            "next_trade_milestone": p5.get("next_trade_milestone"),
            "next_week_milestone": p5.get("next_week_milestone"),
            "silence": p5.get("silence"),
        },
        "drift_scan": {"status_now": drift.get("status_now"), "as_of": drift.get("as_of"),
                       "n_independent": drift.get("n_independent")},
        "host": {"engine_status": snap.get("engine_status"),
                 "srv_used_pct": (snap.get("disk") or {}).get("srv_used_pct"),
                 "root_used_pct": (snap.get("disk") or {}).get("root_used_pct"),
                 "mem_available_mb": (snap.get("memory") or {}).get("available_mb"),
                 "uptime_days": snap.get("uptime_days")},
        "farm": _farm(),
        "intel": _intel(),
        "alerts": _alerts(),
        "unit_failures": _unit_failures(),
        "ft_agent": _ft_agent(),
        "hermes": _hermes(),
        "live": _live(),
        "cost": _cost(),
        "contract": _contract(),
        "budget": _budget(),
    }

    action = []
    if base.get("ok") is False:
        action.append("selfcheck 失败 %d 项：%s" % (len(base.get("fails") or []), "；".join((base.get("fails") or [])[:3])))
    if replica_age is None:
        action.append("对账副本文件缺失（/srv/incoming/audit_replica.json）")
    elif replica_age > 28:
        action.append("对账副本 %.0fh 未更新" % replica_age)
    if rep and rep.get("ok") is False:
        action.append("独立对账发现 %d 处差异" % len(rep.get("diffs") or []))
    if (base.get("backup_age_h") or 0) > 26:
        action.append("备份 %.0fh 未更新" % base["backup_age_h"])
    if (base.get("report_age_h") or 0) > 26:
        action.append("日报 %.0fh 未更新" % base["report_age_h"])
    it = pack.get("intel") or {}
    if it and it.get("fresh") is False:
        action.append("今日情报日报未生成（最新 %s）" % it.get("day"))
    silence = (p5.get("silence") or {})
    if silence.get("alerting"):
        action.append("P5 静默 %.1f 天无新平仓（阈值 %s 天）" % (silence.get("days_without_new_close") or 0,
                                                          silence.get("threshold_days")))
    # 漂移扫描的 as_of 是"最后一个样本窗口"而非运行时间：没有新平仓时它本来就不动，
    # 所以这里看产物 mtime，只有扫描任务本身停止产出才值得报。
    drift_age = packs.age_seconds(packs.DRIFT_SCAN)
    drift_age_h = None if drift_age is None else drift_age / 3600.0
    if drift_age_h is None:
        action.append("漂移扫描产物缺失（reports/drift_scan.json）")
    elif drift_age_h > 48:
        action.append("漂移扫描 %d 小时未产出（窗口停在 %s）" % (drift_age_h, drift.get("as_of")))
    uf = pack["unit_failures"]
    if uf.get("count"):
        action.append("过去 24h 有 %d 次单元失败（见 reports/unit_failures.jsonl）" % uf["count"])
    bud = pack.get("budget") or {}
    if bud.get("exhausted") is True:
        action.append("LLM 预算已用尽（%s/%s tokens），研究类任务已停" % (bud.get("tokens_used"), bud.get("tokens_limit")))
    elif (bud.get("pct") or 0) >= 90:
        action.append("LLM 预算已用 %.0f%%（%s/%s tokens）" % (bud.get("pct"), bud.get("tokens_used"), bud.get("tokens_limit")))
    # 告警条数本身不构成"要你动"：它已写在晨报第⑥段。只有关键级告警未送达才需要人看。
    al = pack["alerts"]
    if al.get("critical"):
        action.append("过去 24h 有 %d 条 critical 告警（见 reports/alerts.jsonl）" % al["critical"])
    live = pack["live"]
    if not live.get("ok"):
        action.append("实时状态不可用：%s" % live.get("error"))
    elif (live.get("age_min") or 0) > 20:
        action.append("实时状态 %.0f 分钟未刷新（ft-live-status.timer）" % live["age_min"])
    ct = pack["contract"]
    if ct.get("violations_24h"):
        action.append("数据契约违约 %d 处：%s" % (ct["violations_24h"], "；".join(ct.get("recent") or [])))
    cost = ((pack["cost"].get("credits")) or {})
    if cost.get("days_left") is not None and cost["days_left"] < 14:
        action.append("LLM 额度约 %s 天耗尽（已用 %s/%s，均速 %s/天）" % (
            cost["days_left"], cost.get("used"), cost.get("total"), cost.get("avg_per_day")))
    elif False:  # 2026-11-20：credits 采样是 magpie 面板的副产品（停在 11-14），
        # 沙箱侧修不了、也不是我们的约束（真正的闸门是 budget_guard 的 tokens）。
        # 天天报它只会把"需要你动"变成噪音，所以只留在 cost.credits 里做参考。
        action.append("额度采样已过时（%s 小时前，%s 天记录），只能按近 7 天 tokens=%s 估算" % (
            cost.get("sample_age_h"), cost.get("days_recorded"), pack["cost"].get("tokens_7d")))
    pack["needs_action"] = action
    return pack


def main():
    pack = collect()
    text = json.dumps(pack, ensure_ascii=False, indent=1)
    if "--json" in sys.argv[1:]:
        print(text)
        return 0
    os.makedirs(packs.REPORTS, exist_ok=True)
    tmp = OUT + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        f.write(text)
    os.replace(tmp, OUT)
    print("brief_pack: %d bytes, needs_action=%d" % (os.path.getsize(OUT), len(pack.get("needs_action") or [])))
    for a in pack.get("needs_action") or []:
        print("  ! " + a)
    return 0


if __name__ == "__main__":
    sys.exit(main())
