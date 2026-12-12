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

case "${1:-}" in
  pause)
    : > "$FLAG"; chown 1000:1000 "$FLAG" 2>/dev/null || true
    chmod 644 "$FLAG" 2>/dev/null || true
    R=$(api -X POST "$API/pause" || true)
    audit pause "${2:-manual pause}"
    echo "PAUSED  (flag=$FLAG, api=$(echo "$R" | head -c 60))";;
  resume)
    R=$(api -X POST "$API/start" || true)
    rm -f "$FLAG"
    audit resume "${2:-manual resume}"
    echo "RUNNING (flag 已移除, api=$(echo "$R" | head -c 60))";;
  kill)
    # KILL 哨兵执行体（ft-kill.path 触发，也可手动 ctl.sh kill）：紧急刹车。
    # 动作：REST /forcesell(all) 强制平仓 → /stop 停机 → PAUSED 持久标记
    #       （引擎重启不复活）→ TG 告警（如实报告两步结果）→ 哨兵改名留痕。
    #       恢复= ctl.sh resume（人工确认后）。
    R1=$(api -X POST -H 'Content-Type: application/json' \
      -d '{"tradeid":"all","ordertype":"market"}' "$API/forcesell" || true)
    R=$(api -X POST "$API/stop" || true)
    : > "$FLAG"; chown 1000:1000 "$FLAG" 2>/dev/null || true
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
