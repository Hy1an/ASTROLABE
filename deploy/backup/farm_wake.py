#!/usr/bin/env python3
"""每日唤醒 Worker 跑回测农场（任务分发在 PRIMARY /srv/ft-dryrun/farm/queue/）。

流程：查状态 → 未运行则 resume/start → 轮询到 running → exec API 以 nohup 脱离方式
启动 /data/farm/worker.py（队列空它自己秒退）→ BACKUP 每 4 分钟轮询 state.json 直到
status 不再是 running（轮询本身是保活：间隔远小于平台 30 分钟闲置挂起；即使中途
挂起，processesPreserved=true 让 worker 冻结后续跑）→ 最多等 110 分钟。

退出码：0=worker 正常收工且无失败任务（done/idle）；1=超时、故障、或 done 但
state.json 的 failed 列表非空（有任务失败必须看得见，不允许只报好看的指标）。

唤醒协议与 HTTP 客户端在 worker_client.py（三个 BACKUP 脚本共用一份）。
"""
import json
import os
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from worker_client import Client, exec_cmd, load_env, log  # noqa: E402

START_CMD = ("cd /data/farm && nohup python3 worker.py >> /data/farm/worker.log "
             "2>&1 & echo started")
STATE_CMD = "cat /data/farm/state.json 2>/dev/null || echo '{}'"
POLL_SEC = 240
MAX_MIN = 110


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

    c, j = exec_cmd(cli, mid, START_CMD, 45, http_timeout=60)
    log("start worker rc=%s out=%s err=%s" % (j.get("exitCode"), (j.get("stdout") or "").strip()[:60],
                                              (j.get("stderr") or "").strip()[:80]))

    deadline = time.monotonic() + MAX_MIN * 60
    last_phase = ""
    while time.monotonic() < deadline:
        time.sleep(POLL_SEC)
        c, j = exec_cmd(cli, mid, STATE_CMD, 45, http_timeout=60)
        out = j.get("stdout") or ""
        rc = j.get("exitCode")
        try:
            st = json.loads(out)
        except Exception:
            log("state unreadable rc=%s out=%s" % (rc, out[:80]))
            continue
        status, phase = st.get("status"), st.get("phase")
        if (status, phase) != last_phase:
            log("status=%s phase=%s task=%s done=%s left=%s"
                % (status, phase, st.get("task"), st.get("done"), st.get("left")))
            last_phase = (status, phase)
        if status == "done":
            log("worker finished: done=%s left=%s last_error=%s failed=%s"
                % (st.get("done"), st.get("left"), st.get("last_error"), st.get("failed")))
            return 1 if st.get("failed") else 0
        if status == "idle":
            log("queue empty, nothing to do")
            return 0
        if status == "error":
            log("worker error: %s" % st.get("last_error"))
            return 1
    log("timeout waiting worker after %d min (still running)" % MAX_MIN)
    return 1


if __name__ == "__main__":
    sys.exit(main())