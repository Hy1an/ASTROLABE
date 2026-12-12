#!/bin/sh
# ft-pulse —— 统一高频轻量脉搏守卫（每 5 分钟）：
#   1. live_status.py          （每 5 分钟刷新 reports/live_status.json）
#   2. budget_guard.py --alert （每 15 分钟节流刷新 LLM 预算状态与告警）
#   3. hermes_wake.py --once   （每 5 分钟检查 critical 唤醒队列，内有 flock + 4次/时限流）
# 使用 /run/lock/ft-pulse.lock 防重入，避免前一次 hermes_wake 较慢时与下一拍互相踩踏。
set -u

LOCK_FILE="/run/lock/ft-pulse.lock"
mkdir -p /run/lock
exec 9>"$LOCK_FILE"
flock -n 9 || exit 0

WORST=0
LOG() { echo "[$(date -u +%FT%TZ)] $*"; }
step() {
  name="$1"; shift
  if "$@"; then
    :
  else
    rc=$?
    LOG "pulse $name rc=$rc (continue)"
    [ "$rc" -gt "$WORST" ] && WORST=$rc
  fi
}

cd /srv/ft-dryrun || exit 1
step live-status /usr/bin/python3 /srv/ft-dryrun/ops/live_status.py

STAMP="/run/ft-budget-guard.stamp"
NOW=$(date +%s)
LAST=0
[ -f "$STAMP" ] && LAST=$(cat "$STAMP" 2>/dev/null || echo 0)
case "$LAST" in ''|*[!0-9]*) LAST=0 ;; esac
if [ $((NOW - LAST)) -ge 840 ]; then
  step budget-guard /usr/bin/python3 /srv/ft-dryrun/ops/budget_guard.py --alert
  echo "$NOW" > "$STAMP" 2>/dev/null || true
fi

step hermes-wake /usr/bin/python3 /srv/ft-dryrun/ops/hermes_wake.py --once
exit "$WORST"
