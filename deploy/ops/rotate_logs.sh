#!/bin/sh
# OPS-13（2026-11-12）：Worker 例行日志轮换——单文件 >1MB 截尾保留最后 512KB。
# 由 ft-audit.service 的 ExecStartPost 每日 13:35 UTC 调用一次；审计/农场日志都是
# nohup >> 追加写，量小但无限长。失败不阻断审计（本脚本永远退出 0）。
for lf in /data/audit/*.log /data/farm/*.log; do
  [ -f "$lf" ] || continue
  sz=$(stat -c %s "$lf" 2>/dev/null || echo 0)
  if [ "$sz" -gt 1048576 ]; then
    tail -c 524288 "$lf" > "$lf.tmp" && mv "$lf.tmp" "$lf"
    echo "rotated $lf (${sz}B -> tail 512KB)"
  fi
done
exit 0
