#!/usr/bin/env bash
# 情报模块每日流水线：采集 -> 事件流 -> 日报
# 用法：./run_daily.sh [模型标签]
# 产物：events/{events,digest,stats}-YYYY-MM-DD.*  与  reports/intel5-<tag>-YYYY-MM-DD.{md,json}
set -euo pipefail
cd /data/intel

TAG="${1:-qwen35-2b}"
DAY="$(date -u +%F)"
PREV="$(date -u -d yesterday +%F)"
LOG="/data/intel/run-$DAY.log"

# 预检：模型缺失时立刻失败并说明原因，而不是让 s1 去联网探测挂死 15 分钟
# （2026-11-16/17 事故：/data/intel/hf 被删 → s1 连 huggingface.co 超时 → 全链中止）
[ -d /data/intel/hf/bge-m3-snap ] || { echo "== FATAL: bge-m3 snapshot missing (/data/intel/hf/bge-m3-snap)" | tee -a "$LOG"; exit 3; }
[ -f /data/intel/models/Qwen3.5-2B-Q4_K_M.gguf ] || { echo "== FATAL: Qwen3.5-2B model missing" | tee -a "$LOG"; exit 3; }

echo "== [1/4] 采集 $DAY" | tee -a "$LOG"
timeout 300 ./venv/bin/python collect.py --out /data/intel/corpus >>"$LOG" 2>&1

echo "== [2/4] 事件流" | tee -a "$LOG"
timeout 600 ./venv/bin/python s1.py --corpus "/data/intel/corpus/$DAY.jsonl" >>"$LOG" 2>&1

echo "== [3/4] 日报" | tee -a "$LOG"
timeout 600 ./venv/bin/python s4.py --tag "$TAG" --digest "/data/intel/events/digest-$DAY.jsonl" >>"$LOG" 2>&1

echo "== [4/4] 归档到 PRIMARY" | tee -a "$LOG"
PUSH_RC=0
./venv/bin/python push_intel.py "/data/intel/reports/intel5-$TAG-$DAY.md" >>"$LOG" 2>&1 || PUSH_RC=1
./venv/bin/python push_intel.py "/data/intel/reports/intel5-$TAG-$DAY.json" >>"$LOG" 2>&1 || PUSH_RC=1
if [ -f "/data/intel/reports/scores-$TAG-$DAY.json" ]; then
  ./venv/bin/python push_intel.py "/data/intel/reports/scores-$TAG-$DAY.json" >>"$LOG" 2>&1 || PUSH_RC=1
fi
if [ -f "/data/intel/reports/eval-$PREV.json" ]; then
  ./venv/bin/python push_intel.py "/data/intel/reports/eval-$PREV.json" >>"$LOG" 2>&1 || PUSH_RC=1
fi
[ "$PUSH_RC" -eq 0 ] || echo "PUSH_FAILED" | tee -a "$LOG"

# 留存策略（2026-11-20 调整）：语料与事件保留 365 天——它们是日后唯一能回测"情报信号"的原料，
# 删了就再也拿不回来（历史新闻不可回溯）。体积很小：语料 ~420KB/天 → 一年约 155MB。
# 运行日志仍保留 30 天。
find /data/intel/corpus /data/intel/events -type f -mtime +365 -delete 2>/dev/null || true
find /data/intel -maxdepth 1 -name 'run-*.log' -mtime +30 -delete 2>/dev/null || true

echo "== 完成：/data/intel/reports/intel5-$TAG-$DAY.md (push_rc=$PUSH_RC)" | tee -a "$LOG"

# 以下两步只做测量，不进交付路径：日报已生成并推送，评分慢几分钟不影响人读到东西
echo "== [4.1] 事件评级 (INTEL-6, measurement_only)" | tee -a "$LOG"
SCORE_RC=0
timeout 900 ./venv/bin/python intel_score.py --tag "$TAG" --digest "/data/intel/events/digest-$DAY.jsonl" >>"$LOG" 2>&1 || {
  SCORE_RC=$?
  echo "SCORE_FAILED rc=$SCORE_RC" | tee -a "$LOG"
}
if [ -f "/data/intel/reports/scores-$TAG-$DAY.json" ]; then
  ./venv/bin/python push_intel.py "/data/intel/reports/scores-$TAG-$DAY.json" >>"$LOG" 2>&1 || true
fi

echo "== [4.2] 评级校准 (event study, 评昨日)" | tee -a "$LOG"
timeout 180 ./venv/bin/python intel_eval.py --day "$PREV" >>"$LOG" 2>&1 || echo "EVAL_FAILED" | tee -a "$LOG"
if [ -f "/data/intel/reports/eval-$PREV.json" ]; then
  ./venv/bin/python push_intel.py "/data/intel/reports/eval-$PREV.json" >>"$LOG" 2>&1 || true
fi
echo "== 全部完成 (score_rc=$SCORE_RC)" | tee -a "$LOG"
