#!/usr/bin/env python3
"""test_alert.py —— 告警状态/去重/封存热修复及 ft-agent 检查契约测试。"""
import io
import json
import os
import sys
import tempfile
import unittest
from contextlib import redirect_stdout

from _paths import add_paths

add_paths()

import alert  # noqa: E402
import ft_agent  # noqa: E402
import notify_policy  # noqa: E402


class _ExplicitLevels:
    """临时让 notify_policy 尊重调用方的 level（返回 default_level）。

    QUIET-1 之后 tag 的路由由 notify_policy 决定（heartbeat→info、replica-stale→high），
    而本文件测的是 alert 的分级/去重/汇总机制本身，不该被生产分级表绑死。"""

    def __enter__(self):
        self._orig = notify_policy.level_for
        notify_policy.level_for = lambda tag, default_level=None: (default_level or "critical")
        return self

    def __exit__(self, *exc):
        notify_policy.level_for = self._orig
        return False


class TestAlertAndAgent(unittest.TestCase):
    def test_levels_dedupe_seal_and_status(self):
        with tempfile.TemporaryDirectory() as tmp:
            state_p = os.path.join(tmp, "alerts_state.json")
            alerts_p = os.path.join(tmp, "alerts.jsonl")
            log_p = os.path.join(tmp, "alert.log")
            env_p = os.path.join(tmp, "empty.env")
            with open(env_p, "w", encoding="utf-8") as f:
                f.write("# empty\n")

            orig_wh = alert.SENDERS["webhook"]
            calls = []
            try:
                def fake_wh(cfg, text):
                    calls.append(text)
                    return 200

                alert.SENDERS["webhook"] = fake_wh
                ch = [("webhook", {"url": "http://127.0.0.1:9/hook"})]

                with redirect_stdout(io.StringIO()):
                    rc_info = alert.send("hb", "ok", level="info",
                                         state_path=state_p, alerts_path=alerts_p,
                                         log_path=log_p, env_path=env_p, ch_override=ch)
                    rc_high = alert.send("warn1", "disk 85%", level="high",
                                         state_path=state_p, alerts_path=alerts_p,
                                         log_path=log_p, env_path=env_p, ch_override=ch)
                    rc_crit1 = alert.send("crit1", "down", level="critical",
                                          state_path=state_p, alerts_path=alerts_p,
                                          log_path=log_p, env_path=env_p, ch_override=ch)
                    rc_crit2 = alert.send("crit1", "down", level="critical",
                                          state_path=state_p, alerts_path=alerts_p,
                                          log_path=log_p, env_path=env_p, ch_override=ch)

                self.assertEqual((rc_info, rc_high, rc_crit1, rc_crit2), (0, 0, 0, 0))
                self.assertEqual(len(calls), 1)  # crit2 6 小时内去重

                buf = io.StringIO()
                with redirect_stdout(buf):
                    alert.status(state_path=state_p, env_path=env_p, ch_override=ch)
                st_out = json.loads(buf.getvalue())
                self.assertEqual(st_out["records"], 4)
                # 仅 high(deferred) 未送达；info(_suppressed) 与两条 critical 均不计入 undelivered
                self.assertEqual(st_out["undelivered"], 1)
                self.assertEqual(st_out["by_level"], {"info": 1, "high": 1, "critical": 2})

                with redirect_stdout(io.StringIO()):
                    alert.seal(reason="test-seal", state_path=state_p)
                buf2 = io.StringIO()
                with redirect_stdout(buf2):
                    alert.status(state_path=state_p, env_path=env_p, ch_override=ch)
                st_after = json.loads(buf2.getvalue())
                self.assertEqual(st_after["undelivered"], 0)
            finally:
                alert.SENDERS["webhook"] = orig_wh

    def test_ft_agent_check_alerts_and_services(self):
        # 1. alert_status 采集失败 -> 必须上报 alerts_status_unknown
        f1 = ft_agent.check_alerts({"errors": ["alert_status: rc=1"], "alert_status": None})
        self.assertEqual([f["code"] for f in f1], ["alerts_status_unknown"])

        # 2. 空字典（异常返回值）-> 同样告警 unknown
        f2 = ft_agent.check_alerts({"errors": [], "alert_status": {}})
        self.assertEqual([f["code"] for f in f2], ["alerts_status_unknown"])

        # 3. 无通道且有积压 -> alerts_blackhole
        f3 = ft_agent.check_alerts({"errors": [], "alert_status": {"channel_ready": False, "undelivered": 3}})
        self.assertEqual([f["code"] for f in f3], ["alerts_blackhole"])

        # 4. check_services 验证 EXPECTED_SERVICES 全集
        ok_svc = {s: "active" for s in ft_agent.EXPECTED_SERVICES}
        self.assertEqual(ft_agent.check_services({"services": ok_svc}), [])
        bad_svc = dict(ok_svc)
        bad_svc[ft_agent.EXPECTED_SERVICES[0]] = "inactive"
        f_svc = ft_agent.check_services({"services": bad_svc})
        self.assertEqual(len(f_svc), 1)
        self.assertEqual(f_svc[0]["code"], "service_inactive")


class TestAlertV7(unittest.TestCase):
    """v7（2026-11-18 告警精简）：指纹去重、high 合并汇总、过期清理。"""

    def _env(self, tmp):
        env_p = os.path.join(tmp, "empty.env")
        with open(env_p, "w", encoding="utf-8") as f:
            f.write("# empty\n")
        return env_p

    def test_fingerprint_dedupe_ignores_volatile_numbers(self):
        with tempfile.TemporaryDirectory() as tmp:
            state_p = os.path.join(tmp, "s.json")
            alerts_p = os.path.join(tmp, "a.jsonl")
            log_p = os.path.join(tmp, "l.log")
            env_p = self._env(tmp)
            orig = alert.SENDERS["webhook"]
            calls = []
            try:
                alert.SENDERS["webhook"] = lambda cfg, text: (calls.append(text), 200)[1]
                ch = [("webhook", {"url": "http://127.0.0.1:9/hook"})]
                with _ExplicitLevels(), redirect_stdout(io.StringIO()):
                    alert.send("replica-stale", "对账副本 31 小时未更新",
                               state_path=state_p, alerts_path=alerts_p, log_path=log_p,
                               env_path=env_p, ch_override=ch)
                    alert.send("replica-stale", "对账副本 32 小时未更新",
                               state_path=state_p, alerts_path=alerts_p, log_path=log_p,
                               env_path=env_p, ch_override=ch)
                # 小时数变化不再绕过 6h 去重（旧版每小时发一条、实际 24 条/天）
                self.assertEqual(len(calls), 1)
                # 不同 tag 不受影响（仍在同一 stub 作用域内，否则会被生产分级表改判）
                with _ExplicitLevels(), redirect_stdout(io.StringIO()):
                    alert.send("disk-high", "对账副本 32 小时未更新",
                               state_path=state_p, alerts_path=alerts_p, log_path=log_p,
                               env_path=env_p, ch_override=ch)
                self.assertEqual(len(calls), 2)
            finally:
                alert.SENDERS["webhook"] = orig

    def test_drain_bundles_high_into_one_message(self):
        with tempfile.TemporaryDirectory() as tmp:
            state_p = os.path.join(tmp, "s.json")
            alerts_p = os.path.join(tmp, "a.jsonl")
            log_p = os.path.join(tmp, "l.log")
            env_p = self._env(tmp)
            orig = alert.SENDERS["webhook"]
            calls = []
            try:
                alert.SENDERS["webhook"] = lambda cfg, text: (calls.append(text), 200)[1]
                ch = [("webhook", {"url": "http://127.0.0.1:9/hook"})]
                with _ExplicitLevels(), redirect_stdout(io.StringIO()):
                    for tag, msg in (("heartbeat", "待注意：备份已 27h 未更新"),
                                     ("replica-stale", "对账副本 31 小时未更新"),
                                     ("unit-fail", "ft-daily.service 执行失败"),
                                     ("kill-switch", "emergency")):
                        alert.send(tag, msg, level="high" if tag != "kill-switch" else "critical",
                                   state_path=state_p, alerts_path=alerts_p, log_path=log_p,
                                   env_path=env_p, ch_override=ch)
                # critical 立即发 1 条；3 条 high 全部延迟
                self.assertEqual(len(calls), 1)
                calls.clear()
                buf = io.StringIO()
                with redirect_stdout(buf):
                    alert.drain(state_path=state_p, env_path=env_p, ch_override=ch, sleep_s=0)
                # 3 条 high 合并成 1 条汇总
                self.assertEqual(len(calls), 1)
                self.assertIn("high 合并", calls[0])
                self.assertIn("heartbeat", calls[0])
                self.assertIn("replica-stale", calls[0])
                drained = json.loads(buf.getvalue())
                self.assertEqual(drained["bundle"]["records"], 3)
                self.assertEqual(drained["bundle"]["delivered"], True)

                buf2 = io.StringIO()
                with redirect_stdout(buf2):
                    alert.status(state_path=state_p, env_path=env_p, ch_override=ch)
                st = json.loads(buf2.getvalue())
                self.assertEqual(st["undelivered"], 0)
                self.assertEqual(st["deferred"], 0)
                self.assertEqual(st["by_level"], {"high": 3, "critical": 1})
            finally:
                alert.SENDERS["webhook"] = orig

    def test_drain_prunes_settled_old_records(self):
        with tempfile.TemporaryDirectory() as tmp:
            state_p = os.path.join(tmp, "s.json")
            env_p = self._env(tmp)
            orig = alert.SENDERS["webhook"]
            try:
                alert.SENDERS["webhook"] = lambda cfg, text: 200
                ch = [("webhook", {"url": "http://127.0.0.1:9/hook"})]
                st = alert._state(state_p)
                st["records"]["old-delivered"] = {
                    "ts": "2020-01-01T00:00:00+00:00", "tag": "x", "msg": "[ft-dryrun] x | h | y",
                    "level": "critical", "channels": {"webhook": {"delivered": True}},
                }
                alert._save_state(st, state_p)
                buf = io.StringIO()
                with redirect_stdout(buf):
                    alert.drain(state_path=state_p, env_path=env_p, ch_override=ch, sleep_s=0)
                out = json.loads(buf.getvalue())
                self.assertEqual(out["pruned"], 1)
                self.assertNotIn("old-delivered", alert._state(state_p)["records"])
            finally:
                alert.SENDERS["webhook"] = orig


if __name__ == "__main__":
    unittest.main()
