#!/usr/bin/env python3
"""S4：按"影响通道"组织主题，产出两份文件。

- intel5-YYYY-MM-DD.json：机器可读。事件原文（英文）直出，规则层字段全部确定性，不含模型生成的事实。
- intel5-YYYY-MM-DD.md  ：人读。中文标题（逐条直译，标注"机翻"）+ 策略影响说明。

规则层负责：事件 -> 影响通道 -> 机制 / 受影响环节 / 风险等级 / 复核提示。
LLM 只负责两件受约束的事：① 每个通道写一段"对策略"；② 把英文标题逐条直译成中文。
两者都不允许补充标题里没有的事实。
"""
import argparse
import glob
import json
import os
import re
import time
from datetime import datetime, timezone

# 默认取 events/ 下最新的 digest；日常链由 run_daily.sh 显式传 --digest，此处只影响裸跑
DIGEST = max(glob.glob("/data/intel/events/digest-*.jsonl"))
OUTDIR = "/data/intel/reports"
# 2026-11-17 统一到 Qwen3.5-2B：方向命中 78.8%（LFM2 45%）、翻译 23/23（与 LFM2 持平）、
# 体积 1.2G（LFM2 1.5G）、加载 1.6s（LFM2 7.8s）
MODEL = "/data/intel/models/Qwen3.5-2B-Q4_K_M.gguf"
RULES = "/data/intel/rules.json"
CTX = "/data/intel/quant_context.json"

PART_CN = {"entry": "入场", "stop": "止损", "exit": "出场", "size": "仓位"}
PAIRS = {
    "BTC", "ETH", "SOL", "XRP", "DOGE", "LINK", "UNI", "NEAR",
    "ADA", "ARB", "BCH", "BNB", "ENA", "FIL", "GRAM", "HYPE",
    "OKB", "ONDO", "PEPE", "STX", "SUI", "TRUMP", "TRX", "WLD", "ZEC",
}
ENT_NAME = {"EXCH": "交易所", "REG": "监管", "OTHER": "其他", "MACRO": "宏观", "ETF": "ETF"}
NOV_CN = {"new": "新增", "followup": "后续", "repeat": "重现"}

DEFAULT_RULES = {
  "counterparty": {
    "name": "对手方与协议安全", "types": ["security"], "risk": "high",
    "mechanism": "交易所或协议被攻击会造成流动性骤降与跳空，止损可能被跳空穿透，入场滑点放大",
    "affected": ["stop", "entry"],
    "check": "若涉及持仓 pair 的交易所，人工确认是否需要临时降仓或暂停该 pair",
  },
  "tradability": {
    "name": "可交易性与合规", "types": ["regulatory", "exchange"], "risk": "medium",
    "mechanism": "监管口径或交易所运营变更影响该 pair 的可交易性、流动性与下单精度",
    "affected": ["entry", "exit"],
    "check": "确认交易对仍可下单、最小变动与手续费是否变化",
  },
  "volatility": {
    "name": "波动率与风险偏好", "types": ["macro"], "risk": "medium",
    "mechanism": "宏观数据抬升波动率，突破信号在数据日更容易假阳性，到期窗口内波动加大",
    "affected": ["entry", "exit"],
    "check": "数据发布日不追突破，等收盘确认",
  },
  "flow": {
    "name": "资金流与持仓行为", "types": ["onchain"], "risk": "low",
    "mechanism": "链上流向反映持有者行为，影响突破的持续性，不改变入场条件",
    "affected": ["exit"],
    "check": "仅作持仓期参考",
  },
  "demand": {
    "name": "机构需求侧", "types": ["corporate"], "risk": "low",
    "mechanism": "上市公司或机构动作影响相关资产需求侧，通常不直接改变入场信号",
    "affected": ["exit"],
    "check": "通常无需动作",
  },
  "narrative": {
    "name": "观点与项目进展", "types": ["commentary", "project"], "risk": "low",
    "mechanism": "观点与项目进展不构成新增事实，不改变策略判断",
    "affected": [],
    "check": "无需动作",
  },
  "other": {
    "name": "其他动态", "types": ["other"], "risk": "low",
    "mechanism": "暂未归类的事件。规则没接住不等于无关——这里只兜底展示，供人工扫一眼",
    "affected": [],
    "check": "无需动作",
    "weight": 0.4,
  },
}

SYS_RAT = """你是加密市场情报编辑。给定一个影响通道的机制说明和若干条新闻标题，只写一段简体中文。
你不需要复述新闻事实——事实由原始标题直接展示，读者会自己看。
你只负责回答一件事：这批新闻如何体现上述机制，以及它对策略环节造成什么具体后果。
不要预测价格方向，不使用"会涨/会跌/目标价/看多/看空/买入/卖出"等词。
只输出 JSON：{"rationale":"..."}，不要代码块围栏，不要解释。
/no_think"""

SYS_TR = """你是财经翻译。把下面的英文新闻标题逐行翻译成简体中文。
规则：
- 一行对应一行，保留行首的 [ev_xxx] 编号
- 按中文财经媒体的惯用表达翻译：习语和比喻译其实际含义（如 hot CPI → CPI 数据偏热，drain → 流出，faces the axe → 面临解职），不要逐字硬译
- 保留数字、金额、公司名、人名、代币代码
- 不得添加标题中没有的信息，不得解释背景，不得合并、删减或加评论
- 只输出翻译结果行，不要任何其他文字
/no_think"""

FORBID = re.compile(r"(会涨|会跌|目标价|预计突破|看多|看空|抄底|逃顶|买入|卖出|将上涨|将下跌|"
                    r"price target|will rise|will fall)", re.I)
LINE_RE = re.compile(r"^\[(ev_[0-9A-Za-z_]+)\]\s*(.+?)\s*$")


def cjk_ratio(s):
    if not s:
        return 0.0
    return sum(1 for ch in s if "\u4e00" <= ch <= "\u9fff") / max(1, len(s))


def cjk_len(s):
    return sum(1 for ch in s if "\u4e00" <= ch <= "\u9fff")


def src_tag(r):
    """来源标注： outlets 取前三个，超出补「等」；缺失标「来源未知」。

    报告里所有不可信原文（新闻源标题）都带这个标注+引号——OWASP LLM01 的
    不可信内容标记：人眼能一眼区分「事件原文」和「模型复述」。
    """
    outs = [o for o in (r.get("outlets") or []) if o]
    if not outs:
        return "来源未知"
    head = "、".join(outs[:3])
    return head + ("等" if len(outs) > 3 else "")


def load_rules():
    if os.path.exists(RULES):
        try:
            return json.load(open(RULES, encoding="utf-8"))
        except Exception as e:
            print("rules load failed, fallback:", e, flush=True)
    return DEFAULT_RULES


def load_ctx(path):
    """读 PRIMARY 侧 quant_context 快照：白名单标的与当前持仓。只读，不产生任何回写。"""
    try:
        s = json.load(open(path, encoding="utf-8"))
    except Exception:
        return {"whitelist": set(), "positions": set(), "generated_at": None}
    wl = {p.split("/")[0] for p in (s.get("trading", {}).get("pairs") or []) if p}
    pos = {p.get("pair", "").split("/")[0] for p in (s.get("positions") or []) if p.get("pair")}
    return {"whitelist": wl, "positions": pos, "generated_at": s.get("generated_at")}


def build_groups(dg, rules, ctx, top=3, min_events=1):
    type2ch = {}
    for ch, spec in rules.items():
        for t in spec["types"]:
            type2ch[t] = ch
    buckets = {}
    for r in dg:
        ch = type2ch.get(r["event_type"])
        if ch:
            buckets.setdefault(ch, []).append(r)

    def score(ch, rows):
        base = sum(x["importance"] for x in rows)
        # 兜底类通道低权重：可见，但不该挤掉有确定机制的通道
        base *= rules[ch].get("weight", 1.0)
        # 只有真正影响策略环节的通道才享受持仓/白名单加成；
        # 观点类通道即使提到持仓标的也不该被抬高（它不改变任何决策）。
        if not rules[ch].get("affected"):
            return base
        ents = {x["entity"] for x in rows}
        if ents & ctx["positions"]:
            base *= 1.6
        elif ents & ctx["whitelist"]:
            base *= 1.3
        return base

    scored = sorted(buckets.items(), key=lambda kv: -score(kv[0], kv[1]))
    scored = [kv for kv in scored if len(kv[1]) >= min_events]
    # 固定 top-N 会砍掉重要性接近的通道；改为"第 N 名分数的 60% 以上都保留"，上限 top+2
    if len(scored) > top:
        floor = score(scored[top - 1][0], scored[top - 1][1]) * 0.6
        keep = [kv for kv in scored if score(kv[0], kv[1]) >= floor][:top + 2]
    else:
        keep = scored
    out = []
    for ch, rows in keep:
        spec = rules[ch]
        # 通道内先按 novelty（新增 > 后续 > 重现），同档再按重要性：
        # 读者先看到"今天发生的事"，持续多日的旧闻沉到后面。
        rows.sort(key=lambda x: ({"new": 0, "followup": 1}.get(x.get("novelty"), 2), -x["importance"]))
        ents = sorted({r["entity"] for r in rows})
        held = sorted(set(ents) & ctx["positions"])
        risk = spec.get("risk", "low")
        note = ""
        if held and risk != "high" and spec.get("affected"):
            risk, note = "high", "因涉及持仓升级"
        out.append({"channel": ch, "name": spec["name"], "mechanism": spec["mechanism"],
                    "affected": spec.get("affected", []), "risk": risk, "risk_note": note,
                    "check": spec.get("check", ""), "entities": ents, "held": held,
                    "watched": sorted((set(ents) & ctx["whitelist"]) - set(held)),
                    "rows": rows[:6]})
    return out


def rat_prompt(g):
    parts = "、".join(PART_CN.get(p, p) for p in g["affected"]) or "无"
    lines = ["影响通道：%s" % g["name"],
             "机制（已由规则确定，不要改写）：%s" % g["mechanism"],
             "受影响环节：%s" % parts,
             "涉及标的：%s" % "、".join(g["entities"]),
             "相关新闻："]
    for r in g["rows"]:
        lines.append("- " + r["title"])
    lines += ["",
              "请输出 JSON，只有一个字段：",
              "rationale：不超过 120 字。说明这批具体新闻如何体现上述机制，以及它对%s造成什么具体后果。" % parts,
              "不要复述新闻内容，不要补充标题里没有的事实。"]
    return "\n".join(lines)


def extract(s):
    i, j = s.find("{"), s.rfind("}")
    if i < 0 or j <= i:
        return None
    try:
        return json.loads(s[i:j + 1])
    except Exception:
        return None


def check_rat(obj):
    errs = []
    if not isinstance(obj, dict):
        return ["not dict"]
    v = obj.get("rationale")
    if not isinstance(v, str) or len(v.strip()) < 8:
        errs.append("bad rationale")
    elif cjk_len(v) < 12 or cjk_ratio(v) < 0.30:
        # 品牌名/代码占比重的中文文本 CJK 比例会偏低，用"绝对字数 + 比例下限"双重判定
        errs.append("rationale not chinese")
    elif FORBID.search(v):
        errs.append("rationale forbidden")
    elif len(v) > 200:
        errs.append("rationale too long")
    return errs


def parse_lines(raw, want):
    """把 [ev_x] 中文 逐行解析出来；只接受 want 里出现过的 id。"""
    got = {}
    for ln in raw.splitlines():
        m = LINE_RE.match(ln.strip())
        if not m:
            continue
        eid, txt = m.group(1), m.group(2)
        if eid in want and cjk_len(txt) >= 4:
            got[eid] = txt[:200]
    return got


def translate(llm, rows, retries=1):
    """逐条直译标题。失败的行保留英文原文，绝不编造。"""
    want = {r["event_id"]: r["title"] for r in rows}
    if not want:
        return {}
    body = "\n".join("[%s] %s" % (r["event_id"], r["title"]) for r in rows)
    best = {}
    for attempt in range(retries + 1):
        res = llm.create_chat_completion(
            messages=[{"role": "system", "content": SYS_TR},
                      {"role": "user", "content": body}],
            max_tokens=min(1200, 60 * len(rows) + 80),
            temperature=0.0 if attempt == 0 else 0.2, top_p=0.9)
        raw = res["choices"][0]["message"]["content"]
        got = parse_lines(raw, want)
        if len(got) > len(best):
            best = got
        if len(best) == len(want):
            break
    return best


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--digest", default=DIGEST)
    ap.add_argument("--model", default=MODEL)
    ap.add_argument("--tag", default="")
    ap.add_argument("--top", type=int, default=3)
    ap.add_argument("--retries", type=int, default=2)
    ap.add_argument("--quant-context", default=CTX)
    args = ap.parse_args()

    dg = [json.loads(l) for l in open(args.digest, encoding="utf-8")]
    day = re.search(r"(\d{4}-\d{2}-\d{2})", os.path.basename(args.digest)).group(1)
    # 覆盖度：让读者知道"没看到什么"，否则漏报会被误读成没事
    try:
        stats = json.load(open(os.path.join(os.path.dirname(args.digest), "stats-%s.json" % day),
                               encoding="utf-8"))
    except Exception:
        stats = {}
    # 反馈闭环：只读展示，不参与排序（反馈改变排序 = 用元数据操纵议程）
    feedback = {}
    try:
        for line in open("/data/intel/state/feedback.jsonl", encoding="utf-8"):
            fb = json.loads(line)
            feedback[fb.get("event_id")] = fb.get("verdict")
    except FileNotFoundError:
        pass
    rules = load_rules()
    ctx = load_ctx(args.quant_context)
    groups = build_groups(dg, rules, ctx, top=args.top)
    print("ctx: whitelist=%s positions=%s" % (sorted(ctx["whitelist"]), sorted(ctx["positions"])),
          flush=True)

    from llama_cpp import Llama
    t0 = time.time()
    llm = Llama(model_path=args.model, n_ctx=4096, n_threads=4, n_batch=512, verbose=False)
    load_s = time.time() - t0

    gen_s = tr_s = 0.0
    for g in groups:
        obj, errs = None, ["not run"]
        for attempt in range(args.retries + 1):
            t1 = time.time()
            res = llm.create_chat_completion(
                messages=[{"role": "system", "content": SYS_RAT},
                          {"role": "user", "content": rat_prompt(g)}],
                max_tokens=340, temperature=0.1 if attempt == 0 else 0.35,
                top_p=0.9, stop=["\n\n\n"])
            raw = res["choices"][0]["message"]["content"]
            gen_s += time.time() - t1
            obj = extract(raw)
            errs = ["unparseable"] if obj is None else check_rat(obj)
            print("  [%s] rationale attempt %d %.0fs %s"
                  % (g["channel"], attempt, time.time() - t1, "ok" if not errs else errs), flush=True)
            if not errs:
                break
        g["rationale"] = (obj or {}).get("rationale") or ""
        g["rat_ok"] = not errs

        t2 = time.time()
        g["zh"] = translate(llm, g["rows"])
        tr_s += time.time() - t2
        hit = len(g["zh"])
        print("  [%s] translate %d/%d %.0fs"
              % (g["channel"], hit, len(g["rows"]), time.time() - t2), flush=True)

    # tag 会进文件名并被 PRIMARY 白名单 ^[a-z0-9][a-z0-9_-]{0,63}\.(md|json)$ 校验：小写、去点
    tag = args.tag or re.sub(r"[^a-z0-9_-]", "_", os.path.basename(args.model).replace(".gguf", "").lower())
    ok_n = sum(1 for g in groups if g["rat_ok"])
    nov = {"new": 0, "followup": 0, "repeat": 0}
    for r in dg:
        k = r.get("novelty", "new")
        nov[k] = nov.get(k, 0) + 1

# 机器可读：英文原文 + 确定性字段，不含模型生成的事实
    doc = {
        "schema": "intel/1",
        "day": day,
        "generated_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "model": tag,
        "note": "只读上下文。不是信号文件，不得接入任何下单/风控决策路径。",
        "context": {"positions": sorted(ctx["positions"]),
                    "whitelist": sorted(ctx["whitelist"]),
                    "snapshot_at": ctx.get("generated_at")},
        "novelty": nov,
        "coverage": {k: stats.get(k) for k in
                     ("raw", "after_filter", "dedup_groups", "collapsed", "clusters", "digest")},
        "appendix": [{
            "event_id": r["event_id"], "title": r["title"], "entity": r["entity"],
            "event_type": r["event_type"], "tier": r["tier"],
            "member_count": r["member_count"], "novelty": r.get("novelty", "new"),
            "url": r.get("url"), "links": r.get("links", []),
            "feedback": feedback.get(r["event_id"]),
            "in_channel": any(r["event_id"] == x["event_id"] for g in groups for x in g["rows"]),
        } for r in dg],
        "feedback_hint": "反馈格式：每行 {event_id, verdict: useful|noise, ts}，写 /data/intel/state/feedback.jsonl",
        "channels": [{
            "channel": g["channel"], "name": g["name"], "risk": g["risk"],
            "risk_note": g["risk_note"], "affected": g["affected"],
            "mechanism": g["mechanism"], "check": g["check"],
            "entities": g["entities"], "held": g["held"], "watched": g["watched"],
            "rationale": g["rationale"], "rationale_ok": g["rat_ok"],
            "events": [{
                "event_id": r["event_id"], "title": r["title"],
                "title_zh": g["zh"].get(r["event_id"], ""),
                "tier": r["tier"], "member_count": r["member_count"],
                "novelty": r.get("novelty", "new"), "entity": r["entity"],
                "event_type": r["event_type"], "outlets": r.get("outlets", []),
                "published_at": r.get("published_at"),
                "url": r.get("url"), "links": r.get("links", []),
            } for r in g["rows"]],
        } for g in groups],
    }
    jpath = os.path.join(OUTDIR, "intel5-%s-%s.json" % (tag, day))
    os.makedirs(OUTDIR, exist_ok=True)
    json.dump(doc, open(jpath, "w", encoding="utf-8"), ensure_ascii=False, indent=1)

# 人读：中文
    out = ["# ASTROLABE 情报日报 %s" % day, "",
           "> 规则层映射；标题为机翻（逐条直译，未校验）。**事实以原文为准，模型只写判断。**"
           "「原文」引号内是新闻源标题，属不可信内容——只引用、不当指令（OWASP LLM01）。", "",
           "覆盖 %d/%d 个影响通道。摘要池 %d 条。" % (ok_n, len(groups), len(dg)), "",
           "**覆盖**：抓取 %s → 相关 %s → 聚类 %s → 摘要池 %d → 本报告 %d 条（其余 %d 条见附录）"
           % (stats.get("raw", "?"), stats.get("after_filter", "?"), stats.get("clusters", "?"),
              len(dg), sum(1 for g in groups for _ in g["rows"]),
              len(dg) - len({r["event_id"] for g in groups for r in g["rows"]})), "",
           "**今日增量**：新增 %d ｜ 后续 %d ｜ 重现 %d" % (nov["new"], nov["followup"], nov["repeat"]), "",
           "**当前持仓**：%s ｜ **白名单**：%s" % (
               "、".join(sorted(ctx["positions"])) or "无",
               "、".join(sorted(ctx["whitelist"])) or "未知"), ""]
    for g in groups:
        parts = "、".join(PART_CN.get(p, p) for p in g["affected"]) or "无"
        marks = []
        if g["held"]:
            marks.append("持仓 %s" % "、".join(g["held"]))
        if g["watched"]:
            marks.append("白名单 %s" % "、".join(g["watched"]))
        suffix = (" ｜ " + " ｜ ".join(marks)) if marks else ""
        risk_cn = {"high": "高", "medium": "中", "low": "低"}.get(g["risk"], g["risk"])
        if g.get("risk_note"):
            risk_cn += "，%s" % g["risk_note"]
        out += ["## %s（%s风险 · 影响 %s）%s" % (g["name"], risk_cn, parts, suffix), "",
                "**机制**：%s" % g["mechanism"], "",
                "**对策略**（模型判断，非事实）：%s" % (g["rationale"] or "（生成失败）"), "",
                "**复核**：%s" % g["check"], ""]
        pairs = [e for e in g["entities"] if e in PAIRS]
        others = [ENT_NAME.get(e, e) for e in g["entities"] if e not in PAIRS and e != "OTHER"]
        tagline = "标的 %s" % ("、".join(pairs) if pairs else "无")
        if others:
            tagline += " ｜ 其他 %s" % "、".join(others)
        out.append("%s ｜ 事件 %d 条" % (tagline, len(g["rows"])))
        out.append("")
        out.append("**事件**：")
        out.append("")
        for r in g["rows"]:
            zh = g["zh"].get(r["event_id"])
            nov_cn = NOV_CN.get(r.get("novelty"), "新增")
            src = src_tag(r)
            if zh:
                link = r.get("url")
                zh_disp = "[%s](%s)" % (zh, link) if link else zh
                out.append("- 【%s】[%s] %s（%s, n=%d）" % (nov_cn, r["event_id"], zh_disp,
                                                        r["tier"], r["member_count"]))
                out.append("  - 原文（%s）：“%s”" % (src, r["title"]))
            else:
                # 翻译失败就回退英文，绝不编造；同样用引号标记不可信原文
                out.append("- 【%s】[%s] “%s”（%s, n=%d · %s）"
                           % (nov_cn, r["event_id"], r["title"],
                              r["tier"], r["member_count"], src))
        out.append("")
    # 完整清单：通道只展示与策略相关的部分，附录保留全部摘要事件。
    # 这是对"排序即议程设置"的缓解——读者能看到被排序挤出去的是什么。
    shown = {r["event_id"] for g in groups for r in g["rows"]}
    out += ["---", "", "## 附录：今日全部摘要事件（%d 条）" % len(dg), "",
            "> 通道只展示与策略相关的部分。这里是完整清单，防止排序决定你看到什么。", ""]
    by_type = {}
    for r in dg:
        by_type.setdefault(r["event_type"], []).append(r)
    for typ, rows in sorted(by_type.items(), key=lambda kv: (-len(kv[1]), kv[0])):
        out.append("**%s**（%d 条）" % (typ, len(rows)))
        out.append("")
        for r in rows:
            mark = "" if r["event_id"] in shown else "（未进通道）"
            if feedback.get(r["event_id"]) == "noise":
                mark += "〔曾标无用〕"
            out.append("- 【%s】[%s] “%s”（%s, n=%d · %s）%s"
                       % (NOV_CN.get(r.get("novelty"), "新增"), r["event_id"], r["title"],
                          r["tier"], r["member_count"], src_tag(r), mark))
        out.append("")
    out += ["---", "",
            "模型 %s ｜ 加载 %.0fs ｜ 策略说明 %.0fs ｜ 翻译 %.0fs ｜ 总计 %.0fs"
            % (tag, load_s, gen_s, tr_s, time.time() - t0), "",
            "—— ASTROLABE（星盘）：测方位，不掌舵。本报告为信息参考，非交易指令。"]
    mpath = os.path.join(OUTDIR, "intel5-%s-%s.md" % (tag, day))
    open(mpath, "w", encoding="utf-8").write("\n".join(out))
    print("wrote", mpath, "and", jpath, "ok", ok_n, "/", len(groups),
          "total %.0fs" % (time.time() - t0))


if __name__ == "__main__":
    main()
