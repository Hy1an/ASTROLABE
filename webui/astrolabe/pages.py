"""页面与 payload 组装：把每个 URL 映射到聚合结果、CSV 导出与 bundle 响应体。"""
import csv
import io
import urllib.parse

from datetime import datetime, timezone

from . import config, feeds, loaders, metrics, signals


def api_status(ctx):
    """GET /api/status：整块运行状态（引擎 / 风控 / 产物完整性）。"""
    ctx.json(metrics.build_status_payload(ctx.is_mock, ctx.live_cnt))


def api_trades_summary(ctx):
    """GET /api/trades/summary：汇总指标，附 mode 标记供前端区分 mock/live。"""
    s = metrics.get_summary(days=ctx.days, mock=ctx.is_mock)
    s["mode"] = "mock" if ctx.is_mock else "live"
    ctx.json(s)


def api_trades_daily(ctx):
    """GET /api/trades/daily：按日聚合（笔数 / 胜率 / 手续费 / 累计盈亏）。"""
    ctx.json(metrics.get_daily_stats(days=ctx.days, mock=ctx.is_mock))


def api_trades_equity(ctx):
    """GET /api/trades/equity：累计盈亏曲线。"""
    ctx.json(metrics.get_equity_curve(days=ctx.days, mock=ctx.is_mock))


def api_trades_pairs(ctx):
    """GET /api/trades/pairs：按标的聚合的胜率与盈亏排行。"""
    ctx.json(metrics.get_pair_stats(days=ctx.days, mock=ctx.is_mock))


def api_trades_history(ctx):
    """GET /api/trades/history：已平仓交易明细（最多 500 笔）。"""
    ctx.json(metrics.get_trades(days=ctx.days, mock=ctx.is_mock))


def api_trades_open(ctx):
    """GET /api/trades/open：当前持仓（引擎 status + 本地库对账）。"""
    ctx.json(metrics.get_open_trades_data(mock=ctx.is_mock))


def api_alerts(ctx):
    """GET /api/alerts：告警流水（补齐 level/message/time）。"""
    ctx.json(feeds.build_alerts(ctx.is_mock))


def api_agent(ctx):
    """GET /api/agent：巡检晨报正文。"""
    ctx.json(feeds.build_agent(ctx.is_mock))


def api_intel(ctx):
    """GET /api/intel：行情情报列表（正文 + meta）。"""
    ctx.json(feeds.build_intel(ctx.is_mock))


def api_decisions(ctx):
    """GET /api/decisions：治理与审计决策记录。"""
    ctx.json(feeds.build_decisions(ctx.is_mock))


def api_signal(ctx):
    """GET /api/signal：4H 突破信号快照（25 对）。"""
    ctx.json(signals.get_signal_data(mock=ctx.is_mock))


def api_signal_history(ctx):
    """GET /api/signal/history：信号回放核对（最多 90 天）。"""
    ctx.json(signals.get_signal_history(days=min(ctx.days, 90), mock=ctx.is_mock))


def api_bundle(ctx):
    """GET /api/bundle：一次请求返回全部面板数据，减少隧道往返。

    各面板并发计算，总耗时取最慢的一项而不是累加；任一面板失败只影响自己那一格。
    """
    days = ctx.days
    is_mock = ctx.is_mock
    _mode = "mock" if is_mock else "live"
    # 5 个面板共用同一批已平仓交易：本请求内只查一次库（见 metrics.trades_memo_begin）
    metrics.trades_memo_begin()
    try:
        _bundle_jobs(ctx, days, is_mock, _mode)
    finally:
        metrics.trades_memo_end()


def _bundle_jobs(ctx, days, is_mock, _mode):
    """bundle 的各面板并发计算体（独立成函数以便外层统一开关交易列表复用）。"""
    _hist_days = max(30, min(days, 90))
    if not is_mock:
        # 若信号与历史均未命中缓存，预拉单批 25 对 K 线复用给两者，避免并发发 50 次 Freqtrade 请求
        if signals.signal_cache_empty():
            signals._refresh_signal_bundle_sync(days=_hist_days)
    _jobs = {
        "summary": lambda: dict(metrics.get_summary(days=days, mock=is_mock), mode=_mode),
        "status": lambda: metrics.build_status_payload(is_mock, ctx.live_cnt),
        "daily": lambda: metrics.get_daily_stats(days=days, mock=is_mock),
        "equity": lambda: metrics.get_equity_curve(days=days, mock=is_mock),
        "pairs": lambda: metrics.get_pair_stats(days=days, mock=is_mock),
        "history": lambda: metrics.get_trades(days=days, mock=is_mock),
        "open": lambda: metrics.get_open_trades_data(mock=is_mock),
        "alerts": lambda: feeds.build_alerts(is_mock),
        "agent": lambda: feeds.build_agent(is_mock),
        "intel": lambda: feeds.build_intel(is_mock),
        "decisions": lambda: feeds.build_decisions(is_mock),
        "signal": lambda: signals.get_signal_data(mock=is_mock),
        "signal_history": lambda: signals.get_signal_history(days=_hist_days, mock=is_mock),
    }
    out = {"mode": _mode, "ts": datetime.now(timezone.utc).isoformat()}
    try:
        from concurrent.futures import ThreadPoolExecutor
        with ThreadPoolExecutor(max_workers=8) as ex:
            futs = {k: ex.submit(fn) for k, fn in _jobs.items()}
            for k, fu in futs.items():
                try:
                    out[k] = fu.result(timeout=30)
                except Exception as e:
                    out[k] = {"error": str(e)}
    except Exception:
        for k, fn in _jobs.items():
            try:
                out[k] = fn()
            except Exception as e:
                out[k] = {"error": str(e)}
    ctx.json(out)


def api_export_trades_csv(ctx):
    """GET /api/export/trades.csv：交易明细 CSV（带 BOM，Excel 直接打开中文不乱码）。"""
    trades = metrics.get_trades(days=ctx.days, mock=ctx.is_mock)
    output = io.StringIO()
    writer = csv.writer(output)
    writer.writerow(["ID", "交易对", "开仓时间", "平仓时间", "开仓价", "平仓价", "数量", "盈亏%", "净盈亏(USDT)", "开仓费(USDT)", "平仓费(USDT)", "出场原因"])
    for t in trades:
        pnl_abs = t.get("close_profit_abs") if t.get("close_profit_abs") is not None else t.get("profit_abs", 0.0)
        writer.writerow([
            t.get("id"),
            t.get("pair"),
            t.get("open_date"),
            t.get("close_date"),
            t.get("open_rate"),
            t.get("close_rate"),
            t.get("amount"),
            round((t.get("close_profit", 0) or 0) * 100, 2),
            pnl_abs,
            t.get("fee_open", 0.0) or 0.0,
            t.get("fee_close", 0.0) or 0.0,
            t.get("exit_reason", "--")
        ])
    ctx.csv(f"trades_history_{datetime.now().strftime('%Y%m%d')}.csv", output.getvalue())


def api_export_daily_csv(ctx):
    """GET /api/export/daily.csv：按日绩效 CSV（含累计盈亏列）。"""
    stats = metrics.get_daily_stats(days=ctx.days, mock=ctx.is_mock)
    output = io.StringIO()
    writer = csv.writer(output)
    writer.writerow(["日期", "成交笔数", "胜场", "负场", "胜率%", "当日交易量(USDT)", "当日手续费(USDT)", "净盈亏(USDT)", "累计盈亏(USDT)"])
    for s in stats:
        writer.writerow([
            s.get("day"),
            s.get("trades"),
            s.get("wins"),
            s.get("losses"),
            s.get("win_rate"),
            s.get("volume"),
            s.get("fees"),
            s.get("pnl"),
            s.get("cum_pnl")
        ])
    ctx.csv(f"daily_performance_{datetime.now().strftime('%Y%m%d')}.csv", output.getvalue())


def api_healthz(ctx):
    """GET /api/healthz：存活探针（给监控 / 反代用，不查库不连引擎）。"""
    ctx.json({"status": "ok", "app": "ASTROLABE WebUI", "time": datetime.now(timezone.utc).isoformat()})


def api_ft(ctx):
    """GET /api/ft：只读调试通道，仅放行白名单内的 Freqtrade 查询端点。"""
    fep = ctx.qs.get("ep", ["/api/v1/ping"])[0]
    parsed_fep = urllib.parse.urlparse(fep)
    if (
        not parsed_fep.scheme
        and not parsed_fep.netloc
        and parsed_fep.path in config.ALLOWED_FT_ENDPOINTS
        and ".." not in fep
        and "\n" not in fep
        and "\r" not in fep
    ):
        ctx.json(loaders.engine_get()(fep))
    else:
        ctx.json({"error": "forbidden"}, 403)
