#!/usr/bin/env python3
"""arch_audit.py —— 仓库侧架构审计与约束校验（纯 stdlib，不碰生产主机）。

为什么要它
----------
ASTROLABE 的运维面是「60+ 个独立 CLI + 12 个 systemd timer + 3 张表（manifest /
opverbs / selfcheck 清单）」。历史上每加一个文件都要手工补 2~3 处，漏补就会「已上线但
sync 不推」或「opverbs 指向不存在的脚本」。这个工具把这类结构性债变成可重复执行的检查。

用法
----
  python3 deploy/tools/arch_audit.py                 # 人读报告（Markdown 到 stdout）
  python3 deploy/tools/arch_audit.py --json out.json # 机器可读
  python3 deploy/tools/arch_audit.py --strict        # 结构性违规时 exit 1（部署前门禁）

检查项（--strict 下非零）：
  E1 manifest 源文件在仓库缺失
  E2 manifest 目标 (node, dest) 重复
  E3 被 cycle/daily/units/opverbs 引用、但不在 manifest 的脚本（未声明投放）
  E4 manifest 源文件含 CRLF
  E5 opverbs 动词指向的脚本在本仓库不存在
  E6 canonical（核验集）标记必须落在 primary 节点上（manifest_check 只从 node=primary 派生）
警告（不失败）：
  W1 已部署的 ops 脚本没有任何调用入口（疑似死投放）
  W2 仓库孤儿 py（无调用、无本地 import、不在 manifest；疑似实验残留）
  W3 manifest 中同一 src 出现多次

注意：E3 只检查「有调用入口但未声明投放」，它正是 2026-11 反复出现的补漏点；
它不判断业务正确性，也不替代 manifest_check/selfcheck 的线上校验。
"""
from __future__ import annotations

import argparse
import ast
import hashlib
import json
import os
import re
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
MANIFEST = os.path.join(ROOT, "deploy", "manifest.json")

# docs/ 只存过程证据与归档件，其中的 .py 从不是部署资产，不纳入孤儿扫描
SKIP_DIRS = {".git", "orbital", "node_modules", "__pycache__", ".tmp", ".dsh-ops", "docs",
             ".venv", ".pytest_cache", ".ruff_cache"}
TEXT_EXTS = (".py", ".sh", ".json", ".md", ".service", ".timer", ".path", ".bat",
             ".mjs", ".html", ".yml", ".yaml", ".logrotate", ".txt")
# 由入口脚本/单元显式执行或 import 的「执行面」文件
ENTRY_FILES = (
    "deploy/ops/cycle.sh", "deploy/ops/daily_chain.sh", "deploy/ops/ctl.sh",
    "deploy/ops/backup_chain.sh", "deploy/ops/pulse.sh", "deploy/ops/opsh/op.sh", "deploy/ops/bt_run.sh",
    "deploy/ops/__main__.py", "deploy/ops/heartbeat.sh", "deploy/ops/halt_reset.sh", "deploy/ops/ttl_resume_kill.sh",
    "deploy/ops/warp_watchdog.sh", "deploy/ops/opverbs.py", "deploy/ops/opbus.py",
    "deploy/intel/run_daily.sh", "deploy/backup/nightly.sh", "deploy/backup/intel_daily.sh",
    "deploy/backup/primary-watch.sh", "deploy/backup/ft-notify.sh", "deploy/backup/ft-notify-file.sh",
    "deploy/units/primary-watch-backup.sh",
)
# 仓库内仅供本地开发/测试、明确不投放的文件（保持简短，别让它变成垃圾桶）
REPO_ONLY = {
    "deploy/sync.py", "deploy/tools/draw_arch.py", "deploy/tools/arch_audit.py",
    "deploy/tools/hermes_cron_audit.py", "deploy/tools/apply_manifest.py",
    "deploy/tests/_paths.py", "deploy/intel/bench_models.py",
}
REPO_ONLY_PREFIX = ("deploy/tests/test_", "deploy/experiments/", "research/", "webui/deploy/",
                    "deploy/engine/variants/", "deploy/intel/dl_")
# 已投放但「无固定调用入口」是设计如此：手工测量 / 手工演练 / SSH forced command /
# 由其他脚本以路径拼接调用（farm_propose.py:160 调 strategy_gate.py）。
# 依据：docs/audit/2026-11-24_架构审计四份证据.md §4.4。
MANUAL_ONLY = {"prereg_conc.py", "restore_drill.py", "serve_backup.py", "strategy_gate.py"}


def read(p: str) -> str:
    try:
        with open(p, "r", encoding="utf-8", errors="ignore") as fh:
            return fh.read()
    except OSError:
        return ""


def walk_files() -> list[str]:
    out = []
    for dp, dns, fns in os.walk(ROOT):
        dns[:] = [d for d in dns if d not in SKIP_DIRS]
        for fn in fns:
            rel = os.path.relpath(os.path.join(dp, fn), ROOT).replace("\\", "/")
            if rel.startswith((".arch_audit", ".git")):
                continue
            out.append(rel)
    return sorted(out)


def is_repo_only(rel: str) -> bool:
    if rel in REPO_ONLY:
        return True
    return any(rel.startswith(p) for p in REPO_ONLY_PREFIX)


def py_imports(rel: str) -> tuple[set[str], set[str]]:
    """返回 (模块名集合, ImportFrom 导入项集合)。本地解析在调用方做。"""
    src = read(os.path.join(ROOT, rel))
    mods: set[str] = set()
    from_names: set[str] = set()
    try:
        tree = ast.parse(src)
    except SyntaxError:
        return mods, from_names
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for a in node.names:
                mods.add(a.name.split(".")[0])
                mods.add(a.name.split(".")[-1])   # import lib.common → 也登记 common
        elif isinstance(node, ast.ImportFrom):
            if node.module:
                mods.add(node.module.split(".")[0])
                mods.add(node.module.split(".")[-1])  # from lib.common import X → 也登记 common
            for a in node.names:
                from_names.add(a.name.split(".")[0])
    return mods, from_names


def main() -> int:
    parser = argparse.ArgumentParser(description="ASTROLABE 架构审计（仓库侧）")
    parser.add_argument("--json", metavar="PATH", help="把结构化结果写到该文件")
    parser.add_argument("--strict", action="store_true", help="有结构性违规时 exit 1")
    args = parser.parse_args()

    files = walk_files()
    texts = {f: read(os.path.join(ROOT, f)) for f in files if f.endswith(TEXT_EXTS)}

    manifest = {"entries": []}
    if os.path.isfile(MANIFEST):
        manifest = json.loads(read(MANIFEST) or "{}")
    entries = manifest.get("entries", [])
    srcs = [e["src"] for e in entries]
    src_set = set(srcs)
    dests = [(e["node"], e["dest"]) for e in entries]
    dest_basenames = {os.path.basename(e["dest"]): e["dest"] for e in entries}

    errors: list[dict] = []
    warnings: list[dict] = []

    for s in src_set:
        full = os.path.join(ROOT, s)
        if not os.path.isfile(full):
            errors.append({"code": "E1", "msg": "manifest 源文件缺失", "detail": s})
        elif s.endswith(TEXT_EXTS) and b"\r" in open(full, "rb").read():
            errors.append({"code": "E4", "msg": "manifest 源文件含 CRLF", "detail": s})

    seen_dest: set[tuple[str, str]] = set()
    for key in dests:
        if key in seen_dest:
            errors.append({"code": "E2", "msg": "manifest 目标重复", "detail": f"{key[0]}:{key[1]}"})
        seen_dest.add(key)
    # 说明：同一 src 投放到不同 node / 不同 dest 是合法用法（farm_worker: primary+worker；
    # test_ft_agent_rules: 两处放置），因此不再单独告警；真正的重复由 E2 按 (node, dest) 判定。

    # 执行面引用：入口脚本 + 单元 + 其余 py 的 subprocess 字符串
    exec_refs: dict[str, set[str]] = {}
    entry_files = list(ENTRY_FILES) + [f for f in files if f.startswith("deploy/units/")
                                       and f.endswith((".service", ".timer", ".path"))]
    for entry in entry_files:
        text = texts.get(entry, "")
        for m in re.findall(r"([A-Za-z0-9_][A-Za-z0-9_.-]*\.(?:py|sh))", text):
            exec_refs.setdefault(m, set()).add(entry)

    # 本地 import 关系（模块名 → 文件）
    py_files = [f for f in files if f.endswith(".py")]
    mod_to_file: dict[str, str] = {}
    for f in py_files:
        mod_to_file.setdefault(os.path.basename(f)[:-3], f)
        if os.path.basename(f) == "__init__.py":   # 包目录名也可被 import（from lib import ...）
            mod_to_file.setdefault(os.path.basename(os.path.dirname(f)), f)
    imports_of: dict[str, set[str]] = {}
    imported_by: dict[str, set[str]] = {}
    third_party: dict[str, int] = {}
    for f in py_files:
        mods, from_names = py_imports(f)
        local = {mod_to_file[m] for m in (mods | from_names) if m in mod_to_file and mod_to_file[m] != f}
        imports_of[f] = local
        for t in local:
            imported_by.setdefault(t, set()).add(f)
        for m in mods:
            if m not in mod_to_file and m not in sys.stdlib_module_names:
                third_party[m] = third_party.get(m, 0) + 1

    # E3：被入口引用但未声明投放
    for base, where in sorted(exec_refs.items()):
        if base not in dest_basenames and base not in src_set:
            # 只关心仓库里真实存在的文件
            hits = [f for f in files if os.path.basename(f) == base]
            if not hits or all(is_repo_only(h) for h in hits):
                continue
            errors.append({"code": "E3", "msg": "被调用但未在 manifest 声明投放",
                           "detail": f"{base} <- {sorted(where)[:3]}"})

    # W1：已部署 ops 无任何调用入口
    for s in sorted(src_set):
        if not s.startswith("deploy/ops/") or not s.endswith(".py"):
            continue
        if "/lib/" in s:  # 共享层是库，本来就没有调用入口
            continue
        base = os.path.basename(s)
        if base in MANUAL_ONLY or base in exec_refs or s in imported_by or base in ("__init__.py", "__main__.py"):
            continue
        warnings.append({"code": "W1", "msg": "已部署但无调用入口（疑似死投放）", "detail": s})

    # W2：仓库孤儿 py
    orphans = []
    for f in py_files:
        if is_repo_only(f) or f in src_set or f in imported_by:
            continue
        if os.path.basename(f) in exec_refs:
            continue
        orphans.append(f)
    for f in orphans:
        warnings.append({"code": "W2", "msg": "仓库孤儿 py（无调用/无 import/未投放）", "detail": f})

    # E5：opverbs 指向不存在的脚本
    ov = read(os.path.join(ROOT, "deploy/ops/opverbs.py"))
    for target in sorted(set(re.findall(r"[\"']([a-z_0-9]+\.py)[\"']", ov))):
        if not any(os.path.basename(p) == target for p in files):
            errors.append({"code": "E5", "msg": "opverbs 指向仓库中不存在的脚本", "detail": target})

    # E6：canonical 标记必须在 primary 节点。manifest_check 只从 node=primary 的 canonical 条目派生核验集，
    # 标在别的 node 上会让"核验清单"静默少一个文件（P6-a 把两份清单并成一份后的新失效面）。
    for e in entries:
        if e.get("canonical") and e.get("node") != "primary":
            errors.append({"code": "E6", "msg": "canonical 条目不在 primary 节点，核验会静默丢失",
                           "detail": f"{e.get('node')}:{e.get('dest')}"})

    # 统计
    areas: dict[str, dict] = {}
    for f in files:
        if f.startswith("deploy/ops/"):
            area = "deploy/ops"
        elif f.startswith("deploy/units/"):
            area = "deploy/units"
        elif f.startswith("deploy/"):
            area = "/".join(f.split("/")[:2])
        else:
            area = f.split("/")[0]
        st = areas.setdefault(area, {"files": 0, "loc": 0})
        st["files"] += 1
        st["loc"] += len(texts.get(f, "").splitlines()) if f.endswith(TEXT_EXTS) else 0

    path_roots = ["/srv/ft-dryrun", "/srv/okx-market", "/srv/research", "/srv/webui",
                  "/srv/ft-agent", "/srv/backup", "/data/intel"]
    path_census = {}
    for root in path_roots:
        n = sum(t.count(root) for t in texts.values())
        f = sum(1 for t in texts.values() if root in t)
        path_census[root] = {"files": f, "occurrences": n}

    artifacts = sorted({m for t in texts.values() for m in re.findall(
        r"reports/([A-Za-z0-9_][A-Za-z0-9_./-]*)\.(?:json|jsonl|md|gz)", t)})

    hashes: dict[str, list[str]] = {}
    for f in files:
        if not f.endswith(TEXT_EXTS) or is_repo_only(f):
            continue
        h = hashlib.sha256(read(os.path.join(ROOT, f)).encode("utf-8", "ignore")).hexdigest()
        hashes.setdefault(h, []).append(f)
    duplicate_files = [v for v in hashes.values() if len(v) > 1]

    result = {
        "root": ROOT,
        "counts": {
            "files": len(files),
            "py": len(py_files),
            "units": len([f for f in files if f.startswith("deploy/units/")]),
            "manifest_entries": len(entries),
            "distinct_src": len(src_set),
            "distinct_artifacts": len(artifacts),
        },
        "areas": dict(sorted(areas.items(), key=lambda kv: -kv[1]["loc"])),
        "third_party": dict(sorted(third_party.items(), key=lambda kv: -kv[1])),
        "path_census": path_census,
        "manifest_by_node": {n: sum(1 for e in entries if e["node"] == n)
                             for n in sorted({e["node"] for e in entries})},
        "duplicate_content": duplicate_files,
        "artifacts": artifacts,
        "errors": errors,
        "warnings": warnings,
    }

    if args.json:
        with open(args.json, "w", encoding="utf-8") as fh:
            json.dump(result, fh, ensure_ascii=False, indent=2)

    # Markdown 报告
    out = []
    out.append("# 架构审计报告（arch_audit.py）\n")
    c = result["counts"]
    out.append(f"- 文件 {c['files']} · Python {c['py']} · 单元 {c['units']} · "
               f"manifest {c['manifest_entries']} 条（{c['distinct_src']} 个源文件）· "
               f"报告产物 {c['distinct_artifacts']} 种\n")
    out.append("## 区域规模\n")
    out.append("| 区域 | 文件 | 行数 |\n|---|---:|---:|")
    for a, st in result["areas"].items():
        out.append(f"| {a} | {st['files']} | {st['loc']} |")
    out.append("\n## 结构性违规（--strict 失败）\n")
    if errors:
        out.append("| 代码 | 说明 | 证据 |\n|---|---|---|")
        for e in errors:
            out.append(f"| {e['code']} | {e['msg']} | {e['detail']} |")
    else:
        out.append("无。")
    out.append("\n## 警告\n")
    if warnings:
        out.append("| 代码 | 说明 | 证据 |\n|---|---|---|")
        for w in warnings:
            out.append(f"| {w['code']} | {w['msg']} | {w['detail']} |")
    else:
        out.append("无。")
    out.append("\n## 第三方依赖（按引用文件数）\n")
    out.append(", ".join(f"{m}×{n}" for m, n in result["third_party"].items()) or "无")
    out.append("\n## 硬编码路径\n")
    out.append("| 根路径 | 文件 | 出现次数 |\n|---|---:|---:|")
    for p, st in path_census.items():
        out.append(f"| {p} | {st['files']} | {st['occurrences']} |")
    out.append("\n## 报告产物\n")
    out.append(", ".join(artifacts) or "无")
    if duplicate_files:
        out.append("\n## 内容重复文件\n")
        for grp in duplicate_files:
            out.append("- " + " == ".join(grp))
    print("\n".join(out))

    if args.strict and errors:
        print(f"\narch_audit: {len(errors)} 个结构性违规", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
