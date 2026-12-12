#!/bin/sh
# ttl_resume_kill.sh —— kill 的 TTL 回退守卫：到期后**只有 selfcheck 绿才恢复**。
# 用法（由 action_ttl 调用）：sh ttl_resume_kill.sh
set -u
OPS=/srv/ft-dryrun/ops

SC=$(/usr/bin/python3 "$OPS/selfcheck.py" 2>/dev/null)
OK=$(printf '%s' "$SC" | /usr/bin/python3 -c "import json,sys
try:
    d=json.load(sys.stdin); print('1' if d.get('ok') else '0')
except Exception:
    print('0')" 2>/dev/null)

if [ "$OK" != "1" ]; then
    echo "selfcheck 未通过，拒绝自动恢复（保持 PAUSED），需人工处理" >&2
    /usr/bin/python3 "$OPS/alert.py" kill-switch \
        "TTL 到期但 selfcheck 未通过，未自动恢复引擎（保持停机）" --force 2>/dev/null || true
    exit 4
fi

sh "$OPS/ctl.sh" resume "ttl-expired-hermes-kill"
