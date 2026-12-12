#!/bin/sh
# run_tests.sh —— 单测统一入口（仓库、PRIMARY 主机、容器内三种形态都能跑）。
# 用法：
#   ./run_tests.sh                 # 跑全部
#   ./run_tests.sh decide alert    # 只跑名字含这些关键字的
# 退出码：全部通过 0；任一失败 1。
set -u
HERE=$(cd "$(dirname "$0")" && pwd)

# 选解释器：容器/PRIMARY 用 python3，Windows 仓库布局可用 PYTHON 覆盖
PY=${PYTHON:-python3}
# 单测不碰网络副作用：farm_propose 的"按需唤醒"会 SSH 到 BACKUP 去唤醒 Worker，测试里必须关掉
# （2026-11-26 全流程自动化引入；需要连真实环境时显式 AUTONOMY_FARM_WAKE=1）
export AUTONOMY_FARM_WAKE=${AUTONOMY_FARM_WAKE:-0}
command -v "$PY" >/dev/null 2>&1 || PY=python

FILTER="$*"
FAIL=0
TOTAL=0
PASS=0
SKIP=0

for t in "$HERE"/test_*.py; do
  name=$(basename "$t" .py)
  if [ -n "$FILTER" ]; then
    match=0
    for k in $FILTER; do
      case "$name" in *"$k"*) match=1 ;; esac
    done
    [ "$match" -eq 1 ] || continue
  fi
  TOTAL=$((TOTAL + 1))
  printf '%-32s ' "$name"
  if out=$("$PY" "$t" 2>&1); then
    PASS=$((PASS + 1))
    echo "OK"
  elif printf '%s' "$out" | grep -Eq "No module named '(pandas|EmaBreakout|EmaBreakoutBreadth|freqtrade|talib|research)'"; then
    # 仅允许已声明的可选重依赖/外部目录缺失时跳过；其余 ModuleNotFoundError 一律视为真实失败
    SKIP=$((SKIP + 1))
    echo "SKIP ($(printf '%s' "$out" | grep -o "No module named '[^']*'" | head -1))"
  else
    FAIL=$((FAIL + 1))
    echo "FAIL"
    echo "$out" | tail -12 | sed 's/^/    /'
  fi
done

echo "----"
echo "通过 $PASS / $TOTAL（跳过 $SKIP，失败 $FAIL）"
[ "$FAIL" -eq 0 ]
