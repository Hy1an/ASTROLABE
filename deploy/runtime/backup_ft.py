#!/usr/bin/env python3
"""freqtrade dry-run 状态的一致性备份。

只做一件事：把"坏了就重建不出来"的东西打包到本机第二位置，并留 manifest。
不解决整机故障（异地副本需另给目标），但解决误删、误改、升级回滚。

包含：
  - tradesv3.sqlite（用 sqlite3 在线 backup API 取一致性快照，非 cp）
  - user_data/reports/（decisions.jsonl / audit.jsonl / suspects.jsonl / p5_status.json 等）
  - freeze.json / config.json / 策略源码 / 测试 / ops
  - manifest 里写每个成员的 sha256 与条目数，恢复后可直接核对

保留 14 天。用法：python3 /srv/research/backup_ft.py [--dry-run]
"""
import datetime as dt
import hashlib
import json
import os
import shutil
import sqlite3
import subprocess
import sys
import tarfile
import tempfile

SRC = "/srv/ft-dryrun"
DST = "/srv/backup/ft-dryrun"
KEEP_DAYS = 14
DB = os.path.join(SRC, "user_data/tradesv3.sqlite")
AGE_RECIPIENT_FILE = "/etc/ft-backup-age.pub"

DIRS = ["user_data/reports", "user_data/strategies", "user_data/tests", "ops"]
# ft-agent：代码 + 规则单测 + 运行状态（不含日志，不含 /etc/ft-agent.env 里的密钥）
EXTRA_DIRS = ["/srv/ft-agent/state", "/srv/ft-agent/out", "/srv/ft-agent/tests"]
EXTRA_FILES = ["/srv/ft-agent/agent.py"]
# 安全底线：严禁将含 API/Telegram 凭证的 .env 打入备份归档与 manifest
FILES = [
    "freeze.json",
    "user_data/config.json",
    "user_data/strategies/EmaBreakout.py",
]


def sha256_file(p):
    h = hashlib.sha256()
    with open(p, "rb") as f:
        for b in iter(lambda: f.read(65536), b""):
            h.update(b)
    return h.hexdigest()


def snapshot_db(dest, db_path=None):
    """sqlite 在线备份：源库只读打开，避免备份出半个事务。"""
    dbp = db_path or DB
    if not os.path.exists(dbp):
        return None
    src = sqlite3.connect(f"file:{dbp}?mode=ro", uri=True)
    out = sqlite3.connect(dest)
    try:
        with out:
            src.backup(out)
    finally:
        src.close()
        out.close()
    return dest


def run_backup(dry=False, src_dir=None, dst_dir=None, db_path=None, age_recipient_file=None, include_extras=True):
    src_root = src_dir or SRC
    dst_root = dst_dir or DST
    dbp = db_path or os.path.join(src_root, "user_data/tradesv3.sqlite")
    age_pub = age_recipient_file or os.environ.get("BACKUP_AGE_RECIPIENT_FILE") or AGE_RECIPIENT_FILE

    os.makedirs(dst_root, exist_ok=True)
    ts = dt.datetime.now(dt.timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    work = tempfile.mkdtemp(prefix="ftbak-")
    stage = os.path.join(work, "payload")
    os.makedirs(stage)
    manifest = {
        "created_at": ts,
        "source": src_root,
        "env_excluded": True,
        "members": {},
        "counts": {},
    }

    try:
        dbcopy = os.path.join(stage, "tradesv3.sqlite")
        if snapshot_db(dbcopy, db_path=dbp):
            manifest["members"]["tradesv3.sqlite"] = sha256_file(dbcopy)
            con = sqlite3.connect(f"file:{dbcopy}?mode=ro", uri=True)
            try:
                manifest["counts"]["trades"] = con.execute(
                    "select count(*) from trades").fetchone()[0]
                manifest["counts"]["orders"] = con.execute(
                    "select count(*) from orders").fetchone()[0]
            except sqlite3.Error as e:
                manifest["counts"]["db_error"] = str(e)
            finally:
                con.close()

        for rel in DIRS:
            s = os.path.join(src_root, rel)
            if not os.path.isdir(s):
                continue
            d = os.path.join(stage, rel.replace("/", "__"))
            shutil.copytree(s, d, ignore=shutil.ignore_patterns("__pycache__", "*.pyc"))

        for rel in FILES:
            if os.path.basename(rel) == ".env":
                continue
            s = os.path.join(src_root, rel)
            if not os.path.isfile(s):
                continue
            name = rel.replace("/", "__")
            shutil.copy2(s, os.path.join(stage, name))
            manifest["members"][rel] = sha256_file(s)

        if include_extras:
            # ft-agent（绝对路径）：代码 + 状态 + 单测
            for src_dir_item in EXTRA_DIRS:
                if not os.path.isdir(src_dir_item):
                    continue
                name = "ft-agent" + src_dir_item.replace("/srv/ft-agent", "").replace("/", "__")
                d = os.path.join(stage, name.strip("_") or "ft-agent")
                shutil.copytree(src_dir_item, d, ignore=shutil.ignore_patterns("__pycache__", "*.pyc", "*.log"))
                manifest.setdefault("extra", []).append(src_dir_item)
            for src_file in EXTRA_FILES:
                if not os.path.isfile(src_file):
                    continue
                name = "ft-agent__" + os.path.basename(src_file)
                shutil.copy2(src_file, os.path.join(stage, name))
                manifest["members"][src_file] = sha256_file(src_file)

        led = os.path.join(src_root, "user_data/reports/decisions.jsonl")
        if os.path.isfile(led):
            with open(led, "rb") as f:
                manifest["counts"]["decisions_lines"] = sum(1 for _ in f)

        out = os.path.join(dst_root, f"ft-dryrun-{ts}.tar.gz")
        if dry:
            print(json.dumps(manifest, ensure_ascii=False, indent=1))
            print(f"[dry-run] would write {out}")
            return 0
        with tarfile.open(out, "w:gz") as tar:
            tar.add(stage, arcname=".")
        manifest["archive_sha256"] = sha256_file(out)

        # 可选 age 公钥加密备份：环境配备 age 与公钥时额外输出 .tar.gz.age
        age_bin = shutil.which("age")
        if age_bin and age_pub and os.path.isfile(age_pub):
            age_out = out + ".age"
            subprocess.run([age_bin, "-R", age_pub, "-o", age_out, out], check=True)
            manifest["age_encrypted"] = os.path.basename(age_out)
            manifest["age_sha256"] = sha256_file(age_out)
            try:
                os.chmod(age_out, 0o640)
            except OSError:
                pass

        mpath = out + ".manifest.json"
        with open(mpath, "w", encoding="utf-8") as f:
            json.dump(manifest, f, ensure_ascii=False, indent=1)
        # /srv/backup/ft-dryrun 目录属组已切为 audit-replica (2750 root:audit-replica)；
        # 归档不再包含 .env，0640 即可供 serve_backup.py 读取且无需让 audit-replica 留在 root 组
        try:
            os.chmod(mpath, 0o640)
            os.chmod(out, 0o640)
        except OSError:
            pass

        cutoff = dt.datetime.now(dt.timezone.utc) - dt.timedelta(days=KEEP_DAYS)
        removed = 0
        for n in os.listdir(dst_root):
            p = os.path.join(dst_root, n)
            if not n.startswith("ft-dryrun-"):
                continue
            m = dt.datetime.fromtimestamp(os.path.getmtime(p), dt.timezone.utc)
            if m < cutoff:
                os.remove(p)
                removed += 1

        print(json.dumps({
            "ok": True, "archive": out, "bytes": os.path.getsize(out),
            "sha256": manifest["archive_sha256"], "env_excluded": True,
            "counts": manifest["counts"], "pruned": removed,
        }, ensure_ascii=False))
        return 0
    finally:
        shutil.rmtree(work, ignore_errors=True)


def main():
    dry = "--dry-run" in sys.argv
    return run_backup(dry=dry)


if __name__ == "__main__":
    sys.exit(main())
