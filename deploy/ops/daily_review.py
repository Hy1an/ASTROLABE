#!/usr/bin/env python3
"""Read-only daily review. Writes derived reports only; never approves a strategy."""
import argparse
from collections import Counter
from contextlib import closing
from datetime import datetime, timedelta, timezone
import hashlib
import json
import math
from pathlib import Path
import sqlite3

UTC = timezone.utc


def timestamp(value):
    dt = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    return dt.replace(tzinfo=UTC) if dt.tzinfo is None else dt.astimezone(UTC)


def build_review(root, now=None):
    root = Path(root)
    now = timestamp(now) if now is not None else datetime.now(UTC)
    issues = []

    def read_json(relative, required=True):
        try:
            value = json.loads((root / relative).read_text(encoding="utf-8"))
            if not isinstance(value, dict):
                raise ValueError("expected object")
            return value
        except (OSError, ValueError):
            if required:
                issues.append("unavailable:" + relative)
            return None

    freeze = read_json("freeze.json") or {}
    config = read_json("user_data/config.json") or {}
    try:
        frozen = timestamp(freeze["frozen_at"])
        if frozen > now:
            raise ValueError("future freeze")
    except (KeyError, ValueError, TypeError):
        frozen = None
        issues.append("invalid_frozen_at")

    for key, relative in [
        ("config_sha256", "user_data/config.json"),
        ("strategy_sha256", "user_data/strategies/EmaBreakout.py"),
    ]:
        try:
            actual = hashlib.sha256((root / relative).read_bytes()).hexdigest()
            if actual != freeze.get(key):
                issues.append("freeze_mismatch:" + key)
        except OSError:
            issues.append("unavailable:" + relative)
    if config.get("dry_run") is not True:
        issues.append("dry_run_not_confirmed")

    rows = []
    db_ok = False
    try:
        uri = (root / "user_data/tradesv3.sqlite").resolve().as_uri() + "?mode=ro"
        with closing(sqlite3.connect(uri, uri=True, timeout=10)) as connection:
            connection.execute("PRAGMA busy_timeout=10000")
            connection.row_factory = sqlite3.Row
            rows = [dict(r) for r in connection.execute(
                "SELECT id, pair, is_open, open_date, close_date, close_profit_abs, "
                "stake_amount FROM trades")]
        db_ok = True
    except sqlite3.Error:
        issues.append("trade_database_unavailable")

    cohort = []
    excluded = 0
    for row in rows:
        try:
            opened = timestamp(row["open_date"])
            if frozen is None or opened < frozen:
                excluded += 1
                continue
            if opened > now:
                raise ValueError("future entry")
            closed = None if row["is_open"] else timestamp(row["close_date"])
            if closed is not None:
                pnl = float(row["close_profit_abs"])
                if closed > now or closed < opened or not math.isfinite(pnl):
                    raise ValueError("invalid close")
            else:
                pnl = None
            cohort.append({"id": row["id"], "pair": row["pair"],
                           "opened": opened, "closed": closed, "pnl": pnl})
        except (ValueError, TypeError, KeyError):
            issues.append("invalid_trade:" + str(row.get("id", "unknown")))

    elapsed = (now - frozen).total_seconds() / 86400 if frozen else None
    today = now.replace(hour=0, minute=0, second=0, microsecond=0)
    yesterday = today - timedelta(days=1)

    def stats(start, end):
        if frozen is None or not db_ok:
            return None
        start = min(max(start, frozen), end)
        closed = [r for r in cohort if r["closed"] and start <= r["closed"] < end]
        return {
            "start": start.isoformat(), "end": end.isoformat(),
            "observed_days": max(0, (end - start).total_seconds() / 86400),
            "entries": sum(start <= r["opened"] < end for r in cohort),
            "closed_trades": len(closed),
            "realized_pnl_u": sum(r["pnl"] for r in closed),
            "active_entry_days": len({r["opened"].date() for r in cohort
                                      if start <= r["opened"] < end}),
        }

    period_stats = {
        "previous_utc_day": stats(yesterday, today),
        "rolling_7d": stats(now - timedelta(days=7), now),
        "rolling_28d": stats(now - timedelta(days=28), now),
        "since_freeze": stats(frozen, now) if frozen else None,
    }
    ledger = root / "user_data/reports/decisions.jsonl"
    reasons = Counter()
    ledger_available = ledger.exists()
    ledger_count = 0
    seen = set()
    if ledger_available and frozen:
        try:
            with ledger.open(encoding="utf-8") as stream:
                for line in stream:
                    try:
                        event = json.loads(line)
                        at = timestamp(event["ts"])
                        if not max(frozen, now - timedelta(days=7)) <= at < now:
                            continue
                        # UTC candle boundaries, independent of freeze time and polling rate.
                        key = (int(at.timestamp()) // 14400, event.get("pair"),
                               event.get("stage"), event.get("reason"))
                        if key not in seen:
                            seen.add(key)
                            reasons[str(event.get("reason", "unknown"))] += 1
                        ledger_count += 1
                    except (ValueError, KeyError, TypeError):
                        issues.append("invalid_decision_event")
        except OSError:
            ledger_available = False
    if not ledger_available or ledger_count == 0:
        issues.append("decision_evidence_missing:no_signal_vs_rejection_unknown")

    old_report = read_json("reports/p5_status.json", required=False)
    if old_report is None:
        issues.append("p5_snapshot_unavailable")
    else:
        try:
            generated = timestamp(old_report["generated_at"])
            if not frozen or timestamp(old_report["frozen_at"]) != frozen:
                issues.append("p5_snapshot_wrong_freeze")
            if generated > now or (now - generated).total_seconds() > 26 * 3600:
                issues.append("p5_snapshot_stale_or_future")
        except (KeyError, ValueError, TypeError):
            issues.append("p5_snapshot_invalid")

    n = sum(r["closed"] is not None for r in cohort) if db_ok and frozen else None
    invalid_counts = any(x.startswith(("invalid_trade:", "freeze_mismatch:", "invalid_frozen_at"))
                         for x in issues)
    rate = n / elapsed if (not invalid_counts and n is not None and elapsed
                          and elapsed >= 28 and n >= 10) else None
    projection = None if rate is None else {
        "closed_per_day": rate,
        "estimated_additional_days_to_30": max(0, 30 - n) / rate,
        "note": "描述过去的速率推算，不是成交保证，也未证明盈利。",
    }
    return {
        "generated_at": now.isoformat(), "freeze_version": freeze.get("version"),
        "frozen_at": frozen.isoformat() if frozen else None,
        "mode": "dry-run" if config.get("dry_run") is True else "unknown",
        "parameters": {k: config.get(k) for k in
                       ["stake_amount", "max_open_trades", "timeframe", "dry_run_wallet"]},
        "periods": period_stats, "excluded_pre_freeze_trades": excluded,
        "open_trades_in_cohort": sum(r["closed"] is None for r in cohort) if db_ok and frozen else None,
        "decisions_7d": {"available": ledger_available, "raw_events": ledger_count,
                         "deduplicated_stage_reason_counts": dict(reasons),
                         "note": "阶段/原因事件不是订单数；没有记录不能推断没有信号。"},
        "frequency_projection": projection,
        "p5_progress": {"elapsed_days": elapsed, "closed_trades": n,
                        "minimum_time_and_count_reached": bool(
                            elapsed is not None and elapsed >= 84 and n is not None and n >= 30),
                        "release_decision": "NOT_EVALUATED",
                        "note": "84 天和 30 笔只是最低条件，尚需覆盖率、统计证据及人工授权。"},
        "issues": sorted(set(issues)),
        "next_action": "先修证据链；维持冻结策略" if issues else "继续观察；每周审阅研究假设",
        "caveats": [
            "PnL 仅冻结后入场的已平仓模拟交易，使用引擎 close_profit_abs；不含浮亏和维护成本。",
            "跨冻结持仓不并入新策略统计；未平仓与退出管理继续由引擎负责。",
            "dry-run 合成限价没有真实排队、深度；历史收盘价扫描曾高估收益约 34%。",
            "本报告不计算发布显著性，不把每日查看当作新的检验或自动采用策略。",
        ],
    }


def markdown(report):
    lines = ["# 每日复盘与频次诊断", "",
             f"- 生成时间（UTC）：{report['generated_at']}",
             f"- 模式：{report['mode']}；冻结：{report['freeze_version']} / {report['frozen_at']}",
             f"- 建议：{report['next_action']}", "",
             "| 区间 | 观察天数 | 入场 | 闭合 | 已实现模拟盈亏 U | 有入场的天数 |",
             "|---|---:|---:|---:|---:|---:|"]
    for name, record in report["periods"].items():
        if record is None:
            lines.append(f"| {name} | 未知 | 未知 | 未知 | 未知 | 未知 |")
        else:
            lines.append(f"| {name} | {record['observed_days']:.2f} | {record['entries']} | "
                         f"{record['closed_trades']} | {record['realized_pnl_u']:+.5f} | "
                         f"{record['active_entry_days']} |")
    projection = report["frequency_projection"]
    lines += ["", "频次推算：" + (json.dumps(projection, ensure_ascii=False) if projection else
              "样本不足（至少观察 28 天且闭合 10 笔才按本版本实测速率推算）。"),
              "", "## 近 7 天决策证据", "", "```json",
              json.dumps(report["decisions_7d"], ensure_ascii=False, indent=2), "```",
              "", "## 待处理", ""]
    lines += ["- " + issue for issue in report["issues"]] or ["- 无新增证据完整性问题。"]
    lines += ["", "P5 发布判定：NOT_EVALUATED；不因时间或笔数到达而自动放行。", ""]
    lines += ["- " + item for item in report["caveats"]]
    return "\n".join(lines) + "\n"


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, default=Path("/srv/ft-dryrun"))
    parser.add_argument("--now", help="ISO UTC timestamp, for reproducible audits")
    parser.add_argument("--write", action="store_true", help="write derived reports under root/reports")
    args = parser.parse_args()
    report = build_review(args.root, args.now)
    if args.write:
        output = args.root / "reports/daily_review"
        output.mkdir(parents=True, exist_ok=True)
        label = timestamp(report["generated_at"]).strftime("%Y-%m-%d")
        for name, body in [(label + ".json", json.dumps(report, ensure_ascii=False, indent=2)),
                           (label + ".md", markdown(report))]:
            target = output / name
            temporary = target.with_suffix(target.suffix + ".tmp")
            temporary.write_text(body + "\n", encoding="utf-8")
            temporary.replace(target)
    print(json.dumps(report, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
