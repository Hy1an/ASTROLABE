#!/usr/bin/env python3
"""ft-agent 规则单测：纯函数验证（不依赖引擎网络）。"""
import json
import os
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

HERE = Path(__file__).resolve().parent
PARENT = HERE.parent
if (PARENT / "agent.py").is_file():
    sys.path.insert(0, str(PARENT))
    import agent  # noqa: E402
else:
    sys.path.insert(0, str(HERE))
    from _paths import add_paths

    add_paths()
    import ft_agent as agent  # noqa: E402

PASS = FAIL = 0


def case(name, got, want):
    global PASS, FAIL
    if got == want:
        PASS += 1
    else:
        FAIL += 1
        print("FAIL  %-52s got=%r want=%r" % (name, got, want))


def codes(findings):
    return sorted(f["code"] for f in findings)


def base_ctx():
    # 时间必须相对真实 now 构造：check_health 用真实 now() 算新鲜度，
    # 硬编码日期会让用例在两天后自己变红（2026-11-17 实测踩到）。
    _now = datetime.now(timezone.utc)
    _fresh = (_now - timedelta(hours=1)).isoformat()
    return {
        "at": _now.strftime("%Y-%m-%dT%H:%M:%SZ"),
        "errors": [],
        "ping": {"status": "pong"},
        "config": {"state": "running", "dry_run": True, "max_open_trades": 4, "stake_amount": 4.0},
        "trades": {"trades": []},
        "balance": {"total": 100.0},
        "freeze": {"version": "v4.6", "strategy_sha256": None, "config_sha256": None},
        "risk_state": {"high_water": 100.0, "starting_equity": 100.0},
        "p5": {"generated_at": _fresh},
        "alert_status": {"channel_ready": True, "undelivered": 0},
        "log_tail": "all good",
        "halt_events_tail": "",
        "timers": {t: {"next": 1, "last": 1} for t in agent.EXPECTED_TIMERS},
        "units": {t.replace(".timer", ".service"): {"active": "active", "result": "success"}
                  for t in agent.EXPECTED_TIMERS},
        "services": {s: "active" for s in agent.EXPECTED_SERVICES},
        "hermes_gateway": "active",
        "disk": "Filesystem 1024-blocks Used Available Capacity Mounted on\n/dev/sda2 100 40 60 40% /",
        "mem": "Mem: 7942 1500 2000 100 4000 6000",
        "load": (0.1, 0.1, 0.1),
        "warp": str(int(time.time())),
        "chrony": "Leap status     : Normal",
        "candle_age_api": 2.0,
        "candle_file": 2.0,
    }


def _check_engine():
    ctx = base_ctx()
    case("正常：引擎无发现", codes(agent.check_engine(ctx)), [])

    ctx = base_ctx(); ctx["ping"] = None
    case("API 不可达 -> critical", codes(agent.check_engine(ctx)), ["engine_unreachable"])

    ctx = base_ctx(); ctx["config"]["state"] = "stopped"
    case("引擎停了 -> critical", codes(agent.check_engine(ctx)), ["engine_not_running"])

    ctx = base_ctx(); ctx["config"]["dry_run"] = False
    case("不在 dry_run -> critical", codes(agent.check_engine(ctx)), ["engine_not_dry_run"])

    ctx = base_ctx(); ctx["trades"] = {"trades": [{"is_open": True}] * 5}
    case("持仓 5 > 上限 4", codes(agent.check_engine(ctx)), ["overtrade"])

    ctx = base_ctx(); ctx["trades"] = [{"is_open": True}]
    case("trades 列表格式兼容", codes(agent.check_engine(ctx)), [])


def _check_health():
    ctx = base_ctx()
    f = [x for x in agent.check_health(ctx) if x["code"] != "no_backup"]
    case("新鲜度正常时无行情/日报告警", [x["code"] for x in f], [])

    ctx = base_ctx(); ctx["candle_age_api"] = 7.2
    case("K 线 7.2h -> stale", [x["code"] for x in agent.check_health(ctx) if "candle" in x["code"]], ["stale_candles"])

    ctx = base_ctx(); ctx["candle_age_api"] = None; ctx["candle_file"] = None
    case("拿不到 K 线时间", [x["code"] for x in agent.check_health(ctx) if "candle" in x["code"]], ["no_candles"])

    ctx = base_ctx(); ctx["p5"] = {}
    case("没有日报", [x["code"] for x in agent.check_health(ctx) if "report" in x["code"]], ["no_report"])

    ctx = base_ctx(); ctx["p5"] = {"generated_at": "2026-11-05T00:00:00+00:00"}
    case("日报过期", [x["code"] for x in agent.check_health(ctx) if "report" in x["code"]], ["stale_report"])

    ctx = base_ctx(); ctx["risk_state"] = {"high_water": 20.0}; ctx["balance"] = {"total": 15.0}
    case("回撤 25% -> warn", [x["code"] for x in agent.check_health(ctx) if "draw" in x["code"]], ["drawdown"])

    ctx = base_ctx(); ctx["risk_state"] = {"high_water": 20.0}; ctx["balance"] = {"total": 13.0}
    case("回撤 35% -> critical", [x["code"] for x in agent.check_health(ctx) if "draw" in x["code"]], ["deep_drawdown"])


def _check_timers_services_and_hermes():
    case("EXPECTED_TIMERS 包含 ft-tests.timer", "ft-tests.timer" in agent.EXPECTED_TIMERS, True)

    ctx = base_ctx()
    case("定时器齐全", codes(agent.check_timers(ctx)), [])
    case("服务全部 active", codes(agent.check_services(ctx)), [])
    case("Hermes 网关 active", codes(agent.check_hermes_gateway(ctx)), [])

    ctx = base_ctx(); del ctx["timers"]["ft-tests.timer"]
    case("缺少 ft-tests.timer -> timer_missing", codes(agent.check_timers(ctx)), ["timer_missing"])

    ctx = base_ctx(); ctx["timers"] = {}
    case("定时器全部缺失", codes(agent.check_timers(ctx)), ["timer_missing"] * len(agent.EXPECTED_TIMERS))

    # v7（2026-11-18）：单元失败不再由 ft-agent 上报 —— 改由 systemd OnFailure 走
    # ops/unit_fail.py（附 journalctl 尾部），两处都报会让同一根因发两条消息。
    ctx = base_ctx(); ctx["units"]["ft-backup.service"]["result"] = "exit-code"
    case("单元失败不再重复上报（OnFailure 负责）", codes(agent.check_timers(ctx)), [])

    ctx = base_ctx(); ctx["timers"] = None
    case("读不到定时器列表", codes(agent.check_timers(ctx)), ["timers_unreadable"])

    ctx = base_ctx(); ctx["hermes_gateway"] = "inactive"
    case("Hermes 网关停机 -> hermes_gateway_down", codes(agent.check_hermes_gateway(ctx)), ["hermes_gateway_down"])


def _check_halt():
    ctx = base_ctx()
    ctx["halt_events_tail"] = "\n".join([
        json.dumps({"event": "halt", "halt_id": "h1", "reason": "peak_drawdown_halt"}),
        json.dumps({"event": "reset", "halt_id": "h1"}),
    ])
    case("已复位 -> 不报", codes(agent.check_halt(ctx)), [])

    ctx = base_ctx()
    ctx["halt_events_tail"] = json.dumps({"event": "halt", "halt_id": "h2", "reason": "monthly_loss_halt"})
    case("未复位 -> critical", codes(agent.check_halt(ctx)), ["halt_open"])

    ctx = base_ctx(); ctx["halt_events_tail"] = "not json\n{broken"
    case("台账损坏不崩", codes(agent.check_halt(ctx)), [])


def _check_alerts():
    ctx = base_ctx()
    case("通道就绪且无积压 -> 不报", codes(agent.check_alerts(ctx)), [])

    ctx = base_ctx(); ctx["alert_status"] = {"channel_ready": False, "undelivered": 3}
    case("无通道且有积压 -> high", codes(agent.check_alerts(ctx)), ["alerts_blackhole"])

    ctx = base_ctx(); ctx["alert_status"] = {"channel_ready": False, "undelivered": 0}
    case("无通道但无积压 -> 不报", codes(agent.check_alerts(ctx)), [])

    ctx = base_ctx(); ctx["alert_status"] = {"channel_ready": True, "undelivered": 25}
    case("积压 >=20 -> warn", codes(agent.check_alerts(ctx)), ["alerts_backlog"])


def _check_host():
    ctx = base_ctx()
    f = [x for x in agent.check_host(ctx) if x["code"] != "warp_stale"]
    case("主机正常", [x["code"] for x in f], [])

    ctx = base_ctx(); ctx["disk"] = "Filesystem 1024-blocks Used Available Capacity Mounted on\n/dev/sda2 100 95 5 95% /"
    case("磁盘 95%", [x["code"] for x in agent.check_host(ctx) if x["code"] == "disk_full"], ["disk_full"])

    ctx = base_ctx(); ctx["mem"] = "Mem: 7942 7000 100 100 400 300"
    case("可用内存不足", [x["code"] for x in agent.check_host(ctx) if x["code"] == "mem_low"], ["mem_low"])

    ctx = base_ctx(); ctx["warp"] = "1"
    case("WARP 握手过期", [x["code"] for x in agent.check_host(ctx) if x["code"] == "warp_stale"], ["warp_stale"])

    ctx = base_ctx(); ctx["chrony"] = "Leap status     : Not synchronised"
    case("时钟未同步", [x["code"] for x in agent.check_host(ctx) if x["code"] == "clock_unsynced"], ["clock_unsynced"])


def _check_logs():
    ctx = base_ctx(); ctx["log_tail"] = "Traceback (most recent call last):"
    case("日志有 Traceback", codes(agent.check_logs(ctx)), ["log_traceback"])

    ctx = base_ctx(); ctx["log_tail"] = "2026-11-08 ERROR something bad"
    case("日志有 ERROR", codes(agent.check_logs(ctx)), ["log_error"])

    ctx = base_ctx()
    case("日志干净", codes(agent.check_logs(ctx)), [])


def _check_order():
    ctx = base_ctx()
    ctx["config"]["dry_run"] = False
    ctx["log_tail"] = "Traceback (most recent call last):"
    fs = agent.run_rules(ctx)
    case("critical 排在最前", fs[0]["level"], "critical")

    ctx = base_ctx(); ctx["errors"] = ["profit: timeout"]
    case("采集部分失败要显式报出来", "collector_partial" in codes(agent.run_rules(ctx)), True)


def _check_no_write_paths():
    src = Path(agent.__file__).read_text(encoding="utf-8")
    banned = ["/forceenter", "/forceexit", "/reload_config", "/blacklist", "/delete",
              "?trade_id=", "/stop", "/pause"]
    hits = [b for b in banned if b in src]
    case("不含下单/改参/停止类端点", hits, [])

    parts = src.split('method="POST"')
    case("恰好 1 处 POST（仅引擎登录，已退役内联 LLM）", len(parts) - 1, 1)
    engine_posts = [p for p in parts[:-1] if "127.0.0.1:8899" in p[-600:] or 'API + "/api/v1/' in p[-600:]]
    case("引擎侧只有登录一处 POST",
         all("token/login" in p[-400:] for p in engine_posts) and len(engine_posts) == 1, True)
    case("不含提币关键词", [w for w in ["withdraw", "transfer", "apiSecret", "apiKey"] if w in src], [])


def _check_single_node_mode():
    ctx = base_ctx()
    ctx["timers"].pop("primary-watch-backup.timer", None)
    old = os.environ.get("FT_SINGLE_NODE")
    try:
        os.environ["FT_SINGLE_NODE"] = "1"
        case("单机模式跳过 primary-watch-backup.timer", codes(agent.check_timers(ctx)), [])
        os.environ["FT_SINGLE_NODE"] = "0"
        case("多机模式仍检查 primary-watch-backup.timer", codes(agent.check_timers(ctx)), ["timer_missing"])
    finally:
        if old is None:
            os.environ.pop("FT_SINGLE_NODE", None)
        else:
            os.environ["FT_SINGLE_NODE"] = old


def main():
    global PASS, FAIL
    PASS = FAIL = 0
    for fn in (_check_engine, _check_health, _check_timers_services_and_hermes, _check_halt,
               _check_alerts, _check_logs, _check_host, _check_order, _check_no_write_paths,
               _check_single_node_mode):
        fn()
    print("\n%d passed, %d failed" % (PASS, FAIL))
    return 0 if FAIL == 0 else 1


def test_ft_agent_rules_contract():
    assert main() == 0


if __name__ == "__main__":
    sys.exit(main())
