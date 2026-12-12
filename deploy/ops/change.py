#!/usr/bin/env python3
"""change.py —— 唯一的改动通道（v4.0 精简版，替代 mandate/ticket/paramapply/strategyapply 四层）。

为什么要合并：那四层的前提是"外部 AI 会自主提交变更"，而现实中变更提议与人审
在同一处对话里。为一个不存在的外部提交者建信封+单据+编排器，只是把"你点头"这句
话写成 1200 行代码。真正值钱的只有三件事，都保留在这里：

  1. **区间**：某个常量不许被改成离谱的值（笔误、模型幻觉、复制粘贴）
  2. **可回滚**：改完编译/重启失败，自动恢复原文件并重启回来
  3. **留痕**：谁在什么时候把什么改成了什么

用法：
    python3 ops/change.py status                    看当前值与冻结
    python3 ops/change.py param STOPLOSS_PCT=0.04   改常量（自动备份/编译/重启/验活/回滚）
    python3 ops/change.py param K=1 J=2 --dry-run   只校验并显示差异，不动手
    python3 ops/change.py strategy path/to/Var.py   换策略（必须是薄子类，禁改风控）
    python3 ops/change.py --help

2026-11-24（P1 收敛）：路径常量、JSON 读写、时间戳收敛到 ops/lib（common / jsonio）。
REST 探测仍保留自带的 curl 实现：restart_and_wait() 要的是 HTTP 状态码（curl -w），
loaded_strategy_class() 要 .env 里的 USERNAME 而不是默认 ftdry，失败时还要回落到
docker compose logs 兜底——lib.ftapi.Client 只覆盖「登录+JSON GET」这一种形态。
"""
import argparse
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from lib import jsonio  # noqa: E402
from lib.common import APP, CONFIG_PATH, REPORTS, require  # noqa: E402

STRATEGY = os.path.join(APP, "user_data/strategies/EmaBreakout.py")
FREEZE = os.path.join(APP, "freeze.json")
CONFIG = CONFIG_PATH
AUDIT = os.path.join(REPORTS, "changes.jsonl")
ARCHIVE = os.path.join(APP, "user_data/strategies/_archive")
API = "http://127.0.0.1:8899"

# 常量 -> (下限, 上限)。只允许改这些；表外一律拒绝。
# 上下限来自任务书 §7.2 的风险口径，改上下限本身是"放宽授权"，必须人工改代码。
BOUNDS = {
    "MAX_STAKE_USDT":       (1.0, 4.0),
    "MAX_RISK_USDT":        (0.05, 0.14),
    "STOPLOSS_PCT":         (0.015, 0.05),
    "MIN_SIGNAL_BREADTH":   (1, 8),
    "MAX_DAILY_ENTRIES":    (1, 4),
    "MONTHLY_LOSS_HALT":    (1.0, 3.5),
    "PEAK_DD_HALT_FLOOR":   (2.0, 6.0),
    "PEAK_DD_HALT_RATIO":   (0.10, 0.25),
    "FEE_RT":               (0.0, 0.01),
    "MAX_ENTRY_DEVIATION":  (0.0, 0.01),
    "MAX_STALE_HOURS":      (1.0, 24.0),
    "MAX_CANDLE_MOVE":      (0.05, 0.5),
    # PREREG-VOL 定仓参数（2026-11-08 启用）。
    # 注意 VOL_SCALE_MAX 刻意不在表里：固定 1.0，"只缩不放"是预注册判决的一部分，不许改。
    "VOL_TARGET":           (0.005, 0.030),
    "VOL_SCALE_MIN":        (0.3, 0.8),
    "VOL_LOOKBACK":         (10, 100),
    # startup_candle_count：指标热身 K 线数。2026-11-14 recursive-analysis 实测
    # ema60 在 60 根热身下残差 +0.868%（199→-0.001%），用户批准 60→399。
    # 上限=OKX 4h 单次 300 根 × 5 = 1499。
    "startup_candle_count": (199, 1499),
}

# 候选策略里绝对不许出现的东西：风控与治理必须靠继承，不许重写。
FORBIDDEN_DEF = ["_brake_decision", "_risk_state", "_try_reset", "_equity_view",
                 "custom_stake_amount", "custom_exit", "bot_loop_start", "_log"]
# confirm_trade_entry 允许「只做附加拒绝」的覆盖（PREREG-CONC 闸门）：
# 必须经 super() 放行、不得新增任何 return True，见 _restrictive_only()。
FORBIDDEN_CONST = ["stoploss", "MAX_STAKE_USDT", "MAX_RISK_USDT", "MAX_DAILY_ENTRIES",
                   "MONTHLY_LOSS_HALT", "PEAK_DD_HALT_FLOOR", "PEAK_DD_HALT_RATIO",
                   "STOPLOSS_PCT", "max_open_trades"]


def now():
    return jsonio.now_iso()


def sha(path):
    with open(path, "rb") as fh:
        return hashlib.sha256(fh.read()).hexdigest()


def read_constants(path=STRATEGY):
    """从策略文件里读顶层常量（只认 `NAME = 字面量` 形式，不执行代码）。"""
    text = open(path, encoding="utf-8").read()
    out = {}
    for name in BOUNDS:
        m = re.search(r"^\s*%s\s*=\s*([0-9.]+)\s*(?:#.*)?$" % re.escape(name), text, re.M)
        if m:
            raw = m.group(1)
            out[name] = float(raw) if "." in raw else int(raw)
    return out


def check_bounds(changes):
    """返回 (ok, problems)。逐项比区间，越界即拒。"""
    problems = []
    for name, value in changes.items():
        if name not in BOUNDS:
            problems.append("%s 不在可改清单里" % name)
            continue
        lo, hi = BOUNDS[name]
        try:
            v = float(value)
        except (TypeError, ValueError):
            problems.append("%s=%r 不是数字" % (name, value))
            continue
        if not (lo <= v <= hi):
            problems.append("%s=%s 越界，允许区间 [%s, %s]" % (name, value, lo, hi))
    return (not problems), problems


def backup_strategy(tag):
    os.makedirs(ARCHIVE, exist_ok=True)
    dest = os.path.join(ARCHIVE, "EmaBreakout.%s.%s.py" % (tag, int(time.time())))
    shutil.copy2(STRATEGY, dest)
    return dest


def write_constants(changes):
    """把常量写回策略文件。保留原格式（整数不写小数点）。"""
    text = open(STRATEGY, encoding="utf-8").read()
    for name, value in changes.items():
        v = float(value)
        literal = str(int(v)) if v == int(v) and "." not in str(value) else repr(v)
        pattern = re.compile(r"^(\s*%s\s*=\s*)([0-9.]+)(\s*(?:#.*)?)$" % re.escape(name), re.M)
        if not pattern.search(text):
            raise SystemExit("策略里找不到 %s 的赋值行，拒绝盲改" % name)
        text = pattern.sub(lambda m: m.group(1) + literal + m.group(3), text, count=1)
    open(STRATEGY, "w", encoding="utf-8").write(text)


def compile_ok(path=STRATEGY):
    r = subprocess.run([sys.executable, "-m", "py_compile", path],
                       capture_output=True, text=True)
    return r.returncode == 0, (r.stderr or "").strip()


def update_freeze(note, extra=None):
    d = jsonio.load(FREEZE)
    if d is None:
        require(FREEZE, "冻结台账")   # 不存在时抛 FileNotFoundError（与原 json.load(open()) 同类）
    # 版本号自动 +1（v4.3 → v4.4 …）。旧写法硬编码 v4.0 会把版本回退。
    _v = str(d.get("version", "v4.0"))
    try:
        d["version"] = "v4.%d" % (int(_v.rsplit(".", 1)[1]) + 1)
    except Exception:
        d["version"] = "v4.0"
    # strategy_sha256 始终指向**基类信号源**（EmaBreakout.py）——台账/漂移检测都核对它；
    # 薄子类（如 EmaBreakoutBreadth）挂在 active_strategy 上单独记账，避免换壳被误判成信号变了。
    d["strategy_sha256"] = sha(STRATEGY)
    act = globals().get("ACTIVE_STRATEGY_FILE")
    if act:
        d["active_strategy"] = os.path.basename(act)[:-3]
        d["active_strategy_sha256"] = sha(act)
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
    """重建容器（必须 up --force-recreate，不能用 restart）。

    `docker compose restart` 只是重启既有容器，**不会采用 compose 文件里新的 command**，
    所以改过 --strategy 后 restart 仍然跑旧策略（2026-11-18 首次实弹换策略时暴露）。
    """
    subprocess.run(["docker", "compose", "up", "-d", "--no-deps",
                    "--force-recreate", "freqtrade"], cwd=APP,
                   capture_output=True, text=True)
    deadline = time.time() + timeout
    while time.time() < deadline:
        r = subprocess.run(["curl", "-s", "-o", "/dev/null", "-w", "%{http_code}",
                            API + "/api/v1/ping"], capture_output=True, text=True)
        if r.stdout.strip() == "200":
            return True, "ping=200"
        time.sleep(3)
    return False, "重启后 %ds 内 /ping 未恢复 200" % timeout


def _api_creds():
    """从 .env 读 REST 只读凭证（change.py 以 root 运行，文件可读）。"""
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
    """确认「实际加载的策略类」。

    以 REST /show_config 的 strategy 字段为准（权威）；日志匹配只作兜底——
    启动消息里的真实格式是 *Strategy:* `Name`，早期正则漏了星号导致永远返回 None
    （2026-11-18 首次实弹换策略时暴露）。
    """
    u, pw = _api_creds()
    if u:
        r = subprocess.run(["curl", "-s", "-u", "%s:%s" % (u, pw),
                            API + "/api/v1/show_config"], capture_output=True, text=True)
        try:
            name = (json.loads(r.stdout or "{}") or {}).get("strategy")
            if name:
                return name
        except ValueError:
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
    for name in BOUNDS:
        lo, hi = BOUNDS[name]
        print("  %-22s %-8s  区间 [%s, %s]" % (name, consts.get(name, "缺"), lo, hi))
    return 0


def cmd_param(args):
    changes = {}
    for item in args.assign:
        if "=" not in item:
            raise SystemExit("参数格式应为 NAME=VALUE，收到 %r" % item)
        k, v = item.split("=", 1)
        changes[k.strip()] = v.strip()
    ok, problems = check_bounds(changes)
    if not ok:
        print("拒绝：" + "；".join(problems))
        audit({"action": "param", "result": "rejected", "changes": changes,
               "problems": problems})
        return 2

    current = read_constants()
    diff = {k: (current.get(k), v) for k, v in changes.items() if str(current.get(k)) != str(v)}
    if not diff:
        print("无实际变化（取值与现在相同），不重启。")
        return 0
    print("将改动：" + "，".join("%s: %s → %s" % (k, a, b) for k, (a, b) in diff.items()))
    if args.dry_run:
        print("--dry-run：未写盘。")
        return 0

    bak = backup_strategy("pre-param")
    try:
        write_constants({k: v for k, (_, v) in diff.items()})
        good, err = compile_ok()
        if not good:
            raise RuntimeError("编译失败：" + err.splitlines()[-1] if err else "编译失败")
        update_freeze("param change", {"changes": {k: [a, b] for k, (a, b) in diff.items()}})
        alive, why = restart_and_wait()
        if not alive:
            raise RuntimeError(why)
        got = read_constants()
        bad = [k for k, (_, v) in diff.items() if str(got.get(k)) != str(v)]
        if bad:
            raise RuntimeError("回读不一致：%s" % ",".join(bad))
    except Exception as exc:  # noqa: BLE001
        shutil.copy2(bak, STRATEGY)
        update_freeze("param change rolled back")
        restart_and_wait()
        print("失败并已回滚：%s" % exc)
        audit({"action": "param", "result": "rollback", "changes": changes,
               "error": str(exc), "backup": bak})
        return 3

    print("完成：%s  →  已重启并验活" % "，".join(k for k in diff))
    audit({"action": "param", "result": "applied",
           "changes": {k: [a, b] for k, (a, b) in diff.items()}, "backup": bak})
    return 0


def _restrictive_only(src, method):
    """静态判定：method 的覆盖是否是「只做附加拒绝」。

    规则（保守，宁可误拒）：
      1. 方法体内必须调用 super().<method>(；
      2. 方法体内不得出现 return True（只能 return False 或 return super()... 的结果）。
    """
    m = re.search(r"^\s+def\s+%s\s*\(" % re.escape(method), src, re.M)
    if not m:
        return False, "%s() 未定义" % method
    rest = src[m.end():]
    nxt = re.search(r"^\s{4}def\s+", rest, re.M)
    body = rest[:nxt.start()] if nxt else rest
    if ("super().%s(" % method) not in body:
        return False, "%s() 必须通过 super().%s() 放行（禁止自行判定允许）" % (method, method)
    if re.search(r"return\s+True\b", body):
        return False, "%s() 不得含 return True（会绕过基类风控）" % method
    return True, ""


def validate_candidate(path):
    """薄子类 + 不重定义治理 + 不覆盖风控。返回 (class_name, problems)。"""
    problems = []
    if not os.path.isfile(path):
        return None, ["文件不存在"]
    src = open(path, encoding="utf-8").read()
    m = re.search(r"^class\s+([A-Za-z_][A-Za-z0-9_]*)\s*\(\s*EmaBreakout\s*\)\s*:",
                  src, re.M)
    if not m:
        return None, ["必须是 class X(EmaBreakout) 形式的薄子类"]
    name = m.group(1)
    if os.path.basename(path)[:-3] != name:
        problems.append("文件名 %s 与类名 %s 不一致" % (os.path.basename(path), name))
    if "from EmaBreakout import EmaBreakout" not in src:
        problems.append("缺少 from EmaBreakout import EmaBreakout")
    for d in FORBIDDEN_DEF:
        if not re.search(r"^\s+def\s+%s\s*\(" % re.escape(d), src, re.M):
            continue
        if d == "confirm_trade_entry":
            ok_r, why = _restrictive_only(src, d)
            if not ok_r:
                problems.append(why)
        else:
            problems.append("不许重定义治理方法 %s()" % d)
    if re.search(r"^\s+def\s+confirm_trade_entry\s*\(", src, re.M):
        ok_r, why = _restrictive_only(src, "confirm_trade_entry")
        if not ok_r and why not in problems:
            problems.append(why)
    for c in FORBIDDEN_CONST:
        if re.search(r"^\s+%s\s*=" % re.escape(c), src, re.M) or \
           re.search(r"^%s\s*=" % re.escape(c), src, re.M):
            problems.append("不许覆盖风控常量 %s" % c)
    return name, problems


def cmd_strategy(args):
    src = args.path
    name, problems = validate_candidate(src)
    if problems:
        print("拒绝：" + "；".join(problems))
        audit({"action": "strategy", "result": "rejected", "file": src,
               "problems": problems})
        return 2
    print("候选 %s 通过合规校验（薄子类、未重定义治理、未覆盖风控）" % name)
    if args.dry_run:
        print("--dry-run：未安装。")
        return 0

    dest = os.path.join(os.path.dirname(STRATEGY), name + ".py")
    bak = backup_strategy("pre-strategy")
    compose = os.path.join(APP, "docker-compose.yml")
    compose_bak = compose + ".bak"
    shutil.copy2(compose, compose_bak)
    try:
        shutil.copy2(src, dest)
        good, err = compile_ok(dest)
        if not good:
            raise RuntimeError("编译失败：" + (err.splitlines()[-1] if err else ""))
        text = open(compose, encoding="utf-8").read()
        text2 = re.sub(r"--strategy\s+\S+", "--strategy " + name, text, count=1)
        # 已是同名策略（原地更新同一薄子类）时 text2 == text 是**正确**结果，不应报错；
        # 只有「目标名字没出现在命令行里」才算失败。
        if ("--strategy " + name) not in text2:
            raise RuntimeError("compose 里没能替换 --strategy（目标 %s）" % name)
        if "--strategy" not in text:
            text2 = text.replace("- trade", "- trade\n      --strategy " + name, 1)
        open(compose, "w", encoding="utf-8").write(text2)
        alive, why = restart_and_wait()
        if not alive:
            raise RuntimeError(why)
        loaded = loaded_strategy_class()
        if loaded != name:
            raise RuntimeError("实际加载的是 %r，不是 %r" % (loaded, name))
        # 旧策略留在原地但不再被引用；冻结记录「激活的薄子类」与基类信号源两个哈希
        globals()["ACTIVE_STRATEGY_FILE"] = dest
        update_freeze("strategy swap -> " + name, {"strategy": name, "previous": bak})
        globals().pop("ACTIVE_STRATEGY_FILE", None)
    except Exception as exc:  # noqa: BLE001
        shutil.copy2(bak, STRATEGY)
        shutil.copy2(compose_bak, compose)
        restart_and_wait()
        print("失败并已回滚：%s" % exc)
        audit({"action": "strategy", "result": "rollback", "file": src, "error": str(exc)})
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
    p.set_defaults(fn=cmd_param)
    s = sub.add_parser("strategy")
    s.add_argument("path")
    s.add_argument("--dry-run", action="store_true")
    s.set_defaults(fn=cmd_strategy)
    a = ap.parse_args()
    return a.fn(a)


if __name__ == "__main__":
    sys.exit(main())
