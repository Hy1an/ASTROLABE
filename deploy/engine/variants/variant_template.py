# AST 变量类型变异体（农场回测专用）
# 纯计算模板（gate 干净版）：不许 import os / 不许读写文件 / 不许网络。
# 只改「参数」和「populate_entry_trend / populate_exit_trend 里的逻辑」。
from datetime import datetime, timedelta, timezone

import talib.abstract as ta
from pandas import DataFrame

from freqtrade.strategy import IStrategy


class EmaBreakoutVariant(IStrategy):
    INTERFACE_VERSION = 3

    timeframe = "4h"
    startup_candle_count = 399
    process_only_new_candles = True

    minimal_roi = {"0": 10.0}
    stoploss = -0.03
    trailing_stop = False
    use_exit_signal = True
    exit_profit_only = False
    ignore_roi_if_entry_signal = False

    max_open_trades = 4
    stake_amount = 4.0

# 可改参数区（变体只应在这里和下面两个 populate 方法里改）
    EMA_FAST = 20
    EMA_SLOW = 60
    BREAKOUT_LOOKBACK = 20
    REQUIRE_VOLUME = True

    def populate_indicators(self, dataframe: DataFrame, metadata: dict) -> DataFrame:
        dataframe["ema20"] = ta.EMA(dataframe, timeperiod=self.EMA_FAST)
        dataframe["ema60"] = ta.EMA(dataframe, timeperiod=self.EMA_SLOW)
        dataframe["hh20"] = dataframe["high"].rolling(self.BREAKOUT_LOOKBACK).max()
        dataframe["vol_ma"] = dataframe["volume"].rolling(20).mean()
        dataframe["atr"] = ta.ATR(dataframe, timeperiod=14)
        return dataframe

    def populate_entry_trend(self, dataframe: DataFrame, metadata: dict) -> DataFrame:
        cond = (
            (dataframe["ema20"] > dataframe["ema60"])
            & (dataframe["close"] > dataframe["hh20"].shift(1))
            & (dataframe["volume"] > 0)
        )
        if self.REQUIRE_VOLUME:
            cond = cond & (dataframe["volume"] > dataframe["vol_ma"])
        dataframe.loc[cond, "enter_long"] = 1
        dataframe.loc[cond, "enter_tag"] = "ema_breakout"
        return dataframe

    def populate_exit_trend(self, dataframe: DataFrame, metadata: dict) -> DataFrame:
        cond = dataframe["ema20"] < dataframe["ema60"]
        dataframe.loc[cond, "exit_long"] = 1
        dataframe.loc[cond, "exit_tag"] = "trend_flip"
        return dataframe
