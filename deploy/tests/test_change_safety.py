#!/usr/bin/env python3
"""test_change_safety.py —— ops/change.py P0 回滚、强类型边界、AST 静态门禁与路由单测。"""
import argparse
import json
import os
import shutil
import tempfile
import unittest
from unittest.mock import patch

from _paths import REPO_ROOT, add_paths

add_paths()

import change  # noqa: E402


class TestChangeSafety(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        root = self._tmp.name
        self.strat_dir = os.path.join(root, "user_data", "strategies")
        os.makedirs(self.strat_dir, exist_ok=True)
        self.base_py = os.path.join(self.strat_dir, "EmaBreakout.py")
        self.breadth_py = os.path.join(self.strat_dir, "EmaBreakoutBreadth.py")
        shutil.copy2(os.path.join(REPO_ROOT, "deploy", "engine", "EmaBreakout.py"), self.base_py)
        shutil.copy2(os.path.join(REPO_ROOT, "deploy", "engine", "EmaBreakoutBreadth.py"), self.breadth_py)
        shutil.copy2(os.path.join(REPO_ROOT, "deploy", "engine", "strategy_mixins.py"),
                     os.path.join(self.strat_dir, "strategy_mixins.py"))
        self.freeze_json = os.path.join(root, "freeze.json")
        shutil.copy2(os.path.join(REPO_ROOT, "deploy", "engine", "freeze.json"), self.freeze_json)
        self.cfg_json = os.path.join(root, "config.json")
        with open(self.cfg_json, "w", encoding="utf-8") as fh:
            json.dump({"exchange": {"pair_whitelist": ["BTC/USDT"]}}, fh)
        self.compose_yml = os.path.join(root, "docker-compose.yml")
        with open(self.compose_yml, "w", encoding="utf-8") as fh:
            fh.write("services:\n  freqtrade:\n    command:\n      - trade\n      --strategy EmaBreakoutBreadth\n")

        self._orig = {
            "STRATEGY": change.STRATEGY,
            "BREADTH_STRATEGY": change.BREADTH_STRATEGY,
            "FREEZE": change.FREEZE,
            "CONFIG": change.CONFIG,
            "AUDIT": change.AUDIT,
            "ARCHIVE": change.ARCHIVE,
            "LOCK_PATH": change.LOCK_PATH,
        }
        change.STRATEGY = self.base_py
        change.BREADTH_STRATEGY = self.breadth_py
        change.FREEZE = self.freeze_json
        change.CONFIG = self.cfg_json
        change.AUDIT = os.path.join(root, "changes.jsonl")
        change.ARCHIVE = os.path.join(self.strat_dir, "_archive")
        change.LOCK_PATH = os.path.join(root, ".change.lock")

    def tearDown(self):
        for k, v in self._orig.items():
            setattr(change, k, v)
        self._tmp.cleanup()

    def test_validate_candidate_ast_accepts_breadth_and_blocks_bypasses(self):
        name, problems = change.validate_candidate(self.breadth_py)
        self.assertEqual(name, "EmaBreakoutBreadth")
        self.assertEqual(problems, [])

        cases = [
            ("BadComment", "from EmaBreakout import EmaBreakout\nclass BadComment(EmaBreakout):\n    def confirm_trade_entry(self, *a, **k):\n        # super().confirm_trade_entry()\n        return True\n"),
            ("BadVarEscape", "from EmaBreakout import EmaBreakout\nclass BadVarEscape(EmaBreakout):\n    def confirm_trade_entry(self, *a, **k):\n        ok = True\n        return ok\n"),
            ("BadHook", "from EmaBreakout import EmaBreakout\nclass BadHook(EmaBreakout):\n    def custom_stoploss(self, *a, **k):\n        return -0.5\n"),
            ("BadBotStart", "from EmaBreakout import EmaBreakout\nclass BadBotStart(EmaBreakout):\n    def bot_start(self, *a, **k):\n        pass\n"),
            ("BadTopCall", "from EmaBreakout import EmaBreakout\nprint('side effect')\nclass BadTopCall(EmaBreakout):\n    pass\n"),
            ("BadConst", "from EmaBreakout import EmaBreakout\nclass BadConst(EmaBreakout):\n    can_short = True\n    VOL_TARGET = 0.5\n"),
            ("BadModuleMut", "import EmaBreakout as eb\nfrom EmaBreakout import EmaBreakout\neb.MAX_STAKE_USDT = 9999\nclass BadModuleMut(EmaBreakout):\n    pass\n"),
        ]
        for cname, body in cases:
            p = os.path.join(self._tmp.name, cname + ".py")
            with open(p, "w", encoding="utf-8", newline="\n") as fh:
                fh.write(body)
            _, probs = change.validate_candidate(p)
            self.assertTrue(probs, "必须拒绝绕过变体 %s" % cname)

    def test_bounds_typing_direction_and_breadth_routing(self):
        # int 常量拒绝浮点与小数点
        ok, probs = change.check_bounds({"VOL_LOOKBACK": 30.0, "MAX_DAILY_ENTRIES": "2.5"})
        self.assertFalse(ok)
        self.assertEqual(len(probs), 2)

        # 方向校验：STOPLOSS_PCT 更小才收紧，MIN_SIGNAL_BREADTH 更大才收紧
        cur = change.read_constants()
        self.assertEqual(cur["MIN_SIGNAL_BREADTH"], 3)
        ok_widen, _ = change.check_bounds({"STOPLOSS_PCT": 0.04}, current=cur, enforce_no_widen=True)
        self.assertFalse(ok_widen)
        ok_tight, _ = change.check_bounds({"STOPLOSS_PCT": 0.025, "MIN_SIGNAL_BREADTH": 4}, current=cur, enforce_no_widen=True)
        self.assertTrue(ok_tight)

        # 缺当前基线时 --tighten-only 不得跳过校验
        ok_missing, _ = change.check_bounds({"STOPLOSS_PCT": 0.025}, current={}, enforce_no_widen=True)
        self.assertFalse(ok_missing)

        # MIN_SIGNAL_BREADTH 写入路由到 EmaBreakoutBreadth.py
        change.write_constants({"MIN_SIGNAL_BREADTH": 5})
        self.assertEqual(change.read_constants()["MIN_SIGNAL_BREADTH"], 5)

        # update_freeze 同步刷新 active_strategy_sha256 与 strategy_mixins_sha256
        change.update_freeze("sync check")
        fz_doc = json.loads(open(self.freeze_json, encoding="utf-8").read())
        self.assertEqual(fz_doc["active_strategy_sha256"], change.sha(self.breadth_py))
        self.assertEqual(fz_doc["strategy_mixins_sha256"], change.sha(os.path.join(self.strat_dir, "strategy_mixins.py")))

        # 缺行抛 RuntimeError 而非 SystemExit
        with self.assertRaises(RuntimeError):
            change.write_constants({"MISSING_KEY": 1})

    def test_param_format_parity_and_rollback_preserves_freeze_version(self):
        before_ver = json.loads(open(self.freeze_json, encoding="utf-8").read())["version"]
        # P0-2：MAX_STAKE_USDT=4.00 与现状 4.0 数值等价，直接判定无变化，不触发重启与回滚
        rc0 = change.cmd_param(argparse.Namespace(assign=["MAX_STAKE_USDT=4.00"], dry_run=False, tighten_only=False))
        self.assertEqual(rc0, 0)

        # 失败回滚时恢复原文件且不自增 freeze.json 版本号
        with patch.object(change, "restart_and_wait", return_value=(False, "boom")):
            rc_fail = change.cmd_param(argparse.Namespace(assign=["STOPLOSS_PCT=0.025"], dry_run=False, tighten_only=True))
        self.assertEqual(rc_fail, 3)
        self.assertAlmostEqual(change.read_constants()["STOPLOSS_PCT"], 0.03)
        after_ver = json.loads(open(self.freeze_json, encoding="utf-8").read())["version"]
        self.assertEqual(before_ver, after_ver)

    def test_strategy_in_place_rollback_restores_target_file(self):
        # P0-1：原地更新 EmaBreakoutBreadth.py 在重启失败时必须恢复原目标文件
        orig_content = open(self.breadth_py, encoding="utf-8").read()
        cand = os.path.join(self._tmp.name, "EmaBreakoutBreadth.py")
        with open(cand, "w", encoding="utf-8", newline="\n") as fh:
            fh.write("from EmaBreakout import EmaBreakout\n\nclass EmaBreakoutBreadth(EmaBreakout):\n    MIN_SIGNAL_BREADTH = 4\n")

        with patch.object(change, "APP", self._tmp.name), patch.object(
            change, "restart_and_wait", return_value=(False, "timeout")
        ):
            rc = change.cmd_strategy(argparse.Namespace(path=cand, dry_run=False))
        self.assertEqual(rc, 3)
        self.assertEqual(open(self.breadth_py, encoding="utf-8").read(), orig_content)


if __name__ == "__main__":
    unittest.main()
