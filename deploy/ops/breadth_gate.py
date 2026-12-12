#!/usr/bin/env python3
"""breadth_gate.py —— PREREG-CONC 广度闸门的运行时开关（免重建容器）。

用法：
    python3 ops/breadth_gate.py status          # 看当前阈值与来源
    python3 ops/breadth_gate.py set 3           # 设阈值（3=预注册值；1=关闭闸门）
    python3 ops/breadth_gate.py off             # 等价 set 1（回滚）
    python3 ops/breadth_gate.py on              # 恢复预注册值 3

实现：写 /srv/ft-dryrun/breadth_gate.json（策略每次入场尝试按 mtime 热读），
并把动作记入 ops/audit.jsonl。阈值 1 = 闸门完全旁路。

写盘后把当前值合并进 reports/gate_state.json（只读聚合，2026-11-25 P4）：
聚合文件的写入口 update_gate_state() 住在本文件，evidence_gate / action_ttl 复用，
避免三处各写一份 merge 逻辑漂移。
"""
import argparse
import json
import os
import sys
from datetime import datetime, timezone

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from lib.common import REPORTS        # noqa: E402
from lib.jsonio import write_atomic   # noqa: E402

ROOT = "/srv/ft-dryrun"
GATE_FILE = os.path.join(ROOT, "breadth_gate.json")
AUDIT = os.path.join(ROOT, "ops", "audit.jsonl")
GATE_STATE = os.path.join(REPORTS, "gate_state.json")
PREREG_VALUE = 3


def now():
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def read_gate():
    try:
        with open(GATE_FILE, encoding="utf-8") as fh:
            return json.load(fh)
    except Exception:
        return {}


def read_gate_state():
    """读 reports/gate_state.json；文件缺失/损坏/不是 dict 时返回 {}（绝不抛异常）。"""
    try:
        with open(GATE_STATE, encoding="utf-8") as fh:
            doc = json.load(fh)
    except (OSError, ValueError):
        return {}
    return doc if isinstance(doc, dict) else {}


def _mtime_ns(path):
    try:
        return int(os.stat(path).st_mtime_ns)
    except OSError:
        return None


def update_gate_state(section, payload, source, watch=None):
    """把一个状态段合并进 reports/gate_state.json（只读聚合，2026-11-25 P4 收敛）。

    只动自己那一段：其余段落与未知顶层键原样保留，缺失/损坏的文件从空 dict 起算。
    写失败直接抛出，由调用方咽掉——聚合是加法，绝不能让主流程失败。
    """
    doc = read_gate_state()
    srcs = doc.get("sources")
    if not isinstance(srcs, dict):
        srcs = {}
    sec = dict(payload or {})
    sec["source"] = source
    sec["source_mtime_ns"] = _mtime_ns(watch) if watch else None
    doc[section] = sec
    srcs[section] = source
    doc["sources"] = srcs
    doc["updated_at"] = now()
    write_atomic(GATE_STATE, doc, indent=1)
    return doc


def write_gate(value, note):
    prev_doc = read_gate()
    prev = prev_doc.get("min_breadth")
    # 保留变更历史：note 只描述本次动作，来源链条不丢失
    # （2026-11-20 事故：Hermes 经 opbus 改阈值时把 "on (pre-registered)" 覆盖成
    #  "manual set"，预注册来源就查不到了。）
    hist = list(prev_doc.get("history") or [])
    hist.append({"at": now(), "from": prev, "to": int(value),
                 "note": note, "prev_note": prev_doc.get("note")})
    data = {"min_breadth": int(value), "updated_at": now(), "note": note,
            "history": hist[-20:]}
    tmp = GATE_FILE + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(data, fh, ensure_ascii=False, indent=1)
    os.replace(tmp, GATE_FILE)
    os.chmod(GATE_FILE, 0o644)
    try:
        os.makedirs(os.path.dirname(AUDIT), exist_ok=True)
        with open(AUDIT, "a", encoding="utf-8") as fh:
            fh.write(json.dumps({"at": now(), "action": "breadth_gate",
                                 "from": prev, "to": int(value), "note": note},
                                ensure_ascii=False) + "\n")
    except OSError:
        pass
    try:
        update_gate_state("breadth",
                          {"min_breadth": int(value), "updated_at": data["updated_at"],
                           "note": note,
                           "gate": "OFF(旁路)" if int(value) <= 1 else "ON"},
                          source=GATE_FILE, watch=GATE_FILE)
    except Exception as exc:  # noqa: BLE001  聚合失败不影响闸门写入
        print("gate_state breadth 段更新失败: %s" % exc, file=sys.stderr)
    return data


def effective():
    env = os.environ.get("FT_MIN_SIGNAL_BREADTH")
    g = read_gate()
    if env:
        return env, "环境变量 FT_MIN_SIGNAL_BREADTH"
    if g.get("min_breadth"):
        return g["min_breadth"], GATE_FILE
    return PREREG_VALUE, "策略类常量（未写控制文件）"


def main():
    ap = argparse.ArgumentParser(description="PREREG-CONC 广度闸门开关")
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("status")
    p = sub.add_parser("set")
    p.add_argument("value", type=int)
    sub.add_parser("off")
    sub.add_parser("on")
    a = ap.parse_args()

    if a.cmd == "status":
        val, src = effective()
        print(json.dumps({"min_breadth": val, "source": src,
                          "gate": "OFF(旁路)" if int(val) <= 1 else "ON",
                          "file": read_gate()}, ensure_ascii=False, indent=1))
        return 0
    if a.cmd == "set":
        if not (1 <= a.value <= 8):
            print("拒绝：阈值须在 [1, 8]")
            return 2
        print(json.dumps(write_gate(a.value, "manual set"), ensure_ascii=False))
        return 0
    if a.cmd == "off":
        print(json.dumps(write_gate(1, "off (rollback)"), ensure_ascii=False))
        return 0
    if a.cmd == "on":
        print(json.dumps(write_gate(PREREG_VALUE, "on (pre-registered)"), ensure_ascii=False))
        return 0
    return 2


if __name__ == "__main__":
    sys.exit(main())
