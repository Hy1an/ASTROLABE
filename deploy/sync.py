#!/usr/bin/env python3
"""声明式三节点同步工具（Local repo <-> PRIMARY / BACKUP / Worker）。

用法：
  python deploy/sync.py --check-local              # 本地检查（文件存在 / 零 CRLF / py_compile / json 解析）
  python deploy/sync.py --diff --node all          # 对比三节点线上与本地 SHA256
  python deploy/sync.py --apply --node all         # 先过 check-local，再原子推送变更文件
"""
import argparse
import base64
import hashlib
import json
import os
import py_compile
import shlex
import subprocess
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DEFAULT_MANIFEST = os.path.join(os.path.dirname(os.path.abspath(__file__)), "manifest.json")

# 文本类型后缀（严格禁止 CRLF）
LF_CHECK_EXTS = (
    ".py", ".sh", ".service", ".timer", ".path",
    ".logrotate", ".json", ".yaml", ".yml", ".html", ".md", ".txt",
)


def load_manifest(path=DEFAULT_MANIFEST):
    with open(path, "r", encoding="utf-8") as f:
        return json.load(f)


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def read_local_bytes(rel_src: str) -> bytes:
    full = os.path.join(ROOT, rel_src.replace("/", os.sep))
    with open(full, "rb") as f:
        return f.read()


def check_local(manifest, fix_lf=False):
    """校验所有 manifest 源文件存在性、纯 LF 换行、Python 语法与 JSON 结构。"""
    errors = []
    seen = set()
    fixed_count = 0
    for ent in manifest.get("entries", []):
        src = ent["src"]
        if src in seen:
            continue
        seen.add(src)
        full = os.path.join(ROOT, src.replace("/", os.sep))
        if not os.path.isfile(full):
            errors.append(f"missing source: {src}")
            continue
        raw = read_local_bytes(src)
        if src.endswith(LF_CHECK_EXTS) or os.path.basename(src).endswith(".logrotate"):
            if b"\r" in raw:
                if fix_lf:
                    clean = raw.replace(b"\r\n", b"\n").replace(b"\r", b"\n")
                    with open(full, "wb") as f:
                        f.write(clean)
                    raw = clean
                    fixed_count += 1
                else:
                    errors.append(f"CRLF/CR detected: {src}")
        if src.endswith(".py"):
            try:
                py_compile.compile(full, doraise=True)
            except py_compile.PyCompileError as exc:
                errors.append(f"py_compile failed ({src}): {exc.msg}")
        elif src.endswith(".json"):
            try:
                json.loads(raw.decode("utf-8"))
            except Exception as exc:
                errors.append(f"invalid json ({src}): {exc}")

    # 同目标唯一性检查
    targets = set()
    for ent in manifest.get("entries", []):
        key = (ent["node"], ent["dest"])
        if key in targets:
            errors.append(f"duplicate target: {key[0]}:{key[1]}")
        targets.add(key)

    return len(manifest.get("entries", [])), len(seen), fixed_count, errors


def _run_ssh(host: str, script: str, timeout: int = 90) -> str:
    """通过 SSH bash 执行无 CRLF 的脚本并返回 stdout。"""
    payload = script.replace("\r\n", "\n").encode("utf-8")
    proc = subprocess.run(
        ["ssh", "-T", host, "bash"],
        input=payload,
        capture_output=True,
        timeout=timeout,
    )
    if proc.returncode != 0:
        err = proc.stderr.decode(errors="replace")[-600:]
        out = proc.stdout.decode(errors="replace")[-400:]
        raise RuntimeError(f"ssh {host} rc={proc.returncode}: {err} | {out}")
    return proc.stdout.decode("utf-8", errors="replace")


def _extract_marked_json(text: str, marker: str = "__SYNC_JSON__="):
    for line in reversed(text.splitlines()):
        if line.startswith(marker):
            return json.loads(line[len(marker):])
    raise RuntimeError(f"missing {marker} in remote output: {text[-400:]}")


def fetch_remote_hashes(node_cfg: dict, dests: list[str]) -> dict[str, str | None]:
    """批量拉取远端节点目标路径的 SHA256。"""
    py_probe = (
        "import hashlib, json, os\n"
        f"paths = {json.dumps(dests)}\n"
        "out = {}\n"
        "for p in paths:\n"
        "    if os.path.isfile(p):\n"
        "        h = hashlib.sha256()\n"
        "        with open(p, 'rb') as f:\n"
        "            for c in iter(lambda: f.read(65536), b''): h.update(c)\n"
        "        out[p] = h.hexdigest()\n"
        "    else:\n"
        "        out[p] = None\n"
        "print('__SYNC_JSON__=' + json.dumps(out))\n"
    )
    transport = node_cfg["transport"]
    if transport == "ssh":
        b64 = base64.b64encode(py_probe.encode("utf-8")).decode("ascii")
        out = _run_ssh(node_cfg["host"], f"python3 - <<'PY'\nimport base64; exec(base64.b64decode({b64!r}))\nPY\n")
        return _extract_marked_json(out)
    elif transport == "worker_via_backup":
        b64 = base64.b64encode(py_probe.encode("utf-8")).decode("ascii")
        inner = f"python3 -c \"import base64; exec(base64.b64decode('{b64}'))\""
        cmd = f"/usr/bin/python3 {shlex.quote(node_cfg['exec_once'])} {shlex.quote(inner)} 90\n"
        out = _run_ssh(node_cfg["host"], cmd, timeout=120)
        return _extract_marked_json(out)
    else:
        raise ValueError(f"unknown transport: {transport}")


def compute_diff(manifest: dict, target_nodes: list[str]):
    """返回 [(entry, status, local_sha, remote_sha), ...]。"""
    entries_by_node = {}
    for ent in manifest.get("entries", []):
        if ent["node"] in target_nodes:
            entries_by_node.setdefault(ent["node"], []).append(ent)

    rows = []
    for node in target_nodes:
        ents = entries_by_node.get(node, [])
        if not ents:
            continue
        remote_map = fetch_remote_hashes(manifest["nodes"][node], [e["dest"] for e in ents])
        for ent in ents:
            full = os.path.join(ROOT, ent["src"].replace("/", os.sep))
            if not os.path.isfile(full):
                rows.append((ent, "LOCAL_MISSING", None, remote_map.get(ent["dest"])))
                continue
            l_sha = sha256_bytes(read_local_bytes(ent["src"]))
            r_sha = remote_map.get(ent["dest"])
            if r_sha is None:
                status = "MISSING"
            elif l_sha != r_sha:
                status = "DRIFT"
            else:
                status = "OK"
            rows.append((ent, status, l_sha, r_sha))
    return rows


def _build_remote_write_script(items: list[dict]) -> str:
    """生成在远端原子写入文件并设置 mode/owner 的 Python 脚本。"""
    payload_b64 = base64.b64encode(json.dumps(items).encode("utf-8")).decode("ascii")
    return (
        "import base64, json, os, shutil\n"
        f"items = json.loads(base64.b64decode({payload_b64!r}).decode('utf-8'))\n"
        "written = []\n"
        "for it in items:\n"
        "    dst = it['dest']\n"
        "    d = os.path.dirname(dst)\n"
        "    if d: os.makedirs(d, exist_ok=True)\n"
        "    data = base64.b64decode(it['b64'])\n"
        "    tmp = dst + '.sync.tmp'\n"
        "    with open(tmp, 'wb') as f: f.write(data)\n"
        "    os.chmod(tmp, int(it['mode'], 8))\n"
        "    owner = it.get('owner')\n"
        "    if owner and ':' in owner:\n"
        "        u, g = owner.split(':', 1)\n"
        "        try: shutil.chown(tmp, user=u, group=g)\n"
        "        except Exception: pass\n"
        "    os.replace(tmp, dst)\n"
        "    if owner and ':' in owner:\n"
        "        u, g = owner.split(':', 1)\n"
        "        try: shutil.chown(dst, user=u, group=g)\n"
        "        except Exception: pass\n"
        "    written.append(dst)\n"
        "print('__SYNC_APPLIED__=' + json.dumps(written))\n"
    )


def apply_changes(manifest: dict, rows: list, dry_run: bool = False) -> list[str]:
    """按节点分批推送 MISSING/DRIFT 文件（Worker 分片以防 HTTP 单包过大）。"""
    pending = {}
    for ent, status, _l, _r in rows:
        if status in ("MISSING", "DRIFT"):
            raw = read_local_bytes(ent["src"])
            pending.setdefault(ent["node"], []).append({
                "dest": ent["dest"],
                "mode": ent.get("mode", "0644"),
                "owner": ent.get("owner"),
                "b64": base64.b64encode(raw).decode("ascii"),
                "src": ent["src"],
            })

    applied_all = []
    for node, items in pending.items():
        node_cfg = manifest["nodes"][node]
        if dry_run:
            for it in items:
                print(f"[DRY-RUN] {node}: {it['src']} -> {it['dest']} ({it['mode']}, {it['owner']})")
            continue

        transport = node_cfg["transport"]
        if transport == "ssh":
            script = _build_remote_write_script(items)
            s_b64 = base64.b64encode(script.encode("utf-8")).decode("ascii")
            out = _run_ssh(node_cfg["host"], f"python3 - <<'PY'\nimport base64; exec(base64.b64decode({s_b64!r}))\nPY\n")
            applied_all.extend(_extract_marked_json(out, "__SYNC_APPLIED__="))
        elif transport == "worker_via_backup":
            # 分片提交，避免单次 exec_once.py 参数过长
            batch = []
            batch_sz = 0
            batches = []
            for it in items:
                sz = len(it["b64"])
                if batch and (batch_sz + sz > 20000 or len(batch) >= 2):
                    batches.append(batch)
                    batch, batch_sz = [], 0
                batch.append(it)
                batch_sz += sz
            if batch:
                batches.append(batch)
            for idx, chunk in enumerate(batches, 1):
                script = _build_remote_write_script(chunk)
                s_b64 = base64.b64encode(script.encode("utf-8")).decode("ascii")
                inner = f"python3 -c \"import base64; exec(base64.b64decode('{s_b64}'))\""
                cmd = f"/usr/bin/python3 {shlex.quote(node_cfg['exec_once'])} {shlex.quote(inner)} 90\n"
                out = _run_ssh(node_cfg["host"], cmd, timeout=120)
                res = _extract_marked_json(out, "__SYNC_APPLIED__=")
                print(f"[worker batch {idx}/{len(batches)}] applied {len(res)} files")
                applied_all.extend(res)

        post_cmd = node_cfg.get("post_apply_cmd")
        if post_cmd and items:
            print(f"[{node}] post_apply: {post_cmd}")
            out = _run_ssh(node_cfg["host"], post_cmd + "\n")
            for line in out.strip().splitlines()[-5:]:
                print(f"  {line}")

    return applied_all


def main():
    ap = argparse.ArgumentParser(description="三节点声明式同步工具")
    ap.add_argument("--manifest", default=DEFAULT_MANIFEST)
    ap.add_argument("--check-local", action="store_true", help="仅检查本地文件存在/LF/语法")
    ap.add_argument("--fix-lf", action="store_true", help="与 --check-local 合用，自动转换 CRLF->LF")
    ap.add_argument("--diff", action="store_true", help="对比远端与本地 SHA256")
    ap.add_argument("--apply", action="store_true", help="推送差异文件到远端")
    ap.add_argument("--dry-run", action="store_true", help="与 --apply 合用，仅打印拟写文件")
    ap.add_argument("--node", default="all", choices=("primary", "backup", "worker", "all"))
    args = ap.parse_args()

    manifest = load_manifest(args.manifest)
    nodes = ["primary", "backup", "worker"] if args.node == "all" else [args.node]

    if not (args.check_local or args.diff or args.apply):
        args.check_local = True

    n_ent, n_src, n_fixed, errs = check_local(manifest, fix_lf=args.fix_lf)
    if errs:
        print(f"[check-local] FAIL ({len(errs)} errors):", file=sys.stderr)
        for e in errs:
            print(f"  - {e}", file=sys.stderr)
        return 1
    extra = f", fixed_lf={n_fixed}" if n_fixed else ""
    print(f"[check-local] OK ({n_ent} entries, {n_src} unique sources{extra})")

    if args.check_local and not (args.diff or args.apply):
        return 0

    rows = compute_diff(manifest, nodes)
    counts = {"OK": 0, "DRIFT": 0, "MISSING": 0, "LOCAL_MISSING": 0}
    for ent, status, l_sha, r_sha in rows:
        counts[status] = counts.get(status, 0) + 1
        if status != "OK":
            l_s = (l_sha or "-")[:10]
            r_s = (r_sha or "-")[:10]
            print(f"  [{status:7s}] {ent['node']:8s} {ent['dest']} (local={l_s} remote={r_s})")

    print(f"[diff:{args.node}] OK={counts['OK']} DRIFT={counts['DRIFT']} MISSING={counts['MISSING']}")
    if args.diff and not args.apply:
        return 0 if (counts["DRIFT"] == 0 and counts["MISSING"] == 0 and counts["LOCAL_MISSING"] == 0) else 1

    if args.apply:
        if counts["DRIFT"] == 0 and counts["MISSING"] == 0:
            print("[apply] already in sync, nothing to do.")
            return 0
        applied = apply_changes(manifest, rows, dry_run=args.dry_run)
        if not args.dry_run:
            print(f"[apply] pushed {len(applied)} files.")
            # 推完复查一遍
            rows2 = compute_diff(manifest, nodes)
            bad = [r for r in rows2 if r[1] != "OK"]
            if bad:
                print(f"[apply] WARN: {len(bad)} entries still mismatched!", file=sys.stderr)
                return 1
            print(f"[apply] verified 0 drift on {args.node}.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
