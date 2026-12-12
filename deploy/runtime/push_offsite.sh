#!/usr/bin/env bash
# 把最新引擎备份推到异地备份机（单机模式下若未配置 OFFSITE_DEST 则跳过）
# 由 ft-backup.service（备份链）以 root 调用；归档是 640 root，必须 root 执行。
set -u
[ -r /etc/ft-offsite.env ] && . /etc/ft-offsite.env
KEY="${OFFSITE_KEY:-/root/.ssh/ft_offsite_key}"
DEST="${OFFSITE_DEST:-}"

if [ -z "$DEST" ]; then
  echo "offsite skipped: OFFSITE_DEST not configured (single-node mode)"
  exit 0
fi

NEWEST=$(ls -1t /srv/backup/ft-dryrun/ft-dryrun-*.tar.gz 2>/dev/null | head -1)
[ -z "$NEWEST" ] && { echo "no archive"; exit 1; }

SIZE=$(stat -c %s "$NEWEST")
[ "$SIZE" -lt 4096 ] && { echo "archive too small ($SIZE), 疑似写了一半，跳过"; exit 1; }

scp -i "$KEY" -o StrictHostKeyChecking=accept-new -o ConnectTimeout=20 -o BatchMode=yes \
  "$NEWEST" "$NEWEST.manifest.json" "$DEST" || exit 1

echo "pushed $(basename "$NEWEST") ($SIZE bytes) -> $DEST"
