#!/bin/sh
# primary-watch-backup（P0-1A，2026-11-11）：跑在 PRIMARY 上看 BACKUP，与 BACKUP 的 primary-watch 对称。
# BACKUP 承载告警链（primary-watch）、异地备份接收、Worker 夜间唤醒——它挂了这些
# 会一起静默消失，必须有人喊。判据（任一不过 = 不健康）：
#   1) backup:22 TCP 可达（网络层）；
#   2) /srv/backup/primary-ft 最新归档 ≤26h（备份链层：PRIMARY 每 6h 推一次，26h≈漏 4 轮）。
# 防抖：连续 3 次（约 30 分钟）才告警；恢复后发一条 recovery。
# 正本：primary:/root/primary-watch-backup.sh
set -u
[ -r /etc/ft-offsite.env ] && . /etc/ft-offsite.env
BACKUP_HOST="${BACKUP_HOST:-}"
OFFSITE_KEY="${OFFSITE_KEY:-/root/.ssh/ft_offsite_key}"
STATE=/srv/ft-dryrun/reports/primary-watch-backup.state
THRESH=3
ALERT="/usr/bin/python3 /srv/ft-dryrun/ops/alert.py"

if [ -z "$BACKUP_HOST" ]; then
  echo "primary-watch-backup skipped: BACKUP_HOST not configured (single-node mode)"
  exit 0
fi

send() { "$ALERT" primary-watch-backup "$1" >/dev/null 2>&1 || true; }

cnt=0; alerted=0
if [ -r "$STATE" ]; then
  read -r cnt alerted < "$STATE" 2>/dev/null || { cnt=0; alerted=0; }
fi
case "${cnt:-0}"   in ''|*[!0-9]*) cnt=0 ;; esac
case "${alerted:-0}" in ''|*[!0-9]*) alerted=0 ;; esac

tcp=0
timeout 8 bash -c "exec 3<>/dev/tcp/${BACKUP_HOST}/22" 2>/dev/null && tcp=1

age=-1
if [ "$tcp" = 1 ]; then
  age=$(ssh -i "$OFFSITE_KEY" -o BatchMode=yes -o ConnectTimeout=10 \
        -o StrictHostKeyChecking=accept-new "root@${BACKUP_HOST}" \
        'n=$(ls -1t /srv/backup/primary-ft/ft-dryrun-*.tar.gz 2>/dev/null | head -1); if [ -n "$n" ]; then echo $(( $(date +%s) - $(stat -c %Y "$n") )); else echo -1; fi' 2>/dev/null) || age=-1
  case "$age" in ''|*[!0-9]*) age=-1 ;; esac
fi

unhealthy=""
[ "$tcp" = 1 ] || unhealthy="backup:22 不可达"
if [ "$tcp" = 1 ] && [ "$age" -lt 0 ]; then
  unhealthy="primary-ft 最新归档读取失败（ssh 失败或目录空）"
elif [ "$tcp" = 1 ] && [ "$age" -ge 93600 ]; then
  unhealthy="primary-ft 最新归档 $((age/3600))h 未更新（>26h）"
fi

if [ -z "$unhealthy" ]; then
  echo "healthy tcp=1 age=$((age/3600))h"
  if [ "$alerted" = 1 ]; then
    send "primary-watch-backup recovery：backup 恢复（tcp ok，primary-ft 归档 $((age/3600))h 前）"
    echo "recovery sent"
  fi
  echo "0 0" > "$STATE"
  exit 0
fi

cnt=$((cnt + 1))
echo "unhealthy #${cnt}: ${unhealthy}"
if [ "$cnt" -ge "$THRESH" ] && [ "$alerted" = 0 ]; then
  send "primary-watch-backup：backup 疑似失联——${unhealthy}（连续 ${cnt} 次 ≈ $((cnt * 10)) 分钟）"
  echo "$cnt 1" > "$STATE"
  echo "alerted"
else
  echo "$cnt $alerted" > "$STATE"
fi
exit 0
