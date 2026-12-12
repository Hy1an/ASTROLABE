#!/usr/bin/env python3
"""astrolabe.auth —— 收编入单进程 WebUI 的轻量 Basic Auth 与有界防爆破限流器。

职责边界：
  - 默认零认证（AUTH_USER/AUTH_PASS 均为空时直接放行），适配 Cloudflare Access / Tailscale / 本机回环；
  - 若环境显式配置了 AUTH_USER 或 AUTH_PASS，则在 server.py 单进程内直接校验 Basic Auth 并启用 4096 键有界 RateLimiter，
    无需额外部署独立 auth_gate.py 反向代理进程与 astrolabe-webui-gate.service。
"""
import base64
import hmac
import os
import threading
import time
from collections import deque

AUTH_USER = os.environ.get("AUTH_USER", "")
AUTH_PASS = os.environ.get("AUTH_PASS", "")
AUTH_REALM = os.environ.get("AUTH_REALM", "ASTROLABE")

MAX_AUTH_FAILURES = int(os.environ.get("AUTH_MAX_FAILURES", "5"))
FAIL_WINDOW_SEC = float(os.environ.get("AUTH_FAIL_WINDOW_SEC", "300"))
BLOCK_DURATION_SEC = float(os.environ.get("AUTH_BLOCK_SEC", "300"))
MAX_LIMITER_KEYS = int(os.environ.get("AUTH_MAX_LIMITER_KEYS", "4096"))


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
        if (len(self._failures) + len(self._blocked_until)) < self.max_keys:
            return
        for k in list(self._failures):
            self._prune(k, now)
        for k, until in list(self._blocked_until.items()):
            if now >= until:
                self._blocked_until.pop(k, None)
                if k not in self._failures:
                    self._last_seen.pop(k, None)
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


def enabled(user=None, password=None):
    """只要配置了非空 AUTH_USER 或 AUTH_PASS 即开启单进程 Basic Auth 保护。"""
    u = AUTH_USER if user is None else user
    p = AUTH_PASS if password is None else password
    return bool(u or p)


def authorized(header, user=None, password=None):
    """常量时间校验 Basic Auth 凭据（UTF-8 编码防非 ASCII 异常）。"""
    if not header or not header.lower().startswith("basic "):
        return False
    try:
        raw = base64.b64decode(header.split(None, 1)[1]).decode("utf-8", "replace")
    except Exception:
        return False
    got_u, _, got_p = raw.partition(":")
    exp_u = AUTH_USER if user is None else user
    exp_p = AUTH_PASS if password is None else password
    return (
        hmac.compare_digest(got_u.encode("utf-8"), exp_u.encode("utf-8"))
        and hmac.compare_digest(got_p.encode("utf-8"), exp_p.encode("utf-8"))
    )


def client_key(peer_ip, headers):
    """提取限流键：仅当直连来自本地回环反代（如 cloudflared）时才采信转发头。"""
    if peer_ip in ("127.0.0.1", "::1"):
        cf_ip = (headers.get("CF-Connecting-IP") or "").strip()
        if cf_ip:
            return cf_ip
        xff = (headers.get("X-Forwarded-For") or "").split(",")[0].strip()
        if xff:
            return xff
    return peer_ip
