#!/usr/bin/env python3
"""主机状态快照（每小时由 ft-cycle 调用，喂给 Hermes 沙箱只读）。

只收集非敏感信息：容器状态、磁盘、内存、关键 timer、hermes gateway、selfcheck 结论。
输出 reports/host_snapshot.json（0644）。永不致命：快照失败只打印，退出码 0，
不阻断 cycle 链。红线：本脚本不含任何密钥，也不读 .env/config.json。
"""
import json
import os
import shutil
import subprocess
import time

ROOT = "/srv/ft-dryrun"
OUT = os.path.join(ROOT, "reports", "host_snapshot.json")


def run(cmd, timeout=30):
    try:
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
        return (r.returncode, (r.stdout or "").strip())
    except Exception as e:  # 快照不致命
        return (1, f"{type(e).__name__}: {e}")


def main():
    snap = {"generated_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())}

    # 容器全貌（含非 ft 的，agent 看得到整台机器的容器状态）
    rc, out = run(["/usr/bin/docker", "ps", "--format", "{{.Names}}\t{{.Status}}"])
    snap["containers"] = [
        {"name": n, "status": s}
        for n, s in (ln.split("\t", 1) for ln in out.splitlines() if "\t" in ln)
    ]
    engine = next((c for c in snap["containers"] if c["name"] == "ft-dryrun"), {})
    snap["engine_status"] = engine.get("status", "missing")

    # 磁盘 / 内存 / uptime
    du_root = shutil.disk_usage("/")
    du_srv = shutil.disk_usage("/srv")
    snap["disk"] = {
        "root_used_pct": round(du_root.used / du_root.total * 100, 1),
        "srv_used_pct": round(du_srv.used / du_srv.total * 100, 1),
        "srv_free_gb": round(du_srv.free / 2 ** 30, 1),
    }
    mi = {}
    for ln in open("/proc/meminfo"):
        k, v = ln.split(":", 1)
        mi[k] = int(v.strip().split()[0])
    snap["memory"] = {
        "available_mb": round(mi["MemAvailable"] / 1024),
        "total_mb": round(mi["MemTotal"] / 1024),
    }
    snap["uptime_days"] = round(float(open("/proc/uptime").read().split()[0]) / 86400, 2)

    # 关键 timer 排程 + hermes gateway 状态
    rc, out = run(["systemctl", "list-timers", "ft-cycle.timer", "ft-backup.timer",
                   "ft-daily.timer", "--no-pager"])
    snap["timers_text"] = out[:2000] if rc == 0 else None
    rc, out = run(["systemctl", "--user", "is-active", "hermes-gateway"])
    snap["hermes_gateway"] = out or "unknown"

    # selfcheck 结论（退出码 + 末行；每小时顺带体检一次）
    rc, out = run(["/usr/bin/python3", os.path.join(ROOT, "ops", "selfcheck.py")], 90)
    snap["selfcheck_rc"] = rc
    snap["selfcheck_last_line"] = out.splitlines()[-1][:500] if out else ""

    tmp = OUT + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(snap, f, ensure_ascii=False, indent=1)
    os.chmod(tmp, 0o644)
    os.replace(tmp, OUT)
    print("host_snapshot written:", OUT)


if __name__ == "__main__":
    main()
