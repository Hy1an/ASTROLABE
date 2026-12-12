#!/bin/sh
# 风控开关（应急通道）：把"持久暂停"落到文件标记 + freqtrade API 两处。
# 文件标记是重启后唯一可靠的暂停来源（实测 /pause 重启后会回到 running）。
# 本脚本保留给"来不及走 change.py"的紧急熔断/恢复场景，每次调用都会写一行审计。
set -eu
APP=/srv/ft-dryrun
FLAG="$APP/user_data/PAUSED"
API=http://127.0.0.1:8899/api/v1
AUDIT="$APP/reports/audit.jsonl"
PW=$(grep '^FREQTRADE__API_SERVER__PASSWORD=' "$APP/.env" | cut -d= -f2- | tr -d '"')
USER_NAME=$(python3 -c "import json;print(json.load(open('$APP/user_data/config.json'))['api_server']['username'])")

# 凭据经 stdin 传给 curl，不落 argv（避免其他进程从 /proc 读到口令）
api() {
  printf 'user = "%s:%s"\n' "$USER_NAME" "$PW" |
    curl -s --config - "$@"
}

audit() {
  TS=$(date -u +%Y-%m-%dT%H:%M:%SZ)
  printf '{"ts":"%s","action":"ctl_%s","actor":"ops/ctl.sh(应急通道,无签字)","note":"%s"}\n' \
    "$TS" "$1" "${2:-}" >> "$AUDIT"
}

LOCK="$APP/user_data/.ctl.lock"

with_lock() {
  if command -v flock >/dev/null 2>&1; then
    exec 9>"$LOCK"
    flock -x 9
  fi
}

flag_actor() {
  grep '^actor=' "$FLAG" 2>/dev/null | head -1 | cut -d= -f2- || echo ""
}

case "${1:-}" in
  pause)
    with_lock
    ACTOR="${2:-manual}"
    if [ "$ACTOR" = "hermes-opbus" ] && [ -f "$FLAG" ]; then
      CUR_BY=$(flag_actor)
      if [ "$CUR_BY" != "hermes-opbus" ]; then
        audit pause_rejected "hermes-opbus refused: already paused by ${CUR_BY:-manual}"
        echo "拒绝：当前 PAUSED 归属 ${CUR_BY:-manual}，Hermes 不得覆盖人工或刹车所有权" >&2
        exit 2
      fi
    fi
    TS=$(date -u +%Y-%m-%dT%H:%M:%SZ)
    TOK=$(/usr/bin/python3 -c "import secrets; print(secrets.token_hex(8))" 2>/dev/null || echo "$TS")
    printf 'actor=%s\ntoken=%s\nts=%s\n' "$ACTOR" "$TOK" "$TS" > "$FLAG"
    chown 1000:1000 "$FLAG" 2>/dev/null || true
    chmod 644 "$FLAG" 2>/dev/null || true
    R=$(api -X POST "$API/pause" || true)
    audit pause "$ACTOR pause"
    if [ "$ACTOR" = "hermes-opbus" ] && [ -f "$APP/ops/action_ttl.py" ]; then
      /usr/bin/python3 -c "import sys; sys.path.insert(0, '$APP/ops'); import action_ttl; action_ttl.arm('pause', ['sh', '$APP/ops/ctl.sh', 'resume', 'hermes-opbus'], why='ctl.pause auto 2h TTL')" 2>/dev/null || true
    fi
    echo "PAUSED  (actor=$ACTOR, flag=$FLAG, api=$(echo "$R" | head -c 60))";;
  resume)
    with_lock
    ACTOR="${2:-manual}"
    if [ "$ACTOR" = "hermes-opbus" ]; then
      if [ ! -f "$FLAG" ]; then
        audit resume_rejected "hermes-opbus refused: PAUSED missing"
        echo "拒绝：PAUSED 标记不存在（无法核验 Hermes 暂停所有权）" >&2
        exit 2
      fi
      PAUSE_BY=$(flag_actor)
      if [ "$PAUSE_BY" != "hermes-opbus" ]; then
        audit resume_rejected "hermes-opbus refused: paused by ${PAUSE_BY:-manual}"
        echo "拒绝：当前暂停由 ${PAUSE_BY:-manual} 触发，Hermes 不得解除人工或刹车暂停" >&2
        exit 2
      fi
    fi
    RESP=$(api -sS -w '\n%{http_code}' -X POST "$API/start" 2>&1 || true)
    HTTP_CODE=$(printf '%s\n' "$RESP" | tail -n 1)
    BODY=$(printf '%s\n' "$RESP" | sed '$d')
    case "$HTTP_CODE" in
      2[0-9][0-9]) ;;
      *)
        audit resume_failed "$ACTOR resume failed http=$HTTP_CODE"
        echo "失败：引擎 /api/v1/start 返回 HTTP=$HTTP_CODE（$BODY），保留 PAUSED 标记" >&2
        exit 1;;
    esac
    rm -f "$FLAG"
    if [ -f "$APP/ops/action_ttl.py" ]; then
      /usr/bin/python3 -c "import sys; sys.path.insert(0, '$APP/ops'); import action_ttl; action_ttl.disarm('pause', reason='resumed')" 2>/dev/null || true
    fi
    audit resume "$ACTOR resume"
    echo "RUNNING (actor=$ACTOR, flag 已移除, api=$(echo "$BODY" | head -c 60))";;
  kill)
    with_lock
    # KILL 哨兵执行体（ft-kill.path 触发，也可手动 ctl.sh kill）：紧急刹车。
    # 动作：REST /forcesell(all) 强制平仓 → /stop 停机 → PAUSED 持久标记
    #       （引擎重启不复活）→ TG 告警（如实报告两步结果）→ 哨兵改名留痕。
    #       恢复= ctl.sh resume（人工确认后）。
    R1=$(api -X POST -H 'Content-Type: application/json' \
      -d '{"tradeid":"all","ordertype":"market"}' "$API/forcesell" || true)
    R=$(api -X POST "$API/stop" || true)
    TS=$(date -u +%Y-%m-%dT%H:%M:%SZ)
    printf 'actor=kill\nnote=%s\nts=%s\n' "${2:-KILL sentinel}" "$TS" > "$FLAG"
    chown 1000:1000 "$FLAG" 2>/dev/null || true
    chmod 644 "$FLAG" 2>/dev/null || true
    audit kill "${2:-KILL sentinel}"
    if [ -f "$APP/KILL" ]; then
      mv "$APP/KILL" "$APP/KILL.consumed-$(date -u +%Y%m%dT%H%M%SZ)"
    fi
    python3 "$APP/ops/alert.py" kill-switch \
      "KILL 哨兵触发：forcesell=${R1} | stop=${R} | PAUSED 已设（重启不复活）。恢复= ops/ctl.sh resume" || true
    echo "KILLED (forcesell+stop+PAUSED, api=$R1 | $R)";;
  status)
    echo -n "flag: "; [ -f "$FLAG" ] && echo "PAUSED 存在" || echo "无"
    api "$API/show_config" | python3 -c "
import sys,json
try:
    d=json.load(sys.stdin)
    print('api state:',d.get('state'),' stake:',d.get('stake_amount'),
          ' dry_run:',d.get('dry_run'),' 交易所:',d.get('exchange'),
          ' 止损:',d.get('stoploss'),' 最大持仓:',d.get('max_open_trades'))
except Exception as e:
    print('api state: 解析失败', e)"
    api "$API/whitelist" | python3 -c "
import sys,json
try:
    d=json.load(sys.stdin)
    print('可交易标的:', len(d.get('whitelist') or []), ','.join((d.get('whitelist') or [])[:8]))
except Exception as e:
    print('whitelist: 解析失败', e)" 2>/dev/null || true
    api "$API/status" | python3 -c "
import sys,json
try:
    d=json.load(sys.stdin)
    print('open trades:', len(d) if isinstance(d,list) else d)
except Exception as e:
    print('open trades: 解析失败', e)" 2>/dev/null || true
    echo -n "台账行数: "; [ -f "$APP/user_data/reports/decisions.jsonl" ] && wc -l < "$APP/user_data/reports/decisions.jsonl" || echo "0（尚无入场决策）";;
  *)
    echo "用法: $0 pause|resume|status|kill [备注]"; exit 2;;
esac
