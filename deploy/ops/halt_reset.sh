#!/bin/sh
# 人工复位硬熔断（v3.11 契约）。用法: ops/halt_reset.sh <operator> <reason>
# 它会读取当前未结熔断的 halt_id 写进 HALT_RESET（JSON），并在台账留痕。
set -eu
OPERATOR="${1:-}"
REASON="${2:-}"
if [ -z "$OPERATOR" ] || [ -z "$REASON" ]; then
  echo "用法: $0 <operator> <reason>" >&2
  exit 2
fi
RS=/srv/ft-dryrun/user_data/reports/risk_state.json
FLAG=/srv/ft-dryrun/user_data/HALT_RESET
[ -f "$RS" ] || { echo "找不到 $RS（说明从未触发过风控）" >&2; exit 3; }
HID=$(python3 -c "import json,sys;d=json.load(open('$RS'));print(d.get('open_halt_id') or '')")
if [ -z "$HID" ]; then
  echo "当前没有未结熔断（open_halt_id 为空），不需要复位。" >&2
  exit 4
fi
python3 - "$HID" "$OPERATOR" "$REASON" "$FLAG" <<'PY'
import json,sys,datetime
hid,op,reason,flag=sys.argv[1:5]
json.dump({"halt_id":hid,"operator":op,"reason":reason,
           "ts":datetime.datetime.now(datetime.timezone.utc).isoformat()},
          open(flag,"w"),ensure_ascii=False)
PY
chmod 600 "$FLAG"
echo "已写入复位凭据: halt_id=$HID -> $FLAG"
echo "注意：引擎在下一次风控检查时才会消费；消费后在 reports/halt_events.jsonl 会多一条 reset 记录。"
