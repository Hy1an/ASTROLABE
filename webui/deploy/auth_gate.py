#!/usr/bin/env python3
"""ASTROLABE WebUI 前置 Basic Auth 网关（纯标准库，无第三方依赖）

作用：把只监听回环的看板 (127.0.0.1:8765) 套一层 HTTP Basic 认证，
只监听 127.0.0.1:8766，供 cloudflared 隧道反代到公网。
凭据来自环境变量 AUTH_USER / AUTH_PASS（systemd EnvironmentFile）。
"""
import base64
import hmac
import http.client
import os
import sys
import threading
import time
from collections import deque
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

UPSTREAM_HOST = os.environ.get("UPSTREAM_HOST", "127.0.0.1")
UPSTREAM_PORT = int(os.environ.get("UPSTREAM_PORT", "8765"))
LISTEN_HOST = os.environ.get("LISTEN_HOST", "127.0.0.1")
LISTEN_PORT = int(os.environ.get("LISTEN_PORT", "8766"))
AUTH_USER = os.environ.get("AUTH_USER", "")
AUTH_PASS = os.environ.get("AUTH_PASS", "")
REALM = os.environ.get("AUTH_REALM", "ASTROLABE")

MAX_AUTH_FAILURES = int(os.environ.get("AUTH_MAX_FAILURES", "5"))
FAIL_WINDOW_SEC = float(os.environ.get("AUTH_FAIL_WINDOW_SEC", "300"))
BLOCK_DURATION_SEC = float(os.environ.get("AUTH_BLOCK_SEC", "300"))

HOP = {
    "connection", "keep-alive", "proxy-authenticate", "proxy-authorization",
    "te", "trailers", "transfer-encoding", "upgrade", "content-length",
}


class RateLimiter:
    """线程安全的 Basic Auth 失败限流器（防止公网隧道暴力枚举密码）。"""

    def __init__(self, max_failures=MAX_AUTH_FAILURES, window_sec=FAIL_WINDOW_SEC, block_sec=BLOCK_DURATION_SEC):
        self.max_failures = int(max_failures)
        self.window_sec = float(window_sec)
        self.block_sec = float(block_sec)
        self._lock = threading.Lock()
        self._failures = {}
        self._blocked_until = {}

    def _prune(self, key, now):
        dq = self._failures.get(key)
        if not dq:
            return
        cutoff = now - self.window_sec
        while dq and dq[0] < cutoff:
            dq.popleft()
        if not dq:
            self._failures.pop(key, None)

    def is_blocked(self, key, now=None):
        t = time.monotonic() if now is None else float(now)
        with self._lock:
            until = self._blocked_until.get(key)
            if until is not None:
                if t < until:
                    return True, max(1, int(until - t + 0.999))
                self._blocked_until.pop(key, None)
            return False, 0

    def record_failure(self, key, now=None):
        t = time.monotonic() if now is None else float(now)
        with self._lock:
            until = self._blocked_until.get(key)
            if until is not None and t < until:
                return True, max(1, int(until - t + 0.999))
            self._prune(key, t)
            dq = self._failures.setdefault(key, deque())
            dq.append(t)
            if len(dq) >= self.max_failures:
                self._blocked_until[key] = t + self.block_sec
                self._failures.pop(key, None)
                return True, max(1, int(self.block_sec + 0.999))
            return False, 0

    def record_success(self, key):
        with self._lock:
            self._failures.pop(key, None)
            self._blocked_until.pop(key, None)


LIMITER = RateLimiter()


def _authorized(header):
    if not header or not header.lower().startswith("basic "):
        return False
    try:
        raw = base64.b64decode(header.split(None, 1)[1]).decode("utf-8", "replace")
    except Exception:
        return False
    user, _, pw = raw.partition(":")
    return hmac.compare_digest(user, AUTH_USER) and hmac.compare_digest(pw, AUTH_PASS)


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server_version = "astrolabe-gate"
    limiter = LIMITER

    def log_message(self, fmt, *args):
        sys.stderr.write("%s %s\n" % (self.address_string(), fmt % args))

    def _client_key(self):
        peer = self.client_address[0]
        if peer in ("127.0.0.1", "::1"):
            cf_ip = (self.headers.get("CF-Connecting-IP") or "").strip()
            if cf_ip:
                return cf_ip
            xff = (self.headers.get("X-Forwarded-For") or "").split(",")[0].strip()
            if xff:
                return xff
        return peer

    def _safe_write(self, data):
        """向客户端回写响应体，忽略客户端提前断开导致的 BrokenPipe/ConnectionReset。"""
        try:
            self.wfile.write(data)
            self.wfile.flush()
            return True
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError, OSError):
            self.close_connection = True
            return False

    def _deny(self):
        body = b"401 Unauthorized\n"
        try:
            self.send_response(401)
            self.send_header("WWW-Authenticate", 'Basic realm="%s", charset="UTF-8"' % REALM)
            self.send_header("Content-Type", "text/plain; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError, OSError):
            self.close_connection = True
            return
        if self.command != "HEAD":
            self._safe_write(body)

    def _too_many(self, retry_after):
        body = b"429 Too Many Requests\n"
        try:
            self.send_response(429)
            self.send_header("Retry-After", str(int(retry_after)))
            self.send_header("Content-Type", "text/plain; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError, OSError):
            self.close_connection = True
            return
        if self.command != "HEAD":
            self._safe_write(body)

    def _proxy(self):
        ckey = self._client_key()
        blocked, retry_after = self.limiter.is_blocked(ckey)
        if blocked:
            self._too_many(retry_after)
            return
        if not _authorized(self.headers.get("Authorization")):
            now_blocked, retry_after = self.limiter.record_failure(ckey)
            if now_blocked:
                self._too_many(retry_after)
            else:
                self._deny()
            return
        self.limiter.record_success(ckey)
        try:
            length = max(0, int(self.headers.get("Content-Length") or 0))
        except ValueError:
            length = 0
        try:
            body = self.rfile.read(length) if length else None
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError, OSError):
            self.close_connection = True
            return
        hdrs = {
            k: v for k, v in self.headers.items()
            if k.lower() not in HOP and k.lower() != "authorization"
        }
        hdrs["X-Forwarded-For"] = self.client_address[0]
        hdrs["X-Forwarded-Proto"] = "https"
        conn = http.client.HTTPConnection(UPSTREAM_HOST, UPSTREAM_PORT, timeout=30)
        try:
            conn.request(self.command, self.path, body=body, headers=hdrs)
            resp = conn.getresponse()
            data = resp.read()
        except Exception as exc:
            msg = ("502 Bad Gateway: %s\n" % exc).encode()
            try:
                self.send_response(502)
                self.send_header("Content-Type", "text/plain; charset=utf-8")
                self.send_header("Content-Length", str(len(msg)))
                self.end_headers()
            except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError, OSError):
                self.close_connection = True
                return
            if self.command != "HEAD":
                self._safe_write(msg)
            return
        finally:
            conn.close()
        try:
            self.send_response(resp.status, resp.reason)
            for k, v in resp.getheaders():
                if k.lower() in HOP:
                    continue
                self.send_header(k, v)
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError, OSError):
            self.close_connection = True
            return
        if self.command != "HEAD":
            self._safe_write(data)

    do_GET = _proxy
    do_HEAD = _proxy
    do_POST = _proxy
    do_OPTIONS = _proxy


def main():
    if not AUTH_USER or not AUTH_PASS:
        sys.exit("AUTH_USER/AUTH_PASS 未设置，拒绝启动")
    ThreadingHTTPServer.allow_reuse_address = True
    srv = ThreadingHTTPServer((LISTEN_HOST, LISTEN_PORT), Handler)
    print("gate http://%s:%d -> %s:%d" % (LISTEN_HOST, LISTEN_PORT, UPSTREAM_HOST, UPSTREAM_PORT), flush=True)
    srv.serve_forever()


if __name__ == "__main__":
    main()
