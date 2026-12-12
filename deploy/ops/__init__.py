"""ASTROLABE ops —— 按领域组织的量化运维与风控工具包。

子包划分：
  - ops.risk      风控规则、刹车判定、信号影子台账、闸门与熔断
  - ops.farm      回测农场提案、调度、评分、缺口分析与 DSR/校准
  - ops.bus       Hermes 受控运维总线、opverbs、决策留痕与自配置
  - ops.reporting 晨报/周报聚合、实盘状态、契约检查、自检与复盘
  - ops.sync      行情同步、清单一致性校验、异地对账与恢复演练

统一 CLI 入口：
  python -m ops --list
  python -m ops <domain> <command> [args...]
  python -m ops <command> [args...]
"""
from __future__ import annotations

__all__ = ["bus", "farm", "reporting", "risk", "sync"]
