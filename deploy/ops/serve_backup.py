#!/usr/bin/env python3
"""受限服务：对账审计（2026-11-09 起）+ 回测农场分发（2026-11-10 起）。

authorized_keys 的 command= 强制进入，stdin 传一个 JSON：
对账（Worker audit_replica.py 用）：
    {"action": "list"}                        -> 最新归档（名字/大小/sha256/mtime）
    {"action": "fetch", "name": "..."}        -> 归档内容（二进制流式）
    {"action": "store", "data": "..."}        -> 对账结果 -> /srv/incoming/audit_replica.json
农场（Worker farm worker 用）：
    {"action": "pull_tasks"}                  -> farm/queue/ 待办任务列表（mtime 升序）
    {"action": "fetch_task", "name": "..."}   -> 任务 JSON
    {"action": "fetch_data", "name": "...", "exchange": "okx"} -> K 线 feather（user_data/data/<exchange>/）
    {"action": "fetch_strategy", "name": "..."} -> 策略源码（user_data/strategies/）
    {"action": "fetch_variant", "name": "..."} -> 策略变体（farm/staging_strategies/，回测专用）
    {"action": "store_result", "name": "...", "data": "..."} -> 结果 -> /srv/incoming/farm_result_<name>.json
    {"action": "store_intel", "name": "...", "data": "<b64>"} -> 日报 -> reports/intel/<name>
量化快照（2026-11-12 起，情报模块前置）：
    {"action": "fetch_context"}              -> reports/quant_context.json（quant_context.py 生成）

安全约束（写死，不接受参数覆盖）：
- 每类读取限定在各自白名单目录 + 文件名正则；拒绝路径分隔符与 ..；
- 两个 store 动作各只写 /srv/incoming/ 下一个固定模式文件，内容必须是合法 JSON；
- 除两个 store 外全部只读；备份目录对 audit-replica 是 750 root:root 只读。
"""
import base64
import glob
import hashlib
import json
import os
import re
import sys

BACKUP_DIR = "/srv/backup/ft-dryrun"
FARM_QUEUE = "/srv/ft-dryrun/farm/queue"
DATA_ROOT = "/srv/ft-dryrun/user_data/data"
DATA_DIR = "/srv/ft-dryrun/user_data/data/okx"
RE_EXCHANGE = re.compile(r"^[a-z0-9]{2,16}$")
STRAT_DIR = "/srv/ft-dryrun/user_data/strategies"
VARIANT_DIR = "/srv/ft-dryrun/farm/staging_strategies"
INCOMING = "/srv/incoming"
CONTEXT = "/srv/ft-dryrun/reports/quant_context.json"

RE_TASK = re.compile(r"^[a-z0-9][a-z0-9_-]{0,63}\.json$")
RE_DATA = re.compile(r"^[A-Z0-9_]{1,20}-(1m|5m|15m|30m|1h|2h|4h|6h|8h|12h|1d)\.feather$")
RE_STRAT = re.compile(r"^[A-Za-z0-9_]{1,64}\.py$")
RE_RESULT = re.compile(r"^[a-z0-9][a-z0-9_-]{0,63}$")
RE_INTEL = re.compile(r"^[a-z0-9][a-z0-9_-]{0,63}\.(md|json)$")
INTEL_DIR = "/srv/ft-dryrun/reports/intel"


def die(msg, code=1):
    sys.stderr.write("ERR: %s\n" % msg)
    sys.exit(code)


def stream(path):
    with open(path, "rb") as f:
        while True:
            chunk = f.read(1 << 20)
            if not chunk:
                break
            sys.stdout.buffer.write(chunk)


def fetch_in(dirpath, name, regex):
    if not name or "/" in name or "\\" in name or ".." in name:
        die("bad name")
    if not regex.match(name):
        die("name not allowed")
    path = os.path.join(dirpath, name)
    if not os.path.isfile(path):
        die("not found", 2)
    stream(path)


def sha_of(path):
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def store_json(target, data, limit):
    if len(data) > limit or not isinstance(data, str):
        die("payload too large")
    try:
        json.loads(data)
    except Exception:
        die("data must be valid json")
    with open(target, "w", encoding="utf-8") as f:
        f.write(data)
    os.chmod(target, 0o644)
    json.dump({"stored": True}, sys.stdout)


def main():
    raw = sys.stdin.read()
    try:
        req = json.loads(raw or "{}")
    except Exception:
        die("bad json")
    action = req.get("action")

    if action == "list":
        out = []
        for p in sorted(glob.glob(os.path.join(BACKUP_DIR, "ft-dryrun-*.tar.gz")),
                        key=os.path.getmtime, reverse=True)[:5]:
            out.append({"name": os.path.basename(p), "size": os.path.getsize(p),
                        "sha256": sha_of(p), "mtime": int(os.path.getmtime(p))})
        json.dump(out, sys.stdout)
        return

    if action == "store":
        data = req.get("data") or ""
        store_json(os.path.join(INCOMING, "audit_replica.json"), data, 65536)
        return

    if action == "fetch":
        name = req.get("name") or ""
        if not (name.startswith("ft-dryrun-") or name.endswith(".manifest.json")):
            die("name not allowed")
        fetch_in(BACKUP_DIR, name, re.compile(r".+"))
        return  # 流式输出后必须结束，否则会掉进末尾 die("unknown action")

    if action == "pull_tasks":
        out = []
        for p in sorted(glob.glob(os.path.join(FARM_QUEUE, "*.json")),
                        key=os.path.getmtime):
            if not RE_TASK.match(os.path.basename(p)):
                continue
            out.append({"name": os.path.basename(p), "size": os.path.getsize(p),
                        "sha256": sha_of(p), "mtime": int(os.path.getmtime(p))})
        json.dump(out, sys.stdout)
        return

    if action == "fetch_task":
        fetch_in(FARM_QUEUE, req.get("name") or "", RE_TASK)
        return

    if action == "fetch_data":
        ex_raw = req.get("exchange")
        if not ex_raw or str(ex_raw).strip().lower() == "okx":
            fetch_in(DATA_DIR, req.get("name") or "", RE_DATA)
        else:
            ex_name = str(ex_raw).strip().lower()
            if not RE_EXCHANGE.match(ex_name):
                die("bad exchange")
            base_root = os.path.dirname(DATA_DIR) if DATA_DIR.endswith(("/okx", "\\okx")) else DATA_ROOT
            fetch_in(os.path.join(base_root, ex_name), req.get("name") or "", RE_DATA)
        return

    if action == "fetch_strategy":
        fetch_in(STRAT_DIR, req.get("name") or "", RE_STRAT)
        return  # 流式输出后必须结束，否则会掉进末尾 die("unknown action")

    if action == "fetch_variant":
        # 只服务回测农场的策略变体：目录独立、正则严格、永不碰实盘策略目录
        fetch_in(VARIANT_DIR, req.get("name") or "", RE_STRAT)
        return

    if action == "fetch_context":
        if not os.path.isfile(CONTEXT):
            die("not found", 2)
        stream(CONTEXT)
        return

    if action == "store_result":
        name = req.get("name") or ""
        if not RE_RESULT.match(name):
            die("bad name")
        data = req.get("data") or ""
        store_json(os.path.join(INCOMING, "farm_result_%s.json" % name), data, 262144)
        return

    if action == "store_intel":
        name = req.get("name") or ""
        if not RE_INTEL.match(name):
            die("bad name")
        try:
            blob = base64.b64decode(req.get("data") or "", validate=True)
        except Exception:
            die("bad data")
        if len(blob) > 262144:
            die("too large", 2)
        if not os.path.isdir(INTEL_DIR):
            die("not found", 2)
        p = os.path.join(INTEL_DIR, name)
        with open(p + ".tmp", "wb") as f:
            f.write(blob)
        os.replace(p + ".tmp", p)
        os.chmod(p, 0o644)
        print("stored")
        return

    die("unknown action")


if __name__ == "__main__":
    main()
