#!/usr/bin/env python3
"""test_trade_review.py —— 平仓闸门（纯确定性 SQLite 成交核对）契约测试。

核心断言：
  1. 正常平仓成交产出 verdict=pass, choice=closed_as_planned, model=deterministic；
  2. 同一 trade_id 二次运行幂等跳过（reviewed=0）；
  3. 缺少买入/卖出成交记录或数量不符直接判 mismatch；
  4. 利润算术不一致、止损滑点过大或缺少费用字段判 verify_more；
  5. 只读打开数据库（mode=ro），源码不含任何下单/修改交易表逻辑且无 LLM 依赖。
"""
import json
import os
import sqlite3
import sys
import tempfile

TMP = tempfile.mkdtemp(prefix="review-test-")
os.environ["FT_ROOT"] = TMP
os.environ["FT_TRADE_REVIEW_LOG"] = os.path.join(TMP, "reports", "trade_review.jsonl")
os.environ["FT_DISABLE_ALERT"] = "1"
os.makedirs(os.path.join(TMP, "user_data"), exist_ok=True)
os.makedirs(os.path.join(TMP, "reports"), exist_ok=True)

from _paths import add_paths

add_paths()

import trade_review as R  # noqa: E402

DB = os.path.join(TMP, "user_data", "tradesv3.sqlite")
results = []


def case(name, got, want):
    results.append((name, got == want, got, want))


def build_db(trades, orders_by_trade):
    if os.path.exists(DB):
        os.remove(DB)
    con = sqlite3.connect(DB)
    con.execute("""CREATE TABLE trades (
        id INTEGER PRIMARY KEY, pair TEXT, is_open INTEGER,
        open_rate REAL, close_rate REAL, amount REAL, stake_amount REAL,
        open_date DATETIME, close_date DATETIME, fee_open REAL, fee_close REAL,
        close_profit_abs REAL, profit_abs REAL, exit_reason TEXT,
        stop_loss REAL, initial_stop_loss REAL, strategy TEXT,
        timeframe TEXT, is_short INTEGER)""")
    con.execute("""CREATE TABLE orders (
        id INTEGER PRIMARY KEY, ft_trade_id INTEGER, ft_pair TEXT,
        ft_order_side TEXT, ft_order_id TEXT, status TEXT, order_type TEXT,
        side TEXT, price REAL, average REAL, amount REAL, filled REAL,
        cost REAL, order_date DATETIME, order_filled_date DATETIME)""")
    for t in trades:
        con.execute("INSERT INTO trades (id,pair,is_open,open_rate,close_rate,"
                    "amount,stake_amount,open_date,close_date,fee_open,fee_close,"
                    "close_profit_abs,profit_abs,exit_reason,stop_loss,"
                    "initial_stop_loss,strategy,timeframe,is_short) "
                    "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)", t)
    for tid, rows in orders_by_trade.items():
        for o in rows:
            con.execute("INSERT INTO orders (ft_trade_id,ft_pair,ft_order_side,"
                        "ft_order_id,status,order_type,side,price,average,amount,"
                        "filled,cost,order_date,order_filled_date) "
                        "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                        (tid,) + o)
    con.commit()
    con.close()
    return DB


GOOD_TRADE = (1, "BTC/USDT", 0, 100.0, 103.0, 0.04, 4.0,
              "2026-11-01 00:00:00", "2026-11-02 00:00:00", 0.001, 0.001,
              0.112, 0.112, "roi", 97.0, 97.0, "EmaBreakout", "4h", 0)
GOOD_ORDERS = [
    ("BTC/USDT", "buy", "o1", "closed", "limit", "buy", 100.0, 100.0, 0.04, 0.04, 4.0,
     "2026-11-01", "2026-11-01"),
    ("BTC/USDT", "sell", "o2", "closed", "limit", "sell", 103.0, 103.0, 0.04, 0.04, 4.12,
     "2026-11-02", "2026-11-02"),
]

ledger = os.environ["FT_TRADE_REVIEW_LOG"]


def lines():
    if not os.path.exists(ledger):
        return []
    return [json.loads(x) for x in open(ledger, encoding="utf-8") if x.strip()]


def run_all():
    results.clear()
    if os.path.exists(ledger):
        os.remove(ledger)

    # 1. 空库
    build_db([], {})
    out = R.review_once(dry=False, verbose=False, db=DB)
    case("空库时 reviewed=0", out["reviewed"], 0)
    case("空库时无台账", len(lines()), 0)

    # 2. 正常止盈单 → pass + closed_as_planned，二次运行幂等跳过
    build_db([GOOD_TRADE], {1: GOOD_ORDERS})
    out = R.review_once(dry=False, verbose=False, db=DB)
    case("正常止盈单 reviewed=1", out["reviewed"], 1)
    case("正常止盈单 verdict=pass", out["details"][0]["verdict"], "pass")
    case("正常止盈单 choice=closed_as_planned", out["details"][0]["choice"], "closed_as_planned")
    rec1 = lines()[-1]
    case("落账 model=deterministic", rec1["model"], "deterministic")
    case("落账 status=evaluated", rec1["status"], "evaluated")
    case("落账 confidence=1.0", rec1["confidence"], 1.0)
    case("落账 applied=True", rec1["applied"], True)

    out2 = R.review_once(dry=False, verbose=False, db=DB)
    case("已处理同一 trade_id 幂等跳过", out2["reviewed"], 0)

    # 3. 无成交腿 = mismatch
    notrade = (2, "ETH/USDT", 0, 100.0, 105.0, 0.04, 4.0,
               "2026-11-01 00:00:00", "2026-11-02 00:00:00", 0.001, 0.001,
               0.19, 0.19, "roi", 97.0, 97.0, "EmaBreakout", "4h", 0)
    build_db([notrade], {2: []})
    out = R.review_once(dry=False, verbose=False, db=DB)
    case("无成交判 mismatch", out["details"][0]["choice"], "mismatch")
    case("mismatch confidence=0.5", lines()[-1]["confidence"], 0.5)
    case("mismatch applied=False", lines()[-1]["applied"], False)

    # 4. 缺卖出腿 / 数量不符 = mismatch
    only_buy = list(GOOD_TRADE)
    only_buy[0] = 3
    build_db([tuple(only_buy)], {3: GOOD_ORDERS[:1]})
    out = R.review_once(dry=False, verbose=False, db=DB)
    case("缺卖出腿判 mismatch", out["details"][0]["choice"], "mismatch")

    bad_amt = list(GOOD_TRADE)
    bad_amt[0] = 4
    bad_amt[5] = 0.05
    build_db([tuple(bad_amt)], {4: GOOD_ORDERS})
    out = R.review_once(dry=False, verbose=False, db=DB)
    case("买入数量不符判 mismatch", out["details"][0]["choice"], "mismatch")

    # 5. 缺手续费 / 利润算术明显偏离 / 止损滑点过大 = verify_more
    nofee = list(GOOD_TRADE)
    nofee[0] = 5
    nofee[10] = None
    build_db([tuple(nofee)], {5: GOOD_ORDERS})
    out = R.review_once(dry=False, verbose=False, db=DB)
    case("缺手续费判 verify_more", out["details"][0]["choice"], "verify_more")

    bad_pnl = list(GOOD_TRADE)
    bad_pnl[0] = 6
    bad_pnl[11] = 2.5
    bad_pnl[12] = 2.5  # 价差毛利仅 0.12，实现盈亏却报 2.5
    build_db([tuple(bad_pnl)], {6: GOOD_ORDERS})
    out = R.review_once(dry=False, verbose=False, db=DB)
    case("利润算术偏离判 verify_more", out["details"][0]["choice"], "verify_more")

    sl_slip = list(GOOD_TRADE)
    sl_slip[0] = 7
    sl_slip[4] = 80.0   # close_rate 远低于 stop_loss 97.0 (超 10%)
    sl_slip[11] = -0.8
    sl_slip[12] = -0.8
    sl_slip[13] = "stop_loss"
    build_db([tuple(sl_slip)], {7: GOOD_ORDERS})
    out = R.review_once(dry=False, verbose=False, db=DB)
    case("止损滑点超10%判 verify_more", out["details"][0]["choice"], "verify_more")

    # 6. dry 不落账
    bad_dry = list(GOOD_TRADE)
    bad_dry[0] = 8
    build_db([tuple(bad_dry)], {8: GOOD_ORDERS})
    before = len(lines())
    out_dry = R.review_once(dry=True, verbose=False, db=DB)
    case("--dry 返回 reviewed=1", out_dry["reviewed"], 1)
    case("--dry 不写台账", len(lines()), before)

    # 7. 报告统计 & 结构性只读校验
    rep = R.report()
    case("报告统计 mismatch>=3", rep["mismatch"] >= 3, True)
    case("报告总记录>=7", rep["records"] >= 7, True)

    src = open(R.__file__, encoding="utf-8").read()
    case("数据库只读打开", "mode=ro" in src, True)
    case("含 busy_timeout", "busy_timeout=10000" in src, True)
    case("不含 decide 导入", "import decide" in src, False)
    for bad in ("forceenter", "/order", "/force", "DELETE FROM", "UPDATE trades", "INSERT INTO trades", "requests"):
        case("源码不含 %s" % bad, bad in src, False)

    bad_cases = [r for r in results if not r[1]]
    for n, okk, got, want in results:
        if not okk:
            print("FAIL %-36s got=%r want=%r" % (n, got, want))
    print("%d/%d" % (len(results) - len(bad_cases), len(results)))
    return 0 if not bad_cases else 1


def test_trade_review_contract():
    assert run_all() == 0


if __name__ == "__main__":
    sys.exit(run_all())
