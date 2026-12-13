<div align="center">

<img src="assets/logo.svg" alt="ASTROLABE Logo" width="84" />

# ASTROLABE

**多交易所现货量化内核（OKX / Binance / Bybit）、确定性风控运维与受控 AI 旁路参考系统**

**简体中文** · [English](README.md)

[![CI](https://github.com/Hy1an/ASTROLABE/actions/workflows/ci.yml/badge.svg)](https://github.com/Hy1an/ASTROLABE/actions/workflows/ci.yml)
[![License: MIT](https://img.shields.io/badge/License-MIT-blue.svg)](LICENSE)
[![Python](https://img.shields.io/badge/Python-3.12%2B-3776AB?logo=python&logoColor=white)](#快速开始)
[![Mode](https://img.shields.io/badge/Trading-Dry--Run%20Only-10b981)](#策略基线与研究结论)

[核心特性](#核心特性) · [系统架构](#系统架构) · [快速开始](#快速开始) · [AI 安全边界](#ai-安全边界) · [研究结论](#策略基线与研究结论) · [测试与审计](#测试与审计)

<br/>

<img src="webui/astrolabe_dashboard.png" alt="ASTROLABE WebUI 看板预览" width="92%" />

</div>

> [!IMPORTANT]
> 本项目是一套 **Single-Node First（单机优先）** 的量化工程参考实现，默认锁定 **`dry_run: true`**。  
> 经过多口径信号台账与 3 折滚动样本外测试（DSR gap `-0.195` 未通过门禁），内置策略**并非稳定 Alpha**——项目核心价值在于**交易风控隔离、确定性运维闭环、防漂移部署与受控 AI 旁路架构**，不构成实盘投资建议。

---

## 核心特性

- **交易内核与同构风控**：基于 Freqtrade Dry-Run（经 [`exchange.py`](deploy/ops/lib/exchange.py) 支持 OKX / Binance / Bybit 等现货接入，默认 4 槽并发、OKX 25 对现货 `v4.9` 冻结基线），[`EmaBreakout.py`](deploy/engine/EmaBreakout.py) 与 [`strategy_mixins.py`](deploy/engine/strategy_mixins.py) 将硬熔断、波动率缩仓与配置参数抽离至纯标准库 [`risk_engine.py`](deploy/engine/risk_engine.py) 与配置清单 [`strategy_params.json`](deploy/engine/strategy_params.json)（经 [`schema.py`](deploy/ops/lib/schema.py) Fail-Closed 校验，支持 `research/` 回测与实盘同构）；另在 `variants/` 提供均值回归（[`VariantMeanReversion.py`](deploy/engine/variants/VariantMeanReversion.py)）与横截面动量（[`VariantXsecMomentum.py`](deploy/engine/variants/VariantXsecMomentum.py)）低相关 Alpha 族、通用约束模型 [`exchange_constraints.py`](research/exchange_constraints.py) 及组合评估流水线 [`portfolio_alpha.py`](research/portfolio_alpha.py)。
- **确定性运维闭环**：`deploy/ops/` 按 `risk`/`farm`/`bus`/`reporting`/`sync` 领域模块化组织并提供 `python -m ops <command>` 统一入口；`systemd` 单机单元与独立网关进程已收编瘦身（权威清单见 [`SCHEDULING.md`](deploy/SCHEDULING.md)），串联每 5 分钟脉搏守卫（`ft-pulse.timer`）、每小时同步（`cycle.sh`）、每日链（`daily_chain.sh`）与加密备份（`backup_chain.sh`）。
- **零依赖单进程 WebUI 看板**：纯 Python 标准库单进程直出（前端 `webui/assets/*.js` 配 JSDoc + `tsc --noEmit` 静态防线），默认 `127.0.0.1:8765` 供 Cloudflare Access / Tailscale 零信任接入（若配置 `AUTH_USER`/`AUTH_PASS` 则原位启用单进程 Basic Auth + 429 限流，已收编淘汰独立 `auth_gate` 网关进程），开箱支持 **Mock 确定性仿真** 与 **Live 实盘直连**双模。
- **不限框架的 AI 旁路**：[`SOUL.md`](deploy/hermes/SOUL.md) 精简为 ~3.6 KB 红线与路由索引（详细手册按需加载 `references/`），沙箱内**零交易所密钥、无宿主 Shell**，主机动作通过标准本地 MCP Server [`opbus_mcp.py`](deploy/ops/opbus_mcp.py)（强类型 Schema + `stdio`/`unix`/回环通道，兼容 `opbus.py`）映射 `opverbs` 固定 argv 动词，策略变体必须通过 AST 静态安检。
- **声明式防漂移部署**：以 [`manifest.json`](deploy/manifest.json) 为单一真源，配合 [`apply_manifest.py`](deploy/tools/apply_manifest.py) 原子落盘、[`arch_audit.py`](deploy/tools/arch_audit.py) 架构门禁与 [`pyproject.toml`](pyproject.toml) / [`uv.lock`](uv.lock) 锁定环境。

---

## 系统架构

系统采用 **「Single-Node First（单机优先 · 默认 `FT_SINGLE_NODE=1`）· 交易内核与 AI 隔离」** 设计：

<div align="center">
  <img src="assets/architecture_overview.svg" alt="ASTROLABE 系统架构与纵深隔离拓扑" width="100%" />
</div>

### 1. 多机水平扩展（1 / 2 / 3 节点，共 226 项声明）

| 部署规模 | 节点清单 | 适用场景 |
|---|---|---|
| **1 台主机（推荐起步）** | `--node primary`（195 项） | 完整交易引擎、多所行情采集、运维风控链、单进程 WebUI 看板与 AI MCP (`opbus_mcp`) 单机闭环 |
| **2 台主机（异地容灾）** | `primary` + `--node backup`（17 项） | 在单机之上增加每 6h 异地备份存档与双向对称看门狗，防止主力机失联静默 |
| **3 台主机（算力解耦）** | `primary` + `backup` + `--node worker`（14 项） | 增加独立 SQLite 复算对账（防单机盲区）、按需唤醒异步回测农场与本地情报流水线 |

### 2. 纵深安全隔离边界

| 隔离边界 | 实现机制 |
|---|---|
| **公网暴露面** | 单进程 `server.py` 仅监听 `127.0.0.1:8765`；直连 Cloudflare Access / Tailscale 零信任（配置 `AUTH_USER`/`AUTH_PASS` 时原位启用 Basic Auth + 429 限流） |
| **凭证与资源** | 引擎容器 `mem_limit: 1g`，`.env` 设 `600` 且永不进入备份包；AI 沙箱无密钥挂载 |
| **多机最小授权** | `serve_backup.py` 经受限 SSH `command=` 强制入口 + 路径与 SHA-256 校验 |

<details>
<summary>展开：Mermaid 文本拓扑源码</summary>

```mermaid
flowchart TB
    EX(["交易所公开行情\n(OKX / Binance / Bybit)"]) --> MKT["Market Collector (4H)"]
    MKT -->|"Feather 同步"| ENG["Freqtrade Engine (dry-run · v4.9)"]
    ENG <-->|"REST / 启停 / 熔断"| OPS["确定性运维与风控链 (systemd)"]
    OPS -->|"只读快照 / SQLite"| WEB["WebUI 单进程 (:8765)"]
    WEB --> USER(["浏览器终端"])
    OPS -->|"告警分级收敛"| TG(["Telegram 通知面"])
    OPS <-->|"受控执行"| OPBUS["opbus_mcp + opverbs (33 MCP Tools)"]
    OPBUS <-->|"固定 argv · 无密钥"| AI["AI Agent 沙箱 + AST 闸门"]
    OPS -.->|"异地备份 / 对称看门狗"| BK["Backup 备机 (--node backup)"]
    BK -.->|"按需唤醒"| WK["Worker 算力节点 (--node worker)"]
    WK -.->|"受限 SSH 拉取 & 回传"| OPS
```

</details>

---

## 快速开始

### 1. 本地 30 秒预览 WebUI（无需 Docker / Linux / 密钥）

```bash
# Linux / macOS
WEBUI_DEFAULT_MODE=mock python3 webui/server.py --port 8765
```

```powershell
# Windows
webui\start.bat
```

浏览器访问 `http://127.0.0.1:8765/` 即可查看仿真看板（内置 45 天成交数据集；快捷键：`1`~`9` 切页、`P` 隐私脱敏、`M` 切换仿真/实盘、`?` 帮助）。接口与网关详情见 [webui/README.md](webui/README.md)。

### 2. Linux 单机部署（Docker + systemd）

```bash
# 1) 准备环境变量、策略文件与脱敏配置（切勿提交 .env）
mkdir -p deploy/engine/user_data/strategies
cp deploy/engine/.env.example deploy/engine/.env
cp deploy/engine/config.template.json deploy/engine/user_data/config.json   # 若切换 Binance 现货，改用 config.binance.template.json（并同步调高 strategy_params.json 的 MAX_STAKE_USDT>=6.0 与 MAX_RISK_USDT>=0.30 以适配 5U 最小下单额）
cp deploy/engine/EmaBreakout*.py deploy/engine/strategy_mixins.py deploy/engine/risk_engine.py deploy/engine/strategy_params.json deploy/engine/user_data/strategies/
chmod 600 deploy/engine/.env

# 2) 预览并原子落盘 primary 清单（本地演练可加 --root /tmp/stage --skip-chown）
python3 deploy/tools/apply_manifest.py --node primary
python3 deploy/tools/apply_manifest.py --node primary --apply

# 3) 启动引擎并执行 12 项全检
docker compose -f deploy/engine/docker-compose.yml up -d
python3 /srv/ft-dryrun/ops/selfcheck.py

# 4) 启用单机核心定时运维与风控守护（unit 文件已由第 2 步 apply_manifest --node primary 落盘；单机无需启用 primary-watch-backup.timer）
systemctl daemon-reload
systemctl enable --now ft-pulse.timer ft-cycle.timer ft-daily.timer ft-backup.timer ft-tests.timer ft-agent.service ft-kill.path ft-opbus-mcp.service astrolabe-webui.service
```

<details>
<summary>可选：扩展 2 节点（Backup）或 3 节点（Worker）配置步骤</summary>

1. **备份节点（`backup`）**：主力机 `/etc/ft-offsite.env` 配置 `OFFSITE_DEST` 与 `BACKUP_HOST`；备机 `/etc/ft-watch.env` 配置 `PRIMARY_HOST`，执行 `apply_manifest.py --node backup --apply` 后分别启用 `primary-watch-backup.timer` 与 `primary-watch.timer`。
2. **算力节点（`worker`）**：在 [`deploy/policy/autonomy.json`](deploy/policy/autonomy.json) 配置 `farm.wake_mode` 与 `farm.wake_target`，算力机配置 `PRIMARY_HOST` / `PRIMARY_SSH_TARGET` 并执行 `apply_manifest.py --node worker --apply`，经 [`serve_backup.py`](deploy/ops/serve_backup.py) 对接。

</details>

---

## AI 安全边界

AI 旁路严格遵循 **「只放开减少风险敞口的权限，永不放开增加风险敞口或直接下单权限」**，不绑定特定 Agent 框架（仓库内置 [`deploy/hermes/`](deploy/hermes/) 作为参考接入实现，唤醒 CLI 可通过 `FT_AGENT_BIN` 环境变量替换）。

| 权限级别 | 动词数 | 核心约束 | 代表能力 |
|---|---:|---|---|
| **`READ`** | 15 | 只读/仅写各自只读汇总报告，不触及交易与配置 | `selfcheck`、主机快照、`independent_global` 台账、P5 进度、告警查询、运行单测、`research.pack`（写周报包 JSON） |
| **`WRITE`** | 18 | 速率限流 + 必填 `reason` 审计 + 告警 + TTL 自动回退 | `ctl.pause`（2h TTL）/ `ctl.resume`（禁覆盖人工/刹车暂停）、收紧广度闸门 `gate.set`（12h 回落）、四谓词有条件刹车 `ctl.kill`（经 `ttl_resume_kill.sh` 恢复）、即时回测 `bt.run`（先过 `strategy_gate.py` 且独立 `--strategy-path` 运行） |
| **`L1`（人工专属）** | 4 | **永远拒绝直接执行**，仅支持提交提案登记 | `change.param`（无证据直接改参）、`change.strategy`（换策略）、`whitelist`（改白名单）、`halt.reset`（解除硬熔断） |

- **L1 禁令与证据门控自动改参的语义边界**：`L1 change.param` 禁止 AI 绕过证据直接修改策略参数；而 `auto.candidate -> auto.apply` 是受 [`autonomy.json`](deploy/policy/autonomy.json) 硬判据约束的证据驱动通道（需过 `DSR`、样本量、`target_params` 溯源及 `BOUNDS` 白名单，且目前处于 `proposal_only` 锁定态）。

- **代码级策略变体闸门**（[`strategy_gate.py`](deploy/ops/strategy_gate.py) & [`change.py`](deploy/ops/change.py)）：AI 生成的策略变体须通过 AST 白名单（禁用 `os`/`subprocess`/`socket`/`eval`/`open`/`setattr` 与风控方法/常量覆写）、`<= 64KB` 及纯 LF 检查，且仅允许在临时回测容器执行，绝不触及主策略目录。
- **参数自动应用双锁**（[`autonomy.json`](deploy/policy/autonomy.json)）：在策略 DSR 未通过门禁期间默认锁定 `enabled: false`（`mode: "proposal_only"`）；同时代码级 Fail-Closed 策略加载、强制 `dry_run: true`、`min_dsr_prob >= 0.95`（严格 `[0, 1]` 概率量纲校验）、`verdicts: ["skill"]`，并明确区分 `ai_forbidden_verbs`（含 `change.param` 共 4 项）与 `always_human_only_verbs`（3 项）。

---

## 策略基线与研究结论

**冻结基线 `v4.9`**（[`freeze.json`](deploy/engine/freeze.json)）：[`EmaBreakoutBreadth`](deploy/engine/EmaBreakoutBreadth.py)（基于 [`EmaBreakout.py`](deploy/engine/EmaBreakout.py) 4H EMA20>60 + HH20 突破；`startup_candle_count=399`；OKX 25 对现货、4 槽、4.0 USDT/仓、广度闸门 `>= 3`、硬止损 3%、最长持仓 7 天）。其中采用 **30 根已实现波动率平滑缩放**（`vol_target`，只缩不放）因通过 Calmar 检验（MDD `18.6%→16.0%`，净利 `-8.9%`）而保留于基线；其余硬截断/过滤假设均已被样本外证否。权威评估以 `independent_global` 全局单流口径为准，执行成本盈亏平衡点约 `40–42 bps`。

### 已证否的常见优化方向

> **战略重心校准（P2）**：基础设施已锁定冻结，后续算力集中投向低相关性多策略组合验证（`farm` + `dsr.py` + `slot_permutation.py`）、实盘滑点/手续费与信号衰减分析，详见 [`research/ALPHA_FOCUS.md`](research/ALPHA_FOCUS.md)。

| 方向 | 基线版本与样本口径 | 样本外实测结论 | 证否原因 | 可核验工具 / 证据源 |
|---|---|---|---|---|
| **硬截断式高波动过滤 / ATR 上限 / 移动止盈** | `v4.1` 单仓 & `v4.6` 3 折 WFV（25 对 4H） | 三次同型反证（移动止盈 `-17.98%`，ATR 上限 3 折 WFV 第 2 折失守；`calib_blend` `dsr=0.0008`） | 与平滑 `vol_target` 缩仓不同，硬过滤/移动止盈会直接砍掉极端右尾趋势收益 | [`variant_atrcap.py`](deploy/engine/variants/variant_atrcap.py) · [`calib_blend.py`](deploy/ops/calib_blend.py) |
| **放宽广度闸门 / 扩充标的池** | `v4.7` 前向台账 & `2026-01~11` 40 对扩展回测 | 闸门 `3→2` 回撤放大至 `1.64×`；白名单 `25→40` 对净利反降（`+7.495U → +3.852U`） | 低流动性与边缘标的放大磨损，策略容量存在结构上限（~490 笔 / 11 月） | [`prereg_conc.py`](deploy/ops/prereg_conc.py) · [`signal_ledger.py`](deploy/ops/signal_ledger.py) |
| **切换 1H 高频周期** | `2026-01~11` 同区 4H vs 1H 对照 | 1H 902 笔 PF `0.968`（`-1.46U`）vs 4H 289 笔 PF `1.214`（`+4.24U`） | 高频假突破激增，双边手续费与滑点彻底吞噬正期望 | [`farm_score.py`](deploy/ops/farm_score.py) · [`dsr.py`](deploy/ops/dsr.py) |
| **按历史利润淘汰/精选标的** | `v4.6` 3 折滚动选币（25 对） | 上一年最差 5 对中有 4 对在次年转正；走前剔除砍掉第 3 折 `86%` 利润 | 跨周期泛化力极弱，属于典型事后过拟合 | [`slot_permutation.py`](research/slot_permutation.py) |
| **用 `price_side` 代理滑点** | `v4.0` dry-run 撮合核对 | 回测误将摆盘参数视为真实滑点保护 | 掩盖冲击成本，导致模拟收益系统性偏乐观 | [`trade_review.py`](deploy/ops/trade_review.py) |

---

## 测试与审计

```bash
uv run ruff check deploy/ webui/ research/         # 代码规范与未使用变量检查
uv run pytest                                     # 全部单元与边界契约测试
sh deploy/tests/run_tests.sh                      # 宿主机/容器纯标准库单测入口
uv run python deploy/sync.py --check-local        # 校验 manifest 完整性、零 CRLF、Python 语法与 JSON 结构
uv run python deploy/tools/arch_audit.py --strict # 严格模式架构审计（0 违规，0 警告）
```

---

## 目录结构

```text
.
├── assets/              # 项目图标与轻量矢量系统架构图（SVG）
├── deploy/
│   ├── engine/          # Freqtrade compose、freeze.json (v4.9)、strategy_mixins.py 与纯信号策略
│   ├── ops/             # 按 risk/farm/bus/reporting/sync 分域的运维包（python -m ops）
│   ├── units/           # 收敛后的 28 个 systemd service / timer / path 单元
│   ├── SCHEDULING.md    # 唯一「时间轴—触发源—文件锁」调度清单
│   ├── policy/          # 自主化与硬锁策略单一真源 autonomy.json
│   ├── tools/           # 原子部署 apply_manifest.py、架构审计 arch_audit.py 等
│   ├── market/          # 多交易所公开 K 线增量采集器 collector.py（OKX / Binance / Bybit）
│   ├── runtime/         # 本地备份、异地推送与多交易所数据审计（data_audit.py）
│   ├── hermes/          # 可选 AI Agent 接入参考实现（3.6 KB SOUL + 按需 references/）
│   ├── backup/ & intel/ # 可选多机扩展：备机看门狗调度与本地 LLM 情报流水线
│   ├── tests/           # 自动化单元与边界契约测试
│   ├── manifest.json    # 声明式部署清单
│   └── sync.py          # 清单一致性校验与同步工具
├── webui/               # 零外部依赖 ASTROLABE 只读量化看板（JSDoc + tsc 离线校验）
├── research/            # Alpha 研究重心、槽位置换检验等独立研究脚本
├── pyproject.toml       # Python 依赖声明、ruff 与 pytest 统一配置
├── uv.lock              # 锁定 dev 依赖版本
├── .github/workflows/   # GitHub Actions CI 自动门禁
├── LICENSE              # MIT 开源许可证
├── README.md            # English Documentation
└── README.zh-CN.md      # 简体中文文档
```

---

## 免责声明

本项目仅供量化系统工程架构、自动化运维风控及回测研究学习参考。数字资产市场波动剧烈，任何回测或模拟盘（Dry-Run）表现均不构成投资建议或未来收益保证，使用者须自行评估并承担一切实盘风险。
