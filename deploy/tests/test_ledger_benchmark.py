#!/usr/bin/env python3
"""test_ledger_benchmark.py —— signal_ledger.py 内基准函数（BTC buy&hold / 白名单等权）单测。

按裁定 5b：benchmark 纯函数直接写在 `deploy/ops/signal_ledger.py` 里（不新建
`ledger_benchmark.py`、不改 `manifest.json`），所以本文件直接 import 那个模块。

守六件事：
  1. 缺目录 / 空目录 → status=unavailable、两条基准为 None（行情已删，这是重启前的常态）；
  2. 手工价格序列 → total_return / max_drawdown / sharpe 精确可复算；
  3. 多对等权 + 1 对缺失 → status=partial、missing_pairs 准确、净值与手算一致；
  4. confirm=0 未收盘行、非法数值行被过滤；
  5. 恒定价格（零波动）→ sharpe 为 None，不除零崩溃；
  6. 与 signal_ledger 的软挂载契约：缺数据时返回降级字典而非抛错。
"""
import csv
import json
import os
import sys
import tempfile
import unittest

from _paths import add_paths

add_paths()

import signal_ledger as sl  # noqa: E402


def write_csv(path, rows, header=None):
    """写一个最小 CSV；rows 为 dict 列表，header 缺省取首行键顺序。"""
    header = header or list(rows[0].keys())
    with open(path, "w", encoding="utf-8", newline="") as fh:
        writer = csv.DictWriter(fh, fieldnames=header)
        writer.writeheader()
        for row in rows:
            writer.writerow(row)


def bars(prices, start_ms=1704067200000, step_ms=4 * 3600 * 1000, confirm="1"):
    """把价格列表摊成 CSV 行（时间戳按 4H 递增，毫秒）。"""
    return [{"ts": start_ms + i * step_ms, "open": p, "high": p, "low": p, "close": p,
             "volume": 1.0, "confirm": confirm} for i, p in enumerate(prices)]


class TestParseTimerange(unittest.TestCase):
    def test_open_ended(self):
        self.assertEqual(sl.parse_timerange("20250101-"), (1735689600000, None))

    def test_closed_interval(self):
        start, end = sl.parse_timerange("20240101-20241231")
        self.assertEqual(start, 1704067200000)
        self.assertEqual(end, 1735603200000)
        self.assertLess(start, end)

    def test_invalid_or_reversed(self):
        for txt in ("", None, "nodash", "bad-20240101", "20240101-notadate"):
            self.assertEqual(sl.parse_timerange(txt), (None, None), "txt=%r" % (txt,))
        self.assertEqual(sl.parse_timerange("20241231-20240101")[1], None, "右端早于左端视为到最新")


class TestSeriesMetrics(unittest.TestCase):
    def test_known_sequence(self):
        # 100 -> 120 -> 90 -> 150：总收益 +50%，最大回撤 (120-90)/120 = 25%
        series = [(i, p) for i, p in enumerate([100.0, 120.0, 90.0, 150.0])]
        m = sl.series_metrics(series)
        self.assertAlmostEqual(m["total_return"], 0.5)
        self.assertAlmostEqual(m["max_drawdown"], 0.25)
        self.assertGreater(m["sharpe"], 0)
        self.assertEqual(m["bars"], 4)
        self.assertEqual((m["start_ts"], m["end_ts"]), (0, 3))

    def test_too_short_returns_none(self):
        self.assertIsNone(sl.series_metrics([]))
        self.assertIsNone(sl.series_metrics([(0, 100.0)]))

    def test_constant_price_has_no_sharpe_and_no_crash(self):
        m = sl.series_metrics([(i, 100.0) for i in range(10)])
        self.assertEqual(m["total_return"], 0.0)
        self.assertEqual(m["max_drawdown"], 0.0)
        self.assertIsNone(m["sharpe"], "零波动必须返回 None，不能除零")

    def test_monotonic_decline(self):
        m = sl.series_metrics([(i, p) for i, p in enumerate([100.0, 80.0, 60.0])])
        self.assertAlmostEqual(m["total_return"], -0.4)
        self.assertAlmostEqual(m["max_drawdown"], 0.4)


class TestLoadCloseSeries(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()

    def tearDown(self):
        self._tmp.cleanup()

    def test_missing_file_returns_empty(self):
        self.assertEqual(sl.load_close_series(os.path.join(self._tmp.name, "nope.csv")), [])

    def test_filters_unconfirmed_and_invalid_rows(self):
        path = os.path.join(self._tmp.name, "BTC-USDT_4H.csv")
        rows = bars([100.0, 110.0, 120.0])
        rows[1]["confirm"] = "0"          # 未收盘 → 丢弃
        rows[2]["close"] = "not-a-number"  # 非法数值 → 丢弃
        write_csv(path, rows)
        self.assertEqual(sl.load_close_series(path), [(rows[0]["ts"], 100.0)])

    def test_empty_or_missing_confirm_value_is_dropped(self):
        """回归：confirm 列存在但值为空/None 时不得当作已确认（审查 REV-2）。"""
        path = os.path.join(self._tmp.name, "E-USDT_4H.csv")
        rows = bars([100.0, 110.0, 120.0])
        rows[1]["confirm"] = ""     # 空串
        rows[2]["confirm"] = None   # None
        write_csv(path, rows)
        self.assertEqual(sl.load_close_series(path), [(rows[0]["ts"], 100.0)])

    def test_confirm_column_absent_means_all_confirmed(self):
        """简化 6 列格式（无 confirm 列）不应被全量丢弃。"""
        path = os.path.join(self._tmp.name, "S-USDT_4H.csv")
        rows = bars([100.0, 110.0])
        write_csv(path, [{k: v for k, v in r.items() if k != "confirm"} for r in rows])
        self.assertEqual([c for _ts, c in sl.load_close_series(path)], [100.0, 110.0])

    def test_real_collector_ts_ms_column_is_read(self):
        """回归 REV-2：collector.py 写的列名是 ts_ms/ts_iso，早期实现只认 ts/date/time
        导致所有真实 CSV 被静默丢弃（benchmark 永远 unavailable）。"""
        fields = ["ts_ms", "ts_iso", "open", "high", "low", "close",
                  "vol_base", "vol_quote", "confirm"]
        path = os.path.join(self._tmp.name, "C-USDT_4H.csv")
        import csv
        with open(path, "w", encoding="utf-8", newline="") as fh:
            w = csv.DictWriter(fh, fieldnames=fields)
            w.writeheader()
            for ts, px in ((1704067200000, 100.0), (1704081600000, 110.0)):
                w.writerow({"ts_ms": ts, "ts_iso": "x", "open": px, "high": px,
                            "low": px, "close": px, "vol_base": 1, "vol_quote": 1,
                            "confirm": "1"})
        self.assertEqual([c for _t, c in sl.load_close_series(path)], [100.0, 110.0])

    def test_filters_non_positive_and_non_finite_close(self):
        path = os.path.join(self._tmp.name, "X-USDT_4H.csv")
        rows = bars([100.0, -5.0, 0.0, 130.0])
        rows[3]["close"] = "inf"
        write_csv(path, rows)
        self.assertEqual(sl.load_close_series(path), [(rows[0]["ts"], 100.0)])

    def test_sorted_and_deduplicated(self):
        path = os.path.join(self._tmp.name, "Y-USDT_4H.csv")
        rows = bars([100.0, 110.0, 120.0])
        write_csv(path, [rows[2], rows[0], rows[1], rows[0]])
        self.assertEqual([c for _ts, c in sl.load_close_series(path)], [100.0, 110.0, 120.0])

    def test_timerange_window_is_applied(self):
        path = os.path.join(self._tmp.name, "Z-USDT_4H.csv")
        rows = bars([1.0, 2.0, 3.0, 4.0, 5.0])
        write_csv(path, rows)
        got = sl.load_close_series(path, rows[1]["ts"], rows[3]["ts"])
        self.assertEqual([c for _ts, c in got], [2.0, 3.0, 4.0])


class TestEqualWeight(unittest.TestCase):
    def test_single_pair_equals_its_own_curve(self):
        series = [(0, 100.0), (1, 110.0), (2, 120.0)]
        curve, partial = sl.build_equal_weight_series({"BTC/USDT": series})
        self.assertEqual(partial, [])
        self.assertEqual([round(v, 6) for _t, v in curve], [1.0, 1.1, 1.2])

    def test_two_pairs_equal_weight_and_locf(self):
        # A: 100 -> 200（+100%）；B: 100 -> 50（-50%）；C 晚一根起（partial coverage）
        a = [(0, 100.0), (1, 200.0), (2, 200.0)]
        b = [(0, 100.0), (1, 50.0), (2, 50.0)]
        c = [(1, 40.0), (2, 80.0)]
        curve, partial = sl.build_equal_weight_series({"A": a, "B": b, "C": c})
        self.assertEqual(partial, ["C"], "晚于全局起点上市的标的必须披露")
        got = {t: v for t, v in curve}
        self.assertAlmostEqual(got[0], 1.0)                       # 只有 A/B：1.0
        # t=1: A 2.0, B 0.5, C 1.0 → 平均 1.1667
        self.assertAlmostEqual(got[1], (2.0 + 0.5 + 1.0) / 3)
        # t=2: A 2.0, B 0.5, C 2.0 → 平均 1.5
        self.assertAlmostEqual(got[2], (2.0 + 0.5 + 2.0) / 3)

    def test_empty_input(self):
        self.assertEqual(sl.build_equal_weight_series({}), ([], []))
        self.assertEqual(sl.build_equal_weight_series({"A": [(0, 1.0)]}), ([], []))


class TestComputeBenchmark(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.dir = self._tmp.name

    def tearDown(self):
        self._tmp.cleanup()

    def test_missing_dir_degrades(self):
        bench = sl.compute_benchmark(["BTC/USDT", "ETH/USDT"], "20250101-",
                                     csv_dir=os.path.join(self.dir, "does-not-exist"))
        self.assertEqual(bench["status"], "unavailable")
        self.assertEqual(bench["reason"], "no_csv_dir")
        self.assertIsNone(bench["btc_buy_hold"])
        self.assertIsNone(bench["equal_weight"])
        self.assertEqual(bench["pairs_loaded"], 0)
        self.assertEqual(bench["missing_pairs"], ["BTC-USDT", "ETH-USDT"])

    def test_empty_dir_degrades(self):
        bench = sl.compute_benchmark(["BTC/USDT"], "20250101-", csv_dir=self.dir)
        self.assertEqual(bench["status"], "unavailable")
        self.assertEqual(bench["reason"], "no_csv_data")
        self.assertIsNone(bench["btc_buy_hold"])
        self.assertIsNone(bench["equal_weight"])

    def test_ok_status_with_all_pairs(self):
        write_csv(os.path.join(self.dir, "BTC-USDT_4H.csv"), bars([100.0, 120.0, 90.0, 150.0]))
        write_csv(os.path.join(self.dir, "ETH-USDT_4H.csv"), bars([50.0, 60.0, 45.0, 75.0]))
        bench = sl.compute_benchmark(["BTC/USDT", "ETH/USDT"], "20240101-", csv_dir=self.dir)
        self.assertEqual(bench["status"], "ok")
        self.assertEqual(bench["pairs_loaded"], 2)
        self.assertEqual(bench["missing_pairs"], [])
        self.assertAlmostEqual(bench["btc_buy_hold"]["total_return"], 0.5)
        self.assertAlmostEqual(bench["equal_weight"]["total_return"], 0.5)
        self.assertEqual(bench["partial_coverage_pairs"], [])

    def test_partial_status_with_one_missing_pair(self):
        write_csv(os.path.join(self.dir, "BTC-USDT_4H.csv"), bars([100.0, 120.0]))
        write_csv(os.path.join(self.dir, "SOL-USDT_4H.csv"), bars([10.0, 10.0]))
        bench = sl.compute_benchmark(["BTC/USDT", "SOL/USDT", "DOGE/USDT"], "20240101-",
                                     csv_dir=self.dir)
        self.assertEqual(bench["status"], "partial")
        self.assertEqual(bench["pairs_loaded"], 2)
        self.assertEqual(bench["missing_pairs"], ["DOGE-USDT"])
        self.assertIsNotNone(bench["btc_buy_hold"])
        self.assertIsNotNone(bench["equal_weight"])

    def test_pair_without_btc_still_computes_equal_weight(self):
        write_csv(os.path.join(self.dir, "ETH-USDT_4H.csv"), bars([100.0, 110.0]))
        bench = sl.compute_benchmark(["ETH/USDT"], "20240101-", csv_dir=self.dir)
        self.assertIsNone(bench["btc_buy_hold"])
        self.assertIsNotNone(bench["equal_weight"])
        self.assertEqual(bench["pairs_loaded"], 1)

    def test_timerange_window_limits_bars(self):
        path = os.path.join(self.dir, "BTC-USDT_4H.csv")
        rows = bars([100.0, 200.0, 300.0, 400.0])
        write_csv(path, rows)
        start = sl._to_ms(rows[1]["ts"])
        bench = sl.compute_benchmark(["BTC/USDT"], "20240101-", csv_dir=self.dir)
        self.assertEqual(bench["btc_buy_hold"]["bars"], 4)
        series = sl.load_close_series(path, start, None)
        self.assertEqual(len(series), 3)

    def test_never_raises_on_garbage(self):
        path = os.path.join(self.dir, "BTC-USDT_4H.csv")
        with open(path, "w", encoding="utf-8") as fh:
            fh.write("total garbage\n\x00\x01")
        bench = sl.compute_benchmark(["BTC/USDT"], "20250101-", csv_dir=self.dir)
        self.assertEqual(bench["status"], "unavailable")
        self.assertIsNotNone(bench["reason"])


class TestSoftMountContract(unittest.TestCase):
    """契约测试：signal_ledger 必须自带基准实现（裁定 5b），且缺数据时返回降级字典而非抛错。"""

    def test_functions_live_in_signal_ledger(self):
        for name in ("parse_timerange", "load_close_series", "series_metrics",
                     "build_equal_weight_series", "compute_benchmark"):
            self.assertTrue(callable(getattr(sl, name, None)), "signal_ledger 缺少 %s" % name)

    def test_declared_unsorted_pairs_are_normalized(self):
        bench = sl.compute_benchmark(["btc/usdt"], "20250101-", csv_dir="/nonexistent-dir-xyz")
        self.assertEqual(bench["missing_pairs"], ["BTC-USDT"])
        self.assertEqual(bench["pairs_requested"], 1)

    def test_benchmark_is_json_serializable(self):
        bench = sl.compute_benchmark(["BTC/USDT"], "20250101-", csv_dir="/nonexistent-dir-xyz")
        self.assertIsInstance(json.dumps(bench, ensure_ascii=False), str)


if __name__ == "__main__":
    unittest.main(verbosity=2)
