"""ASTROLABE 策略可复用 Mixin 与基础风控层。

将非信号职责抽离为三个正交组件：
  1. SignalLedgerMixin —— 实时决策台账留痕、运行模式与 PAUSED 标志检查
  2. RiskBrakeMixin    —— 数据护栏、波动率缩仓、含浮亏权益追踪、硬熔断与凭据复位
  3. BreadthGateMixin  —— 广度闸门阈值读取（mtime 缓存）与全市场信号广度计数

策略本体（如 EmaBreakout）只需继承 `(RiskBrakeMixin, SignalLedgerMixin, IStrategy)`
并保留冻结参数常量与 `populate_indicators / populate_entry_trend / populate_exit_trend`。
"""
from __future__ import annotations

import hashlib
import json
import logging
import math
import os
import sys
from datetime import datetime, timedelta, timezone

import numpy as np
from freqtrade.persistence import Trade
from freqtrade.strategy import IStrategy

logger = logging.getLogger(__name__)
_HERE = os.path.dirname(os.path.abspath(__file__))
if _HERE not in sys.path:
    sys.path.insert(0, _HERE)

import risk_engine  # noqa: E402

# 默认常量（策略模块可声明同名顶层常量供 change.py 读写并覆盖以下默认值）
DEFAULTS = {
    "PAUSE_FLAG": os.environ.get("PAUSE_FLAG", "/freqtrade/user_data/PAUSED"),
    "HALT_RESET_FLAG": os.environ.get("HALT_RESET_FLAG", "/freqtrade/user_data/HALT_RESET"),
    "RISK_STATE_PATH": os.environ.get("RISK_STATE_PATH", "/freqtrade/user_data/reports/risk_state.json"),
    "LEDGER_PATH": os.environ.get("DECISION_LEDGER", "/freqtrade/user_data/reports/decisions.jsonl"),
    "FT_INSTANCE": os.environ.get("FT_INSTANCE", "dry"),
    "MAX_STAKE_USDT": 4.00,
    "MAX_RISK_USDT": 0.14,
    "STOPLOSS_PCT": 0.03,
    "MIN_SIGNAL_BREADTH": 3,
    "FEE_RT": 0.0020,
    "MAX_ENTRY_DEVIATION": 0.002,
    "MAX_STALE_HOURS": 12.0,
    "MAX_CANDLE_MOVE": 0.25,
    "VOL_LOOKBACK": 30,
    "VOL_TARGET": 0.014686,
    "VOL_SCALE_MIN": 0.5,
    "VOL_SCALE_MAX": 1.0,
    "MAX_DAILY_ENTRIES": 4,
    "MONTHLY_LOSS_HALT": 3.50,
    "PEAK_DD_HALT_RATIO": 0.25,
    "PEAK_DD_HALT_FLOOR": 6.00,
    "NO_STAKE_CAP": False,
    "BACKTEST_RISK_PARITY": os.environ.get("FT_BACKTEST_RISK_PARITY", "0") == "1",
}

GATE_FILE = "/srv/ft-dryrun/breadth_gate.json"


def _aware(dt):
    """统一成 UTC aware；freqtrade 库里可能混有 naive 时间。"""
    return risk_engine.ensure_utc(dt)


def _now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def vol_scale_stake(
    sigma,
    proposed_stake,
    vol_target=DEFAULTS["VOL_TARGET"],
    scale_min=DEFAULTS["VOL_SCALE_MIN"],
    scale_max=DEFAULTS["VOL_SCALE_MAX"],
):
    """PREREG-VOL 定仓公式（委托至纯标准库 risk_engine，便于实盘与离线同构）。"""
    return risk_engine.vol_scale_stake_pure(
        sigma,
        proposed_stake,
        vol_target=vol_target,
        scale_min=scale_min,
        scale_max=scale_max,
    )


def write_ledger_record(ledger_path: str, ft_instance: str, stage: str, pair: str, reason: str, **fields) -> None:
    """写一行 JSONL 决策台账；任何异常仅记录告警，绝不影响交易路径。"""
    try:
        rec = {
            "ts": _now_iso(),
            "instance": ft_instance,
            "stage": stage,
            "pair": pair,
            "reason": reason,
        }
        for k, v in fields.items():
            if v is None:
                continue
            rec[k] = round(float(v), 6) if isinstance(v, (int, float)) and not isinstance(v, bool) else v
        d = os.path.dirname(ledger_path)
        if d:
            os.makedirs(d, exist_ok=True)
        with open(ledger_path, "a", encoding="utf-8") as f:
            f.write(json.dumps(rec, ensure_ascii=False) + "\n")
    except Exception:
        logger.exception("决策台账写入失败（忽略，不影响交易）")


class _CfgLookupMixin:
    """按实例 -> 模块全局 -> strategy_params.json -> 类属性 -> DEFAULTS 解析配置常量。"""

    def _cfg(self, name: str):
        if name in getattr(self, "__dict__", {}):
            return self.__dict__[name]
        for cls in type(self).__mro__:
            ns = cls.__dict__.get("_MODULE_GLOBALS")
            if isinstance(ns, dict) and name in ns:
                return ns[name]
            mod = sys.modules.get(cls.__module__)
            if mod is not None and hasattr(mod, name):
                return getattr(mod, name)
        for cls in type(self).__mro__:
            ns = cls.__dict__.get("_MODULE_GLOBALS")
            sp = ns.get("_STRATEGY_PARAMS") if isinstance(ns, dict) else None
            if isinstance(sp, dict) and name in sp:
                return sp[name]
        for cls in type(self).__mro__:
            if name in cls.__dict__:
                val = cls.__dict__[name]
                if not callable(val):
                    return val
        return DEFAULTS[name]


class SignalLedgerMixin(_CfgLookupMixin):
    """决策台账、PAUSED 标志与实时模式判别 Mixin。"""

    def _runmode(self) -> str:
        try:
            return str(getattr(getattr(self.dp, "runmode", None), "value", "") or "unknown")
        except Exception:
            return "unknown"

    def _live_mode(self) -> bool:
        return self._runmode() in ("live", "dry_run")

    def _risk_guards_active(self) -> bool:
        """实盘/dry-run 必开；回测模式下可通过 FT_BACKTEST_RISK_PARITY=1 显式启用同构风控。"""
        return self._live_mode() or bool(self._cfg("BACKTEST_RISK_PARITY"))

    def _paused(self) -> bool:
        try:
            return os.path.exists(self._cfg("PAUSE_FLAG"))
        except Exception:
            return True

    def _log(self, stage: str, pair: str, reason: str, **fields) -> None:
        """只有实时决策才进台账；回测/超参数扫描批量跑时不污染线上记录。"""
        try:
            if self._live_mode():
                write_ledger_record(
                    self._cfg("LEDGER_PATH"),
                    self._cfg("FT_INSTANCE"),
                    stage,
                    pair,
                    reason,
                    mode=self._runmode(),
                    **fields,
                )
        except Exception:
            logger.exception("台账包装异常（忽略）")


class BreadthGateMixin:
    """PREREG-CONC 广度闸门辅助 Mixin：mtime 缓存读阈值 + fail-open 广度计数。"""

    _need_cache = (None, None)

    @classmethod
    def read_breadth_need(cls, default_need: int = 3, gate_file: str = GATE_FILE) -> int:
        try:
            env = os.environ.get("FT_MIN_SIGNAL_BREADTH")
            if env:
                return int(float(env))
        except Exception:
            pass
        try:
            mtime = os.path.getmtime(gate_file)
            if cls._need_cache[0] != mtime:
                with open(gate_file, encoding="utf-8") as fh:
                    v = int(float((json.load(fh) or {}).get("min_breadth", 0)))
                cls._need_cache = (mtime, max(int(default_need), v) if v > 0 else int(default_need))
            if cls._need_cache[1] is not None:
                return max(int(default_need), int(cls._need_cache[1]))
        except Exception:
            pass
        return int(default_need)

    @staticmethod
    def count_signal_breadth(dp, timeframe: str):
        """当前同一最新K线同时存在入场信号的标的数（排除 NaN）；异常时返回 None。"""
        try:
            if not dp:
                return None
            wl = dp.current_whitelist() or []
            samples = []
            for pair in wl:
                try:
                    df, _ = dp.get_analyzed_dataframe(pair, timeframe)
                except Exception:
                    continue
                if df is None or len(df) == 0 or "enter_long" not in df.columns:
                    continue
                sig_raw = df["enter_long"].iloc[-1]
                bar_ts = df["date"].iloc[-1] if "date" in df.columns else None
                samples.append((bar_ts, sig_raw))
            if not samples:
                return 0
            valid_bars = [b for b, _ in samples if b is not None]
            latest_bar = max(valid_bars) if valid_bars else None
            n = 0
            for bar_ts, sig_raw in samples:
                if latest_bar is not None and bar_ts != latest_bar:
                    continue
                if sig_raw is None or isinstance(sig_raw, bool):
                    sig_val = 1.0 if sig_raw is True else 0.0
                else:
                    try:
                        sig_val = float(sig_raw)
                    except (TypeError, ValueError):
                        continue
                if math.isfinite(sig_val) and sig_val == 1.0:
                    n += 1
            return n
        except Exception:
            logger.exception("信号广度计算失败，本次放行（fail-open）")
            return None


class RiskBrakeMixin(_CfgLookupMixin):
    """三层风控刹车（硬熔断+日入场上限）、数据护栏、波动率缩仓与 7 天强平 Mixin（fail-closed）。"""

    def _candle_info(self, pair: str, current_time):
        """返回 (落后小时, 单根波动, 最新已收盘价, 最新K线时间)；取不到返回 None。"""
        try:
            df = self.dp.get_pair_dataframe(pair, self.timeframe)
            if df is None or len(df) < 3:
                return None
            last_date = df["date"].iloc[-1]
            lag = None
            ct = _aware(current_time)
            if ct is not None:
                ld = _aware(last_date.to_pydatetime() if hasattr(last_date, "to_pydatetime") else last_date)
                if ld is None:
                    return None
                lag = (ct - ld).total_seconds() / 3600.0
                if not math.isfinite(lag):
                    return None
            c_last = float(df["close"].iloc[-1])
            c_prev = float(df["close"].iloc[-2])
            if not (math.isfinite(c_last) and math.isfinite(c_prev)) or c_last <= 0 or c_prev <= 0:
                return None
            move = abs(c_last / c_prev - 1.0)
            if not math.isfinite(move):
                return None
            return lag, move, c_last, str(last_date)
        except Exception:
            logger.exception("%s 数据护栏取K线失败", pair)
            return None

    def _data_sanity(self, pair: str, current_time):
        """数据护栏：实时模式或启用回测同构时，数据缺失/陈旧/异常波幅一律 fail-closed 拒绝入场。"""
        try:
            if not self._risk_guards_active():
                return True, None
            info = self._candle_info(pair, current_time)
            if info is None:
                self._log("sanity", pair, "data_unavailable")
                logger.warning("%s 数据护栏取不到有效K线，拒绝入场（fail-closed）", pair)
                return False, "data_unavailable"
            lag, move, _ref, last_date = info
            max_stale = self._cfg("MAX_STALE_HOURS")
            max_move = self._cfg("MAX_CANDLE_MOVE")
            if not math.isfinite(move) or (lag is not None and not math.isfinite(lag)):
                self._log("sanity", pair, "invalid_candle_metrics", candle=last_date)
                return False, "invalid_candle_metrics"
            if current_time is not None and lag is None:
                self._log("sanity", pair, "candle_lag_unavailable", candle=last_date)
                return False, "candle_lag_unavailable"
            if lag is not None and lag > max_stale:
                self._log("sanity", pair, "stale_data", lag_hours=lag, candle=last_date)
                logger.warning("%s 最新K线落后 %.1f 小时（阈值 %.0f），拒绝入场", pair, lag, max_stale)
                return False, "stale_data"
            if move > max_move:
                self._log("sanity", pair, "suspect_move", move=move, candle=last_date)
                logger.warning("%s 单根波动 %.1f%% 超阈值 %.0f%%，拒绝入场", pair, move * 100, max_move * 100)
                return False, "suspect_move"
            return True, None
        except Exception:
            logger.exception("%s 数据护栏异常，拒绝入场（fail-closed）", pair)
            self._log("sanity", pair, "sanity_exception")
            return False, "sanity_exception"

    def _entry_deviation_ok(self, pair: str, rate) -> bool:
        """成交价相对触发信号那根最新已收盘 K 线（iloc[-1]）收盘价偏离 ≤0.2%；异常 fail-closed。"""
        try:
            if not self._risk_guards_active():
                return True
            df = self.dp.get_pair_dataframe(pair, self.timeframe)
            if df is None or len(df) < 1:
                self._log("confirm", pair, "deviation_data_unavailable")
                logger.warning("%s 偏离检查取不到K线，拒绝入场（fail-closed）", pair)
                return False
            ref = float(df["close"].iloc[-1])
            rate_f = float(rate)
            if not (math.isfinite(ref) and math.isfinite(rate_f)) or ref <= 0 or rate_f <= 0:
                self._log("confirm", pair, "deviation_invalid_ref", ref_close=ref, rate=rate)
                logger.warning("%s 信号参考/成交价无效 (ref=%r, rate=%r)，拒绝入场", pair, ref, rate)
                return False
            dev = abs(rate_f / ref - 1.0)
            if not math.isfinite(dev):
                return False
            max_dev = self._cfg("MAX_ENTRY_DEVIATION")
            if dev > max_dev:
                self._log("confirm", pair, "entry_deviation", deviation_pct=dev * 100, ref_close=ref, rate=rate)
                logger.warning("%s 入场偏离 %.4f%% > %.2f%%，拒绝（信号收盘 %.8f，现价 %.8f）",
                               pair, dev * 100, max_dev * 100, ref, rate)
                return False
            return True
        except Exception:
            logger.exception("%s 偏离检查异常，拒绝入场（fail-closed）", pair)
            self._log("confirm", pair, "deviation_exception")
            return False

    def _trades(self):
        return Trade.get_trades_proxy() or []

    def _risk_state(self, current_time):
        """返回风控状态字典；任何异常都向外抛，让调用方 fail-closed。"""
        now = _aware(current_time) or datetime.now(timezone.utc)
        day_start = now.replace(hour=0, minute=0, second=0, microsecond=0)
        month_start = day_start.replace(day=1)
        trades = self._trades()

        closed = []
        opened_today = []
        for t in trades:
            od = _aware(getattr(t, "open_date_utc", None))
            cd = _aware(getattr(t, "close_date_utc", None))
            if od is not None and od >= day_start:
                opened_today.append(t)
            if not getattr(t, "is_open", False):
                if cd is None:
                    raise ValueError(f"已平仓交易 {getattr(t, 'id', '?')} 缺少平仓时间，无法校验回撤")
                pnl = getattr(t, "close_profit_abs", None)
                if pnl is None:
                    pnl = getattr(t, "realized_profit", None)
                if pnl is None or isinstance(pnl, bool):
                    raise ValueError(f"交易 {getattr(t, 'id', '?')} 缺少盈亏字段，无法计算回撤")
                pnl_f = float(pnl)
                if not math.isfinite(pnl_f):
                    raise ValueError(f"交易 {getattr(t, 'id', '?')} 盈亏非有限数: {pnl!r}")
                closed.append((cd, pnl_f))
        closed.sort(key=lambda x: x[0])

        cum = 0.0
        peak = 0.0
        for _cd, pnl in closed:
            cum += pnl
            peak = max(peak, cum)
        drawdown = peak - cum

        day_pnl = sum(p for cd, p in closed if cd >= day_start)
        month_pnl = sum(p for cd, p in closed if cd >= month_start)

        res = {
            "cum_pnl": cum,
            "peak": peak,
            "last_close": closed[-1][0] if closed else None,
            "drawdown": drawdown,
            "day_pnl": day_pnl,
            "month_pnl": month_pnl,
            "day_entries": len(opened_today),
            "closed_count": len(closed),
        }
        view = self._equity_view(now, trades)
        if view is not None:
            res.update(view)
            res["equity_based"] = True
        else:
            res["equity_based"] = False
        return res

    def _risk_engine(self) -> risk_engine.RiskEngine:
        """基于当前解析后的冻结配置构建纯标准库 RiskEngine 实例。"""
        cfg = risk_engine.RiskConfig(
            max_stake_usdt=float(self._cfg("MAX_STAKE_USDT")),
            max_risk_usdt=float(self._cfg("MAX_RISK_USDT")),
            stoploss_pct=float(self._cfg("STOPLOSS_PCT")),
            fee_rt=float(self._cfg("FEE_RT")),
            max_entry_deviation=float(self._cfg("MAX_ENTRY_DEVIATION")),
            max_stale_hours=float(self._cfg("MAX_STALE_HOURS")),
            max_candle_move=float(self._cfg("MAX_CANDLE_MOVE")),
            vol_target=float(self._cfg("VOL_TARGET")),
            vol_scale_min=float(self._cfg("VOL_SCALE_MIN")),
            vol_scale_max=float(self._cfg("VOL_SCALE_MAX")),
            vol_lookback=int(self._cfg("VOL_LOOKBACK")),
            max_daily_entries=int(self._cfg("MAX_DAILY_ENTRIES")),
            monthly_loss_halt=float(self._cfg("MONTHLY_LOSS_HALT")),
            peak_dd_halt_floor=float(self._cfg("PEAK_DD_HALT_FLOOR")),
            peak_dd_halt_ratio=float(self._cfg("PEAK_DD_HALT_RATIO")),
            no_stake_cap=bool(self._cfg("NO_STAKE_CAP")),
        )
        return risk_engine.RiskEngine(cfg)

    def _halt_threshold(self, peak):
        """熔断线：委托 RiskEngine 计算，相对峰值 25% 与绝对下限 6.00U 取更严者。"""
        return self._risk_engine().halt_threshold(peak)

    def _load_risk_state(self):
        try:
            with open(self._cfg("RISK_STATE_PATH"), "r", encoding="utf-8") as f:
                return json.load(f)
        except FileNotFoundError:
            return {}

    def _save_risk_state(self, st):
        path = self._cfg("RISK_STATE_PATH")
        tmp = path + ".tmp"
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(st, f)
        os.replace(tmp, path)

    def _live_mark_price(self, pair):
        """优先读取实时盘口价以消除 4H 收盘价盲区；无 ticker 时回退最新 4H 收盘价。"""
        ticker_fn = getattr(self.dp, "ticker", None)
        if callable(ticker_fn):
            try:
                tk = ticker_fn(pair) or {}
                for k in ("last", "close", "bid"):
                    v = tk.get(k)
                    if v is not None and math.isfinite(float(v)) and float(v) > 0:
                        return float(v)
            except Exception:
                pass
        df = self.dp.get_pair_dataframe(pair=pair, timeframe=self.timeframe)
        if df is None or len(df) == 0:
            raise ValueError("缺 %s 最新价，无法计算含浮亏权益" % (pair or "?"))
        return float(df["close"].iloc[-1])

    def _open_unrealized(self, trades):
        total = 0.0
        for t in trades:
            if not getattr(t, "is_open", False):
                continue
            rate = self._live_mark_price(getattr(t, "pair", None))
            total += float(t.calc_profit(rate=rate))
        return total

    def _equity_view(self, current_time, trades):
        """含浮亏权益（live/dry_run 或显式开启回测同构且 wallets 可用时启用；保留 open_halt_id）。"""
        if not self._risk_guards_active():
            return None
        wallets = getattr(self, "wallets", None)
        if wallets is None:
            return None
        base = float(wallets.get_total_stake_amount())
        unreal = self._open_unrealized(trades)
        equity = base + unreal
        st = self._load_risk_state()
        cfg = getattr(self, "config", None) or {}
        default_start = cfg.get("dry_run_wallet")
        now = _aware(current_time) or datetime.now(timezone.utc)
        next_state, metrics = self._risk_engine().update_equity_state(
            now,
            equity,
            prev_state=st,
            starting_equity_default=float(default_start) if default_start is not None else equity,
        )
        # 仅在关键风控基准发生变化时原子写盘；next_state 已严格保留 open_halt_id 等关联键
        dirty = (
            any(st.get(k) != next_state.get(k) for k in ("starting_equity", "high_water", "day", "day_open", "month", "month_open"))
            or not os.path.isfile(self._cfg("RISK_STATE_PATH"))
        )
        if dirty:
            self._save_risk_state(next_state)
        metrics["unrealized"] = unreal
        return metrics

    def _halt_events_path(self):
        return os.path.join(os.path.dirname(self._cfg("RISK_STATE_PATH")), "halt_events.jsonl")

    def _append_event(self, rec):
        p = self._halt_events_path()
        os.makedirs(os.path.dirname(p), exist_ok=True)
        with open(p, "a", encoding="utf-8") as f:
            f.write(json.dumps(rec, ensure_ascii=False) + "\n")

    def _file_hashes(self):
        """计算当前激活策略文件、基类策略与配置哈希，避免子类改写失明。"""
        cls_name = type(self).__name__
        targets = [
            ("active_strategy_sha256", os.path.join(_HERE, f"{cls_name}.py")),
            ("strategy_sha256", os.path.join(_HERE, "EmaBreakout.py")),
            ("mixins_sha256", os.path.join(_HERE, "strategy_mixins.py")),
            ("risk_engine_sha256", os.path.join(_HERE, "risk_engine.py")),
            ("strategy_params_sha256", risk_engine.resolve_params_path(base_dir=_HERE)),
            ("config_sha256", "/freqtrade/user_data/config.json"),
        ]
        out = {}
        for key, path in targets:
            try:
                with open(path, "rb") as fh:
                    out[key] = hashlib.sha256(fh.read()).hexdigest()
            except OSError:
                out[key] = None
        return out

    def _ensure_halt_event(self, st, reason, threshold):
        state = self._load_risk_state()
        hid = state.get("open_halt_id")
        if hid:
            return hid
        hid = "h" + os.urandom(6).hex()
        now = datetime.now(timezone.utc).isoformat()
        rec = {
            "event": "halt",
            "halt_id": hid,
            "ts": now,
            "reason": reason,
            "threshold": round(float(threshold), 4),
            "equity": round(float(st.get("equity", 0.0)), 4),
            "peak": round(float(st.get("peak", 0.0)), 4),
            "drawdown": round(float(st.get("drawdown", 0.0)), 4),
        }
        rec.update(self._file_hashes())
        self._append_event(rec)
        state.update({"open_halt_id": hid, "halt_reason": reason, "halted_at": now})
        self._save_risk_state(state)
        return hid

    def _read_reset_credential(self):
        try:
            with open(self._cfg("HALT_RESET_FLAG"), "r", encoding="utf-8") as fh:
                raw = fh.read().strip()
        except OSError:
            return None
        if not raw:
            return None
        try:
            d = json.loads(raw)
            if isinstance(d, dict):
                return d
        except Exception:
            pass
        d = {}
        for ln in raw.splitlines():
            if "=" in ln:
                k, v = ln.split("=", 1)
                d[k.strip()] = v.strip()
        return d or None

    def _consume_reset_flag(self):
        flag_path = self._cfg("HALT_RESET_FLAG")
        try:
            os.unlink(flag_path)
        except OSError:
            pass

    def _try_reset(self, st):
        cred = self._read_reset_credential()
        if not cred:
            return False
        hid = str(cred.get("halt_id") or "")
        state = self._load_risk_state()
        if not hid or hid != state.get("open_halt_id"):
            return False
        eq = float(st.get("equity", 0.0))
        peak_before = float(st.get("peak", 0.0))
        now = datetime.now(timezone.utc).isoformat()
        self._append_event({
            "event": "reset",
            "halt_id": hid,
            "ts": now,
            "operator": str(cred.get("operator", "")),
            "reason": str(cred.get("reason", "")),
            "equity": round(eq, 4),
            "peak_before": round(peak_before, 4),
            "high_water_after": round(eq, 4),
            "counters": {
                "high_water": "reset_to_equity",
                "day": "cleared",
                "month": "cleared",
                "inception_cum_pnl": "kept",
            },
        })
        state.update({
            "open_halt_id": None,
            "halt_reason": None,
            "halted_at": None,
            "high_water": eq,
            "day_open": eq,
            "month_open": eq,
        })
        self._save_risk_state(state)
        self._consume_reset_flag()
        self._log("halt_reset", None, "halt_id=%s" % hid)
        return True

    def _brake_decision(self, st):
        # 优先守住已持久化的硬熔断状态，判决规则统一委托 RiskEngine（实盘/回测同构）
        persisted = {}
        try:
            persisted = self._load_risk_state() or {}
        except Exception:
            persisted = {}
        try:
            cred = self._read_reset_credential()
        except Exception:
            cred = None

        eng = self._risk_engine()
        dec = eng.evaluate_brake(st, persisted, day_entries=0, reset_cred=cred, require_reset_reason=False)
        if dec.action == "ok":
            return "ok", None, None

        detail_val = float(dec.detail.get("value", 0.0))
        if dec.action == "halt_reset":
            try:
                if not persisted.get("open_halt_id"):
                    self._ensure_halt_event(st, "monthly_loss_halt" if "monthly" in str(dec.reason) else "peak_drawdown_halt", dec.detail.get("threshold", 0.0))
                if self._try_reset(st):
                    return "halt_reset", dec.reason, detail_val
            except Exception as exc:  # noqa: BLE001
                logger.warning("持久熔断复位执行异常，保持 halt: %s", exc)
            return "halt", str(dec.reason or "peak_drawdown_halt").replace("_reset", ""), detail_val

        # dec.action == "halt"
        if not persisted.get("open_halt_id"):
            try:
                self._ensure_halt_event(st, dec.reason, dec.detail.get("threshold", 0.0))
                if self._try_reset(st):
                    return "halt_reset", str(dec.reason) + "_reset", detail_val
            except Exception as exc:  # noqa: BLE001
                logger.warning("熔断事件记录失败，按 halt 处理: %s", exc)
        else:
            # 再核验一次凭据以防 _ensure_halt_event 外部异常场景
            try:
                if self._try_reset(st):
                    reset_r = str(dec.reason) + "_reset" if str(dec.reason).endswith("_halt") else "peak_drawdown_halt_reset"
                    return "halt_reset", reset_r, detail_val
            except Exception as exc:  # noqa: BLE001
                logger.warning("持久熔断复位校验异常，保持 halt: %s", exc)
        return "halt", dec.reason, detail_val

    def bot_loop_start(self, **kwargs):
        try:
            self._risk_state(datetime.now(timezone.utc))
        except Exception as exc:  # noqa: BLE001
            logger.warning("risk_state 预写失败（不影响交易）: %s", exc)

    def _vol_scaled_stake(self, pair, proposed_stake):
        try:
            df, _ = self.dp.get_analyzed_dataframe(pair, self.timeframe)
            if df is None or "g_vol" not in df.columns or len(df) < 2:
                return proposed_stake, 1.0, None
            sigma = df["g_vol"].iloc[-1]
            if not np.isfinite(sigma):
                return proposed_stake, 1.0, None
            stake, scale = vol_scale_stake(
                sigma,
                proposed_stake,
                vol_target=self._cfg("VOL_TARGET"),
                scale_min=self._cfg("VOL_SCALE_MIN"),
                scale_max=self._cfg("VOL_SCALE_MAX"),
            )
            return stake, scale, float(sigma)
        except Exception:
            logger.warning("%s 波动率定仓计算失败，回退 fixed", pair, exc_info=True)
            return proposed_stake, 1.0, None

    def custom_stake_amount(self, pair, current_time, current_rate, proposed_stake,
                            min_stake, max_stake, leverage, entry_tag, side, **kwargs):
        try:
            if self._paused():
                self._log("stake", pair, "paused_flag")
                logger.warning("PAUSED 标记存在，拒绝 %s 入场", pair)
                return 0

            if self._risk_guards_active():
                try:
                    st = self._risk_state(current_time)
                except Exception:
                    self._log("stake", pair, "brake_check_exception")
                    logger.exception("%s 风控状态计算失败，拒绝入场（fail-closed）", pair)
                    return 0
                action, reason, detail = self._brake_decision(st)
                if action == "halt":
                    self._log("stake", pair, reason, value=detail)
                    logger.warning("%s 硬熔断生效（%s=%.4f），拒绝入场", pair, reason, detail)
                    return 0
                if action == "halt_reset":
                    self._log("stake", pair, reason, value=detail)
                    label = "月亏损" if reason == "monthly_loss_halt_reset" else "峰值"
                    logger.warning("%s %s熔断已由复位文件解除（%.4fU），本次放行", pair, label, detail)
                max_daily = self._cfg("MAX_DAILY_ENTRIES")
                if st["day_entries"] >= max_daily:
                    self._log("stake", pair, "daily_entry_cap", entries=st["day_entries"], cap=max_daily)
                    logger.warning("%s 当日入场已达 %d 次上限，拒绝", pair, st["day_entries"])
                    return 0

            stake, vscale, vsigma = self._vol_scaled_stake(pair, proposed_stake)
            if vsigma is not None and vscale < 1.0 - 1e-9:
                self._log("stake", pair, "vol_scale_applied", sigma=vsigma, scale=vscale, stake=stake)
            if min_stake and min_stake > 0 and min_stake > stake:
                self._log("stake", pair, "min_stake_above_target", min_stake=min_stake,
                          proposed=proposed_stake, vol_scale=vscale, target_stake=stake, rate=current_rate)
                logger.warning("%s 最小 stake %.4fU > 目标 %.4fU（vol_scale=%.3f），拒绝入场",
                               pair, min_stake, stake, vscale)
                return 0
            if max_stake and max_stake > 0 and stake > max_stake:
                self._log("stake", pair, "clamped_by_exchange_max", before=stake, after=max_stake)
                stake = max_stake
            if not self._cfg("NO_STAKE_CAP"):
                max_cap = self._cfg("MAX_STAKE_USDT")
                if stake > max_cap:
                    self._log("stake", pair, "hard_cap", stake=stake, cap=max_cap)
                    logger.warning("%s stake %.4fU 超过硬上限 %.2fU，拒绝入场", pair, stake, max_cap)
                    return 0
            return stake
        except Exception:
            self._log("stake", pair, "exception")
            logger.exception("%s custom_stake_amount 异常，拒绝入场", pair)
            return 0

    def confirm_trade_entry(self, pair: str, order_type: str, amount: float, rate: float,
                            time_in_force: str, current_time, entry_tag, side: str,
                            **kwargs) -> bool:
        try:
            if self._paused():
                self._log("confirm", pair, "paused_flag")
                logger.warning("PAUSED 标记存在，拒绝 %s 最终确认", pair)
                return False
            ok, _reason = self._data_sanity(pair, current_time)
            if not ok:
                return False

            if self._risk_guards_active():
                try:
                    st = self._risk_state(current_time)
                except Exception:
                    self._log("confirm", pair, "brake_check_exception")
                    logger.exception("%s 风控状态计算失败，拒绝入场（fail-closed）", pair)
                    return False
                action, reason, detail = self._brake_decision(st)
                if action == "halt":
                    self._log("confirm", pair, reason, value=detail)
                    logger.warning("%s 硬熔断生效（%s=%.4f），拒绝最终确认", pair, reason, detail)
                    return False
                if action == "halt_reset":
                    self._log("confirm", pair, reason, value=detail)
                    label = "月亏损" if reason == "monthly_loss_halt_reset" else "峰值"
                    logger.warning("%s %s熔断已由复位文件解除，最终确认放行", pair, label)

            amt_f = float(amount)
            rate_f = float(rate)
            if not (math.isfinite(amt_f) and math.isfinite(rate_f)) or amt_f <= 0 or rate_f <= 0:
                self._log("confirm", pair, "invalid_order_numbers", amount=amount, rate=rate)
                return False
            notional = amt_f * rate_f
            # 注：STOPLOSS_PCT 默认 0.03 时 4.0*0.032=0.128U < 0.14U；
            # 若经 change.py 在 BOUNDS [0.015, 0.05] 内上调止损，该单笔风险预算上限会即时生效。
            risk = notional * self._cfg("STOPLOSS_PCT") + notional * self._cfg("FEE_RT")
            if not self._cfg("NO_STAKE_CAP"):
                max_cap = self._cfg("MAX_STAKE_USDT")
                max_risk = self._cfg("MAX_RISK_USDT")
                if notional > max_cap + 1e-9:
                    self._log("confirm", pair, "notional_over_cap", notional=notional)
                    logger.warning("%s 最终名义 %.4fU > 上限 %.2fU，拒绝", pair, notional, max_cap)
                    return False
                if risk > max_risk + 1e-9:
                    self._log("confirm", pair, "risk_over_budget", risk=risk, notional=notional)
                    logger.warning("%s 最终风险 %.4fU > 预算 %.2fU，拒绝", pair, risk, max_risk)
                    return False
            if not self._entry_deviation_ok(pair, rate):
                return False
            self._log("confirm", pair, "accepted", notional=notional, risk=risk, rate=rate)
            logger.info("%s 最终检查通过：名义 %.4fU，风险 %.4fU", pair, notional, risk)
            return True
        except Exception:
            self._log("confirm", pair, "exception")
            logger.exception("%s confirm_trade_entry 异常，拒绝入场", pair)
            return False

    def custom_exit(self, pair, trade, current_time, current_rate, current_profit, **kwargs):
        open_dt = _aware(getattr(trade, "open_date_utc", None))
        now_dt = _aware(current_time)
        if open_dt is not None and now_dt is not None and (now_dt - open_dt) >= timedelta(days=7):
            return "max_hold_7d"
        return None


class AstrolabeStrategyBase(RiskBrakeMixin, SignalLedgerMixin, IStrategy):
    """ASTROLABE 策略通用基类：组合风控刹车与决策台账，子类只实现信号逻辑。"""
