# 系统地图与判读基线

## 三机架构

- **PRIMARY**：freqtrade dry-run 引擎（OKX、25 对、4h、100U 虚拟本金 WALLET-1）+ 运维链。
- **BACKUP**：异地加密备份 + 双向看门狗 + 情报调度。
- **Worker**：间歇机（独立对账审计 + 回测农场 worker，由 BACKUP 定时/按需唤醒）。

## `reports/` 关键文件（沙箱只读）

| 文件 | 含义与频率 |
|---|---|
| `brief_pack.json` | 晨报聚合包（`08:51` 生成 / `09:02` 刷新），判读唯一首选入口 |
| `host_snapshot.json` | 主机每小时快照（容器 `engine_status`、磁盘、内存、timers） |
| `quant_context.json` | 量化快照（引擎/持仓/绩效/风险，带 checksum） |
| `p5_status.json` / `p5_progress.json` | 引擎五维日报（`00:50 UTC`）与 P5 晋级进度/静默天数 |
| `farm_gaps.json` | 农场缺口候选（`priority`/`requires_user`/`hypothesis`） |
| `farm/queue/` / `staging/` / `results/` | 农场准入队列、待审暂存、回测结果汇总 |
| `signal_ledger.json` | 信号影子台账（`independent` / `independent_global` / 全信号） |
| `drift_scan.json` | 边际漂移扫描（`status_now` + 变点） |
| `prereg_volnews_b_wfv.json` | 预注册实验判决（引用时须连同 `verdict`/`folds_pass`/`right_tail`/`growth`） |
| `intel/intel5-*.md` / `intel/eval-*.json` | 情报日报（`08:00 CST`）与事后校准（`measurement_only`） |
| `autonomy_readiness.json` | 每日自主提交体检（已聚合进 `brief_pack.autonomy`） |
| `unit_failures.jsonl` | 过去 24h systemd 单元失败摘要 |
| `primary-watch-backup.state` | PRIMARY 看 BACKUP 的看门狗状态 |

**沙箱不可见文件**（勿伪装读取）：`/srv/incoming/audit_replica.json`（700 未挂载）与 `user_data/reports/digest_last.json`（未挂载），统一从 `brief_pack.json` 对应字段读取。

## 判读口径

- **回测基线**：`bt-20260101-ema33-base`（PF 1.276 / profit 13.29% / DD 3.91U）；看 PF 时必须同时看笔数和 `max_drawdown_abs`。
- **台账样本量**：以 `independent_global`（全局单流口径）为准；逐对口径受跨对相关虚增，仅作参考；禁止用「全信号」口径下结论。
- **冻结与变更审计**：`freeze.json` 记载策略冻结版本；若 `strategy_sha` 变化，先核对 `reports/autoapply_applied/`，由 `autoapply` 留档应用的属合规通道，如实报告即可。
