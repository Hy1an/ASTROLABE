#!/usr/bin/env python3
"""quant_context.py —— PRIMARY 量化只读快照生成器（2026-11-12，情报模块前置底座）。

产出 reports/quant_context.json，供（将来的）Worker 情报模块经受限 SSH 拉取，
把市场事件与当前策略/持仓/表现做关联分析。字段按需求书 §6.2，并遵守其禁令：
不含任何 API 密钥/私钥/账户凭据；金额只保留聚合与比例，不写账户明细。
文件留在 PRIMARY 机内；若消费方要传给外部 LLM，脱敏责任在消费方。

数据源（全部只读）：
  freeze.json                        策略版本 / sha / 交易对 / 资金参数 / 闸门
  freqtrade REST API (127.0.0.1:8899) 引擎状态、持仓、盈亏聚合
  reports/p5_status.json             盈亏口径（与对账同源）
  user_data/reports/risk_state.json  高水位
数据质量：REST 失败 / 文件缺失不致命，逐项记入 data_quality 并降级；
本脚本永远生成文件、永远退出 0（快照新不新鲜由消费方按 generated_at 判断）。

命令行：
  quant_context.py                直接生成（每小时链 ft-cycle 用）
  quant_context.py --if-stale 7200  产物 2 小时内新鲜则跳过（每日链 ft-daily 用，
                                    避免每小时链刚写完 43 分钟后又生成一遍；
                                    每小时链失败或产物过期时仍会兜底生成）

2026-11-24（P1 收敛）：路径常量与 JSON 读写收敛到 ops/lib（common / jsonio）。
get() 仍保留自带的 curl 实现：它要发无认证的 /api/v1/ping（ftapi.Client.request()
在 auth 为空时会强制 login），且 FT_API_PASSWORD 环境变量优先于 .env 的
FREQTRADE__API_SERVER__PASSWORD（手工带密码探测用），lib.ftapi 目前表达不了这两点。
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
from lib.common import APP, ENV_PATH, REPORTS, RISK_STATE_PATH  # noqa: E402

FREEZE = os.path.join(APP, "freeze.json")
P5 = os.path.join(REPORTS, "p5_status.json")
RISK = RISK_STATE_PATH
OUT = os.path.join(REPORTS, "quant_context.json")
API = "http://127.0.0.1:8899"

RECENT_SQL = (
    "import sqlite3,json;"
    "c=sqlite3.connect('file:/freqtrade/user_data/tradesv3.sqlite?mode=ro',uri=True);"
    "rows=c.execute('select pair,close_profit,exit_reason,open_date,close_date "
    "from trades where is_open=0 order by close_date desc limit 10').fetchall();"
    "print(json.dumps(rows))")


def get(url, auth=True):
    cmd = ["curl", "-s", "--max-time", "10"]
    if auth:
        pw = os.environ.get("FT_API_PASSWORD") or _pw()
        cmd += ["-u", "ftdry:%s" % pw]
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


def age_hours(path):
    if not os.path.exists(path):
        return None
    return round((time.time() - os.path.getmtime(path)) / 3600.0, 2)


def first(d, keys):
    """按顺序取第一个非空字段；全缺则返回 None（由调用方记入缺失清单）。"""
    for k in keys:
        v = d.get(k)
        if v is not None:
            return v
    return None


def recent_trades():
    try:
        r = subprocess.run(["docker", "exec", "ft-dryrun", "python", "-c", RECENT_SQL],
                           capture_output=True, text=True, timeout=30)
        rows = json.loads(r.stdout or "[]")
    except Exception:
        return None
    out = []
    for pair, cp, reason, od, cd in rows:
        dur_h = None
        try:
            dur_h = round((datetime.fromisoformat(cd) - datetime.fromisoformat(od)).total_seconds() / 3600.0, 1)
        except Exception:
            pass
        out.append({"pair": pair, "profit_ratio": cp,
                    "exit_reason": reason, "duration_h": dur_h})
    return out


def _arg_int(argv, flag):
    """取 `--flag N` 的整数参数（缺参/非法返回 None）。"""
    if flag in argv:
        i = argv.index(flag)
        try:
            return int(argv[i + 1])
        except (IndexError, ValueError):
            return None
    return None


def main():
    # --if-stale N：产物在 N 秒内是新鲜的就不重跑（每日链与每小时链都调它，
    # 每小时链已写过就跳过；若每小时链失败/产物过期，这里照常生成当兜底）。
    stale_after = _arg_int(sys.argv[1:], "--if-stale")
    if stale_after and stale_after > 0:
        try:
            age = time.time() - os.path.getmtime(OUT)
        except OSError:
            age = None
        if age is not None and age < stale_after:
            print("quant_context skipped: fresh %.1f min < %d min" % (age / 60.0, stale_after // 60))
            return 0

    missing = []
    fz = jsonio.load(FREEZE)
    if not isinstance(fz, dict):
        fz = {}
        missing.append("freeze.json")

    cfg = get("/api/v1/show_config") or {}
    ping = get("/api/v1/ping", auth=False)
    rest_ok = ping is not None and ping.get("status") == "pong"
    if not rest_ok:
        missing.append("rest_api")

    prof = get("/api/v1/profit") or {}
    stat = get("/api/v1/status") or {}
    trades = stat.get("trades") if isinstance(stat, dict) else stat
    trades = trades or []
    positions = []
    for t in trades:
        if not t.get("is_open"):
            continue
        positions.append({
            "pair": t.get("pair"),
            "stake": t.get("stake_amount"),
            "open_date": t.get("open_date"),
            "profit_ratio": first(t, ("profit_ratio", "profit_pct")),
        })

    p5 = jsonio.load(P5)
    if not isinstance(p5, dict):
        p5 = {}
        missing.append("p5_status.json")
    risk = jsonio.load(RISK)
    if not isinstance(risk, dict):
        risk = {}
        missing.append("risk_state.json")

    recent = recent_trades()
    if recent is None:
        missing.append("recent_trades(sqlite)")

    pf = {
        "closed_trades_total": first(prof, ("closed_trade_count", "trade_count")),
        "winning_trades": prof.get("winning_trades"),
        "losing_trades": prof.get("losing_trades"),
        "winrate": first(prof, ("winrate", "winning_ratio")),
        "profit_factor": prof.get("profit_factor"),
        "profit_closed_coin": prof.get("profit_closed_coin"),
        "profit_closed_ratio": first(prof, ("profit_closed_ratio_mean", "profit_closed_ratio")),
        "max_drawdown_abs": prof.get("max_drawdown_abs"),
        "recent_trades": recent,
    }
    for k, v in pf.items():
        if v is None:
            if k == "profit_factor" and not pf.get("closed_trades_total"):
                continue  # 0 笔平仓时引擎合法地不定义 profit_factor
            missing.append("profit.%s" % k)

    snap = {
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "snapshot_version": 1,
        "source_host": "primary",
        "strategy": {
            "name": cfg.get("strategy"),
            "version": fz.get("version"),
            "strategy_sha256": fz.get("strategy_sha256"),
            "config_sha256": fz.get("config_sha256"),
            "gates": fz.get("gates"),
            "frozen_at": fz.get("frozen_at"),
        },
        "trading": {
            "pairs": fz.get("pairs") or cfg.get("exchange", {}).get("pair_whitelist"),
            "timeframe": cfg.get("timeframe"),
            "max_open_trades": first(cfg, ("max_open_trades",)) or fz.get("max_open_trades"),
            "stake_amount": first(cfg, ("stake_amount",)) or fz.get("stake_amount"),
            "dry_run": first(cfg, ("dry_run",)) or fz.get("dry_run"),
            "dry_run_wallet": first(cfg, ("dry_run_wallet",)) or fz.get("dry_run_wallet"),
        },
        "engine": {
            "alive": rest_ok,
            "state": cfg.get("state"),
            "bot_name": cfg.get("bot_name"),
        },
        "positions": positions,
        "performance": pf,
        "risk": {"high_water": risk.get("high_water"),
                 "p5_cross_check": {k: p5.get(k) for k in ("closed", "wins") if k in p5}},
        "data_quality": {
            "rest_ok": rest_ok,
            "p5_age_h": age_hours(P5),
            "missing": missing,
            "degraded": bool(missing),
        },
    }
    body = {k: v for k, v in snap.items() if k != "checksum"}
    snap["checksum"] = hashlib.sha256(
        json.dumps(body, sort_keys=True, ensure_ascii=False).encode()).hexdigest()

    jsonio.write_atomic(OUT, snap, indent=1)
    os.chmod(OUT, 0o644)
    print("quant_context written: degraded=%s missing=%s positions=%d checksum=%s"
          % (snap["data_quality"]["degraded"], len(missing), len(positions),
             snap["checksum"][:16]))
    return 0


if __name__ == "__main__":
    sys.exit(main())
