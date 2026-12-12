#!/usr/bin/env python3
"""按需唤醒 Worker 并执行任意一条命令（exec API），打印 stdout/stderr。

用法：exec_once.py "命令" [timeoutSeconds]
流程：查状态 → 未运行则 resume/start → 轮询到 running → exec。
跑完平台 30 分钟闲置自动关机。退出码 = exec 的 exitCode。

唤醒协议与 HTTP 客户端在 worker_client.py（三个 BACKUP 脚本共用一份）。
"""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from worker_client import Client, exec_cmd, load_env, log  # noqa: E402


def main():
    if len(sys.argv) < 2:
        log("usage: exec_once.py CMD [timeoutSeconds]")
        return 2
    cmd = sys.argv[1]
    tmo = int(sys.argv[2]) if len(sys.argv) > 2 else 600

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

    c, j = exec_cmd(cli, mid, cmd, tmo)
    log("exec http=%s exitCode=%s timedOut=%s" % (c, j.get("exitCode"), j.get("timedOut")))
    out = j.get("stdout") or ""
    if out:
        print("=== STDOUT ===")
        print(out)
    if j.get("stderr"):
        print("=== STDERR ===")
        print(str(j.get("stderr"))[:2000])
    return 0 if j.get("exitCode") == 0 else 1


if __name__ == "__main__":
    sys.exit(main())