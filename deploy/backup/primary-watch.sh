#!/bin/sh
# primary 看门狗（跑在 backup 上）：primary 是唯一有状态的机器，它挂了必须有人喊。
# 判据三条，任一成立即"不健康"：
#   1) IPv6 ping 不通；
#   2) /srv/backup/primary-ft 最新归档超过 9 小时（primary 每 6 小时推一次，漏两轮即异常）；
#   3) 最新归档里的每日摘要心跳，**相对该归档自身的时间**超过 26 小时（P1-4）。
#      为什么相对归档而不是相对现在：摘要是每天 01:00 UTC 写、归档每 6 小时推一次，
#      所以归档里的摘要天生比"现在"旧 0~24h+相位。按"现在"算会每天误报约 3 小时
#      （2026-11-11 实测：12:10 CST 误报"摘要 29 小时未更新"，实际 primary 当天摘要正常）。
#      改成 (归档mtime - 摘要at)：正常最大约 23.7h（00:40 归档带前一天 01:00 摘要），
#      漏发一次摘要则立刻变 29.7h —— 26h 阈值两边都留足余量。
#      备份链死了判据 2 会先响，所以判据 3 专抓"备份活着、摘要断了"。
# 防抖：连续 3 次（约 30 分钟）才告警；恢复后发一条 recovery。
# 发送（2026-11-12 OPS-14）：统一走 /root/ft-notify.sh（凭证 600 的 /etc/ft-alert.env）。
# v7（2026-11-18）：只传正文 —— ft-notify.sh 已统一拼 "[tag] host |"，旧版在这里又拼了一次
# "[primary-watch] ${HOST} |"，TG 上因此出现双前缀。
set -u
[ -r /etc/ft-watch.env ] && . /etc/ft-watch.env
PRIMARY_HOST="${PRIMARY_HOST:-}"
CNT="/run/primary-watch.fail"
FLAG="/run/primary-watch.alerted"
THRESH=3
HOST=$(hostname)

if [ -z "$PRIMARY_HOST" ]; then
  echo "primary-watch skipped: PRIMARY_HOST not configured"
  exit 0
fi

send() {
  /root/ft-notify.sh primary-watch "$1"
}

now=$(date +%s)

ping_ok=0
if ping -6 -c1 -W3 "$PRIMARY_HOST" >/dev/null 2>&1 || ping6 -c1 -W3 "$PRIMARY_HOST" >/dev/null 2>&1; then
  ping_ok=1
fi

newest=$(ls -1t /srv/backup/primary-ft/*.tar.gz 2>/dev/null | head -1)
backup_age_h="none"
digest_age_h="none"
digest_abs_h="none"
if [ -n "$newest" ]; then
  mt=$(stat -c %Y "$newest")
  backup_age_h=$(( (now - mt) / 3600 ))
  # 判据 3：从最新归档里取每日摘要心跳（backup_ft 把 user_data/reports 拍平为 user_data__reports）
  hb=$(tar -xzOf "$newest" --wildcards '*user_data__reports/digest_last.json' 2>/dev/null | head -1)
  if [ -n "$hb" ]; then
    at=$(printf '%s' "$hb" | sed -n 's/.*"at"[[:space:]]*:[[:space:]]*"\([^"]*\)".*/\1/p' | head -1)
    if [ -n "$at" ]; then
      at_ep=$(date -d "$at" +%s 2>/dev/null || echo 0)
      if [ "$at_ep" -gt 0 ] 2>/dev/null; then
        digest_age_h=$(( (mt - at_ep) / 3600 ))
        if [ "$digest_age_h" -lt 0 ]; then digest_age_h=0; fi
        digest_abs_h=$(( (now - at_ep) / 3600 ))
      fi
    fi
  fi
fi

healthy=1
reason=""
if [ "$ping_ok" != "1" ]; then healthy=0; reason="IPv6 ping 不通"; fi
if [ "$backup_age_h" = "none" ] || [ "$backup_age_h" -gt 9 ]; then
  healthy=0
  reason="${reason:+$reason; }最新备份 ${backup_age_h} 小时前"
fi
if [ "$digest_age_h" = "none" ] || [ "$digest_age_h" -gt 26 ]; then
  healthy=0
  if [ "$digest_age_h" = "none" ]; then
    reason="${reason:+$reason; }每日摘要心跳缺失"
  else
    reason="${reason:+$reason; }摘要比最新归档旧 ${digest_age_h} 小时（应 ≤26）"
  fi
fi

cnt=0; [ -r "$CNT" ] && cnt=$(cat "$CNT" 2>/dev/null || echo 0)
case "$cnt" in ''|*[!0-9]*) cnt=0 ;; esac

if [ "$healthy" = "1" ]; then
  echo 0 > "$CNT"
  if [ -r "$FLAG" ]; then
    send "primary 已恢复（ping ok，备份 ${backup_age_h}h，摘要相对归档 ${digest_age_h}h，绝对 ${digest_abs_h}h）"
    rm -f "$FLAG"
  fi
  echo "healthy ping=$ping_ok backup=${backup_age_h}h digest_rel=${digest_age_h}h digest_abs=${digest_abs_h}h"
  exit 0
fi

cnt=$((cnt + 1)); echo "$cnt" > "$CNT"
echo "unhealthy #${cnt} ping=$ping_ok backup=${backup_age_h}h digest_rel=${digest_age_h}h digest_abs=${digest_abs_h}h reason=${reason}"
if [ "$cnt" -ge "$THRESH" ] && [ ! -r "$FLAG" ]; then
  if send "primary 可能已失联：${reason}（连续 ${cnt} 次，约 $((cnt*10)) 分钟）"; then
    : > "$FLAG"
  fi
fi
exit 0