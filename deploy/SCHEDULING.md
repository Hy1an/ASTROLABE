# ASTROLABE 唯一调度清单（时间轴—触发源—文件锁）

> 唯一权威口径：系统层调度以 `deploy/units/`（PRIMARY）与 `deploy/backup/`（BACKUP）为准；自然语言任务调度以 `deploy/hermes/jobs/jobs.cron.json` 为准。

## 1. 调度职责红线（避免两套调度互相踩踏）

1. **systemd 只管进程存活、确定性主周期与路径事件**：
   - 常驻服务保活（`ft-agent.service`、`astrolabe-webui.service`、`ft-opbus-mcp.service`）；
   - 确定性脚本链与脉搏守卫（`ft-pulse.timer`、`ft-cycle.timer`、`ft-daily.timer`、`ft-backup.timer` 等）；
   - 路径哨兵与失败钩子（`ft-kill.path`、`ft-alert@.service`、`worker-farm.path`；旧文件队列 `ft-opbus.path` 作为 MCP 就绪前的过渡兼容）。
2. **Hermes（`magpie` cron）只管自然语言任务**：
   - 只读聚合包（`brief_pack.json` / `weekly_pack.json` / `farm_gaps.json`）生成晨报、周报与沙箱提案；
   - **禁止**在 Hermes cron 里排系统巡检或重复拉取上游大文件；**禁止**自建任务向用户发 Telegram 消息（`deliver` 强制 `local`）。
3. **防踩踏机制**：
   - `ft-daily`（08:50 CST）先生成 `brief_pack.json` → `astrolabe-farm-proposer`（08:57 CST）写提案进 `staging/` → `ft-brief-refresh`（09:02 CST）刷新 `brief_pack.json` → `astrolabe-morning-brief`（09:05 CST）读唯一文件发晨报 → `ft-brief-guard`（09:45 CST）检查晨报送达并在缺失时兜底。
   - 高频脉搏统一由 `ft-pulse.timer` 串行调度，并以 `/run/lock/ft-pulse.lock` 防重入。

## 2. 全局时间轴—触发源—文件锁清单

### 2.1 高频与事件驱动（全天候）

| 节奏 / 触发条件 | 节点 | 触发源（权威入口） | 执行动作 | 文件锁 / 限流 | 说明 |
|---|---|---|---|---|---|
| 常驻守护 (`Restart=always`, 300s 周期) | PRIMARY | `ft-agent.service` (`ft_agent.py`) | 引擎/容器/timer/告警状态只读巡检 | 单实例进程 | `CYCLE_SECONDS=300` |
| 常驻服务 (`Restart=always`) | PRIMARY | `astrolabe-webui.service` | 单进程看板与可选内建 Basic Auth (`127.0.0.1:8765`) | 单实例进程 | 只读挂载 `/srv/ft-dryrun`；对接 Zero Trust 或 `AUTH_USER`/`AUTH_PASS` |
| 常驻/按需 MCP (`stdio` / `unix`) | PRIMARY | `ft-opbus-mcp.service` (`ops/opbus_mcp.py`) | 暴露强类型 MCP 工具 (`tools/list`, `tools/call`)，直连宿主执行与审计 | `/srv/ft-dryrun/opbus/.lock` | 监听 `/srv/ft-dryrun/opbus/mcp.sock`（亦支持 `stdio` 按需拉起） |
| 每 5 分钟 (`*:0/5`) | PRIMARY | `ft-pulse.timer` → `ft-pulse.service` (`ops/pulse.sh`) | ① `live_status.py`（5m）<br>② `budget_guard.py --alert`（≥840s 节流即 15m）<br>③ `hermes_wake.py --once`（5m） | `/run/lock/ft-pulse.lock`<br>`/srv/ft-dryrun/reports/.hermes_wake.lock` | 合并原 3 组高频 timer；`hermes_wake` 每小时 ≤4 次且受预算闸门控制 |
| 每 10 分钟 (`*:00/10`) | PRIMARY | `primary-watch-backup.timer` → `primary-watch-backup.sh` | 双向看门狗：探测 BACKUP 存活 | — | 连续失联告警 |
| 每 10 分钟 (`*:0/10`) | BACKUP | `primary-watch.timer` → `primary-watch.sh` | 双向看门狗：探测 PRIMARY 与备份年龄 | — | 备份陈旧告警 |
| 出现 `KILL` 文件即触发 | PRIMARY | `ft-kill.path` → `ft-kill.service` (`ops/ctl.sh kill`) | 紧急刹车：强平 + 停机 + PAUSED + TG | 幂等文件哨兵 | 由 `kill_guard.py` 或人工触发 |
| 过渡目录驱动（兼容） | PRIMARY | `ft-opbus.path` → `ft-opbus.service` (`ops/opbus.py --once`) | 兼容历史 `opbus/request/*.json` 请求单投递 | `/srv/ft-dryrun/opbus/.lock` | MCP UDS 稳定接管后可 `disable --now ft-opbus.path` |
| 出现 `/root/worker-run/farm-now` | BACKUP | `worker-farm.path` → `worker-farm.service` (`farm_wake.py`) | 按需唤醒 Worker 执行农场回测队列 | `ExecStartPre` 先删标志；Worker 侧 `worker.lock` | 最长等待 110 分钟 (`TimeoutStartSec=7200`) |
| 单元失败钩子 (`OnFailure`) | PRIMARY | `ft-alert@.service` (`ops/unit_fail.py %i`) | 抓 `journalctl` 尾部并写入 `unit_failures.jsonl` + 告警 | 告警去重窗 | 仅由关键链 `OnFailure` 触发 |

### 2.2 周期与定点时间轴（按 CST / UTC+8 排列）

| CST 时间 | UTC 时间 | 节点 | 触发源（权威入口） | 执行动作 | 文件锁 / 防重 |
|---|---|---|---|---|---|
| 每小时 `:07` | 每小时 `:07` | PRIMARY | `ft-cycle.timer` → `ops/cycle.sh` (13 步) | `collector` → `heartbeat` → `farm_propose` → `farm_collect` → `data_sync` → `quant_context` → `trade_review` → `replica_guard` → `disk_guard` → `host_snapshot` → `p5_watch` → `contract_check --soft` → `alert --drain` | `farm_worker` 自带 `farm/worker.lock` |
| 每 6 小时 | 每 6 小时 | PRIMARY | `ft-backup.timer` → `ops/backup_chain.sh` | 本地加密打包 `backup_ft.py` → 成功才推送异地 `push_offsite.sh` | `Persistent=true` |
| 08:00 CST | 00:00 UTC | BACKUP | `backup-intel.timer` → `intel_daily.sh` | 唤醒 Worker 跑情报流水线并推送到 PRIMARY | `Persistent=true` |
| 08:50 CST | 00:50 UTC | PRIMARY | `ft-daily.timer` → `ops/daily_chain.sh` (15 步) | `data_audit` → `p5_status` → `daily_review` → `selfcheck` → `manifest_check` → `quant_context --if-stale 7200` → `signal_ledger` → `drift_scan` → `farm_gap` → `autoapply` → `refresh_evidence` → `autonomy_readiness` → `brief_pack` → `contract_check --soft` → `digest` | `autoapply` 持 `reports/.autoapply.lock` |
| 08:57 CST | 00:57 UTC | PRIMARY (Hermes) | `astrolabe-farm-proposer` (cron `57 8 * * *`) | 读 `farm_gaps.json` 写 1 条提案至 `farm/staging/` | `deliver=local`；每日配额 ≤2，队列 ≤5 |
| 09:02 CST | 01:02 UTC | PRIMARY | `ft-brief-refresh.timer` → `ops/brief_pack.py` | 晨报前最后刷新 `brief_pack.json`（纳入 08:57 提案） | `Persistent=false` |
| 09:05 CST | 01:05 UTC | PRIMARY (Hermes) | `astrolabe-morning-brief` (cron `5 9 * * *`) | 只读 `brief_pack.json` 发送每日唯一 Telegram 晨报 | `deliver=telegram` |
| 09:45 CST | 01:45 UTC | PRIMARY | `ft-brief-guard.timer` → `ops/brief_guard.py` | 核查当日晨报是否成功发出；异常则 `digest --force` 兜底 | `Persistent=true` |
| 11:20 CST | 03:20 UTC | PRIMARY | `ft-tests.timer` → `ops/tests/run_tests.sh` | 执行全量仓库/容器兼容单元测试 | `Persistent=true` |
| 21:20 CST | 13:20 UTC | BACKUP | `worker-nightly.timer` → `nightly.sh` | 唤醒 Worker 一次：独立对账审计 + 农场回测 | `Persistent=true` |
| 周日 19:00 CST | 周日 11:00 UTC | PRIMARY (Hermes) | `astrolabe-research-loop` (cron `0 19 * * 0`, 当前 `disabled`) | 研究闭环 + 自我复盘 | `deliver=local`；受预算约束 |
| 周日 19:50 CST | 周日 11:50 UTC | PRIMARY | `ft-weekly-pack.timer` → `ops/weekly_pack.py` | 生成 `reports/weekly_pack.json` | `Persistent=true` |
| 周日 20:00 CST | 周日 12:00 UTC | PRIMARY (Hermes) | `astrolabe-weekly-review` (cron `0 20 * * 0`) | 只读 `weekly_pack.json` 发送周报 | `deliver=telegram` |

## 3. 已收敛合并记录

- **`ft-contract-check.{service,timer}`**：已并入 `ft-cycle`（`ops/cycle.sh` 新增 `contract-check --alert --soft`，与 `daily_chain.sh` 口径一致）。
- **`ft-live-status.{service,timer}` + `ft-budget-guard.{service,timer}` + `ft-hermes-wake.{service,timer}`**：已统一合并为 `ft-pulse.{service,timer}`（`ops/pulse.sh`，使用 `/run/lock/ft-pulse.lock` 防重入）。
- **`astrolabe-webui-gate.service` (`auth_gate.py`)**：已收编进 `astrolabe-webui.service` (`webui/server.py` + `astrolabe/auth.py` 单进程，默认适配 Cloudflare Access / Tailscale，配 `AUTH_USER`/`AUTH_PASS` 即原生开启 Basic Auth + 429 限流)。
- **旧宿主机升级迁移**：如旧机曾启用上述已退役单元，升级时须人工执行 `systemctl disable --now ft-contract-check.timer ft-live-status.timer ft-budget-guard.timer ft-hermes-wake.timer astrolabe-webui-gate.service` 并清理旧 unit 文件，再启用 `ft-pulse.timer` 与 `astrolabe-webui.service`（按需启用 `ft-opbus-mcp.service`）。
