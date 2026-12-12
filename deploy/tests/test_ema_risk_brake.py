#!/usr/bin/env python3
"""test_ema_risk_brake.py —— 策略本体风控刹车单测（零三方依赖，本机 0 SKIP 实跑）。

被测对象是 `deploy/engine/EmaBreakout.py` 里**不碰行情**的纯风控面：
`vol_scale_stake` / `_halt_threshold` / `_brake_decision` / `_ensure_halt_event` /
`_read_reset_credential` / `_try_reset` / `_equity_view`。

为什么要 stub 而不是 SKIP：策略文件顶层 `import numpy / talib.abstract / pandas / freqtrade`，
本机与 CI 都不装这些。本文件在 import 前把缺失的三方模块临时注入最小 `types.ModuleType` 桩，
用 `importlib.util.spec_from_file_location` 加载后**立即还原 `sys.modules`**，因此：
  - 本机（无 numpy/pandas/talib/freqtrade）100% 实跑，不 SKIP；
  - 容器内已装真实依赖时不覆盖它们，策略仍按真实模块加载；
  - 不改策略文件一个字节（冻结 sha 不受影响）。

只测风控契约，不测信号（`populate_*` 需要真 DataFrame，属回测范畴）。
"""
import importlib.util
import json
import math
import os
import sys
import tempfile
import types
import unittest
import warnings
from datetime import datetime, timedelta, timezone

HERE = os.path.dirname(os.path.abspath(__file__))
REPO_ROOT = os.path.abspath(os.path.join(HERE, "..", ".."))
STRATEGY_CANDIDATES = (
    os.path.join(REPO_ROOT, "deploy", "engine", "EmaBreakout.py"),
    "/freqtrade/user_data/strategies/EmaBreakout.py",
    "/srv/ft-dryrun/user_data/strategies/EmaBreakout.py",
)


def _strategy_path():
    for path in STRATEGY_CANDIDATES:
        if os.path.isfile(path):
            return path
    raise AssertionError("找不到 EmaBreakout.py，候选路径全不存在：%r" % (STRATEGY_CANDIDATES,))


def _stub_modules():
    """为缺失的三方模块注入最小桩，返回「需要还原」的 (name, 原值/哨兵) 列表。"""
    saved = []

    def install(name, attrs=None):
        if name in sys.modules:
            return sys.modules[name]          # 真实依赖已装：绝不覆盖
        saved.append(name)
        mod = types.ModuleType(name)
        mod.__path__ = []                     # 让 `import talib.abstract` / `freqtrade.x` 走子模块
        for key, val in (attrs or {}).items():
            setattr(mod, key, val)
        sys.modules[name] = mod
        return mod

    install("numpy", {"isfinite": math.isfinite})          # 只需 isfinite；log/diff 不在被测面
    install("pandas", {"DataFrame": object})
    talib = install("talib")
    talib.abstract = install("talib.abstract")
    install("freqtrade")
    install("freqtrade.persistence", {"Trade": type("Trade", (), {})})
    install("freqtrade.strategy", {"IStrategy": object})
    return saved


def load_ema_module():
    """零依赖加载策略模块；返回 (module, 用过的桩名列表)。加载失败时把桩还原后再抛。"""
    saved = _stub_modules()
    try:
        spec = importlib.util.spec_from_file_location("EmaBreakout_under_test", _strategy_path())
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
    finally:
        # 立即还原：策略模块已经把需要的名字绑到自己的命名空间，无需继续污染 sys.modules
        for name in saved:
            sys.modules.pop(name, None)
    return module


EMA = load_ema_module()

# 冻结策略文件（sha 与生产归档逐字节一致）里 `open(HALT_RESET_FLAG).read()` 未显式关闭句柄，
# 本次禁止修改策略字节，故在测试侧屏蔽这条无害的 ResourceWarning，避免刷屏掩盖真失败。
warnings.filterwarnings("ignore", category=ResourceWarning)


class _Trade:
    """freqtrade Trade 的最小替身：只提供风控代码真正读的属性与 calc_profit。"""

    def __init__(self, pair="BTC/USDT", is_open=True, profit_abs=None,
                 open_date_utc=None, close_date_utc=None, stake_amount=4.0, profit_rate=0.0):
        self.pair = pair
        self.is_open = is_open
        self.open_date_utc = open_date_utc
        self.close_date_utc = close_date_utc
        self.stake_amount = stake_amount
        self._profit_abs = profit_abs
        self._profit_rate = profit_rate

    def __getattr__(self, name):
        # close_profit_abs / realized_profit 只在需要时暴露：profit_abs=None 时两者都缺失，
        # 用来验证「交易缺盈亏字段 → 风控拒绝计算」的 fail-closed 契约。
        if name in ("close_profit_abs", "realized_profit"):
            if self._profit_abs is None:
                raise AttributeError(name)
            return self._profit_abs
        raise AttributeError(name)

    def calc_profit(self, rate):
        return self._profit_rate


class _RiskCase(unittest.TestCase):
    """把模块级 HALT_RESET_FLAG / RISK_STATE_PATH 重定向到临时目录，tearDown 还原。"""

    def setUp(self):
        # `unittest.main()` 默认 `warnings="default"` 会重置过滤器；此处重新屏蔽策略文件那条
        # 无害的 ResourceWarning（`open(HALT_RESET_FLAG).read()` 未关闭句柄，冻结字节不改）。
        warnings.simplefilter("ignore", ResourceWarning)
        self._tmp = tempfile.TemporaryDirectory()
        self._old_flag = EMA.HALT_RESET_FLAG
        self._old_state = EMA.RISK_STATE_PATH
        self.flag = os.path.join(self._tmp.name, "HALT_RESET")
        self.state_path = os.path.join(self._tmp.name, "risk_state.json")
        EMA.HALT_RESET_FLAG = self.flag
        EMA.RISK_STATE_PATH = self.state_path

    def tearDown(self):
        EMA.HALT_RESET_FLAG = self._old_flag
        EMA.RISK_STATE_PATH = self._old_state
        self._tmp.cleanup()

    def strategy(self, runmode="dry_run", wallets=None, frames=None):
        s = EMA.EmaBreakout.__new__(EMA.EmaBreakout)
        s.dp = types.SimpleNamespace(
            runmode=types.SimpleNamespace(value=runmode),
            get_pair_dataframe=lambda pair, timeframe: (frames or {}).get(pair),
            get_analyzed_dataframe=lambda pair, timeframe: ((frames or {}).get(pair), None),
        )
        if wallets is not None:
            s.wallets = wallets
        return s

    def write_state(self, doc):
        with open(self.state_path, "w", encoding="utf-8") as fh:
            json.dump(doc, fh)

    def write_flag(self, text):
        with open(self.flag, "w", encoding="utf-8") as fh:
            fh.write(text)

    def state(self):
        with open(self.state_path, encoding="utf-8") as fh:
            return json.load(fh)

    def events(self):
        path = os.path.join(self._tmp.name, "halt_events.jsonl")
        if not os.path.isfile(path):
            return []
        with open(path, encoding="utf-8") as fh:
            return [json.loads(ln) for ln in fh if ln.strip()]


class _Wallet:
    def __init__(self, total):
        self._total = total

    def get_total_stake_amount(self):
        return self._total


class _Frame:
    """get_pair_dataframe / get_analyzed_dataframe 的替身：支持多根 close / g_vol 与 columns。"""

    def __init__(self, close=None, columns=None, g_vol=None):
        closes = list(close) if isinstance(close, (list, tuple)) else ([close] if close is not None else [])
        self.columns = list(columns or (["close"] if closes else []))
        if closes:
            self["close"] = types.SimpleNamespace(iloc=closes)
        if g_vol is not None:
            if "g_vol" not in self.columns:
                self.columns.append("g_vol")
            vols = list(g_vol) if isinstance(g_vol, (list, tuple)) else [g_vol, g_vol]
            self["g_vol"] = types.SimpleNamespace(iloc=vols)
        self._len = max(len(closes), 1 if closes or g_vol is not None else 0)

    def __setitem__(self, key, value):
        self.__dict__[key] = value

    def __getitem__(self, key):
        return self.__dict__[key]

    def __len__(self):
        return self._len


# --------------------------------------------------------------------------------------
# 1) vol_scale_stake：PREREG-VOL 定仓公式（只缩小、不放大）
# --------------------------------------------------------------------------------------
class TestVolScaleStake(unittest.TestCase):
    def test_normal_scaling(self):
        sigma = 0.02
        stake, scale = EMA.vol_scale_stake(sigma, 4.0)
        self.assertAlmostEqual(scale, EMA.VOL_TARGET / sigma)
        self.assertAlmostEqual(stake, 4.0 * (EMA.VOL_TARGET / sigma))
        self.assertLess(scale, 1.0)          # 波动率高于目标 → 缩仓
        self.assertGreater(scale, EMA.VOL_SCALE_MIN)

    def test_target_point_scale_is_one(self):
        stake, scale = EMA.vol_scale_stake(EMA.VOL_TARGET, 4.0)
        self.assertEqual(scale, 1.0)
        self.assertEqual(stake, 4.0)

    def test_invalid_sigma_falls_back(self):
        for sigma in (0, 0.0, -1, -0.5, float("nan")):
            self.assertEqual(EMA.vol_scale_stake(sigma, 4.0), (4.0, 1.0), "sigma=%r" % (sigma,))

    def test_tiny_sigma_capped_at_one(self):
        # 公式是 VOL_TARGET/sigma，σ 极小比值会 >1 → 必须封顶 1.0，绝不放大仓位
        stake, scale = EMA.vol_scale_stake(1e-6, 4.0)
        self.assertEqual(scale, EMA.VOL_SCALE_MAX)
        self.assertEqual(stake, 4.0)

    def test_huge_sigma_floored_at_min(self):
        for sigma in (0.5, 1.0, float("inf")):
            stake, scale = EMA.vol_scale_stake(sigma, 4.0)
            self.assertEqual(scale, EMA.VOL_SCALE_MIN, "sigma=%r" % (sigma,))
            self.assertEqual(stake, 4.0 * EMA.VOL_SCALE_MIN)

    def test_non_numeric_input_falls_back(self):
        for sigma in (None, "bad", {}, [], object()):
            self.assertEqual(EMA.vol_scale_stake(sigma, 4.0), (4.0, 1.0), "sigma=%r" % (sigma,))

    def test_proposed_stake_passthrough(self):
        self.assertEqual(EMA.vol_scale_stake(0.02, 2.5), (2.5 * (EMA.VOL_TARGET / 0.02),
                                                          EMA.VOL_TARGET / 0.02))


# --------------------------------------------------------------------------------------
# 2) _halt_threshold：相对峰值 25% 与绝对下限 6.00U 取更严者
# --------------------------------------------------------------------------------------
class TestHaltThreshold(unittest.TestCase):
    """断言用**硬编码绝对值**，不得引用被测常量。

    审查 REV-3（第二轮）：原写法的 expected 用 `EMA.PEAK_DD_HALT_FLOOR` / `EMA.MONTHLY_LOSS_HALT`
    自指，常量改成本身后测试仍"恰好"通过（同义反复），等于没测。这里改为字面量，
    并额外断言常量当前值，使"常量被改"本身变成红灯。
    """

    def setUp(self):
        self.s = EMA.EmaBreakout.__new__(EMA.EmaBreakout)

    def test_frozen_constant_values(self):
        """冻结口径的锚：常量被改动即失败（防同义反复测试复活）。"""
        self.assertEqual(EMA.PEAK_DD_HALT_FLOOR, 6.00)
        self.assertEqual(EMA.PEAK_DD_HALT_RATIO, 0.25)
        self.assertEqual(EMA.MONTHLY_LOSS_HALT, 3.50)
        self.assertEqual(EMA.STOPLOSS_PCT, 0.03)
        self.assertEqual(EMA.MAX_STAKE_USDT, 4.00)

    def test_small_equity_uses_absolute_floor(self):
        for peak in (0, 10, 20, 24):
            self.assertEqual(self.s._halt_threshold(peak), 6.00, "peak=%r" % peak)

    def test_large_equity_uses_ratio(self):
        self.assertEqual(self.s._halt_threshold(40), 10.0)
        self.assertEqual(self.s._halt_threshold(100), 25.0)

    def test_negative_peak_uses_absolute_value(self):
        self.assertEqual(self.s._halt_threshold(-40), 10.0)
        self.assertEqual(self.s._halt_threshold(-10), 6.00)

    def test_boundary_where_ratio_overtakes_floor(self):
        # 6.00 / 0.25 = 24.0 是分界点：<=24 走绝对下限，>24 走比例
        self.assertEqual(self.s._halt_threshold(24.0), 6.00)
        self.assertGreater(self.s._halt_threshold(24.1), 6.00)


# --------------------------------------------------------------------------------------
# 3) 复位凭据 + 熔断事件：_read_reset_credential / _ensure_halt_event / _try_reset
# --------------------------------------------------------------------------------------
class TestResetCredentialAndEvents(_RiskCase):
    def test_missing_empty_or_blank_credential_is_none(self):
        s = self.strategy()
        self.assertIsNone(s._read_reset_credential())          # 文件缺失
        self.write_flag("")
        self.assertIsNone(s._read_reset_credential())          # 空文件
        self.write_flag("  \n\t\n ")
        self.assertIsNone(s._read_reset_credential())          # 纯空白

    def test_json_dict_credential(self):
        s = self.strategy()
        self.write_flag(json.dumps({"halt_id": "abc123", "operator": "ops", "reason": "手工复位"}))
        cred = s._read_reset_credential()
        self.assertEqual(cred["halt_id"], "abc123")
        self.assertEqual(cred["operator"], "ops")

    def test_non_dict_json_falls_through_to_none(self):
        s = self.strategy()
        self.write_flag("[]")
        self.assertIsNone(s._read_reset_credential())

    def test_key_value_lines_with_spaces_and_equals_in_value(self):
        s = self.strategy()
        self.write_flag("halt_id = h1\noperator = ops\nreason = a=b 的说明\n")
        cred = s._read_reset_credential()
        self.assertEqual(cred["halt_id"], "h1")
        self.assertEqual(cred["operator"], "ops")
        self.assertEqual(cred["reason"], "a=b 的说明")

    def test_ensure_halt_event_is_idempotent(self):
        s = self.strategy()
        st = {"equity": 90.0, "peak": 100.0, "drawdown": 10.0}
        first = s._ensure_halt_event(st, "peak_drawdown_halt", 6.0)
        second = s._ensure_halt_event(st, "peak_drawdown_halt", 6.0)
        self.assertEqual(first, second)
        evs = self.events()
        self.assertEqual(len([e for e in evs if e["event"] == "halt"]), 1)
        self.assertEqual(self.state()["open_halt_id"],
                         first)

    def test_try_reset_requires_matching_halt_id(self):
        s = self.strategy()
        st = {"equity": 90.0, "peak": 100.0, "drawdown": 10.0}
        hid = s._ensure_halt_event(st, "peak_drawdown_halt", 6.0)
        self.assertFalse(s._try_reset(st), "缺复位文件必须拒绝")
        self.write_flag(json.dumps({"halt_id": "not-the-one"}))
        self.assertFalse(s._try_reset(st), "halt_id 不匹配必须拒绝")
        self.write_flag(json.dumps({"halt_id": hid, "operator": "ops", "reason": "人工确认"}))
        self.assertTrue(s._try_reset(st))
        evs = self.events()
        resets = [e for e in evs if e["event"] == "reset"]
        self.assertEqual(len(resets), 1)
        self.assertEqual(resets[0]["halt_id"], hid)
        state = self.state()
        self.assertIsNone(state["open_halt_id"])
        for key in ("high_water", "day_open", "month_open"):
            self.assertEqual(state[key], 90.0)
        self.assertFalse(s._try_reset(st), "凭据已一次性消费，二次调用必须失败")


# --------------------------------------------------------------------------------------
# 4) _brake_decision：三态与优先级（峰值回撤 > 月亏损），异常一律 fail-closed
# --------------------------------------------------------------------------------------
class TestBrakeDecision(_RiskCase):
    def test_ok_when_below_thresholds(self):
        s = self.strategy()
        self.assertEqual(s._brake_decision({"peak": 100.0, "drawdown": 0.0, "month_pnl": 0.0}),
                         ("ok", None, None))

    def test_peak_drawdown_triggers_halt(self):
        s = self.strategy()
        st = {"peak": 100.0, "drawdown": 25.0, "month_pnl": 0.0}
        action, reason, detail = s._brake_decision(st)
        self.assertEqual((action, reason, detail), ("halt", "peak_drawdown_halt", 25.0))
        self.assertEqual([e["event"] for e in self.events()], ["halt"])

    def test_monthly_loss_triggers_halt(self):
        s = self.strategy()
        # 字面量 -3.50（不是 -EMA.MONTHLY_LOSS_HALT）：常量被改必须变红
        st = {"peak": 100.0, "drawdown": 0.0, "month_pnl": -3.50}
        action, reason, detail = s._brake_decision(st)
        self.assertEqual((action, reason, detail), ("halt", "monthly_loss_halt", -3.50))
        self.assertEqual([e["event"] for e in self.events()], ["halt"])

    def test_monthly_loss_threshold_boundary(self):
        """刚好到线触发，差一点都不触发（防阈值被静默放宽）。"""
        s = self.strategy()
        self.assertEqual(s._brake_decision({"peak": 1000.0, "drawdown": 0.0,
                                            "month_pnl": -3.49})[0], "ok")
        self.assertEqual(s._brake_decision({"peak": 1000.0, "drawdown": 0.0,
                                            "month_pnl": -3.50})[0], "halt")
        self.assertEqual(s._brake_decision({"peak": 1000.0, "drawdown": 0.0,
                                            "month_pnl": -9.99})[0], "halt")

    def test_peak_drawdown_wins_over_monthly_loss(self):
        s = self.strategy()
        st = {"peak": 100.0, "drawdown": 25.0, "month_pnl": -50.0}
        action, reason, _detail = s._brake_decision(st)
        self.assertEqual(action, "halt")
        self.assertEqual(reason, "peak_drawdown_halt", "双触线时必须优先报峰值回撤")

    def test_matching_credential_yields_halt_reset(self):
        s = self.strategy()
        st = {"peak": 100.0, "drawdown": 25.0, "month_pnl": 0.0}
        s._ensure_halt_event(st, "peak_drawdown_halt", 25.0)
        hid = self.state()["open_halt_id"]
        self.write_flag(json.dumps({"halt_id": hid, "operator": "ops"}))
        action, reason, detail = s._brake_decision(st)
        self.assertEqual((action, reason, detail), ("halt_reset", "peak_drawdown_halt_reset", 25.0))

        # 月亏损分支同样支持复位
        st2 = {"peak": 100.0, "drawdown": 0.0, "month_pnl": -10.0}
        hid2 = s._ensure_halt_event(st2, "monthly_loss_halt", 3.50)
        self.write_flag(json.dumps({"halt_id": hid2}))
        self.assertEqual(s._brake_decision(st2)[:2], ("halt_reset", "monthly_loss_halt_reset"))

    def test_corrupt_state_file_fails_closed(self):
        s = self.strategy()
        with open(self.state_path, "w", encoding="utf-8") as fh:
            fh.write("{ 这不是 JSON")
        st = {"peak": 100.0, "drawdown": 25.0, "month_pnl": 0.0}
        action, reason, detail = s._brake_decision(st)
        self.assertEqual((action, reason, detail), ("halt", "peak_drawdown_halt", 25.0),
                         "风控状态损坏时绝不放行")

    def test_corrupt_state_fails_closed_on_monthly_branch(self):
        s = self.strategy()
        with open(self.state_path, "w", encoding="utf-8") as fh:
            fh.write("not json at all")
        st = {"peak": 100.0, "drawdown": 0.0, "month_pnl": -10.0}
        action, reason, _detail = s._brake_decision(st)
        self.assertEqual((action, reason), ("halt", "monthly_loss_halt"))


# --------------------------------------------------------------------------------------
# 5) _equity_view / _open_unrealized：含浮亏权益（§7.2.2）
# --------------------------------------------------------------------------------------
class TestEquityView(_RiskCase):
    def test_backtest_runmode_returns_none(self):
        s = self.strategy(runmode="backtest", wallets=_Wallet(100.0))
        self.assertIsNone(s._equity_view(datetime.now(timezone.utc), []))

    def test_missing_wallets_returns_none(self):
        s = self.strategy(runmode="dry_run", wallets=None)
        self.assertIsNone(s._equity_view(datetime.now(timezone.utc), []))

    def test_dry_run_computes_equity_and_persists(self):
        s = self.strategy(runmode="dry_run", wallets=_Wallet(100.0),
                          frames={"BTC/USDT": _Frame(close=110.0)})
        trades = [_Trade(pair="BTC/USDT", profit_rate=1.5)]
        s.config = {"dry_run_wallet": 100.0}
        now = datetime(2026, 11, 30, 12, 0, tzinfo=timezone.utc)
        view = s._equity_view(now, trades)
        self.assertEqual(view["equity"], 101.5)            # 100 + 未实现 1.5
        self.assertEqual(view["unrealized"], 1.5)
        self.assertEqual(view["high_water"], 101.5)
        self.assertEqual(view["drawdown"], 0.0)
        self.assertEqual(view["dd_ratio"], 0.0)
        self.assertEqual(view["starting_equity"], 100.0)
        self.assertEqual(view["cum_pnl"], 1.5)
        # 当日/当月基准在首日首次运行时就是当时的权益，所以首笔 day_pnl 必为 0
        self.assertEqual(view["day_pnl"], 0.0)
        self.assertEqual(view["month_pnl"], 0.0)
        state = self.state()
        self.assertEqual(state["day"], "2026-11-30")
        self.assertEqual(state["month"], "2026-11")
        self.assertEqual(state["high_water"], 101.5)
        self.assertEqual(state["day_open"], 101.5, "首日基准 = 当日首次权益")
        self.assertEqual(state["starting_equity"], 100.0)

    def test_high_water_is_monotonic_and_dd_ratio_correct(self):
        now = datetime(2026, 11, 30, 12, 0, tzinfo=timezone.utc)
        s = self.strategy(runmode="dry_run", wallets=_Wallet(100.0),
                          frames={"BTC/USDT": _Frame(close=110.0)})
        s.config = {"dry_run_wallet": 100.0}
        s._equity_view(now, [_Trade(pair="BTC/USDT", profit_rate=1.5)])
        # 权益回落到 98（钱包 100 + 未实现 -2）：高水位不下降，回撤与 dd_ratio 按高水位算
        s.wallets = _Wallet(100.0)
        view = s._equity_view(now + timedelta(hours=4),
                              [_Trade(pair="BTC/USDT", profit_rate=-2.0)])
        self.assertEqual(view["equity"], 98.0)
        self.assertEqual(view["high_water"], 101.5, "高水位必须单调不减")
        self.assertAlmostEqual(view["drawdown"], 101.5 - 98.0)
        self.assertAlmostEqual(view["dd_ratio"], (101.5 - 98.0) / 101.5)
        self.assertAlmostEqual(view["day_pnl"], 98.0 - 101.5)

    def test_day_benchmark_refreshes_across_midnight_same_month(self):
        s = self.strategy(runmode="dry_run", wallets=_Wallet(100.0), frames={})
        s.config = {"dry_run_wallet": 100.0}
        s._equity_view(datetime(2026, 11, 30, 12, 0, tzinfo=timezone.utc), [])
        s.wallets = _Wallet(102.0)
        view = s._equity_view(datetime(2026, 11, 30, 16, 0, tzinfo=timezone.utc), [])
        self.assertAlmostEqual(view["day_pnl"], 2.0)
        self.assertAlmostEqual(view["month_pnl"], 2.0)
        # 跨日不跨月：day_open 重置为新权益，month_open 保留
        nxt = s._equity_view(datetime(2026, 12, 1, 0, 30, tzinfo=timezone.utc), [],)
        self.assertAlmostEqual(nxt["day_pnl"], 0.0, "跨日后 day_open 重置")
        self.assertAlmostEqual(nxt["month_pnl"], 0.0, "跨月后 month_open 也重置")
        state = self.state()
        self.assertEqual(state["day"], "2026-12-01")
        self.assertEqual(state["month"], "2026-12")

    def test_month_benchmark_survives_day_rollover_within_month(self):
        s = self.strategy(runmode="dry_run", wallets=_Wallet(100.0), frames={})
        s.config = {"dry_run_wallet": 100.0}
        s._equity_view(datetime(2026, 11, 29, 12, 0, tzinfo=timezone.utc), [])
        s.wallets = _Wallet(97.0)
        view = s._equity_view(datetime(2026, 11, 30, 8, 0, tzinfo=timezone.utc), [])
        self.assertAlmostEqual(view["day_pnl"], 0.0, "新的一天从当日权益重新起算")
        self.assertAlmostEqual(view["month_pnl"], 97.0 - 100.0, "月基准仍是月初权益")
        state = self.state()
        self.assertEqual(state["day"], "2026-11-30")
        self.assertEqual(state["month"], "2026-11")

    def test_missing_latest_candle_raises(self):
        s = self.strategy(runmode="dry_run", wallets=_Wallet(100.0), frames={})
        s.config = {"dry_run_wallet": 100.0}
        with self.assertRaises(ValueError):
            s._equity_view(datetime.now(timezone.utc), [_Trade(pair="BTC/USDT")])

    def test_open_unrealized_skips_closed_trades(self):
        s = self.strategy(frames={"BTC/USDT": _Frame(close=100.0)})
        trades = [_Trade(pair="BTC/USDT", is_open=False, profit_rate=9.9),
                  _Trade(pair="BTC/USDT", is_open=True, profit_rate=1.25)]
        self.assertEqual(s._open_unrealized(trades), 1.25)

    def test_equity_view_preserves_open_halt_id_and_allows_reset(self):
        """P0-1 回归：带 wallets 的 _risk_state/_equity_view 不得覆盖 open_halt_id，否则 HALT_RESET 死锁。"""
        now = datetime(2026, 11, 30, 12, 0, tzinfo=timezone.utc)
        s = self.strategy(runmode="dry_run", wallets=_Wallet(100.0), frames={})
        s.config = {"dry_run_wallet": 100.0}
        s._trades = lambda: []
        # 先在 100U 权益下建立 high_water，再跌至 70U 触发峰值回撤熔断并落盘 open_halt_id
        s._risk_state(now - timedelta(minutes=10))
        s.wallets = _Wallet(70.0)
        st_halt = s._risk_state(now)
        action0, reason0, _ = s._brake_decision(st_halt)
        self.assertEqual((action0, reason0), ("halt", "peak_drawdown_halt"))
        hid = self.state()["open_halt_id"]
        self.assertTrue(hid)
        # 再跑多次 _risk_state（模拟 bot_loop_start + custom_stake_amount 周期）
        st1 = s._risk_state(now + timedelta(minutes=5))
        st2 = s._risk_state(now + timedelta(minutes=10))
        self.assertEqual(self.state()["open_halt_id"], hid)
        self.assertEqual(st2["drawdown"], st1["drawdown"])
        # 写入 HALT_RESET 凭据应一次成功复位，且消费后 flag 文件被清除
        self.write_flag(json.dumps({"halt_id": hid, "operator": "ops", "reason": "P0-1 verify"}))
        action, reason, _ = s._brake_decision(st2)
        self.assertEqual((action, reason), ("halt_reset", "peak_drawdown_halt_reset"))
        self.assertIsNone(self.state()["open_halt_id"])
        self.assertFalse(os.path.exists(self.flag), "HALT_RESET 凭据消费后必须清除")
        # 验证 reset 事件明确区分 high_water 与 inception_cum_pnl
        resets = [e for e in self.events() if e["event"] == "reset"]
        self.assertEqual(resets[-1]["counters"]["high_water"], "reset_to_equity")

    def test_persisted_halt_blocks_even_after_recovery_and_nan_rate_fails_closed(self):
        s = self.strategy(runmode="dry_run", frames={"BTC/USDT": _Frame([100.0, 102.0])})
        hid = s._ensure_halt_event({"equity": 70.0, "peak": 100.0, "drawdown": 30.0}, "peak_drawdown_halt", 25.0)
        self.assertTrue(hid)
        # 权益回升或跨月归零时，只要未消费有效 HALT_RESET，不得自行放行
        recovered = {"equity": 105.0, "peak": 100.0, "drawdown": 0.0, "month_pnl": 0.0}
        action, reason, _ = s._brake_decision(recovered)
        self.assertEqual((action, reason), ("halt", "peak_drawdown_halt"))
        # NaN / 非正成交价在偏离检查中必须 fail-closed
        self.assertFalse(s._entry_deviation_ok("BTC/USDT", float("nan")))
        self.assertFalse(s._entry_deviation_ok("BTC/USDT", -1.0))

    def test_entry_deviation_uses_latest_closed_bar_and_fails_closed(self):
        """P0-2 回归：使用 iloc[-1]（最新收盘根）算偏离，且缺失 K 线时在实盘/dry_run 下 fail-closed。"""
        # 突破前一根 (iloc[-2])=100，最新信号收盘根 (iloc[-1])=105（强突破 +5%），现价 105.05（偏离 +0.048%）
        s = self.strategy(runmode="dry_run", frames={"BTC/USDT": _Frame(close=[100.0, 105.0])})
        self.assertTrue(s._entry_deviation_ok("BTC/USDT", 105.05), "强突破后按最新收盘根算偏离不得误拒")
        self.assertFalse(s._entry_deviation_ok("BTC/USDT", 106.0), "偏离最新收盘 >0.2% 必须拒绝")
        # 缺失 K 线时 fail-closed（dry_run 拒绝；backtest 跳过）
        s_miss = self.strategy(runmode="dry_run", frames={})
        self.assertFalse(s_miss._entry_deviation_ok("BTC/USDT", 105.0))
        self.assertFalse(s_miss._data_sanity("BTC/USDT", datetime.now(timezone.utc))[0])
        s_bt = self.strategy(runmode="backtest", frames={})
        self.assertTrue(s_bt._entry_deviation_ok("BTC/USDT", 105.0))

    def test_custom_exit_handles_mixed_naive_and_aware_datetimes(self):
        s = self.strategy()
        t_naive = _Trade(open_date_utc=datetime(2026, 11, 1, 0, 0))  # naive
        now_aware = datetime(2026, 11, 8, 0, 0, tzinfo=timezone.utc)
        self.assertEqual(s.custom_exit("BTC/USDT", t_naive, now_aware, 100.0, 0.01), "max_hold_7d")

    def test_vol_scaled_logging_only_when_shrunk(self):
        ledger_p = os.path.join(self._tmp.name, "decisions.jsonl")
        old_lp = EMA.LEDGER_PATH
        EMA.LEDGER_PATH = ledger_p
        try:
            # sigma == VOL_TARGET -> scale == 1.0 -> 不应记 vol_scale_applied
            s1 = self.strategy(runmode="dry_run", wallets=_Wallet(100.0),
                               frames={"BTC/USDT": _Frame(close=[100.0, 100.0], g_vol=[EMA.VOL_TARGET, EMA.VOL_TARGET])})
            s1._trades = lambda: []
            s1.config = {"dry_run_wallet": 100.0}
            stake1 = s1.custom_stake_amount("BTC/USDT", datetime.now(timezone.utc), 100.0, 4.0, 1.0, 10.0, 1.0, None, "long")
            self.assertEqual(stake1, 4.0)
            self.assertFalse(os.path.exists(ledger_p))

            # sigma == 0.029372 -> scale ~ 0.5 -> 应记 vol_scale_applied
            s2 = self.strategy(runmode="dry_run", wallets=_Wallet(100.0),
                               frames={"BTC/USDT": _Frame(close=[100.0, 100.0], g_vol=[0.03, 0.03])})
            s2._trades = lambda: []
            s2.config = {"dry_run_wallet": 100.0}
            stake2 = s2.custom_stake_amount("BTC/USDT", datetime.now(timezone.utc), 100.0, 4.0, 1.0, 10.0, 1.0, None, "long")
            self.assertLess(stake2, 4.0)
            recs = [json.loads(ln) for ln in open(ledger_p, encoding="utf-8")]
            self.assertEqual(recs[0]["reason"], "vol_scale_applied")
        finally:
            EMA.LEDGER_PATH = old_lp


if __name__ == "__main__":
    unittest.main(verbosity=2, warnings="ignore")
