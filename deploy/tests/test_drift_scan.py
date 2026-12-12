#!/usr/bin/env python3
"""test_drift_scan.py —— Page-Hinkley 因果漂移检测与前视偏差回归单测。"""
import gzip
import json
import os
import sys
import tempfile
import unittest

from _paths import add_paths

add_paths()

import drift_scan as ds  # noqa: E402


class TestDriftScan(unittest.TestCase):
    def test_stationary_positive_series_no_alarm(self):
        xs = [0.02] * (ds.MIN_PH_TRADES + 50)
        res = ds.run_page_hinkley(xs)
        self.assertEqual(res["alarm_indices"], [])
        self.assertTrue(res["armed"])
        self.assertEqual(res["ph_last"], 0.0)

    def test_downward_regime_shift_triggers_alarm(self):
        warm = [0.025] * (ds.MIN_PH_TRADES + 5)
        crash = [-0.025] * 25
        xs = warm + crash
        res = ds.run_page_hinkley(xs)
        self.assertGreaterEqual(len(res["alarm_indices"]), 1)
        self.assertGreaterEqual(res["alarm_indices"][0], len(warm))

    def test_upward_jump_does_not_false_alarm(self):
        xs = [0.005] * ds.MIN_PH_TRADES + [0.08] * 30
        res = ds.run_page_hinkley(xs)
        self.assertEqual(res["alarm_indices"], [])

    def test_causal_prefix_invariance(self):
        prefix = [0.02] * ds.MIN_PH_TRADES + [0.015, 0.01, -0.02, -0.025, 0.018]
        res_short = ds.run_page_hinkley(prefix)
        future = [-0.08] * 40
        res_long = ds.run_page_hinkley(prefix + future)
        early_alarms = [i for i in res_long["alarm_indices"] if i < len(prefix)]
        self.assertEqual(early_alarms, res_short["alarm_indices"])

    def test_hysteresis_rearms_after_recovery(self):
        warm = [0.02] * ds.MIN_PH_TRADES
        drop1 = [-0.03] * 10
        recover = [0.12] * 15
        drop2 = [-0.05] * 15
        res = ds.run_page_hinkley(warm + drop1 + recover + drop2)
        self.assertGreaterEqual(len(res["alarm_indices"]), 2)

    def test_scan_end_to_end_tempdir(self):
        with tempfile.TemporaryDirectory() as tmp:
            src = os.path.join(tmp, "signal_ledger_trades.jsonl.gz")
            out = os.path.join(tmp, "drift_scan.json")
            rows = []
            for i in range(ds.W + ds.MIN_PH_TRADES):
                rows.append({
                    "pair": "BTC/USDT",
                    "open_date": f"2026-01-{(i % 28) + 1:02d} {(i % 6) * 4:02d}:00:00+00:00",
                    "close_date": f"2026-02-{(i % 28) + 1:02d} {(i % 6) * 4:02d}:00:00+00:00",
                    "profit_ratio": 0.02 if i < 25 else -0.03,
                    "independent_global": True,
                })
            with gzip.open(src, "wt", encoding="utf-8") as f:
                for r in rows:
                    f.write(json.dumps(r) + "\n")
            payload = ds.scan(src_path=src, out_path=out)
            self.assertTrue(os.path.isfile(out))
            self.assertIn(f"λ={ds.LAMBDA}", payload["convention"])
            self.assertEqual(payload["n_independent"], len(rows))
            self.assertGreaterEqual(len(payload["ph_alarms"]), 1)


if __name__ == "__main__":
    unittest.main()
