#!/usr/bin/env python3
"""portfolio_alpha.py —— 多 Alpha 低相关组合评估与 Risk Parity 合成流水线（纯标准库）。

集成四层评估链路：
  1. 交易所实盘约束与同构风控回放（exchange_constraints.replay_trades_with_parity）
  2. 日度收益率对齐与两两相关性矩阵（correlation_matrix）
  3. 有界逆波动率 Risk Parity 权重求解（risk_parity_weights）
  4. 组合净值、分散化比率与 Bailey & López de Prado DSR 多重检验门禁（dsr.py）
"""
from __future__ import annotations

import argparse
import gzip
import json
import math
import os
import sys
from datetime import datetime, timezone
from typing import Any

_REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
_ENGINE_DIR = os.path.join(_REPO_ROOT, "deploy", "engine")
_OPS_DIR = os.path.join(_REPO_ROOT, "deploy", "ops")
_RESEARCH_DIR = os.path.dirname(os.path.abspath(__file__))
for _d in (_ENGINE_DIR, _OPS_DIR, _RESEARCH_DIR):
    if _d not in sys.path:
        sys.path.insert(0, _d)

import dsr  # noqa: E402
import exchange_constraints  # noqa: E402
import risk_engine  # noqa: E402


def load_trade_stream(path: str) -> list[dict[str, Any]]:
    """读取 JSONL 或 JSONL.GZ 格式的策略成交明细。"""
    opener = gzip.open if path.endswith(".gz") else open
    trades: list[dict[str, Any]] = []
    with opener(path, "rt", encoding="utf-8") as fh:
        for ln in fh:
            s = ln.strip()
            if not s:
                continue
            obj = json.loads(s)
            if isinstance(obj, dict):
                trades.append(obj)
    return trades


def _utc_day_key(raw_dt: Any) -> str:
    if isinstance(raw_dt, datetime):
        dt = risk_engine.ensure_utc(raw_dt) or datetime.now(timezone.utc)
        return dt.strftime("%Y-%m-%d")
    s = str(raw_dt or "").strip()
    if s.endswith("Z"):
        s = s[:-1] + "+00:00"
    dt = datetime.fromisoformat(s)
    dt = risk_engine.ensure_utc(dt) or datetime.now(timezone.utc)
    return dt.strftime("%Y-%m-%d")


def daily_return_series(trades: list[dict[str, Any]], starting_equity: float = 100.0) -> dict[str, float]:
    """按平仓 UTC 日期汇总为日收益率序列（单日多笔平仓累加后除以基准资金）。"""
    base = float(starting_equity) if starting_equity > 0 else 100.0
    out: dict[str, float] = {}
    for tr in trades:
        day = _utc_day_key(tr.get("close_date") or tr.get("open_date"))
        pnl_abs = tr.get("profit_abs")
        if pnl_abs is None:
            stake = float(tr.get("stake_amount") or 4.0)
            ratio = float(tr.get("profit_ratio") or 0.0)
            pnl_abs = stake * ratio
        out[day] = out.get(day, 0.0) + float(pnl_abs) / base
    return dict(sorted(out.items()))


def pearson_corr(xs: list[float], ys: list[float]) -> float | None:
    """纯标准库 Pearson 相关系数；长度 < 2 或零方差返回 None。"""
    n = min(len(xs), len(ys))
    if n < 2:
        return None
    mx = sum(xs[:n]) / n
    my = sum(ys[:n]) / n
    sxx = sum((xs[i] - mx) ** 2 for i in range(n))
    syy = sum((ys[i] - my) ** 2 for i in range(n))
    if sxx <= 1e-18 or syy <= 1e-18:
        return None
    sxy = sum((xs[i] - mx) * (ys[i] - my) for i in range(n))
    val = sxy / math.sqrt(sxx * syy)
    return round(max(-1.0, min(1.0, val)), 6)


def _aligned_vectors(series_by_name: dict[str, dict[str, float]]) -> tuple[list[str], dict[str, list[float]]]:
    days = sorted({d for s in series_by_name.values() for d in s})
    vecs = {name: [float(series.get(d, 0.0)) for d in days] for name, series in series_by_name.items()}
    return days, vecs


def correlation_matrix(series_by_name: dict[str, dict[str, float]]) -> tuple[dict[str, dict[str, float | None]], float | None]:
    """计算全策略并集日历下的两两相关系数矩阵与非对角平均相关性。"""
    names = sorted(series_by_name.keys())
    _days, vecs = _aligned_vectors(series_by_name)
    mat: dict[str, dict[str, float | None]] = {a: {} for a in names}
    off_diag: list[float] = []
    for i, a in enumerate(names):
        for j, b in enumerate(names):
            if i == j:
                mat[a][b] = 1.0 if len(_days) >= 2 else None
            elif j < i:
                mat[a][b] = mat[b][a]
            else:
                c = pearson_corr(vecs[a], vecs[b])
                mat[a][b] = c
                if c is not None:
                    off_diag.append(c)
    mean_corr = round(sum(off_diag) / len(off_diag), 6) if off_diag else None
    return mat, mean_corr


def risk_parity_weights(
    series_by_name: dict[str, dict[str, float]],
    min_weight: float = 0.10,
    max_weight: float = 0.70,
) -> dict[str, float]:
    """按对齐日收益的逆波动率求解有界 Risk Parity 权重（保证权重和精确为 1.0）。"""
    names = sorted(series_by_name.keys())
    if not names:
        return {}
    if len(names) == 1:
        return {names[0]: 1.0}

    lo = min(float(min_weight), 1.0 / len(names))
    hi = max(float(max_weight), 1.0 / len(names))
    _days, vecs = _aligned_vectors(series_by_name)

    inv_vol: dict[str, float] = {}
    for name in names:
        m = dsr.sample_moments(vecs[name])
        vol = max(float(m["std"]), 1e-6)
        inv_vol[name] = 1.0 / vol

    total_iv = sum(inv_vol.values()) or 1.0
    weights = {k: inv_vol[k] / total_iv for k in names}

    # 水位投影法确保严格满足 [lo, hi] 且总和为 1.0
    fixed: dict[str, float] = {}
    free = list(names)
    for _ in range(len(names) + 2):
        rem = 1.0 - sum(fixed.values())
        free_sum = sum(weights[k] for k in free) or float(len(free))
        changed = False
        next_free: list[str] = []
        for k in free:
            w = rem * (weights[k] / free_sum) if free_sum > 0 else rem / len(free)
            if w < lo - 1e-12:
                fixed[k] = lo
                changed = True
            elif w > hi + 1e-12:
                fixed[k] = hi
                changed = True
            else:
                weights[k] = w
                next_free.append(k)
        free = next_free
        if not changed or not free:
            break

    out = {k: fixed[k] if k in fixed else weights[k] for k in names}
    # 将浮点舍入微小误差分配给最高权重策略，保证严格归一化
    rounded = {k: round(v, 6) for k, v in out.items()}
    diff = round(1.0 - sum(rounded.values()), 6)
    if diff != 0.0:
        anchor = max(rounded, key=lambda k: rounded[k])
        rounded[anchor] = round(rounded[anchor] + diff, 6)
    return rounded


def evaluate_portfolio(
    streams_by_name: dict[str, list[dict[str, Any]]],
    risk_cfg: risk_engine.RiskConfig | None = None,
    starting_equity: float = 100.0,
    max_slots: int = 4,
    n_trials: int | None = None,
    exchange: str = "okx",
    apply_exchange_constraints: bool | None = None,
    apply_okx_constraints: bool = True,
    apply_risk_engine: bool = True,
    apply_tiered_slippage: bool = True,
) -> dict[str, Any]:
    """端到端评估多策略：单策略约束回放 -> 相关矩阵 -> Risk Parity -> 组合 DSR。"""
    if not streams_by_name:
        raise ValueError("streams_by_name 不能为空")

    use_constraints = apply_okx_constraints if apply_exchange_constraints is None else bool(apply_exchange_constraints)
    ex_name = str(exchange or "okx").strip().lower() or "okx"
    strategies_report: dict[str, Any] = {}
    daily_series: dict[str, dict[str, float]] = {}
    eff_trials = int(n_trials if n_trials is not None else len(streams_by_name))

    for name in sorted(streams_by_name.keys()):
        replay = exchange_constraints.replay_trades_with_parity(
            streams_by_name[name],
            risk_cfg=risk_cfg,
            starting_equity=starting_equity,
            max_slots=max_slots,
            exchange=ex_name,
            apply_exchange_constraints=use_constraints,
            apply_risk_engine=apply_risk_engine,
            apply_tiered_slippage=apply_tiered_slippage,
        )
        m_trade = replay["per_trade_moments"]
        dsr_prob, sr0 = dsr.deflated_sharpe_dsr(
            sr=float(m_trade["sr"]),
            n_obs=int(m_trade["n"]),
            n_trials=eff_trials,
            sr_std=0.05 if eff_trials > 1 else 0.0,
            skew=float(m_trade["skew"]),
            kurt=float(m_trade["kurt"]),
        )
        strategies_report[name] = {
            "n_input": replay["n_input"],
            "n_executed": replay["n_executed"],
            "dropped_by_reason": replay["dropped_by_reason"],
            "dropped_majors_min_notional": replay["dropped_majors_min_notional"],
            "gross_pnl_usdt": replay["gross_pnl_usdt"],
            "slippage_drag_usdt": replay["slippage_drag_usdt"],
            "net_pnl_usdt": replay["net_pnl_usdt"],
            "max_dd_pct": replay["max_dd_pct"],
            "per_trade_sharpe": round(float(m_trade["sr"]), 6),
            "dsr_prob": dsr_prob,
            "sr_0": sr0,
        }
        daily_series[name] = daily_return_series(replay["executed_trades"], starting_equity=starting_equity)

    corr_mat, mean_off_diag = correlation_matrix(daily_series)
    weights = risk_parity_weights(daily_series)
    all_days, aligned_vecs = _aligned_vectors(daily_series)

    # 组合日收益序列（加权平均单策略日度回报）
    port_daily: list[float] = []
    for idx in range(len(all_days)):
        port_daily.append(sum(weights[n] * aligned_vecs[n][idx] for n in sorted(streams_by_name.keys())))

    port_moments = dsr.sample_moments(port_daily)
    port_vol = float(port_moments["std"])
    weighted_vol = sum(
        weights[n] * float(dsr.sample_moments(aligned_vecs[n])["std"])
        for n in sorted(streams_by_name.keys())
    )
    div_ratio = round(weighted_vol / port_vol, 6) if port_vol > 1e-12 else 1.0
    ann_sharpe = round(float(port_moments["sr"]) * math.sqrt(365.0), 6) if port_vol > 1e-12 else 0.0

    # 组合权益回撤与 DSR（利用各策略对齐日 Sharpe 截面标准差作 SR_0 估计）
    cum_eq = 1.0
    peak_eq = 1.0
    max_dd = 0.0
    for r in port_daily:
        cum_eq *= (1.0 + r)
        peak_eq = max(peak_eq, cum_eq)
        max_dd = max(max_dd, (peak_eq - cum_eq) / peak_eq)

    daily_srs = [float(dsr.sample_moments(aligned_vecs[n])["sr"]) for n in sorted(streams_by_name.keys())]
    if len(daily_srs) > 1:
        mean_sr = sum(daily_srs) / len(daily_srs)
        cross_sr_std = math.sqrt(sum((s - mean_sr) ** 2 for s in daily_srs) / (len(daily_srs) - 1))
    else:
        cross_sr_std = 0.0

    port_dsr, port_sr0 = dsr.deflated_sharpe_dsr(
        sr=float(port_moments["sr"]),
        n_obs=int(port_moments["n"]),
        n_trials=eff_trials,
        sr_std=cross_sr_std,
        skew=float(port_moments["skew"]),
        kurt=float(port_moments["kurt"]),
    )

    return {
        "exchange": ex_name,
        "n_strategies": len(streams_by_name),
        "n_trials": eff_trials,
        "days": len(all_days),
        "constraints": {
            "apply_exchange_constraints": use_constraints,
            "apply_okx_constraints": use_constraints,
            "apply_risk_engine": apply_risk_engine,
            "apply_tiered_slippage": apply_tiered_slippage,
        },
        "strategies": strategies_report,
        "weights": weights,
        "correlation_matrix": corr_mat,
        "mean_off_diag_corr": mean_off_diag,
        "portfolio": {
            "total_return_pct": round((cum_eq - 1.0) * 100.0, 4),
            "max_dd_pct": round(max_dd * 100.0, 4),
            "daily_sharpe": round(float(port_moments["sr"]), 6),
            "annualized_sharpe": ann_sharpe,
            "diversification_ratio": div_ratio,
            "dsr_prob": port_dsr,
            "sr_0": port_sr0,
        },
    }


def _parse_stream_arg(raw: str) -> tuple[str, str]:
    if "=" not in raw:
        raise argparse.ArgumentTypeError("流参数必须为 NAME=PATH，收到：%r" % (raw,))
    name, path = raw.split("=", 1)
    name = name.strip()
    path = path.strip()
    if not name or not path:
        raise argparse.ArgumentTypeError("流名称与文件路径均不能为空：%r" % (raw,))
    return name, path


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="ASTROLABE 多 Alpha 低相关组合评估流水线")
    ap.add_argument("--stream", action="append", required=True, help="策略成交明细流 NAME=PATH（可多次指定）")
    ap.add_argument("--exchange", default="okx", help="交易所约束模型（okx / binance / bybit）")
    ap.add_argument("--starting-equity", type=float, default=100.0)
    ap.add_argument("--max-slots", type=int, default=4)
    ap.add_argument("--n-trials", type=int, default=None)
    ap.add_argument("--no-constraints", "--no-okx", dest="no_constraints", action="store_true")
    ap.add_argument("--no-risk", action="store_true")
    ap.add_argument("--no-slippage", action="store_true")
    ap.add_argument("--json", metavar="OUT_PATH", default="")
    args = ap.parse_args(argv)

    streams: dict[str, list[dict[str, Any]]] = {}
    for item in args.stream:
        name, path = _parse_stream_arg(item)
        streams[name] = load_trade_stream(path)

    report = evaluate_portfolio(
        streams_by_name=streams,
        starting_equity=args.starting_equity,
        max_slots=args.max_slots,
        n_trials=args.n_trials,
        exchange=args.exchange,
        apply_exchange_constraints=not args.no_constraints,
        apply_risk_engine=not args.no_risk,
        apply_tiered_slippage=not args.no_slippage,
    )
    txt = json.dumps(report, ensure_ascii=False, indent=2)
    if args.json:
        with open(args.json, "w", encoding="utf-8", newline="\n") as fh:
            fh.write(txt + "\n")
    print(txt)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
