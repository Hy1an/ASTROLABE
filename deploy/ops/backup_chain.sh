#!/bin/sh
# 备份链（2026-11-11 OPS-10：把 ft-backup + ft-offsite 两个 6 小时 timer 合成一条链）。
# 为什么合：offsite 推的就是 backup 刚打的那个包，原来隔 20 分钟各跑一次，
#   既多一次唤醒，又存在「backup 失败、offsite 把旧包推上去」掩盖故障的窗口。
# 语义：backup 成功才 push（失败就停在本地，让 backup 的 primary-watch 备份年龄判据报警）；
#   push 失败则由下一步 6 小时后重试，不影响本地归档。
# 用法：backup_chain.sh [--no-push]   （--no-push 仅用于验证备份环节）
set -u
LOG() { echo "[$(date -u +%FT%TZ)] $*"; }

LOG "backup start"
CHAIN_RC=0
if /usr/bin/python3 /srv/research/backup_ft.py; then
  LOG "backup rc=0"
else
  CHAIN_RC=$?
  LOG "backup rc=$CHAIN_RC -> 跳过 offsite（不推送旧包，让看门狗报警）"
fi

if [ "$CHAIN_RC" -eq 0 ]; then
  case "${1:-}" in
    --no-push) LOG "offsite skipped (--no-push)" ;;
    *)
      LOG "offsite start"
      if /srv/research/push_offsite.sh; then
        LOG "offsite rc=0"
      else
        CHAIN_RC=$?
        LOG "offsite rc=$CHAIN_RC（本地归档已生成，6 小时后重试）"
      fi
      ;;
  esac
fi

[ "$CHAIN_RC" -eq 0 ] && LOG "backup chain done"
exit "$CHAIN_RC"
