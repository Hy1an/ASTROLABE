#!/usr/bin/env python3
"""opbus_mcp.py —— ASTROLABE 标准本地 MCP Server（纯标准库，接管 opbus + opverbs）。

用标准 Model Context Protocol (MCP JSON-RPC 2.0) 取代「共享目录扔 JSON + systemd .path 轮询」，
同时保持安全边界不变：
  1. L1 动词与 policy 禁调动词绝不出现在 tools/list，强行调用由 opverbs + opbus 双重拒绝并审计；
  2. 每个固定动词自动派生强类型 inputSchema（additionalProperties=false）；
  3. 底层复用 opbus.execute_verb()，持宿主文件锁直接执行，保留速率限制、8KB 截断与审计告警；
  4. 支持 stdio（Content-Length / NDJSON 双帧）、Unix Domain Socket 与严格回环 HTTP (127.0.0.1) 三种传输。
"""
from __future__ import annotations

import argparse
import http.server
import json
import os
import socket
import sys
from typing import Any

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import opbus  # noqa: E402
import opverbs  # noqa: E402

try:
    from lib import policy as _policy  # noqa: E402
except Exception:  # noqa: BLE001
    _policy = None

PROTOCOL_VERSION = "2024-11-05"
SERVER_INFO = {"name": "astrolabe-opbus-mcp", "version": "1.0.0"}
LOOPBACK_HOSTS = {"127.0.0.1", "localhost", "::1"}
MAX_HTTP_BODY = 65536


def verb_to_tool_name(verb: str) -> str:
    """将 opverbs 动词名转为符合 MCP 命名规范的工具名（仅含字母/数字/下划线）。"""
    return "opbus_" + verb.replace(".", "_")


def _ai_forbidden_verbs() -> set[str]:
    if _policy is None:
        return set()
    locks = _policy.hard_locks() or {}
    return set(locks.get("ai_forbidden_verbs") or ()) | set(locks.get("human_only_verbs") or ())


def _schema_for_verb(verb: str) -> dict[str, Any]:
    """为 opverbs 目录中的每个动词生成严格 JSON Schema。"""
    reason_prop = {
        "type": "string",
        "minLength": 4,
        "maxLength": 200,
        "description": "操作原因（必填，≥4 字，写入主机审计）",
    }
    schemas: dict[str, dict[str, Any]] = {
        "report": {
            "type": "object",
            "properties": {
                "name": {"type": "string", "enum": sorted(opverbs.REPORTS), "description": "白名单报告名"},
            },
            "required": ["name"],
            "additionalProperties": False,
        },
        "logs": {
            "type": "object",
            "properties": {
                "name": {"type": "string", "enum": sorted(opverbs.LOGS), "description": "服务名"},
                "lines": {"type": "integer", "minimum": 1, "maximum": 200, "default": 40, "description": "日志行数"},
            },
            "required": ["name"],
            "additionalProperties": False,
        },
        "gate.set": {
            "type": "object",
            "properties": {
                "value": {"type": "integer", "minimum": 3, "maximum": 5, "default": 3, "description": "广度阈值 3..5"},
                "evidence": {"type": "string", "minLength": 12, "maxLength": 400, "description": "value>3 时必填证据"},
                "reason": reason_prop,
            },
            "required": ["reason"],
            "additionalProperties": False,
        },
        "auto.candidate": {
            "type": "object",
            "properties": {
                "name": {"type": "string", "pattern": r"^auto-[a-z0-9][a-z0-9_-]{0,63}\.json$"},
                "reason": reason_prop,
            },
            "required": ["name", "reason"],
            "additionalProperties": False,
        },
        "svc.restart": {
            "type": "object",
            "properties": {
                "name": {"type": "string", "enum": sorted(opverbs.RESTARTABLE), "description": "允许重启的白名单服务"},
                "reason": reason_prop,
            },
            "required": ["name", "reason"],
            "additionalProperties": False,
        },
        "propose.change": {
            "type": "object",
            "properties": {
                "kind": {"type": "string", "enum": ["ops", "param", "strategy", "whitelist"]},
                "title": {"type": "string", "minLength": 4, "maxLength": 120},
                "detail": {"type": "string", "maxLength": 600},
                "evidence": {"type": "string", "maxLength": 400},
                "reason": reason_prop,
            },
            "required": ["kind", "title", "reason"],
            "additionalProperties": False,
        },
        "bt.run": {
            "type": "object",
            "properties": {
                "strategy": {"type": "string", "pattern": r"^[A-Za-z][A-Za-z0-9_]{2,48}(\.py)?$"},
                "timerange": {"type": "string", "pattern": r"^\d{8}-(\d{8})?$"},
            },
            "required": ["timerange"],
            "additionalProperties": False,
        },
        "self.soul_append": {
            "type": "object",
            "properties": {
                "text": {"type": "string", "minLength": 20, "maxLength": 8000},
                "reason": reason_prop,
            },
            "required": ["text", "reason"],
            "additionalProperties": False,
        },
        "self.cron_add": {
            "type": "object",
            "properties": {
                "name": {"type": "string", "pattern": r"^(hermes-|astrolabe-research-)[a-z0-9-]{1,40}$"},
                "expr": {"type": "string", "description": "5 段 cron 表达式，分钟段不可为 *"},
                "prompt": {"type": "string", "minLength": 20, "maxLength": 4000},
                "reason": reason_prop,
            },
            "required": ["name", "expr", "prompt", "reason"],
            "additionalProperties": False,
        },
        "self.cron_edit": {
            "type": "object",
            "properties": {
                "name": {"type": "string", "pattern": r"^(hermes-|astrolabe-research-)[a-z0-9-]{1,40}$"},
                "prompt": {"type": "string", "minLength": 20, "maxLength": 4000},
                "reason": reason_prop,
            },
            "required": ["name", "prompt", "reason"],
            "additionalProperties": False,
        },
        "decide.log": {
            "type": "object",
            "properties": {
                "action": {"type": "string", "pattern": r"^[a-z0-9][a-z0-9_.-]{0,63}$"},
                "why": {"type": "string", "minLength": 4, "maxLength": 400},
                "outcome": {"type": "string", "maxLength": 200},
            },
            "required": ["action", "why"],
            "additionalProperties": False,
        },
    }
    if verb in schemas:
        return schemas[verb]
    if verb in ("ctl.pause", "ctl.resume", "run.cycle", "daily.dry", "heal.farm", "ctl.kill"):
        return {
            "type": "object",
            "properties": {"reason": reason_prop},
            "required": ["reason"],
            "additionalProperties": False,
        }
    return {"type": "object", "properties": {}, "additionalProperties": False}


def build_tool_definitions() -> list[dict[str, Any]]:
    """导出对 AI 合法可见的 MCP Tool 清单（自动过滤 L1 及 policy 禁用动词）。"""
    forbidden = _ai_forbidden_verbs()
    tools: list[dict[str, Any]] = []
    for verb in sorted(opverbs.VERBS):
        vdef = opverbs.VERBS[verb]
        if vdef["risk"] == opverbs.L1 or verb in forbidden:
            continue
        tools.append({
            "name": verb_to_tool_name(verb),
            "description": "[%s] %s (verb=%s)" % (vdef["risk"], vdef["doc"], verb),
            "inputSchema": _schema_for_verb(verb),
            "annotations": {
                "readOnlyHint": vdef["risk"] == opverbs.READ,
                "destructiveHint": verb == "ctl.kill",
                "idempotentHint": verb in ("farm.collect", "heal.farm", "selfcheck", "snapshot", "gate.set"),
            },
        })
    return tools


def tool_name_to_verb(name: str) -> str | None:
    """将 MCP 工具名映射回 opverbs 动词名（支持 opbus_* 及原始动词名）。"""
    if name in opverbs.VERBS:
        return name
    for verb in opverbs.VERBS:
        if verb_to_tool_name(verb) == name:
            return verb
    return None


def _rpc_result(req_id: Any, result: dict[str, Any]) -> dict[str, Any]:
    return {"jsonrpc": "2.0", "id": req_id, "result": result}


def _rpc_error(req_id: Any, code: int, message: str, data: Any = None) -> dict[str, Any]:
    err: dict[str, Any] = {"code": code, "message": message}
    if data is not None:
        err["data"] = data
    return {"jsonrpc": "2.0", "id": req_id, "error": err}


def handle_jsonrpc(msg: Any, executor=None) -> dict[str, Any] | None:
    """处理单条 MCP JSON-RPC 2.0 请求；notification（无 id）返回 None。"""
    if not isinstance(msg, dict):
        return _rpc_error(None, -32600, "Invalid Request: root must be object")
    if msg.get("jsonrpc") != "2.0":
        return _rpc_error(msg.get("id"), -32600, "Invalid Request: jsonrpc must be '2.0'")

    method = msg.get("method")
    req_id = msg.get("id")
    is_notification = "id" not in msg

    if not isinstance(method, str) or not method:
        return None if is_notification else _rpc_error(req_id, -32600, "Invalid Request: missing method")

    if method == "notifications/initialized" or method.startswith("notifications/"):
        return None

    params = msg.get("params")
    if params is None:
        params = {}
    if not isinstance(params, dict):
        return None if is_notification else _rpc_error(req_id, -32602, "Invalid params: must be object")

    if method == "initialize":
        client_proto = params.get("protocolVersion")
        proto = str(client_proto) if isinstance(client_proto, str) and client_proto else PROTOCOL_VERSION
        return _rpc_result(req_id, {
            "protocolVersion": proto,
            "capabilities": {"tools": {"listChanged": False}},
            "serverInfo": SERVER_INFO,
        })

    if method == "ping":
        return _rpc_result(req_id, {})

    if method == "tools/list":
        return _rpc_result(req_id, {"tools": build_tool_definitions()})

    if method == "tools/call":
        tname = params.get("name")
        if not isinstance(tname, str) or not tname:
            return _rpc_error(req_id, -32602, "Invalid params: missing tool name")
        arguments = params.get("arguments")
        if arguments is None:
            arguments = {}
        if not isinstance(arguments, dict):
            return _rpc_error(req_id, -32602, "Invalid params: arguments must be object")
        verb = tool_name_to_verb(tname)
        if verb is None:
            return _rpc_error(req_id, -32602, "Unknown tool: %s" % tname)

        run_fn = executor or opbus.execute_verb
        rid = "mcp-%s" % (str(req_id) if req_id is not None else "0")
        res = run_fn({"verb": verb, "args": arguments}, rid=rid)
        is_err = not bool(res.get("ok"))
        text_payload = json.dumps(res, ensure_ascii=False)
        return _rpc_result(req_id, {
            "content": [{"type": "text", "text": text_payload}],
            "structuredContent": res,
            "isError": is_err,
        })

    return None if is_notification else _rpc_error(req_id, -32601, "Method not found: %s" % method)


def _read_stdio_message(in_buf) -> tuple[dict[str, Any] | None, str]:
    """同时兼容 MCP Content-Length 帧与 NDJSON 行帧；EOF 时返回 (None, 'eof')。"""
    while True:
        line = in_buf.readline()
        if not line:
            return None, "eof"
        if line in (b"\r\n", b"\n"):
            continue
        lower = line.lower()
        if lower.startswith(b"content-length:"):
            try:
                length = int(line.split(b":", 1)[1].strip())
            except ValueError as exc:
                raise ValueError("invalid Content-Length header") from exc
            if length < 0 or length > MAX_HTTP_BODY:
                raise ValueError("Content-Length out of bounds: %d" % length)
            while True:
                hdr = in_buf.readline()
                if not hdr or hdr in (b"\r\n", b"\n"):
                    break
            body = in_buf.read(length)
            if len(body) != length:
                raise ValueError("unexpected EOF in Content-Length frame")
            return json.loads(body.decode("utf-8")), "lsp"
        return json.loads(line.decode("utf-8")), "ndjson"


def _write_stdio_message(out_buf, payload: dict[str, Any], framing: str) -> None:
    raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    if framing == "lsp":
        header = ("Content-Length: %d\r\n\r\n" % len(raw)).encode("ascii")
        out_buf.write(header + raw)
    else:
        out_buf.write(raw + b"\n")
    out_buf.flush()


def serve_stdio(in_buf=None, out_buf=None, executor=None) -> int:
    """运行标准输入输出 MCP Server 循环。"""
    rbuf = in_buf or sys.stdin.buffer
    wbuf = out_buf or sys.stdout.buffer
    while True:
        try:
            msg, framing = _read_stdio_message(rbuf)
        except Exception as exc:  # noqa: BLE001
            _write_stdio_message(wbuf, _rpc_error(None, -32700, "Parse error: %s" % exc), "ndjson")
            continue
        if msg is None:
            return 0
        resp = handle_jsonrpc(msg, executor=executor)
        if resp is not None:
            _write_stdio_message(wbuf, resp, framing)


def serve_unix(socket_path: str, executor=None) -> int:
    """运行基于 Unix Domain Socket 的受控本地 MCP Server（仅 POSIX 支持）。"""
    if not hasattr(socket, "AF_UNIX"):
        print("opbus_mcp: 当前平台不支持 AF_UNIX socket", file=sys.stderr)
        return 2
    parent = os.path.dirname(os.path.abspath(socket_path))
    os.makedirs(parent, exist_ok=True)
    if os.path.exists(socket_path):
        os.unlink(socket_path)
    srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    srv.bind(socket_path)
    try:
        os.chmod(socket_path, 0o660)
    except OSError:
        pass
    srv.listen(16)
    try:
        while True:
            conn, _ = srv.accept()
            with conn:
                rf = conn.makefile("rb")
                wf = conn.makefile("wb")
                try:
                    serve_stdio(in_buf=rf, out_buf=wf, executor=executor)
                finally:
                    rf.close()
                    wf.close()
    except KeyboardInterrupt:
        return 0
    finally:
        srv.close()
        if os.path.exists(socket_path):
            os.unlink(socket_path)


def _make_http_handler(executor=None):
    class _McpHttpHandler(http.server.BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"
        timeout = 30

        def log_message(self, fmt, *args):
            pass

        def _send_json(self, status: int, obj: Any) -> None:
            raw = b"" if obj is None else json.dumps(obj, ensure_ascii=False).encode("utf-8")
            self.send_response(status)
            if obj is not None:
                self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            if raw:
                self.wfile.write(raw)

        def do_GET(self):
            if self.path == "/healthz":
                self._send_json(200, {"ok": True, "server": SERVER_INFO})
                return
            self._send_json(404, {"error": "not_found"})

        def do_POST(self):
            if self.path not in ("/mcp", "/"):
                self._send_json(404, {"error": "not_found"})
                return
            try:
                length = int(self.headers.get("Content-Length") or "0")
            except ValueError:
                self._send_json(400, _rpc_error(None, -32700, "invalid Content-Length"))
                return
            if length <= 0 or length > MAX_HTTP_BODY:
                self.close_connection = True
                self._send_json(413 if length > MAX_HTTP_BODY else 400,
                                _rpc_error(None, -32600, "body size rejected: %d" % length))
                return
            raw = self.rfile.read(length)
            try:
                msg = json.loads(raw.decode("utf-8"))
            except Exception as exc:  # noqa: BLE001
                self._send_json(400, _rpc_error(None, -32700, "Parse error: %s" % exc))
                return
            resp = handle_jsonrpc(msg, executor=executor)
            if resp is None:
                self._send_json(202, None)
            else:
                self._send_json(200, resp)

    return _McpHttpHandler


def serve_http(host: str = "127.0.0.1", port: int = 8767, executor=None) -> int:
    """严格仅允许绑定回环地址的本地 HTTP MCP Server。"""
    if host not in LOOPBACK_HOSTS:
        raise ValueError("安全拒绝：opbus_mcp HTTP 模式只允许回环绑定，收到 host=%r" % (host,))
    http.server.ThreadingHTTPServer.allow_reuse_address = True
    srv = http.server.ThreadingHTTPServer((host, int(port)), _make_http_handler(executor=executor))
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        return 0
    finally:
        srv.server_close()
    return 0


def selftest() -> int:
    """无副作用自检：初始化、工具目录导出（不含 L1）、L1 拒绝与参数 Schema 验证。"""
    init_resp = handle_jsonrpc({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": PROTOCOL_VERSION}})
    assert init_resp and init_resp["result"]["serverInfo"]["name"] == SERVER_INFO["name"]

    list_resp = handle_jsonrpc({"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}})
    assert list_resp is not None
    tools = list_resp["result"]["tools"]
    names = {t["name"] for t in tools}
    assert "opbus_selfcheck" in names
    assert "opbus_logs" in names
    for l1_verb in ("change.param", "change.strategy", "halt.reset", "whitelist"):
        assert verb_to_tool_name(l1_verb) not in names, "L1 动词不应出现在 tools/list: %s" % l1_verb

    seen_calls = []

    def _fake_exec(req, rid=None):
        seen_calls.append((req, rid))
        try:
            opverbs.validate(req)
        except opverbs.L1Error as exc:
            return {"id": rid, "ok": False, "rejected": True, "l1": True, "why": str(exc)}
        except opverbs.ArgError as exc:
            return {"id": rid, "ok": False, "rejected": True, "l1": False, "why": str(exc)}
        return {"id": rid, "verb": req["verb"], "ok": True, "rc": 0, "output": "ok"}

    l1_resp = handle_jsonrpc({
        "jsonrpc": "2.0",
        "id": 3,
        "method": "tools/call",
        "params": {"name": "change.param", "arguments": {}},
    }, executor=_fake_exec)
    assert l1_resp and l1_resp["result"]["isError"] is True
    assert l1_resp["result"]["structuredContent"]["l1"] is True

    ok_resp = handle_jsonrpc({
        "jsonrpc": "2.0",
        "id": 4,
        "method": "tools/call",
        "params": {"name": "opbus_selfcheck", "arguments": {}},
    }, executor=_fake_exec)
    assert ok_resp and ok_resp["result"]["isError"] is False
    assert seen_calls[-1][0]["verb"] == "selfcheck"

    print("opbus_mcp selftest: OK (tools=%d)" % len(tools))
    return 0


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="ASTROLABE opbus 标准本地 MCP Server")
    ap.add_argument("--transport", choices=("stdio", "unix", "http"), default="stdio")
    ap.add_argument("--socket", default="/srv/ft-dryrun/opbus/mcp.sock", help="Unix Domain Socket 路径")
    ap.add_argument("--host", default="127.0.0.1", help="HTTP 模式绑定地址（仅限回环）")
    ap.add_argument("--port", type=int, default=8767, help="HTTP 模式端口")
    ap.add_argument("--catalog-json", action="store_true", help="输出 MCP tools/list JSON 并退出")
    ap.add_argument("--selftest", action="store_true", help="执行 MCP 协议与隔离边界自检")
    args = ap.parse_args(argv)

    if args.selftest:
        return selftest()
    if args.catalog_json:
        print(json.dumps({"tools": build_tool_definitions()}, ensure_ascii=False, indent=2))
        return 0
    if args.transport == "stdio":
        return serve_stdio()
    if args.transport == "unix":
        return serve_unix(args.socket)
    try:
        return serve_http(host=args.host, port=args.port)
    except ValueError as exc:
        print(str(exc), file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
