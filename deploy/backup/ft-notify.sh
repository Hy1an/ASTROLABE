#!/bin/sh
# ft-notify.sh — BACKUP 统一告警出口（v7，2026-11-18 告警精简）。
# 用法：ft-notify.sh <tag> <message>
# 凭证读 /etc/ft-alert.env（600）。BACKUP 独立于 PRIMARY 直发 TG 的原因：PRIMARY 挂掉时正是最需要告警的时刻。
# v7 补齐了旧版缺的三件事（旧版无状态直发，发失败即永久静默）：
#   1) 6 小时去重：同一 tag + 归一化正文（数字抹平）只发一次，看门狗三振/恢复不会刷屏；
#   2) 本地落盘：/root/ft-notify.log 记录每次尝试，PRIMARY 侧查不到时这里有据；
#   3) 重试：失败隔 2 秒再试一次，两次都失败返回 1 并写日志。
# 消息格式统一为 "[tag] <hostname> | <message>"。调用方只传正文，
# 不要自己再拼 "[tag] host |"（旧版 primary-watch 拼过一次，TG 上出现双前缀）。
set -u
TAG="${1:-notify}"; MSG="${2:-}"
ENVF=/etc/ft-alert.env
LOGF=/root/ft-notify.log
STATE=/run/ft-notify.state
DEDUPE_SECONDS=21600

log() { echo "$(date -u +%FT%TZ) [${TAG}] $*" >> "${LOGF}" 2>/dev/null || true; }

TOKEN=""; CHAT=""
if [ -r "${ENVF}" ]; then
  TOKEN=$(sed -n 's/^TELEGRAM_BOT_TOKEN=//p' "${ENVF}" | head -1)
  CHAT=$(sed -n 's/^TELEGRAM_CHAT_ID=//p' "${ENVF}" | head -1)
fi
if [ -z "${TOKEN}" ] || [ -z "${CHAT}" ]; then
  log "no channel configured"
  echo "ft-notify: no channel configured"; exit 1
fi

# 指纹：数字抹平 + 空白折叠（与 PRIMARY 侧 alert.py 的 fingerprint 同口径）
FP=$(printf '%s|%s' "${TAG}" "${MSG}" | sed 's/[0-9][0-9]*/#/g' | tr -s ' \t' ' ' | md5sum | cut -d' ' -f1)
NOW=$(date +%s)
if [ -r "${STATE}" ]; then
  HIT=$(awk -v k="${FP}" -v now="${NOW}" -v win="${DEDUPE_SECONDS}" '$2==k && (now-$1)<win {print $1}' "${STATE}" 2>/dev/null | tail -1)
  if [ -n "${HIT:-}" ]; then
    log "suppressed duplicate (fp=${FP})"
    echo "suppressed"; exit 0
  fi
fi

try_send() {
  curl -s --max-time 15 -X POST "https://api.telegram.org/bot${TOKEN}/sendMessage" \
       --data-urlencode "chat_id=${CHAT}" \
       --data-urlencode "text=[${TAG}] $(hostname) | ${MSG}" >/dev/null 2>&1
}

if try_send || { sleep 2; try_send; }; then
  printf '%s %s\n' "${NOW}" "${FP}" >> "${STATE}"
  tail -n 200 "${STATE}" > "${STATE}.tmp" 2>/dev/null && mv "${STATE}.tmp" "${STATE}"
  log "sent: ${MSG}"
  echo "sent"
  exit 0
fi
log "FAILED to deliver: ${MSG}"
echo "ft-notify: send failed"
exit 1
