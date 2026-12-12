#!/usr/bin/env python3
"""test_autoapply_and_propose.py —— autoapply 参数溯源门禁与 Hermes staging 隔离单测。"""
import json
import os
import tempfile
import unittest
from datetime import datetime, timedelta, timezone

from _paths import add_paths

add_paths()

# 单测必须与生产 policy 解耦：钉住 2026-11-25 的严格口径（空 JSON = 代码 DEFAULTS），
# 并关掉 farm_propose 的"按需唤醒"网络副作用（否则跑测会真的去 SSH 唤醒 Worker）。
_STRICT_POLICY = os.path.join(tempfile.mkdtemp(prefix="policy-strict-"), "autonomy.json")
with open(_STRICT_POLICY, "w", encoding="utf-8") as _fh:
    _fh.write("{}")
os.environ["AUTONOMY_POLICY"] = _STRICT_POLICY
os.environ["AUTONOMY_FARM_WAKE"] = "0"

import autoapply  # noqa: E402
import farm_propose as fp  # noqa: E402
from lib import policy as _policy  # noqa: E402

_policy._cache.clear()


def _use_tmp_okx_data(case, tmp):
    """把 `farm_propose.DATA_DIR` 临时指向 tmp 并造空 feather（裁定 6a，纯测试隔离）。

    `farm_propose.py:86` 硬编码 `DATA_DIR = "/srv/ft-dryrun/user_data/data/okx"`；
    仓库存档形态下没有 `BTC_USDT-4h.feather`，第 236–240 行的数据可得性预检会把
    所有合法提案全部拦住（真正的失败原因，不是 fixture 目录残留）。这里只在测试内
    重定向该模块级常量，用 addCleanup 保证恢复，零业务逻辑触碰。
    """
    data_dir = os.path.join(tmp, "okx")
    os.makedirs(data_dir, exist_ok=True)
    for sym in ("BTC_USDT", "ETH_USDT", "SOL_USDT"):
        with open(os.path.join(data_dir, sym + "-4h.feather"), "wb") as fh:
            fh.write(b"")          # 预检只查 os.path.isfile，空文件足够
    case.addCleanup(setattr, fp, "DATA_DIR", fp.DATA_DIR)
    fp.DATA_DIR = data_dir


class TestAutoapplyAndPropose(unittest.TestCase):
    def _fresh_ts(self, days_ago=1):
        return (datetime.now(timezone.utc) - timedelta(days=days_ago)).isoformat()

    def test_autoapply_provenance_gate(self):
        ledger_ok = {"independent_global": {"signals": autoapply.MIN_GLOBAL_WINDOWS}}
        cand = {
            "kind": "autoapply_candidate",
            "proposer": "test",
            "evidence": "reports/calib_blend.json",
            "changes": {"STOPLOSS_PCT": 0.04},
        }
        # 1. calib_blend 无 target_params：拒绝借壳修改 STOPLOSS_PCT
        ev_no_prov = {"kind": "calib_blend", "verdict": "skill", "dsr": 0.98, "generated_at": self._fresh_ts(1)}
        ok, why = autoapply.validate_candidate(cand, ev_no_prov, ledger_ok)
        self.assertFalse(ok)
        self.assertIn("target_params", why)

        # 2. target_params 仅包含 ATR 参数 -> 拒绝跨参数改 STOPLOSS_PCT
        ev_wrong_param = {
            "kind": "calib_blend",
            "verdict": "skill",
            "dsr": 0.98,
            "generated_at": self._fresh_ts(1),
            "target_params": {"ATR_MULT": 2.0},
        }
        ok2, _ = autoapply.validate_candidate(cand, ev_wrong_param, ledger_ok)
        self.assertFalse(ok2)

        # 3. target_params 值不匹配 -> 拒绝
        ev_wrong_val = {
            "kind": "param_eval",
            "verdict": "skill",
            "dsr": 0.98,
            "generated_at": self._fresh_ts(1),
            "target_params": {"STOPLOSS_PCT": 0.05},
        }
        ok3, _ = autoapply.validate_candidate(cand, ev_wrong_val, ledger_ok)
        self.assertFalse(ok3)

        # 4. 证据超期 (> MAX_EVIDENCE_AGE_S) -> 拒绝
        stale_days = (autoapply.MAX_EVIDENCE_AGE_S // 86400) + 2
        ev_stale = {
            "kind": "param_eval",
            "verdict": "skill",
            "dsr": 0.98,
            "generated_at": self._fresh_ts(stale_days),
            "target_params": {"STOPLOSS_PCT": 0.04},
        }
        ok4, _ = autoapply.validate_candidate(cand, ev_stale, ledger_ok)
        self.assertFalse(ok4)

        # 5. 全局独立样本不足 -> 拒绝
        ledger_small = {"independent_global": {"signals": autoapply.MIN_GLOBAL_WINDOWS - 1}}
        ev_ok = {
            "kind": "param_eval",
            "verdict": "skill",
            "dsr": 0.98,
            "generated_at": self._fresh_ts(1),
            "target_params": {"STOPLOSS_PCT": 0.04},
        }
        ok5, _ = autoapply.validate_candidate(cand, ev_ok, ledger_small)
        self.assertFalse(ok5)

        # 6. 全要件 + 参数溯源匹配 -> 放行
        ok6, _ = autoapply.validate_candidate(cand, ev_ok, ledger_ok)
        self.assertTrue(ok6)

    def test_farm_propose_gatekeeper_and_quotas(self):
        with tempfile.TemporaryDirectory() as tmp:
            stg = os.path.join(tmp, "staging")
            que = os.path.join(tmp, "queue")
            res = os.path.join(tmp, "results")
            rej = os.path.join(tmp, "rejected")
            led = os.path.join(tmp, "propose_ledger.jsonl")
            fz = os.path.join(tmp, "freeze.json")
            os.makedirs(stg)
            os.makedirs(que)
            os.makedirs(res)
            with open(fz, "w", encoding="utf-8") as f:
                json.dump({"pairs": ["BTC/USDT", "ETH/USDT", "SOL/USDT"]}, f)
            _use_tmp_okx_data(self, tmp)

            # 写入多个违规提案：大写 ID、禁止字段、路径穿越、非白名单 pair
            bad_cases = {
                "AI-Upper-Bad.json": {"id": "AI-Upper-Bad", "pairs": ["BTC/USDT"]},
                "ai-forbidden.json": {"id": "ai-forbidden", "pairs": ["BTC/USDT"], "config_override": {"dry_run": False}},
                "ai-traversal.json": {"id": "ai-traversal", "pairs": ["BTC/USDT"], "timerange": "../../etc/passwd"},
                "ai-outlist.json": {"id": "ai-outlist", "kind": "backtest", "pairs": ["DOGE/USDT"]},
                "ai-wrongstrat.json": {"id": "ai-wrongstrat", "strategy": "EvilStrat", "pairs": ["BTC/USDT"]},
            }
            for fname, doc in bad_cases.items():
                with open(os.path.join(stg, fname), "w", encoding="utf-8") as f:
                    json.dump(doc, f)

            # 超过配额的合法提案。注意：MAX_PER_DAY(6) > MAX_QUEUE_DEPTH(5)，所以先撞的是队列
            # 上限而不是日配额——旧断言写死 accepted == MAX_PER_DAY，在这组配置下永远不可能成立
            # （2026-11-25 修正：期望值改为 min(MAX_PER_DAY, MAX_QUEUE_DEPTH)，并显式断言拒绝原因）。
            valid_n = max(fp.MAX_PER_DAY, fp.MAX_QUEUE_DEPTH) + 1
            expect_accepted = min(fp.MAX_PER_DAY, fp.MAX_QUEUE_DEPTH)
            for idx in range(valid_n):
                tid = f"ai-20261115-t{idx}"
                with open(os.path.join(stg, tid + ".json"), "w", encoding="utf-8") as f:
                    json.dump({
                        "id": tid,
                        "kind": "backtest",
                        "pairs": ["BTC/USDT"],
                        "timeframe": "4h",
                        "timerange": "20260101-",
                        "note": "verify reports/signal_ledger.json",
                    }, f)

            out = fp.process_staging(stg, que, res, rej, led, fz)
            self.assertEqual(len(out["accepted"]), expect_accepted)
            self.assertEqual(len(out["rejected"]), len(bad_cases) + (valid_n - expect_accepted))
            self.assertEqual(len(os.listdir(stg)), 0)
            self.assertEqual(len(os.listdir(que)), expect_accepted)
            overflow = [r["reason"] for r in out["rejected"] if r["file"].startswith("ai-20261115-t")]
            self.assertTrue(overflow and all("队列已满" in x for x in overflow), overflow)

            # 日配额闸门单独覆盖（把 MAX_PER_DAY 调到低于队列上限，令它成为先撞的那道门）
            for idx in range(expect_accepted):
                os.remove(os.path.join(que, sorted(os.listdir(que))[0]))
            old_mpd = fp.MAX_PER_DAY
            led2 = os.path.join(tmp, "propose_ledger_quota.jsonl")  # 换新账本，避免前面 5 条计入今天
            try:
                fp.MAX_PER_DAY = 3
                for idx in range(4):
                    tid = "ai-20261115-q%d" % idx
                    with open(os.path.join(stg, tid + ".json"), "w", encoding="utf-8") as f:
                        json.dump({"id": tid, "kind": "backtest", "pairs": ["BTC/USDT"],
                                   "timeframe": "4h", "timerange": "20260101-",
                                   "note": "verify reports/signal_ledger.json"}, f)
                outq = fp.process_staging(stg, que, res, rej, led2, fz)
                self.assertEqual(len(outq["accepted"]), 3)
                self.assertTrue(any("配额" in r["reason"] for r in outq["rejected"]),
                                outq["rejected"])
            finally:
                fp.MAX_PER_DAY = old_mpd

            # 验证队列深度上限 MAX_QUEUE_DEPTH
            for idx in range(fp.MAX_QUEUE_DEPTH):
                with open(os.path.join(que, f"seed-{idx}.json"), "w", encoding="utf-8") as f:
                    json.dump({"id": f"seed-{idx}"}, f)
            next_day = datetime(2026, 11, 16, tzinfo=timezone.utc)
            with open(os.path.join(stg, "ai-20261116-overcap.json"), "w", encoding="utf-8") as f:
                json.dump({"id": "ai-20261116-overcap", "pairs": ["BTC/USDT"]}, f)
            out2 = fp.process_staging(stg, que, res, rej, led, fz, now_dt=next_day)
            self.assertEqual(out2["accepted"], [])
            self.assertEqual(len(out2["rejected"]), 1)
            self.assertIn("队列已满", out2["rejected"][0]["reason"])


    def test_expect_single_source(self):
        """判据单源（审计 §5.2 判据双写）：gap 与准入注入都只从 farm_score 取，不再各自维护副本。"""
        import farm_gap
        import farm_score

        # 1) farm_gap 不再持有判据副本；gap 条目的 expect 就是 farm_score 的家族判据
        self.assertFalse(hasattr(farm_gap, "EXPECT_BY_RULE"))
        cases = [
            ("drop-trx", "R1", "backtest", {}),
            ("top5-concentration", "R2", "backtest", {}),
            ("regime-dead-20250101-20250401", "R3", "backtest", {"timerange": "20250101-20250401"}),
            ("timeframe-1h", "R5", "backtest", {"timeframe": "1h"}),
            ("wfv-baseline-25p", "R7", "wfv", {"timerange": "20250101-"}),
        ]
        for gap_id, rule, kind, extra in cases:
            c = farm_gap.cand(gap_id, rule, kind, ["BTC/USDT"], "h", {}, 0.5, **extra)
            self.assertEqual(c["expect"], farm_score.family_expect(gap_id))
            self.assertEqual(c["expect_rationale"], farm_score.family_expect(gap_id)["rationale"])

        # 2) 准入注入也读同一来源：farm_gaps.json 只提供 expect_source 标签，
        #    即使文件里带着旧副本（stale_copy），注入值也必须来自 farm_score。
        with tempfile.TemporaryDirectory() as tmp:
            gaps = os.path.join(tmp, "farm_gaps.json")
            with open(gaps, "w", encoding="utf-8") as f:
                json.dump({"candidates": [{"gap_id": "timeframe-1h",
                                           "expect": {"direction": "stale_copy"}}]}, f)
            backup = fp.GAPS_JSON
            fp.GAPS_JSON = gaps
            try:
                task = {"id": "ai-20261119-timeframe-1h"}
                src = fp._inject_expect(task, farm_score)
                self.assertEqual(src, "farm_gaps:timeframe-1h")
                self.assertEqual(task["expect"], farm_score.FAMILY_EXPECT["timeframe"])
                self.assertNotIn("stale_copy", json.dumps(task["expect"]))
            finally:
                fp.GAPS_JSON = backup


class TestPhase3QuantGates(unittest.TestCase):
    def test_dsr_penalizes_multiple_testing(self):
        import dsr
        dsr_single, sr0_1 = dsr.deflated_sharpe_dsr(1.5, n_obs=120, n_trials=1, sr_std=0.4)
        dsr_many, sr0_50 = dsr.deflated_sharpe_dsr(1.5, n_obs=120, n_trials=50, sr_std=0.4)
        self.assertGreater(sr0_50, sr0_1)
        self.assertGreater(dsr_single, dsr_many)
        m = dsr.sample_moments([0.01, -0.02, 0.03, 0.02, -0.01, 0.04])
        self.assertIn("skew", m)
        self.assertIn("kurt", m)

    def test_calib_blend_dsr_verdict(self):
        import calib_blend as cb
        kept_ratios = [0.016, -0.008, 0.014, -0.009, 0.015, -0.007] * 10
        res_hi = cb.evaluate_dsr_and_verdict(
            n_all=80, ci_lo=0.001, ci_hi=0.025,
            calmar_all=1.2, calmar_kept=1.8,
            kept_ratios=kept_ratios, n_trials=1, ledger_sr_std=0.0,
        )
        self.assertGreaterEqual(res_hi["dsr"], 0.95)
        self.assertEqual(res_hi["verdict"], "skill")
        res_suspect = cb.evaluate_dsr_and_verdict(
            n_all=80, ci_lo=0.001, ci_hi=0.025,
            calmar_all=1.2, calmar_kept=1.8,
            kept_ratios=kept_ratios, n_trials=500, ledger_sr_std=4.0,
        )
        self.assertLess(res_suspect["dsr"], 0.95)
        self.assertEqual(res_suspect["verdict"], "multiple_testing_suspect")

    def test_autoapply_phase3_gates(self):
        import autoapply as aa
        base_cand = {
            "kind": "autoapply_candidate",
            "proposer": "test",
            "evidence": "reports/calib_blend.json",
            "changes": {"STOPLOSS_PCT": 0.04},
        }
        ev = {
            "kind": "calib_blend",
            "verdict": "skill",
            "generated_at": "2026-11-16T00:00:00Z",
            "target_params": {"STOPLOSS_PCT": 0.04},
            "dsr": 0.98,
            "wfv_pass": True,
        }
        ledger = {"independent_global": {"signals": 120}}
        now_ts = aa._parse_iso_ts("2026-11-16T01:00:00Z")

        # 1) 超过参数自由度上限
        many_params = dict(base_cand, changes={"A": 1, "B": 2, "C": 3, "D": 4})
        ok, reason = aa.validate_candidate(many_params, ev, ledger, now_ts=now_ts)
        self.assertFalse(ok)
        self.assertTrue(reason.startswith("too_many_param_changes"))

        # 2) DSR 低于门槛
        low_dsr_ev = dict(ev, dsr=0.72)
        ok, reason = aa.validate_candidate(base_cand, low_dsr_ev, ledger, now_ts=now_ts)
        self.assertFalse(ok)
        self.assertTrue(reason.startswith("dsr_below_min"))

        # 3) WFV 未通过
        wfv_fail_ev = dict(ev, wfv_pass=False)
        ok, reason = aa.validate_candidate(base_cand, wfv_fail_ev, ledger, now_ts=now_ts)
        self.assertFalse(ok)
        self.assertEqual(reason, "wfv_failed")

        # 4) 满足全部门禁放行
        ok, reason = aa.validate_candidate(base_cand, ev, ledger, now_ts=now_ts)
        self.assertTrue(ok)
        self.assertEqual(reason, "ok")

        # 5) 安全边界：缺 dsr / NaN / 非数字 / sr_obs<=sr_0 / 未来时间戳 一律拒绝
        ev_no_dsr = {k: v for k, v in ev.items() if k != "dsr"}
        self.assertFalse(aa.validate_candidate(base_cand, ev_no_dsr, ledger, now_ts=now_ts)[0])
        self.assertFalse(aa.validate_candidate(base_cand, dict(ev, dsr=float("nan")), ledger, now_ts=now_ts)[0])
        self.assertFalse(aa.validate_candidate(base_cand, dict(ev, dsr="bad"), ledger, now_ts=now_ts)[0])
        self.assertFalse(aa.validate_candidate(base_cand, dict(ev, sr_obs=0.10, sr_0=0.12), ledger, now_ts=now_ts)[0])
        self.assertFalse(aa.validate_candidate(base_cand, dict(ev, generated_at="2099-01-01T00:00:00Z"), ledger, now_ts=now_ts)[0])

    def test_farm_propose_accepts_wfv(self):
        with tempfile.TemporaryDirectory() as tmp:
            stg = os.path.join(tmp, "staging")
            que = os.path.join(tmp, "queue")
            res = os.path.join(tmp, "results")
            rej = os.path.join(tmp, "rejected")
            led = os.path.join(tmp, "propose_ledger.jsonl")
            fz = os.path.join(tmp, "freeze.json")
            for d in (stg, que, res, rej):
                os.makedirs(d, exist_ok=True)
            with open(fz, "w", encoding="utf-8") as f:
                json.dump({"version": "4.6", "strategy": "EmaBreakout", "pairs": ["BTC/USDT"]}, f)
            _use_tmp_okx_data(self, tmp)
            now_dt = datetime(2026, 11, 16, tzinfo=timezone.utc)
            with open(os.path.join(stg, "ai-20261116-wfv1.json"), "w", encoding="utf-8") as f:
                json.dump({
                    "id": "ai-20261116-wfv1",
                    "kind": "wfv",
                    "pairs": ["BTC/USDT"],
                    "timerange": "20250101-20260101",
                }, f)
            out = fp.process_staging(stg, que, res, rej, led, fz, now_dt=now_dt)
            self.assertEqual(out["accepted"], ["ai-20261116-wfv1"])
            self.assertEqual(out["rejected"], [])

    def test_farm_collect_rebuild_trial_ledger(self):
        import farm_collect as fc
        with tempfile.TemporaryDirectory() as tmp:
            rep = os.path.join(tmp, "farm_reports")
            mir = os.path.join(tmp, "user_reports")
            os.makedirs(rep, exist_ok=True)
            os.makedirs(mir, exist_ok=True)
            for tid, sr, tr in [("t1", 1.2, 40), ("t2", 1.8, 55), ("t3", 0.6, 30)]:
                with open(os.path.join(rep, f"{tid}.json"), "w", encoding="utf-8") as f:
                    json.dump({"task": tid, "kind": "backtest", "sharpe": sr, "total_trades": tr, "profit_total": 0.05}, f)
            ledger = fc.rebuild_trial_ledger(report_dir=rep, extra_mirror_dir=mir)
            self.assertEqual(ledger["n_trials"], 3)
            self.assertGreater(ledger["sharpe_std"], 0.0)
            self.assertTrue(os.path.exists(os.path.join(rep, "trial_ledger.json")))
            self.assertTrue(os.path.exists(os.path.join(mir, "trial_ledger.json")))

    def test_farm_worker_split_wfv_windows(self):
        import farm_worker as fw
        wins = fw._split_wfv_windows("20250101-20260101", n_folds=3)
        self.assertEqual(len(wins), 3)
        self.assertTrue(wins[0].startswith("20250101-"))
        self.assertTrue(wins[-1].endswith("-20260101"))
        # 确认各折不重叠
        parsed = [w.split("-") for w in wins]
        for i in range(len(parsed) - 1):
            self.assertLess(parsed[i][1], parsed[i + 1][0])


if __name__ == "__main__":
    unittest.main()
