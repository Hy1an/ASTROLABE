#!/usr/bin/env python3
"""每日唤醒 Worker 并跑一轮独立对账审计（对账本体在 Worker 侧）。

流程：查状态 → 未运行则 resume/start → 轮询到 running → exec API 直跑
/data/audit/audit_replica.py（拉 PRIMARY 最新备份、独立复算、结果 store 回 PRIMARY）。
跑完平台 30 分钟闲置自动关机。退出码：0=对账一致；1=对账差异或故障。

唤醒协议与 HTTP 客户端在 worker_client.py（audit_wake / exec_once / farm_wake 共用一份，
原来这段状态机被抄了三遍）。
"""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from worker_client import Client, exec_cmd, load_env, log  # noqa: E402

AUDIT_CMD = ("/usr/bin/python3 /data/audit/audit_replica.py 2>&1 && "
             "(/bin/bash /data/audit/rotate_logs.sh || true)")


def main():
    env = load_env()
    key = env.get("WORKER_API_KEY", "")
    if not key:
        log("missing WORKER_API_KEY")
        return 2
    cli = Client(key)
    mid = cli.resolve_machine(env)
    if not mid:
        log("cannot resolve machine id")
        return 2

    c, s = cli.get_state(mid)
    log("machine=%s state=%s" % (mid, s))
    ok, s = cli.wake(mid, state=s)
    if not ok:
        return 1

    c, j = exec_cmd(cli, mid, AUDIT_CMD, 180, http_timeout=210)
    out = (j.get("stdout") or "").strip().splitlines()
    log("exec http=%s exitCode=%s timedOut=%s" % (c, j.get("exitCode"), j.get("timedOut")))
    for line in out[-8:]:
        log("  " + line)
    if j.get("stderr"):
        log("  stderr: " + str(j.get("stderr"))[:200])
    return 0 if j.get("exitCode") == 0 else 1


if __name__ == "__main__":
    sys.exit(main())