#!/usr/bin/env python3
"""ops/lib/packs.py —— 三个报表组装脚本共享的产物路径与读取器（2026-11-25 P5 收敛）。

为什么需要它
------------
brief_pack.py（09:05 晨报包）、weekly_pack.py（周日周报包）、digest.py（每日摘要）各自
重写了一遍取数逻辑——`_json` / `_jsonl` / `_jsonl_last` / `_jsonl_tail` / `_listing` /
`_clip`——读的产物高度重叠：farm_gaps.json、p5_progress.json、alerts.jsonl、
budget_state.json、host_snapshot.json、propose_ledger.jsonl、unit_failures.jsonl 至少两个
脚本各读一遍；路径也各写一份 `ROOT = "/srv/ft-dryrun"`，与 lib/common.py 的 APP 重复。
本模块是这些事实的唯一来源，与 lib/common.py 的分工是：common 管"根在哪"，packs 管
"报表读哪些产物、怎么读"。

本模块只做两件事
----------------
1. 产物路径常量：全部从 common 的 APP / REPORTS / FARM / INCOMING 派生；
2. 读取器：返回"原始事实"，不做业务裁剪。**字段形状留在各脚本里**，因为三个包的下游
   消费者不同（Hermes 晨报 prompt / 周报 prompt / BACKUP primary-watch），字段集合本来就不同。

输出等价约束
------------
下面每个函数都是各脚本原有实现的逐字节搬运，包括兜底值（缺失 → {}/[]/None/""）、
空数组语义、截断字符、时间过滤口径。改这里之前先想清楚：三个包的输出是硬验收
（Hermes 与 BACKUP primary-watch 按字段消费，任何字节变化都算回归）。

刻意保留的差异（合并会改输出，不是为了省事）
--------------------------------------------
- `clip_dot()`（brief_pack：list 用"、"连接、换行换空格、截断补 "."）与
  `clip_ellipsis()`（weekly_pack：只 strip、截断补 "…"）：两个包的文本格式历史不同。
- `load_jsonl_since()`（brief_pack 口径：先取末 limit 行，只认 ISO ts/at，naive 时间按
  本机时区）与 `load_jsonl()`+调用方过滤（weekly_pack 口径：全文，认三种写法，naive 按
  UTC）：周报窗口要覆盖整整 7 天，用 brief 的"末 N 行"会截断。
- `glob_files(by="mtime")`（brief 取最新情报/最近结果）与 `by="name"`（weekly 按文件名
  日期排序取整周）：排序键不同，换掉就是换数据。
- brief_pack 的 `_alerts` / `_budget` / `_farm` 与 weekly 的同名函数只是**输入相同**，
  输出字段集合不同，故裁剪逻辑留在原脚本。
"""
from __future__ import annotations

import glob
import json
import os
import re
import time
from datetime import datetime, timedelta, timezone

from lib import jsonio
from lib.common import APP, FARM, INCOMING, REPORTS

# 产物路径（APP 派生；FT_ROOT 可覆盖，见 lib/common.py）------------------
# reports/ 下的报表输入
ALERTS = os.path.join(REPORTS, "alerts.jsonl")
UNIT_FAILS = os.path.join(REPORTS, "unit_failures.jsonl")
PROPOSE_LEDGER = os.path.join(REPORTS, "propose_ledger.jsonl")
CONTRACT_LOG = os.path.join(REPORTS, "contract_violations.jsonl")
LIVE_STATUS = os.path.join(REPORTS, "live_status.json")
BUDGET_STATE = os.path.join(REPORTS, "budget_state.json")
FARM_GAPS = os.path.join(REPORTS, "farm_gaps.json")
P5_PROGRESS = os.path.join(REPORTS, "p5_progress.json")
HOST_SNAPSHOT = os.path.join(REPORTS, "host_snapshot.json")
DRIFT_SCAN = os.path.join(REPORTS, "drift_scan.json")
AUTONOMY = os.path.join(REPORTS, "autonomy_readiness.json")
SELFCHECK_JSON = os.path.join(REPORTS, "selfcheck.json")
DATA_AUDIT = os.path.join(REPORTS, "data_audit.json")
RESTORE_DRILL = os.path.join(REPORTS, "restore_drill.json")
SIGNAL_TRADES_GZ = os.path.join(REPORTS, "signal_ledger_trades.jsonl.gz")
INTEL_DIR = os.path.join(REPORTS, "intel")
DAILY_REVIEW_DIR = os.path.join(REPORTS, "daily_review")
# 报表输出
BRIEF_PACK = os.path.join(REPORTS, "brief_pack.json")
WEEKLY_PACK = os.path.join(REPORTS, "weekly_pack.json")
# APP 根部与 user_data
FREEZE = os.path.join(APP, "freeze.json")
BUDGET_CFG = os.path.join(APP, "budget.json")
DIGEST_HEARTBEAT = os.path.join(APP, "user_data", "reports", "digest_last.json")
# farm/ 队列目录
FARM_STAGING = os.path.join(FARM, "staging")
FARM_QUEUE = os.path.join(FARM, "queue")
FARM_RESULTS = os.path.join(FARM, "results")
# /srv 是主机级路径（不是 APP 子目录），audit_replica 落在 /srv/incoming
AUDIT_REPLICA = os.path.join(INCOMING, "audit_replica.json")

# 主机级只读文件（不在 APP 下，也不该由 FT_ROOT 派生）--------------------
MAGPIE_CREDITS = "/root/.config/magpie/credits-daily.json"
MAGPIE_USAGE = "/root/.config/magpie/usage.jsonl"
HERMES_USAGE = "/root/.hermes/cron/usage_audit.jsonl"
FT_AGENT_LATEST = "/srv/ft-agent/out/latest.md"

# 三个包的时间口径都是 CST（UTC+8）；晨报的 day_cst、P5 静默、周报窗口都用它
CST = timezone(timedelta(hours=8))


def hermes_jobs_path() -> str:
    """Hermes cron 的 jobs.json 路径；HERMES_JOBS_FILE 可在测试/演练时覆盖。"""
    return os.environ.get("HERMES_JOBS_FILE", "/root/.hermes/cron/jobs.json")


# 读取器：JSON / JSONL / 文本 --------------------------------------------
def load_json(path: str) -> dict:
    """读 JSON 对象；缺失或损坏返回 {}（三个包一致：读不到就写 null，不当异常）。"""
    return jsonio.load(path, {})


def load_jsonl(path: str, limit: int | None = None) -> list:
    """读 JSONL（逐行容错，坏行跳过）；limit 给定时只保留末 limit 条。"""
    return jsonio.load_jsonl(path, limit)


def load_jsonl_since(path: str, hours: float, limit: int = 400) -> list:
    """最近 hours 小时内的 JSONL 记录（brief_pack 口径）。

    差异见模块 docstring：只读末 limit 行；只认 ISO 的 ts/at；naive 时间按本机时区
    （`datetime.fromisoformat(...).timestamp()` 的老行为，不能改成 UTC，否则窗口边界移动）。
    """
    cutoff = time.time() - hours * 3600
    rows = []
    try:
        with open(path, "r", encoding="utf-8") as f:
            lines = f.readlines()[-limit:]
    except OSError:
        return rows
    for ln in lines:
        try:
            rec = json.loads(ln)
        except ValueError:
            continue
        try:
            t = datetime.fromisoformat(rec.get("ts") or rec.get("at") or "").timestamp()
        except (ValueError, TypeError):
            continue
        if t >= cutoff:
            rows.append(rec)
    return rows


def load_jsonl_tail(path: str, limit: int = 5) -> list:
    """取最后 N 条 JSONL，不做时间过滤（propose_ledger 的 ts 是紧凑格式，见模块 docstring）。"""
    rows = []
    try:
        with open(path, "r", encoding="utf-8") as f:
            lines = f.readlines()[-limit * 4:]
    except OSError:
        return rows
    for ln in lines:
        try:
            rows.append(json.loads(ln))
        except ValueError:
            continue
    return rows[-limit:]


def read_text(path: str) -> str:
    """读文本；缺失返回 ""，坏字节用 U+FFFD 替换（report 类产物不因一行乱码整体丢失）。"""
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as f:
            return f.read()
    except OSError:
        return ""


# 读取器：目录与文件清单 ------------------------------------------------
def listing(d: str, limit: int | None = None) -> list[str]:
    """目录内容按名排序；缺失返回 []。limit 给定时只保留末尾 limit 个（队列取最近几条）。"""
    try:
        names = sorted(os.listdir(d))
    except OSError:
        return []
    return names[-limit:] if limit else names


def glob_files(pattern: str, limit: int | None = None, by: str = "name") -> list[str]:
    """glob 后排序，取末尾 limit 个（None = 全部）。

    by="name"：按路径字典序（weekly 的 intel5-*-日期.md、daily_review 都是"按日期取整周"）；
    by="mtime"：按修改时间（brief 的"最新一份情报 / 最近两次农场结果"）。
    两种口径都在用，换掉任何一种就是换数据，所以这里是显式参数而不是默认值。
    """
    if by == "mtime":
        paths = sorted(glob.glob(pattern), key=os.path.getmtime)
    elif by == "name":
        paths = sorted(glob.glob(pattern))
    else:
        raise ValueError("glob_files(by=%r): 只支持 'name' / 'mtime'" % (by,))
    return paths[-limit:] if limit else paths


def latest_intel(kind: str = "json") -> str | None:
    """最新一份 intel5-*.{json,md} 的路径（按 mtime）；一份都没有时返回 None。"""
    files = glob_files(os.path.join(INTEL_DIR, "intel5-*.%s" % kind), 1, by="mtime")
    return files[0] if files else None


# 读取器：时间 ----------------------------------------------------------
def parse_ts(v):
    """解析 2026-11-18T05:07:59+00:00 / 20261118T020756Z / 2026-11-18 16:00 三种写法。

    解析不了返回 None；没有时区的按 UTC 解释（weekly_pack 口径，与 load_jsonl_since 不同）。
    """
    if not v:
        return None
    v = str(v).strip()
    try:
        if re.match(r"^\d{8}T\d{6}Z$", v):
            return datetime.strptime(v, "%Y%m%dT%H%M%SZ").replace(tzinfo=timezone.utc)
        if v.endswith("Z"):
            v = v[:-1] + "+00:00"
        dt = datetime.fromisoformat(v)
        return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)
    except ValueError:
        return None


def age_seconds(path: str):
    """产物距现在多少秒；文件不存在/取不到 mtime 返回 None（调用方决定怎么兜底）。"""
    try:
        return time.time() - os.path.getmtime(path)
    except OSError:
        return None


# 读取器：文本裁剪（两种历史格式，见模块 docstring）---------------------
def clip_dot(s, n: int) -> str:
    """brief_pack 口径：list 用"、"连接、换行换空格、strip，超长截断补 "."。"""
    if isinstance(s, (list, tuple)):
        s = "、".join(str(x) for x in s if x is not None)
    s = (s or "").replace("\n", " ").strip()
    return s if len(s) <= n else s[: n - 1] + "."


def clip_ellipsis(s, n: int) -> str:
    """weekly_pack 口径：只 strip，超长截断补 "…"（不处理 list/换行）。"""
    s = (s or "").strip()
    return s if len(s) <= n else s[: n - 1] + "…"
