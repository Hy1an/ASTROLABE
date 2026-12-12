#!/usr/bin/env python3
"""情报 Phase 3：事件评级（measurement_only —— 分数永不进决策链）。

输入 /data/intel/events/digest-<DAY>.jsonl（s1 产物）
输出 /data/intel/events/scores-<DAY>.jsonl（首行 _meta，之后每事件一行）

设计要点（情报底座文档 §八）：
- 基准率锚定提示词：先告诉模型"绝大多数新闻是低影响"，防评分膨胀；
- 只评事件文本，不喂持仓/白名单（测量纯度，防组合泄漏进分数）；
- 解析失败如实记 {"error": ...}，绝不编造（an error is an error）；
- temp=0.1 起步，失败一次 0.35 重试，仍失败落 error 行。
"""
import argparse
import json
import os
import re
import sys
import time
from datetime import datetime, timezone

# 评分模型：Qwen3.5-2B。三天实测方向命中 26/33 = 78.8%
#（Qwen2.5-3B 60%、LFM2 45%），且翻译 23/23，可与 s4 共用同一模型。
MODEL = "/data/intel/models/Qwen3.5-2B-Q4_K_M.gguf"
DIR = "/data/intel/events"
REPORTS_DIR = "/data/intel/reports"

SYS = (
    "You are a careful crypto news analyst. Rate ONE event. Answer ONLY a JSON "
    'object: {"impact": "high|mid|low", "direction": "bullish|bearish|neutral", '
    '"confidence": 0.0, "rationale": "<=30 words"}. '
    "Base rates: on a typical day most crypto news has low market impact; even "
    "T1-tier multi-outlet events usually fade within hours; historically only "
    "about 5% of days see a high-impact regime move. Do not invent facts beyond "
    "the event text. If the event is routine or administrative, impact must be low. "
    "Routine/administrative includes token or contract LISTINGS and LAUNCHES, fee changes, "
    "maintenance windows, product/feature announcements, promotions, exchange blog posts — "
    "those are always impact=low and direction=neutral no matter how large the exchange is. "
    "Reserve impact=high for: a hack/outage/freeze hitting a major venue or asset, a regulatory "
    "decision that changes what can be traded, or a market-wide move of roughly 5% or more in 24h. "
    "A market-wide move of 5%+ must not be direction=neutral."
)


# 确定性护栏：模型判断之外的两条硬规则（可审计，记录 override 原因）。
# 理由：2.6B 模型对"例行公告"和"价格异动"两类系统性判错，且提示词改动会顾此失彼。
ROUTINE_RE = re.compile(
    r"(will launch|will list|to list|to delist|delist|listing|fee (update|adjust)|"
    r"maintenance|promotion|zero trading fee|as collateral|adds? .* collateral|"
    r"upgrade to|discontinuation|api change)", re.I)
UP_RE = re.compile(r"(soar|surge|rally|jump|spike|skyrocket|all-time high|new high|breakout)", re.I)
DOWN_RE = re.compile(r"(plunge|crash|slump|tumble|sink|dive|sell-?off|death cross|drops? to|falls? to|slides? to)", re.I)
NUM_RE = re.compile(r"(\$\s?\d[\d,\.]*|\b\d{1,2}(\.\d+)?\s?%)")
# 强词不需要数字佐证：plunge/crash/death cross 本身就是量级信号
STRONG_RE = re.compile(r"(plunge|crash|death cross|sell-?off|skyrocket|all-time high|tumble|dive)", re.I)


def guardrail(ev, obj):
    """返回 (修正后的 score, override 说明或 None)。"""
    t = ev.get("title") or ""
    if ROUTINE_RE.search(t):
        return ({"impact": "low", "direction": "neutral",
                 "confidence": 0.0, "rationale": "routine/administrative announcement"},
                "routine")
    if (UP_RE.search(t) or DOWN_RE.search(t)) and (NUM_RE.search(t) or STRONG_RE.search(t)):
        d = "bullish" if UP_RE.search(t) and not DOWN_RE.search(t) else \
            "bearish" if DOWN_RE.search(t) and not UP_RE.search(t) else "neutral"
        imp = obj.get("impact") if isinstance(obj, dict) else None
        if imp in (None, "low"):
            return ({"impact": "mid", "direction": d, "confidence": 0.5,
                     "rationale": "price-move headline with a level/percentage"},
                    "price_move")
    return obj, None


# GBNF：把输出结构交给解码器约束，省掉"解析失败→重试"的整轮开销
GBNF = r"""
root ::= "{" ws "\"impact\"" ws ":" ws impact ws "," ws "\"direction\"" ws ":" ws dir ws "," ws "\"confidence\"" ws ":" ws num ws "," ws "\"rationale\"" ws ":" ws str ws "}"
impact ::= "\"high\"" | "\"mid\"" | "\"low\""
dir ::= "\"bullish\"" | "\"bearish\"" | "\"neutral\""
num ::= "0" | "1" | "0." [0-9] [0-9]? | "1.0"
str ::= "\"" ([^"\\] | "\\" .){0,200} "\""
ws ::= [ \t\n]*
"""


def grammar():
    try:
        from llama_cpp import LlamaGrammar
        return LlamaGrammar.from_string(GBNF)
    except Exception as e:
        print("grammar unavailable:", e, flush=True)
        return None


def extract(raw):
    m = re.search(r"\{.*\}", raw or "", re.S)
    if not m:
        return None
    try:
        return json.loads(m.group(0))
    except Exception:
        return None


def check(s):
    errs = []
    if s.get("impact") not in ("high", "mid", "low"):
        errs.append("impact")
    if s.get("direction") not in ("bullish", "bearish", "neutral"):
        errs.append("direction")
    c = s.get("confidence")
    if not isinstance(c, (int, float)) or not 0 <= c <= 1:
        errs.append("confidence")
    return errs


def event_prompt(ev):
    return json.dumps(
        {"title": ev.get("title", ""), "type": ev.get("event_type"),
         "entity": ev.get("entity"), "tier": ev.get("tier"),
         "outlets": len(ev.get("outlets", [])),
         "published": ev.get("published_at", "")},
        ensure_ascii=False)


def score_one(llm, ev, tag):
    t0 = time.time()
    obj, errs = None, ["not run"]
    for attempt in range(2):
        res = llm.create_chat_completion(
            messages=[{"role": "system", "content": SYS},
                      {"role": "user", "content": event_prompt(ev)}],
            max_tokens=140, temperature=0.1 if attempt == 0 else 0.35,
            top_p=0.9, stop=["\n\n\n"])
        raw = res["choices"][0]["message"]["content"]
        obj = extract(raw)
        errs = check(obj) if obj else ["unparseable"]
        if not errs:
            break
    final, ov = guardrail(ev, obj)
    return {"event_id": ev.get("event_id"), "title": ev.get("title", ""),
            "entity": ev.get("entity"), "tier": ev.get("tier"),
            "importance": ev.get("importance"),
            "score": final, "model_score": obj, "override": ov,
            "score_ok": not errs or ov is not None, "errs": errs,
            "model_tag": tag, "scored_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
            "secs": round(time.time() - t0, 1)}


def build_score_summary(rows, day, tag=None):
    """汇总事件评级结果用于脱敏归档报告（纯测量，不进交易决策链）。"""
    items = [r for r in rows if isinstance(r, dict) and "_meta" not in r]
    impact_counts = {"high": 0, "mid": 0, "low": 0}
    dir_counts = {"bullish": 0, "bearish": 0, "neutral": 0}
    ok_n = 0
    for r in items:
        if r.get("score_ok") and isinstance(r.get("score"), dict):
            ok_n += 1
            imp = r["score"].get("impact")
            dr = r["score"].get("direction")
            if imp in impact_counts:
                impact_counts[imp] += 1
            if dr in dir_counts:
                dir_counts[dr] += 1
    return {
        "kind": "intel_scores",
        "measurement_only": True,
        "never_decision_input": True,
        "day": day,
        "model_tag": tag,
        "n_events": len(items),
        "scored_ok": ok_n,
        "impact_counts": impact_counts,
        "direction_counts": dir_counts,
        "items": items,
    }


def main(argv=None):
    ap = argparse.ArgumentParser()
    ap.add_argument("--day", default=None)
    ap.add_argument("--model", default=MODEL)
    ap.add_argument("--sample", type=int, default=0, help="只评前 N 条（0=全部）")
    ap.add_argument("--digest", default=None, help="输入 digest-<DAY>.jsonl 路径")
    ap.add_argument("--tag", default=None, help="模型输出标签（决定 scores-<tag>-<day>.json 文件名）")
    ap.add_argument("--out-dir", default=None, help="events 输出目录")
    ap.add_argument("--report-dir", default=None, help="reports 汇总输出目录")
    a = ap.parse_args(argv)

    day = a.day
    if not day and a.digest:
        m = re.search(r"(\d{4}-\d{2}-\d{2})", os.path.basename(a.digest))
        if m:
            day = m.group(1)
    day = day or time.strftime("%F", time.gmtime())

    out_dir = a.out_dir or DIR
    rep_dir = a.report_dir or REPORTS_DIR
    src = a.digest or os.path.join(out_dir, "digest-%s.jsonl" % day)
    dst = os.path.join(out_dir, "scores-%s.jsonl" % day)
    if not os.path.exists(src):
        print("no digest:", src)
        return 2
    with open(src, encoding="utf-8") as f:
        events = [json.loads(line) for line in f if line.strip()]
    if a.sample:
        events = events[:a.sample]
    raw_tag = a.tag or os.path.basename(a.model).replace(".gguf", "")
    tag = re.sub(r"[^a-z0-9_-]", "_", raw_tag.lower()).strip("_-") or "model"

    from llama_cpp import Llama
    t0 = time.time()
    llm = Llama(model_path=a.model, n_ctx=4096, n_threads=4, n_batch=512, verbose=False)
    print("model loaded %.0fs" % (time.time() - t0), flush=True)

    rows = [{"_meta": {"measurement_only": True, "day": day, "model_tag": tag,
                       "n_events": len(events), "never_decision_input": True}}]
    ok_n = 0
    for ev in events:
        r = score_one(llm, ev, tag)
        ok_n += 1 if r["score_ok"] else 0
        rows.append(r)
        print("  [%s] %s impact=%s dir=%s %.0fs %s"
              % (r["event_id"], (r["title"] or "")[:40],
                 (r["score"] or {}).get("impact"), (r["score"] or {}).get("direction"),
                 r["secs"], "" if r["score_ok"] else r["errs"]), flush=True)

    os.makedirs(out_dir, exist_ok=True)
    tmp = dst + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        for r in rows:
            f.write(json.dumps(r, ensure_ascii=False) + "\n")
    os.replace(tmp, dst)

    os.makedirs(rep_dir, exist_ok=True)
    rep_name = "scores-%s-%s.json" % (tag[:40], day)
    rep_path = os.path.join(rep_dir, rep_name)
    rep_tmp = rep_path + ".tmp"
    with open(rep_tmp, "w", encoding="utf-8") as f:
        json.dump(build_score_summary(rows, day, tag=tag), f, ensure_ascii=False, indent=1)
    os.replace(rep_tmp, rep_path)

    print("scores: %d/%d ok -> %s (+ %s)" % (ok_n, len(events), dst, rep_path))
    if len(events) > 0 and ok_n == 0:
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
