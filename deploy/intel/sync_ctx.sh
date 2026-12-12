#!/usr/bin/env bash
# 从 PRIMARY 拉取只读量化快照（受限 SSH：PRIMARY 侧该密钥只能执行 cat 这一个文件）
set -euo pipefail
KEY=/data/intel/.ssh/id_ed25519
HOST="${PRIMARY_SSH_TARGET:-}"
OUT=/data/intel/quant_context.json
TMP="${OUT}.tmp"

if [ -z "$HOST" ]; then
  echo "sync_ctx skipped: PRIMARY_SSH_TARGET not configured" >&2
  exit 1
fi

ssh -6 -i "$KEY" -o BatchMode=yes -o StrictHostKeyChecking=accept-new \
    -o ConnectTimeout=20 -T "$HOST" > "$TMP"

# 校验是合法 JSON 且带必要字段，再原子替换；失败则保留旧快照
/data/intel/venv/bin/python - "$TMP" <<'PY'
import json, sys
d = json.load(open(sys.argv[1]))
assert isinstance(d.get("trading", {}).get("pairs"), list), "missing trading.pairs"
assert isinstance(d.get("positions"), list), "missing positions"
print("ok generated_at=%s pairs=%d positions=%d"
      % (d.get("generated_at"), len(d["trading"]["pairs"]), len(d["positions"])))
PY

mv "$TMP" "$OUT"
echo "synced $(date -u +%FT%TZ) -> $OUT"
