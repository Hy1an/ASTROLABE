# ASTROLABE 战略重心校准：冻结基础设施，专注 Alpha 验证

> 适用阶段：完成 P0/P1 工程治理后（底座已具备风控隔离、声明式部署、门禁测试与台账测量能力）。

## 1. 基础设施冻结原则

- **锁定运维底座**：`deploy/ops/`、`deploy/units/`（28 个单元）、`deploy/manifest.json` 与 `deploy/policy/autonomy.json` 已覆盖单机闭环与多机扩展，不再新增运维脚本、看板特效或新的定时任务。
- **只修 Bug、不扩基建**：底座仅允许修复已证实的故障或安全边界缺陷；一切新增算力与研究时间投入下述 Alpha 验证主线。

## 2. Alpha 研究三大主线（复用现有工具链）

1. **低相关性多策略组合验证**
   - 使用解耦后的 [`AstrolabeStrategyBase`](../deploy/engine/strategy_mixins.py) 快速编写低相关性候选策略（非单一均线突破因子）。
   - 通过 `python -m ops farm propose` / `score` 派发隔离回测，并强制用 `python -m ops farm dsr`（DSR >= 0.95）与 [`research/slot_permutation.py`](slot_permutation.py) 检验 4 槽位竞争下的真实组合边际贡献。
2. **实盘滑点、手续费与成本盈亏平衡分析**
   - 以当前 `40–42 bps` 双边执行成本盈亏平衡点为基线，结合 `signal_ledger_trades.jsonl.gz` 与 `trade_review.py` 的成交价偏离记录，量化限价超时、盘口深度与实际滑点对净期望的侵蚀。
3. **信号衰减与持仓期/广度校准**
   - 使用 `python -m ops farm calib`（`calib_blend.py`）与 `python -m ops risk drift`（`drift_scan.py`）在 `independent_global` 全局单流口径下持续监测样本外衰减，严禁退回已证否的“高波动过滤 / 1H 提频 / 历史选币”方向。
