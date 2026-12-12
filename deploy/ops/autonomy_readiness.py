#!/usr/bin/env python3
"""autonomy_readiness.py —— 自主决策链的每日可行动性体检（只读）。

回答一个问题：**今天 AI 有没有资格、有没有依据去动系统？**

检查项
------
1. 通道开关：freeze.json 的 dry_run 是否 true（否则自主通道按设计关闭）；
2. 在途候选：reports/autoapply_candidate.json 是否存在（存在=等 ft-daily 处理）；
3. 近期提交：autonomy_candidates.jsonl 里最近 24h 的 accepted 数（上限 1）；
4. 证据可用性：扫描 reports/*.json，列出 kind ∈ {calib_blend, param_eval} 的证据，
   标注 verdict / dsr / 生成时间 / 是否仍新鲜；verdict 允许集与新鲜度都读 policy（缺省 = skill / 8 天）
   且 dsr>=0.95 的证据才算 actionable；
5. 闸门状态：breadth gate 当前值 + 是否有 TTL 待回退。优先从
   reports/gate_state.json 一次读齐（2026-11-25 P4 收敛）；文件缺失/损坏/某段缺失/
   某段比源文件旧时回退到逐文件读，判定结果与旧版完全一致。

输出 reports/autonomy_readiness.json（--write 时落盘），退出码恒为 0——
这是体检不是告警，缺依据时如实说「今天不该动」。

用法：
    autonomy_readiness.py [--write]
"""
import json
import math
import os
import sys
import time
from datetime import datetime, timezone

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from lib.common import REPORTS as LIB_REPORTS   # noqa: E402  聚合文件统一路径来源

ROOT = "/srv/ft-dryrun"
REPORTS = os.path.join(ROOT, "reports")
OPS = os.path.join(ROOT, "ops")
OUT = os.path.join(REPORTS, "autonomy_readiness.json")
AUDIT = os.path.join(REPORTS, "autonomy_candidates.jsonl")
TTL_FILE = os.path.join(ROOT, "opbus", "ttl.json")
GATE_FILE = os.path.join(ROOT, "breadth_gate.json")
GATE_STATE = os.path.join(LIB_REPORTS, "gate_state.json")
# 阈值统一来自 policy/autonomy.json（2026-11-26 全流程自动化后已放宽；体检必须与
# autoapply 的硬判据用同一份 policy，否则"体检说可以、应用说不行"会互相矛盾）
try:
    from lib import policy as _policy
    from lib import schema as _schema
except Exception:  # noqa: BLE001
    _policy = None
    _schema = None


def _lim():
    return _policy.autoapply() if _policy else {}


def _max_age_s():
    v = _lim().get("max_evidence_age_days")
    return float(8 if v is None else v) * 86400


def _min_dsr():
    v = _lim().get("min_dsr_prob")
    if v is None:
        v = _lim().get("min_dsr")
    val = float(0.95 if v is None else v)
    return val if 0.0 <= val <= 1.0 else 0.95


def _max_submits_24h():
    v = _lim().get("max_per_day")
    return int(1 if v is None else v)


def _kinds():
    return tuple(_lim().get("evidence_kinds") or ("calib_blend", "param_eval"))


def _verdicts():
    return tuple(_lim().get("evidence_verdicts") or ("skill",))


MAX_EVIDENCE_AGE_S = 8 * 86400   # 兜底（policy 不可用时）
MIN_DSR = 0.95                    # 兜底
MAX_SUBMITS_24H = 1               # 兜底
KINDS = ("calib_blend", "param_eval")   # 兜底

def iso_now():
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")

def load_json(path, default=None):
    try:
        with open(path, encoding="utf-8") as fh:
            return json.load(fh)
    except Exception:
        return default

def as_dict(doc):
    """只接受 dict 的 JSON 载荷；列表/标量/None 一律当空 dict（体检不因脏文件崩）。"""
    return doc if isinstance(doc, dict) else {}


def fresh_section(gs, name):
    """从 gate_state 取一段，且只在「源文件 mtime 与写入时一致」时才采信。

    聚合文件可能落后于源文件（回滚、手工改、并发丢更新）——那种情况返回 None，
    调用方回退到逐文件读，判定结果因此与旧版完全一致。
    """
    sec = gs.get(name) if isinstance(gs, dict) else None
    if not isinstance(sec, dict) or not sec:
        return None
    src, ns = sec.get("source"), sec.get("source_mtime_ns")
    if not src or ns is None:
        return None
    try:
        return sec if int(os.stat(src).st_mtime_ns) == int(ns) else None
    except (OSError, TypeError, ValueError):
        return None


def parse_ts(raw):
    s = str(raw or "").strip()
    if not s:
        return None
    if s.endswith("Z"):
        s = s[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(s)
    except Exception:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.timestamp()

def evidence_scan(now_ts):
    found = []
    try:
        names = sorted(os.listdir(REPORTS))
    except OSError:
        return found
    for name in names:
        if not name.endswith(".json") or name.startswith("."):
            continue
        path = os.path.join(REPORTS, name)
        doc = load_json(path)
        if not isinstance(doc, dict) or doc.get("kind") not in _kinds():
            continue
        ts = parse_ts(doc.get("generated_at"))
        src = "generated_at"
        if ts is None:
            # 证据没写 generated_at 时退到文件 mtime，并标注来源（不假装是 generated_at）
            try:
                ts = os.path.getmtime(path)
                src = "file_mtime"
            except OSError:
                ts = None
        age_d = None if ts is None else round((now_ts - ts) / 86400.0, 2)
        fresh = bool(ts is not None and -300.0 <= (now_ts - ts) <= _max_age_s())
        dsr_raw = doc.get("dsr")
        dsr_val = None
        if dsr_raw is not None and not isinstance(dsr_raw, bool):
            try:
                tmp_dsr = float(dsr_raw)
                if math.isfinite(tmp_dsr) and 0.0 <= tmp_dsr <= 1.0:
                    dsr_val = tmp_dsr
            except (TypeError, ValueError):
                dsr_val = None
        found.append({
            "file": "reports/" + name,
            "kind": doc.get("kind"),
            "verdict": doc.get("verdict"),
            "dsr": dsr_raw,
            "age_days": age_d,
            "ts_source": src,
            "fresh": fresh,
            "wfv_pass": doc.get("wfv_pass"),
            "target_params": doc.get("target_params") or doc.get("evaluated_params"),
            "actionable": bool(
                fresh and doc.get("verdict") in _verdicts()
                and dsr_val is not None and dsr_val >= _min_dsr()
                and doc.get("wfv_pass") is not False
            ),
        })
    return found

def submits_24h(now_ts):
    n = 0
    try:
        with open(AUDIT, encoding="utf-8") as fh:
            for line in fh:
                try:
                    rec = json.loads(line)
                except Exception:
                    continue
                if rec.get("result") != "accepted":
                    continue
                ts = float(rec.get("epoch") or 0) or (parse_ts(rec.get("at")) or 0)
                if now_ts - ts <= 86400:
                    n += 1
    except OSError:
        pass
    return n

def main():
    now_ts = time.time()
    fz = load_json(os.path.join(ROOT, "freeze.json"), {}) or {}
    dry_run = fz.get("dry_run") is True
    pending = os.path.isfile(os.path.join(REPORTS, "autoapply_candidate.json"))
    n24 = submits_24h(now_ts)
    ev = evidence_scan(now_ts)
    actionable = [e for e in ev if e["actionable"]]
    # 2026-11-25 P4：先读一次 reports/gate_state.json 拿齐闸门与 TTL；
    # 缺失/损坏/某段缺失/某段已过期 → 回退逐文件读，判定逻辑与旧版逐字一致。
    gs = as_dict(load_json(GATE_STATE, {}))
    bsec, tsec = fresh_section(gs, "breadth"), fresh_section(gs, "ttl")
    if bsec is not None:
        gate, gate_src = bsec.get("min_breadth"), "gate_state"
    else:
        gate, gate_src = as_dict(load_json(GATE_FILE, {})).get("min_breadth"), "files"
    if tsec is not None:
        ttl, ttl_src = as_dict(tsec.get("armed")), "gate_state"
    else:
        ttl = as_dict(load_json(TTL_FILE, {})).get("armed") or {}
        ttl_src = "files"

    lim = _lim()
    auto_enabled = bool(lim.get("enabled", False)) and lim.get("mode") != "proposal_only"
    reasons = []
    if not dry_run:
        reasons.append("dry_run 非 true，自主通道关闭（真实资金模式）")
    if not auto_enabled:
        reasons.append("policy.autoapply 当前处于 proposal_only / enabled=false（仅提案，不自动改参）")
    if pending:
        reasons.append("有在途候选，等 ft-daily 的 autoapply 处理")
    if n24 >= _max_submits_24h():
        reasons.append("24h 内已提交 %d 条，达到上限" % n24)
    if not actionable:
        allowed = _verdicts()
        fresh_ok = [e for e in ev if e["fresh"] and e["verdict"] in allowed]
        if not ev:
            reasons.append("reports 下没有任何 calib_blend / param_eval 证据")
        elif not fresh_ok:
            newest = min(ev, key=lambda e: (e["age_days"] if e["age_days"] is not None else 1e9))
            age_txt = ("%.2f 天前" % newest["age_days"]) if newest["age_days"] is not None else "时间未知"
            reasons.append("无新鲜可用证据（policy 允许 verdict=%s；最近 %s：verdict=%s，%s%s）"
                           % ("/".join(allowed), newest["file"], newest["verdict"], age_txt,
                              "" if newest.get("ts_source") == "generated_at" else "（按文件 mtime）"))
        else:
            reasons.append("有新鲜可用证据但 dsr/wfv 未达标")

    pol_doc = _policy.load()[0] if _policy is not None else None
    fz_schema_ok, fz_schema_probs = (
        _schema.validate_freeze_doc(fz, require_pairs=True)
        if _schema is not None and fz
        else (False, ["freeze.json 缺失或 schema 不可用"])
    )
    pol_schema_ok = bool(pol_doc is not None and "_load_error" not in pol_doc)

    doc = {
        "generated_at": iso_now(),
        "dry_run": dry_run,
        "channel_open": bool(dry_run and auto_enabled),
        "pending_candidate": pending,
        "submits_24h": n24,
        "can_submit_now": bool(dry_run and auto_enabled and not pending and n24 < _max_submits_24h() and actionable),
        "actionable_evidence": actionable,
        "evidence": ev,
        "why_not": reasons,
        "gate": {"min_breadth": gate, "ttl_armed": sorted(ttl.keys())},
        "gate_state_source": {"breadth": gate_src, "ttl": ttl_src},
        "schema_checks": {
            "freeze_ok": fz_schema_ok,
            "freeze_problems": fz_schema_probs,
            "policy_ok": pol_schema_ok,
        },
        "policy": ({"source": _policy.source(), "summary": _policy.summary()}
                   if _policy is not None else {"source": None, "summary": "policy 不可用（回落 2026-11-25 口径）"}),
        "note": "体检输出；can_submit_now=false 时不要提候选，缺依据就如实说今天不该动",
    }
    if "--write" in sys.argv[1:]:
        tmp = OUT + ".tmp"
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(doc, fh, ensure_ascii=False, indent=1)
        os.replace(tmp, OUT)
        try:
            os.chmod(OUT, 0o644)
        except OSError:
            pass
    print(json.dumps({k: doc[k] for k in ("generated_at", "channel_open", "pending_candidate",
                                          "submits_24h", "can_submit_now", "why_not")},
                     ensure_ascii=False))
    return 0

if __name__ == "__main__":
    sys.exit(main())
