"""Freqtrade 策略：EMA20>EMA60 + 收盘首破前 20 根最高价（纯入场/出场逻辑）。

风控刹车、数据护栏、波动率定仓与决策台账已解耦至 `strategy_mixins.py`。
本文件保留 `change.py` 管理的冻结常量与纯信号生成（~100 行）。
"""
import os
import sys

import numpy as np
import talib.abstract as ta
from pandas import DataFrame

from freqtrade.strategy import IStrategy

_HERE = os.path.dirname(os.path.abspath(__file__))
if _HERE not in sys.path:
    sys.path.insert(0, _HERE)

from risk_engine import apply_strategy_params  # noqa: E402
from strategy_mixins import (  # noqa: E402
    RiskBrakeMixin,
    SignalLedgerMixin,
    vol_scale_stake as _vol_scale_stake_fn,
)

# ---------- 冻结常量（供 ops/change.py 读写与单测覆写） ----------
PAUSE_FLAG = os.environ.get("PAUSE_FLAG", "/freqtrade/user_data/PAUSED")
HALT_RESET_FLAG = os.environ.get("HALT_RESET_FLAG", "/freqtrade/user_data/HALT_RESET")
RISK_STATE_PATH = os.environ.get("RISK_STATE_PATH", "/freqtrade/user_data/reports/risk_state.json")
LEDGER_PATH = os.environ.get("DECISION_LEDGER", "/freqtrade/user_data/reports/decisions.jsonl")
FT_INSTANCE = os.environ.get("FT_INSTANCE", "dry")

MAX_STAKE_USDT = 4.00
MAX_RISK_USDT = 0.14
STOPLOSS_PCT = 0.03
FEE_RT = 0.0020
MAX_ENTRY_DEVIATION = 0.002
MAX_STALE_HOURS = 12.0
MAX_CANDLE_MOVE = 0.25

VOL_LOOKBACK = 30
VOL_TARGET = 0.014686
VOL_SCALE_MIN = 0.5
VOL_SCALE_MAX = 1.0

MAX_DAILY_ENTRIES = 4
MONTHLY_LOSS_HALT = 3.50
PEAK_DD_HALT_RATIO = 0.25
PEAK_DD_HALT_FLOOR = 6.00
NO_STAKE_CAP = False


def vol_scale_stake(sigma, proposed_stake):
    """按当前模块参数执行 PREREG-VOL 定仓（向后兼容导出）。"""
    return _vol_scale_stake_fn(
        sigma,
        proposed_stake,
        vol_target=VOL_TARGET,
        scale_min=VOL_SCALE_MIN,
        scale_max=VOL_SCALE_MAX,
    )


class EmaBreakout(RiskBrakeMixin, SignalLedgerMixin, IStrategy):
    """EMA20>EMA60 且收盘首破前 20 根最高价；3% 止损；4H；单仓。"""

    _MODULE_GLOBALS = globals()
    INTERFACE_VERSION = 3
    timeframe = "4h"
    can_short = False

    stoploss = -STOPLOSS_PCT
    minimal_roi = {"0": 100.0}
    trailing_stop = False
    process_only_new_candles = True
    use_exit_signal = True
    exit_profit_only = False
    ignore_roi_if_entry_signal = False
    startup_candle_count = 399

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


# 启动时加载 strategy_params.json（文件缺失时静默保留上述冻结默认值）
apply_strategy_params(globals(), EmaBreakout, base_dir=_HERE)
