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
MAX_LIMITER_KEYS = int(os.environ.get("AUTH_MAX_LIMITER_KEYS", "4096"))
MAX_CONCURRENCY = int(os.environ.get("AUTH_MAX_CONCURRENCY", "64"))
SOCKET_TIMEOUT_SEC = float(os.environ.get("AUTH_SOCKET_TIMEOUT", "15"))
MAX_UPSTREAM_BYTES = 16 * 1024 * 1024

HOP_BASE = {
    "connection", "keep-alive", "proxy-authenticate", "proxy-authorization",
    "te", "trailers", "transfer-encoding", "upgrade",
}


class RateLimiter:
    """线程安全且内存有界的 Basic Auth 失败限流器（防止公网扫描撑爆内存）。"""

    def __init__(
        self,
        max_failures=MAX_AUTH_FAILURES,
        window_sec=FAIL_WINDOW_SEC,
        block_sec=BLOCK_DURATION_SEC,
        max_keys=MAX_LIMITER_KEYS,
    ):
        self.max_failures = int(max_failures)
        self.window_sec = float(window_sec)
        self.block_sec = float(block_sec)
        self.max_keys = max(1, int(max_keys))
        self._lock = threading.Lock()
        self._failures = {}
        self._blocked_until = {}
        self._last_seen = {}

    def _prune(self, key, now):
        dq = self._failures.get(key)
        if not dq:
            return
        cutoff = now - self.window_sec
        while dq and dq[0] < cutoff:
            dq.popleft()
        if not dq:
            self._failures.pop(key, None)
            if key not in self._blocked_until:
                self._last_seen.pop(key, None)

    def _evict_if_needed(self, incoming_key, now):
        if incoming_key in self._failures or incoming_key in self._blocked_until:
            return
        total = len(self._failures) + len(self._blocked_until)
        if total < self.max_keys:
            return
        # 先清全表已过期条目
        for k in list(self._failures):
            self._prune(k, now)
        for k, until in list(self._blocked_until.items()):
            if now >= until:
                self._blocked_until.pop(k, None)
                if k not in self._failures:
                    self._last_seen.pop(k, None)
        # 仍超限时优先淘汰最旧的未封禁 failure 记录，再按需淘汰最早到期 block 记录
        while (len(self._failures) + len(self._blocked_until)) >= self.max_keys:
            if self._failures:
                oldest = min(self._failures, key=lambda k: self._last_seen.get(k, 0.0))
                self._failures.pop(oldest, None)
                if oldest not in self._blocked_until:
                    self._last_seen.pop(oldest, None)
            elif self._blocked_until:
                oldest = min(self._blocked_until, key=lambda k: self._blocked_until[k])
                self._blocked_until.pop(oldest, None)
                self._last_seen.pop(oldest, None)
            else:
                break

    def is_blocked(self, key, now=None):
        t = time.monotonic() if now is None else float(now)
        with self._lock:
            until = self._blocked_until.get(key)
            if until is not None:
                if t < until:
                    return True, max(1, int(until - t + 0.999))
                self._blocked_until.pop(key, None)
                if key not in self._failures:
                    self._last_seen.pop(key, None)
            return False, 0

    def record_failure(self, key, now=None):
        t = time.monotonic() if now is None else float(now)
        with self._lock:
            until = self._blocked_until.get(key)
            if until is not None:
                if t < until:
                    return True, max(1, int(until - t + 0.999))
                self._blocked_until.pop(key, None)
            self._prune(key, t)
            self._evict_if_needed(key, t)
            dq = self._failures.setdefault(key, deque())
            dq.append(t)
            self._last_seen[key] = t
            if len(dq) >= self.max_failures:
                self._blocked_until[key] = t + self.block_sec
                self._failures.pop(key, None)
                return True, max(1, int(self.block_sec + 0.999))
            return False, 0

    def record_success(self, key):
        with self._lock:
            self._failures.pop(key, None)
            self._blocked_until.pop(key, None)
            self._last_seen.pop(key, None)


LIMITER = RateLimiter()
_CONCURRENCY_SEM = threading.BoundedSemaphore(MAX_CONCURRENCY)


def _authorized(header):
    if not header or not header.lower().startswith("basic "):
        return False
    try:
        raw = base64.b64decode(header.split(None, 1)[1]).decode("utf-8", "replace")
    except Exception:
        return False
    user, _, pw = raw.partition(":")
    return (
        hmac.compare_digest(user.encode("utf-8"), AUTH_USER.encode("utf-8"))
        and hmac.compare_digest(pw.encode("utf-8"), AUTH_PASS.encode("utf-8"))
    )


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server_version = "astrolabe-gate"
    timeout = SOCKET_TIMEOUT_SEC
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

    def _send_error_plain(self, status, body, extra_headers=None):
        self.close_connection = True
        try:
            self.send_response(status)
            for hk, hv in (extra_headers or ()):
                self.send_header(hk, hv)
            self.send_header("Connection", "close")
            self.send_header("Content-Type", "text/plain; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError, OSError):
            return
        if self.command != "HEAD":
            self._safe_write(body)

    def _deny(self):
        self._send_error_plain(
            401,
            b"401 Unauthorized\n",
            extra_headers=[("WWW-Authenticate", 'Basic realm="%s", charset="UTF-8"' % REALM)],
        )

    def _too_many(self, retry_after):
        self._send_error_plain(
            429,
            b"429 Too Many Requests\n",
            extra_headers=[("Retry-After", str(int(retry_after)))],
        )

    def _proxy(self):
        if not _CONCURRENCY_SEM.acquire(blocking=False):
            self._send_error_plain(503, b"503 Service Unavailable\n")
            return
        try:
            self._proxy_inner()
        finally:
            _CONCURRENCY_SEM.release()

    def _proxy_inner(self):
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

        # 只读看板网关不接受任何请求体，防止慢包/超大 Content-Length 内存放大或走私
        try:
            req_len = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            req_len = -1
        if req_len != 0 or self.headers.get("Transfer-Encoding"):
            self._send_error_plain(400, b"400 Bad Request\n")
            return

        hdrs = {
            k: v for k, v in self.headers.items()
            if k.lower() not in HOP_BASE and k.lower() not in ("authorization", "content-length")
        }
        hdrs["X-Forwarded-For"] = self.client_address[0]
        hdrs["X-Forwarded-Proto"] = "https"
        conn = http.client.HTTPConnection(UPSTREAM_HOST, UPSTREAM_PORT, timeout=30)
        try:
            conn.request(self.command, self.path, body=None, headers=hdrs)
            resp = conn.getresponse()
            data = resp.read(MAX_UPSTREAM_BYTES + 1)
            if len(data) > MAX_UPSTREAM_BYTES:
                raise ValueError("upstream response exceeds limit")
        except Exception as exc:  # noqa: BLE001
            sys.stderr.write("auth_gate upstream error: %s\n" % exc)
            self._send_error_plain(502, b"502 Bad Gateway\n")
            return
        finally:
            conn.close()

        # 解析 Connection 头中声明的自定义逐跳头名称并一并剥离（RFC 9110 §7.6.1）
        up_conn_tokens = set()
        for k, v in resp.getheaders():
            if k.lower() == "connection":
                for tok in v.split(","):
                    t = tok.strip().lower()
                    if t:
                        up_conn_tokens.add(t)

        is_head = self.command == "HEAD"
        no_body = is_head or resp.status in (204, 304)
        skip_hdrs = HOP_BASE | up_conn_tokens if no_body else (HOP_BASE | up_conn_tokens | {"content-length"})
        try:
            self.send_response(resp.status, resp.reason)
            for k, v in resp.getheaders():
                if k.lower() in skip_hdrs:
                    continue
                self.send_header(k, v)
            if not no_body:
                self.send_header("Content-Length", str(len(data)))
            self.end_headers()
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError, OSError):
            self.close_connection = True
            return
        if not no_body:
            self._safe_write(data)

    do_GET = _proxy
    do_HEAD = _proxy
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
