#!/usr/bin/env python3
"""trade_review.py —— 平仓闸门（plan vs fills，纯确定性 SQLite 成交核对，无 LLM 依赖）。

原则：
  1. **只信成交与数据库**：核对买入/卖出成交腿、持仓数量、双向手续费、止盈止损方向与价格、
     持仓时长与利润算术一致性，直接产出 pass / verify_more / mismatch；
  2. **只读**：以 `mode=ro` + `PRAGMA busy_timeout=10000` 打开引擎数据库，不写交易表、不碰引擎；
  3. **异常显式告警**：仅当出现 mismatch 时走 alert.py 上报，正常平仓静默记账 reports/trade_review.jsonl。
"""

import argparse
import json
import os
import sqlite3
import subprocess
import sys
import time
from datetime import datetime, timezone

ROOT = os.environ.get("FT_ROOT", "/srv/ft-dryrun")
OPS = os.path.dirname(os.path.abspath(__file__))

DB = os.path.join(ROOT, "user_data", "tradesv3.sqlite")
STATE = os.path.join(ROOT, "reports", "trade_review_state.json")
LEDGER = os.environ.get("FT_TRADE_REVIEW_LOG") or os.path.join(ROOT, "reports", "trade_review.jsonl")
LEGACY_LEDGER = os.path.join(ROOT, "reports", "ai_decisions.jsonl")
MAX_PER_RUN = 10
AMOUNT_RTOL = 1e-6
MAX_HOLD_DAYS = 90.0
CHOICE_MAP = {
    "pass": "closed_as_planned",
    "mismatch": "mismatch",
    "verify_more": "verify_more",
}


# 路径解析
def _paths(db=None):
    root = os.environ.get("FT_ROOT", ROOT)
    db_path = db or os.path.join(root, "user_data", "tradesv3.sqlite")
    state_path = os.path.join(root, "reports", "trade_review_state.json")
    ledger_path = os.environ.get("FT_TRADE_REVIEW_LOG") or os.path.join(root, "reports", "trade_review.jsonl")
    legacy_path = os.path.join(root, "reports", "ai_decisions.jsonl")
    if not os.path.exists(legacy_path):
        archived_legacy = os.path.join(root, "reports", "ai_decisions.legacy.jsonl")
        if os.path.exists(archived_legacy):
            legacy_path = archived_legacy
    return root, db_path, state_path, ledger_path, legacy_path


# 数据库
def connect_ro(path=None):
    _, db_path, _, _, _ = _paths(path)
    if not os.path.exists(db_path):
        raise FileNotFoundError("数据库不存在：%s" % db_path)
    con = sqlite3.connect("file:%s?mode=ro" % db_path, uri=True, timeout=10)
    con.execute("PRAGMA busy_timeout=10000")
    return con


def table_cols(con, table):
    try:
        return [r[1] for r in con.execute("PRAGMA table_info(%s)" % table)]
    except sqlite3.DatabaseError:
        return []


def load_trades(con, limit=MAX_PER_RUN):
    cols = table_cols(con, "trades")
    if not cols:
        return []
    want = [c for c in ("id", "pair", "is_open", "open_rate", "close_rate",
                        "amount", "stake_amount", "open_date", "close_date",
                        "fee_open", "fee_close", "close_profit_abs", "profit_abs",
                        "exit_reason", "stop_loss", "initial_stop_loss",
                        "strategy", "timeframe", "is_short")
            if c in cols]
    q = ("SELECT %s FROM trades WHERE is_open=0 AND close_date IS NOT NULL "
         "ORDER BY close_date DESC LIMIT %d" % (",".join(want), int(limit)))
    try:
        rows = con.execute(q).fetchall()
    except sqlite3.DatabaseError:
        return []
    return [dict(zip(want, r)) for r in rows]


def load_orders(con, trade_id):
    cols = table_cols(con, "orders")
    if not cols:
        return []
    want = [c for c in ("id", "ft_pair", "ft_order_side", "ft_order_id", "status",
                        "order_type", "side", "price", "average", "amount",
                        "filled", "cost", "order_date", "order_filled_date")
            if c in cols]
    key = "ft_trade_id" if "ft_trade_id" in cols else ("trade_id" if "trade_id" in cols else None)
    if key is None:
        return []
    q = "SELECT %s FROM orders WHERE %s=? ORDER BY id" % (",".join(want), key)
    try:
        rows = con.execute(q, (trade_id,)).fetchall()
    except sqlite3.DatabaseError:
        return []
    return [dict(zip(want, r)) for r in rows]


# 判定
def fill_stats(orders):
    """成交腿统计：只算真正成交的（filled>0 且状态不为 canceled/expired）。"""
    buys, sells = [], []
    for o in orders:
        filled = float(o.get("filled") or 0.0)
        price = float(o.get("average") or o.get("price") or 0.0)
        side = (o.get("ft_order_side") or o.get("side") or "").lower()
        status = (o.get("status") or "").lower()
        if filled <= 0 or status in ("canceled", "cancelled", "expired", "rejected"):
            continue
        leg = {"price": price, "amount": filled,
               "cost": float(o.get("cost") or price * filled),
               "status": status, "type": o.get("order_type")}
        (buys if side.startswith("b") else sells).append(leg)
    return buys, sells


def _parse_dt(raw):
    if not raw:
        return None
    s = str(raw).strip().replace("Z", "+00:00")
    try:
        dt = datetime.fromisoformat(s)
        return dt.replace(tzinfo=timezone.utc) if dt.tzinfo is None else dt.astimezone(timezone.utc)
    except ValueError:
        return None


def deterministic_checks(trade, buys, sells):
    """返回 (verdict, reason, evidence)。verdict ∈ {mismatch, verify_more, pass}。"""
    ev, gaps = [], []
    n_fills = len(buys) + len(sells)

    if not buys:
        return "mismatch", "无买入成交记录，不能认定该笔交易真实发生", ["orders 表中无 filled>0 的买入腿"]
    if not sells:
        return "mismatch", "无卖出成交记录，但数据库标记已平仓", ["orders 表中无 filled>0 的卖出腿"]

    amount = float(trade.get("amount") or 0.0)
    b_amt = sum(b["amount"] for b in buys)
    s_amt = sum(s["amount"] for s in sells)
    if amount > 0:
        if abs(b_amt - amount) > max(1e-8, amount * AMOUNT_RTOL):
            return ("mismatch", "买入成交量与持仓量不符",
                    ["买入合计 %.8f / 持仓 %.8f" % (b_amt, amount)])
        if abs(s_amt - amount) > max(1e-8, amount * AMOUNT_RTOL):
            gaps.append("卖出合计 %.8f 与持仓 %.8f 有差" % (s_amt, amount))
            ev.append("卖出腿数量差 %.3e" % abs(s_amt - amount))
    else:
        gaps.append("持仓量为 0，无法核对数量")

    if trade.get("fee_open") is None or trade.get("fee_close") is None:
        gaps.append("缺手续费字段")
        ev.append("fee_open/fee_close 缺失")

    for k in ("open_rate", "close_rate"):
        v = trade.get(k)
        if v is None or float(v) <= 0:
            return "mismatch", "%s 非法" % k, ["%s=%r" % (k, v)]

    open_rate = float(trade["open_rate"])
    close_rate = float(trade["close_rate"])
    exit_reason = str(trade.get("exit_reason") or "").strip()
    if not exit_reason:
        gaps.append("缺 exit_reason")

    # 持仓时长合理性核对
    dt_open = _parse_dt(trade.get("open_date"))
    dt_close = _parse_dt(trade.get("close_date"))
    if dt_open and dt_close:
        hold_days = (dt_close - dt_open).total_seconds() / 86400.0
        if hold_days < 0:
            return "mismatch", "平仓时间早于开仓时间", ["open=%s close=%s" % (trade.get("open_date"), trade.get("close_date"))]
        if hold_days > MAX_HOLD_DAYS:
            gaps.append("持仓时长 %.1f 天超过 %.0f 天上限" % (hold_days, MAX_HOLD_DAYS))
            ev.append("hold_days=%.1f" % hold_days)

    # 止损价偏离与止盈方向检查
    is_short = bool(trade.get("is_short"))
    sl_raw = trade.get("stop_loss") or trade.get("initial_stop_loss")
    if "stop_loss" in exit_reason.lower() and sl_raw is not None:
        sl = float(sl_raw)
        # 仅当 stop_loss 明显位于价格坐标系时进行价差核对（排除测试或旧数据的相对比例字段）
        if sl >= open_rate * 0.2:
            if not is_short and close_rate < sl * 0.90:
                gaps.append("止损平仓价 %.6g 低于止损线 %.6g 超 10%%" % (close_rate, sl))
                ev.append("sl_slip=%.2f%%" % ((close_rate / sl - 1.0) * 100))
            elif is_short and close_rate > sl * 1.10:
                gaps.append("空单止损平仓价 %.6g 高于止损线 %.6g 超 10%%" % (close_rate, sl))
                ev.append("sl_slip=%.2f%%" % ((close_rate / sl - 1.0) * 100))

    pnl = trade.get("profit_abs")
    if pnl is None:
        pnl = trade.get("close_profit_abs")
    if pnl is not None and amount > 0:
        pnl_f = float(pnl)
        gross = (open_rate - close_rate) * amount if is_short else (close_rate - open_rate) * amount
        stake = float(trade.get("stake_amount") or (open_rate * amount))
        fee_tol = max(0.05, stake * 0.02 + abs(gross) * 0.15)
        if abs(pnl_f - gross) > fee_tol:
            gaps.append("实现盈亏 %.4f 与价差毛利 %.4f 偏离超阈值 %.4f" % (pnl_f, gross, fee_tol))
            ev.append("pnl_diff=%.4f" % (pnl_f - gross))
        if exit_reason.lower() == "roi" and pnl_f < -0.05:
            gaps.append("exit_reason=roi 但实现盈亏为负 (%.4f)" % pnl_f)
            ev.append("roi_negative_pnl=%.4f" % pnl_f)

    b_vwap = sum(b["price"] * b["amount"] for b in buys) / b_amt if b_amt else 0.0
    s_vwap = sum(s["price"] * s["amount"] for s in sells) / s_amt if s_amt else 0.0
    ev.append("买入 %d 腿 / 卖出 %d 腿，共 %d 笔成交" % (len(buys), len(sells), n_fills))
    ev.append("买入均价 %.6f，卖出均价 %.6f" % (b_vwap, s_vwap))
    if gaps:
        return "verify_more", "；".join(gaps), ev[:6]
    return "pass", "；".join(ev[:3]), ev[:6]


# 状态与账本
def load_state(state_path=None):
    sp = state_path or _paths()[2]
    try:
        with open(sp, encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return {"done": [], "runs": 0}


def save_state(st, state_path=None):
    sp = state_path or _paths()[2]
    os.makedirs(os.path.dirname(os.path.abspath(sp)), exist_ok=True)
    tmp = sp + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(st, f, ensure_ascii=False, indent=1)
    os.replace(tmp, sp)


def _load_reviewed_ids(ledger_path, legacy_path):
    """从新老平仓复核账本加载已复核 trade_id，避免重启或迁移时重复落账。"""
    seen = set()
    if os.path.isfile(ledger_path):
        with open(ledger_path, encoding="utf-8") as f:
            for line in f:
                try:
                    rec = json.loads(line)
                except Exception:
                    continue
                if rec.get("trade_id") is not None:
                    seen.add(rec["trade_id"])
    if os.path.isfile(legacy_path):
        with open(legacy_path, encoding="utf-8") as f:
            for line in f:
                try:
                    rec = json.loads(line)
                except Exception:
                    continue
                if rec.get("menu") == "trade_review" and rec.get("status") == "ok" and rec.get("trade_id") is not None:
                    seen.add(rec["trade_id"])
    return seen


def _append_ledger(ledger_path, rec):
    os.makedirs(os.path.dirname(os.path.abspath(ledger_path)), exist_ok=True)
    with open(ledger_path, "a", encoding="utf-8") as f:
        f.write(json.dumps(rec, ensure_ascii=False) + "\n")


def _notify_mismatch(root, rec):
    if os.environ.get("FT_DISABLE_ALERT") == "1":
        return
    if os.path.normpath(root) != "/srv/ft-dryrun" or not os.path.exists("/etc/ft-alert.env"):
        return
    alert_py = os.path.join(OPS, "alert.py")
    if not os.path.isfile(alert_py):
        return
    msg = "trade_id=%s pair=%s exit=%s: %s" % (
        rec.get("trade_id"), rec.get("pair"), rec.get("exit_reason"), rec.get("reason")
    )
    try:
        subprocess.run([sys.executable, alert_py, "trade_review_mismatch", msg],
                       capture_output=True, text=True, timeout=20)
    except Exception:
        pass


# 主流程
def review_once(dry=False, limit=MAX_PER_RUN, verbose=True, db=None):
    root, db_path, state_path, ledger_path, legacy_path = _paths(db)
    st = load_state(state_path)
    done = set(st.get("done") or []) | _load_reviewed_ids(ledger_path, legacy_path)
    out = {
        "at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "trades_seen": 0,
        "reviewed": 0,
        "skipped_done": 0,
        "verdicts": {},
        "details": [],
    }
    try:
        con = connect_ro(db_path)
    except Exception as e:
        out["error"] = "%s: %s" % (type(e).__name__, e)
        if verbose:
            print(json.dumps(out, ensure_ascii=False))
        return out

    try:
        trades = load_trades(con, limit=max(limit * 10, 50))
        for t in trades:
            if out["reviewed"] >= limit:
                break
            tid = t.get("id")
            if tid in done:
                out["skipped_done"] += 1
                continue
            out["trades_seen"] += 1
            orders = load_orders(con, tid)
            buys, sells = fill_stats(orders)
            verdict, reason, ev = deterministic_checks(t, buys, sells)
            choice = CHOICE_MAP.get(verdict, verdict)
            pnl = t.get("profit_abs")
            if pnl is None:
                pnl = t.get("close_profit_abs")
            stake = t.get("stake_amount")
            profit_ratio = None
            if stake and pnl is not None and float(stake) != 0:
                profit_ratio = round(float(pnl) / float(stake), 6)

            rec = {
                "ts": out["at"],
                "menu": "trade_review",
                "trade_id": tid,
                "pair": t.get("pair"),
                "close_date": t.get("close_date"),
                "exit_reason": t.get("exit_reason"),
                "profit_ratio": profit_ratio,
                "profit_abs": pnl,
                "stake_amount": stake,
                "status": "evaluated",
                "verdict": verdict,
                "choice": choice,
                "confidence": 1.0 if verdict == "pass" else 0.5,
                "reason": reason,
                "checks": ev,
                "model": "deterministic",
                "latency_ms": 0,
                "applied": verdict == "pass",
            }
            if not dry:
                _append_ledger(ledger_path, rec)
                if verdict == "mismatch":
                    _notify_mismatch(root, rec)
                done.add(tid)

            out["verdicts"][choice] = out["verdicts"].get(choice, 0) + 1
            out["details"].append({
                "trade_id": tid,
                "pair": t.get("pair"),
                "verdict": verdict,
                "choice": choice,
                "status": "evaluated",
            })
            out["reviewed"] += 1
    finally:
        con.close()

    if not dry:
        st["done"] = sorted(done, key=lambda x: str(x))[-2000:]
        st["runs"] = int(st.get("runs", 0)) + 1
        st["last_run"] = out["at"]
        st["last_reviewed"] = out["reviewed"]
        save_state(st, state_path)
    if verbose:
        print(json.dumps(out, ensure_ascii=False))
    return out


def report():
    _, _, _, ledger_path, _ = _paths()
    rows = []
    if os.path.exists(ledger_path):
        with open(ledger_path, encoding="utf-8") as f:
            for line in f:
                try:
                    r = json.loads(line)
                except Exception:
                    continue
                if r.get("menu") == "trade_review":
                    rows.append(r)
    by = {}
    for r in rows:
        k = "%s/%s" % (r.get("status"), r.get("choice"))
        by[k] = by.get(k, 0) + 1
    out = {
        "records": len(rows),
        "by_status_choice": by,
        "mismatch": sum(1 for r in rows if r.get("choice") == "mismatch"),
    }
    print(json.dumps(out, ensure_ascii=False))
    return out


def main(argv=None):
    ap = argparse.ArgumentParser(description="平仓闸门（plan vs fills，纯确定性 SQLite 复核）")
    ap.add_argument("--once", action="store_true")
    ap.add_argument("--dry", action="store_true")
    ap.add_argument("--limit", type=int, default=MAX_PER_RUN)
    ap.add_argument("--db", help="覆盖数据库路径（测试用）")
    ap.add_argument("--report", action="store_true")
    a = ap.parse_args(argv)
    if a.report:
        report()
        return 0
    review_once(dry=a.dry, limit=a.limit, db=a.db)
    return 0


if __name__ == "__main__":
    sys.exit(main())
