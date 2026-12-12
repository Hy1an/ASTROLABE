#!/usr/bin/env python3
"""schema.py —— ASTROLABE 零依赖统一 Schema 校验层（纯标准库，Fail-Closed）。

覆盖四类关键配置与证据文件的严格静态校验：
  1. deploy/engine/strategy_params.json —— 策略可调参数单一配置源
  2. deploy/policy/autonomy.json        —— 自主化策略与硬红线结构
  3. deploy/engine/freeze.json          —— 冻结台账与 SHA-256 格式
  4. reports/calib_blend.json 等证据     —— 统计证据载荷（DSR / SR / 溯源参数）
"""
from __future__ import annotations

import math
import re
from datetime import datetime, timezone
from typing import Any

_SHA256_RE = re.compile(r"^[0-9a-f]{64}$")

# 全部 16 个可调策略参数元信息（唯一真源，供 change.py / autoapply.py / risk_engine.py 复用）
PARAM_SPECS: dict[str, dict[str, Any]] = {
    "MAX_STAKE_USDT":       {"bounds": (1.0, 4.0),    "type": float, "tighter": "le",   "target": "base",    "default": 4.0},
    "MAX_RISK_USDT":        {"bounds": (0.05, 0.14),  "type": float, "tighter": "le",   "target": "base",    "default": 0.14},
    "STOPLOSS_PCT":         {"bounds": (0.015, 0.05), "type": float, "tighter": "le",   "target": "base",    "default": 0.03},
    "MIN_SIGNAL_BREADTH":   {"bounds": (1, 8),        "type": int,   "tighter": "ge",   "target": "breadth", "default": 3},
    "MAX_DAILY_ENTRIES":    {"bounds": (1, 4),        "type": int,   "tighter": "le",   "target": "base",    "default": 4},
    "MONTHLY_LOSS_HALT":    {"bounds": (1.0, 3.5),    "type": float, "tighter": "le",   "target": "base",    "default": 3.5},
    "PEAK_DD_HALT_FLOOR":   {"bounds": (2.0, 6.0),    "type": float, "tighter": "le",   "target": "base",    "default": 6.0},
    "PEAK_DD_HALT_RATIO":   {"bounds": (0.10, 0.25),  "type": float, "tighter": "le",   "target": "base",    "default": 0.25},
    "FEE_RT":               {"bounds": (0.0, 0.01),   "type": float, "tighter": "ge",   "target": "base",    "default": 0.002},
    "MAX_ENTRY_DEVIATION":  {"bounds": (0.0, 0.01),   "type": float, "tighter": "le",   "target": "base",    "default": 0.002},
    "MAX_STALE_HOURS":      {"bounds": (1.0, 24.0),   "type": float, "tighter": "le",   "target": "base",    "default": 12.0},
    "MAX_CANDLE_MOVE":      {"bounds": (0.05, 0.5),   "type": float, "tighter": "le",   "target": "base",    "default": 0.25},
    # PREREG-VOL 定仓参数：VOL_SCALE_MAX 固定 1.0，"只缩不放"不进可调参数表
    "VOL_TARGET":           {"bounds": (0.005, 0.030),"type": float, "tighter": "le",   "target": "base",    "default": 0.014686},
    "VOL_SCALE_MIN":        {"bounds": (0.3, 0.8),    "type": float, "tighter": "le",   "target": "base",    "default": 0.5},
    "VOL_LOOKBACK":         {"bounds": (10, 100),     "type": int,   "tighter": "both", "target": "base",    "default": 30},
    "startup_candle_count": {"bounds": (199, 1499),   "type": int,   "tighter": "ge",   "target": "base",    "default": 399},
}


class SchemaError(ValueError):
    """Schema 校验失败异常。"""


def _is_num(val: Any) -> bool:
    """判断是否为有限数字（严格排除 bool、NaN、Inf）。"""
    if isinstance(val, bool) or not isinstance(val, (int, float)):
        return False
    return math.isfinite(float(val))


def _is_int(val: Any) -> bool:
    """判断是否为严格整数（排除 bool 与 float）。"""
    return isinstance(val, int) and not isinstance(val, bool)


def _is_str_list(val: Any, allow_empty: bool = True) -> bool:
    if not isinstance(val, list):
        return False
    if not allow_empty and not val:
        return False
    return all(isinstance(x, str) and bool(x.strip()) for x in val)


def parse_iso_timestamp(raw: Any) -> float:
    """解析 ISO8601 时间戳（无时区时默认按 UTC），失败抛 ValueError。"""
    s = str(raw or "").strip()
    if not s:
        raise ValueError("empty timestamp")
    if s.endswith("Z"):
        s = s[:-1] + "+00:00"
    dt = datetime.fromisoformat(s)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.timestamp()


def coerce_param(name: str, value: Any) -> int | float:
    """按 PARAM_SPECS 强类型转换参数，防止 bool/float 混入整数字段或 NaN 注入。"""
    if name not in PARAM_SPECS:
        raise SchemaError("%s 不在可改清单里" % name)
    spec = PARAM_SPECS[name]
    if isinstance(value, bool):
        raise ValueError("%s 不接受布尔值 %r" % (name, value))
    if spec["type"] is int:
        if isinstance(value, float):
            raise ValueError("%s 必须是整数（不能传浮点 %r）" % (name, value))
        if isinstance(value, str):
            raw = value.strip()
            if "." in raw or "e" in raw.lower():
                raise ValueError("%s 必须是整数（不能传浮点字面量 %r）" % (name, value))
            return int(raw)
        return int(value)
    v = float(value)
    if not math.isfinite(v):
        raise ValueError("%s 必须是有限浮点数（收到 %r）" % (name, value))
    return v


def validate_param_changes(
    changes: dict[str, Any] | None,
    current: dict[str, Any] | None = None,
    enforce_no_widen: bool = False,
) -> tuple[bool, dict[str, int | float], list[str]]:
    """逐项校验参数白名单、强类型、区间及只收不放方向，返回 (ok, normalized, problems)。"""
    problems: list[str] = []
    normalized: dict[str, int | float] = {}
    if not isinstance(changes, dict):
        return False, {}, ["参数变更载荷必须是字典"]
    for name, value in changes.items():
        if name not in PARAM_SPECS:
            problems.append("%s 不在可改清单里" % name)
            continue
        spec = PARAM_SPECS[name]
        lo, hi = spec["bounds"]
        try:
            v = coerce_param(name, value)
        except (TypeError, ValueError) as exc:
            problems.append(str(exc))
            continue
        if not (lo <= v <= hi):
            problems.append("%s=%s 越界，允许区间 [%s, %s]" % (name, value, lo, hi))
            continue
        if enforce_no_widen:
            if not isinstance(current, dict) or current.get(name) is None:
                problems.append("%s 缺少当前基线，拒绝跳过收紧方向校验" % name)
                continue
            cur_v = current[name]
            mode = spec["tighter"]
            if mode == "le" and float(v) > float(cur_v) + 1e-12:
                problems.append("%s=%s 放宽风险（当前 %s，仅允许 <=）" % (name, v, cur_v))
                continue
            if mode == "ge" and float(v) < float(cur_v) - 1e-12:
                problems.append("%s=%s 放宽风险（当前 %s，仅允许 >=）" % (name, v, cur_v))
                continue
        normalized[name] = v
    return (not problems), normalized, problems


def validate_strategy_params_doc(doc: Any) -> tuple[bool, dict[str, int | float], list[str]]:
    """校验 strategy_params.json 完整文档结构、版本号、类型与边界。"""
    problems: list[str] = []
    if not isinstance(doc, dict):
        return False, {}, ["strategy_params 根节点必须是 JSON 对象"]
    if not _is_int(doc.get("version")) or doc.get("version") != 1:
        problems.append("strategy_params.version 必须为整数 1（收到 %r）" % (doc.get("version"),))
    params = doc.get("params")
    if not isinstance(params, dict) or not params:
        problems.append("strategy_params.params 必须为非空字典")
        return False, {}, problems
    unknown = sorted(set(params.keys()) - set(PARAM_SPECS.keys()))
    if unknown:
        problems.append("strategy_params 含未知参数键：%s" % ", ".join(unknown))
    ok, normalized, change_probs = validate_param_changes(params)
    if not ok:
        problems.extend(change_probs)
    return (not problems), (normalized if not problems else {}), problems


def validate_autonomy_policy(doc: Any) -> tuple[bool, list[str]]:
    """校验 autonomy.json 结构与字段类型（区分结构错误与交由 policy 强制回落的红线值）。"""
    problems: list[str] = []
    if not isinstance(doc, dict):
        return False, ["autonomy policy 根节点必须是 JSON 对象"]

    if "version" in doc and (not _is_int(doc["version"]) or doc["version"] < 1):
        problems.append("version 必须为正整数")
    for meta_key in ("updated_at", "authorized", "note", "notes", "_comment"):
        if meta_key in doc and not isinstance(doc[meta_key], str):
            problems.append("%s 必须为字符串" % meta_key)

    sec_checks = {
        "autoapply": _check_policy_autoapply,
        "evidence_gate": _check_policy_evidence_gate,
        "farm": _check_policy_farm,
        "opbus": _check_policy_opbus,
        "proposal": _check_policy_proposal,
        "hard_locks": _check_policy_hard_locks,
    }
    for sec_name, fn in sec_checks.items():
        if sec_name not in doc:
            continue
        sec = doc[sec_name]
        if not isinstance(sec, dict):
            problems.append("%s 必须为字典" % sec_name)
        else:
            fn(sec, problems)
    return (not problems), problems


def _check_policy_autoapply(sec: dict[str, Any], problems: list[str]) -> None:
    if "enabled" in sec and not isinstance(sec["enabled"], bool):
        problems.append("autoapply.enabled 必须为布尔值")
    if "mode" in sec and not isinstance(sec["mode"], str):
        problems.append("autoapply.mode 必须为字符串")
    if "max_per_day" in sec and (not _is_int(sec["max_per_day"]) or sec["max_per_day"] < 0):
        problems.append("autoapply.max_per_day 必须为非负整数")
    if "max_param_changes" in sec and (not _is_int(sec["max_param_changes"]) or sec["max_param_changes"] < 1):
        problems.append("autoapply.max_param_changes 必须为正整数")
    for lk in ("evidence_kinds", "evidence_verdicts"):
        if lk in sec and not _is_str_list(sec[lk], allow_empty=True):
            problems.append("autoapply.%s 必须为字符串列表" % lk)
    for nk in ("min_dsr_prob", "min_dsr"):
        if nk in sec and not _is_num(sec[nk]):
            problems.append("autoapply.%s 必须为有限数字" % nk)
    if "no_widen" in sec and not isinstance(sec["no_widen"], bool):
        problems.append("autoapply.no_widen 必须为布尔值")
    if "max_evidence_age_days" in sec and (not _is_num(sec["max_evidence_age_days"]) or float(sec["max_evidence_age_days"]) <= 0):
        problems.append("autoapply.max_evidence_age_days 必须为正数")
    if "min_global_windows" in sec and (not _is_int(sec["min_global_windows"]) or sec["min_global_windows"] < 0):
        problems.append("autoapply.min_global_windows 必须为非负整数")


def _check_policy_evidence_gate(sec: dict[str, Any], problems: list[str]) -> None:
    if "tighten_max_step" in sec and (not _is_int(sec["tighten_max_step"]) or sec["tighten_max_step"] < 1):
        problems.append("evidence_gate.tighten_max_step 必须为正整数")
    if "tighten_ttl_hours" in sec and (not _is_num(sec["tighten_ttl_hours"]) or float(sec["tighten_ttl_hours"]) <= 0):
        problems.append("evidence_gate.tighten_ttl_hours 必须为正数")


def _check_policy_farm(sec: dict[str, Any], problems: list[str]) -> None:
    for sk in ("wake_mode", "wake_target", "wake_key", "wake_flag"):
        if sk in sec and not isinstance(sec[sk], str):
            problems.append("farm.%s 必须为字符串" % sk)
    if "weekly_full_run" in sec and not isinstance(sec["weekly_full_run"], bool):
        problems.append("farm.weekly_full_run 必须为布尔值")
    if "max_wait_minutes" in sec and (not _is_num(sec["max_wait_minutes"]) or float(sec["max_wait_minutes"]) <= 0):
        problems.append("farm.max_wait_minutes 必须为正数")


def _check_policy_opbus(sec: dict[str, Any], problems: list[str]) -> None:
    if "rate_max_per_hour" in sec and (not _is_int(sec["rate_max_per_hour"]) or sec["rate_max_per_hour"] < 1):
        problems.append("opbus.rate_max_per_hour 必须为正整数")
    if "rate_min_gap_sec" in sec and (not _is_num(sec["rate_min_gap_sec"]) or float(sec["rate_min_gap_sec"]) < 0):
        problems.append("opbus.rate_min_gap_sec 必须为非负数")


def _check_policy_proposal(sec: dict[str, Any], problems: list[str]) -> None:
    if "hermes_can_submit" in sec and not isinstance(sec["hermes_can_submit"], bool):
        problems.append("proposal.hermes_can_submit 必须为布尔值")
    if "max_per_day" in sec and (not _is_int(sec["max_per_day"]) or sec["max_per_day"] < 0):
        problems.append("proposal.max_per_day 必须为非负整数")


def _check_policy_hard_locks(sec: dict[str, Any], problems: list[str]) -> None:
    if "dry_run" in sec and not isinstance(sec["dry_run"], bool):
        problems.append("hard_locks.dry_run 必须为布尔值")
    for lk in ("ai_forbidden_verbs", "always_human_only_verbs", "human_only_verbs", "forbidden_params"):
        if lk in sec and not _is_str_list(sec[lk], allow_empty=True):
            problems.append("hard_locks.%s 必须为字符串列表" % lk)


def validate_freeze_doc(doc: Any, require_pairs: bool = True) -> tuple[bool, list[str]]:
    """校验 freeze.json 结构、dry_run 布尔类型、pairs 列表及所有 *_sha256 哈希格式。"""
    problems: list[str] = []
    if not isinstance(doc, dict):
        return False, ["freeze.json 根节点必须是 JSON 对象"]
    ver = doc.get("version")
    if not isinstance(ver, str) or not ver.strip():
        problems.append("freeze.version 必须为非空字符串")
    if not isinstance(doc.get("dry_run"), bool):
        problems.append("freeze.dry_run 必须为布尔值")
    if require_pairs or "pairs" in doc:
        if not _is_str_list(doc.get("pairs"), allow_empty=False):
            problems.append("freeze.pairs 必须为非空字符串列表")
    for k, v in doc.items():
        if isinstance(k, str) and k.endswith("_sha256") and v is not None:
            if not isinstance(v, str) or not _SHA256_RE.match(v):
                problems.append("freeze.%s 不是合法 64 位小写 SHA-256" % k)
    return (not problems), problems


def validate_evidence_doc(doc: Any) -> tuple[bool, list[str]]:
    """校验 calib_blend / param_eval 等统计证据 JSON 结构（Fail-Closed）。"""
    problems: list[str] = []
    if not isinstance(doc, dict):
        return False, ["证据内容必须是 JSON 对象"]

    for sk in ("kind", "verdict"):
        v = doc.get(sk)
        if not isinstance(v, str) or not v.strip():
            problems.append("证据 %s 必须为非空字符串" % sk)

    raw_dsr = doc.get("dsr")
    if raw_dsr is None or isinstance(raw_dsr, bool):
        problems.append("dsr_missing")
    else:
        try:
            dsr_f = float(raw_dsr)
        except (TypeError, ValueError):
            problems.append("dsr_not_numeric:%r" % raw_dsr)
        else:
            if not math.isfinite(dsr_f) or not (0.0 <= dsr_f <= 1.0):
                problems.append("dsr_out_of_prob_range:%s" % dsr_f)

    has_obs = doc.get("sr_obs") is not None
    has_sr0 = doc.get("sr_0") is not None
    if has_obs != has_sr0:
        problems.append("sr_fields_incomplete")
    elif has_obs and has_sr0:
        if not (_is_num(doc["sr_obs"]) and _is_num(doc["sr_0"])):
            problems.append("sr_fields_not_numeric")

    gen = doc.get("generated_at")
    try:
        parse_iso_timestamp(gen)
    except Exception:
        problems.append("证据 generated_at 无效：%r" % (gen,))

    if "wfv_pass" in doc and doc["wfv_pass"] is not None and not isinstance(doc["wfv_pass"], bool):
        problems.append("证据 wfv_pass 必须为布尔值")

    for pk in ("target_params", "evaluated_params"):
        if pk in doc and doc[pk] is not None:
            tp = doc[pk]
            if not isinstance(tp, dict):
                problems.append("证据 %s 必须是映射对象" % pk)
            else:
                for p_name, p_val in tp.items():
                    if not isinstance(p_name, str) or not p_name.strip():
                        problems.append("证据 %s 含无效参数名" % pk)
                    elif not _is_num(p_val):
                        problems.append("证据 %s[%s] 必须为有限数字" % (pk, p_name))

    return (not problems), problems
