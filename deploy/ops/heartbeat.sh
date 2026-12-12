#!/usr/bin/env bash
# 每小时健康巡检 v7（2026-11-18 告警精简）。
# 分级：
#   CRIT（引擎/API/健康检查/PAUSED/回撤>30%）-> 一条 critical，立即推送；
#   WARN（备份/日报/体检/日志体积）-> 一条 high，由整点 alert.py --drain 并入合并汇总；
#   发过告警就 exit 0：旧版 exit 1 会让 ft-cycle 标红、再触发 OnFailure 发第二条同根因消息。
#   只有告警通道本身失败才 exit 1。
set -uo pipefail
cd /srv/ft-dryrun || exit 1
CRIT=()
WARN=()
NOTE=()

# 1) 引擎状态
STATE=$(docker inspect ft-dryrun --format '{{.State.Status}}' 2>/dev/null || echo missing)
HEALTH=$(docker inspect ft-dryrun --format '{{if .State.Health}}{{.State.Health.Status}}{{else}}none{{end}}' 2>/dev/null || echo none)
PYF=/tmp/ft_equity.json
python3 /srv/ft-dryrun/ops/equity_dd.py > "$PYF" 2>/dev/null || true
PY=$(head -1 "$PYF" 2>/dev/null)
[ -n "$PY" ] || PY='{"error":"no-output"}'
RUN=$(printf '%s' "$PY" | python3 -c 'import sys,json;d=json.loads(sys.stdin.readline());print("err" if "error" in d else "ok")' 2>/dev/null || echo err)
[ "$STATE" = "running" ] || CRIT+=("容器状态=$STATE")
[ "$RUN" = "ok" ] || CRIT+=("API不可用")
[ "$HEALTH" = "unhealthy" ] && CRIT+=("健康检查=unhealthy")

# 2) 备份新鲜度（<26h）
LASTB=$(ls -1t /srv/backup/ft-dryrun/*.tar.gz 2>/dev/null | head -1)
if [ -z "$LASTB" ]; then WARN+=("无备份归档")
else
  AGEH=$(( ( $(date +%s) - $(stat -c %Y "$LASTB") ) / 3600 ))
  [ "$AGEH" -le 26 ] || WARN+=("备份已 ${AGEH}h 未更新")
fi

# 3) 日报新鲜度（<26h）
P5=/srv/ft-dryrun/reports/p5_status.json
if [ ! -f "$P5" ]; then WARN+=("无日报 p5_status.json")
else
  AGEH=$(( ( $(date +%s) - $(stat -c %Y "$P5") ) / 3600 ))
  [ "$AGEH" -le 26 ] || WARN+=("日报已 ${AGEH}h 未更新")
fi

# 4) 数据体检
DA=/srv/ft-dryrun/reports/data_audit.json
if [ -f "$DA" ]; then
  ST=$(python3 -c 'import json;print(json.load(open("/srv/ft-dryrun/reports/data_audit.json")).get("status","?"))')
  case "$ST" in OK|WATCH) ;; *) WARN+=("数据体检 status=$ST") ;; esac
else
  WARN+=("无 data_audit.json")
fi

# 5) 熔断/暂停需要人工处理
[ -f user_data/HALT_RESET ] && NOTE+=("HALT_RESET 存在（等待人工复位）")
[ -f user_data/PAUSED ] && CRIT+=("PAUSED 标记存在（交易被暂停）")

# 6) 含浮亏回撤 > 30%
DDP=$(printf '%s' "$PY" | python3 -c 'import sys,json;d=json.loads(sys.stdin.readline());print(d.get("dd_t_pct", d.get("dd_from_start_pct",0)))' 2>/dev/null || echo 0)
if ! python3 -c "import sys; sys.exit(0 if float('$DDP') > -30.0 else 1)" 2>/dev/null; then
  CRIT+=("峰值回撤 dd_t=$DDP% 超 -30%")
fi

# 7) freqtrade.log 过大则截断（保留末 5M）
LOGF=/srv/ft-dryrun/user_data/logs/freqtrade.log
if [ -f "$LOGF" ]; then
  SZ=$(stat -c %s "$LOGF" 2>/dev/null || echo 0)
  if [ "$SZ" -gt 52428800 ]; then
    tail -c 5242880 "$LOGF" > "$LOGF.tmp" && mv -f "$LOGF.tmp" "$LOGF"
    NOTE+=("freqtrade.log 超 50M 已截断保留末 5M")
  fi
fi

# 8) 引擎打转哨兵：容器累计重启次数（>2 次说明在反复重启）
RESTARTS=$(docker inspect ft-dryrun --format '{{.RestartCount}}' 2>/dev/null || echo 0)
[ "${RESTARTS:-0}" -gt 2 ] && WARN+=("容器累计重启 ${RESTARTS} 次")

if [ ${#CRIT[@]} -gt 0 ]; then TAG=FAIL; elif [ ${#WARN[@]} -gt 0 ]; then TAG=WARN; else TAG=ok; fi
LINE="$(date -u +%FT%TZ) heartbeat=$TAG state=$STATE health=$HEALTH equity=$PY crit=[${CRIT[*]:-}] warn=[${WARN[*]:-}] note=[${NOTE[*]:-}]"
echo "$LINE"
echo "$LINE" >> /srv/ft-dryrun/user_data/logs/heartbeat.log

# 5.5) Telegram 通道自身可达性（AI-2.4）：只读 getMe，失败自己记状态并发 high。
# 必须在下面的 exit 0 之前执行 —— 否则"系统全绿"的那天恰恰不跑（实测踩过：11-19 08:27 后一直没更新）。
python3 /srv/ft-dryrun/ops/tg_probe.py >/dev/null 2>&1 || NOTE+=("tg-probe 执行失败")

if [ ${#CRIT[@]} -gt 0 ]; then
  MSG="关键检查失败：$(printf '%s；' "${CRIT[@]}")"
  LEVEL=critical
elif [ ${#WARN[@]} -gt 0 ]; then
  MSG="待注意：$(printf '%s；' "${WARN[@]}")"
  LEVEL=high
else
  exit 0
fi
if ! /srv/ft-dryrun/ops/alert.sh heartbeat "$MSG" --level "$LEVEL"; then
  echo "heartbeat: 告警投递失败（已落盘，下一轮 drain 重试）"
  exit 1
fi
exit 0
