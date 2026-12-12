"""ops.risk.agent_rules —— ft-agent 纯规则评估与 Markdown 报告渲染。

从 `ft_agent.py` 抽离的纯计算与无网络/无进程副作用逻辑：
  - 输入：已采集好的只读上下文字典 `ctx`
  - 输出：结构化 findings 列表或 Markdown 文本
可独立在无引擎/无 systemd 环境下进行确定性单元测试。
"""
from __future__ import annotations

import json
import os
import re
import time
from datetime import datetime, timezone

EXPECTED_TIMERS = [
    "ft-cycle.timer",
    "ft-backup.timer",
    "ft-daily.timer",
    "primary-watch-backup.timer",
    "ft-tests.timer",
]
EXPECTED_SERVICES = (
    "ft-kill.path",
    "astrolabe-webui.service",
    "astrolabe-webui-gate.service",
)
SEV_ORDER = {"critical": 0, "high": 1, "warn": 2, "info": 3}


def finding(level, code, msg, **evidence):
    return {"level": level, "code": code, "msg": msg, "evidence": evidence}


def open_trades_count(ctx):
    t = ctx.get("trades")
    if isinstance(t, dict):
        rows = t.get("trades") or []
    elif isinstance(t, list):
        rows = t
    else:
        return None
    return sum(1 for x in rows if x.get("is_open"))


def equity_total(ctx):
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
    open_n = open_trades_count(ctx)
    if isinstance(mot, (int, float)) and open_n is not None and open_n > mot:
        out.append(finding("critical", "overtrade", "持仓数超过上限", open=open_n, max_open_trades=mot))
    return out


def check_freeze_hashes(ctx, actual_hashes):
    """基于外部采集好的文件哈希比对冻结声明（纯函数）。"""
    out = []
    fz = ctx.get("freeze") or {}
    if not fz:
        out.append(finding("high", "freeze_missing", "读不到 freeze.json"))
        return out
    for label, key in (("策略", "strategy_sha256"), ("配置", "config_sha256")):
        want = fz.get(key)
        got = actual_hashes.get(key)
        if isinstance(got, OSError):
            out.append(finding("high", "freeze_unreadable", "%s 读不到: %s" % (label, got)))
            continue
        if want and got and got != want:
            out.append(finding("critical", "freeze_drift", "%s 哈希与冻结不一致（生产版本被改过）" % label,
                               want=want[:12], got=got[:12]))
    return out


def expected_timers(single_node=False):
    """单机模式下跳过跨节点看门狗定时器检查。"""
    if single_node:
        return [t for t in EXPECTED_TIMERS if t != "primary-watch-backup.timer"]
    return list(EXPECTED_TIMERS)


def check_timers(ctx, single_node=False):
    out = []
    timers = ctx.get("timers")
    if timers is None:
        return [finding("warn", "timers_unreadable", "读不到 systemd 定时器列表")]
    for t in expected_timers(single_node=single_node):
        if t not in timers:
            out.append(finding("high", "timer_missing", "定时器不存在: %s" % t, timer=t))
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
        return [finding("high", "hermes_gateway_down",
                        "Hermes 网关未激活（hermes-gateway.service=%s）" % st, state=st)]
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


def check_host(ctx, cpu_count=None, now_ts=None):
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
    cpus = cpu_count if cpu_count is not None else (os.cpu_count() or 1)
    if load and load[0] > cpus * 2:
        out.append(finding("warn", "load_high", "1 分钟负载超过核数 2 倍", load=round(load[0], 2)))
    warp = ctx.get("warp") or ""
    if str(warp).isdigit():
        t_now = time.time() if now_ts is None else now_ts
        age = t_now - int(warp)
        if age > 180:
            out.append(finding("high", "warp_stale",
                               "WARP 握手超过 3 分钟未更新（IPv4 出站可能已断）", age_s=int(age)))
    chrony = ctx.get("chrony") or ""
    if chrony and "not synchronised" in chrony.lower():
        out.append(finding("warn", "clock_unsynced", "系统时钟未同步", raw=chrony))
    return out


def check_health_metrics(ctx, newest_backup_mtime=0, now_dt=None, now_ts=None):
    """K 线/日报/备份新鲜度与浮亏回撤评估（纯函数）。"""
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
    dt_now = now_dt or datetime.now(timezone.utc)
    if not gen:
        out.append(finding("high", "no_report", "没有日报 p5_status.json"))
    else:
        try:
            h = (dt_now - datetime.fromisoformat(gen.replace("Z", "+00:00"))).total_seconds() / 3600
            if h > 26:
                out.append(finding("high", "stale_report", "日报超过 26 小时未更新", age_h=round(h, 1)))
        except ValueError:
            out.append(finding("warn", "report_unparsable", "日报时间戳无法解析", raw=str(gen)))

    t_now = time.time() if now_ts is None else now_ts
    if not newest_backup_mtime:
        out.append(finding("high", "no_backup", "备份目录里没有归档"))
    elif (t_now - newest_backup_mtime) / 3600 > 26:
        out.append(finding("high", "stale_backup", "备份超过 26 小时",
                           age_h=round((t_now - newest_backup_mtime) / 3600, 1)))

    rs = ctx.get("risk_state") or {}
    hw = rs.get("high_water")
    eq = equity_total(ctx)
    if isinstance(hw, (int, float)) and hw > 0 and eq is not None:
        dd = (hw - eq) / hw * 100.0
        if dd >= 30:
            out.append(finding("critical", "deep_drawdown", "含浮亏回撤超过 30%", dd_pct=round(dd, 2)))
        elif dd >= 20:
            out.append(finding("warn", "drawdown", "含浮亏回撤超过 20%", dd_pct=round(dd, 2)))
    return out


def sort_and_annotate_findings(ctx, findings):
    out = list(findings)
    if ctx.get("errors"):
        out.append(finding("warn", "collector_partial", "部分采集项失败", errors=ctx["errors"][:6]))
    out.sort(key=lambda f: SEV_ORDER.get(f["level"], 9))
    return out


def render_markdown(ctx, findings, mode="observe"):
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
    lines += [
        "## 关键计数", "", "```json",
        json.dumps({
            "equity": equity_total(ctx),
            "open_trades": open_trades_count(ctx),
            "candle_age_h": (ctx.get("candle_age_api") if ctx.get("candle_age_api") is not None
                             else ctx.get("candle_file")),
            "hermes_gateway": ctx.get("hermes_gateway"),
            "collector_errors": len(ctx.get("errors") or []),
        }, ensure_ascii=False),
        "```", "",
    ]
    return "\n".join(lines)
