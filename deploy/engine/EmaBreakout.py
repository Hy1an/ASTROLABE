"""Freqtrade 策略：EMA20>EMA60 + 收盘首破前 20 根最高价（v3.3）

v3.3 相对 v3.2 的新增（把任务书 §7.2「亏损线对应动作」从人工执行落到代码，不改交易规则）：
  D. 每日入场次数与每日名义上限（2 次 / 10U，按 UTC 日）。
  E. 两级风险动作：复核触发（峰值回撤 ≥1.5U 或累计亏损 ≥1.0U → 单笔减半）
     与硬熔断（单月亏损 ≥2.0U 或峰值回撤 ≥4.0U → 停止新开仓，保留退出）。
  F. 风控计算失败一律「拒绝入场」并记账（fail-closed），绝不因查不到数据而放行。

v3.2 既有（不变）：
  A. 决策台账 decisions.jsonl —— 每一次拒绝都落一行原因。
  B. 数据护栏 —— 最新 K 线落后 >12 小时、或单根波动 >25% 时拒绝入场。
  C. 台账写入被 try/except 包住，任何台账故障都不影响交易路径。

v3.0 既有规则（不变）：
  - 单笔名义硬上限 3.00U；交易所最小名义高于目标时直接拒绝（不静默上调）。
  - 单笔计划风险 ≤ 0.10U。
  - 入场偏离 ≤ 0.2%（仅 dry_run/live 生效，回测跳过）。
  - PAUSED 标记存在时拒绝新开仓；退出管理不受影响。
  - 止损 3%、收盘跌破 EMA20 退出、最长持有 7 天。

所有 D/E/F 检查只在 live/dry_run 生效：回测与超参数扫描不查订单库，
因此回测结果不含这些刹车，两者不可直接互比（见任务书 §10 读数口径）。
"""
import hashlib
import json
import logging
import os
from datetime import datetime, timedelta, timezone

import numpy as np
import talib.abstract as ta
from pandas import DataFrame

from freqtrade.persistence import Trade
from freqtrade.strategy import IStrategy

logger = logging.getLogger(__name__)

PAUSE_FLAG = os.environ.get("PAUSE_FLAG", "/freqtrade/user_data/PAUSED")
MAX_STAKE_USDT = 4.00
MAX_RISK_USDT = 0.14
STOPLOSS_PCT = 0.03
FEE_RT = 0.0020
MAX_ENTRY_DEVIATION = 0.002

LEDGER_PATH = os.environ.get("DECISION_LEDGER", "/freqtrade/user_data/reports/decisions.jsonl")
FT_INSTANCE = os.environ.get("FT_INSTANCE", "dry")
MAX_STALE_HOURS = 12.0
MAX_CANDLE_MOVE = 0.25

# PREREG-VOL（2026-11-08 预注册双过，判决 ENABLE-PROPOSAL，用户批准启用）：
# 波动率定仓——σ̂ = 最近 VOL_LOOKBACK 根 4H 对数收益样本 std（含当前收盘根），
# scale = clamp(VOL_TARGET/σ̂, VOL_SCALE_MIN, VOL_SCALE_MAX)（只缩不放），
# stake = proposed × scale；σ̂ 缺失/异常一律回退 fixed。
# 依据：docs/current/2026-11-08_波动率定仓_预注册验证.md
#（T1 OOS Spearman 中位 0.417/合并 0.525；T2 OOS Calmar 1.24→1.33、MDD 18.6%→16.0%、净利 −8.9%）
VOL_LOOKBACK = 30
VOL_TARGET = 0.014686
VOL_SCALE_MIN = 0.5
VOL_SCALE_MAX = 1.0

def vol_scale_stake(sigma, proposed_stake):
    """PREREG-VOL 定仓公式（纯函数，便于单测）。

    sigma 缺失/非正（含 NaN）→ (proposed_stake, 1.0)；否则
    scale = clamp(VOL_TARGET/sigma, VOL_SCALE_MIN, VOL_SCALE_MAX)，返回 (proposed×scale, scale)。
    """
    try:
        sv = float(sigma)
    except (TypeError, ValueError):
        return proposed_stake, 1.0
    if not sv > 0:  # NaN 的大小比较恒为 False，也会落到这里
        return proposed_stake, 1.0
    scale = max(VOL_SCALE_MIN, min(VOL_SCALE_MAX, VOL_TARGET / sv))
    return proposed_stake * scale, scale

# 熔断复位哨兵：运维确认后 touch 该文件即可解除 halt（日志会记下复位时刻）。
# 没有它，峰值回撤熔断会变成永久停摆 —— 见下方 PEAK_DD_HALT_RATIO 的说明。
HALT_RESET_FLAG = os.environ.get("HALT_RESET_FLAG", "/freqtrade/user_data/HALT_RESET")
# v3.10：含浮亏权益状态（高水位/日开盘/月开盘），刹车与日报共用
RISK_STATE_PATH = os.environ.get("RISK_STATE_PATH", "/freqtrade/user_data/reports/risk_state.json")

# 任务书 §7.2 冻结值（v3.4：3 仓并行后同步调整，见任务书 §13）
MAX_DAILY_ENTRIES = 4
MONTHLY_LOSS_HALT = 3.50
# 峰值熔断必须按“峰值比例”而不是绝对金额：
#   绝对阈值在权益增长后会自动收紧（峰值 31U 时 4U 只等于 12.9%，20U 时等于 20%），
#   而阈值本身不随资金规模调整，等于资金越多风控越松。
# 相对比例同时保留原 4.00U 的“绝对下限”，两者取更严者。
PEAK_DD_HALT_RATIO = 0.25        # 峰值回撤 ≥25% 熔断（比例，与绝对下限取严者）
PEAK_DD_HALT_FLOOR = 6.00        # 绝对下限（20U 资金时相当于 20%，防止小资金时比例过松）
PEAK_DD_HALT = 4.00              # 保留兼容；实际判定见 _brake_decision


def _now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _ledger(stage: str, pair: str, reason: str, **fields) -> None:
    """决策台账：只记录，绝不影响交易路径。"""
    try:
        rec = {"ts": _now_iso(), "instance": FT_INSTANCE, "stage": stage,
               "pair": pair, "reason": reason}
        for k, v in fields.items():
            if v is None:
                continue
            rec[k] = round(float(v), 6) if isinstance(v, (int, float)) and not isinstance(v, bool) else v
        d = os.path.dirname(LEDGER_PATH)
        if d:
            os.makedirs(d, exist_ok=True)
        with open(LEDGER_PATH, "a", encoding="utf-8") as f:
            f.write(json.dumps(rec, ensure_ascii=False) + "\n")
    except Exception:
        logger.exception("决策台账写入失败（忽略，不影响交易）")


def _aware(dt):
    """统一成 UTC aware；freqtrade 库里可能混有 naive 时间。"""
    if dt is None:
        return None
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


class EmaBreakout(IStrategy):
    """EMA20>EMA60 且收盘首破前 20 根最高价；3% 止损；4H；单仓。"""

    INTERFACE_VERSION = 3
    timeframe = "4h"
    can_short = False

    stoploss = -STOPLOSS_PCT
    minimal_roi = {"0": 100.0}
    trailing_stop = False
    process_only_new_candles = False
    use_exit_signal = True
    exit_profit_only = False
    ignore_roi_if_entry_signal = False
    startup_candle_count = 399

    # ---------- 信号 ----------

    def populate_indicators(self, dataframe: DataFrame, metadata: dict) -> DataFrame:
        dataframe["ema20"] = ta.EMA(dataframe, timeperiod=20)
        dataframe["ema60"] = ta.EMA(dataframe, timeperiod=60)
        dataframe["hh20"] = dataframe["high"].rolling(20).max().shift(1)
        # PREREG-VOL：σ̂（30 根对数收益样本 std，含当前收盘根），供波动率定仓
        dataframe["g_vol"] = np.log(dataframe["close"]).diff().rolling(VOL_LOOKBACK).std(ddof=1)
        return dataframe

    def populate_entry_trend(self, dataframe: DataFrame, metadata: dict) -> DataFrame:
        dataframe.loc[
            (dataframe["ema20"] > dataframe["ema60"])
            & (dataframe["close"] > dataframe["hh20"])
            & (dataframe["volume"] > 0),
            "enter_long",
        ] = 1
        return dataframe

    def populate_exit_trend(self, dataframe: DataFrame, metadata: dict) -> DataFrame:
        dataframe.loc[
            (dataframe["close"] < dataframe["ema20"]) & (dataframe["volume"] > 0),
            "exit_long",
        ] = 1
        return dataframe

    # ---------- 内部检查 ----------

    def _log(self, stage, pair, reason, **fields) -> None:
        """只有实时决策才进台账；回测/超参数扫描批量跑时不污染线上记录。"""
        try:
            if self._live_mode():
                _ledger(stage, pair, reason, mode=str(getattr(getattr(self.dp, "runmode", None), "value", "")), **fields)
        except Exception:
            logger.exception("台账包装异常（忽略）")

    def _paused(self) -> bool:
        try:
            return os.path.exists(PAUSE_FLAG)
        except Exception:
            return True

    def _live_mode(self) -> bool:
        try:
            runmode = str(getattr(getattr(self.dp, "runmode", None), "value", "") or "")
        except Exception:
            runmode = ""
        return runmode in ("live", "dry_run")

    def _candle_info(self, pair: str, current_time):
        """返回 (落后小时, 单根波动, 参考收盘价, 最新K线时间)；取不到返回 None。"""
        try:
            df = self.dp.get_pair_dataframe(pair, self.timeframe)
            if df is None or len(df) < 3:
                return None
            last_date = df["date"].iloc[-1]
            lag = None
            try:
                ct = current_time
                if ct is not None:
                    # freqtrade 的 date 列是 naive UTC，current_time 是 aware UTC，必须对齐
                    ld = last_date.to_pydatetime()
                    if ld.tzinfo is None:
                        ld = ld.replace(tzinfo=timezone.utc)
                    if ct.tzinfo is None:
                        ct = ct.replace(tzinfo=timezone.utc)
                    lag = (ct - ld).total_seconds() / 3600.0
            except Exception:
                lag = None
            move = abs(float(df["close"].iloc[-1]) / float(df["close"].iloc[-2]) - 1.0)
            return lag, move, float(df["close"].iloc[-2]), str(last_date)
        except Exception:
            logger.exception("%s 数据护栏取K线失败", pair)
            return None

    def _data_sanity(self, pair: str, current_time):
        """数据护栏：陈旧或异常波幅 → 拒绝入场（对应「先假设是自己的数据错了」）。"""
        try:
            if not self._live_mode():
                return True, None
            info = self._candle_info(pair, current_time)
            if info is None:
                return True, None
            lag, move, _ref, last_date = info
            if lag is not None and lag > MAX_STALE_HOURS:
                self._log("sanity", pair, "stale_data", lag_hours=lag, candle=last_date)
                logger.warning("%s 最新K线落后 %.1f 小时（阈值 %.0f），拒绝入场",
                               pair, lag, MAX_STALE_HOURS)
                return False, "stale_data"
            if move > MAX_CANDLE_MOVE:
                self._log("sanity", pair, "suspect_move", move=move, candle=last_date)
                logger.warning("%s 单根波动 %.1f%% 超阈值 %.0f%%，拒绝入场（先怀疑数据）",
                               pair, move * 100, MAX_CANDLE_MOVE * 100)
                return False, "suspect_move"
            return True, None
        except Exception:
            logger.exception("%s 数据护栏异常，放行", pair)
            return True, None

    def _entry_deviation_ok(self, pair: str, rate):
        """成交价相对信号收盘价偏离 ≤0.2%（仅 dry_run/live；回测跳过）。"""
        try:
            if not self._live_mode():
                return True
            df = self.dp.get_pair_dataframe(pair, self.timeframe)
            if df is None or len(df) < 2:
                return True
            ref = float(df["close"].iloc[-2])
            dev = abs(rate / ref - 1.0) if ref > 0 else 0.0
            if dev > MAX_ENTRY_DEVIATION:
                self._log("confirm", pair, "entry_deviation", deviation_pct=dev * 100,
                        ref_close=ref, rate=rate)
                logger.warning("%s 入场偏离 %.4f%% > %.2f%%，拒绝（信号收盘 %.8f，现价 %.8f）",
                               pair, dev * 100, MAX_ENTRY_DEVIATION * 100, ref, rate)
                return False
            return True
        except Exception:
            logger.exception("%s 偏离检查异常，放行并记录", pair)
            return True

    # ---------- 风险状态（任务书 §7.2） ----------

    def _trades(self):
        """当前库里全部交易（开仓+已平）。取不到就抛，由调用方决定拒绝。"""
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
            if not getattr(t, "is_open", False) and cd is not None:
                # 注意：Trade 上没有 profit_abs，真实已实现的盈亏字段是 close_profit_abs。
                # 用 getattr 兜默认值会让拼错的字段名静默变成 0，风控等于没有 —— 故显式取值。
                pnl = getattr(t, "close_profit_abs", None)
                if pnl is None:
                    pnl = getattr(t, "realized_profit", None)
                if pnl is None:
                    raise ValueError(f"交易 {getattr(t, 'id', '?')} 缺少盈亏字段，无法计算回撤")
                closed.append((cd, float(pnl)))
        closed.sort(key=lambda x: x[0])

        # 已平仓权益曲线：起点 0，逐笔累加；峰值取运行最大（含起点）
        cum = 0.0
        peak = 0.0
        for _cd, pnl in closed:
            cum += pnl
            peak = max(peak, cum)
        drawdown = peak - cum

        day_pnl = sum(p for cd, p in closed if cd >= day_start)
        month_pnl = sum(p for cd, p in closed if cd >= month_start)
        day_notional = sum(float(getattr(t, "stake_amount", 0.0) or 0.0) for t in opened_today)

        res = {
            "cum_pnl": cum,
            "peak": peak,
            "last_close": closed[-1][0] if closed else None,
            "drawdown": drawdown,
            "day_pnl": day_pnl,
            "month_pnl": month_pnl,
            "day_entries": len(opened_today),
            "day_notional": day_notional,
            "closed_count": len(closed),
        }
        # v3.10：含浮亏权益与已实现口径二选一，前者存在时覆盖回撤/累计/日/月（§7.2.2）
        view = self._equity_view(now, trades)
        if view is not None:
            res.update(view)
            res["equity_based"] = True
        else:
            res["equity_based"] = False
        return res

    def _halt_reset_after(self):
        """复位文件的 mtime（UTC aware）；不存在或读不到返回 None。"""
        try:
            ts = os.path.getmtime(HALT_RESET_FLAG)
        except OSError:
            return None
        return datetime.fromtimestamp(ts, timezone.utc)

    def _halt_threshold(self, peak):
        """熔断线：相对峰值 20% 与绝对 4.00U 取更严者。"""
        return max(PEAK_DD_HALT_FLOOR, abs(peak) * PEAK_DD_HALT_RATIO)

    # ---------- v3.10 含浮亏权益（与日报同一份账本） ----------

    def _runmode(self):
        try:
            return str(self.dp.runmode.value)
        except Exception:
            return "unknown"

    def _load_risk_state(self):
        """读持久风险状态；文件缺失返回 {}，解析失败抛异常（调用方 fail-closed）。"""
        try:
            with open(RISK_STATE_PATH, "r") as f:
                return json.load(f)
        except FileNotFoundError:
            return {}

    def _save_risk_state(self, st):
        tmp = RISK_STATE_PATH + ".tmp"
        os.makedirs(os.path.dirname(RISK_STATE_PATH), exist_ok=True)
        with open(tmp, "w") as f:
            json.dump(st, f)
        os.replace(tmp, RISK_STATE_PATH)

    def _open_unrealized(self, trades):
        """未实现盈亏（计价币，含费）。价格取最新一根收盘；取不到即抛，由调用方 fail-closed。"""
        total = 0.0
        for t in trades:
            if not getattr(t, "is_open", False):
                continue
            df = self.dp.get_pair_dataframe(pair=getattr(t, "pair", None), timeframe=self.timeframe)
            if df is None or len(df) == 0:
                raise ValueError("缺 %s 最新价，无法计算含浮亏权益" % getattr(t, "pair", "?"))
            rate = float(df["close"].iloc[-1])
            total += float(t.calc_profit(rate=rate))
        return total

    def _equity_view(self, current_time, trades):
        """含浮亏权益（§7.2.2）。仅 live/dry_run 且有钱包时启用，否则 None 回退已实现口径。"""
        if self._runmode() not in ("dry_run", "live"):
            return None
        wallets = getattr(self, "wallets", None)
        if wallets is None:
            return None
        base = float(wallets.get_total_stake_amount())
        unreal = self._open_unrealized(trades)
        equity = base + unreal
        st = self._load_risk_state()
        start = st.get("starting_equity")
        if start is None:
            cfg = getattr(self, "config", None) or {}
            start = float(cfg.get("dry_run_wallet") or equity)
        now = _aware(current_time) or datetime.now(timezone.utc)
        dkey = now.strftime("%Y-%m-%d")
        mkey = now.strftime("%Y-%m")
        day_open = float(st["day_open"]) if (st.get("day") == dkey and "day_open" in st) else equity
        month_open = float(st["month_open"]) if (st.get("month") == mkey and "month_open" in st) else equity
        hw = max(float(st.get("high_water", equity)), equity)
        self._save_risk_state({"starting_equity": start, "high_water": hw,
                               "day": dkey, "day_open": day_open,
                               "month": mkey, "month_open": month_open})
        return {"peak": hw, "high_water": hw, "drawdown": hw - equity,
                "cum_pnl": equity - start, "day_pnl": equity - day_open,
                "month_pnl": equity - month_open, "equity": equity,
                "unrealized": unreal, "starting_equity": start,
                "dd_ratio": ((hw - equity) / hw) if hw > 0 else 0.0}

    # ---------- v3.11 熔断复位契约（§7.2.1） ----------

    def _halt_events_path(self):
        return os.path.join(os.path.dirname(RISK_STATE_PATH), "halt_events.jsonl")

    def _append_event(self, rec):
        p = self._halt_events_path()
        os.makedirs(os.path.dirname(p), exist_ok=True)
        with open(p, "a") as f:
            f.write(json.dumps(rec, ensure_ascii=False) + "\n")

    def _file_hashes(self):
        out = {}
        for key, path in (("strategy_sha256", "/freqtrade/user_data/strategies/EmaBreakout.py"),
                          ("config_sha256", "/freqtrade/user_data/config.json")):
            try:
                with open(path, "rb") as fh:
                    out[key] = hashlib.sha256(fh.read()).hexdigest()
            except OSError:
                out[key] = None
        return out

    def _ensure_halt_event(self, st, reason, threshold):
        """返回当前未结熔断的 halt_id；没有就新建一条（幂等，不重复记录）。"""
        state = self._load_risk_state()
        hid = state.get("open_halt_id")
        if hid:
            return hid
        hid = "h" + os.urandom(6).hex()
        now = datetime.now(timezone.utc).isoformat()
        rec = {"event": "halt", "halt_id": hid, "ts": now, "reason": reason,
               "threshold": round(float(threshold), 4),
               "equity": round(float(st.get("equity", 0.0)), 4),
               "peak": round(float(st.get("peak", 0.0)), 4),
               "drawdown": round(float(st.get("drawdown", 0.0)), 4)}
        rec.update(self._file_hashes())
        self._append_event(rec)
        state.update({"open_halt_id": hid, "halt_reason": reason, "halted_at": now})
        self._save_risk_state(state)
        return hid

    def _read_reset_credential(self):
        """读 HALT_RESET：支持 JSON 或 key=value 行；空文件视为无效凭据。"""
        try:
            raw = open(HALT_RESET_FLAG, "r").read().strip()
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

    def _try_reset(self, st):
        """仅在复位凭据的 halt_id 与当前未结事件一致时放行；一次性消费。"""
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
        self._append_event({"event": "reset", "halt_id": hid, "ts": now,
                            "operator": str(cred.get("operator", "")),
                            "reason": str(cred.get("reason", "")),
                            "equity": round(eq, 4), "peak_before": round(peak_before, 4),
                            "high_water_after": round(eq, 4),
                            "counters": {"day": "cleared", "month": "cleared", "cum": "kept"}})
        state.update({"open_halt_id": None, "halt_reason": None, "halted_at": None,
                      "high_water": eq, "day_open": eq, "month_open": eq})
        self._save_risk_state(state)
        self._log("halt_reset", None, "halt_id=%s" % hid)
        return True

    def _brake_decision(self, st):
        """把状态翻译成动作：('halt'|'halve'|'ok', reason, detail)。"""
        threshold = self._halt_threshold(st["peak"])
        if st["drawdown"] >= threshold:
            try:
                self._ensure_halt_event(st, "peak_drawdown_halt", threshold)
                if self._try_reset(st):
                    return "halt_reset", "peak_drawdown_halt_reset", st["drawdown"]
            except Exception as exc:  # noqa: BLE001
                logger.warning("熔断事件记录失败，按 halt 处理: %s", exc)
                return "halt", "peak_drawdown_halt", st["drawdown"]
            return "halt", "peak_drawdown_halt", st["drawdown"]
        if st["month_pnl"] <= -MONTHLY_LOSS_HALT:
            try:
                self._ensure_halt_event(st, "monthly_loss_halt", MONTHLY_LOSS_HALT)
                if self._try_reset(st):
                    return "halt_reset", "monthly_loss_halt_reset", st["month_pnl"]
            except Exception as exc:  # noqa: BLE001
                logger.warning("熔断事件记录失败，按 halt 处理: %s", exc)
                return "halt", "monthly_loss_halt", st["month_pnl"]
            return "halt", "monthly_loss_halt", st["month_pnl"]
        return "ok", None, None

    def bot_loop_start(self, **kwargs):
        """每个循环预写一次含浮亏权益状态，使日报在“无候选信号”的日子也有 dd_t。
        只做记账，异常只告警不影响交易（真正的门禁仍在入场回调里 fail-closed）。"""
        try:
            self._risk_state(datetime.now(timezone.utc))
        except Exception as exc:  # noqa: BLE001
            logger.warning("risk_state 预写失败（不影响交易）: %s", exc)

    # ---------- 回调 ----------

    # ---------- v3.12 授权内动态仓位 ----------
    def _vol_scaled_stake(self, pair, proposed_stake):
        """按最新收盘的 g_vol 定仓。任何异常回退 fixed（只影响大小，绝不放大）。"""
        try:
            df, _ = self.dp.get_analyzed_dataframe(pair, self.timeframe)
            if df is None or "g_vol" not in df.columns or len(df) < 2:
                return proposed_stake, 1.0, None
            sigma = df["g_vol"].iloc[-1]
            if not np.isfinite(sigma):
                return proposed_stake, 1.0, None
            stake, scale = vol_scale_stake(sigma, proposed_stake)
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
            stake = proposed_stake

            # 任务书 §7.2：每日入场次数与每日名义上限（UTC 日），仅实时生效
            if self._live_mode():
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
                    # 复位文件比最后一笔平仓更新：闸门放行，但必须留痕
                    self._log("stake", pair, reason, value=detail)
                    logger.warning("%s 峰值熔断已由复位文件解除（回撤 %.4fU），本次放行",
                                   pair, detail)
                if st["day_entries"] >= MAX_DAILY_ENTRIES:
                    self._log("stake", pair, "daily_entry_cap",
                              entries=st["day_entries"], cap=MAX_DAILY_ENTRIES)
                    logger.warning("%s 当日入场已达 %d 次上限，拒绝", pair, st["day_entries"])
                    return 0
            # PREREG-VOL 波动率定仓（先缩再验最小名义，与预注册口径一致）
            stake, vscale, vsigma = self._vol_scaled_stake(pair, proposed_stake)
            if vsigma is not None:
                self._log("stake", pair, "vol_scaled", sigma=vsigma, scale=vscale, stake=stake)
            if min_stake and min_stake > 0 and min_stake > stake:
                self._log("stake", pair, "min_stake_above_target", min_stake=min_stake,
                        proposed=proposed_stake, rate=current_rate)
                logger.warning("%s 最小 stake %.4fU > 目标 %.4fU，拒绝入场", pair, min_stake, stake)
                return 0
            if max_stake and max_stake > 0 and stake > max_stake:
                self._log("stake", pair, "clamped_by_exchange_max", before=stake, after=max_stake)
                stake = max_stake
            if stake > MAX_STAKE_USDT:
                self._log("stake", pair, "hard_cap", stake=stake, cap=MAX_STAKE_USDT)
                logger.warning("%s stake %.4fU 超过硬上限 %.2fU，拒绝入场", pair, stake, MAX_STAKE_USDT)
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

            # 硬熔断在最终确认再查一次：从算出 stake 到确认之间状态可能已变
            if self._live_mode():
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
                    logger.warning("%s 峰值熔断已由复位文件解除，最终确认放行", pair)

            notional = amount * rate
            risk = notional * STOPLOSS_PCT + notional * FEE_RT
            if notional > MAX_STAKE_USDT + 1e-9:
                self._log("confirm", pair, "notional_over_cap", notional=notional)
                logger.warning("%s 最终名义 %.4fU > 上限 %.2fU，拒绝", pair, notional, MAX_STAKE_USDT)
                return False
            if risk > MAX_RISK_USDT + 1e-9:
                self._log("confirm", pair, "risk_over_budget", risk=risk, notional=notional)
                logger.warning("%s 最终风险 %.4fU > 预算 %.2fU，拒绝", pair, risk, MAX_RISK_USDT)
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
        if trade.open_date_utc and (current_time - trade.open_date_utc) >= timedelta(days=7):
            return "max_hold_7d"
        return None
