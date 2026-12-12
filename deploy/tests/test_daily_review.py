"""Regression checks for freeze isolation, missing evidence and read-only reporting."""
from datetime import datetime, timezone
from contextlib import closing
import hashlib
import json
from pathlib import Path
import sqlite3
import sys
import tempfile
import unittest

# 模块定位：仓库布局 <repo>/deploy/tests/；PRIMARY 布局 /srv/ft-dryrun/ops/tests/
# （2026-11-25 修：原来只认仓库布局，部署到 PRIMARY 后必然 No module named 'daily_review' 而 SKIP）
for _cand in (Path(__file__).resolve().parents[2] / "deploy" / "ops",
              Path(__file__).resolve().parents[1]):
    if (_cand / "daily_review.py").is_file():
        sys.path.insert(0, str(_cand))
        break
from daily_review import build_review, markdown


class ReviewTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        (self.root / "user_data/strategies").mkdir(parents=True)
        (self.root / "reports").mkdir()
        config = self.root / "user_data/config.json"
        strategy = self.root / "user_data/strategies/EmaBreakout.py"
        config.write_text(json.dumps({"dry_run": True, "stake_amount": 4.0}), encoding="utf-8")
        strategy.write_text("# fixture\n", encoding="utf-8")
        self.freeze = {
            "version": "fixture", "frozen_at": "2026-01-01T00:00:00Z",
            "config_sha256": hashlib.sha256(config.read_bytes()).hexdigest(),
            "strategy_sha256": hashlib.sha256(strategy.read_bytes()).hexdigest(),
        }
        (self.root / "freeze.json").write_text(json.dumps(self.freeze), encoding="utf-8")
        self.db = self.root / "user_data/tradesv3.sqlite"
        with closing(sqlite3.connect(self.db)) as con, con:
            con.execute("CREATE TABLE trades (id INTEGER, pair TEXT, is_open INTEGER, "
                        "open_date TEXT, close_date TEXT, close_profit_abs REAL, stake_amount REAL)")
        self.now = datetime(2026, 2, 1, tzinfo=timezone.utc)

    def add_trade(self, ident, opened, closed=None, pnl=None):
        with closing(sqlite3.connect(self.db)) as con, con:
            con.execute("INSERT INTO trades VALUES (?,?,?,?,?,?,?)",
                        (ident, "BTC/USDT", closed is None, opened, closed, pnl, 4.0))

    def test_pre_freeze_entry_cannot_count_even_if_closed_after_freeze(self):
        self.add_trade(1, "2025-12-31", "2026-01-02", 1.0)
        self.add_trade(2, "2026-01-10", "2026-01-11", -0.1)
        self.add_trade(3, "2026-01-12")
        before = hashlib.sha256(self.db.read_bytes()).hexdigest()
        report = build_review(self.root, self.now)
        self.assertEqual(report["excluded_pre_freeze_trades"], 1)
        self.assertEqual(report["periods"]["since_freeze"]["closed_trades"], 1)
        self.assertAlmostEqual(report["periods"]["since_freeze"]["realized_pnl_u"], -0.1)
        self.assertEqual(report["open_trades_in_cohort"], 1)
        self.assertEqual(before, hashlib.sha256(self.db.read_bytes()).hexdigest())

    def test_missing_database_stays_unknown_and_is_not_created(self):
        self.db.unlink()
        report = build_review(self.root, self.now)
        self.assertIsNone(report["periods"]["since_freeze"])
        self.assertIsNone(report["p5_progress"]["closed_trades"])
        self.assertIn("trade_database_unavailable", report["issues"])
        self.assertFalse(self.db.exists())

    def test_missing_ledger_does_not_claim_no_signals(self):
        report = build_review(self.root, self.now)
        self.assertIn("decision_evidence_missing:no_signal_vs_rejection_unknown", report["issues"])
        self.assertIsNone(report["frequency_projection"])
        self.assertIn("NOT_EVALUATED", markdown(report))

    def test_old_snapshot_and_invalid_pnl_are_flagged(self):
        (self.root / "reports/p5_status.json").write_text(json.dumps({
            "generated_at": "2026-01-01T00:00:00Z", "frozen_at": "2025-12-01T00:00:00Z"
        }), encoding="utf-8")
        self.add_trade(1, "2026-01-02", "2026-01-03", None)
        report = build_review(self.root, self.now)
        self.assertIn("invalid_trade:1", report["issues"])
        self.assertIn("p5_snapshot_wrong_freeze", report["issues"])
        self.assertIn("p5_snapshot_stale_or_future", report["issues"])

    def test_utc_window_dedup_preserves_stage_distinction(self):
        ledger = self.root / "user_data/reports/decisions.jsonl"
        ledger.parent.mkdir()
        events = [
            {"ts": "2026-01-31T01:00:00Z", "pair": "BTC/USDT", "stage": "stake", "reason": "accepted"},
            {"ts": "2026-01-31T01:00:30Z", "pair": "BTC/USDT", "stage": "stake", "reason": "accepted"},
            {"ts": "2026-01-31T01:01:00Z", "pair": "BTC/USDT", "stage": "confirm", "reason": "accepted"},
        ]
        ledger.write_text("\n".join(json.dumps(x) for x in events), encoding="utf-8")
        counts = build_review(self.root, self.now)["decisions_7d"]
        self.assertEqual(counts["raw_events"], 3)
        self.assertEqual(counts["deduplicated_stage_reason_counts"], {"accepted": 2})

    def test_thirty_trades_never_become_release_approval(self):
        for ident in range(30):
            self.add_trade(ident, "2026-01-02", "2026-01-03", 0.1)
        report = build_review(self.root, "2026-04-01T00:00:00Z")
        self.assertTrue(report["p5_progress"]["minimum_time_and_count_reached"])
        self.assertEqual(report["p5_progress"]["release_decision"], "NOT_EVALUATED")


if __name__ == "__main__":
    unittest.main()
