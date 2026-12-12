#!/bin/sh
# 每日链（v6.0 共 15 步）：
#   data_audit -> p5_report -> daily_review -> selfcheck -> manifest-check ->
#   quant-context -> signal-ledger -> drift-scan -> farm-gap -> autoapply ->
#   evidence-refresh -> autonomy-readiness -> brief-pack -> contract-check -> digest
#   （步数以脚本里 step 调用为准；改动本链后请同步 README.md 与 docs/current/INDEX.md 的数字）
#   （注：digest 在全绿且 Hermes 晨报通道健康时只更新 digest_last.json 心跳不发重复 TG，异常或故障时自动兜底发 TG）。
# 单步失败不断链（都跑完才返回），最差 rc 作退出码。
# 用法：daily_chain.sh [--dry]   把 --dry 透传给 digest（只打印不写心跳/不发送），用于验证
set -u
EXTRA="${1:-}"
WORST=0
LOG() { echo "[$(date -u +%FT%TZ)] $*"; }
step() {
  name="$1"; shift
  LOG "step $name start"
  if "$@"; then
    LOG "step $name rc=0"
  else
    rc=$?
    LOG "step $name rc=$rc (continue)"
    [ "$rc" -gt "$WORST" ] && WORST=$rc
  fi
}

step data-audit /usr/bin/python3 /srv/research/data_audit.py
step p5-report /usr/bin/python3 /srv/research/p5_status.py
step daily-review /usr/bin/python3 /srv/ft-dryrun/ops/daily_review.py --write
step selfcheck /usr/bin/python3 /srv/ft-dryrun/ops/selfcheck.py
step manifest-check /usr/bin/python3 /srv/ft-dryrun/ops/manifest_check.py --check
# --if-stale 7200：每小时链（cycle.sh）已写过就跳过，避免同一份快照每小时链刚做完、
# 每日链 43 分钟后又做一遍；每小时链失败或产物超过 2h 时它仍会兜底生成。
step quant-context /usr/bin/python3 /srv/ft-dryrun/ops/quant_context.py --if-stale 7200
step signal-ledger /usr/bin/python3 /srv/ft-dryrun/ops/signal_ledger.py
step drift-scan /usr/bin/python3 /srv/ft-dryrun/ops/drift_scan.py
step farm-gap /usr/bin/python3 /srv/ft-dryrun/ops/farm_gap.py
step autoapply /usr/bin/python3 /srv/ft-dryrun/ops/autoapply.py
# v7（2026-11-18 Hermes 优化）：把晨报要读的十几个大文件预先聚合成 reports/brief_pack.json。
# Hermes 09:05 晨报只读这一个文件，单次 prompt 从 1.47M tokens 降到数万级。
step evidence-refresh /usr/bin/python3 /srv/ft-dryrun/ops/refresh_evidence.py --quiet
step autonomy-readiness /usr/bin/python3 /srv/ft-dryrun/ops/autonomy_readiness.py --write
step brief-pack /usr/bin/python3 /srv/ft-dryrun/ops/brief_pack.py
step contract-check /usr/bin/python3 /srv/ft-dryrun/ops/contract_check.py --alert --soft
if [ -n "$EXTRA" ]; then
  step digest /usr/bin/python3 /srv/ft-dryrun/ops/digest.py "$EXTRA"
else
  step digest /usr/bin/python3 /srv/ft-dryrun/ops/digest.py
fi
LOG "daily chain done (worst rc=$WORST)"
exit "$WORST"