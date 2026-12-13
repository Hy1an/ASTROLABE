#!/usr/bin/env python3
"""ft-agent —— 常驻确定性观测 agent（I/O 适配层 + 周期调度）。

纯规则评估与报告渲染已抽离至 `ops/risk/agent_rules.py`；本文件负责：
  - 只读 REST / systemd / 文件系统 / SQLite（mode=ro）采样
  - 报告落盘、6 小时告警去重、经 alert.sh 发送告警、CLI 入口

硬约束（代码层与单元测试双重保障）：
  - 不持交易所密钥，不调用任何下单/撤单/改参数接口（全脚本仅 1 处引擎登录 POST）
  - 不写引擎数据库（SQLite 强制 mode=ro + PRAGMA busy_timeout=10000）
  - 无外部 LLM 调用（自然语言晨报与互动统一由真 Hermes 网关负责）
"""
from __future__ import annotations

import argparse
import base64
import hashlib
import json
import os
import sqlite3
import subprocess
import sys
import time
import traceback
import urllib.error
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from lib import jsonio  # noqa: E402
from lib.common import APP, OPS, PY, SRV, is_single_node  # noqa: E402
from risk import agent_rules as rules  # noqa: E402

ROOT = Path("/srv/ft-agent")
STATE = ROOT / "state"
OUT = ROOT / "out"
LOGS = ROOT / "logs"

FT = Path(APP)
API = "http://127.0.0.1:8899"

CYCLE_SECONDS = int(os.environ.get("FT_AGENT_CYCLE", "300"))
ALERT_DEDUPE_H = 6.0
HTTP_TIMEOUT = 8

# 向后兼容重导出（规则常量与纯规则函数均在 risk/agent_rules.py）
EXPECTED_TIMERS = rules.EXPECTED_TIMERS
EXPECTED_SERVICES = rules.EXPECTED_SERVICES
SEV_ORDER = rules.SEV_ORDER
finding = rules.finding
_open_trades = rules.open_trades_count
_equity = rules.equity_total
check_engine = rules.check_engine
check_services = rules.check_services
check_hermes_gateway = rules.check_hermes_gateway
check_halt = rules.check_halt
check_alerts = rules.check_alerts
check_logs = rules.check_logs
check_host = rules.check_host


def now():
    return datetime.now(timezone.utc)


def iso(dt=None):
    """UTC ISO8601，秒级，带 Z —— 格式的唯一来源是 lib.jsonio.now_iso()。"""
    if dt is None:
        return jsonio.now_iso()
    return dt.strftime("%Y-%m-%dT%H:%M:%SZ")


def ensure_dirs():
    for d in (STATE, OUT, LOGS):
        d.mkdir(parents=True, exist_ok=True)


def log(msg):
    line = "%s %s" % (iso(), msg)
    print(line, flush=True)
    try:
        with (LOGS / "agent.log").open("a", encoding="utf-8") as f:
            f.write(line + "\n")
    except OSError:
        pass


def _api_creds():
    cfg = json.loads((FT / "user_data/config.json").read_text(encoding="utf-8"))
    user = cfg.get("api_server", {}).get("username", "ftdry")
    pw = ""
    for line in (FT / ".env").read_text(encoding="utf-8").splitlines():
        if line.startswith("FREQTRADE__API_SERVER__PASSWORD="):
            pw = line.split("=", 1)[1].strip()
    return user, pw


_TOKEN = {"value": None, "at": 0.0}
TOKEN_TTL_S = 840


def _login():
    user, pw = _api_creds()
    req = urllib.request.Request(
        API + "/api/v1/token/login",
        data=b"",
        method="POST",
        headers={"Authorization": "Basic " + base64.b64encode(("%s:%s" % (user, pw)).encode()).decode()},
    )
    with urllib.request.urlopen(req, timeout=HTTP_TIMEOUT) as r:
        return json.load(r)["access_token"]


def api(path):
    global _TOKEN
    if not path.startswith("/api/v1/"):
        raise ValueError("agent 只允许调用 /api/v1/ 的只读接口")
    if _TOKEN["value"] is None or time.time() - _TOKEN["at"] > TOKEN_TTL_S:
        _TOKEN = {"value": _login(), "at": time.time()}
    req = urllib.request.Request(API + path, headers={"Authorization": "Bearer " + _TOKEN["value"]})
    try:
        with urllib.request.urlopen(req, timeout=HTTP_TIMEOUT) as r:
            return json.load(r)
    except urllib.error.HTTPError as e:
        if e.code != 401:
            raise
        _TOKEN = {"value": _login(), "at": time.time()}
        req = urllib.request.Request(API + path, headers={"Authorization": "Bearer " + _TOKEN["value"]})
        with urllib.request.urlopen(req, timeout=HTTP_TIMEOUT) as r:
            return json.load(r)


def sh(cmd, timeout=10, env=None):
    try:
        p = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout, env=env)
        return (p.stdout or "").strip()
    except Exception:
        return ""


def _newest_candle_age_h():
    best = None
    data_root = FT / "user_data/data"
    ex_dirs = []
    try:
        cfg = json.loads((FT / "user_data/config.json").read_text(encoding="utf-8"))
        ex_name = str((cfg.get("exchange") or {}).get("name") or "okx").strip().lower() or "okx"
        ex_dirs.append(data_root / ex_name)
    except Exception:
        pass
    if data_root.is_dir():
        for d in sorted(data_root.iterdir()):
            if d.is_dir() and d not in ex_dirs:
                ex_dirs.append(d)
    for d in ex_dirs:
        if not d.is_dir():
            continue
        for p in d.glob("*-4h.feather"):
            age = (time.time() - p.stat().st_mtime) / 3600.0
            best = age if best is None else min(best, age)
        if best is not None:
            break
    return None if best is None else round(best, 1)


def _candle_age_from_api(data):
    """按最后一根 4H K 线的收盘时间算年龄（小时）。"""
    if not isinstance(data, dict):
        return None
    cols = data.get("columns") or []
    rows = data.get("data") or []
    if not rows or "date" not in cols:
        return None
    i = cols.index("date")
    raw = rows[-1][i]
    try:
        ts = float(raw) / 1000.0 if float(raw) > 1e11 else None
        dt = datetime.fromtimestamp(ts, timezone.utc)
    except (TypeError, ValueError):
        dt = datetime.strptime(str(raw), "%Y-%m-%dT%H:%M:%S%z")
    close_at = dt.timestamp() + 4 * 3600
    return round((time.time() - close_at) / 3600.0, 1)


def _hermes_gateway_status():
    if not os.path.isdir("/run/user/0"):
        return "unavailable"
    env = dict(
        os.environ,
        XDG_RUNTIME_DIR="/run/user/0",
        DBUS_SESSION_BUS_ADDRESS="unix:path=/run/user/0/bus",
    )
    try:
        p = subprocess.run(
            ["systemctl", "--user", "is-active", "hermes-gateway.service"],
            capture_output=True, text=True, timeout=5, env=env,
        )
        return (p.stdout or "").strip() or ("rc=%d" % p.returncode)
    except Exception as e:
        return "error:%s" % e


def collect():
    ctx = {"at": iso(), "errors": []}

    def try_(name, fn):
        try:
            ctx[name] = fn()
        except Exception as e:
            ctx[name] = None
            ctx["errors"].append("%s: %s" % (name, e))

    try_("ping", lambda: api("/api/v1/ping"))
    try_("config", lambda: api("/api/v1/show_config"))
    try_("profit", lambda: api("/api/v1/profit"))
    try_("balance", lambda: api("/api/v1/balance"))
    try_("trades", lambda: api("/api/v1/trades?limit=200"))
    try_("whitelist", lambda: api("/api/v1/whitelist"))
    try_("freeze", lambda: json.loads((FT / "freeze.json").read_text(encoding="utf-8")))
    try_("risk_state", lambda: json.loads((FT / "user_data/reports/risk_state.json").read_text(encoding="utf-8")))
    try_("p5", lambda: json.loads((FT / "reports/p5_status.json").read_text(encoding="utf-8")))
    try_("alerts_state", lambda: json.loads((FT / "reports/alerts_state.json").read_text(encoding="utf-8")))

    def _alert_status():
        r = subprocess.run([PY, str(Path(OPS) / "alert.py"), "--status"],
                           capture_output=True, text=True, timeout=25)
        if r.returncode != 0 or not (r.stdout or "").strip():
            raise RuntimeError("alert.py --status rc=%s stderr=%s" % (r.returncode, (r.stderr or "").strip()[:120]))
        return json.loads(r.stdout)

    try_("alert_status", _alert_status)

    def _tail(p, n=400):
        try:
            with p.open("rb") as f:
                f.seek(0, 2)
                f.seek(max(0, f.tell() - 65536))
                return f.read().decode("utf-8", "replace")[-n:]
        except OSError:
            return ""

    try_("log_tail", lambda: _tail(FT / "user_data/logs/freqtrade.log"))
    try_("halt_events_tail", lambda: _tail(FT / "reports/halt_events.jsonl", 4000))

    def _timers():
        raw = sh(["systemctl", "list-timers", "--all", "--no-pager", "--output=json"], 15)
        out = {}
        if raw.startswith("["):
            for row in json.loads(raw):
                out[row.get("unit", "")] = {
                    "next": int(row.get("next", 0) or 0),
                    "last": int(row.get("last", 0) or 0),
                }
        return out

    try_("timers", _timers)

    def _unit_states():
        names = [t.replace(".timer", ".service") for t in EXPECTED_TIMERS]
        out = {}
        for n in names:
            out[n] = {"active": sh(["systemctl", "is-active", n]),
                      "result": sh(["systemctl", "show", "-p", "Result", "--value", n])}
        return out

    try_("units", _unit_states)
    try_("services", lambda: {s: sh(["systemctl", "is-active", s]) for s in EXPECTED_SERVICES})
    try_("hermes_gateway", _hermes_gateway_status)
    try_("disk", lambda: sh(["df", "-P", "/"]))
    try_("mem", lambda: sh(["sh", "-c", "free -m | sed -n 2p"]))
    try_("load", lambda: os.getloadavg())
    try_("warp", lambda: sh(["sh", "-c", "wg show warp latest-handshakes 2>/dev/null | awk '{print $2}'"]))
    try_("chrony", lambda: sh(["sh", "-c", "chronyc tracking 2>/dev/null | grep -i 'Leap status'"]))
    try_("candles", lambda: api("/api/v1/pair_candles?pair=BTC/USDT&timeframe=4h&limit=2"))
    try_("candle_file", lambda: _newest_candle_age_h())
    try_("candle_age_api", lambda: _candle_age_from_api(ctx.get("candles")))
    return ctx


def check_freeze(ctx):
    actual = {}
    for path, key in ((FT / "user_data/strategies/EmaBreakout.py", "strategy_sha256"),
                      (FT / "user_data/config.json", "config_sha256")):
        try:
            actual[key] = hashlib.sha256(path.read_bytes()).hexdigest()
        except OSError as e:
            actual[key] = e
    return rules.check_freeze_hashes(ctx, actual)


def check_health(ctx):
    bdir = Path(SRV) / "backup" / "ft-dryrun"
    newest = max((p.stat().st_mtime for p in bdir.glob("*.tar.gz")), default=0)
    return rules.check_health_metrics(ctx, newest_backup_mtime=newest, now_dt=now())


def _expected_timers():
    return rules.expected_timers(single_node=is_single_node())


def check_timers(ctx):
    return rules.check_timers(ctx, single_node=is_single_node())


TRADES_DB = os.environ.get("FT_TRADES_DB", os.path.join(APP, "user_data/tradesv3.sqlite"))


def check_exit_protection(ctx):
    """持仓保护核对：只读打开数据库，并发时等待 busy_timeout=10000ms。"""
    out = []
    try:
        con = sqlite3.connect("file:%s?mode=ro" % TRADES_DB, uri=True, timeout=10)
        try:
            con.execute("PRAGMA busy_timeout=10000")
            rows = con.execute("select id, pair from trades where is_open=1").fetchall()
            for tid, pair in rows:
                sl = con.execute(
                    "select 1 from orders where ft_trade_id=? and ft_order_side='stoploss' and ft_is_open=1",
                    (tid,)).fetchone()
                ex = con.execute(
                    "select 1 from orders where ft_trade_id=? and ft_order_side in ('sell','exit') and ft_is_open=1",
                    (tid,)).fetchone()
                if not sl and not ex:
                    out.append(finding("high", "exit_unprotected",
                                       "%s 持仓既无止损单也无出场单（裸奔）" % pair,
                                       trade_id=tid))
        finally:
            con.close()
    except Exception as e:
        out.append(finding("warn", "exit_check_failed", "无法核对持仓保护：%s" % e))
    return out


LEAN_RULES = (
    check_engine,
    check_timers,
    check_services,
    check_hermes_gateway,
    check_alerts,
    check_exit_protection,
    check_logs,
)
EXTENDED_RULES = (
    check_freeze,
    check_health,
    check_halt,
    check_host,
)
EXTENDED = os.environ.get("FT_AGENT_EXTENDED") == "1"
ALL_RULES = LEAN_RULES + (EXTENDED_RULES if EXTENDED else ())


def run_rules(ctx):
    out = []
    for fn in ALL_RULES:
        try:
            out.extend(fn(ctx))
        except Exception as e:
            out.append(finding("warn", "rule_crash", "规则 %s 自身异常: %s" % (fn.__name__, e)))
    return rules.sort_and_annotate_findings(ctx, out)


def write_outputs(ctx, findings, mode="observe"):
    p = OUT / "latest.md"
    tmp = p.with_suffix(".md.tmp")
    tmp.write_text(rules.render_markdown(ctx, findings, mode=mode), encoding="utf-8")
    tmp.replace(p)
    return p


def append_journal(ctx, findings, mode, alert_sent):
    rec = {
        "at": ctx.get("at"),
        "mode": mode,
        "findings": [{"level": f["level"], "code": f["code"]} for f in findings],
        "equity": _equity(ctx),
        "open_trades": _open_trades(ctx),
        "hermes_gateway": ctx.get("hermes_gateway"),
        "alert_sent": alert_sent,
    }
    jsonio.append_jsonl(str(STATE / "journal.jsonl"), rec)


def should_alert(findings):
    p = STATE / "alert_dedupe.json"
    seen = jsonio.load(str(p), {})
    t = time.time()
    todo = []
    for f in findings:
        if f["level"] not in ("critical", "high"):
            continue
        if t - float(seen.get(f["code"], 0)) < ALERT_DEDUPE_H * 3600:
            continue
        seen[f["code"]] = t
        todo.append(f)
    jsonio.write_atomic(str(p), seen)
    os.chmod(p, 0o644)
    return todo


def send_alert(findings):
    if not findings:
        return False
    body = "ft-agent: " + "; ".join("%s(%s) %s" % (f["level"], f["code"], f["msg"]) for f in findings[:5])
    try:
        worst = "critical" if any(f["level"] == "critical" for f in findings) else (
            "high" if any(f["level"] == "high" for f in findings) else "info")
        env = dict(os.environ, ALERT_LEVEL=worst)
        p = subprocess.run([str(Path(OPS) / "alert.sh"), "agent", body], timeout=25, check=False, env=env)
        return p.returncode == 0
    except Exception as e:
        log("告警发送失败: %s" % e)
        return False


def one_cycle():
    ensure_dirs()
    t0 = time.time()
    ctx = collect()
    findings = run_rules(ctx)
    mode = "observe"
    out = write_outputs(ctx, findings, mode)
    to_send = should_alert(findings)
    sent = send_alert(to_send)
    append_journal(ctx, findings, mode, sent)
    log("cycle done mode=%s findings=%d alerts=%d %.1fs" % (mode, len(findings), len(to_send), time.time() - t0))
    return {"mode": mode, "findings": findings, "out": str(out), "alerts": len(to_send)}


def status():
    p = STATE / "journal.jsonl"
    rows = jsonio.load_jsonl(str(p), limit=5)
    return {"recent": rows, "mode": "observe", "latest_file": str(OUT / "latest.md")}


def main(argv=None):
    ap = argparse.ArgumentParser(description="ft-agent 常驻确定性观测 agent")
    ap.add_argument("--once", action="store_true")
    ap.add_argument("--status", action="store_true")
    args = ap.parse_args(argv)

    if args.status:
        print(json.dumps(status(), ensure_ascii=False, indent=1))
        return 0
    if args.once:
        r = one_cycle()
        for f in r["findings"]:
            print("%-9s %-22s %s" % (f["level"], f["code"], f["msg"]))
        print("mode=%s out=%s alerts=%d" % (r["mode"], r["out"], r["alerts"]))
        return 0

    ensure_dirs()
    log("ft-agent 启动：cycle=%ss mode=observe" % CYCLE_SECONDS)
    while True:
        try:
            one_cycle()
        except Exception:
            log("cycle crashed:\n" + traceback.format_exc())
        time.sleep(CYCLE_SECONDS)


if __name__ == "__main__":
    sys.exit(main())
