#!/bin/sh
# ft-notify-file.sh — 通过 Telegram 发送文档（情报日报全文）。
# 用法：ft-notify-file.sh <tag> <file> <caption>
set -u
TAG="${1:-notify}"; FILE="${2:-}"; CAP="${3:-}"
ENVF="/etc/ft-alert.env"
TOKEN=""; CHAT=""
if [ -r "$ENVF" ]; then
  TOKEN=$(sed -n 's/^TELEGRAM_BOT_TOKEN=//p' "$ENVF" | head -1)
  CHAT=$(sed -n 's/^TELEGRAM_CHAT_ID=//p' "$ENVF" | head -1)
fi
[ -n "$TOKEN" ] && [ -n "$CHAT" ] && [ -f "$FILE" ] || { echo "ft-notify-file: missing channel or file"; exit 1; }
curl -s --max-time 30 -X POST "https://api.telegram.org/bot${TOKEN}/sendDocument" \
     -F "chat_id=${CHAT}" \
     -F "caption=[${TAG}] $(hostname) | ${CAP}" \
     -F "document=@${FILE};filename=$(basename "$FILE")" >/dev/null || exit 1
echo "sent"
