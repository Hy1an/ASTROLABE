"""信息流 payload：告警、巡检晨报、行情情报、决策账本四类只读信息的组装。"""
import json
import os

from datetime import datetime, timezone, timedelta

from . import mock, paths
from .loaders import rjl

def _infer_alert_level(tag, msg, existing=None):
    """为未显式标注 level 的 alerts.jsonl 记录推导等级（error / warn / info）。"""
    lv = str(existing or "").strip().lower()
    if lv in ("error", "critical", "crit", "fatal"):
        return "error"
    if lv in ("warn", "warning"):
        return "warn"
    if lv in ("info", "ok"):
        return "info"
    text = f"{tag or ''} {msg or ''}".lower()
    if any(k in text for k in ("kill-switch", "kill_switch", "crit", "fatal", "offline", "exception", "traceback", "failed", "error")):
        return "error"
    if any(k in text for k in ("warn", "reject", "drift", "stale", "timeout", "degraded", "mismatch", "exceeded")):
        return "warn"
    return "info"


def build_alerts(is_mock):
    """告警列表（供 /api/alerts 与 /api/bundle 复用，补齐标准化 level/message/time 字段）。"""
    raw = rjl(paths.ALERTS_PATH, 100)
    alerts = []
    for a in raw:
        if not isinstance(a, dict):
            continue
        item = dict(a)
        tag = item.get("tag") or "system"
        msg = item.get("msg") if item.get("msg") is not None else item.get("message", "")
        ts = item.get("ts") or item.get("time") or ""
        lv = _infer_alert_level(tag, msg, item.get("level") or item.get("severity"))
        item["level"] = lv
        item["message"] = msg
        item["time"] = ts
        alerts.append(item)
    if not alerts and is_mock:
        alerts = mock.demo_alerts()
    return alerts


def build_agent(is_mock):
    """巡检晨报（供 /api/agent 与 /api/bundle 复用）。"""
    txt = ""
    try:
        if os.path.exists(paths.AGENT_OUT):
            with open(paths.AGENT_OUT, encoding="utf-8") as f:
                txt = f.read()
    except Exception:
        pass
    if not txt and is_mock:
        txt = mock.demo_agent_text()
    return {"content": txt}


def build_intel(is_mock):
    """行情情报（供 /api/intel 与 /api/bundle 复用）。"""
    res = []
    if os.path.exists(paths.INTEL_PATH):
        files = sorted([f for f in os.listdir(paths.INTEL_PATH) if f.endswith(".md")], reverse=True)
        for f in files[:10]:
            base = os.path.splitext(f)[0]
            json_path = os.path.join(paths.INTEL_PATH, base + ".json")
            meta = {}
            if os.path.exists(json_path):
                try:
                    with open(json_path, encoding="utf-8") as jf:
                        meta = json.load(jf)
                except Exception:
                    pass
            try:
                with open(os.path.join(paths.INTEL_PATH, f), encoding="utf-8") as fi:
                    res.append({"name": f, "meta": meta, "content": fi.read()})
            except Exception:
                pass
    if not res and is_mock:
        res = mock.demo_intel()
    return res


def build_decisions(is_mock):
    """治理与审计决策记录（供 /api/decisions 与 /api/bundle 复用）。"""
    if is_mock:
        return mock.demo_decisions()

    items = []

    def _norm_ts(raw):
        s = str(raw or "").strip()
        # 把 farm_propose 的 20261115T090000Z 规范成标准 ISO 时间便于排序和前端渲染
        if len(s) == 16 and s[8] == "T" and s.endswith("Z") and s[:8].isdigit() and s[9:15].isdigit():
            return f"{s[:4]}-{s[4:6]}-{s[6:8]}T{s[9:11]}:{s[11:13]}:{s[13:15]}Z"
        return s

    # 1. 农场提案准入账本 propose_ledger.jsonl
    for rec in rjl(paths.PROPOSE_PATH, limit=80):
        verdict = str(rec.get("result") or rec.get("action") or rec.get("verdict") or "rejected")
        pairs = rec.get("pairs")
        if isinstance(pairs, list) and pairs:
            subj = ",".join(str(p) for p in pairs[:2]) + (f"+{len(pairs) - 2}" if len(pairs) > 2 else "")
        elif isinstance(pairs, int):
            subj = f"{rec.get('id') or rec.get('file') or 'proposal'} ({pairs} pairs)"
        else:
            subj = str(rec.get("id") or rec.get("file") or rec.get("kind") or "farm_propose")
        accepted = verdict == "accepted"
        items.append({
            "ts": _norm_ts(rec.get("at") or rec.get("ts") or rec.get("date")),
            "menu": "farm_propose",
            "pair": subj,
            "status": "evaluated" if accepted else "skipped",
            "choice": verdict,
            "confidence": 1.0 if accepted else None,
            "reason": str(rec.get("note") or rec.get("reason") or f"农场提案 {verdict} ({rec.get('kind') or 'backtest'})"),
            "model": "hermes+gate",
            "latency_ms": 0,
            "applied": accepted,
        })

    # 2. 纯确定性平仓核对 trade_review.jsonl
    for rec in rjl(paths.TRADE_REVIEW_PATH, limit=80):
        verdict = str(rec.get("verdict") or rec.get("choice") or "evaluated")
        items.append({
            "ts": _norm_ts(rec.get("ts")),
            "menu": "trade_review",
            "pair": str(rec.get("pair") or f"trade#{rec.get('trade_id') or '?'}"),
            "status": str(rec.get("status") or "evaluated"),
            "choice": str(rec.get("choice") or verdict),
            "confidence": rec.get("confidence", 1.0 if verdict == "pass" else 0.5),
            "reason": str(rec.get("reason") or "; ".join(rec.get("checks") or []) or "--"),
            "model": str(rec.get("model") or "deterministic"),
            "latency_ms": int(rec.get("latency_ms") or 0),
            "applied": bool(rec.get("applied", verdict == "pass")),
        })

    # 3. 参数与治理变更审计 changes.jsonl
    for rec in rjl(paths.CHANGES_PATH, limit=80):
        action = str(rec.get("action") or rec.get("kind") or "applied")
        result_tag = str(rec.get("result") or "")
        choice_lbl = f"{action}:{result_tag}" if result_tag else action
        detail = rec.get("summary") or rec.get("note") or rec.get("reason") or rec.get("why")
        if not detail and isinstance(rec.get("changes"), dict):
            detail = "参数变更 " + ", ".join(f"{k}={v}" for k, v in rec["changes"].items())
        items.append({
            "ts": _norm_ts(rec.get("at") or rec.get("ts")),
            "menu": "change_ctl",
            "pair": str(rec.get("version") or rec.get("kind") or "config"),
            "status": "skipped" if result_tag in ("rejected", "rolled-back", "error") else "evaluated",
            "choice": choice_lbl,
            "confidence": 1.0,
            "reason": str(detail or action),
            "model": "governance",
            "latency_ms": 0,
            "applied": result_tag not in ("rejected", "rolled-back", "error"),
        })

    # 若三类实时治理源均尚无记录，兜底读取旧 ai_decisions(.legacy).jsonl 里的非 skipped 历史记录
    if not items:
        raw_legacy = rjl(paths.DECISIONS_PATH, limit=80)
        if not raw_legacy:
            raw_legacy = rjl(os.path.join(os.path.dirname(paths.DECISIONS_PATH), "ai_decisions.legacy.jsonl"), limit=80)
        legacy = [d for d in raw_legacy if d.get("status") == "evaluated"]
        return legacy[-100:]

    items.sort(key=lambda d: str(d.get("ts") or ""), reverse=True)
    return items[:100]
