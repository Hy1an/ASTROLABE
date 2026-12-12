#!/usr/bin/env python3
"""农场提案判分器（AI-2.5 前置件，2026-11-19）。

为什么要有它：P1 把"提什么假设"交给模型之后，需要一个**确定性**的裁判来决定
"这个提案值不值得跑回测、跑了之后算不算成功"。判分只需要读现成台账，不跑回测、不调模型。

两件事：
  1. 提案分（--proposal）：可测性 / 可证伪性 / 新颖度 / 证据强度 → score 0-100 + verdict
  2. 结果分（--result）  ：把回测结果对提案里声明的成功判据逐条核验 → pass/fail 明细

用法：
  python3 farm_score.py --proposal farm/queue/ai-xxx.json
  python3 farm_score.py --proposal - --result farm/results/ai-xxx.json
  python3 farm_score.py --self-test          # 内置夹具，验证判分逻辑本身是对的

口径来源：freeze.json（白名单）、signal_ledger.json（逐对证据）、propose_ledger.jsonl（测试历史）。
设计原则：缺判据不是"通过"，而是"review"——**能被证伪的提案才值得烧算力**。
"""
import json
import os
import re
import sys
import time
from datetime import datetime, timedelta, timezone

ROOT = "/srv/ft-dryrun"
REPORTS = os.path.join(ROOT, "reports")
FARM = os.path.join(ROOT, "farm")
FREEZE = os.path.join(ROOT, "freeze.json")
LEDGER = os.path.join(REPORTS, "signal_ledger.json")
PROPOSE_LEDGER = os.path.join(REPORTS, "propose_ledger.jsonl")
CST = timezone(timedelta(hours=8))

MIN_SPAN_DAYS = 30
WEIGHTS = {"testability": 25, "falsifiability": 30, "novelty": 20, "evidence": 25}
VERDICT_ACCEPT = 70
VERDICT_REJECT = 45

# 农场"什么算成功"的**唯一判据源**（P4 判据单源，2026-11-25）。
# 键是缺口家族（见 _family）：drop / top5 / regime / timeframe / wfv。
# farm_gap 的 gap 条目（expect / expect_rationale）与 farm_propose 的准入注入
# （task["expect"] / task["expect_source"]）都调 family_expect() 取值，不再各写一份副本；
# 改这里的阈值会同时改变 farm_gaps.json、队列文件与 --result 的判分口径。
FAMILY_EXPECT = {
    "drop": {"direction": "not_worse", "min_trades": 30, "min_pf": 1.10, "max_dd_abs": 8.0,
             "rationale": "剔除亏损对后组合不能更差：PF 不低于 1.10、回撤不超过 8U，且独立样本 >=30 笔"},
    "top5": {"direction": "diagnose", "min_trades": 20, "min_pf": 1.00, "max_dd_pct": 8.0,
             "rationale": "集中度是诊断题：只需要样本 >=20 笔、回撤 <=8%，结论用于判断是否过拟合，不要求更高收益"},
    "regime": {"direction": "diagnose", "min_trades": 10, "max_dd_pct": 8.0,
               "rationale": "死亡区窗口很短：>=10 笔即可判断\"净亏 vs 只是不赚\"，回撤不超过 8%"},
    "timeframe": {"direction": "not_worse", "min_trades": 60, "min_pf": 1.05, "max_dd_abs": 10.0,
                  "rationale": "1h 信号更多、噪音更大：样本 >=60 笔、PF 不低于 1.05、回撤 <=10U"},
    "wfv": {"direction": "stability", "min_trades": 90, "min_pf": 1.05, "max_dd_abs": 10.0,
            "rationale": "滚动样本外：三折合计 >=90 笔、PF 不低于 1.05、回撤 <=10U 才算跨期稳定"},
}


def _json(path, default=None):
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return default if default is not None else {}


def _jsonl(path):
    rows = []
    try:
        with open(path, encoding="utf-8") as f:
            for ln in f:
                ln = ln.strip()
                if ln:
                    try:
                        rows.append(json.loads(ln))
                    except ValueError:
                        continue
    except OSError:
        return []
    return rows


def _paths_in(text):
    return re.findall(r"(?:reports|farm)/[A-Za-z0-9_./-]+\.(?:json|jsonl|md|csv)", text or "")


def _span_days(timerange):
    m = re.match(r"^(\d{8})-(\d{8})?$", str(timerange or ""))
    if not m:
        return None, "timerange 格式应为 YYYYMMDD-YYYYMMDD"
    try:
        start = datetime.strptime(m.group(1), "%Y%m%d")
    except ValueError:
        return None, "timerange 起始日期非法"
    if not m.group(2):
        # 开放式区间（20260101-）是现有农场的默认写法：可测，但结论只能复现到"截至今天"，
        # 因此在可测性上扣分并说明，而不是直接拒绝。
        return 0, None
    try:
        end = datetime.strptime(m.group(2), "%Y%m%d")
    except ValueError:
        return None, "timerange 结束日期非法"
    span = (end - start).days
    if span <= 0:
        return None, "timerange 起点晚于终点"
    return span, None


def _criteria(task):
    """从 expect / success_criteria / criteria 三处别名里取判据；缺哪项就报哪项。"""
    raw = task.get("expect") or task.get("success_criteria") or task.get("criteria") or {}
    if not isinstance(raw, dict):
        return {}, ["判据格式应为对象"]
    got = {}
    alias = {
        "direction": ("direction", "expect_direction", "goal"),
        "min_trades": ("min_trades", "trades_min", "n_min"),
        "min_pf": ("min_pf", "pf_min"),
        "min_profit_abs": ("min_profit_abs", "profit_abs_min", "min_profit"),
        "max_dd_abs": ("max_dd_abs", "dd_max", "max_drawdown_abs"),
        "max_dd_pct": ("max_dd_pct", "dd_pct_max", "max_drawdown_pct"),
    }
    missing = []
    for key, names in alias.items():
        for n in names:
            if n in raw and raw[n] is not None:
                got[key] = raw[n]
                break
    if "direction" not in got:
        missing.append("direction")
    if "min_trades" not in got and "min_profit_abs" not in got and "min_pf" not in got:
        missing.append("min_trades/min_pf/min_profit_abs（至少一项）")
    if "max_dd_abs" not in got and "max_dd_pct" not in got:
        missing.append("max_dd_abs/max_dd_pct（至少一项）")
    return got, missing


def score_proposal(task, whitelist=None, history=None, ledger=None, now=None, allow_existing=False):
    """返回 {"score", "verdict", "gates", "reasons", "breakdown"}。纯函数，便于测试。"""
    now = now or datetime.now(CST)
    whitelist = whitelist if whitelist is not None else set(
        (p.get("pair") or p) if isinstance(p, dict) else p
        for p in (_json(FREEZE).get("pairs") or []))
    history = history if history is not None else _jsonl(PROPOSE_LEDGER)
    ledger = ledger if ledger is not None else _json(LEDGER)
    gates, reasons, breakdown = [], [], {}

    tid = str(task.get("id") or task.get("gap_id") or "")  # farm_gaps 的候选只有 gap_id
    kind = str(task.get("kind") or "")
    pairs = task.get("pairs") or []
    timeframe = task.get("timeframe")
    span, terr = _span_days(task.get("timerange"))
    note = task.get("note") or task.get("hypothesis") or ""

# 硬闸门
    if not re.match(r"^[a-z0-9][a-z0-9-]{2,63}$", tid):
        gates.append("id 不合规（小写字母/数字/连字符，3-64 位）：%r" % tid)
    if not allow_existing:
        known = {r.get("id") for r in history} | {t.get("id") for t in _queue_ids()}
        if tid and tid in known:
            gates.append("id 已出现过（propose_ledger 或 queue）：%s" % tid)
    if kind not in ("backtest", "compare", "wfv", "ablation"):
        gates.append("kind 不在白名单：%r" % kind)
    if not isinstance(pairs, list) or not pairs:
        gates.append("pairs 为空")
    else:
        unknown = [p for p in pairs if p not in whitelist]
        if unknown:
            gates.append("pairs 不在冻结白名单：%s" % ", ".join(unknown[:4]))
        if len(pairs) < 3:
            gates.append("pairs 少于 3 对（逐对噪声无法与市场噪声区分）")
    if timeframe not in ("1h", "4h", "1d"):
        gates.append("timeframe 不在 1h/4h/1d：%r" % timeframe)
    if terr:
        gates.append(terr)
    elif span and span < MIN_SPAN_DAYS:
        gates.append("回测跨度 %d 天 < %d 天" % (span, MIN_SPAN_DAYS))
    cited = _paths_in(note)
    missing_files = [p for p in cited if not os.path.exists(os.path.join(ROOT, p))]
    if missing_files:
        gates.append("证据文件不存在：%s" % ", ".join(missing_files[:3]))
    if len(note) < 40:
        gates.append("假设描述太短（<40 字符），无法判断测的是什么")

# 可测性（25）
    t_score = WEIGHTS["testability"]
    if terr or span is None:
        t_score -= 10
    elif span == 0:
        t_score -= 5  # 开放式 timerange
        reasons.append("timerange 开放式（无结束日期），结论只可复现到运行当天")
    if not pairs:
        t_score -= 8
    if timeframe not in ("1h", "4h", "1d"):
        t_score -= 7
    breakdown["testability"] = max(0, t_score)

# 可证伪性（30）
    crit, crit_missing = _criteria(task)
    f_score = 0
    if "direction" in crit:
        f_score += 8
    if "min_trades" in crit:
        f_score += 6
    if "min_pf" in crit or "min_profit_abs" in crit:
        f_score += 8
    if "max_dd_abs" in crit or "max_dd_pct" in crit:
        f_score += 8
    breakdown["falsifiability"] = f_score
    if crit_missing:
        reasons.append("缺成功判据：%s" % "；".join(crit_missing))

# 新颖度（20）：同一批 pairs 最近被测试过几次
    # 新颖度按"同一类缺口"算（例如 drop-trx / drop-fil 同属 drop 家族）：
    # 反复测同一类假设，边际信息量递减；换一类缺口才算新信息。
    family = _family(tid)
    recent_same = 0
    for rec in history:
        ts = _parse_ts(rec.get("ts") or rec.get("date"))
        if not ts or ts < now - timedelta(days=30):
            continue
        if rec.get("id") == tid:
            continue
        if family and _family(str(rec.get("id") or "")) == family:
            recent_same += 1
    nv = {0: 20, 1: 12, 2: 6}.get(recent_same, 0)
    breakdown["novelty"] = nv
    if recent_same >= 2:
        reasons.append("同一类缺口（%s）最近 30 天已测 %d 次，边际信息量低" % (family, recent_same))

# 证据强度（25）
    ev = 0
    if cited:
        ev += 10
    if re.search(r"\d", note):
        ev += 7
    if len(note) >= 120:
        ev += 4
    if re.search(r"(20\d{2}-\d{2}-\d{2}|\d{8})", note):
        ev += 4
    breakdown["evidence"] = min(WEIGHTS["evidence"], ev)

    total = sum(breakdown.values())
    if gates:
        verdict = "reject"
    elif total >= VERDICT_ACCEPT and not crit_missing:
        # 没有"什么算成功"的提案永远不能自动 accept：再多分也只能进 review，由人补判据
        verdict = "accept"
    elif total >= VERDICT_REJECT:
        verdict = "review"
    else:
        verdict = "reject"
    return {"id": tid, "kind": kind, "score": total, "verdict": verdict,
            "breakdown": breakdown, "gates": gates, "reasons": reasons,
            "criteria": crit, "criteria_missing": crit_missing}


def _family(tid):
    """把提案 id 归到"缺口家族"：ai-20261118-top5-concentration → top5；drop-trx → drop。"""
    if not tid:
        return ""
    s = re.sub(r"^(?:ai|wfv|farm)-\d{8}-", "", tid)
    s = re.sub(r"^\d{8}-", "", s)
    return (s.split("-")[0] or "").strip()


def family_expect(tid_or_family):
    """按缺口家族返回成功判据的**副本**；未知家族返回 None。

    农场判据的唯一取值入口：farm_gap 生成候选、farm_propose 准入注入都调它，
    避免"什么算成功"在多处各写一遍（审计 §5.2 判据双写）。
    参数既可以是家族名（"drop"），也可以是 gap_id / 提案 id（"drop-trx"、"ai-20261119-top5-concentration"）。
    """
    fam = tid_or_family if tid_or_family in FAMILY_EXPECT else _family(str(tid_or_family or ""))
    exp = FAMILY_EXPECT.get(fam)
    return dict(exp) if exp else None


def _queue_ids():
    ids = []
    for d in ("queue", "results"):
        try:
            ids.extend({"id": n[:-5]} for n in os.listdir(os.path.join(FARM, d)) if n.endswith(".json"))
        except OSError:
            pass
    return ids


def _parse_ts(v):
    if not v:
        return None
    v = str(v).strip()
    try:
        if re.match(r"^\d{8}T\d{6}Z$", v):
            return datetime.strptime(v, "%Y%m%dT%H%M%SZ").replace(tzinfo=timezone.utc)
        if v.endswith("Z"):
            v = v[:-1] + "+00:00"
        d = datetime.fromisoformat(v)
        return d if d.tzinfo else d.replace(tzinfo=timezone.utc)
    except ValueError:
        pass
    m = re.match(r"^(\d{4})-(\d{2})-(\d{2})$", v)
    if m:
        return datetime(int(m.group(1)), int(m.group(2)), int(m.group(3)), tzinfo=timezone.utc)
    return None


def _pick(d, *names, default=None):
    for n in names:
        if isinstance(d, dict) and d.get(n) is not None:
            return d[n]
    return default


def score_result(result, criteria=None):
    """把回测结果对判据逐条核验。结果 schema 不统一，按常见键名宽松取值。"""
    crit = criteria or {}
    m = result.get("metrics") or result.get("stats") or result
    checks = []

    def add(name, ok, detail):
        checks.append({"check": name, "ok": bool(ok), "detail": detail})

    if "min_trades" in crit:
        n = _pick(m, "trades", "total_trades", "trade_count", default=None)
        add("min_trades", n is not None and n >= crit["min_trades"],
            "trades=%s 要求>=%s" % (n, crit["min_trades"]))
    if "min_pf" in crit:
        pf = _pick(m, "pf", "profit_factor", default=None)
        add("min_pf", pf is not None and pf >= crit["min_pf"], "pf=%s 要求>=%s" % (pf, crit["min_pf"]))
    if "min_profit_abs" in crit:
        p = _pick(m, "profit_abs", "profit_total_abs", "profit_coin", default=None)
        add("min_profit_abs", p is not None and p >= crit["min_profit_abs"],
            "profit_abs=%s 要求>=%s" % (p, crit["min_profit_abs"]))
    if "max_dd_abs" in crit:
        dd = _pick(m, "max_drawdown_abs", "drawdown_abs", "max_dd_abs", default=None)
        add("max_dd_abs", dd is not None and abs(dd) <= abs(crit["max_dd_abs"]),
            "max_dd_abs=%s 要求<=%s" % (dd, crit["max_dd_abs"]))
    if "max_dd_pct" in crit:
        dd = _pick(m, "max_drawdown_pct", "drawdown_pct", "max_dd_pct", default=None)
        add("max_dd_pct", dd is not None and abs(dd) <= abs(crit["max_dd_pct"]),
            "max_dd_pct=%s 要求<=%s" % (dd, crit["max_dd_pct"]))
    fails = [c for c in checks if not c["ok"]]
    if not checks:
        verdict = "unscorable"
    elif fails:
        verdict = "fail"
    else:
        verdict = "pass"
    return {"verdict": verdict, "checks": checks, "fails": len(fails),
            "unscorable": 0 if checks else 1}


def _self_test():
    good = {"id": "ai-test-good", "kind": "backtest", "pairs": ["BTC/USDT", "ETH/USDT", "SOL/USDT"],
            "timeframe": "4h", "timerange": "20250101-20250601",
            "note": "假设：2025-05-18→2025-08-12 死亡窗内策略净亏而非无行情，依据 reports/drift_scan.json "
                    "的 dead_segments（run_windows=8），若成立则 regime 过滤应有 +50U 以上改善",
            "expect": {"direction": "improve", "min_trades": 30, "min_pf": 1.1, "max_dd_abs": 6.0}}
    bad = {"id": "Bad_ID", "kind": "wtf", "pairs": ["NOTREAL/USDT"], "timeframe": "2h",
           "timerange": "20250601-20250101", "note": "试试看", "expect": {}}
    no_crit = dict(good, id="ai-test-nocrit")
    no_crit.pop("expect", None)
    fixture_wl = {"BTC/USDT", "ETH/USDT", "SOL/USDT"}
    g = score_proposal(good, whitelist=fixture_wl, history=[], ledger={})
    b = score_proposal(bad, whitelist=fixture_wl, history=[], ledger={})
    nc = score_proposal(no_crit, whitelist=fixture_wl, history=[], ledger={})
    cases = [
        ("good accepted", g["verdict"] in ("accept", "review") and g["score"] >= 70),
        ("good has no gates", not g["gates"]),
        ("bad rejected", b["verdict"] == "reject"),
        ("bad catches multiple gates", len(b["gates"]) >= 3),
        ("full criteria scores 30", g["breakdown"]["falsifiability"] == 30),
        ("missing criteria scores 0", nc["breakdown"]["falsifiability"] == 0),
        ("missing criteria caps at review", nc["verdict"] == "review"),
        ("result pass", score_result({"trades": 40, "pf": 1.3, "max_drawdown_abs": -4.0},
                                     {"min_trades": 30, "min_pf": 1.1, "max_dd_abs": 6.0})["verdict"] == "pass"),
        ("result fail", score_result({"trades": 10, "pf": 0.8, "max_drawdown_abs": -9.0},
                                     {"min_trades": 30, "min_pf": 1.1, "max_dd_abs": 6.0})["verdict"] == "fail"),
    ]
    ok = True
    for name, passed in cases:
        print(("  PASS " if passed else "  FAIL ") + name)
        ok = ok and passed
    print("farm_score self-test: %s (good=%d/%s bad=%d/%s)" % (
        "ok" if ok else "FAILED", g["score"], g["verdict"], b["score"], b["verdict"]))
    return 0 if ok else 1


def main(argv=None):
    args = argv if argv is not None else sys.argv[1:]
    if "--self-test" in args:
        return _self_test()

    prop_path = None
    res_path = None
    for flag, name in (("--proposal", "prop"), ("--result", "res")):
        if flag in args:
            try:
                val = args[args.index(flag) + 1]
            except IndexError:
                print("%s 需要一个路径" % flag)
                return 2
            if name == "prop":
                prop_path = val
            else:
                res_path = val

    if not prop_path:
        print("用法：farm_score.py --proposal <file|-> [--result <file>] | --self-test")
        return 2

    try:
        raw = sys.stdin.read() if prop_path == "-" else open(prop_path, encoding="utf-8").read()
        task = json.loads(raw)
    except (OSError, ValueError) as exc:
        print(json.dumps({"error": "提案读取失败：%s" % str(exc)[:120]}, ensure_ascii=False))
        return 1

    in_farm = bool(prop_path) and os.path.abspath(prop_path).startswith(os.path.join(FARM, "queue")) or \
        bool(prop_path) and os.path.abspath(prop_path).startswith(os.path.join(FARM, "results"))
    # 复评已入队/已出结果的提案时，"id 已存在"是正常的，不该判为硬失败
    out = score_proposal(task, allow_existing=in_farm)
    if res_path:
        try:
            result = json.loads(sys.stdin.read() if res_path == "-" else open(res_path, encoding="utf-8").read())
            out["result"] = score_result(result, out["criteria"])
        except (OSError, ValueError) as exc:
            out["result"] = {"verdict": "error", "error": str(exc)[:120]}
    print(json.dumps(out, ensure_ascii=False, indent=1))
    return 0


if __name__ == "__main__":
    sys.exit(main())
