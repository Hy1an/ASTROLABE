#!/usr/bin/env python3
"""ops/lib/ftapi.py —— freqtrade REST 客户端（2026-11-24 P1 收敛）。

此前 8 个脚本各写一套（selfcheck / quant_context / p5_watch / equity_dd /
live_status / ft_agent / kill_guard / change）。统一后：一处读凭据、一处登录缓存、
一处超时与错误口径。

用法
----
    from lib.ftapi import Client
    c = Client()
    c.login()                    # Basic 换 Bearer，token 缓存 800s
    bal = c.get("/balance")      # 已带 Authorization
    cfg = Client.dry_run_wallet()# 读 config.json 的 dry_run_wallet

只读为主：本模块不封装下单/撤单（本项目禁止任何交易 POST）。
"""
from __future__ import annotations

import base64
import json
import os
import time
import urllib.error
import urllib.request

from . import common, jsonio

BASE = os.environ.get("FT_API_BASE", "http://127.0.0.1:8899/api/v1")
TOKEN_TTL = 800.0  # freqtrade 默认 JWT 900s，留 100s 余量


class Client:
    def __init__(self, base: str | None = None, timeout: float = 10.0, env_path: str | None = None):
        self.base = (base or BASE).rstrip("/")
        self.timeout = timeout
        self._env = common.read_env(env_path)
        self._token = ""
        self._token_at = 0.0

# 认证
    def _password(self) -> str:
        return (self._env.get("FREQTRADE__API_SERVER__PASSWORD")
                or os.environ.get("FREQTRADE__API_SERVER__PASSWORD") or "")

    def _basic(self) -> str:
        user = self._env.get("FREQTRADE__API_SERVER__USERNAME") or "ftdry"
        raw = ("%s:%s" % (user, self._password())).encode()
        return "Basic " + base64.b64encode(raw).decode()

    def login(self, force: bool = False) -> str:
        if self._token and not force and time.time() - self._token_at < TOKEN_TTL:
            return self._token
        body = self.request("/token/login", method="POST", data=b"", auth=self._basic())
        self._token = body.get("access_token") or ""
        self._token_at = time.time()
        return self._token

# 请求
    def request(self, path: str, method: str = "GET", data=None, auth: str | None = None) -> dict:
        req = urllib.request.Request(self.base + path, method=method, data=data)
        req.add_header("Authorization", auth or ("Bearer " + self.login()))
        req.add_header("Content-Type", "application/json")
        with urllib.request.urlopen(req, timeout=self.timeout) as resp:
            payload = resp.read() or b"{}"
        try:
            return json.loads(payload)
        except ValueError:
            return {}

    def get(self, path: str) -> dict:
        return self.request(path, "GET")

# 常用静态数据
    @staticmethod
    def config() -> dict:
        """读 user_data/config.json（只在本地读，不经过 REST）。"""
        return jsonio.load(common.CONFIG_PATH, {})

    @staticmethod
    def dry_run_wallet() -> float:
        try:
            return float(Client.config().get("dry_run_wallet") or 0)
        except (TypeError, ValueError):
            return 0.0
