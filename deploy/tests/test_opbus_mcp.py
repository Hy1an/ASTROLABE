#!/usr/bin/env python3
"""test_opbus_mcp.py —— 标准本地 MCP Server (opbus_mcp.py) 与安全边界单测。"""
import io
import json
import os
import sys
import tempfile
import unittest
from unittest.mock import patch

from _paths import add_paths

add_paths()

import opbus  # noqa: E402
import opbus_mcp  # noqa: E402
import opverbs  # noqa: E402


class TestOpbusMcpServer(unittest.TestCase):
    """验证 MCP 工具生成、L1 隐藏与拒否、双帧 stdio 传输、限流审计及回环绑定护栏。"""

    def test_tools_list_excludes_l1_and_provides_strict_schemas(self):
        resp = opbus_mcp.handle_jsonrpc({"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {}})
        self.assertIsNotNone(resp)
        tools = resp["result"]["tools"]
        by_name = {t["name"]: t for t in tools}
        self.assertIn("opbus_selfcheck", by_name)
        self.assertIn("opbus_logs", by_name)
        self.assertTrue(by_name["opbus_selfcheck"]["annotations"]["readOnlyHint"])
        self.assertEqual(by_name["opbus_logs"]["inputSchema"]["required"], ["name"])
        self.assertIs(by_name["opbus_logs"]["inputSchema"]["additionalProperties"], False)

        # L1 动词绝不暴露进 tools/list
        for l1_v in ("change.param", "change.strategy", "halt.reset", "whitelist"):
            self.assertNotIn(opbus_mcp.verb_to_tool_name(l1_v), by_name)

        # 原 svc.restart 已移除 webui-gate（单机网关已收编进 astrolabe-webui.service）
        svc_enum = by_name["opbus_svc_restart"]["inputSchema"]["properties"]["name"]["enum"]
        self.assertNotIn("webui-gate", svc_enum)
        self.assertIn("opbus-mcp", svc_enum)

    def test_execute_verb_rate_limit_and_l1_rejection(self):
        with tempfile.TemporaryDirectory() as td:
            req_d = os.path.join(td, "request")
            res_d = os.path.join(td, "result")
            rej_d = os.path.join(td, "rejected")
            done_d = os.path.join(td, "done")
            rate_p = os.path.join(td, "rate.json")
            audit_p = os.path.join(td, "audit.jsonl")
            lock_p = os.path.join(td, ".lock")
            with patch.object(opbus, "ROOT", td), \
                 patch.object(opbus, "REQ", req_d), \
                 patch.object(opbus, "RES", res_d), \
                 patch.object(opbus, "REJ", rej_d), \
                 patch.object(opbus, "DONE", done_d), \
                 patch.object(opbus, "RATE", rate_p), \
                 patch.object(opbus, "AUDIT", audit_p), \
                 patch.object(opbus, "LOCK", lock_p), \
                 patch.object(opbus, "ALERT", os.path.join(td, "missing_alert.py")), \
                 patch.object(opverbs, "RATE_MAX_PER_HOUR", 1):
                # 1) 强行调用 L1 动词必须被拒绝并记审计
                r_l1 = opbus_mcp.handle_jsonrpc({
                    "jsonrpc": "2.0",
                    "id": 10,
                    "method": "tools/call",
                    "params": {"name": "change.param", "arguments": {}},
                })
                self.assertTrue(r_l1["result"]["isError"])
                self.assertTrue(r_l1["result"]["structuredContent"]["l1"])

                # 2) 执行一次安全动作并触发第二次写限流（使用当前 python 打印固定字符串验证执行链）
                with patch.object(opverbs, "PY", sys.executable), \
                     patch.object(opbus, "_run_bounded", return_value=(0, b"ok\n", b"")) as mock_run:
                    r_ok = opbus_mcp.handle_jsonrpc({
                        "jsonrpc": "2.0",
                        "id": 11,
                        "method": "tools/call",
                        "params": {"name": "opbus_ctl_pause", "arguments": {"reason": "单测验证限流与执行"}},
                    })
                    self.assertFalse(r_ok["result"]["isError"])
                    self.assertEqual(mock_run.call_count, 1)

                    r_limit = opbus_mcp.handle_jsonrpc({
                        "jsonrpc": "2.0",
                        "id": 12,
                        "method": "tools/call",
                        "params": {"name": "opbus_ctl_pause", "arguments": {"reason": "第二次立即触发限流"}},
                    })
                    self.assertTrue(r_limit["result"]["isError"])
                    self.assertTrue(r_limit["result"]["structuredContent"]["ratelimited"])

                with open(audit_p, encoding="utf-8") as fh:
                    events = [json.loads(ln)["event"] for ln in fh]
                self.assertIn("reject", events)
                self.assertIn("exec", events)
                self.assertIn("ratelimit", events)

    def test_stdio_dual_framing_and_http_loopback_guard(self):
        # Content-Length (LSP 帧) + NDJSON 行帧混合输入
        m1 = json.dumps({"jsonrpc": "2.0", "id": 1, "method": "ping"}).encode("utf-8")
        m2 = json.dumps({"jsonrpc": "2.0", "id": 2, "method": "initialize", "params": {"protocolVersion": "2024-11-05"}}).encode("utf-8")
        in_bytes = (
            ("Content-Length: %d\r\n\r\n" % len(m1)).encode("ascii")
            + m1
            + b"\n"
            + m2
            + b"\n"
        )
        in_buf = io.BytesIO(in_bytes)
        out_buf = io.BytesIO()
        rc = opbus_mcp.serve_stdio(in_buf=in_buf, out_buf=out_buf)
        self.assertEqual(rc, 0)
        raw_out = out_buf.getvalue().decode("utf-8")
        self.assertIn("Content-Length:", raw_out)
        self.assertIn("astrolabe-opbus-mcp", raw_out)

        # 非回环地址必须拒绝启动 HTTP MCP 服务
        with self.assertRaises(ValueError):
            opbus_mcp.serve_http(host="0.0.0.0", port=8767)

        self.assertEqual(opbus_mcp.selftest(), 0)


if __name__ == "__main__":
    unittest.main(verbosity=2)
