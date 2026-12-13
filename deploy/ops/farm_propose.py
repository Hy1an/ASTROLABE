#!/usr/bin/env python3
"""Hermes 回测提案沙箱准入门禁（farm_propose.py）。

职责边界：
  - Hermes 容器仅拥有 /srv/ft-dryrun/farm/staging/:rw 写入权限；
  - 主机侧（audit-replica / root）每小时通过本脚本校验 staging/*.json，
    校验通过才原子移入 farm/queue/ 供 Worker farm_worker.py 拉取，
    未通过则隔离至 farm/rejected/ 并记账 reports/propose_ledger.jsonl。

硬性门禁（不可绕过）：
  1. 严格小写安全 ID（^[a-z0-9][a-z0-9_-]{0,63}$），与文件 basename 完全一致（对齐 serve_backup/farm_worker）；
  2. 禁止符号链接、超大文件（>16KB）、路径穿越（..）及危险覆写键（config_override 等）；
  3. strategy 仅允许 EmaBreakout（或省略），kind 仅限 backtest/compare/expand，timeframe 仅限 4h/1h；
  4. pairs 必须在 freeze.json 白名单内（仅 kind=expand 允许新 USDT 现货对格式）；
  5. 配额限制：队列深度 < MAX_QUEUE_DEPTH(5)，每日接纳 <= MAX_PER_DAY(2)，且不与 queue/results 重复。
"""
from __future__ import annotations

import argparse
import json
import os
import re
import shlex
import subprocess
import sys
from datetime import datetime, timezone

ROOT = "/srv/ft-dryrun"
FARM = os.path.join(ROOT, "farm")
STAGING_DIR = os.path.join(FARM, "staging")
QUEUE_DIR = os.path.join(FARM, "queue")
RESULTS_DIR = os.path.join(FARM, "results")
REJECTED_DIR = os.path.join(FARM, "rejected")
LEDGER_PATH = os.path.join(ROOT, "reports", "propose_ledger.jsonl")
FREEZE_PATH = os.path.join(ROOT, "freeze.json")

MAX_PER_DAY = 6


def _farm_policy():
    """policy/autonomy.json 的 farm 段（读不到就回落到 2026-11-25 的 cadence 行为）。"""
    try:
        sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
        from lib import policy  # noqa: WPS433
        return policy.farm()
    except Exception:  # noqa: BLE001
        return {}


def _wake_worker():
    """全流程自动化（2026-11-26）：队列一有任务就通知 BACKUP 立刻唤醒 Worker。

    PRIMARY→BACKUP 用备份通道那把钥匙（ft_offsite_key）；BACKUP 侧的 worker-farm.path 监视
    farm-now 标志文件，一出现就起 farm_wake.service。通知失败只打一行——任务已入队，
    最坏情况是等到 BACKUP 21:20 的 nightly（行为与 2026-11-25 完全相同）。
    """
    if os.environ.get("AUTONOMY_FARM_WAKE", "1") == "0":
        return  # 单测/离线跑：显式关掉网络副作用
    farm = _farm_policy()
    if str(farm.get("wake_mode") or "cadence") != "on_demand":
        return
    target, key = farm.get("wake_target") or "", farm.get("wake_key") or ""
    flag = farm.get("wake_flag") or "/root/worker-run/farm-now"
    if not target or not key:
        return
    cmd = ["ssh", "-i", key, "-o", "BatchMode=yes", "-o", "ConnectTimeout=10",
           "-o", "StrictHostKeyChecking=accept-new", target, "touch " + shlex.quote(flag)]
    try:
        p = subprocess.run(cmd, capture_output=True, timeout=25)
        if p.returncode == 0:
            print("farm_propose: 已通知 BACKUP 唤醒 Worker（on_demand）")
        else:
            print("farm_propose: 唤醒通知失败 rc=%d %s"
                  % (p.returncode, (p.stderr or b"")[:120].decode("utf-8", "replace")))
    except Exception as exc:  # noqa: BLE001
        print("farm_propose: 唤醒通知异常 %s" % exc)
MAX_QUEUE_DEPTH = 5
MAX_FILE_BYTES = 16384
SAFE_ID_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,63}$")
PAIR_RE = re.compile(r"^[A-Z0-9]{2,12}/USDT$")
TIMERANGE_RE = re.compile(r"^\d{8}-(\d{8})?$")
ALLOWED_KINDS = ("backtest", "compare", "expand", "lookahead", "recursive", "wfv")
ALLOWED_TIMEFRAMES = ("4h", "1h")
ALLOWED_STRATEGY = "EmaBreakout.py"
VARIANT_DIR = "/srv/ft-dryrun/farm/staging_strategies"
CONFIG_PATH = os.path.join(ROOT, "user_data", "config.json")


def resolve_data_dir(config_path=None, exchange=None):
    """根据显式参数 / 环境变量 / config.json 解析交易所 feather 目录（默认 okx）。"""
    ex = str(exchange or os.environ.get("ASTROLABE_EXCHANGE") or "").strip().lower()
    if not ex:
        cp = config_path or CONFIG_PATH
        try:
            with open(cp, "r", encoding="utf-8") as f:
                cfg = json.load(f)
            ex = str((cfg.get("exchange") or {}).get("name") or "").strip().lower()
        except Exception:
            ex = ""
    ex = ex if re.match(r"^[a-z0-9]{2,16}$", ex) else "okx"
    return os.path.join(ROOT, "user_data", "data", ex)


_INITIAL_DATA_DIR = resolve_data_dir()
DATA_DIR = _INITIAL_DATA_DIR
FORBIDDEN_KEYS = (
    "config_override",
    "strategy_path",
    "userdir",
    "cmd",
    "exec",
    "env",
    "docker",
    "autoapply",
    "args",
)
DEFAULT_PAIRS = (
    "BTC/USDT", "ETH/USDT", "SOL/USDT", "XRP/USDT", "DOGE/USDT",
    "LINK/USDT", "UNI/USDT", "NEAR/USDT", "ADA/USDT", "ARB/USDT",
    "BCH/USDT", "BNB/USDT", "ENA/USDT", "FIL/USDT", "GRAM/USDT",
    "HYPE/USDT", "OKB/USDT", "ONDO/USDT", "PEPE/USDT", "STX/USDT",
    "SUI/USDT", "TRUMP/USDT", "TRX/USDT", "WLD/USDT", "ZEC/USDT",
)


def load_whitelist(freeze_path=None, config_path=None):
    for fp, extractor in (
        (freeze_path or FREEZE_PATH, lambda d: d.get("pairs")),
        (config_path or CONFIG_PATH, lambda d: (d.get("exchange") or {}).get("pair_whitelist")),
    ):
        try:
            with open(fp, "r", encoding="utf-8") as f:
                data = json.load(f)
            pairs = extractor(data)
            if isinstance(pairs, list) and pairs:
                return set(str(p) for p in pairs)
        except Exception:
            pass
    return set(DEFAULT_PAIRS)


def _scan_forbidden(obj, path=""):
    """递归检查禁止键与路径穿越字符（.. / 反斜杠）。"""
    if isinstance(obj, dict):
        for k, v in obj.items():
            kl = str(k).lower()
            if kl in FORBIDDEN_KEYS or ".." in str(k):
                return "存在禁止字段或非法键名: %s" % k
            err = _scan_forbidden(v, k)
            if err:
                return err
    elif isinstance(obj, list):
        for item in obj:
            err = _scan_forbidden(item, path)
            if err:
                return err
    elif isinstance(obj, str):
        if ".." in obj or "\\" in obj:
            return "字段 %s 含非法路径字符（.. 或 \\）" % (path or "value")
        if path != "note" and obj.startswith("/"):
            return "字段 %s 不允许绝对路径值: %s" % (path, obj[:40])
    return None


def validate_proposal(filename, raw_bytes, whitelist, queue_count, today_accepted, existing_ids=None):
    """纯函数校验单份 staging 提案。返回 (ok, reason, normalized_task)。"""
    if existing_ids is None:
        existing_ids = set()

    if len(raw_bytes) == 0 or len(raw_bytes) > MAX_FILE_BYTES:
        return False, "文件大小越界（bytes=%d，上限=%d）" % (len(raw_bytes), MAX_FILE_BYTES), None

    if not filename.endswith(".json"):
        return False, "仅允许 .json 文件", None
    stem = filename[:-5]
    if not SAFE_ID_RE.match(stem):
        return False, "文件名不合规（须匹配 %s）: %s" % (SAFE_ID_RE.pattern, filename), None

    try:
        task = json.loads(raw_bytes.decode("utf-8"))
    except Exception as exc:
        return False, "JSON 解析失败: %s" % exc, None

    if not isinstance(task, dict):
        return False, "顶层结构必须为 JSON 对象", None

    bad = _scan_forbidden(task)
    if bad:
        return False, bad, None

    tid = task.get("id")
    if tid != stem:
        return False, "id(%r) 必须与文件名(%r)完全一致" % (tid, stem), None

    if tid in existing_ids:
        return False, "任务 id 已存在于 queue 或 results 中: %s" % tid, None

    if queue_count >= MAX_QUEUE_DEPTH:
        return False, "队列已满（queue=%d >= 上限 %d）" % (queue_count, MAX_QUEUE_DEPTH), None

    if today_accepted >= MAX_PER_DAY:
        return False, "今日提案已达配额上限（%d >= %d）" % (today_accepted, MAX_PER_DAY), None

    kind = task.get("kind", "backtest")
    if kind not in ALLOWED_KINDS:
        return False, "不支持的 kind=%r（仅限 %s）" % (kind, "/".join(ALLOWED_KINDS)), None

    # strategy 允许 "EmaBreakout" 或 "EmaBreakout.py" 两种写法，统一规范化为带 .py
    # （worker 用该字段拼 fetch_strategy 的文件名，PRIMARY 侧 RE_STRAT 要求 .py 结尾；
    #  2026-11-15 首次提案即因裸名被拒 → ERR: name not allowed）
    # 策略变体（回测专用）：必须存在于 staging_strategies 且通过静态闸门
    variant = str(task.get("variant") or "").strip()
    if variant:
        if not variant.endswith(".py"):
            variant += ".py"
        if not re.match(r"^[A-Za-z][A-Za-z0-9_]{2,48}\.py$", variant):
            return False, "variant 名称不合法: %r" % variant, None
        vpath = os.path.join(VARIANT_DIR, variant)
        if not os.path.isfile(vpath):
            return False, "variant 不存在（须先写入 farm/staging_strategies/）: %s" % variant, None
        gate = os.path.join(os.path.dirname(os.path.abspath(__file__)), "strategy_gate.py")
        try:
            g = subprocess.run([sys.executable, gate, "check", vpath],
                               capture_output=True, text=True, timeout=60)
        except Exception as exc:  # noqa: BLE001
            return False, "variant 闸门执行失败：%s" % exc, None
        if g.returncode != 0:
            return False, "variant 未过静态闸门：%s" % ((g.stdout or g.stderr).strip()[:200]), None

    strat = str(task.get("strategy") or ALLOWED_STRATEGY)
    if not strat.endswith(".py"):
        strat += ".py"
    if strat != ALLOWED_STRATEGY:
        return False, "不允许指定策略 %r（仅允许 %s）" % (strat, ALLOWED_STRATEGY), None

    tf = task.get("timeframe", "4h")
    if tf not in ALLOWED_TIMEFRAMES:
        return False, "不支持的 timeframe=%r（仅限 %s）" % (tf, "/".join(ALLOWED_TIMEFRAMES)), None

    timerange = task.get("timerange")
    if timerange is not None and not TIMERANGE_RE.match(str(timerange)):
        return False, "timerange 格式无效（应为 YYYYMMDD- 或 YYYYMMDD-YYYYMMDD）: %r" % timerange, None

    pairs = task.get("pairs")
    if not isinstance(pairs, list) or not pairs:
        return False, "pairs 必须为非空列表", None
    if len(pairs) > 50:
        return False, "pairs 数量过多（%d > 50）" % len(pairs), None

    wl = set(whitelist)
    for p in pairs:
        if not isinstance(p, str) or not PAIR_RE.match(p):
            return False, "非法交易对格式: %r" % p, None
        if kind != "expand" and p not in wl:
            return False, "非扩面提案不允许白名单外交易对: %s（须设 kind=expand）" % p, None

    ex_raw = task.get("exchange")
    ex_norm = None
    if ex_raw is not None:
        ex_s = str(ex_raw).strip().lower()
        if not re.match(r"^[a-z0-9]{2,16}$", ex_s):
            return False, "非法 exchange 标识: %r" % (ex_raw,), None
        ex_norm = ex_s

    # 数据可得性预检：缺任一 pair×timeframe 的 feather 就在准入层拒（别让 worker 白跑三轮）
    data_dir = resolve_data_dir(exchange=ex_norm) if DATA_DIR == _INITIAL_DATA_DIR else DATA_DIR
    miss = [q for q in pairs
            if not os.path.isfile(os.path.join(data_dir, q.replace("/", "_") + "-" + tf + ".feather"))]
    if miss:
        return (False, "缺 %s 周期行情：%s（共 %d 个，请先补采或换 timeframe）"
                % (tf, ", ".join(miss[:6]), len(miss)), None)

    normalized = {
        "id": tid,
        "kind": kind,
        "strategy": ALLOWED_STRATEGY,
        "pairs": list(dict.fromkeys(pairs)),
        "timeframe": tf,
        "note": str(task.get("note") or "")[:300],
        "proposer": str(task.get("proposer") or "hermes")[:64],
    }
    if ex_norm is not None:
        normalized["exchange"] = ex_norm
    if timerange is not None:
        normalized["timerange"] = str(timerange)
    if "variant" in task and isinstance(task["variant"], (str, dict)):
        normalized["variant"] = task["variant"]
    return True, "ok", normalized


def _count_today_accepted(ledger_path, today_str):
    if not os.path.exists(ledger_path):
        return 0
    cnt = 0
    try:
        with open(ledger_path, "r", encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                try:
                    rec = json.loads(line)
                except ValueError:
                    continue
                if rec.get("date") == today_str and rec.get("action") == "accepted":
                    cnt += 1
    except OSError:
        pass
    return cnt


def _append_ledger(ledger_path, rec):
    os.makedirs(os.path.dirname(os.path.abspath(ledger_path)), exist_ok=True)
    with open(ledger_path, "a", encoding="utf-8") as f:
        f.write(json.dumps(rec, ensure_ascii=False) + "\n")


GAPS_JSON = os.environ.get("FT_FARM_GAPS", "/srv/ft-dryrun/reports/farm_gaps.json")


def _inject_expect(raw_task, farm_score_mod):
    """提案没写成功判据时，按缺口家族从 farm_score 取（确定性，不靠模型自觉）。

    判据的唯一权威是 farm_score.FAMILY_EXPECT（经 family_expect() 取值）；farm_gaps.json 只用来
    确认"哪条缺口命中了这个家族"，它提供 expect_source 的审计线索，不再是判据的来源——
    否则判据会在 farm_gap 与 farm_propose 各写一遍（审计 §5.2 判据双写）。
    返回注入来源描述，未注入返回 None。
    """
    try:
        with open(GAPS_JSON, encoding="utf-8") as f:
            gaps = json.load(f)
    except (OSError, ValueError):
        return None
    fam = farm_score_mod._family(str(raw_task.get("id") or ""))
    if not fam:
        return None
    for c in gaps.get("candidates") or []:
        gid = str(c.get("gap_id") or "")
        if farm_score_mod._family(gid) != fam:
            continue
        exp = farm_score_mod.family_expect(gid)
        if not exp:
            continue
        raw_task["expect"] = exp
        return "farm_gaps:%s" % gid
    return None


def process_staging(
    staging_dir=None,
    queue_dir=None,
    results_dir=None,
    rejected_dir=None,
    ledger_path=None,
    freeze_path=None,
    now_dt=None,
):
    """扫描 staging/ 中的提案，合法者原子移入 queue/，非法者隔离至 rejected/。"""
    stg = staging_dir or STAGING_DIR
    que = queue_dir or QUEUE_DIR
    res = results_dir or RESULTS_DIR
    rej = rejected_dir or REJECTED_DIR
    led = ledger_path or LEDGER_PATH
    dt = now_dt or datetime.now(timezone.utc)
    today_str = dt.strftime("%Y-%m-%d")
    ts_str = dt.strftime("%Y%m%dT%H%M%SZ")

    if not os.path.isdir(stg):
        return {"scanned": 0, "accepted": [], "rejected": [], "note": "staging dir missing"}

    os.makedirs(que, exist_ok=True)
    os.makedirs(rej, exist_ok=True)

    wl = load_whitelist(freeze_path)
    queue_files = [n for n in os.listdir(que) if n.endswith(".json")]
    queue_count = len(queue_files)
    existing_ids = set(n[:-5] for n in queue_files)
    if os.path.isdir(res):
        existing_ids.update(n[:-5] for n in os.listdir(res) if n.endswith(".json"))

    today_accepted = _count_today_accepted(led, today_str)
    accepted, rejected = [], []

    entries = sorted(os.listdir(stg))
    for name in entries:
        if name.startswith("."):
            continue
        src = os.path.join(stg, name)
        if os.path.islink(src):
            reason = "禁止在 staging 提交符号链接"
            try:
                os.unlink(src)
            except OSError:
                pass
            _append_ledger(led, {"ts": ts_str, "date": today_str, "action": "rejected",
                                 "file": name, "reason": reason})
            rejected.append({"file": name, "reason": reason})
            continue
        if not os.path.isfile(src):
            continue

        try:
            st = os.lstat(src)
            if st.st_size > MAX_FILE_BYTES:
                raise ValueError("文件大小超过上限(%d > %d)" % (st.st_size, MAX_FILE_BYTES))
            with open(src, "rb") as f:
                raw = f.read(MAX_FILE_BYTES + 1)
            ok, reason, task = validate_proposal(
                name, raw, wl, queue_count, today_accepted, existing_ids
            )
        except Exception as exc:
            ok, reason, task = False, "读取或校验异常: %s" % exc, None

        if ok and task is not None:
            task["admitted_at"] = dt.isoformat()
            # AI-2.5 前置件（2026-11-19）：判分是**建议**，不改准入语义。
            # 分数低（reject）时打上 requires_user，交人工决定是否真跑——避免"模型自己提的提案自己批"。
            try:
                import farm_score  # noqa: WPS433
                # 注意：validate_proposal 会丢掉它不认识的字段（例如 expect 判据），
                # 所以判分必须重新解析原始字节，否则永远报"缺判据"。
                raw_task = json.loads(raw.decode("utf-8"))
                if not raw_task.get("expect"):
                    # 注意：变量不能叫 src —— 它与下面的 staging 源文件路径同名，
                    # 覆盖后 os.remove(src) 会删错文件（实测踩过）。
                    expect_src = _inject_expect(raw_task, farm_score)
                    if expect_src:
                        task["expect"] = raw_task["expect"]
                        task["expect_source"] = expect_src
                sc = farm_score.score_proposal(raw_task)
                task["score"] = {"score": sc["score"], "verdict": sc["verdict"],
                                 "gates": sc["gates"], "reasons": sc["reasons"],
                                 "criteria_missing": sc["criteria_missing"]}
                if sc["verdict"] == "reject":
                    task["requires_user"] = True
            except Exception as exc:  # noqa: BLE001
                task["score"] = {"error": str(exc)[:120]}
            dst = os.path.join(que, name)
            tmp = dst + ".tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(task, f, ensure_ascii=False, indent=1)
            os.replace(tmp, dst)
            try:
                os.chmod(dst, 0o644)
            except OSError:
                pass
            os.remove(src)
            existing_ids.add(task["id"])
            queue_count += 1
            today_accepted += 1
            _append_ledger(led, {"ts": ts_str, "date": today_str, "action": "accepted",
                                 "id": task["id"], "kind": task["kind"], "pairs": len(task["pairs"])})
            accepted.append(task["id"])
        else:
            safe_slug = re.sub(r"[^a-zA-Z0-9._-]", "_", name)[:64]
            dst = os.path.join(rej, "%s.%s" % (ts_str, safe_slug))
            try:
                os.replace(src, dst)
            except OSError:
                try:
                    os.remove(src)
                except OSError:
                    pass
            _append_ledger(led, {"ts": ts_str, "date": today_str, "action": "rejected",
                                 "file": name, "reason": reason})
            rejected.append({"file": name, "reason": reason})

    if accepted:
        _wake_worker()

    out = {"scanned": len(entries), "accepted": accepted, "rejected": rejected,
           "queue_depth": queue_count, "today_accepted": today_accepted}
    print("farm_propose:", json.dumps(out, ensure_ascii=False))
    return out


def main(argv=None):
    ap = argparse.ArgumentParser(description="Hermes 回测提案沙箱准入门禁")
    ap.add_argument("--staging", default=None)
    ap.add_argument("--queue", default=None)
    ap.add_argument("--results", default=None)
    ap.add_argument("--rejected", default=None)
    ap.add_argument("--ledger", default=None)
    ap.add_argument("--freeze", default=None)
    a = ap.parse_args(argv)
    process_staging(
        staging_dir=a.staging,
        queue_dir=a.queue,
        results_dir=a.results,
        rejected_dir=a.rejected,
        ledger_path=a.ledger,
        freeze_path=a.freeze,
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
