#!/usr/bin/env python3
"""ft-agent —— 常驻确定性观测 agent（v2.0，纯规则收敛版）

职责：每 5 分钟采一次系统只读状态并执行确定性规则，产出 `out/latest.md`；
发现 critical/high 通过 ops/alert.sh 发送告警（同一 code 6 小时幂等去重）。

硬约束（代码层与单元测试双重保障）：
  - 不持交易所密钥，不调用任何下单/撤单/改参数接口（全脚本仅 1 处引擎登录 POST）
  - 不写引擎数据库（SQLite 强制 mode=ro + PRAGMA busy_timeout=10000）
  - 无外部 LLM 调用（自然语言晨报与互动统一由真 Hermes 网关负责）
"""
from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
import time
import traceback
import urllib.error
import urllib.request
from datetime import datetime, timezone
from pathlib import Path
import base64

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from lib import jsonio  # noqa: E402
from lib.common import APP, OPS, PY, SRV, is_single_node  # noqa: E402

# 2026-11-24（P1 收敛）：引擎根、备份根、共享 ops 目录与宿主解释器改从 ops/lib 取。
# 仍是字面量的两处：/srv/ft-agent（agent 自己的 state/out/logs 根，common.py 没有对应
# 常量）与引擎 REST 的 host:port（api() 要拼 /api/v1/ 前缀，与 ftapi 的 base 口径不同）。
ROOT = Path("/srv/ft-agent")
STATE = ROOT / "state"
OUT = ROOT / "out"
LOGS = ROOT / "logs"

# 引擎根目录走 common.APP（FT_ROOT 可覆盖）；本文件下游全是 Path 运算，这里只包一层。
FT = Path(APP)
API = "http://127.0.0.1:8899"

CYCLE_SECONDS = int(os.environ.get("FT_AGENT_CYCLE", "300"))
ALERT_DEDUPE_H = 6.0
HTTP_TIMEOUT = 8

EXPECTED_TIMERS = [
    "ft-cycle.timer",
    "ft-backup.timer",
    "ft-daily.timer",
    "primary-watch-backup.timer",
    "ft-tests.timer",
]
EXPECTED_SERVICES = (
    "ft-kill.path",
    "magpie.service",
    "astrolabe-webui.service",
    "astrolabe-webui-gate.service",
)
SEV_ORDER = {"critical": 0, "high": 1, "warn": 2, "info": 3}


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
TOKEN_TTL_S = 840  # 引擎 JWT 实测 15 分钟过期，提前续期避免 401 误报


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
    for p in (FT / "user_data/data/okx").glob("*-4h.feather"):
        age = (time.time() - p.stat().st_mtime) / 3600.0
        best = age if best is None else min(best, age)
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


def finding(level, code, msg, **evidence):
    return {"level": level, "code": code, "msg": msg, "evidence": evidence}


def _open_trades(ctx):
    t = ctx.get("trades")
    if isinstance(t, dict):
        rows = t.get("trades") or []
    elif isinstance(t, list):
        rows = t
    else:
        return None
    return sum(1 for x in rows if x.get("is_open"))


def _equity(ctx):
    b = ctx.get("balance") or {}
    total = b.get("total")
    return total if isinstance(total, (int, float)) else None


def check_engine(ctx):
    out = []
    if ctx.get("ping") is None:
        out.append(finding("critical", "engine_unreachable", "引擎 API 不可达"))
        return out
    if ctx.get("config") is None:
        out.append(finding("critical", "engine_status_unknown", "引擎状态取不到（鉴权或超时）",
                           errors=ctx.get("errors")))
        return out
    cfg = ctx.get("config") or {}
    if cfg.get("state") != "running":
        out.append(finding("critical", "engine_not_running", "引擎未处于 running", state=cfg.get("state")))
    if cfg.get("dry_run") is not True:
        out.append(finding("critical", "engine_not_dry_run", "引擎不在 dry_run——未经授权的真实交易", dry_run=cfg.get("dry_run")))
    mot = cfg.get("max_open_trades")
    open_n = _open_trades(ctx)
    if isinstance(mot, (int, float)) and open_n is not None and open_n > mot:
        out.append(finding("critical", "overtrade", "持仓数超过上限", open=open_n, max_open_trades=mot))
    return out


def check_freeze(ctx):
    import hashlib

    out = []
    fz = ctx.get("freeze") or {}
    if not fz:
        out.append(finding("high", "freeze_missing", "读不到 freeze.json"))
        return out

    def sha(p):
        h = hashlib.sha256()
        h.update(p.read_bytes())
        return h.hexdigest()

    for label, path, key in (("策略", FT / "user_data/strategies/EmaBreakout.py", "strategy_sha256"),
                             ("配置", FT / "user_data/config.json", "config_sha256")):
        want = fz.get(key)
        try:
            got = sha(path)
        except OSError as e:
            out.append(finding("high", "freeze_unreadable", "%s 读不到: %s" % (label, e)))
            continue
        if want and got != want:
            out.append(finding("critical", "freeze_drift", "%s 哈希与冻结不一致（生产版本被改过）" % label,
                               want=want[:12], got=got[:12]))
    return out


def check_health(ctx):
    out = []
    age = ctx.get("candle_age_api")
    if age is None:
        age = ctx.get("candle_file")
    if age is None:
        out.append(finding("high", "no_candles", "拿不到 4H K 线时间"))
    elif age > 6:
        out.append(finding("high", "stale_candles", "最新 4H K 线收盘已过 6 小时", age_h=age))

    p5 = ctx.get("p5") or {}
    gen = p5.get("generated_at")
    if not gen:
        out.append(finding("high", "no_report", "没有日报 p5_status.json"))
    else:
        try:
            h = (now() - datetime.fromisoformat(gen.replace("Z", "+00:00"))).total_seconds() / 3600
            if h > 26:
                out.append(finding("high", "stale_report", "日报超过 26 小时未更新", age_h=round(h, 1)))
        except ValueError:
            out.append(finding("warn", "report_unparsable", "日报时间戳无法解析", raw=str(gen)))

    bdir = Path(SRV) / "backup" / "ft-dryrun"
    newest = max((p.stat().st_mtime for p in bdir.glob("*.tar.gz")), default=0)
    if not newest:
        out.append(finding("high", "no_backup", "备份目录里没有归档"))
    elif (time.time() - newest) / 3600 > 26:
        out.append(finding("high", "stale_backup", "备份超过 26 小时", age_h=round((time.time() - newest) / 3600, 1)))

    rs = ctx.get("risk_state") or {}
    hw = rs.get("high_water")
    eq = _equity(ctx)
    if isinstance(hw, (int, float)) and hw > 0 and eq is not None:
        dd = (hw - eq) / hw * 100.0
        if dd >= 30:
            out.append(finding("critical", "deep_drawdown", "含浮亏回撤超过 30%", dd_pct=round(dd, 2)))
        elif dd >= 20:
            out.append(finding("warn", "drawdown", "含浮亏回撤超过 20%", dd_pct=round(dd, 2)))
    return out


def _expected_timers():
    """单机模式下跳过跨节点看门狗定时器检查。"""
    if is_single_node():
        return [t for t in EXPECTED_TIMERS if t != "primary-watch-backup.timer"]
    return list(EXPECTED_TIMERS)


def check_timers(ctx):
    out = []
    timers = ctx.get("timers")
    units = ctx.get("units") or {}
    if timers is None:
        return [finding("warn", "timers_unreadable", "读不到 systemd 定时器列表")]
    for t in _expected_timers():
        if t not in timers:
            out.append(finding("high", "timer_missing", "定时器不存在: %s" % t, timer=t))
    # v7（2026-11-18）：不再在这里报 unit_failed。单元失败由 systemd OnFailure 经
    # ops/unit_fail.py 报到同一告警栈（带 journalctl 尾部），旧版两处都报导致同根因两条。
    return out


def check_services(ctx):
    if "services" not in ctx:
        return []
    services = ctx.get("services")
    if services is None:
        return [finding("warn", "services_unreadable", "读不到常驻服务状态")]
    out = []
    for s in EXPECTED_SERVICES:
        st = services.get(s)
        if st != "active":
            out.append(finding("high", "service_inactive", "关键常驻服务未激活: %s" % s,
                               service=s, active=st))
    return out


def check_hermes_gateway(ctx):
    """检查 root 用户态 hermes-gateway.service 是否活跃。"""
    if "hermes_gateway" not in ctx:
        return []
    st = ctx.get("hermes_gateway")
    if st not in (None, "active"):
        return [finding("high", "hermes_gateway_down", "Hermes 网关未激活（hermes-gateway.service=%s）" % st, state=st)]
    return []


def check_halt(ctx):
    out = []
    raw = ctx.get("halt_events_tail") or ""
    last_halt = None
    resets = set()
    for line in raw.splitlines():
        try:
            ev = json.loads(line)
        except ValueError:
            continue
        if ev.get("event") == "halt":
            last_halt = ev
        elif ev.get("event") == "reset":
            resets.add(ev.get("halt_id"))
    if last_halt and last_halt.get("halt_id") not in resets:
        out.append(finding("critical", "halt_open", "熔断未复位，新开仓已被阻断",
                           halt_id=last_halt.get("halt_id"), reason=last_halt.get("reason")))
    return out


def check_alerts(ctx):
    """告警黑洞：直接问 alert.py --status（唯一事实来源）。"""
    errs = ctx.get("errors") or []
    if any(str(e).startswith("alert_status:") for e in errs) or ctx.get("alert_status") is None:
        return [finding("warn", "alerts_status_unknown", "读不到告警通道状态")]
    st = ctx.get("alert_status") or {}
    und = st.get("undelivered")
    ready = st.get("channel_ready")
    if ready is None or (ready is False and und is None):
        return [finding("warn", "alerts_status_unknown", "告警通道状态字段缺失")]
    if ready is False and und:
        return [finding("high", "alerts_blackhole",
                        "有 %s 条告警未送达，且没有任何通道配置——没人会知道" % und,
                        undelivered=und)]
    if ready is True and (und or 0) >= 20:
        return [finding("warn", "alerts_backlog", "通道已配置但有 %s 条待补发" % und,
                        undelivered=und)]
    return []


def check_logs(ctx):
    out = []
    tail = ctx.get("log_tail") or ""
    if "Traceback (most recent call last)" in tail:
        out.append(finding("warn", "log_traceback", "引擎日志尾部出现 Traceback"))
    if re.search(r"\bERROR\b", tail):
        out.append(finding("warn", "log_error", "引擎日志尾部出现 ERROR"))
    return out


def check_host(ctx):
    out = []
    disk = ctx.get("disk") or ""
    m = re.search(r"(\d+)%\s*/\s*$", disk, re.M)
    if m and int(m.group(1)) >= 90:
        out.append(finding("high", "disk_full", "根分区使用率 ≥90%", use_pct=m.group(1)))
    parts = (ctx.get("mem") or "").split()
    if len(parts) >= 7:
        try:
            avail = int(parts[6])
            if avail < 500:
                out.append(finding("warn", "mem_low", "可用内存 <500MB", avail_mb=avail))
        except ValueError:
            pass
    load = ctx.get("load")
    if load and load[0] > os.cpu_count() * 2:
        out.append(finding("warn", "load_high", "1 分钟负载超过核数 2 倍", load=round(load[0], 2)))
    warp = ctx.get("warp") or ""
    if warp.isdigit():
        age = time.time() - int(warp)
        if age > 180:
            out.append(finding("high", "warp_stale", "WARP 握手超过 3 分钟未更新（IPv4 出站可能已断）", age_s=int(age)))
    chrony = ctx.get("chrony") or ""
    if chrony and "not synchronised" in chrony.lower():
        out.append(finding("warn", "clock_unsynced", "系统时钟未同步", raw=chrony))
    return out


TRADES_DB = os.environ.get("FT_TRADES_DB", os.path.join(APP, "user_data/tradesv3.sqlite"))


def check_exit_protection(ctx):
    """持仓保护核对：只读打开数据库，并发时等待 busy_timeout=10000ms。"""
    out = []
    import sqlite3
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


# P4（2026-11-25）：规则瘦身 11 -> 7。
# 被移出的 4 条在 5 分钟轮询里是重复覆盖，而且它们的阈值远粗于轮询间隔：
#   check_freeze  冻结 sha 只会被 change.py 改（改完自己会跑 selfcheck）-> selfcheck 每日兜底
#   check_health  K 线 6h / 日报 26h / 备份 26h / 回撤 20%-30% -> heartbeat.sh 每小时全都有
#   check_halt    HALT_RESET 存在与否 -> heartbeat.sh:52 每小时检查
#   check_host    磁盘 90% -> disk_guard.py（ft-cycle 每小时）
# 保留 check_exit_protection：交易所侧止损缺失是唯一"晚 55 分钟就可能真亏钱"的规则，
# 每日 selfcheck 的粒度不够。保留 check_engine：引擎停摆要 5 分钟级发现。
# 回滚：给 ft-agent.service 加 Environment=FT_AGENT_EXTENDED=1 即恢复 11 条规则。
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
    if ctx.get("errors"):
        out.append(finding("warn", "collector_partial", "部分采集项失败", errors=ctx["errors"][:6]))
    out.sort(key=lambda f: SEV_ORDER.get(f["level"], 9))
    return out


def write_outputs(ctx, findings, mode="observe"):
    lines = ["# ft-agent 观测报告", "", "- 时间：%s UTC" % ctx.get("at"), "- 模式：**%s**" % mode, ""]
    worst = findings[0]["level"] if findings else "ok"
    lines += ["## 总判定", "", "**%s**（%d 条发现）" % (worst.upper() if findings else "OK", len(findings)), ""]
    if findings:
        lines += ["## 发现", "", "| 级别 | 代码 | 说明 | 证据 |", "|---|---|---|---|"]
        for f in findings:
            ev = json.dumps(f.get("evidence") or {}, ensure_ascii=False)
            ev = ev if len(ev) <= 120 else ev[:117] + "…"
            lines.append("| %s | `%s` | %s | `%s` |" % (f["level"], f["code"], f["msg"], ev))
        lines.append("")
    lines += ["## 关键计数", "", "```json",
              json.dumps({
                  "equity": _equity(ctx),
                  "open_trades": _open_trades(ctx),
                  "candle_age_h": (ctx.get("candle_age_api") if ctx.get("candle_age_api") is not None else ctx.get("candle_file")),
                  "hermes_gateway": ctx.get("hermes_gateway"),
                  "collector_errors": len(ctx.get("errors") or []),
              }, ensure_ascii=False),
              "```", ""]
    p = OUT / "latest.md"
    tmp = p.with_suffix(".md.tmp")
    tmp.write_text("\n".join(lines), encoding="utf-8")
    tmp.replace(p)
    return p


def append_journal(ctx, findings, mode, alert_sent):
    rec = {"at": ctx.get("at"), "mode": mode,
           "findings": [{"level": f["level"], "code": f["code"]} for f in findings],
           "equity": _equity(ctx), "open_trades": _open_trades(ctx),
           "hermes_gateway": ctx.get("hermes_gateway"), "alert_sent": alert_sent}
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
    os.chmod(p, 0o644)   # write_atomic 产物是 0600，保持原有 0644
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
        # v7（2026-11-18）：返回真实投递结果。旧版恒 True，high 级还被 alert.py 延迟到
        # 整点 drain，导致 journal.jsonl 里 alert_sent=true 与事实不符。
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
