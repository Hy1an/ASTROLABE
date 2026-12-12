#!/usr/bin/env python3
"""opverbs.py —— Hermes 可以调用的运维动作目录（唯一事实源）。

设计原则
--------
1. **动词化，不给 shell**：每个动词映射到一段**固定 argv**，参数只允许标量且逐个校验，
   永不拼接字符串、永不过 subprocess(shell=True)。Hermes 无法注入任意命令。
2. **三档权限**：
   - READ：只读，自动执行，无副作用；
   - WRITE：可逆/幂等写操作，自动执行但受速率限制 + 审计 + 失败告警；
   - L1：绝不由 Hermes 执行（改冻结、改白名单、改资金、改 systemd、紧急刹车），
     只返回「需人工」并留痕。
3. **每个动词必须声明**：risk、argv、args schema、超时、是否幂等。
"""

import os
import re
import sys

APP = "/srv/ft-dryrun"
OPS = os.path.join(APP, "ops")
PY = "/usr/bin/python3"

READ = "READ"
WRITE = "WRITE"
L1 = "L1"

# logs 动词可查的 systemd 单元（链日志走 journal，不落文件）
LOGS = {
    "cycle": "ft-cycle.service",
    "daily": "ft-daily.service",
    "backup": "ft-backup.service",
    "opbus": "ft-opbus.service",
    "kill": "ft-kill.service",
}

# 允许读的 reports 文件（report 动词）
REPORTS = {
    "host_snapshot": "host_snapshot.json",
    "audit": "audit_replica.json",
    "p5": "p5_progress.json",
    "farm_gaps": "farm_gaps.json",
    "prereg_conc": "prereg_conc.json",
    "p5_watch": "p5_watch_state.json",
    "stop_anatomy": "stop_loss_anatomy.json",
    "trial_ledger": "farm/trial_ledger.json",
    "drift": "drift_scan.json",
    "breadth": "prereg_conc.json",
    "evidence_gate": "evidence_gate.jsonl",
    "autonomy": "autonomy_candidates.jsonl",
    "autonomy_ready": "autonomy_readiness.json",
}

NAME_RE = re.compile(r"^[a-z0-9][a-z0-9_.-]{0,63}$")

class ArgError(ValueError):
    pass


class L1Error(ArgError):
    pass

def _int_arg(args, key, default, lo, hi):
    v = args.get(key, default)
    if isinstance(v, bool) or not isinstance(v, int):
        raise ArgError("%s 必须是整数" % key)
    if not (lo <= v <= hi):
        raise ArgError("%s 须在 [%d, %d]" % (key, lo, hi))
    return v

def _enum_arg(args, key, allowed, default=None):
    v = args.get(key, default)
    if v not in allowed:
        raise ArgError("%s 须是 %s 之一" % (key, "/".join(sorted(allowed))))
    return v

def _reason(args):
    r = str(args.get("reason") or "").strip()
    if len(r) < 4:
        raise ArgError("reason 必填且至少 4 字（写进审计）")
    return r[:200]

# argv 构造器（只接收已校验的标量）

def b_selfcheck(a):
    return [PY, os.path.join(OPS, "selfcheck.py")]

def b_snapshot(a):
    return [PY, os.path.join(OPS, "host_snapshot.py"), "--print"]

def b_report(a):
    name = _enum_arg(a, "name", set(REPORTS))
    return ["cat", os.path.join(APP, "reports", REPORTS[name])]

def b_ledger(a):
    return [PY, os.path.join(OPS, "signal_ledger.py"), "--summary"]

def b_p5(a):
    return ["cat", os.path.join(APP, "reports", "p5_progress.json")]

def b_farm_state(a):
    return ["sh", "-c",
            "echo '## queue'; ls -1 %s/farm/queue 2>/dev/null; "
            "echo '## staging'; ls -1 %s/farm/staging 2>/dev/null; "
            "echo '## done(tail)'; ls -1t %s/farm/done 2>/dev/null | head -5"
            % (APP, APP, APP)]

def b_alerts(a):
    return [PY, os.path.join(OPS, "alert.py"), "--status"]

def b_logs(a):
    name = _enum_arg(a, "name", set(LOGS))
    n = _int_arg(a, "lines", 40, 1, 200)
    return ["journalctl", "-u", LOGS[name], "-n", str(n), "--no-pager", "-o", "short-iso"]

def b_gate_status(a):
    return [PY, os.path.join(OPS, "breadth_gate.py"), "status"]

def b_ctl_pause(a):
    _reason(a)
    return ["sh", os.path.join(OPS, "ctl.sh"), "pause", "hermes-opbus"]

def b_ctl_resume(a):
    _reason(a)
    return ["sh", os.path.join(OPS, "ctl.sh"), "resume", "hermes-opbus"]

def _cron_name(args):
    name = str(args.get("name") or "").strip()
    if not re.match(r"^(hermes-|astrolabe-research-)[a-z0-9-]{1,40}$", name) or not re.match(
        r"^[a-z0-9][a-z0-9-]{2,48}$", name
    ):
        raise ArgError("name 须以 hermes- 或 astrolabe-research- 开头且仅含小写字母/数字/连字符")
    return name


def _cron_expr(args):
    expr = str(args.get("expr") or "").strip()
    fields = expr.split()
    if len(fields) != 5:
        raise ArgError("expr 必须是 5 段 cron 表达式")
    if fields[0] == "*":
        raise ArgError("expr 分钟段不得为 *（最小周期 60 分钟）")
    return expr


def b_gate_set(a):
    """AUTONOMY-7：证据闸门。只允许 3..5（收紧）；value>3 必须带可核查证据。
    由 evidence_gate.py 在主机侧再校验一次并 arm 12h TTL（policy 可配）自动回落 3。"""
    reason = _reason(a)
    v = _int_arg(a, "value", 3, 3, 5)
    if v > 3:
        ev = str(a.get("evidence") or "").strip()
        if len(ev) < 12:
            raise ArgError("evidence 必填且至少 12 字（写清可核查来源，不能空话）")
        return [PY, os.path.join(OPS, "evidence_gate.py"),
                "--", str(v), ev[:400], reason]
    return [PY, os.path.join(OPS, "evidence_gate.py"), "--", "3",
            "baseline restore (pre-registered)", reason]

AUTO_CAND_RE = re.compile(r"^auto-[a-z0-9][a-z0-9_-]{0,63}\.json$")

def b_auto_candidate(a):
    """AUTONOMY-8：把 staging 候选送进 autoapply 硬判据门禁（判据不接受候选自带）。"""
    reason = _reason(a)
    name = str(a.get("name") or "").strip()
    if not AUTO_CAND_RE.match(name):
        raise ArgError("name 须形如 auto-<小写id>.json（staging 文件名）")
    return [PY, os.path.join(OPS, "autonomy_candidate.py"), "--", name, reason]

def b_farm_collect(a):
    return [PY, os.path.join(OPS, "farm_collect.py")]

def b_run_cycle(a):
    _reason(a)
    return ["sh", os.path.join(OPS, "cycle.sh")]

def b_daily_dry(a):
    _reason(a)
    return ["sh", os.path.join(OPS, "daily_chain.sh"), "--dry"]

RESTARTABLE = {
    "webui": "astrolabe-webui.service",
    "webui-gate": "astrolabe-webui-gate.service",
    "ft-cycle": "ft-cycle.service",
    "ft-daily": "ft-daily.service",
    "ft-backup": "ft-backup.service",
}

def b_svc_restart(a):
    _reason(a)
    name = _enum_arg(a, "name", set(RESTARTABLE))
    return ["systemctl", "restart", RESTARTABLE[name]]

def b_heal_farm(a):
    _reason(a)
    return [PY, os.path.join(OPS, "farm_heal.py")]

def b_propose_change(a):
    """提一条 L1 变更建议（自己不执行，等人工批准）。"""
    kind = _enum_arg(a, "kind", {"param", "whitelist", "strategy", "ops"})
    why = _reason(a)
    title = str(a.get("title") or "").strip()
    if len(title) < 4:
        raise ArgError("title 必填（≥4 字，一句话说明改什么）")
    detail = str(a.get("detail") or "").strip()
    evidence = str(a.get("evidence") or "").strip()
    argv = [PY, os.path.join(OPS, "proposal.py"), "add",
            "--kind=" + kind, "--title=" + title[:120], "--why=" + why, "--actor=hermes"]
    if detail:
        argv.append("--detail=" + detail[:600])
    if evidence:
        argv.append("--evidence=" + evidence[:400])
    return argv

def b_evidence_refresh(a):
    """刷新测量证据（容器内跑 calib_blend），让自主决策链有新鲜依据。"""
    return [PY, os.path.join(OPS, "refresh_evidence.py")]

def b_autonomy_status(a):
    """AUTONOMY-8：自主决策链今日是否具备可行动依据（只读体检）。"""
    return [PY, os.path.join(OPS, "autonomy_readiness.py")]

def b_ttl_status(a):
    return [PY, os.path.join(OPS, "action_ttl.py"), "--status"]

def b_auto_apply(a):
    """跑一次自动应用（全流程自动化，2026-11-26）：证据与上限全部由 policy 决定。"""
    return [PY, os.path.join(OPS, "autoapply.py")]

def b_kill(a):
    """紧急刹车（有条件放权）：四条硬谓词由主机侧现算，Hermes 只能请求不能决定。"""
    return [PY, os.path.join(OPS, "kill_guard.py"), "--reason=" + _reason(a)]

def b_bt_run(a):
    """即时回测（只读计算）：固定 25 对白名单，结果写 reports/farm/ad-hoc。"""
    strat = str(a.get("strategy") or "EmaBreakoutBreadth")
    name = strat if strat.endswith(".py") else strat + ".py"
    if not re.match(r"^[A-Za-z][A-Za-z0-9_]{2,48}\.py$", name):
        raise ArgError("strategy 名非法")
    base = name[:-3]
    is_deployed = (
        base in ("EmaBreakout", "EmaBreakoutBreadth")
        or os.path.isfile(os.path.join(APP, "user_data/strategies", name))
    )
    if not is_deployed:
        if not os.path.isfile(os.path.join("/srv/ft-dryrun/farm/staging_strategies", name)):
            raise ArgError("策略不存在于 user_data/strategies 或 staging_strategies：%s" % name)
    tr = str(a.get("timerange") or "")
    if not re.match(r"^\d{8}-(\d{8})?$", tr):
        raise ArgError("timerange 需形如 20260101- 或 20260101-20261120")
    argv = ["sh", os.path.join(OPS, "bt_run.sh"), base, tr]
    if not is_deployed:
        argv.append("variant")
    return argv

def b_self_soul_append(a):
    """追加一段 SOUL（只允许纯追加；红线块被改会被 selfcfg 拒绝；不在 validate 阶段写盘）。"""
    text = str(a.get("text") or "")
    if len(text.strip()) < 20:
        raise ArgError("text 太短（≥20 字，写清这条规则想让未来的你做什么）")
    if len(text) > 8000:
        raise ArgError("text 过长（≤8000 字）")
    return [PY, os.path.join(OPS, "selfcfg.py"), "soul.append",
            "--text=" + text, "--why=" + _reason(a)]

def b_self_cron_add(a):
    """新建自有 cron（只能 hermes-/astrolabe-research- 前缀，deliver 只能 local）。"""
    name = _cron_name(a)
    expr = _cron_expr(a)
    prompt = str(a.get("prompt") or "")
    if len(prompt.strip()) < 20:
        raise ArgError("prompt 太短（≥20 字）")
    if len(prompt) > 4000:
        raise ArgError("prompt 过长（≤4000 字）")
    return [PY, os.path.join(OPS, "selfcfg.py"), "cron.add",
            "--name=" + name, "--expr=" + expr, "--prompt=" + prompt,
            "--why=" + _reason(a)]

def b_self_cron_edit(a):
    name = _cron_name(a)
    prompt = str(a.get("prompt") or "")
    if len(prompt.strip()) < 20:
        raise ArgError("prompt 太短（≥20 字）")
    if len(prompt) > 4000:
        raise ArgError("prompt 过长（≤4000 字）")
    return [PY, os.path.join(OPS, "selfcfg.py"), "cron.edit",
            "--name=" + name, "--prompt=" + prompt, "--why=" + _reason(a)]

def b_research_pack(a):
    return [PY, os.path.join(OPS, "research_loop.py")]

def b_decide_log(a):
    action = str(a.get("action") or "").strip()
    why = str(a.get("why") or "").strip()
    if not action or not NAME_RE.match(action):
        raise ArgError("action 必填且只能是小写字母/数字/._-")
    if len(why) < 4:
        raise ArgError("why 必填且至少 4 字（会进决策日志与晨报）")
    argv = [PY, os.path.join(OPS, "decide_log.py")]
    outcome = str(a.get("outcome") or "").strip()
    if outcome:
        argv.append("--outcome=" + outcome[:200])
    argv.extend(["--", action, why[:400]])
    return argv

def b_decisions(a):
    return ["tail", "-n", "40", "/srv/ft-dryrun/reports/hermes_decisions.jsonl"]

def b_notify_policy(a):
    return [PY, os.path.join(OPS, "alert.py"), "--policy"]

def b_run_tests(a):
    return ["sh", os.path.join(OPS, "tests", "run_tests.sh")]

# 目录

VERBS = {
    # 只读
    "selfcheck":    {"risk": READ, "build": b_selfcheck, "timeout": 90,  "doc": "10 项自检（冻结/引擎/行情/备份/磁盘）"},
    "snapshot":     {"risk": READ, "build": b_snapshot,  "timeout": 60,  "doc": "主机快照（容器/磁盘/内存/timer）"},
    "report":       {"risk": READ, "build": b_report,    "timeout": 20,  "doc": "读 reports 白名单文件，args.name"},
    "ledger":       {"risk": READ, "build": b_ledger,    "timeout": 240, "doc": "信号台账 headline（独立窗口口径）"},
    "p5":           {"risk": READ, "build": b_p5,        "timeout": 20,  "doc": "P5 判据进度"},
    "farm_state":   {"risk": READ, "build": b_farm_state,"timeout": 20,  "doc": "农场 queue/staging/done"},
    "alerts":       {"risk": READ, "build": b_alerts,    "timeout": 30,  "doc": "告警记录与投递状态"},
    "logs":         {"risk": READ, "build": b_logs,      "timeout": 20,  "doc": "看链日志，args.name/lines"},
    "gate_status":  {"risk": READ, "build": b_gate_status,"timeout": 20, "doc": "广度闸门当前阈值"},
    "tests":        {"risk": READ, "build": b_run_tests, "timeout": 180, "doc": "跑单测套件（只读，无副作用）"},

    # 可逆写
    "ctl.pause":    {"risk": WRITE, "build": b_ctl_pause,  "timeout": 60, "doc": "暂停入场（可逆，args.reason）", "rate": True},
    "ctl.resume":   {"risk": WRITE, "build": b_ctl_resume, "timeout": 60, "doc": "恢复入场（可逆，args.reason）", "rate": True},
    "gate.set":     {"risk": WRITE, "build": b_gate_set,   "timeout": 20,
                     "doc": "按证据收紧广度闸门到 3..5（只收紧不放宽；value>3 需 args.evidence/reason；12h 自动回落 3）", "rate": True},
    "farm.collect": {"risk": WRITE, "build": b_farm_collect,"timeout": 120, "doc": "归档农场结果（幂等）", "rate": True},
    "auto.candidate": {"risk": WRITE, "build": b_auto_candidate, "timeout": 30,
                       "doc": "自主提交参数候选（args.name=staging/auto-*.json）：经 autoapply 硬判据"
                              "（证据 kind/verdict=skill/dsr>=0.95/样本>=100/参数溯源）校验，"
                              "通过才写 reports/autoapply_candidate.json，由 ft-daily 自动应用并可回滚；"
                              "24h 内最多 1 条", "rate": True},
    "run.cycle":    {"risk": WRITE, "build": b_run_cycle,   "timeout": 600, "doc": "手动跑一轮周期链（args.reason）", "rate": True},
    "daily.dry":    {"risk": WRITE, "build": b_daily_dry,   "timeout": 900, "doc": "每日链 dry-run（不落副作用，args.reason）", "rate": True},

    "svc.restart":  {"risk": WRITE, "build": b_svc_restart, "timeout": 120,
                     "doc": "重启白名单服务 name=webui|webui-gate|ft-cycle|ft-daily|ft-backup（args.reason）", "rate": True},
    "heal.farm":    {"risk": WRITE, "build": b_heal_farm, "timeout": 180,
                     "doc": "清掉农场失败计数并重排失败任务（幂等，args.reason）", "rate": True},
    "propose.change": {"risk": WRITE, "build": b_propose_change, "timeout": 20,
                       "doc": "提一条 L1 变更建议（kind=param|whitelist|strategy|ops；只登记不执行）",
                       "rate": True},
    "ttl":            {"risk": READ, "build": b_ttl_status, "timeout": 20,
                       "doc": "看自主动作是否即将自动回退"},
    "evidence.refresh": {"risk": WRITE, "build": b_evidence_refresh, "timeout": 300,
                         "doc": "刷新测量证据（容器内跑 calib_blend 写 reports/calib_blend.json）；只刷新测量结果，不改任何参数", "rate": True},
    "autonomy.status": {"risk": READ, "build": b_autonomy_status, "timeout": 30,
                        "doc": "自主决策链体检：今日是否有新鲜 skill 证据、能否提交候选、闸门/TTL 状态"},
    "self.soul_append": {"risk": WRITE, "build": b_self_soul_append, "timeout": 30,
                         "doc": "追加一段 SOUL 规则（args.text）；只允许纯追加，红线块被改会拒绝；自动快照可回滚",
                         "rate": True},
    "self.cron_add":    {"risk": WRITE, "build": b_self_cron_add, "timeout": 30,
                         "doc": "新建自有定时任务（args.name/expr/prompt）：仅 hermes- 或 astrolabe-research- 前缀，"
                                "deliver 强制 local，间隔 ≥60 分钟，最多 8 个",
                         "rate": True},
    "self.cron_edit":   {"risk": WRITE, "build": b_self_cron_edit, "timeout": 30,
                         "doc": "改自有定时任务的 prompt（args.name/prompt）；受保护任务与推送类型不可改",
                         "rate": True},
    "research.pack":    {"risk": READ, "build": b_research_pack, "timeout": 120,
                         "doc": "生成/刷新每周研究复盘包 reports/research_pack.json（只读汇总 + 红线清单 + DSR 成本）"},
    "decide.log":   {"risk": WRITE, "build": b_decide_log, "timeout": 20,
                     "doc": "记录一条自主决策（args.action/why/outcome）——扩权的前提是留痕", "rate": False},
    "auto.apply":   {"risk": WRITE, "build": b_auto_apply, "timeout": 300,
                     "doc": "跑一次自动应用（读 reports/autoapply_candidate.json；证据门槛/每日上限由"
                            " policy/autonomy.json 决定，硬判据仍在主机侧；无候选时空跑 rc=0）",
                     "rate": True},
    "decisions":    {"risk": READ, "build": b_decisions, "timeout": 20,
                     "doc": "读自己最近的自主决策日志"},
    "policy":       {"risk": READ, "build": b_notify_policy, "timeout": 20,
                     "doc": "读告警分级策略（什么会打扰用户）"},

    # L1：Hermes 永不执行
    "ctl.kill":     {"risk": WRITE, "build": b_kill, "timeout": 150,
                     "doc": "紧急刹车（强平+停机+PAUSED）——有条件放权：引擎非 running / selfcheck 有 fails / "
                            "持仓亏损≤-10%（止损失效）/ 行情陈旧>8h 且持仓，四条任一成立才执行；"
                            "触发后发 critical 告警并 arm 6h「selfcheck 绿才恢复」的 TTL", "rate": True},
    "bt.run":       {"risk": WRITE, "build": b_bt_run, "timeout": 420,
                     "doc": "即时回测（只读计算）：args.strategy=冻结策略或 staging 变体、args.timerange=YYYYMMDD-；"
                            "固定 25 对白名单，结果写 reports/farm/ad-hoc（不进 trial_ledger）", "rate": True},
    "change.param": {"risk": L1, "build": None, "timeout": 0, "doc": "改参数——仅人工经 change.py"},
    "change.strategy": {"risk": L1, "build": None, "timeout": 0, "doc": "换策略——仅人工经 change.py"},
    "halt.reset":   {"risk": L1, "build": None, "timeout": 0, "doc": "复位硬熔断——仅人工"},
    "whitelist":    {"risk": L1, "build": None, "timeout": 0, "doc": "改白名单——仅人工"},
}

# 速率限制（WRITE 动词）——默认值 = 2026-11-25 口径；正常路径读 policy/autonomy.json
# （2026-11-26 全流程自动化：12/h、30s → 24/h、15s）
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
try:
    from lib import policy as _policy  # noqa: E402
    _rate = _policy.opbus()
except Exception:  # noqa: BLE001  policy 不可用时保持旧口径
    _rate = {}
RATE_MAX_PER_HOUR = int(12 if _rate.get("rate_max_per_hour") is None else _rate["rate_max_per_hour"])
RATE_MIN_GAP_SEC = int(30 if _rate.get("rate_min_gap_sec") is None else _rate["rate_min_gap_sec"])

def catalog_text():
    """给 Hermes 看的动词清单（README 由 opbus.py --catalog 输出）。"""
    lines = []
    for name in sorted(VERBS):
        v = VERBS[name]
        lines.append("%-16s %-6s %s" % (name, v["risk"], v["doc"]))
    return "\n".join(lines)

def validate(req):
    """校验一个请求，返回 (verb_def, argv, reason) 或抛 ArgError。"""
    if not isinstance(req, dict):
        raise ArgError("请求必须是 JSON 对象")
    verb = req.get("verb")
    if not isinstance(verb, str) or verb not in VERBS:
        raise ArgError("未知动词 %r（--catalog 查看清单）" % (verb,))
    d = VERBS[verb]
    if "_policy" in globals():
        locks = _policy.hard_locks()
        ai_forbidden = set(locks.get("ai_forbidden_verbs") or ()) | set(locks.get("human_only_verbs") or ())
    else:
        ai_forbidden = set()
    if d["risk"] == L1 or verb in ai_forbidden:
        raise L1Error("L1 动作不允许 Hermes 执行：%s（需人工）" % verb)
    args = req.get("args") or {}
    if not isinstance(args, dict):
        raise ArgError("args 必须是对象")
    # 容错：reason 允许写在顶层（和 args 内等价），避免调用方因形状不同被拒
    if "reason" not in args and isinstance(req.get("reason"), str) and req["reason"].strip():
        args = dict(args)
        args["reason"] = req["reason"]
    for k in args:
        if not isinstance(k, str) or not NAME_RE.match(k):
            raise ArgError("非法参数名 %r" % (k,))
    argv = d["build"](args)
    reason = str(args.get("reason") or "")[:200]
    return d, argv, reason, verb
