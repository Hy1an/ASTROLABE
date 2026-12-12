#!/bin/sh
# ft-dryrun 每小时运维循环（v5.9：已退役 LLM signal_probe 旁路，共 12 步确定性+只读快照）。
# 顺序执行；单步失败记录 rc 后继续（不阻断后续步骤）；最差 rc 作为退出码供 systemd 标失败。
set -u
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
cd /srv/ft-dryrun || exit 1
step collect-batch /usr/bin/python3 /srv/okx-market/collector.py --bar 4H --incremental --insts \
  BTC-USDT ETH-USDT SOL-USDT XRP-USDT DOGE-USDT LINK-USDT UNI-USDT NEAR-USDT \
  ADA-USDT ARB-USDT BCH-USDT BNB-USDT ENA-USDT FIL-USDT GRAM-USDT HYPE-USDT \
  OKB-USDT ONDO-USDT PEPE-USDT STX-USDT SUI-USDT TRUMP-USDT TRX-USDT WLD-USDT ZEC-USDT
step heartbeat     /srv/ft-dryrun/ops/heartbeat.sh
step farm-propose  /usr/bin/python3 /srv/ft-dryrun/ops/farm_propose.py
step farm-collect  /usr/bin/python3 /srv/ft-dryrun/ops/farm_collect.py
step data-sync     /usr/bin/docker exec -e OKX_CSV_DIR=/okx-csv ft-dryrun python /freqtrade/ftops/data_sync.py
step quant-context /usr/bin/python3 /srv/ft-dryrun/ops/quant_context.py
step tradereview   /usr/bin/python3 /srv/ft-dryrun/ops/trade_review.py --once
step replica-guard /usr/bin/python3 /srv/ft-dryrun/ops/replica_guard.py
step disk-guard    /usr/bin/python3 /srv/ft-dryrun/ops/disk_guard.py
step host-snapshot /usr/bin/python3 /srv/ft-dryrun/ops/host_snapshot.py
step p5-watch      /usr/bin/python3 /srv/ft-dryrun/ops/p5_watch.py
step contract-check /usr/bin/python3 /srv/ft-dryrun/ops/contract_check.py --alert --soft
step alert-drain   /usr/bin/python3 /srv/ft-dryrun/ops/alert.py --drain
LOG "cycle done (worst rc=$WORST)"
exit "$WORST"
