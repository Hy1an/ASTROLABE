# 入场质量变体（回测专用，AST 闸门干净版）
# 定仓口径与生产 EmaBreakout 完全一致：get_analyzed_dataframe 取最新 g_vol，
import numpy as np
import talib.abstract as ta
from pandas import DataFrame

from freqtrade.strategy import IStrategy
import logging

logger = logging.getLogger(__name__)

VOL_LOOKBACK = 30
VOL_TARGET = 0.014686
VOL_SCALE_MIN = 0.5
VOL_SCALE_MAX = 1.0


def clamp(x, lo, hi):
    return max(lo, min(hi, x))


def vol_scale_stake(sigma, proposed_stake):
    try:
        sv = float(sigma)
    except (TypeError, ValueError):
        return proposed_stake, 1.0
    if not np.isfinite(sv) or sv <= 0:
        return proposed_stake, 1.0
    scale = clamp(VOL_TARGET / sv, VOL_SCALE_MIN, VOL_SCALE_MAX)
    return proposed_stake * scale, scale


class EmaBreakoutVarConfirm2(IStrategy):
    INTERFACE_VERSION = 3

    timeframe = "4h"
    startup_candle_count = 399
    process_only_new_candles = True

    minimal_roi = {"0": 10.0}
    stoploss = -0.03
    trailing_stop = False
    use_exit_signal = True

    max_open_trades = 4
    stake_amount = 4.0

    def populate_indicators(self, dataframe: DataFrame, metadata: dict) -> DataFrame:
        dataframe["ema20"] = ta.EMA(dataframe, timeperiod=20)
        dataframe["ema60"] = ta.EMA(dataframe, timeperiod=60)
        dataframe["hh20"] = dataframe["high"].rolling(20).max().shift(1)
        dataframe["g_vol"] = np.log(dataframe["close"]).diff().rolling(
            VOL_LOOKBACK).std(ddof=1)
        dataframe["atr14"] = ta.ATR(dataframe, timeperiod=14)
        return dataframe

    def _vol_scaled_stake(self, pair, proposed_stake):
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

    def custom_stake_amount(self, pair, current_time, current_rate, proposed_stake,
                            min_stake, max_stake, leverage, entry_tag, side, **kwargs):
        return self._vol_scaled_stake(pair, proposed_stake)

    def populate_exit_trend(self, dataframe: DataFrame, metadata: dict) -> DataFrame:
        dataframe.loc[(dataframe["ema20"] < dataframe["ema60"]), "exit_long"] = 1
        return dataframe

    def populate_entry_trend(self, dataframe: DataFrame, metadata: dict) -> DataFrame:
        cond = (
            (dataframe["ema20"] > dataframe["ema60"])
            & (dataframe["close"] > dataframe["hh20"])
            & (dataframe["close"].shift(1) > dataframe["hh20"].shift(1))
            & (dataframe["volume"] > 0)
        )
        dataframe.loc[cond, "enter_long"] = 1
        dataframe.loc[cond, "enter_tag"] = "breakout_confirm2"
        return dataframe
