#!/usr/bin/env python3
"""test_schema_and_parity.py —— Schema 校验、回测-实盘同构、配置驱动改参、OKX 约束与多 Alpha 组合单测。"""
import argparse
import importlib
import json
import os
import shutil
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from unittest.mock import patch

from _paths import REPO_ROOT, add_paths

add_paths()

_ENGINE_DIR = os.path.join(REPO_ROOT, "deploy", "engine")
if _ENGINE_DIR not in sys.path:
    sys.path.insert(0, _ENGINE_DIR)

import change  # noqa: E402
import okx_constraints  # noqa: E402
import portfolio_alpha  # noqa: E402
import risk_engine  # noqa: E402
import strategy_gate  # noqa: E402
from lib import schema  # noqa: E402


class TestSchemaValidators(unittest.TestCase):
    """验证 schema.py 四类结构与 Fail-Closed 拒否行为，以及仓库实文件的合规性。"""

    def test_repo_canonical_configs_pass_schema(self):
        with open(os.path.join(_ENGINE_DIR, "strategy_params.json"), encoding="utf-8") as fh:
            sp_doc = json.load(fh)
        ok_sp, norm_sp, probs_sp = schema.validate_strategy_params_doc(sp_doc)
        self.assertTrue(ok_sp, probs_sp)
        self.assertEqual(norm_sp["MAX_STAKE_USDT"], 4.0)
        self.assertEqual(norm_sp["MIN_SIGNAL_BREADTH"], 3)

        with open(os.path.join(REPO_ROOT, "deploy", "policy", "autonomy.json"), encoding="utf-8") as fh:
            pol_doc = json.load(fh)
        ok_pol, probs_pol = schema.validate_autonomy_policy(pol_doc)
        self.assertTrue(ok_pol, probs_pol)

        with open(os.path.join(_ENGINE_DIR, "freeze.json"), encoding="utf-8") as fh:
            fz_doc = json.load(fh)
        ok_fz, probs_fz = schema.validate_freeze_doc(fz_doc, require_pairs=True)
        self.assertTrue(ok_fz, probs_fz)

    def test_invalid_payloads_rejected_fail_closed(self):
        # 未知参数、布尔混入、越界
        ok_bad_sp, _, probs_bad_sp = schema.validate_strategy_params_doc({
            "version": 1,
            "params": {"MAX_DAILY_ENTRIES": True, "UNKNOWN_KEY": 1},
        })
        self.assertFalse(ok_bad_sp)
        self.assertTrue(any("UNKNOWN_KEY" in p or "布尔" in p for p in probs_bad_sp))

        # autonomy 非字典 / 损坏类型
        ok_bad_pol, _ = schema.validate_autonomy_policy({"autoapply": "invalid_str"})
        self.assertFalse(ok_bad_pol)

        # freeze 缺少 pairs / 非法 sha256
        ok_bad_fz, _ = schema.validate_freeze_doc({
            "version": "v4.9",
            "dry_run": True,
            "pairs": [],
            "strategy_sha256": "not_sha256",
        })
        self.assertFalse(ok_bad_fz)

        # evidence DSR 超出 [0,1] / sr_obs 缺失配对 sr_0
        ok_bad_ev1, probs_ev1 = schema.validate_evidence_doc({
            "kind": "calib_blend",
            "verdict": "skill",
            "dsr": 1.25,
            "generated_at": "2026-12-01T00:00:00Z",
        })
        self.assertFalse(ok_bad_ev1)
        self.assertTrue(any("dsr_out_of_prob_range" in p for p in probs_ev1))

        ok_bad_ev2, probs_ev2 = schema.validate_evidence_doc({
            "kind": "calib_blend",
            "verdict": "skill",
            "dsr": 0.97,
            "sr_obs": 0.25,
            "generated_at": "2026-12-01T00:00:00Z",
        })
        self.assertFalse(ok_bad_ev2)
        self.assertIn("sr_fields_incomplete", probs_ev2)


class TestRiskEngineParity(unittest.TestCase):
    """验证纯标准库 RiskEngine 的阈值、状态保真、熔断锁、日上限与波动率定仓同构性。"""

    def test_halt_preserve_lock_and_one_shot_reset(self):
        cfg = risk_engine.RiskConfig.from_mapping(risk_engine.DEFAULT_STRATEGY_PARAMS)
        eng = risk_engine.RiskEngine(cfg)
        self.assertEqual(eng.halt_threshold(20.0), 6.0)
        self.assertEqual(eng.halt_threshold(100.0), 25.0)
        self.assertEqual(eng.halt_threshold(-40.0), 10.0)

        t0 = datetime(2026, 12, 1, 8, 0, tzinfo=timezone.utc)
        # 1) 建高水位 100U，随后回撤至 70U（亏损 30U >= 25U），触发峰值回撤熔断
        d0 = eng.evaluate_entry(t0, equity=100.0, prev_state={}, day_entries=0, proposed_stake=4.0, sigma=0.014686)
        self.assertEqual(d0.action, "ok")
        self.assertEqual(d0.stake, 4.0)

        d_halt = eng.evaluate_entry(
            t0 + timedelta(hours=4),
            equity=70.0,
            prev_state=d0.state,
            day_entries=1,
            proposed_stake=4.0,
            sigma=0.014686,
        )
        self.assertEqual(d_halt.action, "halt")
        self.assertEqual(d_halt.reason, "peak_drawdown_halt")
        hid = d_halt.state["open_halt_id"]
        self.assertTrue(hid)

        # 2) P0-1 不变量：即使权益回升到 105U，未持匹配凭据的 update_equity_state 不得抹掉 open_halt_id
        d_rec = eng.evaluate_entry(
            t0 + timedelta(hours=8),
            equity=105.0,
            prev_state=d_halt.state,
            day_entries=0,
            proposed_stake=4.0,
        )
        self.assertEqual(d_rec.action, "halt")
        self.assertEqual(d_rec.state["open_halt_id"], hid)

        # 3) 出示匹配 HALT_RESET 凭据后一次复位并清零锁
        d_rst = eng.evaluate_entry(
            t0 + timedelta(hours=12),
            equity=105.0,
            prev_state=d_rec.state,
            day_entries=0,
            proposed_stake=4.0,
            reset_cred={"halt_id": hid, "operator": "ops", "reason": "verified"},
        )
        self.assertEqual(d_rst.action, "halt_reset")
        self.assertIsNone(d_rst.state["open_halt_id"])

    def test_daily_cap_vol_scale_and_parity_mode(self):
        cfg = risk_engine.RiskConfig.from_mapping(risk_engine.DEFAULT_STRATEGY_PARAMS)
        eng = risk_engine.RiskEngine(cfg)
        t0 = datetime(2026, 12, 2, 0, 0, tzinfo=timezone.utc)

        # 日入场达到 4 次上限拒绝
        d_cap = eng.evaluate_entry(t0, equity=100.0, prev_state={}, day_entries=4, proposed_stake=4.0)
        self.assertEqual((d_cap.action, d_cap.reason), ("reject", "daily_entry_cap"))

        # sigma=0.03 触发缩仓至 ~1.958U；sigma=inf 触底 0.5x=2.0U
        d_vs = eng.evaluate_entry(t0, equity=100.0, prev_state={}, day_entries=0, proposed_stake=4.0, sigma=0.03)
        self.assertEqual(d_vs.action, "ok")
        self.assertAlmostEqual(d_vs.scale, 0.5, places=3)
        self.assertAlmostEqual(d_vs.stake, 2.0, places=3)

        # 通过 test_ema_risk_brake 加载的 EMA 模块与 RiskEngine 行为一致
        test_erb = importlib.import_module("test_ema_risk_brake")
        ema_mod = test_erb.EMA
        self.assertEqual(ema_mod.vol_scale_stake(0.03, 4.0)[1], d_vs.scale)
        self.assertEqual(ema_mod.vol_scale_stake(float("inf"), 4.0)[1], 0.5)

        # 未配置 strategy_params.json 时不填充 _STRATEGY_PARAMS 默认值（避免遮蔽子类字面覆盖）
        with tempfile.TemporaryDirectory() as td:
            ns_miss = {}
            risk_engine.apply_strategy_params(ns_miss, path=os.path.join(td, "missing.json"))
            self.assertEqual(ns_miss["_STRATEGY_PARAMS"], {})

            sp_p = os.path.join(td, "strategy_params.json")
            with open(sp_p, "w", encoding="utf-8") as fh:
                json.dump({"version": 1, "params": {"MIN_SIGNAL_BREADTH": 5}}, fh)
            ns_hit = {}
            risk_engine.apply_strategy_params(ns_hit, path=sp_p)
            self.assertEqual(ns_hit["_STRATEGY_PARAMS"], {"MIN_SIGNAL_BREADTH": 5})


class TestConfigDrivenChange(unittest.TestCase):
    """验证存在 strategy_params.json 时，change.py 只原子读写/回滚 JSON 而不改写 .py 源码。"""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        root = self._tmp.name
        self.strat_dir = os.path.join(root, "user_data", "strategies")
        os.makedirs(self.strat_dir, exist_ok=True)
        for fn in ("EmaBreakout.py", "EmaBreakoutBreadth.py", "strategy_mixins.py", "risk_engine.py", "strategy_params.json"):
            shutil.copy2(os.path.join(_ENGINE_DIR, fn), os.path.join(self.strat_dir, fn))
        self.base_py = os.path.join(self.strat_dir, "EmaBreakout.py")
        self.breadth_py = os.path.join(self.strat_dir, "EmaBreakoutBreadth.py")
        self.params_json = os.path.join(self.strat_dir, "strategy_params.json")
        self.freeze_json = os.path.join(root, "freeze.json")
        shutil.copy2(os.path.join(_ENGINE_DIR, "freeze.json"), self.freeze_json)
        self.cfg_json = os.path.join(root, "config.json")
        with open(self.cfg_json, "w", encoding="utf-8") as fh:
            json.dump({"exchange": {"pair_whitelist": ["BTC/USDT"]}}, fh)

        self._orig = {
            k: getattr(change, k)
            for k in ("STRATEGY", "BREADTH_STRATEGY", "PARAMS_FILE", "FREEZE", "CONFIG", "AUDIT", "ARCHIVE", "LOCK_PATH")
        }
        change.STRATEGY = self.base_py
        change.BREADTH_STRATEGY = self.breadth_py
        change.PARAMS_FILE = self.params_json
        change.FREEZE = self.freeze_json
        change.CONFIG = self.cfg_json
        change.AUDIT = os.path.join(root, "changes.jsonl")
        change.ARCHIVE = os.path.join(self.strat_dir, "_archive")
        change.LOCK_PATH = os.path.join(root, ".change.lock")

    def tearDown(self):
        for k, v in self._orig.items():
            setattr(change, k, v)
        self._tmp.cleanup()

    def test_param_change_modifies_json_only_and_rollbacks_cleanly(self):
        base_before = change.sha(self.base_py)
        breadth_before = change.sha(self.breadth_py)

        # 同时修改基类参数 STOPLOSS_PCT 与广度参数 MIN_SIGNAL_BREADTH（均收紧）
        with patch.object(change, "restart_and_wait", return_value=(True, "ping=200")):
            rc = change.cmd_param(
                argparse.Namespace(assign=["STOPLOSS_PCT=0.025", "MIN_SIGNAL_BREADTH=4"], dry_run=False, tighten_only=True)
            )
        self.assertEqual(rc, 0)
        self.assertEqual(change.sha(self.base_py), base_before, "配置驱动模式下严禁修改 EmaBreakout.py 源码")
        self.assertEqual(change.sha(self.breadth_py), breadth_before, "配置驱动模式下严禁修改 EmaBreakoutBreadth.py 源码")

        got = change.read_constants()
        self.assertAlmostEqual(got["STOPLOSS_PCT"], 0.025)
        self.assertEqual(got["MIN_SIGNAL_BREADTH"], 4)

        with open(self.freeze_json, encoding="utf-8") as fh:
            fz = json.load(fh)
        self.assertEqual(fz["strategy_params_sha256"], change.sha(self.params_json))
        self.assertEqual(fz["risk_engine_sha256"], change.sha(os.path.join(self.strat_dir, "risk_engine.py")))

        # 重启失败回滚也应原样恢复 strategy_params.json
        with patch.object(change, "restart_and_wait", return_value=(False, "timeout")):
            rc_fail = change.cmd_param(
                argparse.Namespace(assign=["STOPLOSS_PCT=0.02"], dry_run=False, tighten_only=True)
            )
        self.assertEqual(rc_fail, 3)
        self.assertAlmostEqual(change.read_constants()["STOPLOSS_PCT"], 0.025)


class TestOkxConstraintsReplay(unittest.TestCase):
    """验证 OKX min_notional 主流币拒单、分段滑点差额与 RiskEngine 回放拦截。"""

    def test_vol_scale_hits_btc_min_notional_and_tiered_slippage(self):
        c1 = okx_constraints.estimate_roundtrip_cost("BTC/USDT", notional_usdt=6.0, volatility=0.01)
        c3 = okx_constraints.estimate_roundtrip_cost("GRAM/USDT", notional_usdt=2.0, volatility=0.04)
        self.assertGreater(c3["slippage_rt"], c1["slippage_rt"])

        # sigma=0.03 将 4U 缩仓至 ~2.0U：BTC/USDT (min=5U) 应因 below_min_stake 被拒，LINK/USDT (min=1.5U) 应放行
        trades = [
            {
                "pair": "BTC/USDT",
                "open_date": "2026-12-01T00:00:00Z",
                "close_date": "2026-12-01T12:00:00Z",
                "profit_ratio": 0.04,
                "stake_amount": 4.0,
                "open_rate": 90000.0,
                "sigma": 0.03,
            },
            {
                "pair": "LINK/USDT",
                "open_date": "2026-12-01T04:00:00Z",
                "close_date": "2026-12-01T16:00:00Z",
                "profit_ratio": 0.04,
                "stake_amount": 4.0,
                "open_rate": 20.0,
                "sigma": 0.03,
            },
        ]
        rep = okx_constraints.replay_trades_with_parity(trades, apply_okx_constraints=True, apply_risk_engine=True)
        self.assertEqual(rep["n_executed"], 1)
        self.assertEqual(rep["dropped_by_reason"].get("below_min_stake"), 1)
        self.assertEqual(rep["dropped_majors_min_notional"], 1)
        self.assertEqual(rep["executed_trades"][0]["pair"], "LINK/USDT")
        self.assertGreater(rep["slippage_drag_usdt"], 0.0)


class TestPortfolioAlpha(unittest.TestCase):
    """验证多策略日收益相关矩阵、有界 Risk Parity 权重与分散化 Sharpe 提升。"""

    def test_low_corr_streams_risk_parity_and_cli(self):
        # 构造三组互补/低相关与负相关日流（确保总回撤均低于 3.5U 月线避免触发熔断）
        s_trend, s_mr, s_xsec = [], [], []
        base = datetime(2026, 11, 1, 0, 0, tzinfo=timezone.utc)
        for i in range(20):
            odt = (base + timedelta(days=i)).isoformat()
            cdt = (base + timedelta(days=i, hours=8)).isoformat()
            r1 = 0.025 if i % 2 == 0 else -0.012
            r2 = -0.008 if i % 2 == 0 else 0.028
            r3 = 0.018 if i % 3 == 0 else (0.015 if i % 3 == 1 else -0.006)
            s_trend.append({"pair": "LINK/USDT", "open_date": odt, "close_date": cdt, "profit_ratio": r1, "stake_amount": 4.0})
            s_mr.append({"pair": "ADA/USDT", "open_date": odt, "close_date": cdt, "profit_ratio": r2, "stake_amount": 4.0})
            s_xsec.append({"pair": "SUI/USDT", "open_date": odt, "close_date": cdt, "profit_ratio": r3, "stake_amount": 4.0})

        rep = portfolio_alpha.evaluate_portfolio(
            {"trend": s_trend, "mean_rev": s_mr, "xsec_mom": s_xsec},
            starting_equity=100.0,
            apply_okx_constraints=False,
        )
        self.assertEqual(rep["n_strategies"], 3)
        weights = rep["weights"]
        self.assertAlmostEqual(sum(weights.values()), 1.0, places=5)
        self.assertLess(rep["correlation_matrix"]["trend"]["mean_rev"], 0.0)
        self.assertGreater(rep["portfolio"]["diversification_ratio"], 1.1)
        self.assertGreater(rep["portfolio"]["annualized_sharpe"], 1.0)

        # CLI 端到端 smoke 验证
        with tempfile.TemporaryDirectory() as td:
            p1 = os.path.join(td, "a.jsonl")
            p2 = os.path.join(td, "b.jsonl")
            out_p = os.path.join(td, "out.json")
            with open(p1, "w", encoding="utf-8") as f1:
                for tr in s_trend:
                    f1.write(json.dumps(tr) + "\n")
            with open(p2, "w", encoding="utf-8") as f2:
                for tr in s_mr:
                    f2.write(json.dumps(tr) + "\n")
            rc = portfolio_alpha.main(["--stream", f"trend={p1}", "--stream", f"mr={p2}", "--json", out_p, "--no-okx"])
            self.assertEqual(rc, 0)
            with open(out_p, encoding="utf-8") as fh:
                cli_doc = json.load(fh)
            self.assertIn("portfolio", cli_doc)


class TestNewAlphaVariantsGate(unittest.TestCase):
    """验证新增两套 Alpha 变体与更新后的薄子类均通过严格静态门禁。"""

    def test_variants_and_breadth_pass_static_gates(self):
        for vname in ("VariantMeanReversion.py", "VariantXsecMomentum.py"):
            vpath = os.path.join(_ENGINE_DIR, "variants", vname)
            self.assertTrue(os.path.isfile(vpath), vpath)
            self.assertEqual(strategy_gate.check(vpath), 0, "变体 %s 必须通过 strategy_gate" % vname)

        breadth_path = os.path.join(_ENGINE_DIR, "EmaBreakoutBreadth.py")
        name, probs = change.validate_candidate(breadth_path)
        self.assertEqual(name, "EmaBreakoutBreadth")
        self.assertEqual(probs, [], "EmaBreakoutBreadth 必须继续通过 change.validate_candidate AST 校验")


if __name__ == "__main__":
    unittest.main(verbosity=2)
