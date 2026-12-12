#!/usr/bin/env python3
"""PREREG-CONC 广度闸门单测（unittest 风格，与既有测试一致）。

覆盖：
1. 25 对里 N 对出信号 → breadth == N；
2. breadth < MIN_SIGNAL_BREADTH → confirm_trade_entry 返回 False；
3. breadth >= 阈值 → 交回基类（monkeypatch 基类判定为 True 验证委托）；
4. dp 抛异常 → breadth 返回 None（fail-open，不得阻塞入场）；
5. MIN_SIGNAL_BREADTH = 1 → 完全旁路，不查 dp。
"""
import unittest

from _paths import add_paths

add_paths()

try:
    import pandas as pd
    HAS_PANDAS = True
except Exception:  # noqa: BLE001
    HAS_PANDAS = False

try:
    import EmaBreakoutBreadth as mod
except ModuleNotFoundError:
    mod = None


class FakeDP:
    def __init__(self, pairs, signal_pairs):
        self._pairs = list(pairs)
        self._signal = set(signal_pairs)

    def current_whitelist(self):
        return list(self._pairs)

    def get_analyzed_dataframe(self, pair, timeframe):
        df = pd.DataFrame({
            "date": [0, 1, 2],
            "enter_long": [0, 0, 1 if pair in self._signal else 0],
        })
        return df, None


def make_strategy(dp, need=3):
    st = mod.EmaBreakoutBreadth.__new__(mod.EmaBreakoutBreadth)
    st.dp = dp
    st.timeframe = "4h"
    st.MIN_SIGNAL_BREADTH = need
    st._log = lambda *a, **k: None
    return st


def call_confirm(st, pair="P0/USDT"):
    return st.confirm_trade_entry(pair=pair, order_type="limit", amount=1.0, rate=1.0,
                                  time_in_force="gtc", current_time=None,
                                  entry_tag="e", side="long")


@unittest.skipUnless(HAS_PANDAS and mod is not None, "需要 pandas 与 EmaBreakoutBreadth（容器/PRIMARY 有，Windows 本地可能无）")
class TestBreadthGate(unittest.TestCase):
    def setUp(self):
        self.pairs = ["P%d/USDT" % i for i in range(25)]

    def test_breadth_counts_signals(self):
        st = make_strategy(FakeDP(self.pairs, self.pairs[:7]))
        self.assertEqual(st._signal_breadth(), 7)

    def test_breadth_zero_when_none_signaling(self):
        st = make_strategy(FakeDP(self.pairs, []))
        self.assertEqual(st._signal_breadth(), 0)

    def test_breadth_none_on_exception(self):
        class BadDP:
            def current_whitelist(self):
                raise RuntimeError("boom")

            def get_analyzed_dataframe(self, pair, tf):
                raise RuntimeError("boom")

        st = make_strategy(BadDP())
        self.assertIsNone(st._signal_breadth())

    def test_gate_blocks_below_threshold(self):
        st = make_strategy(FakeDP(self.pairs, self.pairs[:2]), need=3)
        self.assertFalse(call_confirm(st), "广度 2 < 3 必须拒绝")

    def test_gate_passes_and_delegates(self):
        st = make_strategy(FakeDP(self.pairs, self.pairs[:5]), need=3)
        hit = {"n": 0}
        orig = mod.EmaBreakout.confirm_trade_entry

        def fake_super(self_, **kwargs):
            hit["n"] += 1
            return True

        mod.EmaBreakout.confirm_trade_entry = fake_super
        try:
            ok = call_confirm(st)
        finally:
            mod.EmaBreakout.confirm_trade_entry = orig
        self.assertTrue(ok)
        self.assertEqual(hit["n"], 1, "广度达标必须且只能交回基类一次")

    def test_gate_disabled_when_threshold_one(self):
        class ExplodingDP(FakeDP):
            def current_whitelist(self):
                raise AssertionError("阈值=1 时不应查询 dp")

        st = make_strategy(ExplodingDP(self.pairs, []), need=1)
        orig = mod.EmaBreakout.confirm_trade_entry
        mod.EmaBreakout.confirm_trade_entry = lambda self_, **kw: True
        try:
            self.assertTrue(call_confirm(st))
        finally:
            mod.EmaBreakout.confirm_trade_entry = orig


if __name__ == "__main__":
    unittest.main(verbosity=2)
