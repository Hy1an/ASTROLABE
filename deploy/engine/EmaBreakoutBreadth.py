#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""EmaBreakoutBreadth —— PREREG-CONC 信号广度闸门（薄子类，v4.7）。

机制：入场时刻统计「当前同时出现入场信号的标的数」（信号广度），
低于 MIN_SIGNAL_BREADTH 时拒绝入场。

依据（台账独立窗口口径，2026-11-18 测量）：
- 并发 1 档单笔 −0.352U、2-3 档 +0.115U、4-6 档 +0.468U、7-12 档 +0.471U、13+ 档 +0.699U；
- 闸门 >=3 把独立窗口单笔期望从 +0.355U 提到 +0.617U（保留 79.6% 信号）；
- 剔除 2026-08 单月后仍把策略从 −54.0U 翻正为 +92.2U（不是爆发月的马甲）；
- 14 个亏损月里单笔期望反而变差（−1.400 → −1.599），只是少交易所以少放血 27%
  ——即闸门不提高单笔质量，只减少平静期无效入场。

安全边界（刻意保守，且由 change.py 的 validate_candidate 静态校验）：
1. 只做「附加拒绝」——所有放行路径都必须经 super().confirm_trade_entry()，
   不新增任何「允许」判定，因此不可能放宽风控；
2. 广度计算失败 → fail-open 放行（闸门不得成为新的单点故障）；
3. MIN_SIGNAL_BREADTH <= 1 时完全旁路。

**仅对实盘/dry-run 生效**：回测（backtesting）里 DataProvider 拿不到其它标的的「当前」分析帧，
`_signal_breadth()` 返回 None → fail-open，因此回测结果与基类**完全一致**（2026-11-18 实测：
同区间 490 笔 / +7.495U 两者逐位相同）。所以：
- 农场/wfv 一律用基类 `EmaBreakout.py` 回测（任务里 strategy 字段默认就是它）；
- 闸门效果只能用**前向实盘数据** + 台账离线模拟（`ops/prereg_conc.py`）对照评估。
"""
import json
import logging
import os

from EmaBreakout import EmaBreakout

GATE_FILE = "/srv/ft-dryrun/breadth_gate.json"

logger = logging.getLogger(__name__)


class EmaBreakoutBreadth(EmaBreakout):
    """在基类之上追加「信号广度」闸门的薄子类。"""

    # PREREG-CONC 阈值：>=3 时独立窗口单笔期望最优（+0.617U）且保留 79.6% 信号。
    # 1 = 关闭闸门（回滚路径）。
    MIN_SIGNAL_BREADTH = 3

    _need_cache = (None, None)  # (mtime, value)

    def _breadth_need(self):
        """运行时阈值：环境变量 FT_MIN_SIGNAL_BREADTH > 控制文件 > 类常量。

        控制文件 `/srv/ft-dryrun/breadth_gate.json` 的 `min_breadth` 由
        `ops/breadth_gate.py set N` 写入 → 刷新阈值**不需要重建容器**，回滚一条命令。
        """
        try:
            env = os.environ.get("FT_MIN_SIGNAL_BREADTH")
            if env:
                return int(float(env))
        except Exception:
            pass
        try:
            mtime = os.path.getmtime(GATE_FILE)
            if self._need_cache[0] != mtime:
                with open(GATE_FILE, encoding="utf-8") as fh:
                    v = int(float((json.load(fh) or {}).get("min_breadth", 0)))
                type(self)._need_cache = (mtime, v if v > 0 else int(self.MIN_SIGNAL_BREADTH))
            if self._need_cache[1] is not None:
                return int(self._need_cache[1])
        except Exception:
            pass
        return int(self.MIN_SIGNAL_BREADTH)

    def _signal_breadth(self):
        """当前同时存在入场信号的标的数；返回 None = 无法计算（调用方 fail-open）。"""
        try:
            if not self.dp:
                return None
            wl = self.dp.current_whitelist() or []
            n = 0
            for pair in wl:
                try:
                    df, _ = self.dp.get_analyzed_dataframe(pair, self.timeframe)
                except Exception:
                    continue
                if df is None or len(df) == 0:
                    continue
                if "enter_long" in df.columns and bool(df.iloc[-1]["enter_long"]):
                    n += 1
            return n
        except Exception:
            logger.exception("信号广度计算失败，本次放行（fail-open）")
            return None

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
