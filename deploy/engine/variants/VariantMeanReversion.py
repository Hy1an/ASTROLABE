"""极端波动/超跌均值回归变体（回测与多 Alpha 组合验证专用，符合 strategy_gate 静态门禁）。"""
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


class VariantMeanReversion(IStrategy):
    """4H 布林下轨 + RSI 超卖 + 放量止跌反转的多头均值回归策略。"""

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
        dataframe["bb_mid"] = dataframe["close"].rolling(20).mean()
        dataframe["bb_std"] = dataframe["close"].rolling(20).std(ddof=1)
        dataframe["bb_lower"] = dataframe["bb_mid"] - 2.2 * dataframe["bb_std"]
        dataframe["rsi14"] = ta.RSI(dataframe, timeperiod=14)
        dataframe["vol_ma20"] = dataframe["volume"].rolling(20).mean()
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

    def populate_entry_trend(self, dataframe: DataFrame, metadata: dict) -> DataFrame:
        rebound = (dataframe["close"] > dataframe["open"]) | (
            dataframe["close"] > dataframe["close"].shift(1)
        )
        cond = (
            (dataframe["close"] < dataframe["bb_lower"])
            & (dataframe["rsi14"] < 30.0)
            & (dataframe["volume"] > 1.2 * dataframe["vol_ma20"])
            & rebound
            & (dataframe["volume"] > 0)
        )
        dataframe.loc[cond, "enter_long"] = 1
        dataframe.loc[cond, "enter_tag"] = "mean_reversion_oversold"
        return dataframe

    def populate_exit_trend(self, dataframe: DataFrame, metadata: dict) -> DataFrame:
        cond = (
            (dataframe["close"] >= dataframe["ema20"])
            | (dataframe["rsi14"] >= 55.0)
        ) & (dataframe["volume"] > 0)
        dataframe.loc[cond, "exit_long"] = 1
        return dataframe
