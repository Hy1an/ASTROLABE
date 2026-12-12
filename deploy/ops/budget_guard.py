#!/usr/bin/env python3
"""LLM 预算闸门（AI-2.6，2026-11-19）。

为什么要有它：研究自动化（P1）把"下一步做什么"交给模型之后，最贵的失败不是答错，
而是**无限重试**（改一版跑一版，每次几万 token）。本闸门是唯一的额度裁判：

  reports/budget_state.json   当日用量快照（晨报/周报/问答展示用）
  --need N                    给调用方（farm_hypothesis 等）的准入检查：exit 0 允许 / 3 拒绝
  --status / --json           一行摘要 / 完整 JSON（只读，不写盘）
  默认（无参数）              刷新状态并按阈值告警

口径：以 magpie **usage.jsonl 全客户端总量**为准，计 in+out；cache_read 单列（命中缓存很便宜，
不占预算但要看得到）。
阈值：warn_pct（默认 80%）→ 一条 high；100% → 一条 critical + exhausted=true（调用方据此停）。
配置：/srv/ft-dryrun/budget.json（缺失时用内置默认值，保证闸门永远可用）。
"""
import json
import os
import sys
import time
from datetime import datetime, timedelta, timezone

CONFIG = os.environ.get("FT_BUDGET_CONFIG", "/srv/ft-dryrun/budget.json")
USAGE = os.environ.get("FT_MAGPIE_USAGE", "/root/.config/magpie/usage.jsonl")
OUT = os.environ.get("FT_BUDGET_STATE", "/srv/ft-dryrun/reports/budget_state.json")
CST = timezone(timedelta(hours=8))

DEFAULTS = {
    "enabled": True,
    "daily_tokens_limit": 150000,
    "per_task_tokens_limit": 50000,
    "daily_requests_limit": 200,
    "warn_pct": 80,
}


def _json(path, default=None):
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return default if default is not None else {}


def config():
    cfg = dict(DEFAULTS)
    cfg.update({k: v for k, v in (_json(CONFIG, {}) or {}).items() if k in DEFAULTS})
    return cfg


def _day_of(rec):
    t = (rec.get("t") or "")[:19]
    try:
        return datetime.fromisoformat(t).replace(tzinfo=timezone.utc).astimezone(CST).strftime("%Y-%m-%d")
    except ValueError:
        return None


def usage_today(day=None, limit=20000):
    """扫 magpie 用量，返回当日 in+out（预算）、in/out/cache 明细与按 agent 分布。"""
    day = day or datetime.now(CST).strftime("%Y-%m-%d")
    out = {"day": day, "tokens": 0, "in": 0, "out": 0, "cache_read": 0, "requests": 0,
           "errors": 0, "by_agent": {}}
    try:
        with open(USAGE, encoding="utf-8") as f:
            lines = f.readlines()[-limit:]
    except OSError:
        return out
    for ln in lines:
        ln = ln.strip()
        if not ln:
            continue
        try:
            rec = json.loads(ln)
        except ValueError:
            continue
        if _day_of(rec) != day:
            continue
        tin, tout = rec.get("in") or 0, rec.get("out") or 0
        out["tokens"] += tin + tout
        out["in"] += tin
        out["out"] += tout
        out["cache_read"] += rec.get("cache_read") or 0
        out["requests"] += 1
        if (rec.get("status") or 200) >= 400:
            out["errors"] += 1
        agent = rec.get("agent") or "?"
        out["by_agent"][agent] = out["by_agent"].get(agent, 0) + tin + tout
    return out


def state(day=None):
    cfg = config()
    u = usage_today(day)
    limit = int(cfg["daily_tokens_limit"])
    pct = round(100.0 * u["tokens"] / limit, 1) if limit else None
    st = {
        "as_of": datetime.now(CST).isoformat(timespec="seconds"),
        "day": u["day"],
        "enabled": bool(cfg["enabled"]),
        "tokens_used": u["tokens"],
        "tokens_limit": limit,
        "pct": pct,
        "remaining_tokens": max(0, limit - u["tokens"]),
        "exhausted": bool(limit and u["tokens"] >= limit),
        "requests": u["requests"],
        "requests_limit": cfg["daily_requests_limit"],
        "per_task_tokens_limit": cfg["per_task_tokens_limit"],
        "warn_pct": cfg["warn_pct"],
        "cache_read": u["cache_read"],
        "errors": u["errors"],
        "by_agent": u["by_agent"],
    }
    if cfg["daily_requests_limit"] and u["requests"] >= int(cfg["daily_requests_limit"]):
        st["exhausted"] = True
        st["reason"] = "requests_limit"
    return st


def save(st):
    os.makedirs(os.path.dirname(OUT), exist_ok=True)
    tmp = OUT + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(st, f, ensure_ascii=False)
        f.write("\n")
    os.replace(tmp, OUT)


def alert(st):
    pct = st.get("pct") or 0
    try:
        import alert as alertmod  # noqa: WPS433
    except Exception as exc:  # noqa: BLE001
        print("budget: 无法加载 alert 模块: %s" % str(exc)[:100])
        return
    if st.get("exhausted"):
        alertmod.send("budget", "LLM 预算用尽（%s/%s tokens，%d 次请求）——研究任务必须暂停"
                      % (st["tokens_used"], st["tokens_limit"], st["requests"]), level="critical")
    elif pct >= float(st.get("warn_pct") or 80):
        alertmod.send("budget", "LLM 预算已用 %.1f%%（%s/%s tokens）" % (
            pct, st["tokens_used"], st["tokens_limit"]), level="high")


def main(argv=None):
    args = argv if argv is not None else sys.argv[1:]
    if "--need" in args:
        need = 0
        try:
            i = args.index("--need")
            need = int(args[i + 1])
        except (ValueError, IndexError):
            print("budget: --need 需要整数")
            return 2
        st = state()
        cfg = config()
        cap = min(int(cfg["per_task_tokens_limit"]), max(0, st["remaining_tokens"]))
        if not st["enabled"]:
            print("budget: 闸门已禁用（budget.json enabled=false），允许 %d tokens" % need)
            return 0
        if st["exhausted"]:
            print(json.dumps({"allow": False, "reason": "exhausted", "state": st}, ensure_ascii=False))
            return 3
        if need > cap:
            print(json.dumps({"allow": False, "reason": "need>cap", "need": need, "cap": cap,
                              "state": st}, ensure_ascii=False))
            return 3
        print(json.dumps({"allow": True, "need": need, "cap": cap, "remaining": st["remaining_tokens"]},
                         ensure_ascii=False))
        return 0

    st = state()
    if "--json" in args:
        print(json.dumps(st, ensure_ascii=False))
        return 0
    if "--status" in args:
        print("budget: %s/%s tokens (%.1f%%), requests %s, cache_read %s, exhausted=%s" % (
            st["tokens_used"], st["tokens_limit"], st["pct"] or 0, st["requests"],
            st["cache_read"], st["exhausted"]))
        return 0
    save(st)
    if "--alert" in args:
        alert(st)
    print("budget: %s/%s tokens (%.1f%%) requests=%s cache_read=%s exhausted=%s" % (
        st["tokens_used"], st["tokens_limit"], st["pct"] or 0, st["requests"],
        st["cache_read"], st["exhausted"]))
    return 0


if __name__ == "__main__":
    sys.exit(main())
