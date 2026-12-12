#!/usr/bin/env python3
"""test_autonomy_policy.py —— 自主化策略单一真源（2026-11-26 全流程自动化）。

守三件事：
  1. policy 缺省（空 JSON）时行为 == 2026-11-25 口径（skill / dsr>=0.95 / 8 天 / 1 次/天）；
  2. 放宽后的 policy 能让 verdict=multiple_testing_suspect + dsr 0.85 的候选通过；
  3. 红线不可放宽：forbidden_params 拦得住，dry_run=false 被忽略。
"""
import json
import os
import tempfile
import unittest
from datetime import datetime

from _paths import add_paths

add_paths()

from lib import policy  # noqa: E402
import autoapply  # noqa: E402
import opverbs  # noqa: E402

EV_TS = "2026-11-26T00:00:00Z"
EV = {"kind": "calib_blend", "verdict": "multiple_testing_suspect", "dsr": 0.85,
      "generated_at": EV_TS, "target_params": {"STOPLOSS_PCT": 0.04}}
CAND = {"kind": "autoapply_candidate", "proposer": "test",
        "changes": {"STOPLOSS_PCT": 0.04}, "evidence": "reports/calib_blend.json"}
LEDGER = {"independent_global": {"signals": 200}}
NOW = datetime.fromisoformat(EV_TS.replace("Z", "+00:00")).timestamp() + 3600


class _PolicyCase(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self._old = os.environ.get("AUTONOMY_POLICY")

    def tearDown(self):
        if self._old is None:
            os.environ.pop("AUTONOMY_POLICY", None)
        else:
            os.environ["AUTONOMY_POLICY"] = self._old
        policy._cache.clear()
        self._tmp.cleanup()

    def use_policy(self, doc):
        p = os.path.join(self._tmp.name, "policy.json")
        with open(p, "w", encoding="utf-8") as fh:
            json.dump(doc, fh)
        os.environ["AUTONOMY_POLICY"] = p
        policy._cache.clear()
        return p


class TestPolicyDefaults(_PolicyCase):
    def test_empty_policy_keeps_pre_relax_defaults(self):
        self.use_policy({})
        pol, src = policy.load()
        self.assertTrue(src and src.endswith("policy.json"))
        self.assertEqual(pol["autoapply"]["min_dsr"], 0.95)
        self.assertEqual(pol["autoapply"]["max_per_day"], 1)
        self.assertEqual(tuple(pol["autoapply"]["evidence_verdicts"]), ("skill",))
        self.assertEqual(pol["evidence_gate"]["tighten_ttl_hours"], 6)
        ok, why = autoapply.validate_candidate(CAND, EV, LEDGER, now_ts=NOW)
        self.assertFalse(ok, "旧口径下 multiple_testing_suspect 必须被拒：%s" % why)

    def test_relaxed_policy_accepts_suspect_verdict(self):
        self.use_policy({"autoapply": {"min_dsr": 0.8,
                                      "evidence_verdicts": ["skill", "multiple_testing_suspect"],
                                      "max_per_day": 2}})
        ok, why = autoapply.validate_candidate(CAND, EV, LEDGER, now_ts=NOW)
        self.assertTrue(ok, why)
        self.assertEqual(policy.autoapply()["max_per_day"], 2)

    def test_high_dsr_but_no_verdict_still_rejected(self):
        self.use_policy({"autoapply": {"min_dsr": 0.8, "evidence_verdicts": ["skill"]}})
        ok, why = autoapply.validate_candidate(CAND, EV, LEDGER, now_ts=NOW)
        self.assertFalse(ok)

    def test_evidence_age_can_be_relaxed_to_14_days(self):
        self.use_policy({"autoapply": {"min_dsr": 0.8, "max_evidence_age_days": 14,
                                      "evidence_verdicts": ["skill", "multiple_testing_suspect"]}})
        ok, why = autoapply.validate_candidate(CAND, EV, LEDGER, now_ts=NOW + 10 * 86400)
        self.assertTrue(ok, why)
        ok2, _ = autoapply.validate_candidate(CAND, EV, LEDGER, now_ts=NOW + 15 * 86400)
        self.assertFalse(ok2, "超过 14 天必须拒绝")

    def test_repo_autonomy_policy_strict_dsr_gate(self):
        """仓库实文件守卫（2026-11-30 关机修复）：deploy/policy/autonomy.json 必须停在严格口径。

        上面几条用临时 policy 验证「机制可放宽/可收紧」；本条锁定仓库里真正要落盘的那份，
        防止 2026-11-26 的放宽被悄悄改回来（DSR 结案 gap −0.195 未通过，门禁不得放宽）。
        """
        env_backup = os.environ.pop("AUTONOMY_POLICY", None)
        policy._cache.clear()
        try:
            repo_path = os.path.normpath(policy.REPO_POLICY)
            self.assertTrue(os.path.isfile(repo_path), "仓库 policy 文件缺失：%s" % repo_path)
            pol, src = policy.load(repo_path)
            self.assertEqual(os.path.normpath(src), repo_path)
            a = pol["autoapply"]
            self.assertGreaterEqual(a["min_dsr"], 0.95, "仓库 min_dsr 不得低于 0.95")
            self.assertEqual(tuple(a["evidence_verdicts"]), ("skill",))
            self.assertEqual(a["max_per_day"], 1)
            self.assertEqual(a["max_param_changes"], 3)
            self.assertEqual(a["max_evidence_age_days"], 8)
            self.assertIs(pol["hard_locks"]["dry_run"], True)
            # 运维侧不回退：opbus 速率必须仍 >= 12（TestOpverbsWiring 的硬约束）
            self.assertGreaterEqual(pol["opbus"]["rate_max_per_hour"], 12)
            # 回退理由必须写在文件里，供审计与重启时人工复核
            raw = json.loads(open(repo_path, encoding="utf-8").read())
            self.assertEqual(raw["version"], 3)
            self.assertIn("note", raw)
            self.assertIn("2.217", raw["note"])
            self.assertIn("0.195", raw["note"])
        finally:
            policy._cache.clear()
            if env_backup is not None:
                os.environ["AUTONOMY_POLICY"] = env_backup


class TestOpverbsWiring(unittest.TestCase):
    """回归：opverbs 必须可 import 且按 policy 取值（2026-11-26 上线时漏了 import sys，
    线上 opbus 直接 NameError——本类就是那次故障的守卫）。"""

    def test_opverbs_imports_and_reads_policy(self):
        self.assertIn("auto.apply", opverbs.VERBS)
        self.assertGreaterEqual(opverbs.RATE_MAX_PER_HOUR, 1)
        self.assertGreaterEqual(opverbs.RATE_MIN_GAP_SEC, 1)
        # policy 放宽后应 >= 12（旧值），默认 24
        self.assertGreaterEqual(opverbs.RATE_MAX_PER_HOUR, 12)

    def test_l1_verbs_still_blocked(self):
        for name in ("change.strategy", "whitelist", "halt.reset"):
            self.assertEqual(opverbs.VERBS[name]["risk"], opverbs.L1)


class TestHardLocks(_PolicyCase):
    def test_forbidden_params_rejected(self):
        self.use_policy({"autoapply": {"min_dsr": 0.5}},
                        )
        cand = dict(CAND, changes={"dry_run": False})
        ev = dict(EV, target_params={"dry_run": False})
        ok, why = autoapply.validate_candidate(cand, ev, LEDGER, now_ts=NOW)
        self.assertFalse(ok)
        self.assertIn("forbidden_params", why)

    def test_policy_cannot_delete_base_forbidden_params(self):
        self.use_policy({"hard_locks": {"forbidden_params": []}})
        locks = policy.hard_locks()
        for name in ("dry_run", "stake_amount", "pairs", "strategy", "active_strategy"):
            self.assertIn(name, locks["forbidden_params"])

    def test_dry_run_false_is_ignored(self):
        self.use_policy({"hard_locks": {"dry_run": False}})
        self.assertIs(policy.hard_locks()["dry_run"], True)


if __name__ == "__main__":
    unittest.main()