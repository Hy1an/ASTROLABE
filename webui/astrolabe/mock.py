"""演示模式（DEMO）数据：全站 mock 数据集的唯一来源，只做确定性造数与样例文案。"""
import random

from datetime import datetime, timezone, timedelta

from . import config
from .loaders import get_frozen_pairs

# 交易数据集
def generate_mock_dataset():
    rng = random.Random(20261114)
    now = datetime.now(timezone.utc)
    base_prices = {
        "BTC/USDT": 88500.0, "ETH/USDT": 3120.0, "SOL/USDT": 215.0,
        "XRP/USDT": 0.85, "DOGE/USDT": 0.38, "LINK/USDT": 14.5,
        "UNI/USDT": 9.2, "NEAR/USDT": 5.8, "ADA/USDT": 0.72,
        "ARB/USDT": 0.95, "BCH/USDT": 460.0, "BNB/USDT": 620.0,
        "ENA/USDT": 0.65, "FIL/USDT": 4.8, "GRAM/USDT": 0.025,
        "HYPE/USDT": 18.0, "OKB/USDT": 48.0, "ONDO/USDT": 1.15,
        "PEPE/USDT": 0.000018, "STX/USDT": 1.85, "SUI/USDT": 3.2,
        "TRUMP/USDT": 24.0, "TRX/USDT": 0.19, "WLD/USDT": 2.4,
        "ZEC/USDT": 42.0,
    }

    trades = []
    stake_amount = 4.0  # 与 freeze.json v4.6 一致：4.0 USDT（WALLET-1 100U 本金的 4%）
    days_span = 45
    t_id = 1001

    # 45 天产生约 52 笔交易 (符合 4H 突破低频特性，平均每天 1~2 笔)
    for day_offset in range(days_span, 0, -1):
        d = now - timedelta(days=day_offset)
        # 每天 0 到 3 笔交易
        n_today = rng.choices([0, 1, 2, 3], weights=[0.25, 0.45, 0.20, 0.10])[0]
        for _ in range(n_today):
            pair = rng.choice(config.FROZEN_PAIRS)
            base_p = base_prices.get(pair, 2.5)
            
            # 持续 4H 到 48H
            hold_hours = rng.choice([4, 8, 12, 16, 24, 36, 48])
            open_dt = d + timedelta(hours=rng.randint(0, 18), minutes=rng.randint(0, 59))
            close_dt = open_dt + timedelta(hours=hold_hours)

            # 突破策略收益分布：胜率约 54%，盈亏比约 1.8
            is_win = rng.random() < 0.54
            if is_win:
                pct = rng.uniform(0.015, 0.085)  # +1.5% ~ +8.5%
                reason = rng.choice(["roi", "roi", "trailing_stop_loss", "exit_signal"])
            else:
                pct = -rng.uniform(0.012, 0.031) # -1.2% ~ -3.1% (止损上限 3%)
                reason = rng.choice(["stop_loss", "stop_loss", "exit_signal"])

            prec = 8 if base_p < 0.01 else (6 if base_p < 1 else 4)
            open_rate = round(base_p * rng.uniform(0.96, 1.04), prec)
            if open_rate <= 0:
                open_rate = max(base_p, 1e-8)
            close_rate = round(open_rate * (1.0 + pct), prec)
            amount = round(stake_amount / open_rate, 6)
            
            # 手续费 0.15% 单边 (与 v4.6 冻结口径一致)
            fee_open = round(stake_amount * 0.0015, 6)
            fee_close = round(stake_amount * (1.0 + pct) * 0.0015, 6)
            
            profit_abs = round(stake_amount * pct - (fee_open + fee_close), 6)
            close_profit = round(profit_abs / stake_amount, 6)

            trades.append({
                "id": t_id,
                "pair": pair,
                "open_date": open_dt.strftime("%Y-%m-%d %H:%M:%S"),
                "close_date": close_dt.strftime("%Y-%m-%d %H:%M:%S"),
                "open_rate": open_rate,
                "close_rate": close_rate,
                "close_profit": close_profit,
                "close_profit_abs": profit_abs,
                "profit_abs": profit_abs,
                "stake_amount": stake_amount,
                "amount": amount,
                "fee_open": fee_open,
                "fee_close": fee_close,
                "exit_reason": reason,
                "is_short": 0
            })
            t_id += 1

    trades.sort(key=lambda x: x["close_date"])
    return trades

MOCK_TRADES = generate_mock_dataset()

def mock_trades(days=90):
    """按天过滤的演示交易（与 metrics.get_trades(mock=True) 同口径）。"""
    cut = (datetime.now(timezone.utc) - timedelta(days=days)).strftime("%Y-%m-%d")
    return [t for t in MOCK_TRADES if t["close_date"] >= cut]


# 信号快照
def signal_data():
    """仿真模式下的 25 标的一览信号（离线或演示模式下不报错、状态分布逼真）。"""
    now = datetime.now(timezone.utc)
    bucket_hour = (now.hour // 4) * 4
    candle_dt = now.replace(hour=bucket_hour, minute=0, second=0, microsecond=0)
    candle_str = candle_dt.strftime("%Y-%m-%dT%H:%M:%S+00:00")
    pairs = get_frozen_pairs()
    out = []
    # 常见参考价格，让仿真信号数值贴近真实币价量级
    ref_px = {
        "BTC/USDT": 91250.0, "ETH/USDT": 3180.0, "SOL/USDT": 218.45, "XRP/USDT": 1.12,
        "DOGE/USDT": 0.365, "LINK/USDT": 14.8, "UNI/USDT": 9.45, "NEAR/USDT": 5.82,
        "ADA/USDT": 0.72, "ARB/USDT": 0.68, "BCH/USDT": 442.0, "BNB/USDT": 628.0,
        "ENA/USDT": 0.58, "FIL/USDT": 4.45, "GRAM/USDT": 0.0042, "HYPE/USDT": 24.6,
        "OKB/USDT": 49.8, "ONDO/USDT": 1.04, "PEPE/USDT": 0.0000182, "STX/USDT": 1.88,
        "SUI/USDT": 3.42, "TRUMP/USDT": 18.5, "TRX/USDT": 0.215, "WLD/USDT": 2.34,
        "ZEC/USDT": 48.2,
    }
    for idx, pair in enumerate(pairs):
        rng = random.Random(f"sig-{pair}-{candle_str}")
        px = ref_px.get(pair, round(rng.uniform(0.5, 50.0), 4))
        # 约 2 对 enter，5 对 wait_breakout，其余 no_trend
        if idx in (2, 20):
            sig = "enter"
            trend_ok, breakout_ok = True, True
            ema20 = px * 0.985
            ema60 = px * 0.962
            hh20 = px * 0.996
        elif idx in (0, 1, 5, 11, 15):
            sig = "wait_breakout"
            trend_ok, breakout_ok = True, False
            ema20 = px * 0.991
            ema60 = px * 0.974
            hh20 = px * (1.0 + rng.uniform(0.004, 0.022))
        else:
            sig = "no_trend"
            trend_ok, breakout_ok = False, False
            ema20 = px * (1.0 - rng.uniform(0.004, 0.025))
            ema60 = px * (1.0 + rng.uniform(0.003, 0.028))
            hh20 = px * (1.0 + rng.uniform(0.015, 0.065))
        gap_pct = round((hh20 - px) / px * 100.0, 3)
        dev_pct = round((px - ema20) / ema20 * 100.0, 3)
        dec = 7 if px < 0.01 else (4 if px < 1 else 2)
        out.append({
            "pair": pair,
            "close": round(px, dec),
            "ema20": round(ema20, dec),
            "ema60": round(ema60, dec),
            "hh20": round(hh20, dec),
            "trend_ok": trend_ok,
            "breakout_ok": breakout_ok,
            "gap_pct": gap_pct,
            "dev_ema20_pct": dev_pct,
            "last_candle": candle_str,
            "age_hours": round((now - candle_dt).total_seconds() / 3600.0, 1),
            "signal": sig,
        })
    return {
        "timeframe": "4h",
        "rule": "EMA20 > EMA60 且 收盘价 > 前 20 根最高价",
        "updated": now.strftime("%Y-%m-%d %H:%M:%S UTC"),
        "trend_count": sum(1 for x in out if x["trend_ok"]),
        "signal_count": sum(1 for x in out if x["signal"] == "enter"),
        "pairs": out,
        "mode": "mock",
    }

# 信号历史回放
def signal_history(days=30):
    """仿真模式下的历史入场信号回放（关联确定性仿真交易）。"""
    now = datetime.now(timezone.utc)
    hist_days = max(1, min(int(days or 30), 90))
    cutoff = now - timedelta(days=hist_days)
    trades = mock_trades(hist_days)
    rows = []
    for t in trades[:12]:
        rows.append({
            "pair": t["pair"],
            "ts": t["open_date"] + "+00:00" if "+" not in str(t["open_date"]) else t["open_date"],
            "close": t["open_rate"],
            "traded": True,
            "trade_id": t["id"],
            "pnl": t["close_profit_abs"],
            "reason": "已成交",
        })
    # 补充若干被并发上限/最小名义额拦截的历史信号样本
    skipped_samples = [
        ("ETH/USDT", 2, 3195.4, "引擎运行中但未开仓（风控闸门或最小名义额拦截）"),
        ("BNB/USDT", 6, 624.8, "引擎运行中但未开仓（风控闸门或最小名义额拦截）"),
        ("HYPE/USDT", 11, 23.95, "引擎运行中但未开仓（风控闸门或最小名义额拦截）"),
    ]
    for pair, days_ago, px, reason in skipped_samples:
        dt = (now - timedelta(days=days_ago, hours=4)).replace(minute=0, second=0, microsecond=0)
        if dt >= cutoff:
            rows.append({
                "pair": pair,
                "ts": dt.strftime("%Y-%m-%dT%H:%M:%S+00:00"),
                "close": px,
                "traded": False,
                "trade_id": None,
                "pnl": None,
                "reason": reason,
            })
    rows.sort(key=lambda x: str(x["ts"]), reverse=True)
    return {
        "days": hist_days,
        "count": len(rows),
        "traded_count": sum(1 for r in rows if r["traded"]),
        "engine_start": (now - timedelta(days=hist_days)).strftime("%Y-%m-%d %H:%M UTC"),
        "updated": now.strftime("%Y-%m-%d %H:%M:%S UTC"),
        "rows": rows,
        "mode": "mock",
    }

# 四类信息流样例
def demo_alerts():
    """alerts.jsonl 缺失时的 3 条演示告警。"""
    return [
        {"time": (datetime.now(timezone.utc) - timedelta(hours=2)).strftime("%Y-%m-%d %H:%M:%S"), "tag": "ft-alert", "level": "info", "message": "自检通过：sha256冻结一致，行情新鲜，备份成功"},
        {"time": (datetime.now(timezone.utc) - timedelta(hours=14)).strftime("%Y-%m-%d %H:%M:%S"), "tag": "ft-cycle", "level": "info", "message": "小时探针完成：25 对 K 线更新完毕，当前无违规漂移"},
        {"time": (datetime.now(timezone.utc) - timedelta(days=1, hours=4)).strftime("%Y-%m-%d %H:%M:%S"), "tag": "data-audit", "level": "info", "message": "日审通过：25对 4H/1H 数据完整无空洞，无跳价"}
    ]


def demo_agent_text():
    """AGENT_OUT 缺失时的巡检晨报样例。"""
    return """# ft-agent 巡检晨报 (示例)

> 时间：2026-11-15 09:00:00 CST ｜ 规则版本：v4.6 (EmaBreakout)

### 1. 引擎与环境状态
- **Freqtrade 引擎**：运行中 (docker ft-dryrun, 端口 8899)
- **行情新鲜度**：OKX 25对现货 4H 柱线最新时效正常 (最新柱体延迟 < 12m)
- **风控阈值**：100U 虚拟本金，单仓 4.0 USDT，最大持仓 4，峰值回撤熔断闸门完好

### 2. 信号与漏斗扫描
- 本周期 4H 扫描 25 个交易对，暂无突破确认。
- 近 14 天观察期内，未出现虚假下单或重复成交异常。

### 3. 运维链保障
- 异地备份至 BACKUP 已同步完成，无凭证泄露风险。
"""


def demo_intel():
    """情报目录缺失时的 2 条演示情报。"""
    return [
        {
            "name": "intel5-lfm2-2_6b-2026-11-14.md",
            "meta": {
                "model": "lfm2-2_6b",
                "day": "2026-11-14",
                "generated_at": datetime.now(timezone.utc).isoformat(),
                "novelty": {"new": 32, "followup": 2, "repeat": 6},
                "coverage": {"raw": 580, "after_filter": 344, "dedup_groups": 303}
            },
            "content": """# 链上异动与宏观情绪快报\n\n> 模型：lfm2-2_6b ｜ 审计范围：OKX 25对现货 4H ｜ 只读上下文\n\n### 1. 流动性与资金费率\n- **流动性观察**：主流币订单簿深度健康，滑点均值 < 0.03%，未出现异常挂单撤单潮。\n- **大额转移**：监测到多笔大额 USDT 换仓至跨链桥，场内买盘积蓄。\n- **波动率预期**：BTC / ETH 4H ATR 处于收敛三角形末端，密切关注 EMA 突破信号确认。\n\n### 2. 策略适配与风控门禁\n- 当前处于震荡区间，EMA 突破滤网有效过滤 94.2% 的虚假脉冲。\n- 单仓限额 4.0 USDT，最大持仓数 4，风险敞口处于安全边际以内。\n"""
        },
        {
            "name": "intel5-lfm2-2_6b-2026-11-13.md",
            "meta": {
                "model": "lfm2-2_6b",
                "day": "2026-11-13",
                "generated_at": (datetime.now(timezone.utc) - timedelta(days=1)).isoformat(),
                "novelty": {"new": 28, "followup": 5, "repeat": 8},
                "coverage": {"raw": 512, "after_filter": 310, "dedup_groups": 280}
            },
            "content": """# 主流币波动率与费率雷达\n\n- **费率走势**：全网主流币永续合约资金费率保持在中性偏多区间（年化约 4.8%）。\n- **策略适配**：当前市场结构适合网格/EMA 突破跟踪混合策略，虚假突破滤网拦截率 94.2%。\n"""
        }
    ]


def demo_decisions():
    """决策账本全空时的 12 条演示决策。"""
    now_dt = datetime.now(timezone.utc)
    pairs = ["BTC/USDT", "ETH/USDT", "SOL/USDT", "LINK/USDT", "DOGE/USDT"]
    decisions = []
    for i in range(12):
        t = (now_dt - timedelta(minutes=15 * (i + 1))).strftime("%Y-%m-%dT%H:%M:%SZ")
        pair = pairs[i % len(pairs)]
        status = "skipped" if i != 2 else "evaluated"
        reason = "EMA20与EMA50粘合未确认金叉突破" if status == "skipped" else "满足突破条件，但受限于离线沙盒观察期未开单"
        decisions.append({
            "ts": t,
            "menu": "signal",
            "pair": pair,
            "status": status,
            "choice": None if status == "skipped" else "LONG_PROBE",
            "confidence": 0.0 if status == "skipped" else 0.82,
            "reason": reason,
            "model": "lfm2-2_6b (v4.6)",
            "latency_ms": 142 + (i * 13) % 80,
            "applied": False,
            "state_digest": {"engine_running": True, "dry_run": True, "open_trades": 0, "freeze_version": "v4.6"}
        })
    return decisions
