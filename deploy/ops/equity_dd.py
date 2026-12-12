#!/usr/bin/env python3
"""含浮亏的权益与回撤（与刹车共用 risk_state.json 的同一份账本）。

输出一行 JSON：equity / starting / profit_all / profit_closed / unrealized / dd_from_start_pct

2026-11-24：REST 调用与 .env 凭据解析收敛到 ops/lib/ftapi.py（原先本文件自带一套）。
"""
import json
import sys

from lib import jsonio
from lib.common import RISK_STATE_PATH
from lib.ftapi import Client

try:
    api = Client()
    api.login()
    body = api.get("/balance")
    profit = api.get("/profit")
    start = api.dry_run_wallet()
    equity = float(body.get("total") or 0)
    allp = float(profit.get("profit_all_coin") or 0)
    closed = float(profit.get("profit_closed_coin") or 0)
    dd = (equity - start) / start * 100 if start else 0.0
    payload = dict(equity=round(equity, 4), starting=round(start, 4),
                   profit_all=round(allp, 4), profit_closed=round(closed, 4),
                   unrealized=round(allp - closed, 4), dd_from_start_pct=round(dd, 2))
    # v3.10：并入刹车用的同一份账本（高水位/峰值回撤），避免报告与门禁口径不一致
    _rs = jsonio.load(RISK_STATE_PATH, {})
    _hw = float((_rs or {}).get("high_water") or 0)
    if _hw > 0:
        payload.update(high_water=round(_hw, 4), dd_abs=round(_hw - equity, 4),
                       dd_t_pct=round((_hw - equity) / _hw * 100, 2))
    print(json.dumps(payload))
except Exception as e:
    print(json.dumps({"error": str(e)}))
    sys.exit(2)
