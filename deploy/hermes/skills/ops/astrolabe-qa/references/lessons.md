# 历史运行教训与防坑清单

## 1. cron 安全策略禁令（2026-11-18 实测 20 次 BLOCKED）

定时任务无人工审批，以下写法会被安全策略直接拦截并白烧整轮上下文：
- `<<EOF` 形式的 heredoc；
- `python3 -c` / `sh -c` 等 `-c`/`-e` 内联脚本；
- `execute_code` 工具。

**正确替代**：调用 `~/.hermes/skills/` 既有脚本；用 `jq` / `awk` / `sed` 或 `write_file` 工具；复杂计算先将脚本写入 `/output` 再执行。

## 2. 禁止 grep 大文件（2026-11-18 百万 token 事故）

逐个读取或 grep `alerts.jsonl`、`scores-*.json`、`eval-*.json`、`farm_gaps.json` 会把单次 prompt 推到 `1,468,731 tokens / 8 分 40 秒`。状态问答一律走 `astrolabe-qa/scripts/query.py` 或 `op.sh`，晨报只读 `brief_pack.json`，周报只读 `weekly_pack.json`。

## 3. 证据刷新与波动率过滤反证（2026-11-22）

- 每日链 `evidence-refresh` 跑 `calib_blend` 产出 `reports/calib_blend.json`；`verdict=undecided` 不得美化。
- A1 波动率否决在 250 个独立样本上 `verdict=undecided`、`dsr=0.0008`、95% CI 跨零 `[-0.0093, +0.0120]`（`n_trials=27`），已反证三次：**高波动不是应该过滤的对象**，不要再提「减少高波动参与」类假设。
- **演练注记**：`autonomy_candidate.py` 演练或自检必须带 `AUTONOMY_TEST=1`，避免触发真实告警路径。

## 4. 两次结果一字不差，先查数据是否真的加载（2026-11-22）

扩池回测曾跑出与基线完全相同的 490 笔 / +7.495U，根因是两个静默失败叠加：`ops/data_sync.py` 未加 `--pairs` 只转 25 对 feather，且 `freqtrade` 忽略 config 中的 `datadir`、只认命令行 `--datadir`。凡改了输入却产出完全一致结果，先核查数据条数与 `--datadir`/`--pairs` 是否生效，数据不足或成交数完全相同一律判 error。
