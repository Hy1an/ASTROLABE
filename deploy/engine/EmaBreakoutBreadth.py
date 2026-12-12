#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""EmaBreakoutBreadth —— PREREG-CONC 信号广度闸门（薄子类，v4.7）。

复用 `strategy_mixins.BreadthGateMixin` 的阈值读取与广度计数逻辑，
同时保持 `class EmaBreakoutBreadth(EmaBreakout)` 单继承签名以兼容 `ops/change.py` 静态校验。
"""
import logging

from EmaBreakout import EmaBreakout
from strategy_mixins import BreadthGateMixin, GATE_FILE as _DEFAULT_GATE_FILE

GATE_FILE = _DEFAULT_GATE_FILE

logger = logging.getLogger(__name__)


class EmaBreakoutBreadth(EmaBreakout):
    """在基类之上追加「信号广度」闸门的薄子类。"""

    MIN_SIGNAL_BREADTH = 3
    _need_cache = (None, None)

    def _breadth_need(self):
        return BreadthGateMixin.read_breadth_need(
            default_need=int(self._cfg("MIN_SIGNAL_BREADTH")),
            gate_file=GATE_FILE,
        )

    def _signal_breadth(self):
        return BreadthGateMixin.count_signal_breadth(self.dp, self.timeframe)

    def confirm_trade_entry(self, pair, order_type, amount, rate, time_in_force,
                            current_time, entry_tag, side, **kwargs):
        """只做附加拒绝：广度不足时 False，其余情况一律交回基类判定。"""
        try:
            need = int(self._breadth_need() or 1)
            if need > 1:
                n = self._signal_breadth()
                if n is not None and n < need:
                    self._log("confirm", pair, "breadth_gate", breadth=n, need=need)
                    logger.info("%s 信号广度 %d < %d，拒绝入场（PREREG-CONC）",
                                pair, n, need)
                    return False
                if n is not None:
                    self._log("confirm", pair, "breadth_pass", breadth=n, need=need)
        except Exception:
            logger.exception("%s 广度闸门异常，放行交给基类（fail-open）", pair)
        return super().confirm_trade_entry(
            pair=pair, order_type=order_type, amount=amount, rate=rate,
            time_in_force=time_in_force, current_time=current_time,
            entry_tag=entry_tag, side=side, **kwargs)
