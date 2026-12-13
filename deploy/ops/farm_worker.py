#!/usr/bin/env python3
"""回测农场 worker（跑在 Worker，被唤醒后按 PRIMARY 队列逐个跑 freqtrade 任务）。

流程：pull_tasks（PRIMARY 受限通道）→ 逐任务 fetch_task/fetch_data/fetch_strategy →
写入 /data/farm/user_data → docker run（与 PRIMARY 同一 digest 钉死的 freqtrade 镜像，
结果口径与 PRIMARY 天然一致）→ 解析摘要 → store_result 回 PRIMARY → 下一个。
任务类型（task["kind"]，缺省 backtest）：
- backtest：常规回测，解析 backtest_results zip 摘要；
- lookahead：freqtrade lookahead-analysis 官方前视偏差检测（基线+逐信号单对复跑），
  结果 CSV 落 backtest_results/la_<tid>.csv，解析成 has_bias 表；
- recursive：freqtrade recursive-analysis 指标递归稳定性（单对即可），
  无文件导出，解析 stdout 表格；
- wfv：Walk-Forward Validation（将 timerange 拆为多段带 purge 间隔的滚动 OOS 窗口），
  汇总拼接 OOS 收益、最低 Sharpe 与通过判定。
时间预算耗尽即收工，余下任务留在 PRIMARY 队列里等下次唤醒。
state.json 记录进度供外部轮询（轮询本身也是保活：间隔远小于平台 30 分钟闲置挂起）。

退出码：0=正常收工（可有失败任务，见 state.json 的 failed 列表）；1=自身故障或本轮任务全灭。
"""
from datetime import datetime, timedelta, timezone
import glob
import hashlib
import json
import math
import os
import re
import subprocess
import sys
import time

# 兼容 Worker (/data/audit) 与本地/PRIMARY 测试路径
_HERE = os.path.dirname(os.path.abspath(__file__))
for _p in ("/data/audit", _HERE):
    if _p and _p not in sys.path:
        sys.path.insert(0, _p)
try:
    from audit_replica import ssh_json  # 复用同一把受限钥匙、同一套良性 stderr 白名单
except ModuleNotFoundError:
    def ssh_json(*_a, **_kw):
        raise RuntimeError("audit_replica 仅在 Worker (/data/audit) 运行环境可用")

FARM = "/data/farm"
USER_DATA = os.path.join(FARM, "user_data")
RESULTS = os.path.join(FARM, "results")
STATE = os.path.join(FARM, "state.json")
LOG = os.path.join(FARM, "worker.log")
IMAGE = ("freqtradeorg/freqtrade@"
         "sha256:bd52747f04d0472ea326480e4800dbaf9dda0313b04e511fe518d04e108c817b")
BUDGET_MIN = int(os.environ.get("FARM_MAX_MINUTES", "95"))

# 与 PRIMARY 生产 config.json 一致的交易语义（不含任何凭证/接口字段）
BASE_CONFIG = {
    "max_open_trades": 4,
    "stake_currency": "USDT",
    "stake_amount": 4.0,
    "tradable_balance_ratio": 1.0,
    "dry_run": True,
    "dry_run_wallet": 100,
    "fee": 0.0015,
    "timeframe": "4h",
    "unfilledtimeout": {"entry": 60, "exit": 20, "unit": "seconds",
                        "exit_timeout_count": 0},
    "entry_pricing": {"price_side": "same", "use_order_book": False,
                      "order_book_top": 1, "price_last_balance": 0.0,
                      "check_depth_of_market": {"enabled": False,
                                                "bids_to_ask_delta": 1}},
    "exit_pricing": {"price_side": "same", "use_order_book": False,
                     "order_book_top": 1},
    "order_types": {"entry": "limit", "exit": "limit", "stoploss": "market",
                    "stoploss_on_exchange": False},
    "exchange": {"name": "okx", "key": "", "secret": "", "password": "",
                 "pair_whitelist": [], "ccxt_config": {}, "ccxt_async_config": {}},
    "pairlists": [{"method": "StaticPairList"}],
}
RE_ID = re.compile(r"^[a-z0-9][a-z0-9_-]{0,63}$")


def log(msg):
    line = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()) + " " + msg
    print(line, flush=True)
    with open(LOG, "a", encoding="utf-8") as f:
        f.write(line + "\n")


def set_state(**kw):
    st = {"status": "idle"}
    try:
        st = json.load(open(STATE))
    except Exception:
        pass
    st.update(kw)
    st["updated_at"] = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    tmp = STATE + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(st, f, ensure_ascii=False, indent=1)
    os.replace(tmp, STATE)


def backtest_summary(r, strat):
    s = (r.get("strategy") or {}).get(strat) or {}
    keys = ["total_trades", "wins", "losses", "draws", "winrate", "profit_total",
            "profit_total_abs", "profit_factor", "expectancy", "expectancy_ratio",
            "max_drawdown", "max_drawdown_abs", "max_drawdown_low", "cagr",
            "sharpe", "sortino", "calmar", "trades_per_day", "backtest_start",
            "backtest_end", "first_trade_date", "last_trade_date"]
    out = {k: s.get(k) for k in keys if s.get(k) is not None}
    for small in ("results_per_pair", "results_per_exit_reason"):
        if s.get(small):
            out[small] = s[small]
    out["freqtrade_version"] = r.get("freqtrade_version") or r.get("version")
    return out


def load_result(path):
    """freqtrade 2026.10+ 把结果打成 zip（内含主 JSON）；旧版是裸 json。"""
    if not path.endswith(".zip"):
        return json.load(open(path))
    import zipfile
    with zipfile.ZipFile(path) as z:
        for name in z.namelist():
            if name.endswith(".json") and not name.endswith(".meta.json"):
                try:
                    j = json.loads(z.read(name))
                except Exception:
                    continue
                if isinstance(j, dict) and "strategy" in j:
                    return j
    raise RuntimeError("no strategy json inside %s" % os.path.basename(path))


def _int_or_none(x):
    try:
        return int(float(str(x).strip()))
    except (TypeError, ValueError):
        return None


def _parse_recursive_table(text):
    """recursive-analysis 的结果表打印在 stdout（无文件导出）。

    freqtrade 用 rich 画表：框线字符 ┃│━（不是 ASCII |），值=相对基准的
    方差百分比（'nan%'=数据不足，'-'=零差异）。兼容两种画法。
    """
    def split_row(line):
        for ch in "│┃":
            line = line.replace(ch, "|")
        if "|" not in line:
            return None
        cells = [c.strip() for c in line.split("|")]
        while cells and not cells[0]:
            cells.pop(0)
        while cells and not cells[-1]:
            cells.pop()
        return cells or None

    def is_sep(cells):
        return all(set(c) <= set("━─━═-: ") for c in cells)

    out = {"startup": [], "indicators": {}}
    for line in text.splitlines():
        cells = split_row(line)
        if not cells or is_sep(cells):
            continue
        if cells[0].lower() == "indicators" and not out["startup"]:
            out["startup"] = cells[1:]
            continue
        if out["startup"]:
            vals = {}
            for col, v in zip(out["startup"], cells[1:]):
                v = v.strip()
                if v in ("-", ""):
                    vals[col] = None
                elif v.rstrip("%").lower() == "nan":
                    vals[col] = "nan"
                else:
                    try:
                        vals[col] = float(v.rstrip("%"))
                    except ValueError:
                        vals[col] = v
            if cells[0]:
                out["indicators"][cells[0]] = vals
    return out


def _resolve_task_exchange(task):
    ex = (
        task.get("exchange")
        or ((task.get("config") or {}).get("exchange") or {}).get("name")
        or os.environ.get("ASTROLABE_EXCHANGE")
        or "okx"
    )
    ex_s = str(ex).strip().lower()
    if not re.match(r"^[a-z0-9]{2,16}$", ex_s):
        raise RuntimeError("illegal exchange name: %r" % (ex,))
    return ex_s


def run_one(task, strat_name, deadline):
    tid = task["id"]
    pairs = task.get("pairs") or []
    tf = task.get("timeframe") or "4h"
    tr = task.get("timerange")
    ex_name = _resolve_task_exchange(task)
    ex_data_dir = os.path.join(USER_DATA, "data", ex_name)
    os.makedirs(ex_data_dir, exist_ok=True)
    data_fp = {}
    for p in pairs:
        fn = p.replace("/", "_") + "-" + tf + ".feather"
        blob = ssh_json(json.dumps({"action": "fetch_data", "name": fn, "exchange": ex_name}))
        if len(blob) < 1000:
            raise RuntimeError("feather too small: %s (%d bytes)" % (fn, len(blob)))
        with open(os.path.join(ex_data_dir, fn), "wb") as f:
            f.write(blob)
        data_fp[fn] = hashlib.sha256(blob).hexdigest()[:16]
    cfg = dict(BASE_CONFIG)
    cfg["exchange"] = dict(BASE_CONFIG["exchange"], name=ex_name, pair_whitelist=pairs)
    cfg["timeframe"] = tf
    for k, v in (task.get("config") or {}).items():
        if k == "exchange" and isinstance(v, dict):
            cfg["exchange"].update(v)
        else:
            cfg[k] = v
    cfg_path = os.path.join(USER_DATA, "config_farm.json")
    with open(cfg_path, "w", encoding="utf-8") as f:
        json.dump(cfg, f, ensure_ascii=False, indent=1)

    kind = task.get("kind") or "backtest"
    if kind == "lookahead":
        summary = _lookahead(task, tid, strat_name, cfg_path, deadline)
    elif kind == "recursive":
        summary = _recursive(task, tid, pairs, strat_name, cfg_path, deadline)
    elif kind == "wfv":
        summary = _wfv(task, tid, strat_name, deadline)
    elif kind in ("backtest", "compare"):
        # compare 与 backtest 同引擎路径：compare 只是「与基线对照」的语义标签，
        # 对照由读结果的人（farm_gap / 台账 / 人）完成，worker 不需要另一套执行逻辑。
        summary = _backtest(task, tid, strat_name, deadline)
    else:
        raise RuntimeError("unknown task kind: %r" % kind)
    summary["task"] = tid
    summary["pairs"] = pairs
    summary["timerange"] = tr or "(all)"
    summary["backtest_at"] = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    combined = hashlib.sha256("|".join(data_fp[k] for k in sorted(data_fp)).encode()).hexdigest()[:16]
    summary["data_fingerprint"] = {"per_pair": data_fp, "combined": combined}
    # 自身代码指纹：PRIMARY 侧 farm_collect 用它核对 Worker 跑的 worker 与仓库正本是否一致
    try:
        with open(os.path.abspath(__file__), "rb") as _f:
            summary["worker_sha"] = hashlib.sha256(_f.read()).hexdigest()[:16]
    except Exception:
        summary["worker_sha"] = None
    os.makedirs(RESULTS, exist_ok=True)
    with open(os.path.join(RESULTS, tid + ".json"), "w", encoding="utf-8") as f:
        json.dump(summary, f, ensure_ascii=False, indent=1)
    resp = ssh_json(json.dumps({"action": "store_result", "name": tid,
                                "data": json.dumps(summary, ensure_ascii=False)}))
    if b"stored" not in resp:
        raise RuntimeError("store_result refused: %s" % resp[:120])
    log("task %s (kind=%s) done -> stored" % (tid, kind))


def _backtest(task, tid, strat_name, deadline):
    cmd = ["docker", "run", "--rm",
           "-v", USER_DATA + ":/freqtrade/user_data",
           IMAGE, "backtesting",
           "--config", "/freqtrade/user_data/config_farm.json",
           "--strategy", strat_name]
    tr = task.get("timerange")
    if tr:
        cmd += ["--timerange", tr]
    log("docker: %s" % " ".join(cmd[:8]) + " ...")
    p = subprocess.run(cmd, capture_output=True, timeout=max(60, deadline - time.monotonic()))
    err = p.stderr.decode(errors="replace")
    if p.returncode != 0:
        raise RuntimeError("backtest rc=%d: %s" % (p.returncode, err[-400:]))
    outs = sorted(glob.glob(os.path.join(USER_DATA, "backtest_results", "*")),
                  key=os.path.getmtime)
    outs = [o for o in outs
            if o.endswith((".zip", ".json")) and not o.endswith(".meta.json")]
    if not outs:
        raise RuntimeError("no backtest result file; stdout tail: %s | stderr tail: %s"
                           % (p.stdout.decode(errors="replace")[-300:],
                              err[-300:]))
    return backtest_summary(load_result(outs[-1]), strat_name)


def _split_wfv_windows(timerange, n_folds=3, now_dt=None):
    """将 YYYYMMDD-[YYYYMMDD] 切分为 n_folds 个不重叠滚动 OOS 窗口（窗口间保留 purge 隔离日）。"""
    n_folds = int(n_folds)
    if n_folds < 2:
        raise ValueError("n_folds must be >= 2, got %r" % (n_folds,))
    tr = (timerange or "").strip()
    if "-" not in tr:
        raise ValueError("invalid timerange for wfv: %r" % (timerange,))
    start_s, end_s = [p.strip() for p in tr.split("-", 1)]
    if len(start_s) < 8:
        raise ValueError("invalid start timerange: %r" % (timerange,))
    start_dt = datetime.strptime(start_s[:8], "%Y%m%d").replace(tzinfo=timezone.utc)
    if end_s:
        if len(end_s) < 8:
            raise ValueError("invalid end timerange: %r" % (timerange,))
        end_dt = datetime.strptime(end_s[:8], "%Y%m%d").replace(tzinfo=timezone.utc)
    else:
        ref = now_dt if now_dt is not None else datetime.now(timezone.utc)
        end_dt = ref.replace(hour=0, minute=0, second=0, microsecond=0, tzinfo=timezone.utc)
    total_days = (end_dt - start_dt).days
    if total_days < n_folds * 3:
        raise ValueError("timerange span too short (%d days) for %d folds" % (total_days, n_folds))

    step_days = total_days // n_folds
    # 窗口长度充裕时插入 1 天 purge 边界，避免跨窗信号/持仓泄漏
    purge_days = 1 if step_days >= 14 else 0
    windows = []
    for i in range(n_folds):
        w_start = start_dt + timedelta(days=i * step_days)
        w_end = end_dt if i == n_folds - 1 else start_dt + timedelta(days=(i + 1) * step_days - purge_days)
        windows.append("%s-%s" % (w_start.strftime("%Y%m%d"), w_end.strftime("%Y%m%d")))
    return windows


def _wfv(task, tid, strat_name, deadline):
    """Purged Walk-Forward Validation：分段跑 OOS 回测并聚合拼接指标。"""
    n_folds = int(task.get("n_folds") or 3)
    tr = task.get("timerange") or "20250101-"
    windows = _split_wfv_windows(tr, n_folds=n_folds)
    folds = []
    for idx, win in enumerate(windows):
        sub_task = dict(task, timerange=win)
        f_sum = _backtest(sub_task, "%s_f%d" % (tid, idx + 1), strat_name, deadline)
        folds.append({
            "fold": idx + 1,
            "timerange": win,
            "total_trades": int(f_sum.get("total_trades") or 0),
            "profit_total": float(f_sum.get("profit_total") or 0.0),
            "profit_total_abs": float(f_sum.get("profit_total_abs") or 0.0),
            "sharpe": float(f_sum["sharpe"]) if f_sum.get("sharpe") is not None else None,
            "calmar": float(f_sum["calmar"]) if f_sum.get("calmar") is not None else None,
            "max_drawdown": float(f_sum["max_drawdown"]) if f_sum.get("max_drawdown") is not None else None,
        })

    comp_profit = math.prod(1.0 + f["profit_total"] for f in folds) - 1.0
    total_trades = sum(f["total_trades"] for f in folds)
    profit_abs = sum(f["profit_total_abs"] for f in folds)
    sharpes = [f["sharpe"] for f in folds if f["sharpe"] is not None]
    mean_sharpe = sum(sharpes) / len(sharpes) if sharpes else 0.0
    oos_min_sharpe = min(sharpes) if sharpes else 0.0
    oos_pos = sum(1 for f in folds if f["profit_total"] > 0)
    max_dd = max((f["max_drawdown"] for f in folds if f["max_drawdown"] is not None), default=0.0)
    wfv_pass = (
        oos_pos >= math.ceil(len(folds) * 2 / 3)
        and comp_profit > 0
        and oos_min_sharpe > -0.5
        and total_trades > 0
    )
    out = {
        "kind": "wfv",
        "n_folds": len(folds),
        "total_trades": total_trades,
        "profit_total": round(comp_profit, 6),
        "profit_total_abs": round(profit_abs, 6),
        "sharpe": round(mean_sharpe, 4),
        "oos_min_sharpe": round(oos_min_sharpe, 4),
        "oos_positive_windows": oos_pos,
        "max_drawdown": round(max_dd, 6),
        "wfv_pass": wfv_pass,
        "folds": folds,
    }
    log("wfv %s done: folds=%d pos=%d comp=%.4f min_sr=%.3f pass=%s"
        % (tid, len(folds), oos_pos, comp_profit, oos_min_sharpe, wfv_pass))
    return out


def _lookahead(task, tid, strat_name, cfg_path, deadline):
    """官方前视偏差检测：基线 + 逐信号单对复跑，结果落 CSV 再解析。"""
    import csv
    res_csv = os.path.join(USER_DATA, "backtest_results", "la_%s.csv" % tid)
    cmd = ["docker", "run", "--rm",
           "-v", USER_DATA + ":/freqtrade/user_data",
           IMAGE, "lookahead-analysis",
           "--config", "/freqtrade/user_data/config_farm.json",
           "--strategy", strat_name,
           "--lookahead-analysis-exportfilename",
           "/freqtrade/user_data/backtest_results/la_%s.csv" % tid]
    tr = task.get("timerange")
    if tr:
        cmd += ["--timerange", tr]
    tta = task.get("targeted_trade_amount")
    if tta:
        cmd += ["--targeted-trade-amount", str(int(tta))]
    log("docker: %s" % " ".join(cmd[:8]) + " ...")
    p = subprocess.run(cmd, capture_output=True, timeout=max(60, deadline - time.monotonic()))
    err = p.stderr.decode(errors="replace")
    if p.returncode != 0:
        raise RuntimeError("lookahead rc=%d: %s" % (p.returncode, err[-400:]))
    if not os.path.exists(res_csv):
        raise RuntimeError("no lookahead csv; stdout tail: %s | stderr tail: %s"
                           % (p.stdout.decode(errors="replace")[-300:], err[-300:]))
    rows = list(csv.DictReader(open(res_csv, encoding="utf-8")))
    if not rows:
        raise RuntimeError("empty lookahead csv (通常是基线成交数 < minimum_trade_amount，"
                           "检查 stake 上限类回调；stdout tail: %s"
                           % p.stdout.decode(errors="replace")[-300:])
    results = [{"strategy": r.get("strategy"),
                "has_bias": r.get("has_bias"),
                "total_signals": _int_or_none(r.get("total_signals")),
                "biased_entry_signals": _int_or_none(r.get("biased_entry_signals")),
                "biased_exit_signals": _int_or_none(r.get("biased_exit_signals")),
                "biased_indicators": (r.get("biased_indicators") or "").strip() or None}
               for r in rows]
    out = {"kind": "lookahead", "results": results,
           "has_bias": any((r.get("has_bias") or "").lower().startswith("y")
                           for r in results)}
    log("lookahead %s done: has_bias=%s signals=%s"
        % (tid, out["has_bias"], results[0].get("total_signals")))
    return out


def _recursive(task, tid, pairs, strat_name, cfg_path, deadline):
    """指标递归稳定性：单对足矣（官方建议），表格打印在 stdout，无文件导出。"""
    pair = (task.get("pairs") or ["BTC/USDT"])[0]
    cmd = ["docker", "run", "--rm",
           "-v", USER_DATA + ":/freqtrade/user_data",
           IMAGE, "recursive-analysis",
           "--config", "/freqtrade/user_data/config_farm.json",
           "--strategy", strat_name,
           "--pairs", pair]
    tr = task.get("timerange")
    if tr:
        cmd += ["--timerange", tr]
    sc = task.get("startup_candles") or [199, 499, 999, 1999]
    cmd += ["--startup-candle"] + [str(int(x)) for x in sc]
    log("docker: %s" % " ".join(cmd[:8]) + " ...")
    p = subprocess.run(cmd, capture_output=True, timeout=max(60, deadline - time.monotonic()))
    err = p.stderr.decode(errors="replace")
    if p.returncode != 0:
        raise RuntimeError("recursive rc=%d: %s" % (p.returncode, err[-400:]))
    table = _parse_recursive_table(p.stdout.decode(errors="replace"))
    if not table["indicators"]:
        raise RuntimeError("recursive table unparsed; stdout tail: %s"
                           % p.stdout.decode(errors="replace")[-400:])
    table["kind"] = "recursive"
    table["pair"] = pair
    table["startup_candles"] = sc
    log("recursive %s done: %d indicators" % (tid, len(table["indicators"])))
    return table


def main():
    import fcntl
    lock = open(os.path.join(FARM, "worker.lock"), "w")
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        log("another worker holds the lock, exit")
        return 0
    start = time.monotonic()
    deadline = start + BUDGET_MIN * 60
    for d in ("data", "data/okx", "strategies", "backtest_results"):
        os.makedirs(os.path.join(USER_DATA, d), exist_ok=True)
    set_state(status="running", phase="pull", last_error="",
              started_at=time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()))
    try:
        pending = json.loads(ssh_json('{"action":"pull_tasks"}'))
    except Exception as exc:
        set_state(status="error", last_error=str(exc)[:200])
        log("pull failed: %s" % exc)
        return 1
    if not pending:
        set_state(status="idle", note="queue empty")
        log("queue empty, exit")
        return 0
    log("pending: %s" % [t["name"] for t in pending])

    done, left = 0, len(pending)
    # 失败计数跨次持久：连败 3 次的任务跳过不再重试（防毒任务夜夜吃预算）
    failed_counts = {}
    try:
        failed_counts = (json.load(open(STATE)).get("failed_counts") or {})
    except Exception:
        pass
    failed_now, skipped = [], 0
    for t in pending:
        if time.monotonic() > deadline:
            log("budget exhausted, %d task(s) left in queue" % (len(pending) - done))
            break
        name = t["name"]
        if failed_counts.get(name, 0) >= 3:
            skipped += 1
            log("task %s skipped: failed %d times in past runs" % (name, failed_counts[name]))
            continue
        set_state(status="running", phase="task", task=name,
                  done=done, left=len(pending) - done)
        try:
            blob = ssh_json(json.dumps({"action": "fetch_task", "name": name}))
            task = json.loads(blob)
            tid = task.get("id") or ""
            if not RE_ID.match(tid):
                raise RuntimeError("bad task id: %r" % tid[:40])
            variant = str(task.get("variant") or "").strip()
            strat_file = task.get("strategy") or "EmaBreakout.py"
            if not strat_file.endswith(".py"):
                strat_file += ".py"  # 防御：PRIMARY 侧 RE_STRAT 要求 .py 结尾
            if variant:
                # 策略变体：从 staging_strategies 取（回测专用，永不进实盘策略目录）
                if not variant.endswith(".py"):
                    variant += ".py"
                strat_file = variant
                sbytes = ssh_json(json.dumps({"action": "fetch_variant",
                                              "name": strat_file}))
                log("variant: %s (%d bytes)" % (strat_file, len(sbytes)))
            else:
                sbytes = ssh_json(json.dumps({"action": "fetch_strategy",
                                              "name": strat_file}))
            spath = os.path.join(USER_DATA, "strategies", strat_file)
            with open(spath, "wb") as f:
                f.write(sbytes)
            run_one(task, strat_file[:-3], deadline)
            done += 1
            left = len(pending) - done
            set_state(status="running", phase="between", done=done, left=left)
        except Exception as exc:
            failed_counts[name] = failed_counts.get(name, 0) + 1
            failed_now.append(name)
            log("task %s FAILED (%d): %s" % (name, failed_counts[name], str(exc)[:300]))
            set_state(status="running", phase="task_failed", task=name,
                      last_error=str(exc)[:300])
    # 失败必须看得见（Alpha model_validation 的教训：不允许只报好看的指标）：
    # 全灭→error；有败有成→done 但带 failed 列表，BACKUP farm_wake 由此退出 1。
    status = "error" if (failed_now and done == 0) else "done"
    set_state(status=status, done=done, left=left, failed=failed_now,
              failed_counts=failed_counts, skipped=skipped)
    log("finished: status=%s done=%d left=%d failed=%s skipped=%d"
        % (status, done, left, failed_now or "[]", skipped))
    return 0 if status == "done" else 1


if __name__ == "__main__":
    sys.exit(main())
