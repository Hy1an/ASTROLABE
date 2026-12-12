#!/usr/bin/env python3
"""policy.py —— 自主化策略单一真源（deploy/policy/autonomy.json 的读取器）。

为什么要有它（2026-11-26）：用户要求「启用全流程自动化，放宽权限」。此前阈值写死在
三个脚本里——autoapply.py 的 MIN_DSR/MAX_EVIDENCE_AGE_S、evidence_gate.py 的 6h TTL、
opverbs.py 的 12 次/小时限流。调一次参数要改三处代码、还得三处对齐；现在阈值集中到
一份 JSON（投放为 /srv/ft-dryrun/policy/autonomy.json），代码只读它。

两条安全约束（代码级，policy 只能收紧不能放宽）：
  1. dry_run 必须为 true：policy 把 dry_run 写成 false 会被忽略并在 stderr 告警——
     "全自动"只在 dry-run 内成立，实盘开关永远人工；
  2. human_only_verbs / forbidden_params 只能"加"：policy 里的清单与代码内建清单取并集，
     删不掉 change.strategy / whitelist / halt.reset，也删不掉 dry_run / stake_amount 等。

缺省行为与 2026-11-25 完全一致（DEFAULTS 就是当时的硬编码值），所以回滚 = 删掉 policy 文件。

查找顺序：环境变量 AUTONOMY_POLICY → /srv/ft-dryrun/policy/autonomy.json →
本仓库 deploy/policy/autonomy.json（本地测试）。
"""
import copy
import json
import os
import sys

DEFAULTS = {
    "version": 1,
    "autoapply": {
        "enabled": True,
        "max_per_day": 1,
        "max_param_changes": 3,
        "evidence_kinds": ["calib_blend", "param_eval"],
        "evidence_verdicts": ["skill"],
        "min_dsr": 0.95,
        "max_evidence_age_days": 8,
        "min_global_windows": 100,
    },
    "evidence_gate": {"tighten_max_step": 5, "tighten_ttl_hours": 6},
    "farm": {"wake_mode": "cadence", "weekly_full_run": True, "max_wait_minutes": 110,
             "wake_target": "", "wake_key": "", "wake_flag": "/root/worker-run/farm-now"},
    "opbus": {"rate_max_per_hour": 12, "rate_min_gap_sec": 30},
    "proposal": {"hermes_can_submit": True, "max_per_day": 1},
    "hard_locks": {"dry_run": True, "human_only_verbs": [], "forbidden_params": []},
}

# 代码内建红线：policy 只能追加，不能删除
BASE_HUMAN_ONLY_VERBS = ("change.strategy", "whitelist", "halt.reset")
BASE_FORBIDDEN_PARAMS = ("dry_run", "stake_amount", "pairs", "strategy", "active_strategy")

REPO_POLICY = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                           "..", "policy", "autonomy.json")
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


def load(path=None):
    """读 policy 并合并到 DEFAULTS；返回 (dict, source_path or None)。结果按路径缓存。"""
    cand = [path] if path else candidates()
    for p in cand:
        if p and os.path.isfile(p):
            key = os.path.abspath(p)
            if key in _cache:
                return _cache[key]
            try:
                with open(p, encoding="utf-8") as fh:
                    raw = json.load(fh)
            except Exception as exc:  # noqa: BLE001
                print("policy: 解析失败 %s: %s（用默认值）" % (p, exc), file=sys.stderr)
                continue
            merged = _merge(DEFAULTS, raw)
            merged["hard_locks"]["human_only_verbs"] = sorted(
                set(BASE_HUMAN_ONLY_VERBS) | set(merged["hard_locks"].get("human_only_verbs") or []))
            merged["hard_locks"]["forbidden_params"] = sorted(
                set(BASE_FORBIDDEN_PARAMS) | set(merged["hard_locks"].get("forbidden_params") or []))
            if merged["hard_locks"].get("dry_run") is not True:
                print("policy: 拒绝把 dry_run 设为非 true（实盘开关永远人工）——已回落为 true",
                      file=sys.stderr)
                merged["hard_locks"]["dry_run"] = True
            _cache[key] = (merged, key)
            return _cache[key]
    _cache[None] = (copy.deepcopy(DEFAULTS), None)
    return _cache[None]


def section(name):
    return load()[0].get(name) or {}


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
    return ("autoapply=%s/%d/天 dsr>=%.2f 证据<=%dd verdict=%s | gate TTL=%dh | "
            "farm=%s | opbus=%d/h %ds"
            % (a.get("enabled"), a.get("max_per_day"), a.get("min_dsr"),
               a.get("max_evidence_age_days"), "/".join(a.get("evidence_verdicts") or []),
               e.get("tighten_ttl_hours"), f.get("wake_mode"),
               o.get("rate_max_per_hour"), o.get("rate_min_gap_sec")))


if __name__ == "__main__":
    pol, src = load()
    print(json.dumps({"source": src, "summary": summary(), "policy": pol},
                     ensure_ascii=False, indent=1))