"""回归：关键产物缺失时看板不得伪造健康态。

依据 docs/audit/2026-11-24_架构审计四份证据.md 隐患 C——采集链断掉时曾经 p5=PASS / digest=HEALTHY /
audit=PASSED 全绿。本测试把 reports 路径指到空目录，要求返回 UNKNOWN + stale + missing。
"""
import os
import sys
import tempfile
import unittest
from pathlib import Path

HERE = Path(__file__).resolve()
CANDIDATES = (
    HERE.parents[2] / "webui" / "server.py",   # 仓库布局：deploy/tests/test_x.py -> <repo>/webui
    HERE.parents[3] / "webui" / "server.py",   # PRIMARY 布局：/srv/ft-dryrun/ops/tests -> /srv/webui
)
SERVER = next((p for p in CANDIDATES if p.is_file()), None)

_PATH_NAMES = (
    "P5_PATH", "RISK_PATH", "FREEZE_PATH", "AUDIT_PATH", "DIGEST_PATH", "ALERTS_PATH",
    "P5_PROGRESS_PATH", "HOST_SNAP_PATH", "DRIFT_PATH", "FARM_GAPS_PATH", "PROPOSE_PATH",
    "SIGNAL_LEDGER_PATH", "INTEL_PATH", "DECISIONS_PATH", "TRADE_REVIEW_PATH", "CHANGES_PATH",
)


@unittest.skipIf(SERVER is None, "webui/server.py 不在候选路径（容器或精简部署）")
class MissingArtifactTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        sys.path.insert(0, str(SERVER.parent))
        import server  # noqa: E402
        cls.S = server

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.saved = {}
        S = self.S
        self.saved["FT_ROOT"] = S.FT_ROOT
        self.saved["DB_PATH"] = S.DB_PATH
        S.FT_ROOT = self.tmp.name
        S.DB_PATH = os.path.join(self.tmp.name, "missing.db")
        for name in _PATH_NAMES:
            self.saved[name] = getattr(S, name)
            setattr(S, name, os.path.join(self.tmp.name, "missing_" + name))
        # 打成离线：测试不连真引擎（只读调用也不该在单测里发生）
        self.saved["ft_get"] = S.ft_get
        S.ft_get = lambda *a, **kw: {"error": "offline"}

    def tearDown(self):
        for name, value in self.saved.items():
            setattr(self.S, name, value)

    def payload(self):
        return self.S.build_status_payload(False, 0)

    def test_missing_artifacts_are_unknown_not_pass(self):
        d = self.payload()
        self.assertEqual(d["p5"]["status"], "UNKNOWN")
        self.assertTrue(d["p5"]["stale"])
        self.assertEqual(d["digest"]["status"], "UNKNOWN")
        self.assertEqual(d["audit"]["status"], "UNKNOWN")
        self.assertEqual(
            sorted(d["missing_inputs"]),
            ["data_audit.json", "digest_last.json", "p5_status.json"],
        )
        self.assertIsNone(d["audit"]["max_lag_hours"])
        self.assertIsNone(d["audit"]["gaps_count"])
        self.assertIsNone(d["p5"]["drift_detected"])

    def test_mock_mode_keeps_demo_values(self):
        d = self.S.build_status_payload(True, 0)
        self.assertEqual(d["p5"]["status"], "PASS")
        self.assertEqual(d["digest"]["status"], "HEALTHY")
        self.assertEqual(d["missing_inputs"], [])
        self.assertEqual(d["balance"]["starting_balance"], 10000.0)
        self.assertAlmostEqual(
            d["balance"]["total"],
            d["balance"]["free"] + d["balance"]["used"],
            places=4,
        )

    def test_server_ctx_lazy_db_timeout_and_500_handler(self):
        import http.client
        import json
        import threading
        from unittest.mock import patch

        self.assertEqual(self.S.Handler.timeout, 15)

        fake_h = type("_Req", (), {"path": "/api/healthz"})()
        with patch.object(self.S.loaders, "live_trades_count", side_effect=AssertionError("healthz 不得触库")):
            ctx = self.S.Ctx(fake_h)
            self.assertEqual(ctx.live_cnt, 0)

        srv = self.S.ThreadingHTTPServer(("127.0.0.1", 0), self.S.Handler)
        t = threading.Thread(target=srv.serve_forever, daemon=True)
        t.start()
        self.addCleanup(srv.server_close)
        self.addCleanup(srv.shutdown)

        c = http.client.HTTPConnection("127.0.0.1", srv.server_port, timeout=5)
        c.request("HEAD", "/favicon.ico")
        r = c.getresponse()
        self.assertEqual(r.status, 200)
        self.assertEqual(r.getheader("Content-Type"), "image/svg+xml")
        self.assertEqual(r.read(), b"")
        c.close()

        with patch.dict(self.S.ROUTES, {"/api/healthz": lambda _ctx: (_ for _ in ()).throw(RuntimeError("boom"))}):
            c2 = http.client.HTTPConnection("127.0.0.1", srv.server_port, timeout=5)
            c2.request("GET", "/api/healthz")
            r2 = c2.getresponse()
            self.assertEqual(r2.status, 500)
            self.assertEqual(json.loads(r2.read().decode("utf-8"))["error"], "internal_server_error")
            c2.close()

    def test_banner_freeze_summary_handles_missing_and_valid(self):
        import json
        from unittest.mock import patch

        self.assertEqual(self.S._banner_freeze_summary(), "unknown (freeze.json missing)")
        fz_file = os.path.join(self.tmp.name, "freeze.json")
        with open(fz_file, "w", encoding="utf-8") as fh:
            json.dump({"version": "v4.9", "active_strategy": "EmaBreakoutBreadth", "pairs": ["BTC/USDT", "ETH/USDT"], "dry_run_wallet": 1000}, fh)
        with patch.object(self.S.paths, "FREEZE_PATH", fz_file):
            summary = self.S._banner_freeze_summary()
        self.assertIn("v4.9 (EmaBreakoutBreadth)", summary)
        self.assertIn("OKX 2对现货 (1000U)", summary)


if __name__ == "__main__":
    unittest.main(verbosity=2)
