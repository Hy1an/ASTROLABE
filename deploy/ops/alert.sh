#!/bin/sh
# v3.13：告警统一走 ops/alert.py（先落盘、可重试）。保留此入口以兼容 ft-alert@.service 与 heartbeat.sh。
exec /usr/bin/python3 /srv/ft-dryrun/ops/alert.py "$@"
