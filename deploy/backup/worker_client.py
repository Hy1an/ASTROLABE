#!/usr/bin/env python3
"""Worker 平台客户端 + 唤醒协议（唯一一份）。

此前 audit_wake.py / exec_once.py / farm_wake.py 各自拷了一份一模一样的
"查状态 → resume/start → 轮询到 running → exec" 逻辑（40 行 × 3，三份相似度
0.64–0.76）。平台 API 一旦变化就要改三处，漏一处就是"审计能跑、农场不能跑";
而且三份轮询参数（36 × 5s）谁也不知道该信哪份。本模块把这段收敛成一份。

对外接口：
  Client(key)                     平台 HTTP 客户端
  Client.call(...) -> (http, json)
  Client.resolve_machine(env) -> machine_id
  Client.get_state(mid) -> (http, state)
  Client.wake(mid, state=None) -> (ok, state)   确保 running（resume → start → 轮询）
  exec_cmd(client, mid, cmd, timeout_seconds, http_timeout=None) -> (http, payload)
  load_env() / log(msg)

环境变量（只给测试与换域名用，生产不设）：
  WORKER_API  平台基址，默认 https://api.worker.example.com
  WORKER_ENV  凭证文件，默认 /etc/worker.env，退 /root/worker-keepalive/.env
"""
import json
import os
import time
import urllib.error
import urllib.request
import uuid

ENV_CANDIDATES = ("/etc/worker.env", "/root/worker-keepalive/.env")
API = "https://api.worker.example.com"


def api_base():
    return os.environ.get("WORKER_API") or API


def env_candidates():
    override = os.environ.get("WORKER_ENV")
    return (override,) if override else ENV_CANDIDATES


def log(msg):
    print(time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()) + " " + msg, flush=True)


def load_env():
    d = {}
    cands = env_candidates()
    env_path = next((p for p in cands if os.path.exists(p)), cands[0])
    for line in open(env_path):
        line = line.strip()
        if line and not line.startswith("#") and "=" in line:
            k, v = line.split("=", 1)
            d[k.strip()] = v.strip().strip('"').strip("'")
    return d


class Client:
    """平台 API 客户端：只做 HTTP，不猜业务。"""

    def __init__(self, key, api=None):
        self.key = key
        self.api = api or api_base()

    def call(self, path, method="GET", body=None, extra=None, timeout=30):
        req = urllib.request.Request(self.api + path,
                                     data=(json.dumps(body).encode() if body is not None else None),
                                     method=method)
        req.add_header("X-API-Key", self.key)
        if body is not None:
            req.add_header("Content-Type", "application/json")
        for k, v in (extra or {}).items():
            req.add_header(k, v)
        try:
            with urllib.request.urlopen(req, timeout=timeout) as r:
                return r.status, json.loads(r.read() or b"{}")
        except urllib.error.HTTPError as e:
            try:
                return e.code, json.loads(e.read() or b"{}")
            except Exception:
                return e.code, {}
        except Exception as e:
            return 0, {"err": "%s: %s" % (type(e).__name__, e)}

    def resolve_machine(self, env):
        mid = env.get("WORKER_MACHINE_ID") or ""
        if mid:
            return mid
        c, j = self.call("/v1/machines")
        ms = j.get("machines") or []
        return (ms[0].get("id") or "") if ms else ""

    def get_state(self, mid):
        c, j = self.call("/v1/machines/%s" % mid)
        return c, (j.get("state") or (j.get("machine") or {}).get("state"))

    def wake(self, mid, state=None, attempts=36, interval=5):
        """确保机器 running：已在跑直接返回；否则 resume → start → 轮询。

        平台 30 分钟闲置自动关机，所以每个入口都要先唤醒；这段状态机原来是三份拷贝。
        """
        if state is None:
            c, state = self.get_state(mid)
        if state == "running":
            return True, state
        for action in ("resume", "start"):
            c, j = self.call("/v1/machines/%s/%s" % (mid, action), "POST", {},
                             {"Idempotency-Key": uuid.uuid4().hex})
            log("POST %s http=%s %s" % (action, c, json.dumps(j)[:100]))
            if c < 400:
                break
        for i in range(attempts):
            time.sleep(interval)
            c, state = self.get_state(mid)
            if state == "running":
                log("awake after %ds" % (interval * (i + 1)))
                return True, state
        log("wake timeout, state=%s" % state)
        return False, state


def exec_cmd(client, mid, cmd, timeout_seconds, http_timeout=None):
    """在机器上跑一条命令；返回 (http, payload)。payload 含 exitCode/stdout/stderr。"""
    http_timeout = http_timeout if http_timeout is not None else timeout_seconds + 20
    return client.call("/v1/machines/%s/exec" % mid, "POST",
                       {"cmd": cmd, "timeoutSeconds": timeout_seconds}, timeout=http_timeout)