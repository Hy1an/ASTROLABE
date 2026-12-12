"""信号扫描与历史回放：4H 突破信号快照、回放核对与三级缓存（含后台刷新）。"""
import os
import threading
import time
import urllib.parse

from datetime import datetime, timezone, timedelta

from . import paths
from . import mock as mock_data
from .loaders import dbq, engine_get, get_frozen_pairs, parallel_map, rj, rjl, _parse_iso_dt

_SIG_CACHE = {"t": 0.0, "data": None, "ok": False}
_SIG_HIST_RAW = {"t": 0.0, "max_days": 0, "rows": [], "engine_start": None, "updated": None, "ok": False}
_SIG_HIST_CACHE = {}
_CACHE_LOCK = threading.Lock()
_SIG_REFRESH_LOCK = threading.Lock()
_SIG_REFRESHING = False
_SIG_STALE_MAX = 1800.0  # 4H K 线：30 分钟内允许 stale-while-revalidate 秒返

def _signal_item_from_candle_data(pair, d, now=None):
    """从单个标的的 pair_candles 返回中提取最新一根 K 线的信号状态。"""
    now = now or datetime.now(timezone.utc)
    item = {"pair": pair}
    if not isinstance(d, dict) or "error" in d or not d.get("data"):
        item["error"] = (d or {}).get("error") or "no_candle_data"
        item["signal"] = "error"
        return item
    row = dict(zip(d.get("columns") or [], d["data"][-1]))

    def _num(k):
        try:
            return float(row.get(k))
        except (TypeError, ValueError):
            return None

    close, ema20, ema60, hh20 = _num("close"), _num("ema20"), _num("ema60"), _num("hh20")
    vol = _num("volume")
    trend_ok = ema20 is not None and ema60 is not None and ema20 > ema60
    breakout_ok = close is not None and hh20 is not None and close > hh20 and (vol or 0) > 0
    gap_pct = round((hh20 - close) / close * 100.0, 3) if (hh20 is not None and close) else None
    dev_pct = round((close - ema20) / ema20 * 100.0, 3) if (ema20 and close) else None
    age_h = None
    try:
        ts = str(row.get("date") or "").replace("Z", "+00:00")
        age_h = round((now - datetime.fromisoformat(ts)).total_seconds() / 3600.0, 1)
    except Exception:
        pass
    item.update({
        "close": close, "ema20": ema20, "ema60": ema60, "hh20": hh20,
        "trend_ok": trend_ok, "breakout_ok": breakout_ok,
        "gap_pct": gap_pct, "dev_ema20_pct": dev_pct,
        "last_candle": row.get("date"), "age_hours": age_h,
        "signal": "enter" if (trend_ok and breakout_ok) else ("wait_breakout" if trend_ok else "no_trend"),
    })
    return item

def _refresh_signal_bundle_sync(days=90):
    """单批并发拉取 25 个交易对 K 线，同时更新现时信号与历史信号回放缓存（消除 50 次重复请求）。"""
    now = datetime.now(timezone.utc)
    hist_days = max(30, min(int(days or 90), 90))
    limit = max(30, min(500, int(hist_days * 6) + 10))
    pairs_list = get_frozen_pairs()

    by_pair = {}
    for t in dbq("SELECT id, pair, open_date, close_profit_abs FROM trades"):
        dt = _parse_iso_dt(t.get("open_date"))
        if dt:
            by_pair.setdefault(t.get("pair"), []).append((dt, t))
    started = engine_start_time()
    cutoff = now - timedelta(days=hist_days)

    def _fetch_pair(pair):
        d = engine_get()("/api/v1/pair_candles?pair=%s&timeframe=4h&limit=%d" % (urllib.parse.quote(pair, safe=""), limit))
        sig_item = _signal_item_from_candle_data(pair, d, now=now)
        hist_rows = []
        if isinstance(d, dict) and "error" not in d and d.get("data"):
            cols = d.get("columns") or []
            try:
                i_sig, i_date, i_close = cols.index("enter_long"), cols.index("date"), cols.index("close")
            except ValueError:
                i_sig = i_date = i_close = -1
            if i_sig >= 0:
                for r in d["data"]:
                    if r[i_sig] != 1:
                        continue
                    dt = _parse_iso_dt(r[i_date])
                    if not dt or dt < cutoff:
                        continue
                    hit = None
                    for tdt, t in by_pair.get(pair, []):
                        if abs((tdt - dt).total_seconds()) <= 4 * 3600:
                            hit = t
                            break
                    if hit:
                        reason = "已成交"
                    elif started and dt < started:
                        reason = "引擎启动前的信号（%s UTC 才启动）" % started.strftime("%m-%d %H:%M")
                    else:
                        reason = "引擎运行中但未开仓（风控闸门或最小名义额拦截）"
                    hist_rows.append({
                        "pair": pair,
                        "ts": r[i_date],
                        "close": r[i_close],
                        "traded": hit is not None,
                        "trade_id": hit.get("id") if hit else None,
                        "pnl": hit.get("close_profit_abs") if hit else None,
                        "reason": reason,
                    })
        return sig_item, hist_rows

    results = parallel_map(_fetch_pair, pairs_list)
    pairs_out = [sig for sig, _ in results]
    all_rows = [r for _, rows in results for r in rows]
    all_rows.sort(key=lambda x: str(x["ts"]), reverse=True)
    ok = any("error" not in x for x in pairs_out)
    updated_str = now.strftime("%Y-%m-%d %H:%M:%S UTC")

    sig_res = {
        "timeframe": "4h",
        "rule": "EMA20 > EMA60 且 收盘价 > 前 20 根最高价",
        "updated": updated_str,
        "trend_count": sum(1 for x in pairs_out if x.get("trend_ok")),
        "signal_count": sum(1 for x in pairs_out if x.get("signal") == "enter"),
        "pairs": pairs_out,
    }
    eng_start_str = started.strftime("%Y-%m-%d %H:%M UTC") if started else None
    hist_res = {
        "days": hist_days,
        "count": len(all_rows),
        "traded_count": sum(1 for r in all_rows if r["traded"]),
        "engine_start": eng_start_str,
        "updated": updated_str,
        "rows": all_rows,
    }
    ts_done = time.time()
    with _CACHE_LOCK:
        _SIG_CACHE.update({"t": ts_done, "data": sig_res, "ok": ok})
        _SIG_HIST_RAW.update({
            "t": ts_done, "max_days": hist_days, "rows": all_rows,
            "engine_start": eng_start_str, "updated": updated_str, "ok": ok,
        })
        _SIG_HIST_CACHE[hist_days] = {"t": ts_done, "data": hist_res, "ok": ok}
    return sig_res, hist_res

def _trigger_bg_signal_refresh(days=90):
    """非阻塞触发单实例后台刷新（stale-while-revalidate 防并发雪崩）。"""
    global _SIG_REFRESHING
    with _SIG_REFRESH_LOCK:
        if _SIG_REFRESHING:
            return
        _SIG_REFRESHING = True

    def _run():
        global _SIG_REFRESHING
        try:
            _refresh_signal_bundle_sync(days=days)
        except Exception:
            pass
        finally:
            with _SIG_REFRESH_LOCK:
                _SIG_REFRESHING = False

    threading.Thread(target=_run, daemon=True).start()

def get_signal_data(ttl=60.0, mock=False):
    """按策略入场规则（EMA20>EMA60 且 收盘>前20根最高价）计算白名单标的当前信号状态。"""
    if mock:
        return mock_data.signal_data()
    now_ts = time.time()
    with _CACHE_LOCK:
        cached = _SIG_CACHE.get("data")
        age = now_ts - _SIG_CACHE.get("t", 0.0)
        ok = _SIG_CACHE.get("ok", False)
        if cached is not None and age < ttl and (ok or age < 15.0):
            return cached
        if cached is not None and ok and age < _SIG_STALE_MAX:
            _trigger_bg_signal_refresh(days=90)
            return cached
    sig_res, _ = _refresh_signal_bundle_sync(days=90)
    return sig_res

def engine_start_time():
    """从 freqtrade 日志首行推断引擎启动时间（UTC）；取不到返回 None。"""
    try:
        p = os.path.join(paths.FT_ROOT, "user_data", "logs", "freqtrade.log")
        with open(p, encoding="utf-8", errors="ignore") as f:
            head = f.readline()[:19]
        return datetime.strptime(head, "%Y-%m-%d %H:%M:%S").replace(tzinfo=timezone.utc)
    except Exception:
        return None

def _slice_hist_res(raw_rows, days, engine_start, updated):
    now = datetime.now(timezone.utc)
    cutoff = now - timedelta(days=days)
    filtered = []
    for r in raw_rows:
        dt = _parse_iso_dt(r.get("ts"))
        if dt and dt >= cutoff:
            filtered.append(r)
    return {
        "days": days,
        "count": len(filtered),
        "traded_count": sum(1 for r in filtered if r.get("traded")),
        "engine_start": engine_start,
        "updated": updated,
        "rows": filtered,
    }

def get_signal_history(days=30, ttl=300.0, mock=False):
    """历史入场信号回放：策略在哪些 4H 收盘触发过 enter_long，以及当时是否真的成交。"""
    if mock:
        return mock_data.signal_history(days=days)
    now_ts = time.time()
    with _CACHE_LOCK:
        hit = _SIG_HIST_CACHE.get(days)
        if hit:
            age = now_ts - hit["t"]
            ok = hit.get("ok", False)
            if age < ttl and (ok or age < 15.0):
                return hit["data"]
            if ok and age < _SIG_STALE_MAX:
                _trigger_bg_signal_refresh(days=max(90, days))
                return hit["data"]
        raw_t = _SIG_HIST_RAW.get("t", 0.0)
        raw_ok = _SIG_HIST_RAW.get("ok", False)
        raw_days = _SIG_HIST_RAW.get("max_days", 0)
        if raw_t > 0 and raw_days >= days:
            raw_age = now_ts - raw_t
            if (raw_age < ttl and (raw_ok or raw_age < 15.0)) or (raw_ok and raw_age < _SIG_STALE_MAX):
                if raw_age >= ttl and raw_ok:
                    _trigger_bg_signal_refresh(days=max(90, raw_days))
                res = _slice_hist_res(
                    _SIG_HIST_RAW["rows"], days,
                    _SIG_HIST_RAW.get("engine_start"), _SIG_HIST_RAW.get("updated"),
                )
                _SIG_HIST_CACHE[days] = {"t": raw_t, "data": res, "ok": raw_ok}
                return res

    _, hist_res = _refresh_signal_bundle_sync(days=max(90, days))
    if days == hist_res.get("days"):
        return hist_res
    with _CACHE_LOCK:
        return _slice_hist_res(
            _SIG_HIST_RAW["rows"], days,
            _SIG_HIST_RAW.get("engine_start"), _SIG_HIST_RAW.get("updated"),
        )

def _warmup_caches():
    """启动后后台预热 25 标的 4H K 线与信号缓存，消除首屏冷启动 5 秒延迟。"""
    if os.environ.get("WEBUI_NO_WARMUP") == "1":
        return
    try:
        _refresh_signal_bundle_sync(days=90)
    except Exception:
        pass


def signal_cache_empty():
    """信号缓存里是否还没有可用快照（bundle 需要先预拉一批 K 线时用）。"""
    with _CACHE_LOCK:
        return _SIG_CACHE.get("data") is None
