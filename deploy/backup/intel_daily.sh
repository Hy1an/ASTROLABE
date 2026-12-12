#!/bin/sh
# 情报模块每日任务（跑在 backup 上，通过 Worker API 唤起机器执行）
# v8：停止向用户直接推送情报正文，仅归档至策略层与 Hermes 汇总。
#   情报的去向改为：① PRIMARY reports/intel/ 归档；② brief_pack.intel → Hermes 晨报/提案。
#   保留：失败告警（无产物）、降级告警（评级/回传失败）——这是运维信号，不是情报内容。
# v7 (2026-11-14)：文本摘要撤除，并入 PRIMARY 晨报；保留全文 .md 按"高风险分节"条件推送。
# v6：TG 摘要带每通道前 2 条事件 + 全文 .md 文档。
# v5：对齐 s4 双输出改名 intel4→intel5。v4：nohup 整链 + 60s 轮询。
set -u
LOG=/root/worker-run/intel-cron.log
RUNOUT=/tmp/intel5-run.out
TAG=qwen35-2b
CHAIN='(./sync_ctx.sh || echo SYNC_FAILED) && ./run_daily.sh $TAG'
DISPATCH="cd /data/intel && : > /data/intel/run-manual.log && nohup sh -c '$CHAIN' >> /data/intel/run-manual.log 2>&1 & echo dispatched"
{
  echo "=== $(date -u +%FT%TZ) start"
  /usr/bin/python3 /root/worker-run/exec_once.py "$DISPATCH" 60 > "$RUNOUT"
  if ! grep -q dispatched "$RUNOUT"; then
    echo "=== dispatch not confirmed, retry once in 30s"
    sleep 30
    /usr/bin/python3 /root/worker-run/exec_once.py "$DISPATCH" 60 >> "$RUNOUT"
  fi
  cat "$RUNOUT"
  DAY=$(date -u +%F)
  DEGRADED=""
  i=0
  while [ "$i" -lt 15 ]; do
    sleep 60
    i=$((i+1))
    ST=$(/usr/bin/python3 /root/worker-run/exec_once.py "grep -qm1 '== 完成：' /data/intel/run-manual.log && echo DONE; tail -2 /data/intel/run-manual.log" 30)
    echo "poll$i: $(printf '%s' "$ST" | sed -n '/^=== STDOUT ===$/,$p' | tail -n +2 | tail -n1)"
    case "$ST" in
      *SCORE_FAILED*|*PUSH_FAILED*|*"score_rc=1"*|*"score_rc=2"*|*"push_rc=1"*) DEGRADED="yes" ;;
    esac
    case "$ST" in
      *DONE*|*PUSH_FAILED*) break ;;
    esac
  done
  if [ -n "$DEGRADED" ]; then
    echo "=== intel pipeline degraded (score/push failed)"
    /root/ft-notify.sh intel-degraded "情报流水线降级：事件评级或回传 PRIMARY 失败（请查 /data/intel/run-$DAY.log）" || true
  fi
  case "$ST" in
    *DONE*) echo "=== ok: report archived to PRIMARY (intel5-$TAG-$DAY.md); no user push by design" ;;
    *) echo "=== no report after $i polls"
       /root/ft-notify.sh intel-degraded "情报日报生成失败（15 分钟无产物，详见 /root/worker-run/intel-cron.log）" || true ;;
  esac
  echo "=== $(date -u +%FT%TZ) end"
} >> "$LOG" 2>&1
