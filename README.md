<div align="center">

<img src="assets/logo.svg" alt="ASTROLABE Logo" width="84" />

# ASTROLABE（星盘）

**面向 OKX 现货的量化交易内核、确定性风控运维与受控 AI 旁路参考系统**

[![CI](https://github.com/Hy1an/ASTROLABE/actions/workflows/ci.yml/badge.svg)](https://github.com/Hy1an/ASTROLABE/actions/workflows/ci.yml)
[![License: MIT](https://img.shields.io/badge/License-MIT-blue.svg)](LICENSE)
[![Python](https://img.shields.io/badge/Python-3.10%2B-3776AB?logo=python&logoColor=white)](#快速开始)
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

- **交易内核与硬风控**：基于 Freqtrade Dry-Run（OKX 25 对现货、4 槽并发、`v4.9` 冻结基线），内置 `vol_target` 波动率缩仓与三层 fail-closed 硬刹车（日上限 / 峰值回撤 / 月亏损熔断）。
- **确定性运维闭环**：通过 `systemd` 串联每小时采集同步（`cycle.sh`）、每日体检与台账（`daily_chain.sh`）、每 6h 加密隔离备份（`backup_chain.sh`）、5 分钟规则巡检（`ft_agent.py`）与秒级熔断（`ft-kill.path`）。
- **零依赖 WebUI 看板**：纯 Python 标准库后端 + Zero-CDN 本地静态资源，开箱支持 **Mock 确定性仿真** 与 **Live 实盘直连**双模，提供收益曲线、日历热力图、持仓止损标尺与信号诊断。
- **不限框架的 AI 旁路**：可接入任意 AI Agent / LLM 网关，沙箱内**零交易所密钥、无宿主 Shell**，主机动作严格收敛为 `opverbs` **37 个固定 argv 动词**，策略变体必须通过 AST 静态安检。
- **声明式防漂移部署**：以 [`manifest.json`](deploy/manifest.json) 为单一真源（209 条部署映射 / 62 条核验基线），配合 [`apply_manifest.py`](deploy/tools/apply_manifest.py) 原子落盘与 [`arch_audit.py`](deploy/tools/arch_audit.py) 架构门禁。

---

## 系统架构

系统采用 **「交易内核与 AI 彻底隔离 · 单机即可闭环 · 多机按需扩展」** 的三层纵深架构（默认 `FT_SINGLE_NODE=1`）：

<div align="center">
  <img src="assets/architecture_overview.png" alt="ASTROLABE 系统架构与纵深隔离拓扑" width="100%" />
</div>

| 部署规模 | 节点清单 | 适用场景 |
|---|---|---|
| **1 台主机（推荐起步）** | `--node primary`（179 项） | 完整交易引擎、行情采集、运维风控链、WebUI 看板与 AI `opbus` 单机闭环 |
| **2 台主机（异地容灾）** | `primary` + `--node backup`（17 项） | 在单机之上增加每 6h 异地备份存档与双向对称看门狗，防止主力机失联静默 |
| **3 台主机（算力解耦）** | `primary` + `backup` + `--node worker`（14 项） | 增加独立 SQLite 复算对账（防单机盲区）、按需唤醒异步回测农场与本地情报流水线 |

<details>
<summary>展开：纵深隔离设计细节 & Mermaid 文本拓扑源码</summary>

| 隔离边界 | 实现机制 |
|---|---|
| **公网暴露面** | `server.py` 仅监听 `127.0.0.1:8765`，前置 `auth_gate.py`（`127.0.0.1:8766`，Basic Auth + 429 限流） |
| **凭证与资源** | 引擎容器 `mem_limit: 1g`，`.env` 设 `600` 且永不进入备份包；AI 沙箱无密钥挂载 |
| **多机最小授权** | `serve_backup.py` 经受限 SSH `command=` 强制入口 + 路径与 SHA-256 校验 |

```mermaid
flowchart TB
    OKX(["OKX 公开行情"]) --> MKT["Market Collector (4H)"]
    MKT -->|"Feather 同步"| ENG["Freqtrade Engine (dry-run · v4.9)"]
    ENG <-->|"REST / 启停 / 熔断"| OPS["确定性运维与风控链 (systemd)"]
    OPS -->|"只读快照 / SQLite"| WEB["WebUI (:8765 / :8766)"]
    WEB --> USER(["浏览器终端"])
    OPS -->|"告警分级收敛"| TG(["Telegram 通知面"])
    OPS <-->|"受控执行"| OPBUS["opbus + opverbs (37 动词)"]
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
# 1) 准备环境变量与脱敏配置（切勿提交 .env）
cp deploy/engine/.env.example deploy/engine/.env
cp deploy/engine/config.template.json deploy/engine/user_data/config.json
chmod 600 deploy/engine/.env

# 2) 预览并原子落盘 primary 清单（本地演练可加 --root /tmp/stage --skip-chown）
python3 deploy/tools/apply_manifest.py --node primary
python3 deploy/tools/apply_manifest.py --node primary --apply

# 3) 启动引擎并执行 12 项全检
docker compose -f deploy/engine/docker-compose.yml up -d
python3 /srv/ft-dryrun/ops/selfcheck.py

# 4) 启用定时运维与风控守护
cp deploy/units/*.service deploy/units/*.timer deploy/units/*.path /etc/systemd/system/
systemctl daemon-reload
systemctl enable --now ft-cycle.timer ft-daily.timer ft-backup.timer ft-agent.service ft-kill.path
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
| **`READ`** | 15 | 无副作用，随时可调用 | `selfcheck`、主机快照、`independent_global` 台账、P5 进度、告警查询、运行单测 |
| **`WRITE`** | 18 | 速率限流 + 必填 `reason` 审计 + 告警 + TTL 自动回退 | `ctl.pause` / `ctl.resume`、收紧广度闸门 `gate.set`（6h 回落）、四谓词有条件刹车 `ctl.kill`、即时回测 `bt.run` |
| **`L1`（人工专属）** | 4 | **永远拒绝执行**，仅支持提交提案登记 | `change.param`（改参）、`change.strategy`（换策略）、`whitelist`（改白名单）、`halt.reset`（解除硬熔断） |

- **代码级策略变体闸门**（[`strategy_gate.py`](deploy/ops/strategy_gate.py)）：AI 生成的策略变体须通过 AST 白名单（禁用 `os`/`subprocess`/`socket`/`eval`/`open` 等危险调用）、`<= 64KB` 及纯 LF 检查，且仅允许在临时回测容器执行，绝不触及主策略目录。
- **参数自动应用硬锁**（[`autonomy.json`](deploy/policy/autonomy.json)）：受 `dry_run: true`、`min_dsr >= 0.95`、`verdicts: ["skill"]` 及每日上限约束。

---

## 策略基线与研究结论

**冻结基线 `v4.9`**（[`freeze.json`](deploy/engine/freeze.json)）：[`EmaBreakoutBreadth`](deploy/engine/EmaBreakoutBreadth.py)（基于 [`EmaBreakout.py`](deploy/engine/EmaBreakout.py) 4H EMA20>60 + HH20 突破；`startup_candle_count=399`；OKX 25 对现货、4 槽、4.0 USDT/仓、`vol_target` 缩仓、广度闸门 `>= 3`、硬止损 3%、最长持仓 7 天）。权威评估以 `independent_global` 全局单流口径为准，执行成本盈亏平衡点约 `40–42 bps`。

### 已证否的常见优化方向

| 方向 | 样本外实测结论 | 证否原因 |
|---|---|---|
| **高波动减仓 / ATR 上限 / 移动止盈** | 三次同型反证（移动止盈 `-17.98%`，ATR 上限 3 折 WFV 第 2 折失守） | 趋势策略利润依赖极端右尾；压低波动本质是“用右尾收益换左尾平稳” |
| **放宽广度闸门 / 扩充标的池** | 闸门 `3→2` 回撤放大至 `1.64×`；白名单 `25→40` 对净利反降（`+7.495U → +3.852U`） | 低流动性与边缘标的放大磨损，策略容量存在结构上限（~490 笔 / 11 月） |
| **切换 1H 高频周期** | 1H 902 笔 PF `0.968`（`-1.46U`）vs 4H 289 笔 PF `1.214`（`+4.24U`） | 高频假突破激增，双边手续费与滑点彻底吞噬正期望 |
| **按历史利润淘汰/精选标的** | 上一年最差 5 对中有 4 对在次年转正；走前剔除砍掉第 3 折 `86%` 利润 | 跨周期泛化力极弱，属于典型事后过拟合 |
| **用 `price_side` 代理滑点** | 回测误将摆盘参数视为真实滑点保护 | 掩盖冲击成本，导致模拟收益系统性偏乐观 |

---

## 测试与审计

```bash
sh deploy/tests/run_tests.sh                 # 13 个纯标准库单测模块（本地 12 通过，1 SKIP 需容器内 freqtrade）
python3 deploy/sync.py --check-local         # 校验 manifest 完整性、零 CRLF、Python 语法与 JSON 结构（209 项）
python3 deploy/tools/arch_audit.py --strict  # 严格模式架构审计（0 违规，0 警告）
```

---

## 目录结构

```text
.
├── assets/              # 项目图标与系统架构全景图等静态展示资源
├── deploy/
│   ├── engine/          # Freqtrade compose、脱敏配置模板、.env.example、freeze.json (v4.9) 与策略源码
│   ├── ops/             # 核心运维、风控、台账、对账、AST 门禁与 opbus 脚本（含 ops/lib/）
│   ├── units/           # 34 个 systemd service / timer / path 单元
│   ├── policy/          # 自主化与硬锁策略单一真源 autonomy.json
│   ├── tools/           # 原子部署 apply_manifest.py、架构审计 arch_audit.py 等
│   ├── market/          # OKX 公开 K 线增量采集器 collector.py
│   ├── runtime/         # 本地备份、异地推送与数据审计脚本
│   ├── hermes/          # 可选 AI Agent 接入参考实现（SOUL 规范、提示词与问答技能）
│   ├── backup/ & intel/ # 可选多机扩展：备机看门狗调度与本地 LLM 情报流水线
│   ├── tests/           # 13 个自动化单测与统一入口 run_tests.sh
│   ├── manifest.json    # 209 条声明式部署清单
│   └── sync.py          # 清单一致性校验与同步工具
├── webui/               # 零外部依赖 ASTROLABE 只读量化看板（Mock / Live 双模）
├── research/            # 槽位置换检验等独立研究脚本
├── .github/workflows/   # GitHub Actions CI 自动门禁
├── LICENSE              # MIT 开源许可证
└── README.md
```

---

## 免责声明

本项目仅供量化系统工程架构、自动化运维风控及回测研究学习参考。数字资产市场波动剧烈，任何回测或模拟盘（Dry-Run）表现均不构成投资建议或未来收益保证，使用者须自行评估并承担一切实盘风险。
