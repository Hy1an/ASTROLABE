#!/usr/bin/env python3
"""ASTROLABE 核心脚本正本清单核验工具（manifest_check.py）。

作用：
  1. 扫描关键运维脚本与 WebUI 文件的存在性、CRLF 行尾污染与 SHA256 摘要；
  2. 支持生成基线清单（--write）或核对现有基线（--check），防止热修漂移无痕残留。

核验集**不再写在本文件里**（2026-11-25 P6-a）：
唯一来源是 deploy/manifest.json —— node == "primary" 且 canonical: true 的条目。
清单随 sync 投放到 /srv/ft-dryrun/reports/deploy_manifest.json，本工具从这里派生，
因此"部署清单"与"核验清单"是同一份事实（模块开头的 D1 清单分裂已根治）。
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import sys
from datetime import datetime, timezone

FT_ROOT = "/srv/ft-dryrun"
DEFAULT_SNAPSHOT = os.path.join(FT_ROOT, "reports", "canonical_manifest.json")
DEFAULT_DEPLOY_MANIFEST = os.path.join(FT_ROOT, "reports", "deploy_manifest.json")
REPO_MANIFEST = os.path.join(
    os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "manifest.json"
)


def load_canonical(manifest_path=None):
    """从部署清单派生核验集：node=primary 且 canonical=true 的条目。返回 ({dest: dest}, 来源路径)。"""
    cands = [manifest_path, os.environ.get("DEPLOY_MANIFEST"),
             DEFAULT_DEPLOY_MANIFEST, REPO_MANIFEST]
    for p in cands:
        if not p or not os.path.isfile(p):
            continue
        try:
            with open(p, "r", encoding="utf-8") as f:
                doc = json.load(f)
        except (OSError, ValueError):
            continue
        entries = doc.get("entries") or doc.get("files") or []
        files = {}
        for e in entries:
            if not isinstance(e, dict):
                continue
            dest = str(e.get("dest") or "")
            if e.get("node") == "primary" and e.get("canonical") and dest:
                files[dest] = dest
        if files:
            return files, p
    return {}, None


def inspect_files(files_map=None):
    if files_map is None:
        files_map, _used = load_canonical()
        if not files_map:
            raise SystemExit(
                "[manifest_check] 找不到部署清单（deploy_manifest.json / deploy/manifest.json），"
                "无法确定核验集"
            )
    targets = files_map
    items = {}
    crlf_files = []
    missing = []
    for name, path in sorted(targets.items()):
        if not os.path.isfile(path):
            missing.append(name)
            items[name] = {"path": path, "exists": False}
            continue
        with open(path, "rb") as f:
            raw = f.read()
        has_crlf = b"\r\n" in raw
        if has_crlf:
            crlf_files.append(name)
        items[name] = {
            "path": path,
            "exists": True,
            "bytes": len(raw),
            "sha256": hashlib.sha256(raw).hexdigest(),
            "crlf": has_crlf,
        }
    return {
        "generated_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "count": len(targets),
        "missing": missing,
        "crlf_files": crlf_files,
        "files": items,
    }


def check_against_manifest(manifest_path=None, files_map=None):
    cur = inspect_files(files_map=files_map)
    drift = []
    mp = manifest_path
    if mp and os.path.isfile(mp):
        with open(mp, "r", encoding="utf-8") as f:
            expected = json.load(f).get("files") or {}
        for name, info in expected.items():
            cur_info = cur["files"].get(name) or {}
            if cur_info.get("sha256") != info.get("sha256"):
                drift.append({
                    "name": name,
                    "expected": info.get("sha256"),
                    "actual": cur_info.get("sha256"),
                })
    ok = (not cur["missing"]) and (not cur["crlf_files"]) and (not drift)
    return {"ok": ok, "missing": cur["missing"], "crlf_files": cur["crlf_files"],
            "drift": drift, "checked": cur["count"]}


def main(argv=None):
    ap = argparse.ArgumentParser(description="核心正本清单与换行校验（核验集从部署清单派生）")
    ap.add_argument("--write", nargs="?", const=DEFAULT_SNAPSHOT, default=None,
                    help="生成基线快照 JSON（默认 reports/canonical_manifest.json）")
    ap.add_argument("--check", nargs="?", const=DEFAULT_SNAPSHOT, default=None,
                    help="校验存在性、CRLF 与漂移（可选指定快照路径）")
    ap.add_argument("--manifest", default=None,
                    help="部署清单路径（默认 reports/deploy_manifest.json，其次仓库 deploy/manifest.json）")
    a = ap.parse_args(argv)

    files_map, used = load_canonical(a.manifest)
    if not files_map:
        print(json.dumps({"ok": False, "error": "找不到部署清单，无法确定核验集",
                          "manifest_arg": a.manifest}, ensure_ascii=False))
        return 2

    if a.write:
        snap = inspect_files(files_map=files_map)
        os.makedirs(os.path.dirname(os.path.abspath(a.write)), exist_ok=True)
        tmp = a.write + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(snap, f, ensure_ascii=False, indent=1)
        os.replace(tmp, a.write)
        try:
            os.chmod(a.write, 0o644)
        except OSError:
            pass
        ok = (not snap["missing"]) and (not snap["crlf_files"])
        print(json.dumps({"ok": ok, "written": a.write, "canonical": len(files_map),
                          "from": used, "missing": snap["missing"],
                          "crlf_files": snap["crlf_files"]}, ensure_ascii=False))
        return 0 if ok else 1

    res = check_against_manifest(manifest_path=(a.check or None), files_map=files_map)
    res["from"] = used
    print(json.dumps(res, ensure_ascii=False))
    return 0 if res["ok"] else 1


if __name__ == "__main__":
    sys.exit(main())
