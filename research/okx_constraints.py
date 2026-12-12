#!/usr/bin/env python3
"""okx_constraints.py —— OKX 动态 min_notional、分段滑点与同构风控历史回放器（纯标准库）。

解决两类常见的「回测乐观失真」：
  1. 实盘下当 vol_scale 缩仓（例如 4U -> 2U）时，主流大币容易撞上 OKX 最小名义额 /
     最小基础币数量约束而被拒单，回测如果不建模 min_notional 就看不见主流币信号丢失；
  2. Tier 1 主流币与 Tier 3 山寨币的真实双边滑点差异极大，统一用静态 20 bps 会高估高波山寨 Alpha。
"""
from __future__ import annotations

import math
import os
import sys
from datetime import datetime, timezone
from typing import Any

_REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
_ENGINE_DIR = os.path.join(_REPO_ROOT, "deploy", "engine")
_OPS_DIR = os.path.join(_REPO_ROOT, "deploy", "ops")
for _d in (_ENGINE_DIR, _OPS_DIR):
    if _d not in sys.path:
        sys.path.insert(0, _d)

import dsr  # noqa: E402
import risk_engine  # noqa: E402

# OKX 25 对冻结现货标的动态最小下单与流动性分级模型
OKX_PAIR_CONSTRAINTS: dict[str, dict[str, Any]] = {
    "BTC/USDT":   {"tier": 1, "min_notional_usdt": 5.0, "min_base_sz": 0.00005, "slippage_bps_per_side": 4.0},
    "ETH/USDT":   {"tier": 1, "min_notional_usdt": 3.0, "min_base_sz": 0.001,   "slippage_bps_per_side": 4.0},
    "BNB/USDT":   {"tier": 1, "min_notional_usdt": 3.5, "min_base_sz": 0.005,   "slippage_bps_per_side": 5.0},
    "SOL/USDT":   {"tier": 1, "min_notional_usdt": 2.5, "min_base_sz": 0.01,    "slippage_bps_per_side": 5.0},
    "XRP/USDT":   {"tier": 1, "min_notional_usdt": 2.2, "min_base_sz": 1.0,     "slippage_bps_per_side": 5.0},
    "DOGE/USDT":  {"tier": 1, "min_notional_usdt": 2.2, "min_base_sz": 10.0,    "slippage_bps_per_side": 5.0},
    "BCH/USDT":   {"tier": 2, "min_notional_usdt": 2.2, "min_base_sz": 0.005,   "slippage_bps_per_side": 7.0},
    "LINK/USDT":  {"tier": 2, "min_notional_usdt": 1.5, "min_base_sz": 0.1,     "slippage_bps_per_side": 8.0},
    "UNI/USDT":   {"tier": 2, "min_notional_usdt": 1.5, "min_base_sz": 0.1,     "slippage_bps_per_side": 8.0},
    "NEAR/USDT":  {"tier": 2, "min_notional_usdt": 1.5, "min_base_sz": 0.2,     "slippage_bps_per_side": 8.0},
    "ADA/USDT":   {"tier": 2, "min_notional_usdt": 1.5, "min_base_sz": 1.0,     "slippage_bps_per_side": 8.0},
    "ARB/USDT":   {"tier": 2, "min_notional_usdt": 1.5, "min_base_sz": 1.0,     "slippage_bps_per_side": 8.0},
    "TRX/USDT":   {"tier": 2, "min_notional_usdt": 1.5, "min_base_sz": 5.0,     "slippage_bps_per_side": 7.0},
    "SUI/USDT":   {"tier": 2, "min_notional_usdt": 1.5, "min_base_sz": 0.5,     "slippage_bps_per_side": 8.0},
    "OKB/USDT":   {"tier": 2, "min_notional_usdt": 2.5, "min_base_sz": 0.05,    "slippage_bps_per_side": 8.0},
    "FIL/USDT":   {"tier": 2, "min_notional_usdt": 1.5, "min_base_sz": 0.2,     "slippage_bps_per_side": 9.0},
    "ENA/USDT":   {"tier": 3, "min_notional_usdt": 1.2, "min_base_sz": 1.0,     "slippage_bps_per_side": 14.0},
    "GRAM/USDT":  {"tier": 3, "min_notional_usdt": 1.2, "min_base_sz": 100.0,   "slippage_bps_per_side": 18.0},
    "HYPE/USDT":  {"tier": 3, "min_notional_usdt": 1.5, "min_base_sz": 0.1,     "slippage_bps_per_side": 15.0},
    "ONDO/USDT":  {"tier": 3, "min_notional_usdt": 1.2, "min_base_sz": 1.0,     "slippage_bps_per_side": 14.0},
    "PEPE/USDT":  {"tier": 3, "min_notional_usdt": 1.2, "min_base_sz": 100000.0,"slippage_bps_per_side": 16.0},
    "STX/USDT":   {"tier": 3, "min_notional_usdt": 1.2, "min_base_sz": 0.5,     "slippage_bps_per_side": 14.0},
    "TRUMP/USDT": {"tier": 3, "min_notional_usdt": 1.5, "min_base_sz": 0.1,     "slippage_bps_per_side": 16.0},
    "WLD/USDT":   {"tier": 3, "min_notional_usdt": 1.2, "min_base_sz": 0.5,     "slippage_bps_per_side": 14.0},
    "ZEC/USDT":   {"tier": 3, "min_notional_usdt": 1.5, "min_base_sz": 0.02,    "slippage_bps_per_side": 15.0},
}

_DEFAULT_SPEC: dict[str, Any] = {
    "tier": 2,
    "min_notional_usdt": 1.5,
    "min_base_sz": 0.0,
    "slippage_bps_per_side": 8.0,
}


def pair_spec(pair: str) -> dict[str, Any]:
    """返回指定交易对的 OKX 流动性与下单约束字典。"""
    return dict(OKX_PAIR_CONSTRAINTS.get(str(pair), _DEFAULT_SPEC))


def effective_min_notional(pair: str, price: float | None = None) -> float:
    """计算交易对真实生效最小名义额：max(最小名义额, 最小基础数量 * 当前价)。"""
    spec = pair_spec(pair)
    floor_u = float(spec["min_notional_usdt"])
    min_sz = float(spec["min_base_sz"])
    if price is not None:
        try:
            pf = float(price)
            if math.isfinite(pf) and pf > 0:
                floor_u = max(floor_u, min_sz * pf)
        except (TypeError, ValueError):
            pass
    return round(floor_u, 6)


def estimate_roundtrip_cost(
    pair: str,
    notional_usdt: float,
    volatility: float | None = None,
    base_fee_rt: float = 0.0020,
) -> dict[str, float]:
    """估算真实双边执行成本（交易所双边手续费 + 分层滑点 + 波动冲击）。"""
    spec = pair_spec(pair)
    base_side_bps = float(spec["slippage_bps_per_side"])
    vol_impact_bps = 0.0
    if volatility is not None:
        try:
            vf = float(volatility)
            if math.isfinite(vf) and vf > 0.014686:
                vol_impact_bps = min(20.0, (vf / 0.014686 - 1.0) * 5.0)
        except (TypeError, ValueError):
            pass
    # 极小额挂单对盘口最小步长相对冲击更大
    micro_bps = 1.0 if float(notional_usdt) < 3.0 else 0.0
    slippage_side_bps = base_side_bps + vol_impact_bps + micro_bps
    slippage_rt = (2.0 * slippage_side_bps) / 10000.0
    total_cost_rt = float(base_fee_rt) + slippage_rt
    return {
        "tier": float(spec["tier"]),
        "fee_rt": round(float(base_fee_rt), 6),
        "slippage_bps_per_side": round(slippage_side_bps, 4),
        "slippage_rt": round(slippage_rt, 6),
        "total_cost_rt": round(total_cost_rt, 6),
    }


def _parse_dt(raw: Any) -> datetime:
    if isinstance(raw, datetime):
        return risk_engine.ensure_utc(raw) or datetime.now(timezone.utc)
    if isinstance(raw, (int, float)):
        return datetime.fromtimestamp(float(raw), timezone.utc)
    s = str(raw or "").strip()
    if s.endswith("Z"):
        s = s[:-1] + "+00:00"
    dt = datetime.fromisoformat(s)
    return risk_engine.ensure_utc(dt) or datetime.now(timezone.utc)


def replay_trades_with_parity(
    trades: list[dict[str, Any]],
    risk_cfg: risk_engine.RiskConfig | None = None,
    starting_equity: float = 100.0,
    max_slots: int = 4,
    apply_okx_constraints: bool = True,
    apply_risk_engine: bool = True,
    apply_tiered_slippage: bool = True,
    base_assumed_cost_rt: float = 0.0020,
) -> dict[str, Any]:
    """用实盘同构 RiskEngine + OKX 约束模型对候选交易流进行事件驱动回放。"""
    cfg = risk_cfg or risk_engine.RiskConfig.from_mapping(risk_engine.load_strategy_params())
    engine = risk_engine.RiskEngine(cfg)

    ordered: list[tuple[datetime, datetime, str, dict[str, Any]]] = []
    for t in trades:
        odt = _parse_dt(t["open_date"])
        cdt = _parse_dt(t["close_date"])
        ordered.append((odt, cdt, str(t.get("pair") or ""), dict(t)))
    ordered.sort(key=lambda item: (item[0], item[2]))

    equity = float(starting_equity)
    high_water = equity
    max_dd_abs = 0.0
    state: dict[str, Any] = {
        "starting_equity": equity,
        "high_water": equity,
    }
    open_positions: list[tuple[datetime, str, float]] = []
    day_counts: dict[str, int] = {}

    dropped_by_reason: dict[str, int] = {}
    dropped_majors_min_notional = 0
    executed_trades: list[dict[str, Any]] = []
    gross_pnl_usdt = 0.0
    net_pnl_usdt = 0.0
    slippage_drag_usdt = 0.0

    def _settle_until(cutoff: datetime) -> None:
        nonlocal equity, high_water, max_dd_abs, open_positions
        still_open: list[tuple[datetime, str, float]] = []
        closing: list[tuple[datetime, str, float]] = []
        for pos in open_positions:
            if pos[0] <= cutoff:
                closing.append(pos)
            else:
                still_open.append(pos)
        closing.sort(key=lambda p: p[0])
        for _cdt, _pair, pnl_abs in closing:
            equity += pnl_abs
            high_water = max(high_water, equity)
            max_dd_abs = max(max_dd_abs, high_water - equity)
        open_positions = still_open

    for odt, cdt, pair, raw_t in ordered:
        _settle_until(odt)
        if any(p_pair == pair for _, p_pair, _ in open_positions):
            dropped_by_reason["pair_already_open"] = dropped_by_reason.get("pair_already_open", 0) + 1
            continue
        if len(open_positions) >= int(max_slots):
            dropped_by_reason["slot_full"] = dropped_by_reason.get("slot_full", 0) + 1
            continue

        proposed = float(raw_t.get("stake_amount") or cfg.max_stake_usdt)
        sigma = raw_t.get("sigma", raw_t.get("g_vol"))
        open_rate = raw_t.get("open_rate", raw_t.get("rate"))
        ref_close = raw_t.get("ref_close")
        lag_h = raw_t.get("candle_lag_hours")
        move = raw_t.get("candle_move")

        min_req = effective_min_notional(pair, price=float(open_rate) if open_rate else None) if apply_okx_constraints else 0.0
        dkey = odt.strftime("%Y-%m-%d")
        day_entries = day_counts.get(dkey, 0)

        if apply_risk_engine:
            dec = engine.evaluate_entry(
                now_utc=odt,
                equity=equity,
                prev_state=state,
                day_entries=day_entries,
                proposed_stake=proposed,
                sigma=sigma,
                rate=float(open_rate) if open_rate is not None else None,
                ref_close=float(ref_close) if ref_close is not None else None,
                min_stake=min_req,
                max_stake=cfg.max_stake_usdt,
                candle_lag_hours=float(lag_h) if lag_h is not None else None,
                candle_move=float(move) if move is not None else None,
                check_live_guards=(ref_close is not None or lag_h is not None or move is not None),
            )
            state = dict(dec.state)
            if dec.action in ("halt", "reject"):
                reason = dec.reason or dec.action
                dropped_by_reason[reason] = dropped_by_reason.get(reason, 0) + 1
                if reason == "below_min_stake" and pair_spec(pair)["tier"] == 1:
                    dropped_majors_min_notional += 1
                continue
            exec_stake = float(dec.stake)
            scale = float(dec.scale)
        else:
            exec_stake, scale = risk_engine.vol_scale_stake_pure(
                sigma,
                proposed,
                vol_target=cfg.vol_target,
                scale_min=cfg.vol_scale_min,
                scale_max=cfg.vol_scale_max,
            )
            if apply_okx_constraints and min_req > 0 and exec_stake < min_req - 1e-9:
                dropped_by_reason["below_min_stake"] = dropped_by_reason.get("below_min_stake", 0) + 1
                if pair_spec(pair)["tier"] == 1:
                    dropped_majors_min_notional += 1
                continue

        if raw_t.get("profit_ratio") is not None:
            raw_ratio = float(raw_t["profit_ratio"])
        elif raw_t.get("profit_abs") is not None and proposed > 0:
            raw_ratio = float(raw_t["profit_abs"]) / proposed
        else:
            raw_ratio = 0.0

        cost_info = estimate_roundtrip_cost(
            pair,
            notional_usdt=exec_stake,
            volatility=float(sigma) if sigma is not None else None,
            base_fee_rt=base_assumed_cost_rt,
        )
        slip_rt = float(cost_info["slippage_rt"]) if apply_tiered_slippage else 0.0
        extra_drag = exec_stake * slip_rt
        gross_abs = exec_stake * raw_ratio
        net_ratio = raw_ratio - slip_rt
        net_abs = exec_stake * net_ratio

        gross_pnl_usdt += gross_abs
        net_pnl_usdt += net_abs
        slippage_drag_usdt += extra_drag
        day_counts[dkey] = day_entries + 1
        open_positions.append((cdt, pair, net_abs))

        rec = dict(raw_t)
        rec.update({
            "pair": pair,
            "open_date": odt.isoformat(),
            "close_date": cdt.isoformat(),
            "stake_amount": round(exec_stake, 6),
            "vol_scale": round(scale, 6),
            "min_notional_usdt": min_req,
            "gross_profit_abs": round(gross_abs, 6),
            "slippage_drag_abs": round(extra_drag, 6),
            "profit_ratio": round(net_ratio, 6),
            "profit_abs": round(net_abs, 6),
        })
        executed_trades.append(rec)

    if open_positions:
        _settle_until(max(p[0] for p in open_positions))

    moments = dsr.sample_moments([float(t["profit_ratio"]) for t in executed_trades])
    max_dd_pct = round((max_dd_abs / starting_equity) * 100.0, 4) if starting_equity > 0 else 0.0
    return {
        "n_input": len(ordered),
        "n_executed": len(executed_trades),
        "n_dropped": len(ordered) - len(executed_trades),
        "dropped_by_reason": dropped_by_reason,
        "dropped_majors_min_notional": dropped_majors_min_notional,
        "gross_pnl_usdt": round(gross_pnl_usdt, 4),
        "slippage_drag_usdt": round(slippage_drag_usdt, 4),
        "net_pnl_usdt": round(net_pnl_usdt, 4),
        "final_equity": round(equity, 4),
        "max_dd_abs": round(max_dd_abs, 4),
        "max_dd_pct": max_dd_pct,
        "per_trade_moments": moments,
        "executed_trades": executed_trades,
    }
