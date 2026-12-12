#!/usr/bin/env python3
"""selfcheck.py —— 每日自检（v4.0 精简版）。

只回答一个问题：**这套东西还在正常工作吗？不在的话是哪一项坏了？**

七项检查，任一失败即 exit 1 并由 ft-alert 通知：
  1. 冻结一致     config/strategy 的 sha256 与 freeze.json 相符（防"冻结被悄悄改"）
  2. 引擎存活     容器 running + /api/v1/ping=200
  3. 行情新鲜     最新 4H K 线不超过 6 小时（否则策略在拿旧数据做决策）
  4. 日报新鲜     reports/p5_status.json 不超过 26 小时
  5. 备份新鲜     最新归档不超过 26 小时
  6. 回撤可接受   含浮亏回撤 dd_t_pct 未超 -30%
  7. 交易活跃     近 30 天成交笔数（0 笔只提示，不算失败——低频策略本来如此）

2026-11-24（P1 收敛）：路径常量与 JSON 读收敛到 ops/lib（common / jsonio）。
两处刻意保留原样：
  - get()/_pw()（curl + Basic）：要发无认证的 /api/v1/ping，且 FT_API_PASSWORD 环境变量
    优先于 .env；lib.ftapi.Client.request() 在 auth 为空时会强制 login，表达不了。
  - 第 9 项对账副本的 json.load(open(...))：它的 FileNotFoundError 分支决定「缺失只记
    detail、损坏才算失败」，而 jsonio.load() 把 OSError/ValueError 统一吞成 None，
    会把「副本损坏」降级成 detail，属于行为变化。
  - "at" 保持 datetime.isoformat()（微秒 + +00:00），now_iso() 只到秒且带 Z，换掉即改格式。
"""
import hashlib
import json
import os
import subprocess
import sys
import time
from datetime import datetime, timezone

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from lib import jsonio  # noqa: E402
from lib.common import (APP, CONFIG_PATH, ENV_PATH, INCOMING, OPS, REPORTS,  # noqa: E402
                        RISK_STATE_PATH, SRV)

FREEZE = os.path.join(APP, "freeze.json")
STRATEGY = os.path.join(APP, "user_data/strategies/EmaBreakout.py")
CONFIG = CONFIG_PATH
STATE = RISK_STATE_PATH
BACKUP_DIR = os.path.join(SRV, "backup", "ft-dryrun")
API = "http://127.0.0.1:8899"


def sha(path):
    with open(path, "rb") as fh:
        return hashlib.sha256(fh.read()).hexdigest()


def age_hours(path):
    if not os.path.exists(path):
        return None
    return (time.time() - os.path.getmtime(path)) / 3600.0


def get(url, auth=True):
    cmd = ["curl", "-s", "--max-time", "10"]
    if auth:
        pw = os.environ.get("FT_API_PASSWORD") or _pw()
        user = "ftdry"
        cmd += ["-u", "%s:%s" % (user, pw)]
    cmd.append(API + url)
    r = subprocess.run(cmd, capture_output=True, text=True)
    try:
        return json.loads(r.stdout or "null")
    except ValueError:
        return None


def _pw():
    for line in open(ENV_PATH, encoding="utf-8"):
        if line.startswith("FREQTRADE__API_SERVER__PASSWORD="):
            return line.split("=", 1)[1].strip()
    return ""


def main():
    fails, detail = [], {}

    # 1. 冻结一致
    try:
        fz = jsonio.load(FREEZE)
        drift = []
        for key, path in (("strategy_sha256", STRATEGY), ("config_sha256", CONFIG)):
            if fz.get(key) != sha(path):
                drift.append(key)
        # 薄子类（激活策略）单独核对：基类 sha 不变时它是唯一会被热改的文件
        act_name = fz.get("active_strategy")
        if act_name:
            act_path = os.path.join(os.path.dirname(STRATEGY), act_name + ".py")
            if not os.path.isfile(act_path):
                drift.append("active_strategy 缺失(%s)" % act_name)
            elif fz.get("active_strategy_sha256") != sha(act_path):
                drift.append("active_strategy_sha256(%s)" % act_name)
        mixins_expected = fz.get("strategy_mixins_sha256")
        if mixins_expected:
            mixins_path = os.path.join(os.path.dirname(STRATEGY), "strategy_mixins.py")
            if not os.path.isfile(mixins_path):
                drift.append("strategy_mixins.py 缺失")
            elif mixins_expected != sha(mixins_path):
                drift.append("strategy_mixins_sha256")
        for extra_key, fname in (("risk_engine_sha256", "risk_engine.py"),
                                 ("strategy_params_sha256", "strategy_params.json")):
            expected_h = fz.get(extra_key)
            if expected_h:
                extra_p = os.path.join(os.path.dirname(STRATEGY), fname)
                if not os.path.isfile(extra_p):
                    drift.append("%s 缺失" % fname)
                elif expected_h != sha(extra_p):
                    drift.append(extra_key)
        detail["active_strategy"] = act_name
        cfg_pairs = jsonio.load(CONFIG).get("exchange", {}).get("pair_whitelist", [])
        if sorted(fz.get("pairs") or []) != sorted(cfg_pairs):
            drift.append("pairs(%d != %d)" % (len(fz.get("pairs") or []), len(cfg_pairs)))
        detail["freeze"] = {"version": fz.get("version"), "drift": drift}
        if drift:
            fails.append("冻结漂移：%s" % ",".join(drift))
    except Exception as exc:  # noqa: BLE001
        detail["freeze"] = {"error": str(exc)}
        fails.append("读不到 freeze.json")

    # 2. 引擎存活
    r = subprocess.run(["docker", "inspect", "-f", "{{.State.Running}}", "ft-dryrun"],
                       capture_output=True, text=True)
    running = (r.stdout or "").strip() == "true"
    ping = get("/api/v1/ping", auth=False)
    detail["engine"] = {"running": running, "ping": ping}
    if not running:
        fails.append("容器 ft-dryrun 未运行")
    elif not ping:
        fails.append("/api/v1/ping 无响应")

    # 3. 行情新鲜度（用引擎状态里最后一根 K 线的时间戳）
    try:
        st = get("/api/v1/show_config")
        age_h = None
        latest = get("/api/v1/pair_candles?pair=BTC%2FUSDT&timeframe=4h&limit=2")
        if latest and latest.get("data"):
            raw = latest["data"][-1][0]
            try:
                ts = float(raw) / 1000.0 if float(raw) > 1e11 else None
            except (TypeError, ValueError):
                ts = None
            if ts is None:
                from datetime import datetime as _dt
                ts = _dt.strptime(str(raw).replace("Z", "+0000"),
                                  "%Y-%m-%dT%H:%M:%S%z").timestamp()
            age_h = round((time.time() - (ts + 4 * 3600)) / 3600.0, 1)  # 从收盘算，不是从开盘
        detail["candle_age_h"] = age_h
        if age_h is not None and age_h > 6.0:
            fails.append("最新 4H K 线已 %.1f 小时未更新" % age_h)
    except Exception as exc:  # noqa: BLE001
        detail["candle_age_h"] = None
        detail["candle_error"] = str(exc)

    # 4/5. 日报与备份新鲜度
    rep_age = age_hours(os.path.join(REPORTS, "p5_status.json"))
    detail["report_age_h"] = None if rep_age is None else round(rep_age, 1)
    if rep_age is None:
        fails.append("没有日报 p5_status.json")
    elif rep_age > 26:
        fails.append("日报已 %.1f 小时未更新" % rep_age)

    baks = []
    if os.path.isdir(BACKUP_DIR):
        baks = [os.path.join(BACKUP_DIR, f) for f in os.listdir(BACKUP_DIR)
                if f.endswith(".tar.gz")]
    if baks:
        bak_age = (time.time() - max(os.path.getmtime(p) for p in baks)) / 3600.0
        detail["backup_age_h"] = round(bak_age, 1)
        if bak_age > 26:
            fails.append("备份已 %.1f 小时未更新" % bak_age)
    else:
        detail["backup_age_h"] = None
        fails.append("没有任何备份归档")

    # 6. 含浮亏回撤
    try:
        st = jsonio.load(STATE)
        eq = float(st.get("starting_equity") or 0)
        hw = float(st.get("high_water") or 0)
        detail["high_water"] = hw
        detail["starting_equity"] = eq
        if eq > 0 and hw > 0:
            pass  # 具体 dd 由 equity_dd.py 算，这里只在日报缺失时兜底
    except Exception:  # noqa: BLE001
        detail["risk_state"] = "缺失"

    eq_dd = subprocess.run([sys.executable, os.path.join(OPS, "equity_dd.py")],
                           capture_output=True, text=True)
    dd_pct = None
    for line in (eq_dd.stdout or "").splitlines():
        try:
            obj = json.loads(line)
            dd_pct = obj.get("dd_t_pct")
        except ValueError:
            continue
    detail["dd_t_pct"] = dd_pct
    if dd_pct is not None and dd_pct < -30:
        fails.append("含浮亏回撤已达 %.1f%%" % dd_pct)

    # 7. 交易活跃度（只提示）
    try:
        obj = get("/api/v1/trades?limit=100") or {}
        items = obj.get("trades") if isinstance(obj, dict) else obj
        items = items or []
        detail["open_trades"] = sum(1 for t in items if t.get("is_open"))
        hist = subprocess.run(
            ["docker", "exec", "ft-dryrun", "python", "-c",
             "import sqlite3;c=sqlite3.connect('/freqtrade/user_data/tradesv3.sqlite');"
             "print(c.execute(\"select count(*) from trades where is_open=0\").fetchone()[0])"],
            capture_output=True, text=True)
        closed = int((hist.stdout or "0").strip() or 0)
        detail["closed_trades_total"] = closed
    except Exception as exc:  # noqa: BLE001
        detail["trades_error"] = str(exc)

    # 8. 执行链：有持仓就必须有交易所侧止损
    try:
        st = get("/api/v1/status") or []
        items = st.get("trades") if isinstance(st, dict) else st
        items = items or []
        opens = [t for t in items if t.get("is_open")]
        missing = [t.get("pair") for t in opens
                   if not ((t.get("stop_loss_abs") or 0) > 0)]
        detail["open_with_stop"] = len(opens) - len(missing)
        detail["open_without_stop"] = missing
        _cfg = get("/api/v1/show_config") or {}
        detail["stoploss_on_exchange"] = (_cfg.get("order_types") or {}).get("stoploss_on_exchange")
        if missing:
            fails.append("持仓无交易所侧止损：%s" % ",".join(str(m) for m in missing))
    except Exception as exc:  # noqa: BLE001
        detail["stop_check_error"] = str(exc)

    # 第 9 项：独立对账副本（Worker 复算结果）
    # 口径（2026-11-10 修订）：Worker 空闲会被挂起，"副本没刷新"是常态，
    # 不该让 selfcheck 周期性地转红制造假警报。只有"新鲜副本报差异/读不了"
    # 才判失败；陈旧与缺失只写 detail，由每日摘要（digest）呈现给用户。
    _rep_path = os.path.join(INCOMING, "audit_replica.json")
    try:
        _rep = json.load(open(_rep_path))
        _age_h = (time.time() - os.path.getmtime(_rep_path)) / 3600.0
        detail["replica_age_h"] = round(_age_h, 2)
        detail["replica_ok"] = bool(_rep.get("ok"))
        detail["replica_diffs"] = _rep.get("diffs") or []
        detail["replica_stale"] = _age_h > 26
        if _age_h <= 26 and not _rep.get("ok"):
            fails.append("对账副本报差异：%s" % (_rep.get("diffs") or _rep.get("error")))
    except FileNotFoundError:
        detail["replica_age_h"] = None
        detail["replica_ok"] = None
        detail["replica_stale"] = True
    except Exception as exc:
        fails.append("对账副本读不了：%s" % str(exc)[:100])

    # 第 10 项：磁盘水位（OPS-13）。磁盘满会让 sqlite 拒写，备份/心跳/DB 连锁坏。
    # /srv 与 / 同一文件系统；阈值 90%，告警由 disk_guard（ft-cycle 每小时）先行。
    try:
        st = os.statvfs(SRV)
        pct = round((1 - st.f_bavail / st.f_blocks) * 100, 1)
        detail["disk_pct"] = pct
        if pct >= 90:
            fails.append("磁盘水位 %.1f%%（阈值 90%%）" % pct)
    except Exception as exc:
        detail["disk_check_error"] = str(exc)[:100]

    # 第 11 项：Hermes 定时任务投递健康（文件可读时检查，避免静默 delivery_failed）
    jobs_path = os.environ.get("HERMES_JOBS_FILE", "/root/.hermes/cron/jobs.json")
    if os.path.isfile(jobs_path) and os.access(jobs_path, os.R_OK):
        try:
            jdata = jsonio.load(jobs_path)
            jobs = [j for j in (jdata.get("jobs") or []) if j.get("enabled")]
            bad_jobs = []
            for j in jobs:
                ls = j.get("last_status")
                if ls in ("delivery_failed", "error"):
                    name = j.get("name") or j.get("id") or "unknown"
                    bad_jobs.append({"name": name, "last_status": ls, "error": j.get("last_delivery_error") or j.get("last_error")})
                    fails.append("hermes_cron_%s:%s" % (name, ls))
            detail["hermes_cron"] = {"checked": len(jobs), "failed": bad_jobs}
        except Exception as exc:
            detail["hermes_cron"] = {"error": str(exc)[:100]}
    else:
        detail["hermes_cron"] = {"skipped": True}

    # 第 12 项：触发器指纹（2026-11-25 P4）
    # 目的：整机重建后"静默丢触发器"是本项目反复出现的失效模式（backup-intel 曾只存在于
    # crontab、hermes cron 只存在于 magpie 状态）。这里只对两条主链判 fail，其余定时器
    # 缺失由 ft_agent.check_timers（5 分钟、high）兜底，避免同一根因两条告警。
    try:
        _crit = ("ft-cycle.timer", "ft-daily.timer")
        _res = subprocess.run(["systemctl", "list-timers", "--all", "--no-pager", "--no-legend"],
                              capture_output=True, text=True, timeout=10)
        _names = set()
        for _line in (_res.stdout or "").splitlines():
            for _tok in _line.split():
                if _tok.endswith(".timer"):
                    _names.add(_tok)
                    break
        _trig = {"timers_seen": len(_names),
                 "missing_critical": [t for t in _crit if t not in _names],
                 "hermes_cron": {"declared": None, "enabled": None, "missing": []}}
        _decl = os.environ.get("HERMES_CRON_DECL", "/root/.hermes/jobs/jobs.cron.json")
        _jobs = os.environ.get("HERMES_JOBS_FILE", "/root/.hermes/cron/jobs.json")
        if os.path.isfile(_decl) and os.path.isfile(_jobs):
            _d = jsonio.load(_decl) or {}
            _j = jsonio.load(_jobs) or {}
            _want = [x.get("name") for x in (_d.get("jobs") or [])
                     if x.get("name") and x.get("expect_enabled", True)]
            _have = {x.get("name") or x.get("id") for x in (_j.get("jobs") or []) if x.get("enabled", True)}
            _trig["hermes_cron"] = {"declared": len(_want), "enabled": len(_have),
                                    "missing": [n for n in _want if n not in _have]}
        detail["triggers"] = _trig
        if _trig["missing_critical"]:
            fails.append("关键定时器缺失：%s" % ",".join(_trig["missing_critical"]))
    except Exception as exc:  # noqa: BLE001
        detail["triggers"] = {"error": str(exc)[:100]}

    out = {"ok": not fails, "fails": fails, "detail": detail, "at": datetime.now(timezone.utc).isoformat()}
    print(json.dumps(out, ensure_ascii=False))
    return 0 if not fails else 1


if __name__ == "__main__":
    sys.exit(main())
