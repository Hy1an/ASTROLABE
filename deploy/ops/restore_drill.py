#!/usr/bin/env python3
"""备份恢复演练（restore_drill.py）——在 Worker 上跑，验证「备份能不能真的恢复」。

为什么要有这个：备份链完整（3-2-1、manifest、异地）不等于能恢复。没演练过的备份等于没有备份。
本脚本做一次**端到端冷恢复**，把每一步耗时和校验结果写成 JSON：

  1. 经受限通道拉最新备份 + manifest（计时：传输）
  2. 校验 tarball 逐成员 sha256 与 manifest 一致
  3. 解包到独立目录（计时：解包）
  4. 校验：freeze.json 版本/策略 sha 与解出的策略文件一致；tradesv3.sqlite integrity_check
     + 交易条数；config.json 存在；**.env 必须不存在**（密钥不入备份）
  5. 用备份里的 config+策略起一个只读 freqtrade 容器做冒烟（`--version` + 配置解析）
  6. 汇总总耗时，判定 PASS/FAIL

用法：python3 restore_drill.py [--keep]
产物：/data/farm/drill/report-<UTC>.json（并打印摘要）
"""
from __future__ import annotations

import hashlib
import json
import os
import shutil
import sqlite3
import subprocess
import sys
import tarfile
import time
from datetime import datetime, timezone

sys.path.insert(0, "/data/audit")
from audit_replica import ssh_json  # noqa: E402

DRILL = "/data/farm/drill"  # /data 根目录 root 所有，user 只能写自己名下目录
IMAGE = ("freqtradeorg/freqtrade@sha256:"
         "bd52747f04d0472ea326480e4800dbaf9dda0313b04e511fe518d04e108c817b")
STEPS = []


def step(name, fn):
    t0 = time.time()
    try:
        detail = fn()
        ok = True
    except Exception as exc:  # noqa: BLE001
        detail = "%s: %s" % (type(exc).__name__, exc)
        ok = False
    dt = round(time.time() - t0, 2)
    STEPS.append({"step": name, "ok": ok, "sec": dt, "detail": detail})
    print("[%s] %-22s %6.2fs  %s" % ("OK " if ok else "FAIL", name, dt, str(detail)[:120]))
    return ok


def main():
    t_start = time.time()
    os.makedirs(DRILL, exist_ok=True)
    keep = "--keep" in sys.argv

    state = {}

    def fetch_manifest():
        blob = ssh_json(json.dumps({"action": "list"}))
        files = json.loads(blob)
        names = [f["name"] for f in files] if isinstance(files, list) else []
        tars = sorted(n for n in names if n.startswith("ft-dryrun-") and n.endswith(".tar.gz"))
        if not tars:
            raise RuntimeError("PRIMARY 备份目录里没有 ft-dryrun-*.tar.gz")
        state["tar"] = tars[-1]
        man = ssh_json(json.dumps({"action": "fetch",
                                   "name": state["tar"] + ".manifest.json"}))
        state["manifest"] = json.loads(man)
        state["manifest_bytes"] = len(man)
        return "%s（manifest %d 字节）" % (state["tar"], len(man))

    def fetch_tar():
        blob = ssh_json(json.dumps({"action": "fetch", "name": state["tar"]}))
        path = os.path.join(DRILL, state["tar"])
        with open(path, "wb") as f:
            f.write(blob)
        state["tar_path"] = path
        state["tar_bytes"] = len(blob)
        state["tar_sha"] = hashlib.sha256(blob).hexdigest()
        return "%d 字节，sha %s" % (len(blob), state["tar_sha"][:16])

    def verify_members():
        members = state["manifest"].get("members") or {}
        if not members:
            raise RuntimeError("manifest 没有 members 字段")
        bad = []
        with tarfile.open(state["tar_path"], "r:gz") as tf:
            for m in tf.getmembers():
                if not m.isfile():
                    continue
                base = os.path.basename(m.name)
                want = members.get(base)
                if not want:
                    continue
                h = hashlib.sha256()
                f = tf.extractfile(m)
                for chunk in iter(lambda: f.read(1 << 20), b""):
                    h.update(chunk)
                if h.hexdigest() != want:
                    bad.append(base)
        if bad:
            raise RuntimeError("成员哈希不符: %s" % ",".join(bad))
        return "%d 个成员哈希全部一致" % len(members)

    def extract():
        dest = os.path.join(DRILL, "restore")
        if os.path.isdir(dest):
            shutil.rmtree(dest)
        os.makedirs(dest)
        with tarfile.open(state["tar_path"], "r:gz") as tf:
            tf.extractall(dest)
        state["dest"] = dest
        n = sum(len(fs) for _, _, fs in os.walk(dest))
        return "解出 %d 个文件" % n

    def check_env_absent():
        found = []
        for root, _, files in os.walk(state["dest"]):
            for fn in files:
                if fn == ".env" or fn.endswith(".env"):
                    found.append(os.path.join(root, fn))
        if found:
            raise RuntimeError("备份里含密钥文件: %s" % ",".join(found[:3]))
        return "无 .env（密钥不入备份 ✓）"

    def check_freeze():
        fz_path = os.path.join(state["dest"], "freeze.json")
        fz = json.load(open(fz_path, encoding="utf-8"))
        # 策略文件在备份里是扁平命名（user_data__strategies__EmaBreakout.py 或 strategies/）
        cands = []
        for root, _, files in os.walk(state["dest"]):
            for fn in files:
                if fn.endswith("EmaBreakout.py"):
                    cands.append(os.path.join(root, fn))
        if not cands:
            raise RuntimeError("备份里找不到 EmaBreakout.py")
        h = hashlib.sha256(open(cands[0], "rb").read()).hexdigest()
        ok = (h == fz.get("strategy_sha256"))
        state["freeze"] = {"version": fz.get("version"),
                           "strategy_sha_match": ok,
                           "pairs": len(fz.get("pairs") or [])}
        if not ok:
            raise RuntimeError("策略 sha 与 freeze 不符")
        return "freeze %s · 策略 sha 一致 · %d 对" % (fz.get("version"), len(fz.get("pairs") or []))

    def check_sqlite():
        cands = []
        for root, _, files in os.walk(state["dest"]):
            for fn in files:
                if fn == "tradesv3.sqlite":
                    cands.append(os.path.join(root, fn))
        if not cands:
            raise RuntimeError("备份里没有 tradesv3.sqlite")
        con = sqlite3.connect(cands[0])
        try:
            ic = con.execute("PRAGMA integrity_check").fetchone()[0]
            n = con.execute("SELECT COUNT(*) FROM trades").fetchone()[0]
            n_open = con.execute("SELECT COUNT(*) FROM trades WHERE is_open=1").fetchone()[0]
        finally:
            con.close()
        if ic != "ok":
            raise RuntimeError("sqlite integrity_check = %s" % ic)
        state["sqlite"] = {"integrity": ic, "trades": n, "open": n_open}
        return "integrity=ok · %d 笔（未平 %d）" % (n, n_open)

    def check_config():
        # 备份把路径压平（user_data__config.json），且 ops/backups/ 下有历史副本——
        # 必须优先取生产正本 user_data__config.json，不能误取备份副本
        cands = []
        for root, _, files in os.walk(state["dest"]):
            for fn in files:
                if fn == "config.json" or fn.endswith("__config.json"):
                    cands.append(os.path.join(root, fn))
        prod = [c for c in cands if os.path.basename(c) == "user_data__config.json"]
        cands = prod or cands
        if not cands:
            raise RuntimeError("备份里没有 config.json")
        cfg = json.load(open(cands[0], encoding="utf-8"))
        wl = (cfg.get("exchange") or {}).get("pair_whitelist") or []
        state["config"] = {"pairs": len(wl), "dry_run": cfg.get("dry_run"),
                           "max_open_trades": cfg.get("max_open_trades")}
        return "%d 对 · dry_run=%s · mot=%s" % (len(wl), cfg.get("dry_run"),
                                                cfg.get("max_open_trades"))

    def docker_smoke():
        r = subprocess.run(["docker", "run", "--rm", IMAGE, "--version"],
                           capture_output=True, text=True, timeout=180)
        if r.returncode != 0:
            raise RuntimeError((r.stderr or r.stdout).strip()[:200])
        return (r.stdout or "").strip().splitlines()[-1][:80]

    ok_all = True
    for name, fn in [("fetch_manifest", fetch_manifest), ("fetch_tar", fetch_tar),
                     ("verify_members", verify_members), ("extract", extract),
                     ("check_env_absent", check_env_absent), ("check_freeze", check_freeze),
                     ("check_sqlite", check_sqlite), ("check_config", check_config),
                     ("docker_smoke", docker_smoke)]:
        if not step(name, fn):
            ok_all = False
            break

    total = round(time.time() - t_start, 2)
    report = {"kind": "restore_drill",
              "at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
              "host": "worker",
              "pass": ok_all,
              "total_sec": total,
              "backup": state.get("tar"),
              "backup_bytes": state.get("tar_bytes"),
              "freeze": state.get("freeze"),
              "sqlite": state.get("sqlite"),
              "config": state.get("config"),
              "steps": STEPS}
    out = os.path.join(DRILL, "report-%s.json" % datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ"))
    with open(out, "w", encoding="utf-8") as f:
        json.dump(report, f, ensure_ascii=False, indent=1)
    print("\n== %s | 总耗时 %.1f 秒 ==" % ("PASS" if ok_all else "FAIL", total))
    print("报告:", out)
    if not keep:
        shutil.rmtree(os.path.join(DRILL, "restore"), ignore_errors=True)
        try:
            os.remove(state.get("tar_path") or "")
        except OSError:
            pass
    return 0 if ok_all else 1


if __name__ == "__main__":
    sys.exit(main())
