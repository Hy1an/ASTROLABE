#!/bin/sh
# op.sh —— Hermes 侧运维请求客户端（在沙箱内使用）。
# 用法：
#   op.sh --catalog                          # 列出可用动词
#   op.sh <verb> [key=value ...]             # 提交并等待结果（默认等 60 秒）
#   op.sh <verb> key=value --wait 120        # 自定义等待秒数
#   op.sh <verb> --no-wait                   # 只提交，不等待
# 值里可以有空格（不用引号也行）：why=自检 一切正常  →  "why": "自检 一切正常"
# 纯整数/布尔按 JSON 字面量传（value=3 → 3，不是 "3"）。
# 例：
#   op.sh report name=p5
#   op.sh logs name=cycle lines=30
#   op.sh decide.log action=patrol why=巡检无异常 outcome=no_action
#   op.sh ctl.pause reason=用户要求暂停入场
# 协议：请求 JSON 写 /srv/ft-dryrun/opbus/request/<id>.json（主机 ft-opbus.path 秒级触发），
# 结果读 /srv/ft-dryrun/opbus/result/<id>.json（ro 挂载）。L1 动词会被拒绝并写明原因。
set -u
ROOT=/srv/ft-dryrun/opbus
REQ=$ROOT/request
RES=$ROOT/result
REJ=$ROOT/rejected

if [ "${1:-}" = "--catalog" ]; then
  cat "$ROOT/bin/CATALOG.txt" 2>/dev/null || echo "（主机未生成 CATALOG.txt，请用 --catalog 在主机侧查看）"
  exit 0
fi

VERB="${1:-}"
[ -n "$VERB" ] || { echo "用法: op.sh <verb> [key=value ...] [--wait N|--no-wait]" >&2; exit 2; }
shift

WAIT=60
NOWAIT=0
RAW=""
while [ $# -gt 0 ]; do
  case "$1" in
    --wait) WAIT="${2:-60}"; shift 2 ;;
    --no-wait) NOWAIT=1; shift ;;
    *) RAW="$RAW$1
"; shift ;;
  esac
done

# 用 awk 组装 args JSON：以 key= 开头的新行开启一条；其余行并进上一条值（支持空格）
AJ=$(printf '%s' "$RAW" | awk '
  function esc(s) { gsub(/\\/, "\\\\", s); gsub(/"/, "\\\"", s); return s }
  function emit(kv,   i, k, v) {
    i = index(kv, "="); if (i < 2) return
    k = substr(kv, 1, i - 1); v = substr(kv, i + 1)
    gsub(/^[ \t]+|[ \t]+$/, "", k); gsub(/^[ \t]+|[ \t]+$/, "", v)
    if (k !~ /^[A-Za-z][A-Za-z0-9_]*$/) return
    if (!first) printf ","
    first = 0
    if (v ~ /^-?[0-9]+$/ || v == "true" || v == "false") printf "\"%s\":%s", k, v
    else printf "\"%s\":\"%s\"", k, esc(v)
  }
  BEGIN { first = 1; cur = "" }
  /^[A-Za-z][A-Za-z0-9_]*=/ { if (cur != "") emit(cur); cur = $0; next }
  { if (cur != "") cur = cur " " $0 }
  END { if (cur != "") emit(cur) }
')

ID="h-$(date -u +%Y%m%dT%H%M%S)-$$"
FILE="$REQ/$ID.json"

printf '{"id":"%s","verb":"%s","args":{%s},"client":"op.sh"}\n' "$ID" "$VERB" "$AJ" > "$FILE" \
  || { echo "写请求失败（request 目录不可写？）" >&2; exit 3; }
echo "已提交 $ID（$VERB）"

[ "$NOWAIT" = "1" ] && { echo "已提交不等待。结果文件: $RES/$ID.json"; exit 0; }

n=0
while [ "$n" -lt "$WAIT" ]; do
  if [ -f "$RES/$ID.json" ]; then
    cat "$RES/$ID.json"
    exit 0
  fi
  if [ -f "$REJ/$ID.json" ]; then
    echo "被拒绝："
    cat "$REJ/$ID.json"
    exit 4
  fi
  sleep 1
  n=$((n + 1))
done
echo "等待 ${WAIT}s 未出结果（请求可能仍在队列）。检查 $RES/$ID.json"
exit 5
