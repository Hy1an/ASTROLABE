# ASTROLABE 战略重心校准：冻结基础设施，专注 Alpha 验证

> 适用阶段：完成 P0/P1 工程治理后（底座已具备风控隔离、声明式部署、门禁测试与台账测量能力）。

## 1. 基础设施冻结原则

- **锁定运维底座**：`deploy/ops/`、`deploy/units/`（28 个单元）、`deploy/manifest.json` 与 `deploy/policy/autonomy.json` 已覆盖单机闭环与多机扩展，不再新增运维脚本、看板特效或新的定时任务。
- **只修 Bug、不扩基建**：底座仅允许修复已证实的故障或安全边界缺陷；一切新增算力与研究时间投入下述 Alpha 验证主线。

## 2. Alpha 研究三大主线（复用现有工具链）

1. **低相关性多策略组合验证**
   - 除核心趋势突破基线外，已在 [`deploy/engine/variants/`](../deploy/engine/variants/) 新增两类低相关性变体（均过 `strategy_gate.py` 静态门禁）：
     - [`VariantMeanReversion.py`](../deploy/engine/variants/VariantMeanReversion.py)：4H 布林下轨 + RSI 超卖 + 放量止跌均值回归；
     - [`VariantXsecMomentum.py`](../deploy/engine/variants/VariantXsecMomentum.py)：4H 横截面动量 Top 40% + ADX 趋势回踩。
   - 使用 [`research/portfolio_alpha.py`](portfolio_alpha.py) 计算对齐日度相关矩阵、有界逆波动率 Risk Parity 权重、分散化比率与组合级 DSR（例：`python research/portfolio_alpha.py --stream ema=... --stream mr=... --stream xsec=...`）。
   - 同时可配合 `python -m ops farm propose` / `score` 派发隔离回测，并用 `python -m ops farm dsr`（DSR >= 0.95）与 [`research/slot_permutation.py`](slot_permutation.py) 检验 4 槽位竞争下的组合边际贡献。
2. **回测-实盘同构风控与多交易所真实约束建模**
   - 纯标准库状态机 [`deploy/engine/risk_engine.py`](../deploy/engine/risk_engine.py) 将硬熔断（高水位 / 月亏损）、日上限、波动率定仓与复位锁彻底剥离出 Freqtrade 数据库；在回测中可设为 `FT_BACKTEST_RISK_PARITY=1` 启用同构护栏。
   - 使用 [`research/exchange_constraints.py`](exchange_constraints.py)（向后兼容入口 [`okx_constraints.py`](okx_constraints.py)）对历史交易流叠加 OKX / Binance / Bybit 动态 `min_notional`（暴露 `vol_scale` 缩仓至 ~2U 时主流大币拒单率）及流动性分级滑点模型（Tier 1/2/3），并支持直接从 `collector.py` 保存的交易所快照加载真实下单约束。
3. **配置驱动参数治本与信号衰减评估**
   - 策略参数收敛至 [`deploy/engine/strategy_params.json`](../deploy/engine/strategy_params.json)，由 [`deploy/ops/lib/schema.py`](../deploy/ops/lib/schema.py) 统一做 Fail-Closed Schema 校验，[`deploy/ops/change.py`](../deploy/ops/change.py) 以原子替换 JSON 代替正则改 `.py` 源码。
   - 使用 `python -m ops farm calib`（`calib_blend.py`）与 `python -m ops risk drift`（`drift_scan.py`）在 `independent_global` 全局单流口径下持续监测样本外衰减，严禁退回已证否的“高波动过滤 / 1H 提频 / 历史选币”方向。
