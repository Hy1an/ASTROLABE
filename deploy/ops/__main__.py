#!/usr/bin/env python3
"""python -m ops —— ASTROLABE 运维域统一 CLI 调度入口。

用法：
  python -m ops --list
  python -m ops <domain> <command> [args...]
  python -m ops <command> [args...]
"""
from __future__ import annotations

import importlib
import os
import sys

from .bus import COMMANDS as _BUS_CMDS
from .farm import COMMANDS as _FARM_CMDS
from .reporting import COMMANDS as _REPORT_CMDS
from .sync import COMMANDS as _SYNC_CMDS

_HERE = os.path.dirname(os.path.abspath(__file__))

_RISK_CMDS = {
    "agent": ("ft_agent", "常驻确定性观测 agent（支持 --once / --status）"),
    "ledger": ("signal_ledger", "信号影子台账与基准对比"),
    "kill-guard": ("kill_guard", "四谓词条件性紧急刹车守卫"),
    "equity-dd": ("equity_dd", "刷新含浮亏权益与回撤状态"),
    "breadth-gate": ("breadth_gate", "读写信号广度闸门阈值"),
    "evidence-gate": ("evidence_gate", "带证据与 TTL 的广度闸门收紧"),
    "budget-guard": ("budget_guard", "LLM 每日/单任务预算闸门"),
    "prereg-conc": ("prereg_conc", "广度闸门离线台账对照评估"),
    "drift": ("drift_scan", "边际漂移与变点扫描"),
    "replica-guard": ("replica_guard", "异地对账状态守卫"),
}

DOMAINS = {
    "risk": _RISK_CMDS,
    "farm": _FARM_CMDS,
    "bus": _BUS_CMDS,
    "reporting": _REPORT_CMDS,
    "sync": _SYNC_CMDS,
}

# 扁平别名索引（仅在唯一无歧义时生效，完整路径始终为 <domain> <command>）
FLAT_ALIASES = {
    f"{domain}:{cmd}": (mod, desc)
    for domain, cmds in DOMAINS.items()
    for cmd, (mod, desc) in cmds.items()
}
_SIMPLE_ALIASES = {}
for _domain, _cmds in DOMAINS.items():
    for _cmd, _target in _cmds.items():
        _SIMPLE_ALIASES.setdefault(_cmd, (_domain, _target))


def format_catalog() -> str:
    lines = ["ASTROLABE ops CLI (python -m ops <domain> <command> [args...])", ""]
    for domain, cmds in DOMAINS.items():
        lines.append(f"[{domain}]")
        for cmd, (mod, desc) in sorted(cmds.items()):
            lines.append(f"  {domain:<10} {cmd:<18} -> {mod}.py  {desc}")
        lines.append("")
    return "\n".join(lines).rstrip()


def resolve_target(argv: list[str]) -> tuple[str, list[str]]:
    """把 CLI 参数解析为 (module_name, forwarded_argv)。"""
    if not argv or argv[0] in ("-h", "--help", "help", "--list"):
        return ("", [])
    head = argv[0]
    if head in DOMAINS:
        if len(argv) < 2 or argv[1] in ("-h", "--help", "help"):
            return (f"__domain__:{head}", [])
        sub = argv[1]
        if sub not in DOMAINS[head]:
            raise KeyError(f"未知命令：{head} {sub}")
        return (DOMAINS[head][sub][0], argv[2:])
    if head in FLAT_ALIASES:
        return (FLAT_ALIASES[head][0], argv[1:])
    if head in _SIMPLE_ALIASES:
        return (_SIMPLE_ALIASES[head][1][0], argv[1:])
    raise KeyError(f"未知领域或命令：{head}")


def dispatch(argv: list[str] | None = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    try:
        mod_name, rest = resolve_target(args)
    except KeyError as exc:
        print(f"error: {exc}\n运行 `python -m ops --list` 查看可用命令。", file=sys.stderr)
        return 2

    if not mod_name:
        print(format_catalog())
        return 0
    if mod_name.startswith("__domain__:"):
        domain = mod_name.split(":", 1)[1]
        for cmd, (m, desc) in sorted(DOMAINS[domain].items()):
            print(f"  {domain} {cmd:<18} -> {m}.py  {desc}")
        return 0

    if _HERE not in sys.path:
        sys.path.insert(0, _HERE)
    mod = importlib.import_module(mod_name)
    main_fn = getattr(mod, "main", None)
    if not callable(main_fn):
        print(f"error: 模块 {mod_name} 未提供 main(argv) 入口", file=sys.stderr)
        return 2

    saved_argv = sys.argv
    sys.argv = [f"ops.{mod_name}"] + rest
    try:
        try:
            rc = main_fn(rest)
        except TypeError:
            rc = main_fn()
        return int(rc or 0)
    finally:
        sys.argv = saved_argv


if __name__ == "__main__":
    sys.exit(dispatch())
