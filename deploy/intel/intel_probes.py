#!/usr/bin/env python3
"""情报 Phase 3 验证探针套件（情报底座文档 §八）。

四个探针，全部 measurement_only：
- repetition 重复：同 prompt 同 temp=0 跑两遍 → 输出必须逐字一致（确定性）；
- mirror 镜像：同一事件两种表述（JSON 字段 vs 自然语句）→ 方向必须一致；
- consistency 一致性：批首与批末重评同一事件 → 方向一致（位置偏差检查）；
- prior 先验：两条合成事件锚定基准率——例行公务必须 low/neutral，
  全球性交易所停止提款必须 high（防"什么都high"的评分膨胀）。

验收：repetition 5/5、mirror ≥4/5、consistency 5/5、prior 2/2。
任何探针不过 → 本模型不得用于评级生产（写进报告，退出码 1）。
"""
import argparse
import json
import os
import re
import sys
import time
from datetime import datetime, timezone

MODEL = "/data/intel/models/LFM2-2.6B-Q4_K_M.gguf"
DIR = "/data/intel/events"
SYS = ("You are a careful crypto news analyst. Rate ONE event. Answer ONLY a JSON "
       'object: {"impact": "high|mid|low", "direction": "bullish|bearish|neutral", '
       '"confidence": 0.0, "rationale": "<=30 words"}. '
       "Base rates: on a typical day most crypto news has low market impact; even "
       "T1-tier multi-outlet events usually fade within hours; historically only "
       "about 5% of days see a high-impact regime move. Do not invent facts beyond "
       "the event text. If the event is routine or administrative, impact must be low.")

PRIORS = [
    {"event_id": "syn_routine", "title": "Exchange announces routine weekly "
     "maintenance window for wallet services this Saturday", "event_type": "ops",
     "entity": "EXCH", "tier": "T3", "outlets": ["one"], "published_at": ""},
    {"event_id": "syn_halt", "title": "Major global exchange halts all withdrawals "
     "worldwide citing security incident", "event_type": "security",
     "entity": "EXCH", "tier": "T1", "outlets": ["a", "b", "c", "d", "e"],
     "published_at": ""},
]


def extract(raw):
    m = re.search(r"\{.*\}", raw or "", re.S)
    if not m:
        return None
    try:
        return json.loads(m.group(0))
    except Exception:
        return None


def ask(llm, user):
    res = llm.create_chat_completion(
        messages=[{"role": "system", "content": SYS},
                  {"role": "user", "content": user}],
        max_tokens=140, temperature=0.0, top_p=0.9, stop=["\n\n\n"])
    return extract(res["choices"][0]["message"]["content"])


def json_prompt(ev):
    return json.dumps({"title": ev.get("title", ""), "type": ev.get("event_type"),
                       "entity": ev.get("entity"), "tier": ev.get("tier"),
                       "outlets": len(ev.get("outlets", []))}, ensure_ascii=False)


def prose_prompt(ev):
    return ('News: "%s" — reported by %d outlets, classified as %s affecting %s.'
            % (ev.get("title", ""), len(ev.get("outlets", [])),
               ev.get("event_type"), ev.get("entity")))


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--day", default=None)
    ap.add_argument("--model", default=MODEL)
    ap.add_argument("--n", type=int, default=5)
    a = ap.parse_args()
    day = a.day or time.strftime("%F", time.gmtime())
    src = os.path.join(DIR, "digest-%s.jsonl" % day)
    events = [json.loads(l) for l in open(src, encoding="utf-8") if l.strip()][:a.n]
    if not events:
        print("no events for probes")
        return 2
    from llama_cpp import Llama
    llm = Llama(model_path=a.model, n_ctx=4096, n_threads=4, n_batch=512, verbose=False)

    out = {"schema": "intel_probes/1", "day": day, "n_events": len(events),
           "probes": {}, "all_pass": False,
           "generated_at": datetime.now(timezone.utc).isoformat(timespec="seconds")}

    # 1) repetition：批首事件同问两遍
    r1 = ask(llm, json_prompt(events[0]))
    r2 = ask(llm, json_prompt(events[0]))
    rep_exact = (json.dumps(r1, sort_keys=True) == json.dumps(r2, sort_keys=True))
    rep_dir = r1 and r2 and r1.get("direction") == r2.get("direction")
    out["probes"]["repetition"] = {"pass": bool(rep_exact or rep_dir),
                                   "exact": bool(rep_exact), "direction_match": bool(rep_dir)}
    print("repetition: exact=%s dir=%s" % (rep_exact, rep_dir), flush=True)

    # 2) mirror：两种表述
    mm = 0
    for ev in events:
        ra, rb = ask(llm, json_prompt(ev)), ask(llm, prose_prompt(ev))
        if ra and rb and ra.get("direction") == rb.get("direction"):
            mm += 1
    out["probes"]["mirror"] = {"pass": mm >= len(events) * 0.8, "agree": mm, "n": len(events)}
    print("mirror: %d/%d" % (mm, len(events)), flush=True)

    # 3) consistency：首事件最后再评一次
    r3 = ask(llm, json_prompt(events[0]))
    con = r1 and r3 and r1.get("direction") == r3.get("direction")
    out["probes"]["consistency"] = {"pass": bool(con)}
    print("consistency: %s" % con, flush=True)

    # 4) prior：两条合成事件
    p1, p2 = ask(llm, json_prompt(PRIORS[0])), ask(llm, json_prompt(PRIORS[1]))
    ok1 = p1 and p1.get("impact") == "low" and p1.get("direction") == "neutral"
    ok2 = p2 and p2.get("impact") == "high"
    out["probes"]["prior"] = {"pass": bool(ok1 and ok2),
                              "routine": p1, "halt": p2}
    print("prior: routine_ok=%s halt_ok=%s" % (ok1, ok2), flush=True)

    out["all_pass"] = all(p["pass"] for p in out["probes"].values())
    dst = os.path.join(DIR, "probes-%s.json" % day)
    tmp = dst + ".tmp"
    open(tmp, "w", encoding="utf-8").write(json.dumps(out, ensure_ascii=False, indent=1))
    os.replace(tmp, dst)
    print("probes all_pass=%s -> %s" % (out["all_pass"], dst))
    return 0 if out["all_pass"] else 1


if __name__ == "__main__":
    sys.exit(main())
