#!/usr/bin/env python3
"""WebUI 核心模块边界单测：astrolabe/metrics.py、astrolabe/signals.py 与 auth_gate.py。"""
import base64
import importlib.util
import sys
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

HERE = Path(__file__).resolve()
WEBUI_CANDIDATES = (
    HERE.parents[2] / "webui",
    HERE.parents[3] / "webui",
)
WEBUI_DIR = next((p for p in WEBUI_CANDIDATES if (p / "astrolabe" / "metrics.py").is_file()), None)


def _load_auth_gate():
    p = WEBUI_DIR / "deploy" / "auth_gate.py"
    if not p.is_file():
        p = WEBUI_DIR / "auth_gate.py"
    spec = importlib.util.spec_from_file_location("auth_gate_under_test", str(p))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


@unittest.skipIf(WEBUI_DIR is None, "webui 目录不在候选路径")
class TestMetricsBoundaries(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        if str(WEBUI_DIR) not in sys.path:
            sys.path.insert(0, str(WEBUI_DIR))
        from astrolabe import metrics, signals
        cls.M = metrics
        cls.S = signals

    def test_trade_pnl_priority_and_invalid_fallbacks(self):
        self.assertEqual(self.M._trade_pnl({"close_profit_abs": 0.0, "profit_abs": 5.0}), 0.0)
        self.assertEqual(self.M._trade_pnl({"close_profit_abs": "bad", "profit_abs": "-1.25"}), -1.25)
        self.assertEqual(self.M._trade_pnl({"close_profit_abs": None, "profit_abs": "nan_str"}), 0.0)

    def test_summary_all_wins_all_losses_and_empty(self):
        with patch.object(self.M, "dbq", return_value=[]):
            with patch.object(self.M, "get_trades", return_value=[]):
                s = self.M.get_summary(days=30, mock=False)
                self.assertEqual(s["total"], 0)
                self.assertEqual(s["profit_factor"], 0.0)
                self.assertEqual(s["max_drawdown"], 0.0)

        wins_only = [
            {"pair": "BTC/USDT", "close_date": "2026-11-02 00:00:00", "close_profit_abs": 2.0,
             "stake_amount": 4.0, "fee_open": 0.01, "fee_close": 0.01},
            {"pair": "ETH/USDT", "close_date": "2026-11-01 00:00:00", "close_profit_abs": 1.0,
             "stake_amount": 4.0, "fee_open": 0.01, "fee_close": 0.01},
        ]
        with patch.object(self.M, "dbq", return_value=[{"id": 1}]):
            with patch.object(self.M, "get_trades", return_value=wins_only):
                s = self.M.get_summary(days=30, mock=False)
                self.assertEqual(s["profit_factor"], 99.9)
                self.assertEqual(s["open"], 1)
                self.assertEqual(s["max_drawdown"], 0.0)
                self.assertAlmostEqual(s["total_fees"], 0.04, places=4)

        losses_only = [
            {"pair": "BTC/USDT", "close_date": "2026-11-01 00:00:00", "close_profit_abs": -1.5, "stake_amount": 4.0},
            {"pair": "BTC/USDT", "close_date": "2026-11-02 00:00:00", "close_profit_abs": -0.5, "stake_amount": 4.0},
        ]
        with patch.object(self.M, "dbq", return_value=[]):
            with patch.object(self.M, "get_trades", return_value=losses_only):
                s = self.M.get_summary(days=30, mock=False)
                self.assertEqual(s["profit_factor"], 0.0)
                self.assertEqual(s["max_drawdown"], -2.0)

    def test_daily_equity_pair_stats_and_memo_nesting(self):
        sample = [
            {"pair": "SOL/USDT", "close_date": "2026-11-02 04:00:00", "close_profit_abs": -1.0,
             "close_profit": -0.025, "stake_amount": 4.0, "fee_open": 0.005, "fee_close": 0.005},
            {"pair": "BTC/USDT", "close_date": "2026-11-01 08:00:00", "close_profit_abs": 2.0,
             "close_profit": 0.05, "stake_amount": 4.0, "fee_open": 0.005, "fee_close": 0.005},
        ]
        calls = {"n": 0}

        def fake_dbq(_sql, _params=()):
            calls["n"] += 1
            return list(sample)

        with patch.object(self.M, "dbq", side_effect=fake_dbq):
            self.M.trades_memo_begin()
            try:
                self.M.trades_memo_begin()
                try:
                    eq = self.M.get_equity_curve(days=30, mock=False)
                    daily = self.M.get_daily_stats(days=30, mock=False)
                    pairs = self.M.get_pair_stats(days=30, mock=False)
                finally:
                    self.M.trades_memo_end()
                self.assertEqual(calls["n"], 1, "bundle 嵌套期内同参数应只查库一次")
            finally:
                self.M.trades_memo_end()

        self.assertEqual([p["cum"] for p in eq], [2.0, 1.0])
        self.assertEqual([d["cum_pnl"] for d in daily], [2.0, 1.0])
        self.assertEqual(pairs[0]["pair"], "BTC/USDT")
        self.assertEqual(pairs[1]["worst_pct"], -2.5)

    def test_normalize_audit_dict_edge_cases(self):
        self.assertEqual(self.M._normalize_audit_dict(None, ["BTC/USDT"]), {})
        norm = self.M._normalize_audit_dict(
            {
                "generated_at": "2026-11-20T00:00:00Z",
                "finding_counts": {"ok": 1, "warn": 2, "fail": 1},
                "pairs": {
                    "BTC/USDT": {"gaps": 1, "lag_hours": 1.25, "tradable_at_stake": True},
                    "ETH/USDT": {"gaps": 2, "lag_hours": 3.5, "tradable_at_stake": False},
                },
            },
            ["BTC/USDT", "ETH/USDT"],
        )
        self.assertEqual(norm["gaps_count"], 3)
        self.assertEqual(norm["anomalies_count"], 3)
        self.assertEqual(norm["max_lag_hours"], 3.5)
        self.assertEqual(norm["tradable_pairs"], 1)


@unittest.skipIf(WEBUI_DIR is None, "webui 目录不在候选路径")
class TestSignalsBoundaries(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        if str(WEBUI_DIR) not in sys.path:
            sys.path.insert(0, str(WEBUI_DIR))
        from astrolabe import signals
        cls.S = signals

    def test_signal_item_states_and_invalid_payloads(self):
        now = datetime(2026, 11, 20, 8, 0, tzinfo=timezone.utc)
        err_item = self.S._signal_item_from_candle_data("BTC/USDT", {"error": "timeout"}, now=now)
        self.assertEqual(err_item["signal"], "error")

        empty_item = self.S._signal_item_from_candle_data("BTC/USDT", {"columns": [], "data": []}, now=now)
        self.assertEqual(empty_item["signal"], "error")

        cols = ["date", "close", "ema20", "ema60", "hh20", "volume"]
        enter = self.S._signal_item_from_candle_data(
            "SOL/USDT", {"columns": cols, "data": [["2026-11-20T04:00:00Z", 105.0, 102.0, 99.0, 104.0, 10.0]]}, now=now
        )
        self.assertEqual(enter["signal"], "enter")
        self.assertEqual(enter["age_hours"], 4.0)
        self.assertLess(enter["gap_pct"], 0)

        zero_vol = self.S._signal_item_from_candle_data(
            "SOL/USDT", {"columns": cols, "data": [["2026-11-20T04:00:00Z", 105.0, 102.0, 99.0, 104.0, 0.0]]}, now=now
        )
        self.assertEqual(zero_vol["signal"], "wait_breakout")

        no_trend = self.S._signal_item_from_candle_data(
            "ETH/USDT", {"columns": cols, "data": [["bad-date", "bad-close", 98.0, 100.0, 105.0, 1.0]]}, now=now
        )
        self.assertEqual(no_trend["signal"], "no_trend")
        self.assertIsNone(no_trend["close"])
        self.assertIsNone(no_trend["age_hours"])

    def test_slice_hist_res_filters_by_days(self):
        now = datetime.now(timezone.utc)
        rows = [
            {"ts": (now - timedelta(days=2)).isoformat(), "traded": True},
            {"ts": (now - timedelta(days=15)).isoformat(), "traded": False},
            {"ts": "not-a-date", "traded": True},
        ]
        out = self.S._slice_hist_res(rows, days=7, engine_start="2026-11-01 00:00 UTC", updated="now")
        self.assertEqual(out["count"], 1)
        self.assertEqual(out["traded_count"], 1)


@unittest.skipIf(WEBUI_DIR is None, "webui 目录不在候选路径")
class TestAuthGateBoundaries(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.AG = _load_auth_gate()

    def test_rate_limiter_block_expiry_and_reset(self):
        lim = self.AG.RateLimiter(max_failures=3, window_sec=60, block_sec=120)
        self.assertEqual(lim.record_failure("1.2.3.4", now=100.0), (False, 0))
        self.assertEqual(lim.record_failure("1.2.3.4", now=110.0), (False, 0))
        blocked, retry = lim.record_failure("1.2.3.4", now=120.0)
        self.assertTrue(blocked)
        self.assertEqual(retry, 120)

        self.assertEqual(lim.is_blocked("1.2.3.4", now=200.0)[0], True)
        self.assertEqual(lim.is_blocked("1.2.3.4", now=240.0), (False, 0))

        lim.record_failure("1.2.3.4", now=300.0)
        lim.record_success("1.2.3.4")
        self.assertEqual(lim.record_failure("1.2.3.4", now=310.0), (False, 0))

    def test_authorized_and_client_key_spoofing_guard(self):
        with patch.object(self.AG, "AUTH_USER", "admin"), patch.object(self.AG, "AUTH_PASS", "s3cr3t"):
            good = "Basic " + base64.b64encode(b"admin:s3cr3t").decode()
            bad = "Basic " + base64.b64encode(b"admin:wrong").decode()
            self.assertTrue(self.AG._authorized(good))
            self.assertFalse(self.AG._authorized(bad))
            self.assertFalse(self.AG._authorized("Bearer abc"))
            self.assertFalse(self.AG._authorized("Basic !!!invalid!!!"))
            self.assertFalse(self.AG._authorized(""))

        h = self.AG.Handler.__new__(self.AG.Handler)
        h.headers = {"CF-Connecting-IP": "9.9.9.9", "X-Forwarded-For": "8.8.8.8, 1.1.1.1"}
        h.client_address = ("127.0.0.1", 12345)
        self.assertEqual(h._client_key(), "9.9.9.9")

        h.headers = {"X-Forwarded-For": "8.8.8.8, 1.1.1.1"}
        self.assertEqual(h._client_key(), "8.8.8.8")

        # 非回环来源不得伪造 CF/XFF 绕过限流键
        h.client_address = ("192.0.2.55", 12345)
        self.assertEqual(h._client_key(), "192.0.2.55")

    def test_auth_gate_dos_and_protocol_hardening(self):
        # 1) 只读网关不暴露 do_POST，且设置了 socket 超时防 Slowloris
        self.assertFalse(hasattr(self.AG.Handler, "do_POST"))
        self.assertEqual(self.AG.Handler.timeout, 15)

        # 2) RateLimiter 在大量唯一 IP 洪泛下必须受 max_keys 上限约束
        lim = self.AG.RateLimiter(max_failures=5, window_sec=60, block_sec=120, max_keys=8)
        for i in range(25):
            lim.record_failure(f"198.51.100.{i}", now=100.0 + i)
        self.assertLessEqual(len(lim._failures) + len(lim._blocked_until), 8)

        # 3) 非 ASCII UTF-8 凭据不得因 compare_digest(str) 抛 TypeError
        with patch.object(self.AG, "AUTH_USER", "管理员"), patch.object(self.AG, "AUTH_PASS", "密码#1"):
            tok = base64.b64encode("管理员:密码#1".encode("utf-8")).decode("ascii")
            self.assertTrue(self.AG._authorized("Basic " + tok))

        # 4) 端到端 HTTP 验证：401 关闭连接、502 不泄密、HEAD 保留 Content-Length
        import http.client
        import threading
        from http.server import BaseHTTPRequestHandler, HTTPServer

        class _Up(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *a):
                pass

            def do_HEAD(self):
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", "123")
                self.end_headers()

        up = HTTPServer(("127.0.0.1", 0), _Up)
        up_t = threading.Thread(target=up.serve_forever, daemon=True)
        up_t.start()
        self.addCleanup(up.server_close)
        self.addCleanup(up.shutdown)

        gate = self.AG.ThreadingHTTPServer(("127.0.0.1", 0), self.AG.Handler)
        gate_t = threading.Thread(target=gate.serve_forever, daemon=True)
        gate_t.start()
        self.addCleanup(gate.server_close)
        self.addCleanup(gate.shutdown)

        with patch.object(self.AG, "AUTH_USER", "u"), \
             patch.object(self.AG, "AUTH_PASS", "p"), \
             patch.object(self.AG, "UPSTREAM_PORT", up.server_port):
            self.AG.LIMITER.record_success("127.0.0.1")
            c = http.client.HTTPConnection("127.0.0.1", gate.server_port, timeout=5)
            c.request("GET", "/api/status")
            r1 = c.getresponse()
            r1.read()
            self.assertEqual(r1.status, 401)
            self.assertEqual(r1.getheader("Connection"), "close")
            c.close()

            hdr = {"Authorization": "Basic " + base64.b64encode(b"u:p").decode()}
            c2 = http.client.HTTPConnection("127.0.0.1", gate.server_port, timeout=5)
            c2.request("HEAD", "/api/status", headers=hdr)
            r2 = c2.getresponse()
            r2.read()
            self.assertEqual(r2.status, 200)
            self.assertEqual(r2.getheader("Content-Length"), "123")
            c2.close()

        # 502 错误不得把内网端口或异常文本回显给客户端
        with patch.object(self.AG, "AUTH_USER", "u"), \
             patch.object(self.AG, "AUTH_PASS", "p"), \
             patch.object(self.AG, "UPSTREAM_PORT", 1):
            self.AG.LIMITER.record_success("127.0.0.1")
            hdr = {"Authorization": "Basic " + base64.b64encode(b"u:p").decode()}
            c3 = http.client.HTTPConnection("127.0.0.1", gate.server_port, timeout=5)
            c3.request("GET", "/api/status", headers=hdr)
            r3 = c3.getresponse()
            body3 = r3.read()
            self.assertEqual(r3.status, 502)
            self.assertEqual(body3, b"502 Bad Gateway\n")
            c3.close()


if __name__ == "__main__":
    unittest.main(verbosity=2)
