"""读取与容错层：JSON/JSONL/SQLite/引擎 HTTP 的唯一入口，连接与重试都收口在这里。"""
import base64
import json
import os
import sqlite3
import threading
import time

from datetime import datetime, timezone, timedelta
from pathlib import Path

import urllib.error
import urllib.parse
import urllib.request

from . import config, paths

# 引擎 HTTP 客户端
_TOKEN = {"v": None, "at": 0.0}
_LOGIN_FAIL = {"at": 0.0, "err": ""}
TOKEN_TTL = 840
LOGIN_RETRY_INTERVAL = 20.0  # 登录失败后 20 秒内快速熔断，避免连续超时卡死

def _user():
    env_u = os.environ.get("FT_API_USER", "").strip()
    if env_u:
        return env_u
    try:
        env_p = os.path.join(paths.FT_ROOT, ".env")
        if os.path.exists(env_p):
            with open(env_p, encoding="utf-8", errors="ignore") as f:
                for line in f:
                    if line.startswith("FREQTRADE__API_SERVER__USERNAME="):
                        return line.split("=", 1)[1].strip()
    except OSError:
        pass
    return "ftdry"

def _pw():
    env_pw = os.environ.get("FT_API_PASSWORD", "")
    if env_pw:
        return env_pw
    try:
        env_p = os.path.join(paths.FT_ROOT, ".env")
        if os.path.exists(env_p):
            with open(env_p, encoding="utf-8", errors="ignore") as f:
                for line in f:
                    if line.startswith("FREQTRADE__API_SERVER__PASSWORD="):
                        return line.split("=", 1)[1].strip()
    except OSError:
        pass
    return ""

def _login():
    u = _user()
    pw = _pw()
    req = urllib.request.Request(
        config.FT_API + "/api/v1/token/login",
        data=b"",
        method="POST",
        headers={"Authorization": "Basic " + base64.b64encode(f"{u}:{pw}".encode()).decode()}
    )
    with urllib.request.urlopen(req, timeout=5) as r:
        return json.load(r)["access_token"]

_TOKEN_LOCK = threading.Lock()

def ft_get(path):
    global _TOKEN, _LOGIN_FAIL
    now = time.time()
    if _LOGIN_FAIL["at"] > 0 and (now - _LOGIN_FAIL["at"]) < LOGIN_RETRY_INTERVAL:
        return {"error": f"circuit_breaker: {_LOGIN_FAIL['err']}"}

    if _TOKEN["v"] is None or (now - _TOKEN["at"]) > TOKEN_TTL:
        with _TOKEN_LOCK:
            now = time.time()
            if _LOGIN_FAIL["at"] > 0 and (now - _LOGIN_FAIL["at"]) < LOGIN_RETRY_INTERVAL:
                return {"error": f"circuit_breaker: {_LOGIN_FAIL['err']}"}
            if _TOKEN["v"] is None or (now - _TOKEN["at"]) > TOKEN_TTL:
                try:
                    _TOKEN = {"v": _login(), "at": now}
                    _LOGIN_FAIL = {"at": 0.0, "err": ""}
                except Exception as e:
                    _LOGIN_FAIL = {"at": now, "err": str(e)}
                    return {"error": str(e)}

    for attempt in range(2):
        tok = _TOKEN["v"]
        if not tok:
            return {"error": "no_auth_token"}
        req = urllib.request.Request(config.FT_API + path, headers={"Authorization": "Bearer " + tok})
        try:
            with urllib.request.urlopen(req, timeout=5) as r:
                return json.load(r)
        except urllib.error.HTTPError as e:
            if e.code == 401 and attempt == 0:
                with _TOKEN_LOCK:
                    try:
                        _TOKEN = {"v": _login(), "at": time.time()}
                        _LOGIN_FAIL = {"at": 0.0, "err": ""}
                    except Exception as e2:
                        _LOGIN_FAIL = {"at": time.time(), "err": str(e2)}
                        return {"error": str(e2)}
            else:
                return {"error": str(e)}
        except Exception as e:
            return {"error": str(e)}

# 只读文件
def rj(path):
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return {}

def rjl(path, limit=100):
    rows = []
    try:
        with open(path, encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if line:
                    try:
                        rows.append(json.loads(line))
                    except Exception:
                        pass
    except Exception:
        pass
    return rows[-limit:]

# 冻结标的清单
def get_frozen_pairs():
    """优先从 freeze.json 动态读取标的清单，读取失败时回退 25 对默认列表。"""
    fz = rj(paths.FREEZE_PATH)
    pairs = fz.get("pairs") if isinstance(fz, dict) else None
    if isinstance(pairs, list) and pairs:
        return [str(p) for p in pairs]
    return list(config.FROZEN_PAIRS)

# 只读 SQLite
def db():
    """只读 SQLite 连接候选（唯一收口处）：①mode=ro ②immutable=1 ③直连 + query_only。"""
    path = paths.DB_PATH
    attempts = (
        (Path(path).resolve().as_uri() + "?mode=ro", True, False),
        (Path(path).resolve().as_uri() + "?mode=ro&immutable=1", True, False),
        (path, False, True),
    )
    for target, uri, query_only in attempts:
        try:
            con = sqlite3.connect(target, uri=uri, timeout=5)
        except Exception:
            continue
        try:
            con.execute("PRAGMA busy_timeout=10000")
            if query_only:
                con.execute("PRAGMA query_only = ON;")
        except Exception:
            con.close()
            continue
        yield con


def dbq(sql, params=()):
    """单条只读查询：库不存在或三级回退都失败时返回 []。"""
    if not os.path.exists(paths.DB_PATH):
        return []
    for con in db():
        try:
            cur = con.execute(sql, params)
            cols = [d[0] for d in cur.description] if cur.description else []
            return [dict(zip(cols, r)) for r in cur.fetchall()]
        except Exception:
            continue
        finally:
            con.close()
    return []


_TRADES_CNT = {"t": 0.0, "n": 0}
def live_trades_count(ttl=5.0):
    """已闭仓笔数（带 5 秒缓存，避免静态资源请求反复查库）"""
    now = time.time()
    if now - _TRADES_CNT["t"] > ttl:
        rows = dbq("SELECT COUNT(*) AS n FROM trades WHERE is_open=0")
        try:
            _TRADES_CNT["n"] = int(rows[0].get("n") or 0) if rows else 0
        except (TypeError, ValueError, AttributeError):
            _TRADES_CNT["n"] = 0
        _TRADES_CNT["t"] = now
    return _TRADES_CNT["n"]

# 并发与时间
def parallel_map(fn, items, workers=8):
    """并发映射（IO 密集：Freqtrade API / 文件读取）。失败时退化为串行。"""
    try:
        from concurrent.futures import ThreadPoolExecutor
        with ThreadPoolExecutor(max_workers=min(workers, max(1, len(items)))) as ex:
            return list(ex.map(fn, items))
    except Exception:
        return [fn(x) for x in items]

def _parse_iso_dt(ts):
    try:
        return datetime.fromisoformat(str(ts).replace("Z", "+00:00").replace(" ", "T"))
    except Exception:
        return None


def engine_get():
    """取出当前生效的引擎读接口：外部（测试/运维脚本）注入 server.ft_get 时优先用它。"""
    import sys

    for mod_name in ("server", "__main__", "astrolabe.server"):
        mod = sys.modules.get(mod_name)
        if mod is None:
            continue
        cand = mod.__dict__.get("ft_get")
        if callable(cand) and cand is not ft_get:
            return cand
    return ft_get
