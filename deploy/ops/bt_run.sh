#!/bin/sh
# bt_run.sh —— Hermes 的即时回测（只读计算，固定白名单，结果进 reports/farm/ad-hoc）
# 用法：bt_run.sh <strategy_base> <timerange> [variant]
#   strategy_base: EmaBreakout | EmaBreakoutBreadth | staging_strategies 里的变体类名
#   timerange    : YYYYMMDD- 或 YYYYMMDD-YYYYMMDD
set -u
STRAT="$1"
TR="$2"
KIND="${3:-}"
APP=/srv/ft-dryrun
OUT="$APP/reports/farm/ad-hoc"
mkdir -p "$OUT" || exit 2

# 只清 backtest_results 里自己产出的 zip，避免堆积占盘
rm -f "$APP"/user_data/backtest_results/*.zip 2>/dev/null

SP=""
if [ "$KIND" = "variant" ]; then
    mkdir -p "$APP/user_data/varstrat" || exit 2
    SRC="$APP/farm/staging_strategies/$STRAT.py"
    [ -f "$SRC" ] || { echo "变体不存在: $SRC" >&2; exit 2; }
    /usr/bin/python3 "$APP/ops/strategy_gate.py" check "$SRC" || { echo "变体未通过 strategy_gate 静态门禁" >&2; exit 2; }
    cp "$SRC" "$APP/user_data/varstrat/$STRAT.py" || exit 2
    SP="--strategy-path /freqtrade/user_data/varstrat"
fi

LOG=$(docker exec ft-dryrun freqtrade backtesting \
      --config /freqtrade/user_data/config.json \
      --strategy "$STRAT" $SP --timerange "$TR" --cache none --export trades 2>&1)
RC=$?
printf '%s\n' "$LOG" | tail -6

[ $RC -ne 0 ] && { echo "回测失败 rc=$RC" >&2; exit $RC; }

/usr/bin/python3 - "$STRAT" "$TR" "$OUT" <<'PY'
import glob, json, os, sys, time, zipfile
strat, tr, out = sys.argv[1], sys.argv[2], sys.argv[3]
zs = sorted(glob.glob("/srv/ft-dryrun/user_data/backtest_results/*.zip"), key=os.path.getmtime)
if not zs:
    print("no result zip"); sys.exit(5)
with zipfile.ZipFile(zs[-1]) as zf:
    name = [n for n in zf.namelist() if n.endswith(".json")][0]
    doc = json.loads(zf.read(name))
st = (doc.get("strategy") or {})
d = st[list(st)[0]]
trades = d.get("trades") or []
summary = {
    "kind": "ad-hoc", "strategy": strat, "timerange": tr,
    "generated_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
    "total_trades": d.get("total_trades"), "winrate": d.get("winrate"),
    "profit_total_abs": d.get("profit_total_abs"), "profit_factor": d.get("profit_factor"),
    "max_drawdown_abs": d.get("max_drawdown_abs"), "sharpe": d.get("sharpe"),
    "calmar": d.get("calmar"),
    "stake_mean": (sum(float(t.get("stake_amount") or 0) for t in trades) / len(trades)) if trades else None,
    "by_month": {},
    "note": "Hermes/人工触发的一次性回测，不进 trial_ledger（不是预注册试验）",
}
for t in trades:
    k = str(t.get("close_date"))[:7]
    m = summary["by_month"].setdefault(k, {"n": 0, "profit": 0.0})
    m["n"] += 1
    m["profit"] = round(m["profit"] + float(t.get("profit_abs") or 0), 3)
fn = "%s-%s.json" % (strat, tr.replace("-", "").replace("/", ""))
path = os.path.join(out, fn)
json.dump(summary, open(path, "w", encoding="utf-8"), ensure_ascii=False, indent=1)
os.chmod(path, 0o644)
print(json.dumps({k: summary[k] for k in ("strategy", "timerange", "total_trades", "winrate",
                                          "profit_total_abs", "profit_factor",
                                          "max_drawdown_abs", "sharpe")}, ensure_ascii=False))
print("written", path)
PY
