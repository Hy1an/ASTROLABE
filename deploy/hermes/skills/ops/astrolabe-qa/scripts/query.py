#!/usr/bin/env python3
"""ASTROLABE 只读问答聚合器（沙箱内运行，2026-11-18）。

回答"现在怎么样 / 为什么 / 上周怎么样"这类问题时**只跑这一个脚本**，
不要 grep reports/ 下的大文件（历史上晨报就是这样把 147 万 tokens 烧掉的）。

数据源（均为沙箱内的只读挂载）：
  reports/brief_pack.json   每日 08:51 CST 聚合的当日全景（首选）
  reports/weekly_pack.json  每周日 19:50 CST 聚合的周报全景
  reports/p5_progress.json / farm_gaps.json / unit_failures.jsonl / alerts.jsonl（兜底与补充）

用法：
  query.py              # 概览：状态 + P5 + 农场 + 告警计数
  query.py status|p5|farm|intel|alerts|unit|weekly|all
字段缺失一律打印 "读不到"，绝不猜。
"""
import json
import os
import sys

R = "/srv/ft-dryrun/reports"


def j(name):
    try:
        with open(os.path.join(R, name), encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return {}


def lines_jsonl(name, limit=200):
    out = []
    try:
        with open(os.path.join(R, name), encoding="utf-8") as f:
            for ln in f.readlines()[-limit:]:
                ln = ln.strip()
                if not ln:
                    continue
                try:
                    out.append(json.loads(ln))
                except ValueError:
                    continue
    except OSError:
        return []
    return out


def g(d, *path, default=None):
    cur = d
    for p in path:
        if not isinstance(cur, dict) or p not in cur:
            return default
        cur = cur[p]
    return cur if cur is not None else default


def f(v, suffix=""):
    return "%s%s" % (v, suffix) if v is not None else "读不到"


def sec_status(bp):
    out = ["[状态]"]
    out.append("  as_of=%s" % f(bp.get("as_of")))
    out.append("  selfcheck.ok=%s fails=%s" % (f(g(bp, "selfcheck", "ok")), f(g(bp, "selfcheck", "fails"))))
    out.append("  engine running=%s state=%s dry_run=%s equity=%s dd=%s%% candle_age=%sh" % (
        f(g(bp, "engine", "running")), f(g(bp, "engine", "state")), f(g(bp, "engine", "dry_run")),
        f(g(bp, "engine", "equity")), f(g(bp, "engine", "dd_pct")), f(g(bp, "engine", "candle_age_h"))))
    out.append("  open_trades=%s closed_trades=%s high_water=%s" % (
        f(g(bp, "engine", "open_trades")), f(g(bp, "engine", "closed_trades")), f(g(bp, "engine", "high_water"))))
    out.append("  fresh: backup=%sh report=%sh replica=%sh" % (
        f(g(bp, "fresh", "backup_age_h")), f(g(bp, "fresh", "report_age_h")), f(g(bp, "fresh", "replica_age_h"))))
    rep = bp.get("audit_replica") or {}
    out.append("  audit_replica ok=%s age=%sh members=%s diffs=%s" % (
        f(rep.get("ok")), f(rep.get("age_h")), f(rep.get("members")), f(rep.get("diffs"))))
    pairs = g(bp, "freeze", "pairs")
    if pairs is None:
        try:  # freeze.json 在沙箱里是只读挂载，可直接数
            with open("/srv/ft-dryrun/freeze.json", encoding="utf-8") as fh:
                pairs = len((json.load(fh).get("pairs") or []))
        except (OSError, ValueError):
            pairs = None
    out.append("  freeze=%s pairs=%s" % (f(g(bp, "freeze", "version")), f(pairs)))
    return out


def sec_p5(bp):
    p = bp.get("p5") or j("p5_progress.json")
    silence = p.get("silence") or {}
    out = ["[P5]"]
    out.append("  weeks_running=%s/12 closed_trades=%s/30 all_pass=%s" % (
        f(p.get("weeks_running")), f(p.get("closed_trades")), f(p.get("all_pass"))))
    week_ms = p.get("next_week_milestone")
    if week_ms is None:
        week_ms = (j("p5_progress.json") or {}).get("next_week_milestone")
    out.append("  pending=%s next_milestone_trade=%s next_milestone_week=%s" % (
        f(p.get("pending")), f(p.get("next_trade_milestone")), f(week_ms)))
    out.append("  silence: %s 天无新平仓（阈值 %s，alerting=%s）" % (
        f(silence.get("days_without_new_close")), f(silence.get("threshold_days")), f(silence.get("alerting"))))
    return out


def sec_farm(bp):
    farm = bp.get("farm") or {}
    out = ["[农场]"]
    out.append("  gaps_as_of=%s queue_depth=%s queue_full=%s today_accepted=%s" % (
        f(farm.get("gaps_as_of")), f(farm.get("queue_depth")), f(farm.get("queue_full")),
        f(farm.get("today_accepted"))))
    out.append("  queue=%s" % (farm.get("queue") or []))
    out.append("  staging=%s" % (farm.get("staging") or []))
    top = (farm.get("gaps_top") or [])
    if top:
        t = top[0]
        out.append("  top_gap=%s priority=%s hypothesis=%s" % (
            f(t.get("gap_id")), f(t.get("priority")), f(t.get("hypothesis"))))
    fb = farm.get("feedback") or []
    if fb:
        out.append("  提案台账(近7天)=%s" % ["%s:%s" % (x.get("id"), x.get("action")) for x in fb])
    res = farm.get("last_results") or []
    out.append("  近期结果=%s" % (res if res else "无"))
    return out


def sec_intel(bp):
    it = bp.get("intel") or {}
    out = ["[情报]"]
    out.append("  day=%s fresh=%s" % (f(it.get("day")), f(it.get("fresh"))))
    out.append("  cover=%s" % f(it.get("cover")))
    out.append("  delta=%s" % f(it.get("delta")))
    out.append("  pos=%s" % f(it.get("pos")))
    if it.get("sections"):
        out.append("  sections=%s" % it.get("sections"))
    if it.get("events"):
        out.append("  events=%s" % (it.get("events") or [])[:3])
    return out


def sec_alerts(bp):
    al = bp.get("alerts") or {}
    out = ["[告警]"]
    out.append("  24h_total=%s by_tag=%s critical=%s" % (
        f(al.get("total")), f(al.get("by_tag")), f(al.get("critical"))))
    for n in (al.get("notable") or [])[:4]:
        out.append("  · %s" % n)
    uf = bp.get("unit_failures") or {}
    out.append("  unit_failures_24h=%s" % f(uf.get("count")))
    for r in (uf.get("recent") or [])[:2]:
        out.append("  · %s" % (r if isinstance(r, str) else json.dumps(r, ensure_ascii=False)[:160]))
    return out


def sec_unit():
    rows = lines_jsonl("unit_failures.jsonl", 30)
    out = ["[单元失败记录]"]
    if not rows:
        out.append("  reports/unit_failures.jsonl 无记录（或文件尚未生成）")
        return out
    for r in rows[-5:]:
        out.append("  · %s %s %s" % (r.get("at"), r.get("unit"), str(r.get("tail"))[:120]))
    return out


def sec_live(bp):
    """实时状态（reports/live_status.json，5 分钟刷新）。"""
    live = bp.get("live") or {}
    out = ["[实时]"]
    if not live.get("ok"):
        out.append("  不可用：%s" % f(live.get("error")))
        return out
    out.append("  as_of=%s age=%.1fmin" % (f(live.get("as_of")), live.get("age_min") or 0))
    eng = live.get("engine") or {}
    out.append("  engine state=%s dry_run=%s strategy=%s" % (
        f(eng.get("state")), f(eng.get("dry_run")), f(eng.get("strategy"))))
    tr = live.get("trades") or {}
    out.append("  open=%s 浮盈=%s pairs=%s" % (
        f(tr.get("open_count")), f(tr.get("open_profit_abs")), tr.get("open_pairs") or []))
    pr = live.get("profit") or {}
    out.append("  closed_pnl=%s all_pnl=%s winrate=%s closed_n=%s" % (
        f(pr.get("profit_closed_coin")), f(pr.get("profit_all_coin")),
        f(pr.get("winrate")), f(pr.get("closed_trade_count"))))
    out.append("  whitelist=%s" % f(live.get("whitelist_count")))
    return out


def sec_cost(bp):
    cost = bp.get("cost") or {}
    out = ["[成本]"]
    cr = cost.get("credits") or {}
    out.append("  credits used=%s/%s avg=%s/天 days_left=%s（采样 %s）" % (
        f(cr.get("used")), f(cr.get("total")), f(cr.get("avg_per_day")),
        f(cr.get("days_left")), f(cr.get("sample_at"))))
    out.append("  近 7 天 tokens=%s 请求=%s" % (f(cost.get("tokens_7d")), f(cost.get("requests_7d"))))
    return out


def sec_budget():
    st = j("budget_state.json")
    out = ["[预算]"]
    if not st:
        out.append("  reports/budget_state.json 不存在（budget_guard 未跑过）")
        return out
    out.append("  day=%s used=%s/%s (%.1f%%) requests=%s cache_read=%s exhausted=%s" % (
        f(st.get("day")), f(st.get("tokens_used")), f(st.get("tokens_limit")), st.get("pct") or 0,
        f(st.get("requests")), f(st.get("cache_read")), f(st.get("exhausted"))))
    ba = st.get("by_agent") or {}
    if ba:
        out.append("  by_agent=%s" % ba)
    return out


def sec_weekly():
    w = j("weekly_pack.json")
    out = ["[周报数据]"]
    if not w:
        out.append("  reports/weekly_pack.json 不存在（每周日 19:50 CST 才生成）")
        return out
    win = w.get("window") or {}
    out.append("  window=%s~%s" % (f(win.get("from")), f(win.get("to"))))
    t = w.get("trades") or {}
    out.append("  trades: count=%s winrate=%s pnl=%s best=%s worst=%s" % (
        f(t.get("count")), f(t.get("winrate")), f(t.get("profit_abs")),
        f((t.get("best") or {}).get("pair")), f((t.get("worst") or {}).get("pair"))))
    out.append("  alerts=%s by_tag=%s unit_failures=%s" % (
        f(g(w, "alerts", "total")), f(g(w, "alerts", "by_tag")), f(g(w, "alerts", "unit_failures"))))
    out.append("  hermes: runs=%s tokens=%s" % (
        f(g(w, "hermes", "runs")), f(g(w, "hermes", "total_tokens"))))
    bud = w.get("budget") or {}
    out.append("  budget: week_total=%s 上限/天=%s 超限天数=%s" % (
        f(bud.get("week_total")), f(bud.get("daily_limit")), f(bud.get("days_over_limit"))))
    return out


def main(argv=None):
    args = [a for a in (argv if argv is not None else sys.argv[1:]) if not a.startswith("-")]
    what = args[0] if args else "overview"
    bp = j("brief_pack.json")
    if not bp:
        print("reports/brief_pack.json 不存在或读不了 —— 先确认 daily_chain 的 brief-pack 步是否在跑。")
        return 1
    sections = {
        "status": lambda: sec_status(bp),
        "p5": lambda: sec_p5(bp),
        "farm": lambda: sec_farm(bp),
        "intel": lambda: sec_intel(bp),
        "alerts": lambda: sec_alerts(bp),
        "unit": sec_unit,
        "weekly": sec_weekly,
        "live": lambda: sec_live(bp),
        "cost": lambda: sec_cost(bp),
        "budget": sec_budget,
    }
    if what == "all":
        chosen = ["live", "status", "p5", "farm", "intel", "alerts", "unit", "cost", "budget", "weekly"]
    elif what == "overview":
        chosen = ["live", "status", "p5", "farm", "alerts"]
    elif what in sections:
        chosen = [what]
    else:
        print("未知分区：%s（可用：overview/status/p5/farm/intel/alerts/unit/weekly/all）" % what)
        return 2
    for name in chosen:
        print("\n".join(sections[name]()))
    return 0


if __name__ == "__main__":
    sys.exit(main())
