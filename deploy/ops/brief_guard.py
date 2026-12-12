#!/usr/bin/env python3
"""晨报送达守卫（09:45 CST，ft-brief-guard.timer）。

背景：每日晨报由 Hermes cron（astrolabe-morning-brief，09:05 CST）单轨发送。
digest.py 在 08:50 只能判断"通道是否健康"，判断不了"今天这条到底发出来没有"；
Hermes 若没跑、跑错或投递失败，用户当天就收不到晨报，而他无法区分"没事"和"晨报丢了"。

本脚本在 09:45 复核一遍：
  - 今天（Asia/Shanghai）是否已经跑过、状态是否 ok、是否投递失败、job 是否被暂停；
  - 只要不满足，就跑 digest.py --force 把结构化兜底摘要发出去（含提案/队列信息），
    并把原因写进 reports/brief_guard.json，供次日晨报与 webui 查看。
健康时不发任何消息 —— 保持"每天最多一条晨报"的约定。

用法：brief_guard.py [--dry]
退出码：0 健康或兜底已发出；1 兜底也发不出去（会进整点 drain 重试）
"""
import json
import os
import subprocess
import sys
from datetime import datetime, timedelta, timezone

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = "/srv/ft-dryrun"
OUT = os.path.join(ROOT, "reports", "brief_guard.json")
JOBS = os.environ.get("HERMES_JOBS_FILE", "/root/.hermes/cron/jobs.json")
CST = timezone(timedelta(hours=8))
BRIEF_NAME = "astrolabe-morning-brief"


def _load_brief():
    try:
        with open(JOBS, "r", encoding="utf-8") as f:
            data = json.load(f)
    except (OSError, ValueError) as exc:
        return None, "jobs_json_unreadable:%s" % str(exc)[:80]
    job = next((j for j in (data.get("jobs") or []) if j.get("name") == BRIEF_NAME), None)
    if job is None:
        return None, "morning_brief_missing"
    return job, ""


def check(now=None):
    job, err = _load_brief()
    if job is None:
        return False, err, {}
    now = now or datetime.now(CST)
    detail = {
        "enabled": job.get("enabled"),
        "state": job.get("state"),
        "last_run_at": job.get("last_run_at"),
        "last_status": job.get("last_status"),
        "last_delivery_error": job.get("last_delivery_error"),
        "deliver": job.get("deliver"),
    }
    if job.get("enabled") is False:
        return False, "morning_brief_paused", detail
    if job.get("state") == "running":
        return True, "morning_brief_running", detail
    raw = job.get("last_run_at") or ""
    try:
        last = datetime.fromisoformat(raw)
    except (ValueError, TypeError):
        return False, "morning_brief_never_ran", detail
    if last.tzinfo is None:
        last = last.replace(tzinfo=CST)
    if last.astimezone(CST).date() != now.date():
        return False, "morning_brief_not_run_today", detail
    if job.get("last_status") not in ("ok", "delivered", "success", "completed"):
        return False, "morning_brief_status_%s" % (job.get("last_status") or "unknown"), detail
    if job.get("last_delivery_error"):
        return False, "morning_brief_delivery_error", detail
    return True, "ok", detail


def main():
    args = sys.argv[1:]
    ok, reason, detail = check()
    payload = {"at": datetime.now(timezone.utc).isoformat(), "ok": ok, "reason": reason, "job": detail}
    try:
        os.makedirs(os.path.dirname(OUT), exist_ok=True)
        tmp = OUT + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(payload, f, ensure_ascii=False, indent=1)
        os.replace(tmp, OUT)
    except OSError:
        pass
    if ok:
        print("brief_guard: ok (%s)" % reason)
        return 0
    print("brief_guard: %s -> 发兜底摘要" % reason)
    if "--dry" in args:
        return 0
    rc = subprocess.run([sys.executable, os.path.join(HERE, "digest.py"), "--force"],
                        capture_output=True, text=True, timeout=300)
    out = (rc.stdout or "").strip().splitlines()
    if out:
        print(out[-1][:200])
    return 0 if rc.returncode == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
