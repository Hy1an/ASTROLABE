#!/bin/sh
# Worker 每日夜间例程（2026-11-11 OPS-8：合并 audit 21:20 + farm 22:10 两次唤醒为一次）。
# 一次唤醒内先跑对账审计再跑农场；对账失败不阻断农场（农场队列空时约 5 分钟自退）。
# FARM-CADENCE（2026-11-25）：农场结果已连续多月 0 采纳（trial_ledger N=27、六条提频路径全证否），
#   队列任务无 TTL，等待不会丢 → 农场降为每周日一次 + 按需触发（对账仍每日跑，唤醒次数不变）。
# 告警（v7，2026-11-18）：对账与农场两处失败**合并成一条** TG —— 旧版每个失败各发一条，
# 同一次唤醒里两个环节都挂就会连响两条；农场失败无别处兜底，所以仍然必须发。
set -u
RC=0
FAILS=""
LOG() { echo "[$(date '+%F %T')] $*"; }

# P0-2（2026-11-11）：primary-ft 归档轮换，保留 30 天（primary 每 6h 推 1 包，30 天约 120 包）。
find /srv/backup/primary-ft -name 'ft-dryrun-*.tar.gz' -mtime +30 -delete 2>/dev/null || true
find /srv/backup/primary-ft -name 'ft-dryrun-*.tar.gz.manifest.json' -mtime +30 -delete 2>/dev/null || true

# OPS-13（2026-11-12）：例行日志轮换（单文件 >1MB 时截尾保留最后 512KB）。
for lf in /root/worker-run/*.log; do
  [ -f "${lf}" ] || continue
  sz=$(stat -c %s "${lf}" 2>/dev/null || echo 0)
  if [ "${sz}" -gt 1048576 ]; then
    tail -c 524288 "${lf}" > "${lf}.tmp" && mv "${lf}.tmp" "${lf}"
    LOG "rotated ${lf} (${sz}B -> tail 512KB)"
  fi
done

LOG "nightly: audit round start"
if /usr/bin/python3 /root/worker-run/audit_wake.py; then
  LOG "audit rc=0"
else
  rc=$?
  LOG "audit rc=${rc} (continue to farm)"
  RC=1
  FAILS="${FAILS}；对账审计失败 rc=${rc}（对账结果另有 PRIMARY 的 replica-stale 兜底；农场继续）"
fi

LOG "nightly: farm round start"
# 农场口径：weekly=每周日跑一次（默认）；daily=恢复每晚；按需=创建 /root/worker-run/farm-now（跑完自删）。
FARM_DUE=0
case "${FARM_CADENCE:-weekly}" in
  daily) FARM_DUE=1 ;;
  weekly) [ "$(date +%u)" = "7" ] && FARM_DUE=1 ;;   # 7=周日（主机本地时区 CST）
  *) FARM_DUE=0 ;;
esac
if [ -f /root/worker-run/farm-now ]; then
  FARM_DUE=1
  LOG "farm: on-demand flag found"
fi
if [ "${FARM_DUE}" -eq 1 ]; then
  rm -f /root/worker-run/farm-now
  if /usr/bin/python3 /root/worker-run/farm_wake.py; then
    LOG "farm rc=0"
  else
    rc=$?
    LOG "farm rc=${rc}"
    RC=1
    FAILS="${FAILS}；回测农场失败 rc=${rc}（结果未回传；查 Worker /data/farm/worker.log 与 state.json）"
  fi
else
  LOG "farm skipped (cadence=${FARM_CADENCE:-weekly}; queue 任务无 TTL，等待不丢)"
fi

if [ -n "${FAILS}" ]; then
  # 去掉开头的分号分隔符，整段只发一条
  /root/ft-notify.sh nightly "$(printf '%s' "${FAILS}" | sed 's/^；//')"
fi

LOG "nightly done (rc=${RC})"
exit "${RC}"
