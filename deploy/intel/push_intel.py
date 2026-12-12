#!/usr/bin/env python3
"""把当日情报日报经受限 SSH 推回 PRIMARY 归档（serve_backup.py 的 store_intel 动作）。
用法: push_intel.py /data/intel/reports/intel5-<tag>-<day>.md|.json
退出码: 0=已归档; 1=失败（不致命，调用方记 PUSH_FAILED 即可，本地文件不受影响）。
"""
import base64
import json
import os
import subprocess
import sys

PRIMARY_HOST = os.environ.get("PRIMARY_HOST", "").strip()
SSH = ["sudo", "-n", "ssh", "-i", "/data/.ssh/audit_key",
       "-o", "UserKnownHostsFile=/data/.ssh/known_hosts_audit",
       "-o", "BatchMode=yes", "-o", "ConnectTimeout=15",
       "audit-replica@" + PRIMARY_HOST]
BENIGN_STDERR = ("Pseudo-terminal", "Permanently added")


def main():
    if not PRIMARY_HOST:
        print("PUSH_FAILED: PRIMARY_HOST not configured", file=sys.stderr)
        return 1
    path = sys.argv[1]
    raw = open(path, "rb").read()
    if len(raw) > 262144:
        print("PUSH_FAILED: too large", file=sys.stderr)
        return 1
    req = json.dumps({"action": "store_intel", "name": os.path.basename(path),
                      "data": base64.b64encode(raw).decode("ascii")}).encode()
    r = subprocess.run(SSH, input=req, capture_output=True, timeout=60)
    out = r.stdout.decode("utf-8", "replace").strip()
    err = r.stderr.decode("utf-8", "replace").strip()
    err = "\n".join(l for l in err.splitlines()
                    if not any(b in l for b in BENIGN_STDERR))
    if r.returncode != 0 or "stored" not in out:
        print("PUSH_FAILED rc=%s out=%s err=%s" % (r.returncode, out[:120], err[:160]),
              file=sys.stderr)
        return 1
    print("archived %s (%dB) -> primary:reports/intel/%s" % (os.path.basename(path), len(raw),
                                                        os.path.basename(path)))
    return 0


if __name__ == "__main__":
    sys.exit(main())
