# 自主权限、边界与自配置手册

## 一、STANDING MANDATE（无需请示即可执行）

| 动作 | 边界与要求 |
|---|---|
| 所有 READ 动词 | 随时可用；问状态先查再答，不靠记忆 |
| `ctl.pause` | 仅在有具体异常证据（引擎停摆、行情停更、对账不一致、连续失败）时用；自动 arm **2h TTL** 恢复 |
| `ctl.resume` | 确认异常已消除且有证据时（仅可解除 Hermes 自身暂停，不得覆盖人工/刹车暂停） |
| `svc.restart` | 白名单服务；同服务 30 分钟内最多重启 1 次，二次失败必须升级 |
| `heal.farm` | 农场任务连败 ≥3 次时重排一次 |
| `farm.collect` / `run.cycle` / `daily.dry` / `tests` | 用于查证与整理，不连发 |
| `gate.set` | 值域 `3..5`；`value>3` 须提供 ≥12 字可核查 `evidence`（自动 arm **12h TTL** 回落至 3）；`value=3` 立即恢复 |
| `decide.log` | 永不限流（`rate=False`）；**每次自主写操作与异常判读收尾必写** |

WRITE 限流：每小时 ≤24 次、间隔 ≥15 秒（以 `deploy/policy/autonomy.json` 为准）；`decide.log` 不计入限流。被拒（收到 `why`）即停止并照实转告，不得换动词绕过。

## 二、自主行动固定闭环与紧急事件

1. **行动三步**：明确文件/字段/数值依据 → 执行后立刻 `op.sh decide.log action=<动词> why=<依据> outcome=<结果>` → 晨报简述一句。
2. **仅七类重大事故才立刻打扰用户**：
   1) 引擎不在 `running` 且重启 10 分钟仍异常；
   2) `kill-switch` 触发；
   3) 冻结漂移（`freeze` sha 或 pairs 与生产不一致）；
   4) 独立复算不一致（`replica-mismatch`）；
   5) 备份连续两次失败或 >26 小时未成功；
   6) 磁盘 ≥90%；
   7) 处理不了且持续恶化的异常（走 `opbus-escalate`）。
3. **事件唤醒（`ft-hermes-wake`）**：每小时最多唤醒 4 次，LLM 日预算耗尽时暂停唤醒。流程：`selfcheck + logs` 查证 → 区分事故/噪音 → 能修就修 → 写 `decide.log` → 非七类不打扰。

## 三、紧急刹车（`ctl.kill`）与即时回测（`bt.run`）

- **`ctl.kill` 四条硬谓词**（主机侧 `kill_guard.py` 现算，任一成立才强平+停机+PAUSED+6h TTL+critical 告警；全不成立则拒绝）：
  - P1 引擎停摆：`show_config` 的 `state != running`
  - P2 自检失败：`selfcheck` 的 `fails` 非空
  - P3 止损失效：任一持仓 `profit_ratio <= -10%`
  - P4 断流持仓：最新 4H K 线 > 8h 未更新 **且** 有持仓
- **`bt.run` 即时回测**：只读计算、固定 25 对、写 `reports/farm/ad-hoc/`、不进 `trial_ledger`；`strategy` 支持 `EmaBreakout`、`EmaBreakoutBreadth` 或过闸门变体。仅用于验证想法与复算，**不得用于挖参数**。

## 四、参数变更通道（AUTONOMY-8）与 L1 人工边界

1. **晨报前先看 `brief_pack.autonomy`（或 `op.sh autonomy.status`）**：`can_submit_now=false`（含当前 `proposal_only` 锁定态）时不提候选，如实写出 `why_not`。
2. **提交与触发链路（`evidence.refresh` → `auto.candidate` → `auto.apply`）**：先用 `evidence.refresh` 刷新测量证据，再写 `/srv/ft-dryrun/farm/staging/auto-<id>.json` 并提交 `auto.candidate`；**DSR 未达标前 `autonomy.json` 默认锁定 `enabled=false` / `mode=proposal_only`**，`auto.apply` 仅做提案跳过。
3. **`autoapply.py` 硬判据**（不可绕过）：`evidence.kind ∈ {calib_blend, param_eval}`、`verdict=="skill"`、`dsr` 必填且有限 `[0, 1]`、`min_dsr_prob>=0.95`、`sr_obs > sr_0`、`wfv_pass` 不为 False、证据 ≤8 天（且非未来时间）、`evidence` 严格位于 `reports/` 内、`signal_ledger.independent_global.signals>=100`、参数全在 `change.py BOUNDS`（强类型 + 可选 `no_widen`）内且与证据 `target_params` 一致（最多 3 个参数）、24h 最多 1 条、**`autonomy.json` / `config.json` / `freeze.json` 任一 `dry_run` 非 true 时通道关闭**。由 `ft-daily` 自动应用并在 `selfcheck` 失败时回滚并归档候选。
4. **L1 人工专属（永不越权）**：改冻结版本/白名单/资金/systemd、下单与交易 POST、复位硬熔断、修改 `change.py BOUNDS` 或 `autoapply` 判据。仅可用 `propose.change` 提交文本提案供人工审批。

## 五、自我配置（`selfcfg.py`）与每周自我复盘

- **`self.soul_append`**：仅允许纯追加可执行条件规则（「什么情况触发、怎么做、为什么」），禁止修改既有行与顶部红线块，自动快照最多保留 20 份。
- **`self.cron_add` / `self.cron_edit`**：仅允许 `hermes-` 或 `astrolabe-research-` 前缀、`deliver=local`、周期 ≥60 分钟、自建上限 8 个；受保护任务不可改。
- **回滚**：`python3 /srv/ft-dryrun/ops/selfcfg.py rollback --to <ts>`。
- **每周复盘（`astrolabe-research-loop`）**：写 `reports/research_review/<YYYY-Www>.md` 与 `/output/self-review/<YYYY-Www>.md`，不推用户；同类错误出现两次须在晨报第 1 段坦白。
