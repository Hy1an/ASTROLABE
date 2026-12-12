#!/usr/bin/env python3
"""risk_engine.py —— ASTROLABE 纯标准库风控状态机与参数加载器（回测-实盘同构内核）。

核心设计（Research-to-Live Parity）：
  1. 零第三方与零框架依赖（不导入 numpy / pandas / talib / freqtrade），
     既可直接嵌入实盘/dry-run 策略 Mixin，也可在离线研究与历史事件流回放中原样调用；
  2. 零文件 I/O 与零数据库假设：状态机输入 (now_utc, equity, prev_state, reset_cred)
     并返回确定的新状态字典与放行/熔断/拒绝决策，由外层决定如何持久化或记账；
  3. P0-1 不变量：update_equity_state() 永远保留 prev_state 中的 open_halt_id /
     halt_reason / halted_at，杜绝权益刷新抹除熔断锁导致的复位死锁。
"""
from __future__ import annotations

import json
import logging
import math
import os
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any

logger = logging.getLogger(__name__)
_HERE = os.path.dirname(os.path.abspath(__file__))

# 与 deploy/ops/lib/schema.py PARAM_SPECS 完全对齐的冻结默认参数（16 项）
DEFAULT_STRATEGY_PARAMS: dict[str, int | float] = {
    "MAX_STAKE_USDT": 4.0,
    "MAX_RISK_USDT": 0.14,
    "STOPLOSS_PCT": 0.03,
    "MIN_SIGNAL_BREADTH": 3,
    "MAX_DAILY_ENTRIES": 4,
    "MONTHLY_LOSS_HALT": 3.5,
    "PEAK_DD_HALT_FLOOR": 6.0,
    "PEAK_DD_HALT_RATIO": 0.25,
    "FEE_RT": 0.002,
    "MAX_ENTRY_DEVIATION": 0.002,
    "MAX_STALE_HOURS": 12.0,
    "MAX_CANDLE_MOVE": 0.25,
    "VOL_TARGET": 0.014686,
    "VOL_SCALE_MIN": 0.5,
    "VOL_LOOKBACK": 30,
    "startup_candle_count": 399,
}

# 模块顶层绑定参数（不包含仅作用于子类/类属性的 MIN_SIGNAL_BREADTH 与 startup_candle_count）
_MODULE_PARAM_TYPES: dict[str, type] = {
    "MAX_STAKE_USDT": float,
    "MAX_RISK_USDT": float,
    "STOPLOSS_PCT": float,
    "MAX_DAILY_ENTRIES": int,
    "MONTHLY_LOSS_HALT": float,
    "PEAK_DD_HALT_FLOOR": float,
    "PEAK_DD_HALT_RATIO": float,
    "FEE_RT": float,
    "MAX_ENTRY_DEVIATION": float,
    "MAX_STALE_HOURS": float,
    "MAX_CANDLE_MOVE": float,
    "VOL_TARGET": float,
    "VOL_SCALE_MIN": float,
    "VOL_LOOKBACK": int,
}

_PARAM_BOUNDS: dict[str, tuple[float, float, type]] = {
    "MAX_STAKE_USDT": (1.0, 4.0, float),
    "MAX_RISK_USDT": (0.05, 0.14, float),
    "STOPLOSS_PCT": (0.015, 0.05, float),
    "MIN_SIGNAL_BREADTH": (1, 8, int),
    "MAX_DAILY_ENTRIES": (1, 4, int),
    "MONTHLY_LOSS_HALT": (1.0, 3.5, float),
    "PEAK_DD_HALT_FLOOR": (2.0, 6.0, float),
    "PEAK_DD_HALT_RATIO": (0.10, 0.25, float),
    "FEE_RT": (0.0, 0.01, float),
    "MAX_ENTRY_DEVIATION": (0.0, 0.01, float),
    "MAX_STALE_HOURS": (1.0, 24.0, float),
    "MAX_CANDLE_MOVE": (0.05, 0.5, float),
    "VOL_TARGET": (0.005, 0.030, float),
    "VOL_SCALE_MIN": (0.3, 0.8, float),
    "VOL_LOOKBACK": (10, 100, int),
    "startup_candle_count": (199, 1499, int),
}

_HALT_LOCK_KEYS = ("open_halt_id", "halt_reason", "halted_at")


def ensure_utc(dt: Any) -> datetime | None:
    """统一将时间转换为 UTC aware；遇到 naive 时间按 UTC 解释。"""
    if dt is None:
        return None
    if isinstance(dt, str):
        s = dt.strip()
        if not s:
            return None
        if s.endswith("Z"):
            s = s[:-1] + "+00:00"
        dt = datetime.fromisoformat(s)
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def resolve_params_path(path: str | None = None, base_dir: str | None = None) -> str:
    """按 显式参数 > 环境变量 STRATEGY_PARAMS_PATH > 同目录 strategy_params.json 解析路径。"""
    if path:
        return path
    env = os.environ.get("STRATEGY_PARAMS_PATH")
    if env:
        return env
    return os.path.join(base_dir or _HERE, "strategy_params.json")


def load_strategy_params(
    path: str | None = None,
    base_dir: str | None = None,
    strict: bool = False,
) -> dict[str, int | float]:
    """加载并严格校验 strategy_params.json；文件缺失时返回空字典以兼容模块字面兜底。"""
    target = resolve_params_path(path=path, base_dir=base_dir)
    if not os.path.isfile(target):
        return {}
    try:
        with open(target, "r", encoding="utf-8") as fh:
            doc = json.load(fh)
        if not isinstance(doc, dict) or doc.get("version") != 1:
            raise ValueError("strategy_params.json version 必须为 1")
        params = doc.get("params")
        if not isinstance(params, dict) or not params:
            raise ValueError("strategy_params.json params 必须为非空字典")
        out: dict[str, int | float] = {}
        for name, val in params.items():
            if name not in _PARAM_BOUNDS:
                raise ValueError("strategy_params.json 含未知参数 %s" % name)
            if isinstance(val, bool):
                raise ValueError("strategy_params[%s] 不接受布尔值" % name)
            lo, hi, typ = _PARAM_BOUNDS[name]
            if typ is int:
                if isinstance(val, float):
                    raise ValueError("strategy_params[%s] 必须为整数" % name)
                coerced: int | float = int(val)
            else:
                coerced = float(val)
                if not math.isfinite(coerced):
                    raise ValueError("strategy_params[%s] 非有限数" % name)
            if not (lo <= coerced <= hi):
                raise ValueError("strategy_params[%s]=%s 超出区间 [%s, %s]" % (name, coerced, lo, hi))
            out[name] = coerced
        return out
    except Exception as exc:
        if strict:
            raise ValueError("加载 %s 失败: %s" % (target, exc)) from exc
        logger.warning("加载 %s 失败，回退策略模块字面默认值: %s", target, exc)
        return {}


def apply_strategy_params(
    module_globals: dict[str, Any],
    strategy_cls: Any = None,
    base_dir: str | None = None,
    path: str | None = None,
) -> dict[str, int | float]:
    """启动时将 strategy_params.json 注入策略模块命名空间与策略类属性。"""
    loaded = load_strategy_params(path=path, base_dir=base_dir, strict=False)
    merged = dict(DEFAULT_STRATEGY_PARAMS)
    for k, v in loaded.items():
        merged[k] = v
    # 仅保留真实从配置读取到的键，避免未迁移模式下默认值遮蔽子类类属性
    module_globals["_STRATEGY_PARAMS"] = dict(loaded)
    if not loaded:
        return merged

    for name, typ in _MODULE_PARAM_TYPES.items():
        if name in loaded:
            module_globals[name] = typ(loaded[name])

    if strategy_cls is not None:
        if "STOPLOSS_PCT" in loaded:
            strategy_cls.stoploss = -float(loaded["STOPLOSS_PCT"])
        if "MAX_STAKE_USDT" in loaded:
            strategy_cls.stake_amount = float(loaded["MAX_STAKE_USDT"])
        if "startup_candle_count" in loaded:
            strategy_cls.startup_candle_count = int(loaded["startup_candle_count"])
    return merged


def vol_scale_stake_pure(
    sigma: Any,
    proposed_stake: float,
    vol_target: float = 0.014686,
    scale_min: float = 0.5,
    scale_max: float = 1.0,
) -> tuple[float, float]:
    """PREREG-VOL 定仓纯函数（只缩不放；sigma 缺失/非正/NaN 时原样回退 fixed）。"""
    try:
        sv = float(sigma)
    except (TypeError, ValueError):
        return proposed_stake, 1.0
    if not (sv > 0.0):
        return proposed_stake, 1.0
    scale = max(float(scale_min), min(float(scale_max), float(vol_target) / sv))
    return float(proposed_stake) * scale, scale


@dataclass(frozen=True)
class RiskConfig:
    """不可变风控参数配置（与冻结基线和 strategy_params.json 一致）。"""

    max_stake_usdt: float = 4.0
    max_risk_usdt: float = 0.14
    stoploss_pct: float = 0.03
    fee_rt: float = 0.002
    max_entry_deviation: float = 0.002
    max_stale_hours: float = 12.0
    max_candle_move: float = 0.25
    vol_target: float = 0.014686
    vol_scale_min: float = 0.5
    vol_scale_max: float = 1.0
    vol_lookback: int = 30
    max_daily_entries: int = 4
    monthly_loss_halt: float = 3.5
    peak_dd_halt_floor: float = 6.0
    peak_dd_halt_ratio: float = 0.25
    no_stake_cap: bool = False

    @classmethod
    def from_mapping(cls, mapping: dict[str, Any] | None = None) -> "RiskConfig":
        src = dict(DEFAULT_STRATEGY_PARAMS)
        if mapping:
            src.update(mapping)
        return cls(
            max_stake_usdt=float(src["MAX_STAKE_USDT"]),
            max_risk_usdt=float(src["MAX_RISK_USDT"]),
            stoploss_pct=float(src["STOPLOSS_PCT"]),
            fee_rt=float(src["FEE_RT"]),
            max_entry_deviation=float(src["MAX_ENTRY_DEVIATION"]),
            max_stale_hours=float(src["MAX_STALE_HOURS"]),
            max_candle_move=float(src["MAX_CANDLE_MOVE"]),
            vol_target=float(src["VOL_TARGET"]),
            vol_scale_min=float(src["VOL_SCALE_MIN"]),
            vol_scale_max=float(src.get("VOL_SCALE_MAX", 1.0)),
            vol_lookback=int(src["VOL_LOOKBACK"]),
            max_daily_entries=int(src["MAX_DAILY_ENTRIES"]),
            monthly_loss_halt=float(src["MONTHLY_LOSS_HALT"]),
            peak_dd_halt_floor=float(src["PEAK_DD_HALT_FLOOR"]),
            peak_dd_halt_ratio=float(src["PEAK_DD_HALT_RATIO"]),
            no_stake_cap=bool(src.get("NO_STAKE_CAP", False)),
        )


@dataclass(frozen=True)
class RiskDecision:
    """风控状态机单步输出：动作、原因、最终建议仓位、缩放因子、指标详情与新状态。"""

    action: str          # "ok" | "halt" | "halt_reset" | "reject"
    reason: str | None
    stake: float
    scale: float
    detail: dict[str, Any]
    state: dict[str, Any]


class RiskEngine:
    """无副作用的确定性风控状态机（实盘/dry-run 与回测回放共用同一份规则）。"""

    def __init__(self, cfg: RiskConfig | None = None) -> None:
        self.cfg = cfg or RiskConfig()

    def halt_threshold(self, peak_equity: float) -> float:
        """熔断线：相对高水位 25% 与绝对下限 6.00U 取更严者（支持负数峰值按绝对值计）。"""
        return max(self.cfg.peak_dd_halt_floor, abs(float(peak_equity)) * self.cfg.peak_dd_halt_ratio)

    def update_equity_state(
        self,
        now_utc: datetime,
        equity: float,
        prev_state: dict[str, Any] | None = None,
        starting_equity_default: float | None = None,
    ) -> tuple[dict[str, Any], dict[str, Any]]:
        """更新高水位与日/月基准，同时严格保留既有 open_halt_id/halt_reason/halted_at。"""
        eq = float(equity)
        if not math.isfinite(eq):
            raise ValueError("equity 非有限数: %r" % (equity,))
        now = ensure_utc(now_utc) or datetime.now(timezone.utc)
        st = dict(prev_state or {})

        start = st.get("starting_equity")
        if start is None:
            start = float(starting_equity_default if starting_equity_default is not None else eq)
        else:
            start = float(start)

        dkey = now.strftime("%Y-%m-%d")
        mkey = now.strftime("%Y-%m")
        day_open = float(st["day_open"]) if (st.get("day") == dkey and st.get("day_open") is not None) else eq
        month_open = float(st["month_open"]) if (st.get("month") == mkey and st.get("month_open") is not None) else eq
        hw = max(float(st["high_water"]) if st.get("high_water") is not None else eq, eq)

        new_state = dict(st)
        new_state.update({
            "starting_equity": start,
            "high_water": hw,
            "day": dkey,
            "day_open": day_open,
            "month": mkey,
            "month_open": month_open,
        })
        # 确保已有熔断锁字段（open_halt_id / halt_reason / halted_at）绝不丢失
        for k in _HALT_LOCK_KEYS:
            if k in st:
                new_state[k] = st[k]

        metrics = {
            "peak": hw,
            "high_water": hw,
            "drawdown": hw - eq,
            "cum_pnl": eq - start,
            "day_pnl": eq - day_open,
            "month_pnl": eq - month_open,
            "equity": eq,
            "starting_equity": start,
            "dd_ratio": ((hw - eq) / hw) if hw > 0 else 0.0,
        }
        return new_state, metrics

    def evaluate_brake(
        self,
        metrics: dict[str, Any],
        state: dict[str, Any] | None,
        day_entries: int = 0,
        reset_cred: dict[str, Any] | None = None,
        require_reset_reason: bool = False,
    ) -> RiskDecision:
        """按「已持久化熔断 > 峰值回撤 > 月亏损 > 日入场上限」优先级裁决是否放行。"""
        st = dict(state or {})
        peak = float(metrics.get("peak", 0.0))
        drawdown = float(metrics.get("drawdown", 0.0))
        month_pnl = float(metrics.get("month_pnl", 0.0))
        eq = float(metrics.get("equity", peak - drawdown))
        threshold = self.halt_threshold(peak)

        persisted_hid = st.get("open_halt_id")
        if persisted_hid:
            h_reason = str(st.get("halt_reason") or "peak_drawdown_halt")
            h_detail = month_pnl if h_reason == "monthly_loss_halt" else drawdown
            if self._cred_matches(reset_cred, persisted_hid, require_reason=require_reset_reason):
                cleared = self._apply_reset_to_state(st, eq)
                reset_reason = h_reason + "_reset" if h_reason.endswith("_halt") else "peak_drawdown_halt_reset"
                return RiskDecision("halt_reset", reset_reason, 0.0, 1.0, {"value": h_detail, "halt_id": persisted_hid}, cleared)
            return RiskDecision("halt", h_reason, 0.0, 1.0, {"value": h_detail, "halt_id": persisted_hid}, st)

        if drawdown >= threshold:
            hid = self._new_halt_id(st, "peak_drawdown_halt")
            st.update({"open_halt_id": hid, "halt_reason": "peak_drawdown_halt", "halted_at": st.get("halted_at") or datetime.now(timezone.utc).isoformat()})
            if self._cred_matches(reset_cred, hid, require_reason=require_reset_reason):
                cleared = self._apply_reset_to_state(st, eq)
                return RiskDecision("halt_reset", "peak_drawdown_halt_reset", 0.0, 1.0, {"value": drawdown, "threshold": threshold, "halt_id": hid}, cleared)
            return RiskDecision("halt", "peak_drawdown_halt", 0.0, 1.0, {"value": drawdown, "threshold": threshold, "halt_id": hid}, st)

        if month_pnl <= -self.cfg.monthly_loss_halt:
            hid = self._new_halt_id(st, "monthly_loss_halt")
            st.update({"open_halt_id": hid, "halt_reason": "monthly_loss_halt", "halted_at": st.get("halted_at") or datetime.now(timezone.utc).isoformat()})
            if self._cred_matches(reset_cred, hid, require_reason=require_reset_reason):
                cleared = self._apply_reset_to_state(st, eq)
                return RiskDecision("halt_reset", "monthly_loss_halt_reset", 0.0, 1.0, {"value": month_pnl, "threshold": self.cfg.monthly_loss_halt, "halt_id": hid}, cleared)
            return RiskDecision("halt", "monthly_loss_halt", 0.0, 1.0, {"value": month_pnl, "threshold": self.cfg.monthly_loss_halt, "halt_id": hid}, st)

        if int(day_entries) >= self.cfg.max_daily_entries:
            return RiskDecision("reject", "daily_entry_cap", 0.0, 1.0, {"entries": int(day_entries), "cap": self.cfg.max_daily_entries}, st)

        return RiskDecision("ok", None, 0.0, 1.0, {"threshold": threshold}, st)

    def evaluate_entry(
        self,
        now_utc: datetime,
        equity: float,
        prev_state: dict[str, Any] | None,
        day_entries: int,
        proposed_stake: float,
        sigma: float | None = None,
        rate: float | None = None,
        ref_close: float | None = None,
        min_stake: float = 0.0,
        max_stake: float | None = None,
        candle_lag_hours: float | None = None,
        candle_move: float | None = None,
        check_live_guards: bool = True,
        reset_cred: dict[str, Any] | None = None,
    ) -> RiskDecision:
        """完整入场风控裁决：权益基准 -> 硬熔断/日上限 -> 实盘护栏 -> 波动率缩仓 -> 预算与最小下单额。"""
        new_state, metrics = self.update_equity_state(now_utc, equity, prev_state=prev_state)
        brake = self.evaluate_brake(metrics, new_state, day_entries=day_entries, reset_cred=reset_cred)
        if brake.action == "halt":
            return brake
        if brake.action == "reject":
            return brake
        cur_state = brake.state

        if check_live_guards:
            if candle_lag_hours is not None:
                if not math.isfinite(candle_lag_hours) or candle_lag_hours > self.cfg.max_stale_hours:
                    return RiskDecision("reject", "stale_data", 0.0, 1.0, {"lag_hours": candle_lag_hours}, cur_state)
            if candle_move is not None:
                if not math.isfinite(candle_move) or candle_move > self.cfg.max_candle_move:
                    return RiskDecision("reject", "suspect_move", 0.0, 1.0, {"move": candle_move}, cur_state)
            if rate is not None and ref_close is not None:
                r_f, c_f = float(rate), float(ref_close)
                if not (math.isfinite(r_f) and math.isfinite(c_f)) or r_f <= 0 or c_f <= 0:
                    return RiskDecision("reject", "deviation_invalid_ref", 0.0, 1.0, {"rate": rate, "ref_close": ref_close}, cur_state)
                dev = abs(r_f / c_f - 1.0)
                if not math.isfinite(dev) or dev > self.cfg.max_entry_deviation:
                    return RiskDecision("reject", "entry_deviation", 0.0, 1.0, {"deviation": dev}, cur_state)

        stake, scale = vol_scale_stake_pure(
            sigma,
            float(proposed_stake),
            vol_target=self.cfg.vol_target,
            scale_min=self.cfg.vol_scale_min,
            scale_max=self.cfg.vol_scale_max,
        )
        if max_stake and max_stake > 0 and stake > max_stake:
            stake = float(max_stake)

        if not self.cfg.no_stake_cap:
            if stake > self.cfg.max_stake_usdt + 1e-9:
                return RiskDecision("reject", "hard_cap", 0.0, scale, {"stake": stake, "cap": self.cfg.max_stake_usdt}, cur_state)
            est_risk = stake * (self.cfg.stoploss_pct + self.cfg.fee_rt)
            if est_risk > self.cfg.max_risk_usdt + 1e-9:
                return RiskDecision("reject", "risk_over_budget", 0.0, scale, {"risk": est_risk, "budget": self.cfg.max_risk_usdt}, cur_state)

        if min_stake and min_stake > 0 and stake < float(min_stake) - 1e-9:
            return RiskDecision(
                "reject",
                "below_min_stake",
                0.0,
                scale,
                {"stake": stake, "min_stake": float(min_stake), "vol_scale": scale},
                cur_state,
            )

        action = "halt_reset" if brake.action == "halt_reset" else "ok"
        return RiskDecision(action, brake.reason, stake, scale, {"metrics": metrics}, cur_state)

    @staticmethod
    def _cred_matches(reset_cred: dict[str, Any] | None, halt_id: str, require_reason: bool = False) -> bool:
        if not isinstance(reset_cred, dict):
            return False
        if str(reset_cred.get("halt_id") or "") != str(halt_id):
            return False
        if require_reset_reason_check := require_reason:
            _ = require_reset_reason_check
            return bool(str(reset_cred.get("reason") or "").strip())
        return True

    @staticmethod
    def _apply_reset_to_state(state: dict[str, Any], equity: float) -> dict[str, Any]:
        out = dict(state)
        out.update({
            "open_halt_id": None,
            "halt_reason": None,
            "halted_at": None,
            "high_water": float(equity),
            "day_open": float(equity),
            "month_open": float(equity),
        })
        return out

    @staticmethod
    def _new_halt_id(state: dict[str, Any], reason: str) -> str:
        existing = state.get("open_halt_id")
        if existing:
            return str(existing)
        return "h-" + reason[:6] + "-" + os.urandom(4).hex()
