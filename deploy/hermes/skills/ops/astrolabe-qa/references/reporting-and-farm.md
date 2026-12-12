# 推送纪律、晨报口径与农场提案

## 推送纪律

- **每日唯一日常消息**：`09:05 CST` 的晨报（`astrolabe-morning-brief`），短而准、只写用户需要知道的。
- **静默任务**：`08:57 CST` 提案者（`astrolabe-farm-proposer`）写完 `staging` 即结束，不发 TG；每日只读体检已并入晨报。
- **周报**：`astrolabe-weekly-review`（周日 `20:00 CST`）只读 `reports/weekly_pack.json`，回答「这一周怎么样」，不替代晨报。
- **告警归属**：事件驱动告警（引擎故障、备份陈旧、单元失败、对账异常、看门狗）走 `ops/alert.py` 与 BACKUP 的 `ft-notify.sh`，不在 Hermes 单独发。

## 晨报口径

- **唯一数据源**：`/srv/ft-dryrun/reports/brief_pack.json`（每日 `08:51 CST` 由 `ops/brief_pack.py` 生成，`09:02 CST` 刷新）。
- **禁止翻找大文件**：不要 grep `alerts.jsonl`、`scores-*.json`、`eval-*.json`、`farm_gaps.json` 等大文件。
- **缺失如实写**：字段为 `null` 就是读不到，写「读不到」，不跨文件补猜；`needs_action` 为空不编异常。
- **格式约束**：不写过程话（「正在读取…」），总长不超过 14 行（或按晨报模板四/六段，全绿极简 4 行）。

## 提案者职责（farm/staging/ 准入）

唯一可写农场路径：`/srv/ft-dryrun/farm/staging/`（`farm/queue/` 与 `farm/results/` 为只读挂载）。主机每小时由 `ops/farm_propose.py` 校验后原子转入 `queue/`：

- **文件名 / id**：`ai-YYYYMMDD-<小写slug>.json`，须严格匹配 `^[a-z0-9][a-z0-9_-]{0,63}$` 且与 JSON 内 `id` 一致。
- **Schema**：
  ```json
  {"id":"ai-...","kind":"backtest","pairs":["X/USDT"],"timeframe":"4h","timerange":"20260101-","note":"一句话假设与依据（引用报告文件名）"}
  ```
- **配额**：每日最多 2 个提案；提交前查 `farm/queue/` 与 `farm/staging/`，不重复且排队不超过 5 个。
- **边界**：`kind` 仅限 `backtest`/`compare`/`expand`；不得在 `note` 承诺改策略（应用走 `autoapply.py` 或人工）。回复仅一行：`DONE <id>` 或 `SKIP <原因>`。

## 情报与测量提案

- 情报只经 `brief_pack.intel` 进晨报，不单独推情报日报。
- **触发条件**：`intel.held_high_risk` 非空，或 `intel.high_risk` 非空且命中白名单标的时，允许提 **1 条**测量类提案（每日情报触发上限 1 条），将事件转为可回测问题（例如检验事件后 24h 入场是否应降级）。
- **未验证标注**：情报 `impact`/`direction` 为 `measurement_only`（未验证，`importance` 曾与异常收益负相关），引用必须标注「未验证」，不得据此 `pause`/`kill`/收紧闸门。
