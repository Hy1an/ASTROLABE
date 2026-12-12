#!/usr/bin/env python3
"""change.py —— 唯一的改动通道（v4.1 安全加固版）。

核心职责：
  1. 强类型 + 区间 + 风险方向守卫（BOUNDS / PARAM_SPECS）
  2. AST 静态安全门禁（复用 strategy_gate，防止薄子类越权覆盖风控/模块篡改）
  3. flock 并发锁 + 原子写盘 + 失败完整回滚（含薄子类原地更新 dest 回滚）
  4. 仅在重启与回读验证全部成功后才推进 freeze.json 版本
"""
import argparse
import ast
import base64
import contextlib
import hashlib
import json
import math
import os
import re
import shutil
import subprocess
import sys
import time
import urllib.request

try:
    import fcntl
except ImportError:  # Windows 单测环境降级
    fcntl = None

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import strategy_gate  # noqa: E402
from lib import jsonio  # noqa: E402
from lib.common import APP, CONFIG_PATH, REPORTS, require  # noqa: E402

STRATEGY = os.path.join(APP, "user_data/strategies/EmaBreakout.py")
_DEFAULT_STRATEGY = STRATEGY
BREADTH_STRATEGY = os.path.join(APP, "user_data/strategies/EmaBreakoutBreadth.py")
_DEFAULT_BREADTH_STRATEGY = BREADTH_STRATEGY
FREEZE = os.path.join(APP, "freeze.json")
CONFIG = CONFIG_PATH
AUDIT = os.path.join(REPORTS, "changes.jsonl")
ARCHIVE = os.path.join(APP, "user_data/strategies/_archive")
LOCK_PATH = os.path.join(REPORTS, ".change.lock")
API = "http://127.0.0.1:8899"

# 参数元信息：bounds（下限, 上限）、type（强类型）、tighter（收紧方向 le/ge/both）、target（base/breadth）。
PARAM_SPECS = {
    "MAX_STAKE_USDT":       {"bounds": (1.0, 4.0),    "type": float, "tighter": "le",   "target": "base"},
    "MAX_RISK_USDT":        {"bounds": (0.05, 0.14),  "type": float, "tighter": "le",   "target": "base"},
    "STOPLOSS_PCT":         {"bounds": (0.015, 0.05), "type": float, "tighter": "le",   "target": "base"},
    "MIN_SIGNAL_BREADTH":   {"bounds": (1, 8),        "type": int,   "tighter": "ge",   "target": "breadth"},
    "MAX_DAILY_ENTRIES":    {"bounds": (1, 4),        "type": int,   "tighter": "le",   "target": "base"},
    "MONTHLY_LOSS_HALT":    {"bounds": (1.0, 3.5),    "type": float, "tighter": "le",   "target": "base"},
    "PEAK_DD_HALT_FLOOR":   {"bounds": (2.0, 6.0),    "type": float, "tighter": "le",   "target": "base"},
    "PEAK_DD_HALT_RATIO":   {"bounds": (0.10, 0.25),  "type": float, "tighter": "le",   "target": "base"},
    "FEE_RT":               {"bounds": (0.0, 0.01),   "type": float, "tighter": "ge",   "target": "base"},
    "MAX_ENTRY_DEVIATION":  {"bounds": (0.0, 0.01),   "type": float, "tighter": "le",   "target": "base"},
    "MAX_STALE_HOURS":      {"bounds": (1.0, 24.0),   "type": float, "tighter": "le",   "target": "base"},
    "MAX_CANDLE_MOVE":      {"bounds": (0.05, 0.5),   "type": float, "tighter": "le",   "target": "base"},
    # PREREG-VOL 定仓参数：VOL_SCALE_MAX 固定 1.0，"只缩不放"不进表。
    "VOL_TARGET":           {"bounds": (0.005, 0.030),"type": float, "tighter": "le",   "target": "base"},
    "VOL_SCALE_MIN":        {"bounds": (0.3, 0.8),    "type": float, "tighter": "le",   "target": "base"},
    "VOL_LOOKBACK":         {"bounds": (10, 100),     "type": int,   "tighter": "both", "target": "base"},
    "startup_candle_count": {"bounds": (199, 1499),   "type": int,   "tighter": "ge",   "target": "base"},
}
BOUNDS = {name: spec["bounds"] for name, spec in PARAM_SPECS.items()}

# 候选薄子类绝对不许重定义的治理/风控方法（含生命周期与内部风控辅助）
FORBIDDEN_DEF = [
    "__init__",
    "_cfg",
    "_runmode",
    "_trades",
    "_candle_info",
    "_load_risk_state",
    "_save_risk_state",
    "_ensure_halt_event",
    "_read_reset_credential",
    "_consume_reset_flag",
    "_brake_decision",
    "_risk_state",
    "_try_reset",
    "_equity_view",
    "_paused",
    "_data_sanity",
    "_entry_deviation_ok",
    "_halt_threshold",
    "_vol_scaled_stake",
    "_live_mark_price",
    "_file_hashes",
    "bot_start",
    "custom_stake_amount",
    "custom_stoploss",
    "custom_exit",
    "custom_roi",
    "confirm_trade_exit",
    "adjust_trade_position",
    "check_entry_timeout",
    "check_exit_timeout",
    "order_filled",
    "leverage",
    "bot_loop_start",
    "_log",
]

# 不许在子类或模块顶层覆盖的常量与交易开关
FORBIDDEN_CONST = [
    "stoploss",
    "can_short",
    "timeframe",
    "use_custom_stoploss",
    "trailing_stop",
    "minimal_roi",
    "stake_amount",
    "process_only_new_candles",
    "_cfg",
    "_runmode",
    "_trades",
    "VOL_TARGET",
    "VOL_SCALE_MAX",
    "FEE_RT",
    "MAX_STAKE_USDT",
    "MAX_RISK_USDT",
    "MAX_DAILY_ENTRIES",
    "MONTHLY_LOSS_HALT",
    "PEAK_DD_HALT_FLOOR",
    "PEAK_DD_HALT_RATIO",
    "STOPLOSS_PCT",
    "max_open_trades",
]


def now():
    return jsonio.now_iso()


def sha(path):
    with open(path, "rb") as fh:
        return hashlib.sha256(fh.read()).hexdigest()


def _atomic_write_text(path, text):
    parent = os.path.dirname(os.path.abspath(path))
    os.makedirs(parent, exist_ok=True)
    tmp = "%s.tmp.%d" % (path, os.getpid())
    with open(tmp, "w", encoding="utf-8", newline="\n") as fh:
        fh.write(text)
        fh.flush()
        os.fsync(fh.fileno())
    os.replace(tmp, path)


@contextlib.contextmanager
def _change_lock():
    if fcntl is None:
        yield
        return
    os.makedirs(os.path.dirname(LOCK_PATH), exist_ok=True)
    with open(LOCK_PATH, "w", encoding="utf-8") as fh:
        fcntl.flock(fh.fileno(), fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(fh.fileno(), fcntl.LOCK_UN)


def _target_path(target):
    if target == "breadth":
        if BREADTH_STRATEGY != _DEFAULT_BREADTH_STRATEGY:
            return BREADTH_STRATEGY
        return os.path.join(os.path.dirname(STRATEGY), "EmaBreakoutBreadth.py")
    return STRATEGY


def _param_path(name):
    spec = PARAM_SPECS[name]
    return _target_path(spec["target"])


def _coerce_param(name, value):
    spec = PARAM_SPECS[name]
    if isinstance(value, bool):
        raise ValueError("%s 不接受布尔值 %r" % (name, value))
    if spec["type"] is int:
        if isinstance(value, float):
            raise ValueError("%s 必须是整数（不能传浮点 %r）" % (name, value))
        if isinstance(value, str):
            raw = value.strip()
            if "." in raw or "e" in raw.lower():
                raise ValueError("%s 必须是整数（不能传浮点字面量 %r）" % (name, value))
            return int(raw)
        return int(value)
    v = float(value)
    if not math.isfinite(v):
        raise ValueError("%s 必须是有限浮点数（收到 %r）" % (name, value))
    return v


def _values_equal(a, b, typ):
    if a is None or b is None:
        return False
    if typ is int:
        return int(a) == int(b)
    return abs(float(a) - float(b)) <= 1e-12


def read_constants(path=None):
    """从策略文件读顶层/类内常量；path=None 时按 PARAM_SPECS 自动路由主策略与广度子类。"""
    out = {}
    if path is not None:
        text = open(path, encoding="utf-8").read()
        for name, spec in PARAM_SPECS.items():
            m = re.search(r"^\s*%s\s*=\s*([0-9.]+)\s*(?:#.*)?$" % re.escape(name), text, re.M)
            if m:
                raw = m.group(1)
                out[name] = float(raw) if spec["type"] is float else int(float(raw))
        return out

    file_cache = {}
    for name, spec in PARAM_SPECS.items():
        p = _param_path(name)
        if not os.path.isfile(p):
            continue
        if p not in file_cache:
            file_cache[p] = open(p, encoding="utf-8").read()
        m = re.search(r"^\s*%s\s*=\s*([0-9.]+)\s*(?:#.*)?$" % re.escape(name), file_cache[p], re.M)
        if m:
            raw = m.group(1)
            out[name] = float(raw) if spec["type"] is float else int(float(raw))
    return out


def check_bounds(changes, current=None, enforce_no_widen=False):
    """返回 (ok, problems)。逐项校验白名单、强类型、数值区间与可选只收不放方向。"""
    problems = []
    for name, value in (changes or {}).items():
        if name not in PARAM_SPECS:
            problems.append("%s 不在可改清单里" % name)
            continue
        spec = PARAM_SPECS[name]
        lo, hi = spec["bounds"]
        try:
            v = _coerce_param(name, value)
        except (TypeError, ValueError) as exc:
            problems.append(str(exc))
            continue
        if not (lo <= v <= hi):
            problems.append("%s=%s 越界，允许区间 [%s, %s]" % (name, value, lo, hi))
            continue
        if enforce_no_widen:
            if not isinstance(current, dict) or current.get(name) is None:
                problems.append("%s 缺少当前基线，拒绝跳过收紧方向校验" % name)
                continue
            cur_v = current[name]
            mode = spec["tighter"]
            if mode == "le" and float(v) > float(cur_v) + 1e-12:
                problems.append("%s=%s 放宽风险（当前 %s，仅允许 <=）" % (name, v, cur_v))
            elif mode == "ge" and float(v) < float(cur_v) - 1e-12:
                problems.append("%s=%s 放宽风险（当前 %s，仅允许 >=）" % (name, v, cur_v))
    return (not problems), problems


def backup_strategy(tag, path=STRATEGY):
    os.makedirs(ARCHIVE, exist_ok=True)
    stem = os.path.basename(path)[:-3]
    dest = os.path.join(ARCHIVE, "%s.%s.%s.py" % (stem, tag, int(time.time())))
    shutil.copy2(path, dest)
    return dest


def _find_unique_const_lineno(tree, name):
    """通过 AST 定位模块顶层或策略类体内唯一的常量赋值行号，防正则改错位置。"""
    hits = []
    for stmt in tree.body:
        if isinstance(stmt, ast.Assign):
            for tgt in stmt.targets:
                if _target_name(tgt) == name:
                    hits.append(stmt.lineno)
        elif isinstance(stmt, ast.ClassDef):
            for member in stmt.body:
                if isinstance(member, ast.Assign):
                    for tgt in member.targets:
                        if _target_name(tgt) == name:
                            hits.append(member.lineno)
    return hits


def write_constants(changes):
    """按参数所属目标文件写回常量（AST 精确定位唯一赋值行 + 原子写入 + 缺行抛 RuntimeError）。"""
    by_file = {}
    for name, value in changes.items():
        if name not in PARAM_SPECS:
            raise RuntimeError("未知常量 %s" % name)
        by_file.setdefault(_param_path(name), {})[name] = value

    for path, items in by_file.items():
        if not os.path.isfile(path):
            raise RuntimeError("目标策略文件不存在：%s" % path)
        text = open(path, encoding="utf-8").read()
        tree = ast.parse(text, filename=os.path.basename(path))
        lines = text.splitlines(keepends=True)
        for name, value in items.items():
            spec = PARAM_SPECS[name]
            v = _coerce_param(name, value)
            literal = str(int(v)) if spec["type"] is int else repr(float(v))
            hits = _find_unique_const_lineno(tree, name)
            if len(hits) != 1:
                raise RuntimeError("策略 %s 里 %s 的赋值行不唯一或缺失（hits=%d），拒绝盲改" % (path, name, len(hits)))
            idx = hits[0] - 1
            pattern = re.compile(r"^(\s*%s\s*=\s*)([0-9.]+)(\s*(?:#.*)?\r?\n?)$" % re.escape(name))
            m = pattern.match(lines[idx])
            if not m:
                raise RuntimeError("策略 %s 第 %d 行格式非标字面量赋值，拒绝改写 %s" % (path, hits[0], name))
            lines[idx] = m.group(1) + literal + m.group(3)
        _atomic_write_text(path, "".join(lines))


def compile_ok(path=STRATEGY):
    r = subprocess.run([sys.executable, "-m", "py_compile", path],
                       capture_output=True, text=True)
    return r.returncode == 0, (r.stderr or "").strip()


def update_freeze(note, extra=None):
    d = jsonio.load(FREEZE)
    if d is None:
        require(FREEZE, "冻结台账")
    _v = str(d.get("version", "v4.0"))
    try:
        d["version"] = "v4.%d" % (int(_v.rsplit(".", 1)[1]) + 1)
    except Exception:
        d["version"] = "v4.0"
    d["strategy_sha256"] = sha(STRATEGY)
    act = globals().get("ACTIVE_STRATEGY_FILE")
    if act:
        d["active_strategy"] = os.path.basename(act)[:-3]
        d["active_strategy_sha256"] = sha(act)
    elif d.get("active_strategy"):
        act_path = os.path.join(os.path.dirname(STRATEGY), d["active_strategy"] + ".py")
        if os.path.isfile(act_path):
            d["active_strategy_sha256"] = sha(act_path)
    mixins_path = os.path.join(os.path.dirname(STRATEGY), "strategy_mixins.py")
    if os.path.isfile(mixins_path):
        d["strategy_mixins_sha256"] = sha(mixins_path)
    d["config_sha256"] = sha(CONFIG)
    try:
        d["pairs"] = jsonio.load(CONFIG).get("exchange", {}).get("pair_whitelist", [])
    except Exception:
        pass
    d["frozen_at"] = now()
    entry = {"at": now(), "note": note}
    if extra:
        entry.update(extra)
    d.setdefault("changes", []).append(entry)
    jsonio.write_atomic(FREEZE, d, indent=2)
    os.chmod(FREEZE, 0o644)


def restart_and_wait(timeout=120):
    """重建容器（必须 up --force-recreate，不能用 restart），校验 compose 退出码。"""
    up = subprocess.run(["docker", "compose", "up", "-d", "--no-deps",
                         "--force-recreate", "freqtrade"], cwd=APP,
                        capture_output=True, text=True)
    if up.returncode != 0:
        err = (up.stderr or up.stdout or "").strip().splitlines()
        return False, "docker compose up 失败(rc=%d): %s" % (up.returncode, err[-1] if err else "")
    deadline = time.time() + timeout
    while time.time() < deadline:
        try:
            with urllib.request.urlopen(API + "/api/v1/ping", timeout=3) as resp:
                if resp.status == 200:
                    return True, "ping=200"
        except Exception:
            pass
        time.sleep(3)
    return False, "重启后 %ds 内 /ping 未恢复 200" % timeout


def _api_creds():
    """从 .env 读 REST 只读凭证。"""
    u = pw = ""
    try:
        for line in open(os.path.join(APP, ".env"), encoding="utf-8"):
            line = line.strip()
            if line.startswith("FREQTRADE__API_SERVER__USERNAME="):
                u = line.split("=", 1)[1].strip()
            elif line.startswith("FREQTRADE__API_SERVER__PASSWORD="):
                pw = line.split("=", 1)[1].strip()
    except OSError:
        pass
    return u, pw


def loaded_strategy_class(instance="freqtrade", tail=400):
    """确认实际加载的策略类：优先使用 urllib BasicAuth（不经命令行传口令），失败回退 logs。"""
    u, pw = _api_creds()
    if u:
        token = base64.b64encode(("%s:%s" % (u, pw)).encode("utf-8")).decode("ascii")
        req = urllib.request.Request(
            API + "/api/v1/show_config",
            headers={"Authorization": "Basic " + token},
        )
        try:
            with urllib.request.urlopen(req, timeout=5) as resp:
                data = json.loads(resp.read().decode("utf-8", "replace") or "{}")
                name = (data or {}).get("strategy")
                if name:
                    return name
        except Exception:
            pass
    r = subprocess.run(["docker", "compose", "logs", "--tail", str(tail), instance],
                       cwd=APP, capture_output=True, text=True)
    hits = re.findall(r"Strategy:?\*?\s*`?([A-Za-z_][A-Za-z0-9_]*)`?", r.stdout + r.stderr)
    hits = [h for h in hits if h not in ("using", "Off", "entry", "exit")]
    return hits[-1] if hits else None


def audit(record):
    record["at"] = now()
    jsonio.append_jsonl(AUDIT, record)


def cmd_status(_):
    consts = read_constants()
    d = jsonio.load(FREEZE)
    if d is None:
        require(FREEZE, "冻结台账")
    print("冻结版本 : %s（改动记录 %d 条）" % (d.get("version"), len(d.get("changes", []))))
    print("策略哈希 : %s  %s" % (d.get("strategy_sha256", "")[:16],
                               "一致" if d.get("strategy_sha256") == sha(STRATEGY) else "漂移!"))
    print("配置哈希 : %s  %s" % (d.get("config_sha256", "")[:16],
                               "一致" if d.get("config_sha256") == sha(CONFIG) else "漂移!"))
    print("常量：")
    for name, spec in PARAM_SPECS.items():
        lo, hi = spec["bounds"]
        print("  %-22s %-8s  区间 [%s, %s] (%s, %s)" % (
            name, consts.get(name, "缺"), lo, hi, spec["type"].__name__, spec["tighter"]))
    return 0


def cmd_param(args):
    changes = {}
    for item in args.assign:
        if "=" not in item:
            raise SystemExit("参数格式应为 NAME=VALUE，收到 %r" % item)
        k, v = item.split("=", 1)
        changes[k.strip()] = v.strip()

    tighten = bool(getattr(args, "tighten_only", False))
    current = read_constants()
    ok, problems = check_bounds(changes, current=current, enforce_no_widen=tighten)
    if not ok:
        print("拒绝：" + "；".join(problems))
        audit({"action": "param", "result": "rejected", "changes": changes,
               "problems": problems})
        return 2

    normalized = {k: _coerce_param(k, v) for k, v in changes.items()}
    diff = {
        k: (current.get(k), nv)
        for k, nv in normalized.items()
        if not _values_equal(current.get(k), nv, PARAM_SPECS[k]["type"])
    }
    if not diff:
        print("无实际变化（取值与现在相同），不重启。")
        return 0
    print("将改动：" + "，".join("%s: %s → %s" % (k, a, b) for k, (a, b) in diff.items()))
    if args.dry_run:
        print("--dry-run：未写盘。")
        return 0

    with _change_lock():
        # 持锁后再读最新基线复检方向与差异，杜绝并发竞态绕过收紧约束
        current = read_constants()
        ok_locked, problems_locked = check_bounds(changes, current=current, enforce_no_widen=tighten)
        if not ok_locked:
            print("拒绝（加锁复检）：" + "；".join(problems_locked))
            audit({"action": "param", "result": "rejected", "changes": changes,
                   "problems": problems_locked})
            return 2
        diff = {
            k: (current.get(k), nv)
            for k, nv in normalized.items()
            if not _values_equal(current.get(k), nv, PARAM_SPECS[k]["type"])
        }
        if not diff:
            print("加锁后确认无实际变化，不重启。")
            return 0
        target_files = sorted({_param_path(k) for k in diff if os.path.isfile(_param_path(k))})
        backups = {p: backup_strategy("pre-param", p) for p in target_files}
        try:
            write_constants({k: v for k, (_, v) in diff.items()})
            for p in target_files:
                good, err = compile_ok(p)
                if not good:
                    raise RuntimeError("编译失败(%s)：%s" % (os.path.basename(p), err.splitlines()[-1] if err else ""))
            alive, why = restart_and_wait()
            if not alive:
                raise RuntimeError(why)
            got = read_constants()
            bad = [
                k for k, (_, v) in diff.items()
                if not _values_equal(got.get(k), v, PARAM_SPECS[k]["type"])
            ]
            if bad:
                raise RuntimeError("回读不一致：%s" % ",".join(bad))
            update_freeze("param change", {"changes": {k: [a, b] for k, (a, b) in diff.items()}})
        except Exception as exc:  # noqa: BLE001
            for p, bak_p in backups.items():
                shutil.copy2(bak_p, p)
            rb_alive, rb_why = restart_and_wait()
            print("失败并已回滚：%s（回滚重启=%s）" % (exc, rb_alive))
            audit({"action": "param", "result": "rollback", "changes": changes,
                   "error": str(exc), "rollback_restart": rb_alive,
                   "rollback_why": rb_why, "backups": backups})
            return 3

    print("完成：%s  →  已重启并验活" % "，".join(k for k in diff))
    audit({"action": "param", "result": "applied",
           "changes": {k: [a, b] for k, (a, b) in diff.items()}, "backups": backups})
    return 0


def _is_super_method_call(node, method):
    """判定表达式是否为 super().<method>(...) 调用。"""
    if not isinstance(node, ast.Call):
        return False
    fn = node.func
    if not (isinstance(fn, ast.Attribute) and fn.attr == method):
        return False
    recv = fn.value
    return (
        isinstance(recv, ast.Call)
        and isinstance(recv.func, ast.Name)
        and recv.func.id == "super"
        and not recv.args
        and not recv.keywords
    )


def _restrictive_only_ast(fn_node, method):
    """AST 判定：method 的覆盖必须「只做附加拒绝」——无 return True，无嵌套 def 逃逸。"""
    has_super_call = False
    for node in ast.walk(fn_node):
        if node is not fn_node and isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            return False, "%s() 内禁止嵌套定义函数或类" % method
        if _is_super_method_call(node, method):
            has_super_call = True
        if isinstance(node, ast.Return):
            val = node.value
            if isinstance(val, ast.Constant) and val.value is False:
                continue
            if _is_super_method_call(val, method):
                continue
            return False, "%s() 每条 return 只能是 return False 或 return super().%s(...)" % (method, method)
    if not has_super_call:
        return False, "%s() 必须调用 super().%s() 放行" % (method, method)
    return True, ""


def _target_name(target):
    if isinstance(target, ast.Name):
        return target.id
    return None


def _is_safe_module_expr(node):
    """模块顶层只允许字面量、logging.getLogger(...) 或 os.environ.get(...)。"""
    if isinstance(node, ast.Expr) and isinstance(node.value, ast.Constant):
        return True
    if not isinstance(node, (ast.Assign, ast.AnnAssign)):
        return False
    val = node.value
    if val is None or isinstance(val, (ast.Constant, ast.Name, ast.List, ast.Tuple)):
        return True
    if isinstance(val, ast.Call) and isinstance(val.func, ast.Attribute):
        owner = val.func.value
        if isinstance(owner, ast.Name) and owner.id == "logging" and val.func.attr == "getLogger":
            return True
    return False


def _validate_candidate_bytes(path):
    """读取并 AST 静态校验薄子类：复用 strategy_gate 安全基线，返回 (name, problems, src_text)。"""
    problems = []
    if not os.path.isfile(path) or os.path.islink(path):
        return None, ["文件不存在或为符号链接"], None
    raw = open(path, "rb").read()
    if len(raw) > strategy_gate.MAX_BYTES:
        return None, ["文件过大 %d > %d 字节" % (len(raw), strategy_gate.MAX_BYTES)], None
    if b"\r\n" in raw:
        return None, ["含 CRLF 换行（须 LF）"], None
    try:
        src = raw.decode("utf-8")
    except UnicodeDecodeError:
        return None, ["不是合法 UTF-8"], None
    try:
        tree = ast.parse(src, filename=os.path.basename(path))
    except SyntaxError as exc:
        return None, ["语法错误：%s" % exc], None

    extra_allowed_mods = {"EmaBreakout", "strategy_mixins"}
    banned_calls = set(strategy_gate.BANNED_CALLS) | {"setattr", "delattr", "__import__", "type"}
    forbidden_defs = set(FORBIDDEN_DEF)
    forbidden_consts = set(FORBIDDEN_CONST)
    has_exact_base_import = False
    candidate_classes = []

    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                root = alias.name.split(".")[0]
                if root == "EmaBreakout":
                    problems.append("禁止直接 import EmaBreakout（请用 from EmaBreakout import EmaBreakout）")
                elif root in strategy_gate.BANNED_IMPORTS:
                    problems.append("禁止 import %s" % root)
                elif root not in strategy_gate.ALLOWED_IMPORTS and root not in extra_allowed_mods and not root.startswith("freqtrade"):
                    problems.append("不在白名单的 import：%s" % root)
        elif isinstance(node, ast.ImportFrom):
            if node.level:
                problems.append("禁止相对 import")
                continue
            mod = (node.module or "").split(".")[0]
            if node.module == "EmaBreakout":
                imported = [(a.name, a.asname) for a in node.names]
                if imported == [("EmaBreakout", None)]:
                    has_exact_base_import = True
                else:
                    problems.append("from EmaBreakout 只允许精确导入无别名 EmaBreakout")
            elif mod in strategy_gate.BANNED_IMPORTS:
                problems.append("禁止 import %s" % mod)
            elif mod not in strategy_gate.ALLOWED_IMPORTS and mod not in extra_allowed_mods and not mod.startswith("freqtrade"):
                problems.append("不在白名单的 import：%s" % mod)
        elif isinstance(node, ast.Call):
            fn = node.func
            if isinstance(fn, ast.Name) and fn.id in banned_calls:
                problems.append("禁止调用 %s()" % fn.id)
            if isinstance(fn, ast.Attribute) and fn.attr in banned_calls:
                problems.append("禁止调用 .%s()" % fn.attr)
        elif isinstance(node, ast.Attribute):
            a = node.attr
            if a.startswith("__") and a.endswith("__") and a not in strategy_gate.DUNDER_OK:
                problems.append("禁止访问 dunder 属性 %s" % a)
            if isinstance(node.ctx, (ast.Store, ast.Del)) and (a in forbidden_consts or a in forbidden_defs):
                problems.append("禁止动态覆写风控属性 %s" % a)
        elif isinstance(node, ast.Subscript) and isinstance(node.ctx, (ast.Store, ast.Del)):
            problems.append("禁止下标写/删容器字典以防元编程篡改")

    for stmt in tree.body:
        if isinstance(stmt, (ast.Import, ast.ImportFrom)):
            continue
        elif isinstance(stmt, ast.ClassDef):
            if len(stmt.bases) == 1 and isinstance(stmt.bases[0], ast.Name) and stmt.bases[0].id == "EmaBreakout":
                candidate_classes.append(stmt)
            else:
                problems.append("只允许定义直接单继承 EmaBreakout 的策略类：%s" % stmt.name)
        elif isinstance(stmt, (ast.Assign, ast.AnnAssign, ast.Expr)):
            if not _is_safe_module_expr(stmt):
                problems.append("模块顶层只允许导入、安全常量或 logger 定义（禁止副作用调用）")
            if isinstance(stmt, ast.Assign):
                for tgt in stmt.targets:
                    tn = _target_name(tgt)
                    if tn in forbidden_consts:
                        problems.append("不许在模块顶层覆盖风控常量 %s" % tn)
            elif isinstance(stmt, ast.AnnAssign):
                tn = _target_name(stmt.target)
                if tn in forbidden_consts:
                    problems.append("不许在模块顶层覆盖风控常量 %s" % tn)
        else:
            problems.append("模块顶层禁止 %s 语句（防导入期副作用）" % type(stmt).__name__)

    if not candidate_classes:
        return None, ["必须是 class X(EmaBreakout) 形式的单继承薄子类"] + problems, None
    if len(candidate_classes) > 1:
        problems.append("只能定义一个继承 EmaBreakout 的策略类")

    cls_node = candidate_classes[0]
    name = cls_node.name
    if cls_node.decorator_list or cls_node.keywords:
        problems.append("策略类禁止使用类装饰器或 metaclass 关键字参数")
    if os.path.basename(path)[:-3] != name:
        problems.append("文件名 %s 与类名 %s 不一致" % (os.path.basename(path), name))
    if not has_exact_base_import:
        problems.append("缺少 from EmaBreakout import EmaBreakout")

    for member in cls_node.body:
        if isinstance(member, (ast.FunctionDef, ast.AsyncFunctionDef)):
            if member.decorator_list:
                problems.append("策略方法 %s() 禁止使用装饰器" % member.name)
            if member.name == "confirm_trade_entry":
                ok_r, why = _restrictive_only_ast(member, "confirm_trade_entry")
                if not ok_r:
                    problems.append(why)
            elif member.name in forbidden_defs:
                problems.append("不许重定义治理方法 %s()" % member.name)
        elif isinstance(member, ast.Assign):
            for tgt in member.targets:
                tn = _target_name(tgt)
                if tn in forbidden_consts:
                    problems.append("不许覆盖风控常量 %s" % tn)
        elif isinstance(member, ast.AnnAssign):
            tn = _target_name(member.target)
            if tn in forbidden_consts:
                problems.append("不许覆盖风控常量 %s" % tn)

    return name, problems, src


def validate_candidate(path):
    """薄子类 + 不重定义治理 + 不覆盖风控。返回 (class_name, problems)。"""
    name, problems, _ = _validate_candidate_bytes(path)
    return name, problems


def cmd_strategy(args):
    src = args.path
    name, problems, verified_src = _validate_candidate_bytes(src)
    if problems or verified_src is None:
        print("拒绝：" + "；".join(problems))
        audit({"action": "strategy", "result": "rejected", "file": src,
               "problems": problems})
        return 2
    print("候选 %s 通过合规校验（薄子类、未重定义治理、未覆盖风控）" % name)
    if args.dry_run:
        print("--dry-run：未安装。")
        return 0

    with _change_lock():
        dest = os.path.join(os.path.dirname(STRATEGY), name + ".py")
        bak = backup_strategy("pre-strategy", STRATEGY)
        dest_existed = os.path.isfile(dest)
        dest_bak = backup_strategy("pre-target", dest) if (dest_existed and os.path.abspath(dest) != os.path.abspath(STRATEGY)) else None
        compose = os.path.join(APP, "docker-compose.yml")
        compose_bak = compose + ".bak"
        shutil.copy2(compose, compose_bak)
        try:
            # 直接写入已验证过的文本字节，消除 validate 与 install 之间的 TOCTOU 窗口
            _atomic_write_text(dest, verified_src)
            good, err = compile_ok(dest)
            if not good:
                raise RuntimeError("编译失败：" + (err.splitlines()[-1] if err else ""))
            text = open(compose, encoding="utf-8").read()
            text2 = re.sub(r"--strategy\s+\S+", "--strategy " + name, text, count=1)
            if ("--strategy " + name) not in text2:
                raise RuntimeError("compose 里没能替换 --strategy（目标 %s）" % name)
            _atomic_write_text(compose, text2)
            alive, why = restart_and_wait()
            if not alive:
                raise RuntimeError(why)
            loaded = loaded_strategy_class()
            if loaded != name:
                raise RuntimeError("实际加载的是 %r，不是 %r" % (loaded, name))
            globals()["ACTIVE_STRATEGY_FILE"] = dest
            update_freeze("strategy swap -> " + name, {"strategy": name, "previous": bak})
            globals().pop("ACTIVE_STRATEGY_FILE", None)
        except Exception as exc:  # noqa: BLE001
            shutil.copy2(bak, STRATEGY)
            if dest_existed and dest_bak and os.path.isfile(dest_bak):
                shutil.copy2(dest_bak, dest)
            elif not dest_existed and os.path.isfile(dest):
                os.unlink(dest)
            shutil.copy2(compose_bak, compose)
            rb_alive, rb_why = restart_and_wait()
            print("失败并已回滚：%s（回滚重启=%s）" % (exc, rb_alive))
            audit({"action": "strategy", "result": "rollback", "file": src,
                   "error": str(exc), "rollback_restart": rb_alive, "rollback_why": rb_why})
            return 3

    print("完成：已切到 %s，重启后日志确认加载类名为 %s" % (name, name))
    audit({"action": "strategy", "result": "applied", "file": src, "class": name})
    return 0


def main():
    ap = argparse.ArgumentParser(description="唯一的改动通道")
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("status").set_defaults(fn=cmd_status)
    p = sub.add_parser("param")
    p.add_argument("assign", nargs="+", help="NAME=VALUE ...")
    p.add_argument("--dry-run", action="store_true")
    p.add_argument("--tighten-only", action="store_true", help="只允许朝更保守方向改参")
    p.set_defaults(fn=cmd_param)
    s = sub.add_parser("strategy")
    s.add_argument("path")
    s.add_argument("--dry-run", action="store_true")
    s.set_defaults(fn=cmd_strategy)
    a = ap.parse_args()
    return a.fn(a)


if __name__ == "__main__":
    sys.exit(main())
