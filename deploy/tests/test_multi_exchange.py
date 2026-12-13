#!/usr/bin/env python3
"""test_multi_exchange.py —— 多交易所兼容层、采集/审计/同步/台账/农场与约束回放单测。"""
from __future__ import annotations

import io
import json
import os
import tempfile
import unittest
from unittest.mock import patch

from _paths import REPO_ROOT, add_paths

add_paths()

import collector  # noqa: E402
import data_audit  # noqa: E402
import data_sync  # noqa: E402
import farm_propose  # noqa: E402
import farm_worker  # noqa: E402
import serve_backup  # noqa: E402
import signal_ledger  # noqa: E402
from lib import exchange as ex_lib  # noqa: E402

try:
    import exchange_constraints  # noqa: E402
    import portfolio_alpha  # noqa: E402
    import risk_engine  # noqa: E402
except ImportError:
    exchange_constraints = None
    portfolio_alpha = None
    risk_engine = None


class TestExchangeAdapterLib(unittest.TestCase):
    def test_format_and_resolve_exchange(self):
        self.assertEqual(ex_lib.format_inst_id("BTC/USDT", "okx"), "BTC-USDT")
        self.assertEqual(ex_lib.format_inst_id("BTC/USDT", "binance"), "BTCUSDT")
        self.assertEqual(ex_lib.format_inst_id("ETH-USDT", "bybit"), "ETHUSDT")
        self.assertEqual(ex_lib.csv_stem("BTCUSDT"), "BTC-USDT")
        self.assertEqual(ex_lib.feather_filename("BTC/USDT", "4H"), "BTC_USDT-4h.feather")

        with tempfile.TemporaryDirectory() as td:
            cfg_p = os.path.join(td, "config.json")
            with open(cfg_p, "w", encoding="utf-8") as fh:
                json.dump({"exchange": {"name": "binance"}}, fh)
            with patch.dict(os.environ, {}, clear=False):
                for k in ("ASTROLABE_EXCHANGE", "FT_EXCHANGE", "FREQTRADE__EXCHANGE__NAME"):
                    os.environ.pop(k, None)
                self.assertEqual(ex_lib.resolve_exchange_name(config_path=cfg_p), "binance")
                self.assertEqual(
                    ex_lib.exchange_data_dir(os.path.join(td, "user_data"), exchange="binance"),
                    os.path.join(td, "user_data", "data", "binance"),
                )
            with self.assertRaises(ValueError):
                ex_lib.normalize_exchange("../okx")


class TestCollectorAndAuditMultiExchange(unittest.TestCase):
    def test_collector_binance_and_bybit_normalise_and_collect(self):
        # Binance：仅保留已收盘 K 线（close_time <= now_ms）
        now_ms = 1700014400000
        raw_bn = {
            1700000000000: [1700000000000, "100", "110", "95", "105", "12.5", 1700014399999, "1300"],
            1700014400000: [1700014400000, "105", "108", "104", "106", "1.0", 1700028799999, "106"],
        }
        norm_bn = collector.normalise(raw_bn, exchange="binance", bar="4H", now_ms=now_ms)
        self.assertEqual(list(norm_bn.keys()), [1700000000000])
        self.assertEqual(norm_bn[1700000000000]["vol_quote"], "1300")
        self.assertEqual(norm_bn[1700000000000]["confirm"], "1")

        # Bybit：startTime + step <= now_ms 才视为已收盘
        raw_by = {
            1700000000000: ["1700000000000", "100", "110", "95", "105", "12.5", "1300"],
            1700014400000: ["1700014400000", "105", "108", "104", "106", "1.0", "106"],
        }
        norm_by = collector.normalise(raw_by, exchange="bybit", bar="4H", now_ms=now_ms)
        self.assertEqual(list(norm_by.keys()), [1700000000000])

        # 端到端 mock collect_one（Binance），写标准 BTC-USDT_4H.csv 与带 exchange 标识的快照
        with tempfile.TemporaryDirectory() as td:
            with patch.object(
                collector, "fetch",
                return_value=({1700000000000: raw_bn[1700000000000]}, 1),
            ), patch.object(
                collector, "fetch_instrument_snapshot",
                return_value={"symbols": [{"symbol": "BTCUSDT", "filters": [{"filterType": "NOTIONAL", "minNotional": "5.0"}]}]},
            ):
                rc = collector.collect_one("BTC/USDT", "4H", "2023-01-01", False, 10, 0.0, td, exchange="binance")
            self.assertEqual(rc, 0)
            self.assertTrue(os.path.isfile(os.path.join(td, "data", "BTC-USDT_4H.csv")))
            snaps = os.listdir(os.path.join(td, "meta"))
            self.assertTrue(any(s.startswith("instruments_binance_") for s in snaps))
            # 同一 --home 目录不得混采不同交易所 CSV
            with self.assertRaises(RuntimeError):
                collector.collect_one("BTC/USDT", "4H", "2023-01-01", False, 10, 0.0, td, exchange="okx")

    def test_data_audit_binance_and_bybit_min_notional(self):
        def _mock_binance(url):
            if "ticker/price" in url:
                return {"symbol": "BTCUSDT", "price": "90000.0"}
            if "klines" in url:
                return [[1700000000000, "89000", "90500", "88500", "90000", "10"]]
            if "exchangeInfo" in url:
                return {
                    "symbols": [{
                        "symbol": "BTCUSDT",
                        "filters": [
                            {"filterType": "LOT_SIZE", "minQty": "0.00001"},
                            {"filterType": "NOTIONAL", "minNotional": "5.0"},
                        ],
                    }]
                }
            raise AssertionError(url)

        with patch.object(data_audit, "get", side_effect=_mock_binance):
            info = data_audit.fetch_live_pair_info("BTC", "USDT", "binance")
        self.assertEqual(info["live"], 90000.0)
        self.assertEqual(info["min_notional"], 5.0)
        self.assertAlmostEqual(info["min_qty"], 0.00001)
        self.assertEqual(info["closes"][1700000000000], 90000.0)


class TestOpsPathsMultiExchange(unittest.TestCase):
    def test_data_sync_and_signal_ledger_exchange_paths(self):
        with tempfile.TemporaryDirectory() as td:
            csv_dir = os.path.join(td, "csv")
            udata = os.path.join(td, "user_data")
            os.makedirs(csv_dir)
            with open(os.path.join(csv_dir, "BTC-USDT_4H.csv"), "w", encoding="utf-8") as fh:
                fh.write("ts_ms,open,high,low,close,vol_base\n")
                for i in range(120):
                    fh.write(f"{1700000000000 + i * 14400000},10,11,9,10.5,100\n")

            cfg_p = os.path.join(udata, "config.json")
            os.makedirs(udata, exist_ok=True)
            with open(cfg_p, "w", encoding="utf-8") as fh:
                json.dump({"exchange": {"name": "binance", "pair_whitelist": ["BTC/USDT"]}}, fh)

            written_paths = []

            def fake_writer(rows, path):
                written_paths.append(path)
                os.makedirs(os.path.dirname(path), exist_ok=True)
                with open(path, "wb") as f:
                    f.write(b"BINANCE_FEATHER")
                return len(rows), rows[-1][0]

            bn_dir = os.path.join(udata, "data", "binance")
            summary = data_sync.sync_all(
                csv_dir=csv_dir,
                feather_dir=bn_dir,
                timeframes=("4H",),
                writer=fake_writer,
                exchange="binance",
                config_path=cfg_p,
            )
            self.assertTrue(summary["ok"])
            self.assertEqual(summary["exchange"], "binance")
            self.assertEqual(written_paths, [os.path.join(bn_dir, "BTC_USDT-4h.feather")])

            with patch.object(signal_ledger, "USER", udata):
                fp = signal_ledger.data_fingerprint({"exchange": {"name": "binance", "pair_whitelist": ["BTC/USDT"]}, "timeframe": "4h"})
            self.assertEqual(fp["exchange"], "binance")
            self.assertEqual(fp["pairs"][0]["file"], "BTC_USDT-4h.feather")
            self.assertIn("sha256_16", fp["pairs"][0])

    def test_serve_backup_and_farm_worker_exchange_isolation(self):
        with tempfile.TemporaryDirectory() as td:
            data_root = os.path.join(td, "user_data", "data")
            okx_dir = os.path.join(data_root, "okx")
            bn_dir = os.path.join(data_root, "binance")
            os.makedirs(okx_dir)
            os.makedirs(bn_dir)
            with open(os.path.join(bn_dir, "BTC_USDT-4h.feather"), "wb") as fh:
                fh.write(b"BN_DATA")

            buf = io.BytesIO()
            fake_stdout = type("_Out", (), {"buffer": buf})()
            with patch.object(serve_backup, "DATA_DIR", okx_dir), \
                 patch.object(serve_backup, "DATA_ROOT", data_root), \
                 patch.object(serve_backup.sys, "stdin", io.StringIO(json.dumps({"action": "fetch_data", "exchange": "binance", "name": "BTC_USDT-4h.feather"}))), \
                 patch.object(serve_backup.sys, "stdout", fake_stdout):
                serve_backup.main()
            self.assertEqual(buf.getvalue(), b"BN_DATA")

            # 非法交易所标识必须被拒绝
            with patch.object(serve_backup.sys, "stdin", io.StringIO(json.dumps({"action": "fetch_data", "exchange": "../etc", "name": "BTC_USDT-4h.feather"}))):
                with self.assertRaises(SystemExit):
                    serve_backup.main()

        self.assertEqual(farm_worker._resolve_task_exchange({"exchange": "Binance"}), "binance")
        self.assertEqual(farm_worker._resolve_task_exchange({"config": {"exchange": {"name": "bybit"}}}), "bybit")

        with tempfile.TemporaryDirectory() as td:
            bn_dir = os.path.join(td, "user_data", "data", "binance")
            os.makedirs(bn_dir, exist_ok=True)
            with open(os.path.join(bn_dir, "BTC_USDT-4h.feather"), "wb") as fh:
                fh.write(b"F")
            with patch.object(farm_propose, "ROOT", td):
                ok, reason, norm = farm_propose.validate_proposal(
                    "bn_task.json",
                    json.dumps({
                        "id": "bn_task",
                        "kind": "backtest",
                        "exchange": "Binance",
                        "pairs": ["BTC/USDT"],
                        "timeframe": "4h",
                    }).encode("utf-8"),
                    whitelist={"BTC/USDT"},
                    queue_count=0,
                    today_accepted=0,
                )
            self.assertTrue(ok, reason)
            self.assertEqual(norm["exchange"], "binance")


@unittest.skipIf(exchange_constraints is None or portfolio_alpha is None, "research 模块不在当前部署视图")
class TestResearchMultiExchange(unittest.TestCase):
    def test_binance_min_notional_and_snapshot_loading(self):
        # 4U 交易在 sigma=0.03 时缩仓至 ~2U：Binance 多数币对 5U MIN_NOTIONAL 会拒单
        trades = [
            {
                "pair": "LINK/USDT",
                "open_date": "2026-12-01T00:00:00Z",
                "close_date": "2026-12-01T12:00:00Z",
                "profit_ratio": 0.05,
                "stake_amount": 4.0,
                "open_rate": 20.0,
                "sigma": 0.03,
            }
        ]
        rep_okx = exchange_constraints.replay_trades_with_parity(trades, exchange="okx")
        rep_bn = exchange_constraints.replay_trades_with_parity(trades, exchange="binance")
        self.assertEqual(rep_okx["n_executed"], 1)
        self.assertEqual(rep_bn["n_executed"], 0)
        self.assertEqual(rep_bn["dropped_by_reason"].get("below_min_stake"), 1)

        # 验证 Binance 默认手续费（15bps）低于 OKX（20bps）
        c_okx = exchange_constraints.estimate_roundtrip_cost("BTC/USDT", 10.0, exchange="okx")
        c_bn = exchange_constraints.estimate_roundtrip_cost("BTC/USDT", 10.0, exchange="binance")
        self.assertLess(c_bn["total_cost_rt"], c_okx["total_cost_rt"])

        # 验证从 collector 保存的 Binance instruments 快照动态加载约束
        with tempfile.TemporaryDirectory() as td:
            snap_p = os.path.join(td, "snap.json")
            with open(snap_p, "w", encoding="utf-8") as fh:
                json.dump({
                    "exchange": "binance",
                    "stem": "SOL-USDT",
                    "instruments": {
                        "symbols": [{
                            "filters": [
                                {"filterType": "NOTIONAL", "minNotional": "10.0"},
                                {"filterType": "LOT_SIZE", "minQty": "0.01"},
                            ]
                        }]
                    },
                }, fh)
            loaded = exchange_constraints.load_specs_from_snapshot(snap_p)
            self.assertEqual(loaded["SOL/USDT"]["min_notional_usdt"], 10.0)

        # 验证 portfolio_alpha 支持 --exchange binance 透传（需配合放宽单仓与单笔风险预算以跨过 Binance 5U MIN_NOTIONAL）
        rep_port = portfolio_alpha.evaluate_portfolio(
            {"s1": [{"pair": "SOL/USDT", "open_date": "2026-12-01T00:00:00Z", "close_date": "2026-12-01T12:00:00Z", "profit_ratio": 0.04, "stake_amount": 6.0}]},
            risk_cfg=risk_engine.RiskConfig(max_stake_usdt=10.0, max_risk_usdt=0.5),
            exchange="binance",
            starting_equity=250.0,
        )
        self.assertEqual(rep_port["exchange"], "binance")
        self.assertEqual(rep_port["strategies"]["s1"]["n_executed"], 1)

    def test_binance_config_template_valid(self):
        tpl = os.path.join(REPO_ROOT, "deploy", "engine", "config.binance.template.json")
        with open(tpl, encoding="utf-8") as fh:
            doc = json.load(fh)
        self.assertEqual(doc["exchange"]["name"], "binance")
        self.assertTrue(doc["dry_run"])
        self.assertGreaterEqual(doc["stake_amount"], 5.0)


if __name__ == "__main__":
    unittest.main(verbosity=2)
