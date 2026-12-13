#!/usr/bin/env python3
"""okx_constraints.py —— 向后兼容薄封装，实际多交易所约束逻辑已迁至 exchange_constraints.py。"""
from __future__ import annotations

import os
import sys

_HERE = os.path.dirname(os.path.abspath(__file__))
if _HERE not in sys.path:
    sys.path.insert(0, _HERE)

from exchange_constraints import (  # noqa: E402,F401
    OKX_PAIR_CONSTRAINTS,
    effective_min_notional,
    estimate_roundtrip_cost,
    pair_spec,
    replay_trades_with_parity,
)

__all__ = [
    "OKX_PAIR_CONSTRAINTS",
    "effective_min_notional",
    "estimate_roundtrip_cost",
    "pair_spec",
    "replay_trades_with_parity",
]
