#!/usr/bin/env python3
"""每日摘要：把"系统还活着"变成用户能看到的一条消息。

为什么必须有它：告警只在出事时响，静默时你无法区分"没事"和"已经死了"。
这条摘要的作用是——**它每天不该缺席**，缺席本身就是一个信号。

取值原则：只复用已有事实（selfcheck 七项 + 引擎 REST + 备份 + 冻结），
不重新计算业务口径；字段缺失时显示"未知"，**绝不把"没取到"渲染成"异常"**。

用法：
  digest.py            生成并发送
  digest.py --dry      只打印，不发送
  digest.py --json     打印结构化数据
"""
import json
import os
import re
import subprocess
import sys
from datetime import datetime, timedelta, timezone

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import alert  # noqa: E402
import lib.packs as packs  # noqa: E402

# 产物路径与读取口径统一在 ops/lib/packs.py（APP 派生，FT_ROOT 可覆盖）


def _selfcheck():
    try:
        r = subprocess.run([sys.executable, os.path.join(HERE, "selfcheck.py")],
                           capture_output=True, text=True, timeout=180)
        return json.loads(r.stdout or "{}")
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "fails": ["selfcheck 无法运行：%s" % str(exc)[:120]], "detail": {}}


def _engine_cfg():
    """dry_run / 仓位上限：直接问引擎，取不到就返回 None（显示为未知，不报异常）。"""
    try:
        import selfcheck as sc  # 复用同一套密码读取与鉴权
        cfg = sc.get("/api/v1/show_config") or {}
        return {
            "dry_run": cfg.get("dry_run"),
            "max_open_trades": cfg.get("max_open_trades"),
            "stake_amount": cfg.get("stake_amount"),
            "state": cfg.get("state"),
        }
    except Exception:  # noqa: BLE001
        return {}


def _alert_counts():
    # 与 alert.py status() 同口径（OPS-15 修正）：整条记录从未被任何通道送达
    # 且未 seal 才算未投递；按通道数会把 webhook 未配置/sealed 历史全数进去。
    try:
        st = alert._state()
        recs = st.get("records") or {}
        und = 0
        for r in recs.values():
            chans = r.get("channels") or {}
            if chans.get("_suppressed"):
                continue
            vals = list(chans.values())
            if not any(c.get("delivered") for c in vals) and not any(c.get("sealed") for c in vals):
                und += 1
        return {"records": len(recs), "undelivered": und}
    except Exception:  # noqa: BLE001
        return {}


def _intel():
    """最新情报报告的要点行（OPS-15：并入晨报，BACKUP 侧文本摘要撤除）。"""
    path = packs.latest_intel("md")
    if not path:
        return None
    m = re.search(r"intel5-.*-(\d{4}-\d{2}-\d{2})\.md$", path)
    day = m.group(1) if m else "?"
    out = {"day": day, "fresh": day == datetime.now(timezone.utc).strftime("%Y-%m-%d")}
    if out["fresh"]:
        try:
            txt = open(path, encoding="utf-8").read()
        except Exception:
            return out
        for ln in txt.splitlines():
            s2 = ln.strip().replace("**", "")
            if s2.startswith("覆盖：抓取"):
                out["cover"] = s2.split("：", 1)[1].strip()
            elif s2.startswith("今日增量："):
                out["delta"] = s2.split("：", 1)[1].strip()
            elif s2.startswith("当前持仓："):
                out["pos"] = s2
    return out

def _farm():
    """提案/队列现状（2026-11-18 合并后：提案者改为静默运行，提案信息在这条摘要里也要可见）。"""
    def _ls(sub):
        return packs.listing(os.path.join(packs.FARM, sub))
    gaps = packs.load_json(packs.FARM_GAPS)
    ctx = gaps.get("context") or {}
    queue = _ls("queue")
    return {"staging": _ls("staging")[-5:], "queue": queue[-5:],
            # 深度以实际目录为准：farm_gaps.context 是 00:51 扫描时的快照，之后准入的不在里面
            "queue_depth": len(queue), "gaps_queue_depth": ctx.get("queue_depth"),
            "today_accepted": ctx.get("today_accepted"), "queue_full": ctx.get("queue_full")}


def collect():
    sc = _selfcheck()
    d = sc.get("detail") or {}
    eng = d.get("engine") or {}
    freeze = packs.load_json(packs.FREEZE)
    audit = packs.load_json(packs.DATA_AUDIT)
    cfg = _engine_cfg()
    return {
        "ok": sc.get("ok"),
        "fails": sc.get("fails") or [],
        "engine_running": eng.get("running"),
        "engine_state": cfg.get("state"),
        "dry_run": cfg.get("dry_run"),
        "open_trades": d.get("open_trades"),
        "closed_trades": d.get("closed_trades_total"),
        "candle_age_h": d.get("candle_age_h"),
        "report_age_h": d.get("report_age_h"),
        "backup_age_h": d.get("backup_age_h"),
        "replica_age_h": d.get("replica_age_h"),
        "replica_ok": d.get("replica_ok"),
        "replica_stale": d.get("replica_stale"),
        "starting_equity": d.get("starting_equity"),
        "high_water": d.get("high_water"),
        "dd_t_pct": d.get("dd_t_pct"),
        "freeze_version": (d.get("freeze") or {}).get("version") or freeze.get("version"),
        "drift": (d.get("freeze") or {}).get("drift"),
        "audit_status": audit.get("status"),
        "audit_findings": audit.get("finding_counts") or {},
        "alerts": _alert_counts(),
        "intel": _intel(),
        "farm": _farm(),
        "at": datetime.now(timezone.utc).isoformat(),
    }


def render(c):
    L = ["ASTROLABE 晨报 · %s"
                  % datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")]
    if c["ok"] is True:
        L.append("状态：正常（selfcheck 七项全过）")
    elif c["ok"] is False:
        L.append("状态：**异常**（%d 项失败）" % len(c["fails"]))
        for f in c["fails"][:4]:
            L.append("  · %s" % f)
    else:
        L.append("状态：未知（selfcheck 无输出）")

    mode = {True: "dry-run", False: "**实盘**", None: "模式未知"}[c.get("dry_run")]
    run = {True: "running", False: "未运行", None: "状态未知"}[c.get("engine_running")]
    L.append("引擎：%s · %s · 持仓 %s · 已平仓 %s" % (
        run, mode, c.get("open_trades", "?"), c.get("closed_trades", "?")))

    if c.get("starting_equity") is not None:
        s = "权益：起始 %.2fU" % float(c["starting_equity"])
        if c.get("high_water") is not None:
            s += " · 高水位 %.2fU" % float(c["high_water"])
        if c.get("dd_t_pct") is not None:
            s += " · 峰值回撤 %.1f%%" % float(c["dd_t_pct"])
        L.append(s)

    if c.get("candle_age_h") is not None:
        L.append("行情：最新 4H 收盘 %.1f 小时前" % float(c["candle_age_h"]))
    if c.get("backup_age_h") is not None:
        L.append("备份：%.1f 小时前" % float(c["backup_age_h"]))
    if c.get("report_age_h") is not None:
        L.append("日报：%.1f 小时前生成" % float(c["report_age_h"]))

    if c.get("replica_age_h") is None:
        L.append("对账副本：**从未生成**（Worker 审计未跑过）")
    else:
        _r = "对账副本：%.1f 小时前" % float(c["replica_age_h"])
        if c.get("replica_stale"):
            _r += " · **陈旧**（Worker 一天多没跑，仅提示不判故障）"
        elif c.get("replica_ok") is True:
            _r += " · 复算一致"
        else:
            _r += " · **异常**（见 selfcheck）"
        L.append(_r)

    if c.get("audit_status"):
        extra = ""
        if c.get("audit_findings"):
            extra = "（%s）" % ", ".join("%s=%s" % (k, v) for k, v in c["audit_findings"].items())
        L.append("数据体检：%s%s" % (c["audit_status"], extra))

    if c.get("freeze_version"):
        s = "冻结：%s" % c["freeze_version"]
        if c.get("drift"):
            s += " · **漂移 %d 项**" % len(c["drift"])
        L.append(s)

    it = c.get("intel")
    if it:
        if it.get("fresh"):
            if it.get("delta"):
                L.append("情报：%s" % it["delta"])
            if it.get("cover"):
                L.append("    %s" % it["cover"])
            if it.get("pos"):
                L.append("    %s" % it["pos"])
        else:
            L.append("情报：今日未生成（最新 %s；当日报告 08:00 CST cron 生成）" % it.get("day"))
    else:
        L.append("情报：暂无报告")

    fm = c.get("farm") or {}
    if fm:
        L.append("农场：队列深度 %s（满载=%s）· 今日准入 %s" % (
            fm.get("queue_depth"), fm.get("queue_full"), fm.get("today_accepted")))
        if fm.get("queue"):
            L.append("   队列：%s" % ", ".join(fm["queue"]))
        if fm.get("staging"):
            L.append("   待准入：%s" % ", ".join(fm["staging"]))

    a = c.get("alerts") or {}
    if a:
        L.append("告警累计：%s 条 · 未投递 %s 条" % (a.get("records"), a.get("undelivered")))
    return "\n".join(L)


BRIEF_GRACE_MIN = 20


def _expected_brief_run(job, now=None):
    """最近一班"此刻已经该跑完"的晨报时刻（含宽限）；schedule 解析不了就退回今天 00:00。

    例：digest 在 08:50 CST 运行时，09:05 那班还没到 → 期望值应是"昨天 09:05"，
    这样昨天的成功运行就算健康；09:25 之后期望值才变成"今天 09:05"。
    """
    now = now or datetime.now(packs.CST)
    sched = job.get("schedule")
    expr = ""
    if isinstance(sched, dict):
        expr = str(sched.get("expr") or "")
    elif isinstance(sched, str):
        expr = sched
    m = re.match(r"^\s*(\d{1,2})\s+(\d{1,2})\s+\*\s+\*\s+\*\s*$", expr)
    if not m:
        return now.replace(hour=0, minute=0, second=0, microsecond=0)
    minute, hour = int(m.group(1)), int(m.group(2))  # cron: 分在前、时在后
    due = now.replace(hour=hour, minute=minute, second=0, microsecond=0)
    if now >= due + timedelta(minutes=BRIEF_GRACE_MIN):
        return due
    return due - timedelta(days=1)


def _hermes_brief_healthy():
    """检查 Hermes 09:05 CST 晨报通道是否健康；正常时日常 TG 晨报交由 Hermes 单轨发送。"""
    jobs_path = packs.hermes_jobs_path()
    if not (os.path.isfile(jobs_path) and os.access(jobs_path, os.R_OK)):
        return False, "jobs_json_unreadable"
    try:
        with open(jobs_path, "r", encoding="utf-8") as f:
            data = json.load(f)
        brief = next((j for j in (data.get("jobs") or []) if j.get("name") == "astrolabe-morning-brief"), None)
        if not brief or not brief.get("enabled"):
            return False, "morning_brief_disabled"
        if brief.get("last_status") in ("delivery_failed", "error"):
            return False, "morning_brief_%s" % brief.get("last_status")
        # v7.1（2026-11-19）：不只看"上次是不是今天"，要看"最近一班该跑的跑没跑"。
        # 旧版按"今天"判：digest 08:50 CST 比晨报 09:05 早 15 分钟，于是每天都判成未跑，
        # 每天多发一条 critical 兜底摘要（2026-11-19 08:51 CST 实测踩到）。
        raw = brief.get("last_run_at") or ""
        try:
            last = datetime.fromisoformat(raw)
            if last.tzinfo is None:
                last = last.replace(tzinfo=timezone(timedelta(hours=8)))
        except (ValueError, TypeError):
            return False, "morning_brief_never_ran"
        expected = _expected_brief_run(brief)
        if expected is not None and last.astimezone(timezone(timedelta(hours=8))) < expected:
            return False, "morning_brief_not_run_today"
    except Exception as exc:  # noqa: BLE001
        return False, "jobs_parse_error:%s" % str(exc)[:60]

    if not os.path.isdir("/run/user/0"):
        return False, "hermes_runtime_unavailable"
    try:
        env = dict(
            os.environ,
            XDG_RUNTIME_DIR="/run/user/0",
            DBUS_SESSION_BUS_ADDRESS="unix:path=/run/user/0/bus",
        )
        p = subprocess.run(
            ["systemctl", "--user", "is-active", "hermes-gateway.service"],
            capture_output=True, text=True, timeout=5, env=env,
        )
        gw = (p.stdout or "").strip()
        if gw != "active":
            return False, "hermes_gateway_%s" % (gw or p.returncode)
    except Exception as exc:  # noqa: BLE001
        return False, "hermes_gateway_err:%s" % str(exc)[:60]
    return True, "hermes_ok"


def _write_heartbeat(ok, mode, reason):
    """P1-4 心跳：每次非 --dry 运行恒定更新 digest_last.json，确保 BACKUP primary-watch 判据 3 持续绿灯。"""
    try:
        os.makedirs(os.path.dirname(packs.DIGEST_HEARTBEAT), exist_ok=True)
        hb = {
            "at": datetime.now(timezone.utc).isoformat(),
            "ok": bool(ok),
            "mode": mode,
            "reason": reason,
        }
        tmp = packs.DIGEST_HEARTBEAT + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(hb, f, ensure_ascii=False)
        os.replace(tmp, packs.DIGEST_HEARTBEAT)
    except Exception:  # noqa: BLE001
        pass


def main():
    args = sys.argv[1:]
    c = collect()
    text = render(c)
    if "--json" in args:
        print(json.dumps(c, ensure_ascii=False, indent=1))
        return 0
    if "--dry" in args:
        print(text)
        return 0

    force_send = "--force" in args
    hermes_ok, hermes_reason = _hermes_brief_healthy()
    need_fallback = (c.get("ok") is not True) or (not hermes_ok)

    if force_send or need_fallback:
        reason = "forced" if force_send else ("selfcheck_failed" if c.get("ok") is not True else hermes_reason)
        payload = text if force_send else ("ASTROLABE 兜底摘要（原因：%s）\n" % reason + text)
        rc = alert.send("digest", payload, force=True)
        _write_heartbeat(rc == 0, "fallback_sent" if need_fallback else "force_sent", reason)
        return rc

    print(text)
    print("digest: silent_ok (digest_last.json updated; routine TG delegated to Hermes 09:05 CST brief)")
    _write_heartbeat(True, "silent_ok", hermes_reason)
    return 0


if __name__ == "__main__":
    sys.exit(main())
