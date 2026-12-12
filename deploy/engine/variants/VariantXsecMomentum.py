"""横截面强弱轮动 + 趋势回踩变体（回测与多 Alpha 组合验证专用，符合 strategy_gate 静态门禁）。"""
import logging

import numpy as np
import talib.abstract as ta
from pandas import DataFrame

from freqtrade.strategy import IStrategy

logger = logging.getLogger(__name__)

VOL_LOOKBACK = 30
VOL_TARGET = 0.014686
VOL_SCALE_MIN = 0.5
VOL_SCALE_MAX = 1.0
TOP_QUANTILE = 0.40


def clamp(x: float, lo: float, hi: float) -> float:
    return max(lo, min(hi, x))


def vol_scale_stake(sigma: float, proposed_stake: float) -> tuple[float, float]:
    """沿用 PREREG-VOL 定仓公式：高波动缩仓、低波动封顶 1.0。"""
    try:
        sv = float(sigma)
    except (TypeError, ValueError):
        return proposed_stake, 1.0
    if not np.isfinite(sv) or sv <= 0:
        return proposed_stake, 1.0
    scale = clamp(VOL_TARGET / sv, VOL_SCALE_MIN, VOL_SCALE_MAX)
    return proposed_stake * scale, scale


class VariantXsecMomentum(IStrategy):
    """4H 横截面强势排名（Top 40%）+ ADX 趋势回踩 EMA20 入场策略。"""

    INTERFACE_VERSION = 3

    timeframe = "4h"
    startup_candle_count = 120
    process_only_new_candles = True
    can_short = False

    minimal_roi = {"0": 10.0}
    stoploss = -0.03
    trailing_stop = False
    use_exit_signal = True
    exit_profit_only = False

    max_open_trades = 4
    stake_amount = 4.0

    def populate_indicators(self, dataframe: DataFrame, metadata: dict) -> DataFrame:
        dataframe["ema20"] = ta.EMA(dataframe, timeperiod=20)
        dataframe["ema60"] = ta.EMA(dataframe, timeperiod=60)
        dataframe["adx14"] = ta.ADX(dataframe, timeperiod=14)
        dataframe["rsi14"] = ta.RSI(dataframe, timeperiod=14)
        dataframe["roc24"] = dataframe["close"] / dataframe["close"].shift(24) - 1.0
        dataframe["g_vol"] = np.log(dataframe["close"]).diff().rolling(VOL_LOOKBACK).std(ddof=1)
        return dataframe

    def _vol_scaled_stake(self, pair: str, proposed_stake: float) -> float:
        try:
            df, _ = self.dp.get_analyzed_dataframe(pair, self.timeframe)
            if df is None or "g_vol" not in df.columns or len(df) < 2:
                return proposed_stake
            sigma = df["g_vol"].iloc[-1]
            if not np.isfinite(sigma):
                return proposed_stake
            stake, _scale = vol_scale_stake(sigma, proposed_stake)
            return stake
        except Exception:
            return proposed_stake

    def custom_stake_amount(
        self,
        pair: str,
        current_time,
        current_rate: float,
        proposed_stake: float,
        min_stake: float | None,
        max_stake: float,
        leverage: float,
        entry_tag: str | None,
        side: str,
        **kwargs,
    ) -> float:
        return self._vol_scaled_stake(pair, proposed_stake)

    def confirm_trade_entry(
        self,
        pair: str,
        order_type: str,
        amount: float,
        rate: float,
        time_in_force: str,
        current_time,
        entry_tag: str | None,
        side: str,
        **kwargs,
    ) -> bool:
        """横截面强弱滤网：只放行 4 日动量排名前 40% 的相对强势标的。"""
        try:
            if not self.dp:
                return True
            wl = self.dp.current_whitelist() or []
            scores: list[tuple[float, str]] = []
            for p in wl:
                try:
                    df, _ = self.dp.get_analyzed_dataframe(p, self.timeframe)
                except Exception:
                    continue
                if df is None or len(df) < 1 or "roc24" not in df.columns:
                    continue
                v = float(df["roc24"].iloc[-1])
                if np.isfinite(v):
                    scores.append((v, p))
            if len(scores) < 5:
                return True
            scores.sort(key=lambda item: item[0], reverse=True)
            keep_n = max(1, int(len(scores) * TOP_QUANTILE))
            leaders = {p for _, p in scores[:keep_n]}
            return pair in leaders
        except Exception:
            logger.exception("%s 横截面动量滤网异常，默认放行", pair)
            return True

    def populate_entry_trend(self, dataframe: DataFrame, metadata: dict) -> DataFrame:
        cond = (
            (dataframe["ema20"] > dataframe["ema60"])
            & (dataframe["adx14"] > 22.0)
            & (dataframe["roc24"] > 0.03)
            & (dataframe["low"] <= dataframe["ema20"] * 1.005)
            & (dataframe["close"] > dataframe["ema20"])
            & (dataframe["rsi14"] >= 42.0)
            & (dataframe["rsi14"] <= 62.0)
            & (dataframe["volume"] > 0)
        )
        dataframe.loc[cond, "enter_long"] = 1
        dataframe.loc[cond, "enter_tag"] = "xsec_mom_pullback"
        return dataframe

    def populate_exit_trend(self, dataframe: DataFrame, metadata: dict) -> DataFrame:
        cond = (
            (dataframe["ema20"] < dataframe["ema60"])
            | (dataframe["roc24"] < -0.02)
        ) & (dataframe["volume"] > 0)
        dataframe.loc[cond, "exit_long"] = 1
        return dataframe
