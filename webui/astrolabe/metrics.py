"""交易聚合指标与 /api/status 聚合：只做计算与裁剪，不碰 HTTP。"""
import os
import threading

from datetime import datetime, timezone, timedelta

from . import config, paths
from . import mock as mock_data
from .loaders import dbq, engine_get, get_frozen_pairs, live_trades_count, parallel_map, rj, rjl

# /api/bundle 一次请求会从 5 个面板分别要同一批已平仓交易（summary/daily/equity/pairs/history）。
# 这里给请求期加一层记忆：同一 (days, mock) 只查一次库，各面板复用同一批行，输出逐字节不变。
_MEMO_LOCK = threading.Lock()
_MEMO_ROWS = {}
_MEMO_DEPTH = 0


def trades_memo_begin():
    """bundle 请求边界：开启本请求内的交易列表复用。"""
    global _MEMO_DEPTH
    with _MEMO_LOCK:
        _MEMO_DEPTH += 1
        if _MEMO_DEPTH == 1:
            _MEMO_ROWS.clear()


def trades_memo_end():
    """bundle 请求边界：结束后丢掉记忆，绝不跨请求复用（看板数据每分钟在变）。"""
    global _MEMO_DEPTH
    with _MEMO_LOCK:
        _MEMO_DEPTH = max(0, _MEMO_DEPTH - 1)
        if _MEMO_DEPTH == 0:
            _MEMO_ROWS.clear()


def get_trades(days=90, mock=False):
    """已平仓交易列表（mock 用内置数据集）；bundle 期间同一参数只查一次库。"""
    cut = (datetime.now(timezone.utc) - timedelta(days=days)).strftime("%Y-%m-%d")
    key = (days, bool(mock))
    with _MEMO_LOCK:
        if _MEMO_DEPTH and key in _MEMO_ROWS:
            return list(_MEMO_ROWS[key])
    if not mock:
        rows = dbq(
            "SELECT id, pair, open_date, close_date, open_rate, close_rate, "
            "close_profit, close_profit_abs, profit_abs, stake_amount, amount, "
            "fee_open, fee_close, exit_reason, is_short "
            "FROM trades WHERE is_open=0 AND close_date >= ? ORDER BY close_date DESC LIMIT 500",
            (cut,)
        )
    else:
        rows = mock_data.mock_trades(days)
    with _MEMO_LOCK:
        if _MEMO_DEPTH:
            _MEMO_ROWS[key] = rows
    return list(rows)

def _trade_pnl(t):
    p = t.get("close_profit_abs")
    if p is not None:
        try:
            return float(p)
        except (ValueError, TypeError):
            pass
    p2 = t.get("profit_abs")
    if p2 is not None:
        try:
            return float(p2)
        except (ValueError, TypeError):
            pass
    return 0.0

def get_daily_stats(days=90, mock=False):
    trades = get_trades(days=days, mock=mock)
    by_day = {}
    for t in trades:
        day = t["close_date"][:10]
        if day not in by_day:
            by_day[day] = {
                "day": day,
                "trades": 0,
                "wins": 0,
                "losses": 0,
                "pnl": 0.0,
                "volume": 0.0,
                "fees": 0.0
            }
        b = by_day[day]
        b["trades"] += 1
        pnl = _trade_pnl(t)
        if pnl > 0:
            b["wins"] += 1
        else:
            b["losses"] += 1
        b["pnl"] += pnl
        b["volume"] += t.get("stake_amount", 0.0) or 0.0
        b["fees"] += (t.get("fee_open", 0.0) or 0.0) + (t.get("fee_close", 0.0) or 0.0)

    rows = list(by_day.values())
    rows.sort(key=lambda x: x["day"])
    cum = 0.0
    for r in rows:
        cum += r["pnl"]
        r["cum_pnl"] = round(cum, 4)
        r["pnl"] = round(r["pnl"], 4)
        r["volume"] = round(r["volume"], 2)
        r["fees"] = round(r["fees"], 4)
        r["win_rate"] = round(r["wins"] / r["trades"] * 100, 1) if r["trades"] > 0 else 0.0
    return rows

def get_equity_curve(days=90, mock=False):
    trades = get_trades(days=days, mock=mock)
    trades_sorted = sorted(trades, key=lambda x: x["close_date"])
    cum = 0.0
    res = []
    for t in trades_sorted:
        pnl = _trade_pnl(t)
        cum += pnl
        res.append({
            "ts": t["close_date"],
            "cum": round(cum, 4),
            "pnl": round(pnl, 4),
            "pair": t.get("pair")
        })
    return res

def get_pair_stats(days=90, mock=False):
    trades = get_trades(days=days, mock=mock)
    by_pair = {}
    for t in trades:
        p = t.get("pair", "UNKNOWN")
        if p not in by_pair:
            by_pair[p] = {
                "pair": p,
                "trades": 0,
                "wins": 0,
                "pnl": 0.0,
                "volume": 0.0,
                "pcts": []
            }
        item = by_pair[p]
        item["trades"] += 1
        pnl = _trade_pnl(t)
        if pnl > 0:
            item["wins"] += 1
        item["pnl"] += pnl
        item["volume"] += t.get("stake_amount", 0.0) or 0.0
        item["pcts"].append((t.get("close_profit", 0.0) or 0.0) * 100)

    res = []
    for p, v in by_pair.items():
        n = v["trades"]
        pcts = v["pcts"]
        res.append({
            "pair": p,
            "trades": n,
            "wins": v["wins"],
            "win_rate": round(v["wins"] / n * 100, 1) if n > 0 else 0.0,
            "pnl": round(v["pnl"], 4),
            "volume": round(v["volume"], 2),
            "avg_pct": round(sum(pcts) / n, 2) if n > 0 else 0.0,
            "best_pct": round(max(pcts), 2) if pcts else 0.0,
            "worst_pct": round(min(pcts), 2) if pcts else 0.0
        })
    res.sort(key=lambda x: x["pnl"], reverse=True)
    return res

def get_summary(days=90, mock=False):
    open_trades_cnt = len(dbq("SELECT id FROM trades WHERE is_open=1")) if not mock else 1
    trades = get_trades(days=days, mock=mock)
    if not trades:
        return {
            "total": 0,
            "total_pnl": 0.0,
            "wins": 0,
            "win_rate": 0.0,
            "open": open_trades_cnt,
            "profit_factor": 0.0,
            "max_drawdown": 0.0,
            "total_volume": 0.0,
            "total_fees": 0.0,
            "expectancy": 0.0
        }

    total = len(trades)
    wins = sum(1 for t in trades if _trade_pnl(t) > 0)
    total_pnl = sum(_trade_pnl(t) for t in trades)
    gross_profit = sum(_trade_pnl(t) for t in trades if _trade_pnl(t) > 0)
    gross_loss = abs(sum(_trade_pnl(t) for t in trades if _trade_pnl(t) < 0))
    if gross_loss > 0:
        pf = round(gross_profit / gross_loss, 2)
    elif gross_profit > 0:
        pf = 99.9
    else:
        pf = 0.0
    total_volume = sum((t.get("stake_amount", 0.0) or 0.0) for t in trades)
    total_fees = sum(((t.get("fee_open", 0.0) or 0.0) + (t.get("fee_close", 0.0) or 0.0)) for t in trades)

    cum = 0.0
    peak = 0.0
    mdd = 0.0
    trades_sorted = sorted(trades, key=lambda x: x["close_date"])
    for t in trades_sorted:
        cum += _trade_pnl(t)
        if cum > peak:
            peak = cum
        dd = cum - peak
        if dd < mdd:
            mdd = dd

    return {
        "total": total,
        "total_pnl": round(total_pnl, 4),
        "wins": wins,
        "win_rate": round(wins / total * 100, 1) if total > 0 else 0.0,
        "profit_factor": pf,
        "max_drawdown": round(mdd, 4),
        "total_volume": round(total_volume, 2),
        "total_fees": round(total_fees, 4),
        "expectancy": round(total_pnl / total, 4) if total > 0 else 0.0,
        "open": open_trades_cnt
    }

def get_open_trades_data(mock=False):
    if not mock:
        db_trades = dbq("SELECT id, pair, open_date, open_rate, amount, stake_amount, stop_loss, initial_stop_loss FROM trades WHERE is_open=1 ORDER BY open_date DESC")
        live = engine_get()("/api/v1/status")
        return {
            "live": live if isinstance(live, list) else [],
            "db": db_trades,
            "error": live.get("error") if isinstance(live, dict) and "error" in live else None
        }
    else:
        # 仿真模式提供 1 笔真实持仓数据用于界面展示
        return {
            "live": [{
                "trade_id": 1055,
                "pair": "SOL/USDT",
                "open_date": (datetime.now(timezone.utc) - timedelta(hours=6, minutes=24)).strftime("%Y-%m-%d %H:%M:%S"),
                "open_rate": 214.20,
                "current_rate": 218.45,
                "amount": 1.867414,
                "stake_amount": 400.0,
                "profit_abs": 7.9365,
                "profit_pct": 1.98,
                "profit_ratio": 0.0198,
                "stop_loss": 207.77,
                "stop_loss_abs": 207.77,
                "stop_loss_pct": -3.0,
                "initial_stop_loss": 207.77,
                "initial_stop_loss_abs": 207.77,
                "is_short": False
            }],
            "db": [{
                "id": 1055,
                "pair": "SOL/USDT",
                "open_date": (datetime.now(timezone.utc) - timedelta(hours=6, minutes=24)).strftime("%Y-%m-%d %H:%M:%S"),
                "open_rate": 214.20,
                "amount": 1.867414,
                "stake_amount": 400.0,
                "stop_loss": 207.77,
                "initial_stop_loss": 207.77
            }]
        }

def _normalize_audit_dict(raw_audit, frozen_list):
    """把 live data_audit.json 与标准展示字段对齐（补齐 last_audit / gaps_count / max_lag_hours 等）。"""
    if not isinstance(raw_audit, dict) or not raw_audit:
        return {}
    audit = dict(raw_audit)
    pairs_dict = audit.get("pairs") if isinstance(audit.get("pairs"), dict) else {}
    fc = audit.get("finding_counts") if isinstance(audit.get("finding_counts"), dict) else {}
    audit.setdefault("pairs_audited", len(pairs_dict) or len(frozen_list))
    audit.setdefault("last_audit", audit.get("generated_at") or audit.get("as_of"))
    if "gaps_count" not in audit:
        audit["gaps_count"] = sum(int((v or {}).get("gaps") or 0) for v in pairs_dict.values()) if pairs_dict else 0
    if "anomalies_count" not in audit:
        audit["anomalies_count"] = int(fc.get("fail") or 0) + int(fc.get("warn") or 0)
    if "max_lag_hours" not in audit and pairs_dict:
        audit["max_lag_hours"] = round(max((float((v or {}).get("lag_hours") or 0.0) for v in pairs_dict.values()), default=0.0), 2)
    if "tradable_pairs" not in audit and pairs_dict:
        audit["tradable_pairs"] = sum(1 for v in pairs_dict.values() if (v or {}).get("tradable_at_stake"))
    return audit

def build_status_payload(is_mock, live_trades_cnt):
    """组装 /api/status 的完整负载（供 /api/status 与 /api/bundle 复用）。"""
    if is_mock:
        mock_closed_pnl = round(sum(_trade_pnl(t) for t in mock_data.MOCK_TRADES), 4)
        starting_balance = 10000.0
        used_bal = 400.0
        total_bal = round(starting_balance + mock_closed_pnl, 4)
        free_bal = round(total_bal - used_bal, 4)
        profit_ratio = round(mock_closed_pnl / starting_balance, 4)
        engine_cfg = {
            "state": "running",
            "strategy": "EmaBreakout",
            "dry_run": True,
            "startup_candle_count": 399,
            "timeframe": "4h",
            "max_open_trades": 4,
            "stake_amount": 400.0,
            "stake_currency": "USDT",
            "version": "2024.10",
            "system_name": "ASTROLABE"
        }
        balance = {
            "total": total_bal,
            "free": free_bal,
            "used": used_bal,
            "profit_all_coin": mock_closed_pnl,
            "profit_all_ratio": profit_ratio,
            "starting_balance": starting_balance
        }
        ping_res = {"status": "pong"}
        profit = {"profit_all_coin": mock_closed_pnl, "profit_all_ratio": profit_ratio}
    else:
        engine_cfg, ping_res, balance, profit = parallel_map(
            lambda ep: engine_get()(ep),
            ["/api/v1/show_config", "/api/v1/ping", "/api/v1/balance", "/api/v1/profit"],
            workers=4,
        )
        # Freqtrade 的余额按币种嵌套（currencies[]），前端需要顶层 total/free/used
        if isinstance(balance, dict) and "error" not in balance and "currencies" in balance:
            _cur = balance.get("currencies") or []
            _stake = engine_cfg.get("stake_currency") if isinstance(engine_cfg, dict) else None
            _row = next((c for c in _cur if c.get("currency") == _stake), None)
            if _row is None and len(_cur) == 1:
                _row = _cur[0]
            if isinstance(_row, dict):
                balance.setdefault("free", _row.get("free"))
                balance.setdefault("used", _row.get("used"))
                balance.setdefault("total", _row.get("balance"))

    p5          = rj(paths.P5_PATH)
    risk        = rj(paths.RISK_PATH)
    freeze      = rj(paths.FREEZE_PATH)
    digest      = rj(paths.DIGEST_PATH)
    audit       = rj(paths.AUDIT_PATH)
    p5_progress = rj(paths.P5_PROGRESS_PATH)
    host_snap   = rj(paths.HOST_SNAP_PATH)
    drift       = rj(paths.DRIFT_PATH)
    farm_gaps   = rj(paths.FARM_GAPS_PATH)
    proposals   = rjl(paths.PROPOSE_PATH, 10)
    sig_ledger  = rj(paths.SIGNAL_LEDGER_PATH)

    # 「缺失即缺失」：记录读不到的关键产物，前端据此显示 UNKNOWN，而不是伪造 PASS。
    # 依据 docs/audit/2026-11-24_架构审计四份证据.md 隐患 C：采集链断掉时看板曾经全绿。
    missing_inputs = [] if is_mock else [
        label for label, val in (
            ("p5_status.json", p5),
            ("digest_last.json", digest),
            ("data_audit.json", audit),
        ) if not val
    ]

    # 基础风控与运维报告在文件缺失时的保底回退与结构对齐
    frozen_list = get_frozen_pairs()
    if not freeze:
        freeze = {
            "system": "ASTROLABE",
            "version": "v4.6",
            "status": "FROZEN",
            "strategy": "EmaBreakout",
            "startup_candle_count": 399,
            "timeframe": "4h",
            "pairs": frozen_list,
            "stake_amount": 400.0 if is_mock else 4.0,
            "dry_run_wallet": 10000 if is_mock else 100,
            "max_open_trades": 4,
            "stoploss": -0.03,
            "fee": 0.0015,
            "sha256": "3d2ea999d88a33fc6ec06d974ab8dff1541134c674b7ae36119621f5ce5a7f80"
        }
    else:
        freeze.setdefault("system", "ASTROLABE")
        freeze.setdefault("strategy", "EmaBreakout")
        freeze.setdefault("status", "FROZEN")
        if not freeze.get("sha256") and freeze.get("strategy_sha256"):
            freeze["sha256"] = freeze.get("strategy_sha256")
        if is_mock:
            freeze["stake_amount"] = 400.0
            freeze["dry_run_wallet"] = 10000

    def _flt(v, default=0.0):
        try:
            return float(v) if v is not None else default
        except (TypeError, ValueError):
            return default

    if is_mock:
        exp_ratio = round(used_bal / max(total_bal, 1e-9), 4)
        risk = {
            "position_ratio": exp_ratio,
            "exposure_ratio": exp_ratio,
            "max_drawdown_limit": 0.10,
            "daily_loss_limit": 0.03,
            "monthly_loss_limit": 0.08,
            "current_drawdown": 0.0039,
            "open_trades_count": 1,
            "max_open_trades": 4,
            "loss_24h_ratio": 0.0021,
            "loss_month_ratio": 0.0,
            "single_stake_limit": 400.0,
            "total_exposure_limit": 1600.0,
            "current_equity": total_bal,
            "used_capital": used_bal,
        }
    else:
        stake_amt = _flt(freeze.get("stake_amount"), 4.0)
        max_open = int(_flt(freeze.get("max_open_trades") or (engine_cfg.get("max_open_trades") if isinstance(engine_cfg, dict) and "error" not in engine_cfg else 4), 4))
        open_rows = dbq("SELECT id, stake_amount FROM trades WHERE is_open=1")
        open_cnt = len(open_rows)
        bal_ok = isinstance(balance, dict) and "error" not in balance and balance.get("total") is not None
        start_eq = _flt(risk.get("starting_equity"), _flt(freeze.get("dry_run_wallet"), 100.0))
        cur_eq = _flt(balance.get("total"), start_eq) if bal_ok else start_eq
        used_cap = _flt(balance.get("used"), sum(_flt(r.get("stake_amount"), 0.0) for r in open_rows)) if bal_ok else sum(_flt(r.get("stake_amount"), 0.0) for r in open_rows)
        high_water = max(_flt(risk.get("high_water"), cur_eq), cur_eq)
        day_open = _flt(risk.get("day_open"), cur_eq)
        month_open = _flt(risk.get("month_open"), cur_eq)
        per_pos_cap = (used_cap / open_cnt) if open_cnt > 0 else 0.0
        risk.setdefault("open_trades_count", open_cnt)
        risk.setdefault("max_open_trades", max_open)
        risk.setdefault("single_stake_limit", stake_amt)
        risk.setdefault("total_exposure_limit", round(stake_amt * max_open, 4))
        risk.setdefault("max_drawdown_limit", 0.10)
        risk.setdefault("daily_loss_limit", 0.03)
        risk.setdefault("monthly_loss_limit", 0.08)
        risk.setdefault("current_equity", round(cur_eq, 4))
        risk.setdefault("used_capital", round(used_cap, 4))
        risk.setdefault("position_ratio", min(1.0, round(per_pos_cap / max(cur_eq, 1e-9), 6)))
        risk.setdefault("exposure_ratio", round(used_cap / max(cur_eq, 1e-9), 6))
        risk.setdefault("current_drawdown", round(max(0.0, (high_water - cur_eq) / high_water), 6) if high_water > 0 else 0.0)
        risk.setdefault("loss_24h_ratio", round(max(0.0, (day_open - cur_eq) / day_open), 6) if day_open > 0 else 0.0)
        risk.setdefault("loss_month_ratio", round(max(0.0, (month_open - cur_eq) / month_open), 6) if month_open > 0 else 0.0)

    if not p5:
        # 不伪造 PASS：缺产物时明确标注（UNKNOWN + stale + missing），前端显示为"未验证"。
        p5 = {
            "status": "PASS" if is_mock else "UNKNOWN",
            "stale": not is_mock,
            "missing": None if is_mock else "p5_status.json",
            "last_cycle": datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC") if is_mock else None,
            "verified_pairs": len(frozen_list) if is_mock else 0,
            "drift_detected": False if is_mock else None,
            "startup_candle_count": freeze.get("startup_candle_count", 399),
            "check_source": "okx_4h" if is_mock else "unavailable"
        }
    else:
        ppc = p5.get("per_pair_candidates") if isinstance(p5.get("per_pair_candidates"), dict) else {}
        p5.setdefault("verified_pairs", len(ppc) or len(frozen_list))
        p5.setdefault("last_cycle", p5.get("generated_at") or p5.get("as_of"))
        p5.setdefault("status", "PASS" if isinstance(p5.get("funnel"), dict) else "UNKNOWN")
        p5.setdefault("drift_detected", bool(drift.get("ph_alarms")) if isinstance(drift, dict) else False)
        p5.setdefault("startup_candle_count", freeze.get("startup_candle_count", 399))

    if not digest:
        digest = {
            "date": datetime.now(timezone.utc).strftime("%Y-%m-%d") if is_mock else None,
            "alerts_24h": 0 if is_mock else None,
            "status": "HEALTHY" if is_mock else "UNKNOWN",
            "stale": not is_mock,
            "missing": None if is_mock else "digest_last.json",
            "backup_jp_status": "SYNCHRONIZED" if is_mock else "UNKNOWN",
            "candle_freshness": "FRESH (< 10m)" if is_mock else "UNKNOWN"
        }
    if not audit:
        audit = {
            "status": "PASSED" if is_mock else "UNKNOWN",
            "stale": not is_mock,
            "missing": None if is_mock else "data_audit.json",
            "pairs_audited": len(frozen_list) if is_mock else 0,
            "gaps_count": 0 if is_mock else None,
            "anomalies_count": 0 if is_mock else None,
            "max_lag_hours": 0.0 if is_mock else None,
            "tradable_pairs": len(frozen_list) if is_mock else 0,
            "last_audit": datetime.now(timezone.utc).strftime("%Y-%m-%d 00:00:00 UTC") if is_mock else None
        }
    else:
        audit = _normalize_audit_dict(audit, frozen_list)
        audit.pop("pairs", None)
        audit.pop("findings", None)

    # 裁剪前端不直接消费的大块明细（per_pair / 25对重复列表），大幅减小 /api/status 载荷
    if isinstance(p5, dict) and "per_pair_candidates" in p5:
        p5 = {k: v for k, v in p5.items() if k != "per_pair_candidates"}
    if isinstance(sig_ledger, dict) and sig_ledger:
        sig_ledger = {
            k: sig_ledger.get(k)
            for k in ("generated_at", "timerange", "totals", "independent", "independent_global", "per_exit")
            if k in sig_ledger
        }
    if isinstance(farm_gaps, dict) and farm_gaps:
        cands = farm_gaps.get("candidates") or []
        farm_gaps = {
            "as_of": farm_gaps.get("as_of"),
            "context": farm_gaps.get("context") or {},
            "candidates_count": len(cands),
            "candidates": [
                {
                    "gap_id": c.get("gap_id"),
                    "rule": c.get("rule"),
                    "kind": c.get("kind"),
                    "priority": c.get("priority"),
                    "hypothesis": c.get("hypothesis"),
                    "requires_user": c.get("requires_user"),
                }
                for c in cands[:5] if isinstance(c, dict)
            ],
            "skipped_count": len(farm_gaps.get("skipped") or []),
            "skipped": [
                {"gap_id": s.get("gap_id"), "rule": s.get("rule"), "why": s.get("why")}
                for s in (farm_gaps.get("skipped") or [])[:3] if isinstance(s, dict)
            ],
        }

    if not p5_progress and is_mock:
        p5_progress = {
            "as_of": datetime.now(timezone.utc).isoformat(),
            "weeks_running": 4.2,
            "closed_trades": 48,
            "criteria": {
                "1_weeks_12": {"pass": False, "actual": 4.2, "target": 12},
                "2_trades_30": {"pass": True, "actual": 48, "target": 30},
                "3_ci_lower_ge_0": {"pass": True, "ci_lo": 0.0012},
                "4_halves_no_loss": {"pass": True},
                "5_baseline_compare": {"pass": True},
            },
            "all_pass": False,
            "pending": ["1_weeks_12"],
        }

    return {
        "mode": "mock" if is_mock else "live",
        "default_mode": config.DEFAULT_MODE,
        "live_trades_count": live_trades_cnt,
        "engine": engine_cfg,
        "ping": ping_res,
        "balance": balance,
        "profit": profit,
        "p5": p5,
        "risk": risk,
        "freeze": freeze,
        "digest": digest,
        "audit": audit,
        "missing_inputs": missing_inputs,
        "p5_progress": p5_progress,
        "host": host_snap,
        "drift": drift,
        "farm_gaps": farm_gaps,
        "proposals": proposals,
        "signal_ledger": sig_ledger,
        "ts": datetime.now(timezone.utc).isoformat()
    }
