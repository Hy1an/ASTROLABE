#!/usr/bin/env python3
"""交易状态实时快照（P0 AI-2.1，2026-11-19）。

判读层只能读 /srv/ft-dryrun/reports 的只读挂载，而 freqtrade 的真实状态在容器内的
REST API（127.0.0.1:8899）。本脚本以**只读**方式取一次，落成 reports/live_status.json，
供 brief_pack / query.py / 晨报使用。

安全约束：
- 只调用 token 登录 + GET 接口，绝不调用 forceenter/forceexit/start/stop/reload 等写接口；
- 凭证从 /etc/astrolabe-webui-api.env(600) 读取，只在内存里用，绝不写进输出或日志；
- API 只连 127.0.0.1。

2026-11-24（P1 收敛）：输出路径与原子写/时间戳收敛到 ops/lib（common / jsonio）。
REST 客户端**刻意保留**本文件自带的 urllib 实现：本脚本的凭证来源是
/etc/astrolabe-webui-api.env 的 FT_API_USER / FT_API_PASSWORD（不是 /srv/ft-dryrun/.env 的
FREQTRADE__API_SERVER__* ），超时是 8s，且失败时要按 HTTP / 异常分类型保留原始错误文本，
lib.ftapi.Client 的语义（Bearer 缓存、超时默认 10s、失败抛异常）与这些要求不一致。
"""
import base64
import json
import os
import sys
import time
import urllib.error
import urllib.request

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from lib import jsonio  # noqa: E402
from lib.common import REPORTS  # noqa: E402

ENV_FILE = "/etc/astrolabe-webui-api.env"
API = "http://127.0.0.1:8899/api/v1"
OUT = os.path.join(REPORTS, "live_status.json")
TIMEOUT = 8


def creds():
    values = {}
    try:
        with open(ENV_FILE, encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if not line or line.startswith("#") or "=" not in line:
                    continue
                key, val = line.split("=", 1)
                values[key.strip()] = val.strip().strip('"').strip("'")
    except OSError:
        return None, None
    return values.get("FT_API_USER"), values.get("FT_API_PASSWORD")


def _post(url, data, headers):
    req = urllib.request.Request(url, data=data, headers=headers, method="POST")
    with urllib.request.urlopen(req, timeout=TIMEOUT) as resp:
        return json.loads(resp.read().decode())


def _get(path, token):
    req = urllib.request.Request(API + path, headers={"Authorization": "Bearer " + token,
                                                      "Accept": "application/json"})
    with urllib.request.urlopen(req, timeout=TIMEOUT) as resp:
        return json.loads(resp.read().decode())


def login(user, pw):
    basic = base64.b64encode(("%s:%s" % (user, pw)).encode()).decode()
    payload = _post(API + "/token/login", b"{}",
                    {"Authorization": "Basic " + basic, "Accept": "application/json"})
    return payload.get("access_token")


def _whitelist(payload):
    """/whitelist 返回 {"whitelist": [...], "method": .., "length": ..}，兼容裸列表。"""
    pairs = payload.get("whitelist") if isinstance(payload, dict) else payload
    pairs = pairs or []
    return {"count": len(pairs), "sample": sorted(pairs)[:5], "method": (payload or {}).get("method")
            if isinstance(payload, dict) else None}


def collect():
    started = time.time()
    out = {"as_of": jsonio.now_iso(),
           "ok": False, "source": "freqtrade-rest", "api": API}
    user, pw = creds()
    if not user or not pw:
        out["error"] = "凭证文件不可读或缺少 FT_API_USER/FT_API_PASSWORD"
        return out
    try:
        token = login(user, pw)
        if not token:
            out["error"] = "登录成功但没有 access_token"
            return out
        status = _get("/status", token)
        profit = _get("/profit", token)
        balance = _get("/balance", token)
        whitelist = _get("/whitelist", token)
        cfg = _get("/show_config", token)
    except urllib.error.HTTPError as exc:
        out["error"] = "HTTP %s %s" % (exc.code, str(exc.reason)[:80])
        return out
    except Exception as exc:  # noqa: BLE001
        out["error"] = "%s: %s" % (type(exc).__name__, str(exc)[:140])
        return out

    trades = status if isinstance(status, list) else []
    out.update({
        "ok": True,
        "latency_ms": int((time.time() - started) * 1000),
        "engine": {
            "state": (cfg or {}).get("state"),
            "dry_run": (cfg or {}).get("dry_run"),
            "strategy": (cfg or {}).get("strategy"),
            "max_open_trades": (cfg or {}).get("max_open_trades"),
            "stake_amount": (cfg or {}).get("stake_amount"),
            "timeframe": ((cfg or {}).get("timeframe") or (cfg or {}).get("timeframe_detail")),
        },
        "trades": {
            "open_count": len(trades),
            "open_profit_abs": round(sum(float(t.get("profit_abs") or 0) for t in trades), 4),
            "open_pairs": [t.get("pair") for t in trades][:10],
        },
        "profit": {
            "profit_closed_coin": (profit or {}).get("profit_closed_coin"),
            "profit_all_coin": (profit or {}).get("profit_all_coin"),
            "profit_all_percent": (profit or {}).get("profit_all_percent"),
            "winrate": (profit or {}).get("winrate"),
            "closed_trade_count": (profit or {}).get("closed_trade_count"),
            "trade_count": (profit or {}).get("trade_count"),
        },
        "balance": {
            "total": (balance or {}).get("total"),
            "free": (balance or {}).get("free"),
        },
        "whitelist": _whitelist(whitelist),
    })
    return out


def main(argv=None):
    args = argv if argv is not None else sys.argv[1:]
    data = collect()
    if not data.get("ok"):
        data.setdefault("consecutive_fail", _bump_fail())
    else:
        _reset_fail()
    if "--json" in args:
        print(json.dumps(data, ensure_ascii=False))
        return 0 if data.get("ok") else 1
    jsonio.write_atomic(OUT, data)
    os.chmod(OUT, 0o644)  # mkstemp 默认 0600；报告要对判读层/容器可读
    if data.get("ok"):
        eng, pr = data["engine"], data["profit"]
        print("live_status: ok state=%s dry_run=%s open=%s closed_pnl=%s whitelist=%s latency=%sms" % (
            eng.get("state"), eng.get("dry_run"), data["trades"]["open_count"],
            pr.get("profit_closed_coin"), data["whitelist"]["count"], data.get("latency_ms")))
        return 0
    print("live_status: FAILED %s" % data.get("error"))
    return 1


FAIL_FILE = "/run/ft-live-status.fail"


def _bump_fail():
    n = 1
    try:
        with open(FAIL_FILE, encoding="utf-8") as f:
            n = int((f.read().strip() or "0")) + 1
    except (OSError, ValueError):
        n = 1
    try:
        with open(FAIL_FILE, "w", encoding="utf-8") as f:
            f.write(str(n))
    except OSError:
        pass
    return n


def _reset_fail():
    try:
        os.unlink(FAIL_FILE)
    except OSError:
        pass


if __name__ == "__main__":
    sys.exit(main())
