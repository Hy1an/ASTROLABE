#!/usr/bin/env python3
"""ops/lib/jsonio.py —— 原子 JSON 读写与时间戳（2026-11-24 P1 收敛）。

此前 10 个文件 23 处 `json.load(open(...))`、26 个文件 37 处手写 ISO 时间戳、
多处各自实现 `.tmp` + `os.replace`。统一在这里，口径只有一个。
"""
from __future__ import annotations

import json
import os
import tempfile
from datetime import datetime, timezone


def now_iso(ts: float | None = None) -> str:
    """UTC ISO8601，秒级，带 Z（与 reports 里既有格式一致）。"""
    dt = datetime.fromtimestamp(ts, timezone.utc) if ts is not None else datetime.now(timezone.utc)
    return dt.strftime("%Y-%m-%dT%H:%M:%SZ")


def now_day(ts: float | None = None) -> str:
    dt = datetime.fromtimestamp(ts, timezone.utc) if ts is not None else datetime.now(timezone.utc)
    return dt.strftime("%Y-%m-%d")


def load(path: str, default=None):
    """读 JSON；文件缺失/损坏时返回 default（调用方决定这是否算健康）。"""
    try:
        with open(path, "r", encoding="utf-8") as fh:
            return json.load(fh)
    except (OSError, ValueError):
        return default


def load_jsonl(path: str, limit: int | None = None) -> list:
    out = []
    try:
        with open(path, "r", encoding="utf-8") as fh:
            for ln in fh:
                ln = ln.strip()
                if not ln:
                    continue
                try:
                    out.append(json.loads(ln))
                except ValueError:
                    continue
    except OSError:
        return []
    return out[-limit:] if limit else out


def write_atomic(path: str, obj, indent: int | None = None) -> str:
    """同目录临时文件 + os.replace：读者永远看到完整 JSON，不会读到半个文件。"""
    d = os.path.dirname(os.path.abspath(path))
    os.makedirs(d, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=d, prefix=".tmp-", suffix=".json")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(obj, fh, ensure_ascii=False, indent=indent, sort_keys=False)
            fh.write("\n")
        os.replace(tmp, path)
    except Exception:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise
    return path


def append_jsonl(path: str, obj) -> str:
    d = os.path.dirname(os.path.abspath(path))
    os.makedirs(d, exist_ok=True)
    with open(path, "a", encoding="utf-8") as fh:
        fh.write(json.dumps(obj, ensure_ascii=False) + "\n")
    return path
