#!/usr/bin/env python3
"""policy.py —— 自主化策略单一真源（deploy/policy/autonomy.json 的读取器）。

安全约束（代码级，policy 只能收紧不能放宽）：
  1. dry_run 必须为 true：policy 把 dry_run 写成 false 会被忽略并在 stderr 告警——
     "全自动"只在 dry-run 内成立，实盘开关永远人工；
  2. always_human_only_verbs / ai_forbidden_verbs / forbidden_params 只能追加，不能删除；
  3. min_dsr_prob 严格限制为 [0.0, 1.0] 概率量纲（防把 Sharpe 比值误当 DSR 概率）。
"""
import copy
import json
import math
import os
import sys

try:
    from . import schema
except ImportError:  # 直接作为 __main__ 脚本运行时的兜底
    import schema  # type: ignore[no-redef]

DEFAULTS = {
    "version": 1,
    "autoapply": {
        "enabled": False,
        "mode": "proposal_only",
        "max_per_day": 1,
        "max_param_changes": 3,
        "evidence_kinds": ["calib_blend", "param_eval"],
        "evidence_verdicts": ["skill"],
        "min_dsr_prob": 0.95,
        "no_widen": True,
        "max_evidence_age_days": 8,
        "min_global_windows": 100,
    },
    "evidence_gate": {"tighten_max_step": 5, "tighten_ttl_hours": 12},
    "farm": {
        "wake_mode": "cadence",
        "weekly_full_run": True,
        "max_wait_minutes": 110,
        "wake_target": "",
        "wake_key": "",
        "wake_flag": "/root/worker-run/farm-now",
    },
    "opbus": {"rate_max_per_hour": 12, "rate_min_gap_sec": 30},
    "proposal": {"hermes_can_submit": True, "max_per_day": 1},
    "hard_locks": {
        "dry_run": True,
        "ai_forbidden_verbs": [],
        "always_human_only_verbs": [],
        "forbidden_params": [],
    },
}

# 代码内建红线：policy 只能追加，不能删除
BASE_ALWAYS_HUMAN_ONLY_VERBS = ("change.strategy", "whitelist", "halt.reset")
BASE_AI_FORBIDDEN_VERBS = ("change.param", "change.strategy", "whitelist", "halt.reset")
BASE_HUMAN_ONLY_VERBS = BASE_AI_FORBIDDEN_VERBS
BASE_FORBIDDEN_PARAMS = ("dry_run", "stake_amount", "pairs", "strategy", "active_strategy")

REPO_POLICY = os.path.join(
    os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
    "..", "policy", "autonomy.json",
)
HOST_POLICY = "/srv/ft-dryrun/policy/autonomy.json"

_cache = {}


def candidates():
    out = []
    env = os.environ.get("AUTONOMY_POLICY")
    if env:
        out.append(env)
    out.extend([HOST_POLICY, os.path.normpath(REPO_POLICY)])
    return out


def _merge(base, override):
    out = copy.deepcopy(base)
    for k, v in (override or {}).items():
        if isinstance(v, dict) and isinstance(out.get(k), dict):
            out[k] = _merge(out[k], v)
        else:
            out[k] = copy.deepcopy(v)
    return out


def _normalize_policy(merged, raw=None):
    aa = merged.setdefault("autoapply", {})
    raw_aa = (raw or {}).get("autoapply", {}) if isinstance(raw, dict) else {}
    if isinstance(raw_aa, dict) and "min_dsr_prob" in raw_aa:
        raw_dsr = raw_aa.get("min_dsr_prob")
    elif isinstance(raw_aa, dict) and "min_dsr" in raw_aa:
        raw_dsr = raw_aa.get("min_dsr")
    else:
        raw_dsr = aa.get("min_dsr_prob")
        if raw_dsr is None and "min_dsr" in aa:
            raw_dsr = aa.get("min_dsr")
    try:
        dsr_prob = float(DEFAULTS["autoapply"]["min_dsr_prob"] if raw_dsr is None else raw_dsr)
    except (TypeError, ValueError):
        dsr_prob = float(DEFAULTS["autoapply"]["min_dsr_prob"])
    if not math.isfinite(dsr_prob) or not (0.0 <= dsr_prob <= 1.0):
        print("policy: min_dsr_prob=%r 超出 [0,1] 概率区间，已回落 0.95" % (raw_dsr,), file=sys.stderr)
        dsr_prob = 0.95
    aa["min_dsr_prob"] = dsr_prob
    aa["min_dsr"] = dsr_prob

    # 必须显式同时设 enabled=true 与 mode="armed" 才开闸，绝不把 proposal_only 自动升级为 armed
    if aa.get("enabled") is True and aa.get("mode") == "armed":
        aa["mode"] = "armed"
    else:
        aa["enabled"] = False
        aa["mode"] = "proposal_only"

    hl = merged.setdefault("hard_locks", {})
    legacy_human = hl.get("human_only_verbs") or []
    always_human = sorted(
        set(BASE_ALWAYS_HUMAN_ONLY_VERBS)
        | set(hl.get("always_human_only_verbs") or [])
    )
    ai_forbidden = sorted(
        set(BASE_AI_FORBIDDEN_VERBS)
        | set(BASE_HUMAN_ONLY_VERBS)
        | set(hl.get("ai_forbidden_verbs") or [])
        | set(always_human)
        | set(legacy_human)
    )
    hl["always_human_only_verbs"] = always_human
    hl["ai_forbidden_verbs"] = ai_forbidden
    hl["human_only_verbs"] = list(ai_forbidden)
    hl["forbidden_params"] = sorted(set(BASE_FORBIDDEN_PARAMS) | set(hl.get("forbidden_params") or []))
    if hl.get("dry_run") is not True:
        print("policy: 拒绝把 dry_run 设为非 true（实盘开关永远人工）——已回落为 true", file=sys.stderr)
        hl["dry_run"] = True
    return merged


def _fail_closed_policy(reason):
    """文件存在但损坏/非 JSON 对象时 Fail-Closed：强制关闭自动化并保持最严红线。"""
    doc = _normalize_policy(copy.deepcopy(DEFAULTS))
    doc["autoapply"]["enabled"] = False
    doc["autoapply"]["mode"] = "proposal_only"
    doc["hard_locks"]["dry_run"] = True
    doc["_load_error"] = str(reason)[:200]
    return doc


def load(path=None):
    """读 policy 并合并到 DEFAULTS；返回 (深拷贝 dict, source_path or None)。"""
    cand = [path] if path else candidates()
    for p in cand:
        if p and os.path.isfile(p):
            key = os.path.abspath(p)
            if key in _cache:
                doc, src = _cache[key]
                return copy.deepcopy(doc), src
            try:
                with open(p, encoding="utf-8") as fh:
                    raw = json.load(fh)
                schema_ok, schema_probs = schema.validate_autonomy_policy(raw)
                if not schema_ok:
                    raise schema.SchemaError("；".join(schema_probs))
                merged = _normalize_policy(_merge(DEFAULTS, raw), raw)
            except Exception as exc:  # noqa: BLE001
                print("policy: 解析失败 %s: %s（Fail-Closed：关闭 autoapply）" % (p, exc), file=sys.stderr)
                return _fail_closed_policy(exc), key
            _cache[key] = (merged, key)
            return copy.deepcopy(merged), key
    if None not in _cache:
        _cache[None] = (_normalize_policy(copy.deepcopy(DEFAULTS)), None)
    doc, src = _cache[None]
    return copy.deepcopy(doc), src


def section(name):
    return copy.deepcopy(load()[0].get(name) or {})


def autoapply():
    return section("autoapply")


def evidence_gate():
    return section("evidence_gate")


def farm():
    return section("farm")


def opbus():
    return section("opbus")


def hard_locks():
    return section("hard_locks")


def source():
    return load()[1]


def summary():
    """一行摘要，供 readiness/晨报展示"当前放宽到什么程度"。"""
    a, e, f, o = autoapply(), evidence_gate(), farm(), opbus()
    return (
        "autoapply=%s(%s)/%d/天 dsr_prob>=%.2f 证据<=%dd verdict=%s | gate TTL=%dh | "
        "farm=%s | opbus=%d/h %ds"
        % (
            a.get("enabled"),
            a.get("mode"),
            a.get("max_per_day"),
            a.get("min_dsr_prob", 0.95),
            a.get("max_evidence_age_days"),
            "/".join(a.get("evidence_verdicts") or []),
            e.get("tighten_ttl_hours"),
            f.get("wake_mode"),
            o.get("rate_max_per_hour"),
            o.get("rate_min_gap_sec"),
        )
    )


if __name__ == "__main__":
    pol, src = load()
    print(json.dumps({"source": src, "summary": summary(), "policy": pol}, ensure_ascii=False, indent=1))
