#!/usr/bin/env bash
set -euo pipefail

iface=warp
max_age=180
cooldown=300
state_file=/run/warp-watchdog.last-restart
lock_file=/run/lock/warp-watchdog.lock

exec 9>"$lock_file"
flock -n 9 || exit 0

latest=0
if wg show "$iface" >/dev/null 2>&1; then
  latest=$(wg show "$iface" latest-handshakes | awk '$2 > latest { latest = $2 } END { print latest + 0 }')
fi

now=$(date +%s)
age=$(( latest > 0 ? now - latest : max_age + 1 ))
if (( age <= max_age )); then
  exit 0
fi

last_restart=0
if [[ -r "$state_file" ]]; then
  read -r last_restart < "$state_file" || true
fi
if [[ "$last_restart" =~ ^[0-9]+$ ]] && (( now - last_restart < cooldown )); then
  logger -t warp-watchdog "handshake stale (${age}s); restart cooldown active"
  exit 0
fi

logger -t warp-watchdog "handshake stale (${age}s); restarting wg-quick@${iface}"
printf '%s\n' "$now" > "$state_file"
systemctl restart "wg-quick@${iface}.service"
