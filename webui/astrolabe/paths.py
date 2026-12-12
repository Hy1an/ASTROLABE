"""产物路径总表：FT 根目录、数据库与 16 个报告产物的位置全部在这里收口。"""
import os
import sys

# 外部（测试 / 运维脚本）仍可 setattr 覆盖 server 或 __main__ 上的同名属性 —— 这是既有部署方式
# 依赖的行为（deploy/tests/test_webui_health.py 就是这么把产物重定向到空目录的），因此每次读取
# 都重新解析一遍覆盖值，而不是在 import 时把路径固化死。
_OVERRIDE_MODULES = ("server", "__main__", "astrolabe.server")
_MISSING = object()

# 看板自身目录（webui/）：静态资源与页面外壳都相对它定位
WEB_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def _defaults():
    root = os.environ.get("FT_ROOT", "/srv/ft-dryrun")
    return {
        "FT_ROOT": root,
        "DB_PATH": os.environ.get("FT_DB_PATH") or os.path.join(root, "user_data", "tradesv3.sqlite"),
        "AGENT_OUT": os.environ.get("AGENT_OUT", "/srv/ft-agent/out/latest.md"),
        "P5_PATH": os.path.join(root, "reports", "p5_status.json"),
        "ALERTS_PATH": os.path.join(root, "reports", "alerts.jsonl"),
        "RISK_PATH": os.path.join(root, "user_data", "reports", "risk_state.json"),
        "FREEZE_PATH": os.path.join(root, "freeze.json"),
        "AUDIT_PATH": os.path.join(root, "reports", "data_audit.json"),
        "DIGEST_PATH": os.path.join(root, "user_data", "reports", "digest_last.json"),
        "INTEL_PATH": os.path.join(root, "reports", "intel"),
        "DECISIONS_PATH": os.path.join(root, "reports", "ai_decisions.jsonl"),
        "TRADE_REVIEW_PATH": os.path.join(root, "reports", "trade_review.jsonl"),
        "CHANGES_PATH": os.path.join(root, "reports", "changes.jsonl"),
        "P5_PROGRESS_PATH": os.path.join(root, "reports", "p5_progress.json"),
        "HOST_SNAP_PATH": os.path.join(root, "reports", "host_snapshot.json"),
        "DRIFT_PATH": os.path.join(root, "reports", "drift_scan.json"),
        "FARM_GAPS_PATH": os.path.join(root, "reports", "farm_gaps.json"),
        "PROPOSE_PATH": os.path.join(root, "reports", "propose_ledger.jsonl"),
        "SIGNAL_LEDGER_PATH": os.path.join(root, "reports", "signal_ledger.json"),
    }


_DEFAULTS = _defaults()


def _override(name):
    for mod_name in _OVERRIDE_MODULES:
        mod = sys.modules.get(mod_name)
        if mod is None:
            continue
        val = mod.__dict__.get(name, _MISSING)
        if val is not _MISSING and val is not None:
            return val
    return _MISSING


def __getattr__(name):
    """PEP 562：路径常量按需解析，优先返回外部注入的覆盖值。"""
    if name in _DEFAULTS:
        got = _override(name)
        return _DEFAULTS[name] if got is _MISSING else got
    raise AttributeError("module %r has no attribute %r" % (__name__, name))


def __dir__():
    return sorted(list(_DEFAULTS) + ["WEB_DIR"])
