#!/usr/bin/env python3
"""ops 分域包、统一 CLI (`python -m ops`) 与拆分纯计算模块单测。"""
import os
import subprocess
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

from _paths import add_paths

add_paths()

HERE = Path(__file__).resolve()
# 同时兼容仓库布局（<repo>/deploy/tests）与主机部署布局（/srv/ft-dryrun/ops/tests）
PKG_ROOT = next(
    (p for p in (HERE.parents[1], HERE.parents[2]) if (p / "ops" / "__main__.py").is_file()),
    HERE.parents[1],
)
if str(PKG_ROOT) not in sys.path:
    sys.path.insert(0, str(PKG_ROOT))

from ops import __main__ as ops_cli  # noqa: E402
from ops.risk import agent_rules, ledger_calc  # noqa: E402
import signal_ledger as sl  # noqa: E402


class TestOpsCliAndPackages(unittest.TestCase):
    def test_resolve_target_and_catalog(self):
        self.assertEqual(ops_cli.resolve_target(["--list"]), ("", []))
        self.assertEqual(ops_cli.resolve_target(["risk", "agent", "--status"]), ("ft_agent", ["--status"]))
        self.assertEqual(ops_cli.resolve_target(["farm:dsr", "--json"]), ("dsr", ["--json"]))
        self.assertEqual(ops_cli.resolve_target(["brief", "--json"]), ("brief_pack", ["--json"]))
        with self.assertRaises(KeyError):
            ops_cli.resolve_target(["risk", "nonexistent-cmd"])
        self.assertEqual(ops_cli.dispatch(["unknown-domain"]), 2)
        self.assertIn("[risk]", ops_cli.format_catalog())
        self.assertIn("[sync]", ops_cli.format_catalog())

    def test_python_dash_m_ops_subprocess(self):
        env = dict(os.environ, PYTHONPATH=str(PKG_ROOT))
        r = subprocess.run(
            [sys.executable, "-m", "ops", "--list"],
            capture_output=True, text=True, env=env, cwd=str(PKG_ROOT), timeout=10,
        )
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("ASTROLABE ops CLI", r.stdout)


class TestSplitPureLogic(unittest.TestCase):
    def test_agent_rules_pure_checks_and_markdown(self):
        now_dt = datetime(2026, 11, 20, 8, 0, tzinfo=timezone.utc)
        ctx = {
            "at": "2026-11-20T08:00:00Z",
            "freeze": {"strategy_sha256": "aaa", "config_sha256": "bbb"},
            "candle_age_api": 2.0,
            "p5": {"generated_at": (now_dt - timedelta(hours=2)).isoformat()},
            "risk_state": {"high_water": 100.0},
            "balance": {"total": 75.0},
            "errors": [],
        }
        drift = agent_rules.check_freeze_hashes(ctx, {"strategy_sha256": "xxx", "config_sha256": "bbb"})
        self.assertEqual([f["code"] for f in drift], ["freeze_drift"])

        health = agent_rules.check_health_metrics(
            ctx, newest_backup_mtime=now_dt.timestamp() - 3600, now_dt=now_dt, now_ts=now_dt.timestamp()
        )
        self.assertEqual([f["code"] for f in health], ["drawdown"])

        md = agent_rules.render_markdown(ctx, health, mode="observe")
        self.assertIn("drawdown", md)

    def test_ledger_calc_aggregation_and_nocap_sync(self):
        trades = [
            {"pair": "BTC/USDT", "open_date": "2026-11-01 00:00:00",
             "close_date": "2026-11-02 00:00:00", "profit_abs": 1.2, "profit_ratio": 0.03, "exit_reason": "roi"},
            {"pair": "BTC/USDT", "open_date": "2026-11-01 08:00:00",
             "close_date": "2026-11-02 04:00:00", "profit_abs": -0.4, "profit_ratio": -0.01, "exit_reason": "stop_loss"},
            {"pair": "ETH/USDT", "open_date": "2026-11-01 04:00:00",
             "close_date": "2026-11-02 02:00:00", "profit_abs": 0.8, "profit_ratio": 0.02, "exit_reason": "roi"},
        ]
        payload, rows = ledger_calc.aggregate_ledger(
            trades, frozen_sha="fsha", nocap_sha="nsha", timerange="20250101-", fee=0.0015
        )
        self.assertEqual(payload["totals"]["signals"], 3)
        self.assertEqual(payload["independent"]["signals"], 2)
        self.assertEqual(payload["independent_global"]["signals"], 1)
        self.assertEqual(payload["audit"]["per_pair_overlap_violations"], 0)
        self.assertEqual(len(rows), 3)

        # 验证解耦后的 EmaBreakout.py 能被 signal_ledger.sync_nocap() 正常生成 NoCap 分析变体
        ema_candidates = (
            PKG_ROOT / "engine" / "EmaBreakout.py",
            Path("/srv/ft-dryrun/user_data/strategies/EmaBreakout.py"),
        )
        ema_src = next((p for p in ema_candidates if p.is_file()), None)
        if ema_src is not None:
            with tempfile.TemporaryDirectory() as td:
                nocap = Path(td) / "EmaBreakoutNoCap.py"
                old_s, old_n = sl.STRAT, sl.NOCAP
                try:
                    sl.STRAT, sl.NOCAP = str(ema_src), str(nocap)
                    sl.sync_nocap()
                    sl.check_nocap()
                    txt = nocap.read_text(encoding="utf-8")
                    self.assertIn("class EmaBreakoutNoCap(", txt)
                    self.assertIn("NO_STAKE_CAP = True", txt)
                finally:
                    sl.STRAT, sl.NOCAP = old_s, old_n


if __name__ == "__main__":
    unittest.main(verbosity=2)
