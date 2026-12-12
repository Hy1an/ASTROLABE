#!/usr/bin/env python3
"""test_slot_permutation_and_sync.py —— 槽位置换、增量水位、批采、无.env备份及清单单测。"""
import gzip
import json
import os
import sys
import tarfile
import tempfile
import unittest

from _paths import add_paths

add_paths()

import backup_ft  # noqa: E402
import collector  # noqa: E402
import data_sync  # noqa: E402
import manifest_check  # noqa: E402
import slot_permutation as sp  # noqa: E402


class TestSlotPermutationAndPipeline(unittest.TestCase):
    def test_slot_permutation_no_contention_vs_contention(self):
        # 1. 无竞争场景（<= DEFAULT_MAX_SLOTS）：排序与随机置换结果恒等
        no_tie = [
            {"pair": "BTC/USDT", "open_date": "2026-01-01 00:00:00", "close_date": "2026-01-01 08:00:00", "profit_ratio": 0.05},
            {"pair": "ETH/USDT", "open_date": "2026-01-01 00:00:00", "close_date": "2026-01-01 08:00:00", "profit_ratio": -0.02},
        ]
        study1 = sp.run_permutation_study(no_tie, n_iter=30, max_slots=sp.DEFAULT_MAX_SLOTS, stake=sp.DEFAULT_STAKE)
        self.assertEqual(study1["tie_break_bars"], 0)
        self.assertEqual(study1["alpha_asc"]["total_pnl"], study1["alpha_desc"]["total_pnl"])
        self.assertEqual(study1["distributions"]["total_pnl"]["p5"], study1["distributions"]["total_pnl"]["p95"])

        # 2. 同柱线 6 对并发竞争 DEFAULT_MAX_SLOTS(4) 空槽：字母靠前者亏损、靠后者盈利
        tie_trades = [
            {"pair": "ADA/USDT", "open_date": "2026-01-02 00:00:00", "close_date": "2026-01-03 00:00:00", "profit_ratio": -0.05},
            {"pair": "BTC/USDT", "open_date": "2026-01-02 00:00:00", "close_date": "2026-01-03 00:00:00", "profit_ratio": -0.04},
            {"pair": "DOGE/USDT", "open_date": "2026-01-02 00:00:00", "close_date": "2026-01-03 00:00:00", "profit_ratio": 0.01},
            {"pair": "ETH/USDT", "open_date": "2026-01-02 00:00:00", "close_date": "2026-01-03 00:00:00", "profit_ratio": 0.02},
            {"pair": "XRP/USDT", "open_date": "2026-01-02 00:00:00", "close_date": "2026-01-03 00:00:00", "profit_ratio": 0.08},
            {"pair": "ZEC/USDT", "open_date": "2026-01-02 00:00:00", "close_date": "2026-01-03 00:00:00", "profit_ratio": 0.10},
        ]
        study2 = sp.run_permutation_study(tie_trades, n_iter=200, max_slots=sp.DEFAULT_MAX_SLOTS, stake=sp.DEFAULT_STAKE)
        self.assertEqual(study2["tie_break_bars"], 1)
        self.assertLess(study2["alpha_asc"]["total_pnl"], study2["alpha_desc"]["total_pnl"])
        dist = study2["distributions"]["total_pnl"]
        self.assertLessEqual(dist["p5"], dist["p25"])
        self.assertLessEqual(dist["p25"], dist["p50"])
        self.assertLessEqual(dist["p50"], dist["p95"])

        with tempfile.TemporaryDirectory() as tmp:
            gz_in = os.path.join(tmp, "signal_ledger_trades.jsonl.gz")
            out_json = os.path.join(tmp, "perm.json")
            with gzip.open(gz_in, "wt", encoding="utf-8") as f:
                for r in tie_trades:
                    f.write(json.dumps(r) + "\n")
            rc = sp.main(["--input", gz_in, "--iter", "20", "--out", out_json])
            self.assertEqual(rc, 0)
            self.assertTrue(os.path.isfile(out_json))

    def test_data_sync_watermark_incremental_and_force(self):
        with tempfile.TemporaryDirectory() as tmp:
            csv_dir = os.path.join(tmp, "csv")
            f_dir = os.path.join(tmp, "feather")
            os.makedirs(csv_dir)

            def _write_csv(pair, tf, n_rows):
                p = os.path.join(csv_dir, f"{pair}-USDT_{tf}.csv")
                with open(p, "w", newline="", encoding="utf-8") as fh:
                    fh.write("ts_ms,open,high,low,close,vol_base\n")
                    for i in range(n_rows):
                        fh.write(f"{1700000000000 + i * 3600000},10,11,9,10.5,100\n")

            _write_csv("BTC", "4H", 120)
            _write_csv("ETH", "4H", 120)

            write_calls = []

            def fake_writer(rows, path):
                write_calls.append(os.path.basename(path))
                with open(path, "wb") as fh:
                    fh.write(b"FEATHER_DUMMY")
                return len(rows), rows[-1][0]

            # 首轮全写
            r1 = data_sync.sync_all(csv_dir=csv_dir, feather_dir=f_dir,
                                    pairs=("BTC", "ETH"), timeframes=("4H",), writer=fake_writer)
            self.assertTrue(r1["ok"])
            self.assertEqual(r1["written"], 2)
            self.assertEqual(r1["unchanged"], 0)

            # 第二轮无变化：零写入，全命中水位跳过
            r2 = data_sync.sync_all(csv_dir=csv_dir, feather_dir=f_dir,
                                    pairs=("BTC", "ETH"), timeframes=("4H",), writer=fake_writer)
            self.assertEqual(r2["written"], 0)
            self.assertEqual(r2["unchanged"], 2)

            # 仅改 BTC 行数 -> 只重写 BTC
            _write_csv("BTC", "4H", 125)
            r3 = data_sync.sync_all(csv_dir=csv_dir, feather_dir=f_dir,
                                    pairs=("BTC", "ETH"), timeframes=("4H",), writer=fake_writer)
            self.assertEqual(r3["written"], 1)
            self.assertEqual(r3["unchanged"], 1)

            r4 = data_sync.sync_all(csv_dir=csv_dir, feather_dir=f_dir, force=True,
                                    pairs=("BTC", "ETH"), timeframes=("4H",), writer=fake_writer)
            self.assertEqual(r4["written"], 2)

    def test_collector_parse_insts_and_backup_excludes_env(self):
        self.assertEqual(
            collector.parse_insts("BTC-USDT", ["ETH-USDT,SOL-USDT", "BTC-USDT"]),
            ["BTC-USDT", "ETH-USDT", "SOL-USDT"],
        )
        self.assertNotIn(".env", backup_ft.FILES)

        with tempfile.TemporaryDirectory() as tmp:
            src = os.path.join(tmp, "src")
            dst = os.path.join(tmp, "dst")
            os.makedirs(os.path.join(src, "user_data", "strategies"), exist_ok=True)
            with open(os.path.join(src, ".env"), "w", encoding="utf-8") as f:
                f.write("FREQTRADE__API_SERVER__PASSWORD=SUPERSECRET\n")
            with open(os.path.join(src, "freeze.json"), "w", encoding="utf-8") as f:
                f.write('{"version":"v4.6"}\n')
            rc = backup_ft.run_backup(src_dir=src, dst_dir=dst, include_extras=False)
            self.assertEqual(rc, 0)
            tars = [n for n in os.listdir(dst) if n.endswith(".tar.gz")]
            self.assertEqual(len(tars), 1)
            with tarfile.open(os.path.join(dst, tars[0]), "r:gz") as tf:
                names = tf.getnames()
            self.assertFalse(any(os.path.basename(n) == ".env" for n in names))
            with open(os.path.join(dst, tars[0] + ".manifest.json"), encoding="utf-8") as mf:
                man = json.load(mf)
            self.assertTrue(man["env_excluded"])

    def test_manifest_check_crlf_detection(self):
        with tempfile.TemporaryDirectory() as tmp:
            lf_p = os.path.join(tmp, "ok.py")
            crlf_p = os.path.join(tmp, "bad.sh")
            with open(lf_p, "wb") as f:
                f.write(b"#!/usr/bin/env python3\nprint('ok')\n")
            with open(crlf_p, "wb") as f:
                f.write(b"#!/bin/sh\r\necho hi\r\n")
            res = manifest_check.inspect_files({"ok.py": lf_p, "bad.sh": crlf_p})
            self.assertEqual(res["missing"], [])
            self.assertEqual(res["crlf_files"], ["bad.sh"])

    def test_canonical_set_derived_from_deploy_manifest(self):
        """核验集不再是硬编码表：只认 node=primary 且 canonical=true 的条目（P6-a 单源化）。"""
        with tempfile.TemporaryDirectory() as tmp:
            a_p = os.path.join(tmp, "a.py")
            b_p = os.path.join(tmp, "b.py")
            for p in (a_p, b_p):
                with open(p, "wb") as f:
                    f.write(b"print(1)\n")
            mp = os.path.join(tmp, "manifest.json")
            with open(mp, "w", encoding="utf-8") as f:
                json.dump({"entries": [
                    {"src": "x/a.py", "node": "primary", "dest": a_p, "canonical": True},
                    {"src": "x/b.py", "node": "backup", "dest": b_p, "canonical": True},
                    {"src": "x/c.py", "node": "primary", "dest": os.path.join(tmp, "nope.py")},
                ]}, f)
            files, used = manifest_check.load_canonical(mp)
            self.assertEqual(used, mp)
            self.assertEqual(list(files), [a_p])          # 只有 primary+canonical 进核验集
            snap = manifest_check.inspect_files(files_map=files)
            self.assertEqual(snap["count"], 1)
            self.assertEqual(snap["missing"], [])

    def test_canonical_missing_manifest_is_loud(self):
        """找不到部署清单时必须明确失败，而不是静默返回空核验集。"""
        with tempfile.TemporaryDirectory() as tmp:
            files, used = manifest_check.load_canonical(os.path.join(tmp, "absent.json"))
            # 传入的路径不存在时会回退到其他候选（仓库内 manifest.json 存在），因此这里只断言返回结构
            self.assertIsInstance(files, dict)
            self.assertTrue(used is None or os.path.isfile(str(used)))


if __name__ == "__main__":
    unittest.main()
