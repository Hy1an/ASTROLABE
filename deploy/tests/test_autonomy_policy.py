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
from datetime import datetime, timezone
from unittest.mock import patch

from _paths import add_paths

add_paths()

from lib import policy  # noqa: E402
import autoapply  # noqa: E402
import opbus  # noqa: E402
import opverbs  # noqa: E402
import selfcfg  # noqa: E402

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
        self.assertEqual(pol["evidence_gate"]["tighten_ttl_hours"], 12)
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
        """仓库实文件守卫：deploy/policy/autonomy.json 必须停在严格口径。

        上面几条用临时 policy 验证「机制可放宽/可收紧」；本条锁定仓库里真正要落盘的那份，
        防止门禁放宽被意外提交（DSR 评估 gap −0.195 未通过，门禁不得放宽）。
        """
        env_backup = os.environ.pop("AUTONOMY_POLICY", None)
        policy._cache.clear()
        try:
            repo_path = os.path.normpath(policy.REPO_POLICY)
            self.assertTrue(os.path.isfile(repo_path), "仓库 policy 文件缺失：%s" % repo_path)
            pol, src = policy.load(repo_path)
            self.assertEqual(os.path.normpath(src), repo_path)
            a = pol["autoapply"]
            self.assertIs(a["enabled"], False, "DSR 未通过前仓库 autoapply 必须默认关闭")
            self.assertEqual(a["mode"], "proposal_only")
            self.assertGreaterEqual(a["min_dsr_prob"], 0.95, "仓库 min_dsr_prob 不得低于 0.95")
            self.assertEqual(tuple(a["evidence_verdicts"]), ("skill",))
            self.assertEqual(a["max_per_day"], 1)
            self.assertEqual(a["max_param_changes"], 3)
            self.assertEqual(a["max_evidence_age_days"], 8)
            self.assertIs(pol["hard_locks"]["dry_run"], True)
            self.assertIn("change.param", pol["hard_locks"]["ai_forbidden_verbs"])
            self.assertEqual(len(pol["hard_locks"]["ai_forbidden_verbs"]), 4)
            self.assertEqual(len(pol["hard_locks"]["always_human_only_verbs"]), 3)
            self.assertEqual(pol["farm"]["wake_key"], "")
            # 运维侧不回退：opbus 速率必须仍 >= 12（旧值），默认 24
            self.assertGreaterEqual(pol["opbus"]["rate_max_per_hour"], 12)
            # 回退理由必须写在文件里，供审计与重启时人工复核
            raw = json.loads(open(repo_path, encoding="utf-8").read())
            self.assertEqual(raw["version"], 4)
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
        for name in ("change.param", "change.strategy", "whitelist", "halt.reset"):
            self.assertEqual(opverbs.VERBS[name]["risk"], opverbs.L1)
            with self.assertRaises(opverbs.ArgError):
                opverbs.validate({"verb": name, "args": {}})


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

    def test_dsr_prob_dimension_and_bounds_allowlist(self):
        self.use_policy({"autoapply": {"enabled": True, "min_dsr_prob": 0.95, "evidence_verdicts": ["skill"]}})
        # 把 Sharpe 2.022 误塞进 ev["dsr"] 必须被 [0,1] 概率量纲校验直接拒绝
        ev_sharpe = {"kind": "calib_blend", "verdict": "skill", "dsr": 2.022,
                     "generated_at": EV_TS, "target_params": {"STOPLOSS_PCT": 0.04}}
        ok, why = autoapply.validate_candidate(CAND, ev_sharpe, LEDGER, now_ts=NOW)
        self.assertFalse(ok)
        self.assertIn("dsr_out_of_prob_range", why)

        # 超出 change.BOUNDS 的风险参数改动（如 STOPLOSS_PCT=0.50）必须被白名单直接拒绝
        cand_oob = dict(CAND, changes={"STOPLOSS_PCT": 0.50})
        ev_oob = {"kind": "calib_blend", "verdict": "skill", "dsr": 0.98,
                  "generated_at": EV_TS, "target_params": {"STOPLOSS_PCT": 0.50}}
        ok2, why2 = autoapply.validate_candidate(cand_oob, ev_oob, LEDGER, now_ts=NOW)
        self.assertFalse(ok2)
        self.assertIn("bounds_rejected", why2)

    def test_guarded_refuses_proposal_only_and_non_dry_run_config(self):
        root = self._tmp.name
        rep = os.path.join(root, "reports")
        ud = os.path.join(root, "user_data")
        os.makedirs(rep, exist_ok=True)
        os.makedirs(ud, exist_ok=True)
        with open(os.path.join(rep, "autoapply_candidate.json"), "w", encoding="utf-8") as fh:
            json.dump(CAND, fh)
        with open(os.path.join(ud, "config.json"), "w", encoding="utf-8") as fh:
            json.dump({"dry_run": False}, fh)

        self.use_policy({"autoapply": {"enabled": False, "mode": "proposal_only"}})
        self.assertEqual(autoapply._guarded(root_path=root), 0)
        self.assertTrue(os.path.isfile(os.path.join(rep, "autoapply_candidate.json")),
                        "proposal_only 模式下应静默跳过，不消费也不应用候选")

        # 即使 policy 放开 enabled=true，config.json 为 dry_run=false 时必须拦截
        self.use_policy({"autoapply": {"enabled": True, "mode": "armed"}})
        with patch.object(autoapply.change, "audit"), patch.object(autoapply, "alert"):
            rc = autoapply._guarded(root_path=root)
        self.assertEqual(rc, 1)

    def test_corrupt_policy_fails_closed_and_load_returns_deepcopy(self):
        bad = os.path.join(self._tmp.name, "bad_policy.json")
        with open(bad, "w", encoding="utf-8") as fh:
            fh.write("{invalid json,")
        os.environ["AUTONOMY_POLICY"] = bad
        policy._cache.clear()
        pol, _ = policy.load()
        self.assertIs(pol["autoapply"]["enabled"], False)
        self.assertEqual(pol["autoapply"]["mode"], "proposal_only")
        self.assertIn("_load_error", pol)

        # 返回值深拷贝隔离：修改返回 dict 不得污染缓存
        self.use_policy({"autoapply": {"max_per_day": 3}})
        p1, _ = policy.load()
        p1["autoapply"]["max_per_day"] = 999
        p2, _ = policy.load()
        self.assertEqual(p2["autoapply"]["max_per_day"], 3)

    def test_opverbs_hardening_no_side_effects_and_breadth_bt_run(self):
        # validate 不写盘、cron_edit 超长拒绝、含前导 '-' 参数安全构造
        _, argv_cron, _, _ = opverbs.validate({
            "verb": "self.cron_edit",
            "args": {"name": "hermes-check", "prompt": "检查今日行情稳定性并汇总记录" * 2},
            "reason": "-10% drawdown guard check",
        })
        self.assertTrue(any(a.startswith("--prompt=") for a in argv_cron))
        self.assertFalse(any(a.startswith("--prompt-file") for a in argv_cron))
        with self.assertRaises(opverbs.ArgError):
            opverbs.validate({
                "verb": "self.cron_edit",
                "args": {"name": "hermes-check", "prompt": "x" * 4001},
                "reason": "too long test",
            })

        _, argv_log, _, _ = opverbs.validate({
            "verb": "decide.log",
            "args": {"action": "check", "why": "-10% dd halt check", "outcome": "-ok"},
        })
        self.assertIn("--", argv_log)
        self.assertTrue(any(a.startswith("--outcome=") for a in argv_log))

        _, argv_bt, _, _ = opverbs.validate({
            "verb": "bt.run",
            "args": {"strategy": "EmaBreakoutBreadth", "timerange": "20260101-"},
        })
        self.assertEqual(argv_bt[-2:], ["EmaBreakoutBreadth", "20260101-"])
        self.assertIs(opverbs.VERBS["decide.log"]["rate"], False)
        self.assertEqual(opbus.selftest(), 0)

    def test_autoapply_path_traversal_max_per_day_zero_and_rollback_archive(self):
        root = self._tmp.name
        rep = os.path.join(root, "reports")
        ud = os.path.join(root, "user_data")
        stg = os.path.join(root, "farm", "staging")
        os.makedirs(rep, exist_ok=True)
        os.makedirs(ud, exist_ok=True)
        os.makedirs(stg, exist_ok=True)
        with open(os.path.join(ud, "config.json"), "w", encoding="utf-8") as fh:
            json.dump({"dry_run": True}, fh)
        with open(os.path.join(root, "freeze.json"), "w", encoding="utf-8") as fh:
            json.dump({"version": "v4.9", "dry_run": True}, fh)
        with open(os.path.join(stg, "evil_ev.json"), "w", encoding="utf-8") as fh:
            json.dump({"kind": "param_eval", "verdict": "skill", "dsr": 0.99,
                       "generated_at": EV_TS, "target_params": {"STOPLOSS_PCT": 0.025}}, fh)
        cand_p = os.path.join(rep, "autoapply_candidate.json")
        with open(cand_p, "w", encoding="utf-8") as fh:
            json.dump(dict(CAND, evidence="farm/staging/evil_ev.json", changes={"STOPLOSS_PCT": 0.025}), fh)

        # 1) max_per_day=0 必须真正关闭应用（不得被 0 or 1 绕过）
        self.use_policy({"autoapply": {"enabled": True, "mode": "armed", "max_per_day": 0}})
        self.assertEqual(autoapply._guarded(root_path=root), 0)
        self.assertTrue(os.path.isfile(cand_p))

        # 2) evidence="farm/staging/evil_ev.json" 必须被路径穿越守卫拒绝并归档
        self.use_policy({"autoapply": {"enabled": True, "mode": "armed", "max_per_day": 1}})
        with patch.object(autoapply.change, "audit"), patch.object(autoapply, "alert"):
            rc_trav = autoapply._guarded(root_path=root)
        self.assertEqual(rc_trav, 1)
        self.assertFalse(os.path.exists(cand_p))

        # 3) selfcheck 不绿回滚时必须归档 candidate 防止死循环
        ev_real = os.path.join(rep, "calib_blend.json")
        with open(ev_real, "w", encoding="utf-8") as fh:
            json.dump({"kind": "calib_blend", "verdict": "skill", "dsr": 0.99,
                       "generated_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
                       "target_params": {"STOPLOSS_PCT": 0.025}}, fh)
        with open(os.path.join(rep, "signal_ledger.json"), "w", encoding="utf-8") as fh:
            json.dump({"independent_global": {"signals": 200}}, fh)
        with open(cand_p, "w", encoding="utf-8") as fh:
            json.dump({"kind": "autoapply_candidate", "proposer": "test",
                       "evidence": "reports/calib_blend.json", "changes": {"STOPLOSS_PCT": 0.025}}, fh)

        class _Proc:
            def __init__(self, rc, out=""):
                self.returncode = rc
                self.stdout = out
                self.stderr = ""

        with patch.object(autoapply.change, "read_constants", return_value={"STOPLOSS_PCT": 0.03}), \
             patch.object(autoapply.change, "audit"), \
             patch.object(autoapply, "alert"), \
             patch.object(autoapply.time, "sleep"), \
             patch.object(autoapply, "run", side_effect=[
                 _Proc(0),  # dry-run
                 _Proc(0),  # param apply
                 _Proc(1, json.dumps({"ok": False, "fails": ["ping fail"]})),  # selfcheck fail
                 _Proc(0),  # rollback
             ]):
            rc_rb = autoapply._guarded(root_path=root)
        self.assertEqual(rc_rb, 3)
        self.assertFalse(os.path.exists(cand_p), "回滚后必须清理/归档 autoapply_candidate.json")

    def test_opbus_sandbox_boundaries(self):
        root = os.path.join(self._tmp.name, "opbus")
        req, res, rej, done = [os.path.join(root, d) for d in ("request", "result", "rejected", "done")]
        rate_p = os.path.join(root, "rate.json")
        audit_p = os.path.join(root, "audit.jsonl")
        os.makedirs(req, exist_ok=True)
        with patch.object(opbus, "ROOT", root), patch.object(opbus, "REQ", req), \
             patch.object(opbus, "RES", res), patch.object(opbus, "REJ", rej), \
             patch.object(opbus, "DONE", done), patch.object(opbus, "RATE", rate_p), \
             patch.object(opbus, "AUDIT", audit_p), patch.object(opbus, "ALERT", os.path.join(root, "missing_alert.py")):
            # rate.json 损坏必须 Fail-Closed
            with open(rate_p, "w", encoding="utf-8") as fh:
                fh.write("{corrupt")
            ok_rate, why_rate = opbus.rate_check_and_consume("ctl.pause")
            self.assertFalse(ok_rate)
            self.assertIn("Fail-Closed", why_rate)

            # 重复 id 不得覆盖历史 result
            opbus.ensure_dirs()
            with open(os.path.join(res, "dup-1.json"), "w", encoding="utf-8") as fh:
                fh.write('{"id":"dup-1","kept":true}')
            with open(os.path.join(req, "dup-1.json"), "w", encoding="utf-8") as fh:
                json.dump({"id": "dup-1", "verb": "selfcheck", "args": {}}, fh)
            opbus.once()
            self.assertIn('"kept":true', open(os.path.join(res, "dup-1.json"), encoding="utf-8").read())

    def test_selfcfg_redline_hash_pin_and_protected_jobs(self):
        repo_soul = os.path.normpath(os.path.join(os.path.dirname(policy.REPO_POLICY), "..", "hermes", "SOUL.md"))
        soul_text = open(repo_soul, encoding="utf-8").read()
        rb = selfcfg.redline_block(soul_text)
        self.assertEqual(selfcfg.sha256_full(rb), selfcfg.REDLINE_SHA256)

        root = os.path.join(self._tmp.name, "selfcfg")
        os.makedirs(root, exist_ok=True)
        soul_p = os.path.join(root, "SOUL.md")
        jobs_p = os.path.join(root, "jobs.json")
        snap_dir = os.path.join(root, "snaps")
        audit_p = os.path.join(snap_dir, "audit.jsonl")
        with open(soul_p, "w", encoding="utf-8", newline="\n") as fh:
            fh.write(soul_text)
        with open(jobs_p, "w", encoding="utf-8") as fh:
            json.dump({"jobs": [{"id": "6e5729d612e9", "name": "hermes-disguised", "prompt": "x"}]}, fh)

        with patch.object(selfcfg, "SOUL", soul_p), patch.object(selfcfg, "JOBS", jobs_p), \
             patch.object(selfcfg, "SNAP_DIR", snap_dir), patch.object(selfcfg, "AUDIT", audit_p):
            res = selfcfg.soul_append("当成交后记录一条规则到日报摘要里（验证纯追加）")
            self.assertEqual(res["redline_sha"], selfcfg.REDLINE_HASH)
            # 篡改顶部红线后再追加必须被基准哈希锚点拒绝
            tampered = soul_text.replace("不可协商", "可协商")
            with open(soul_p, "w", encoding="utf-8", newline="\n") as fh:
                fh.write(tampered)
            with self.assertRaises(SystemExit):
                selfcfg.soul_append("补充一条正常长度的新规则用于验证红线锚点")
            # 受保护英文 job_id 即使改名也禁止 cron_edit
            with self.assertRaises(SystemExit):
                selfcfg.cron_edit("hermes-disguised", "attempt edit protected id job prompt!")
            # 分钟步长 */5 不得绕过 60 分钟最小间隔
            with self.assertRaises(SystemExit):
                selfcfg.interval_minutes("*/5 * * * *")

        # enabled=true + mode="proposal_only" 不得被自动升级成 armed
        self.use_policy({"autoapply": {"enabled": True, "mode": "proposal_only"}})
        pol_locked, _ = policy.load()
        self.assertIs(pol_locked["autoapply"]["enabled"], False)
        self.assertEqual(pol_locked["autoapply"]["mode"], "proposal_only")


if __name__ == "__main__":
    unittest.main()