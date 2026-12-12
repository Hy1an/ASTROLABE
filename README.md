<div align="center">

# ASTROLABE（星盘）

**OKX 现货量化交易、确定性风控运维与受控 AI 旁路参考系统**

[![CI](https://github.com/Hy1an/ASTROLABE/actions/workflows/ci.yml/badge.svg)](https://github.com/Hy1an/ASTROLABE/actions/workflows/ci.yml)
[![License: MIT](https://img.shields.io/badge/License-MIT-yellow.svg)](LICENSE)
[![Python](https://img.shields.io/badge/Python-3.10%2B-3776AB?logo=python&logoColor=white)](#快速开始)
[![Engine](https://img.shields.io/badge/Engine-Freqtrade%20Dry--Run-00A67E)](#系统架构与部署拓扑)
[![Strategy](https://img.shields.io/badge/Strategy-v4.9%20Frozen-blue)](#策略基线与研究证否结论)
[![Deploy](https://img.shields.io/badge/Deploy-Single--Node%20First-orange)](#部署规模对比)
[![WebUI](https://img.shields.io/badge/WebUI-Stdlib%20%7C%20Zero--CDN-6E56CF)](#1-30-秒本地体验-webui-看板无需-docker--linux--交易所密钥)

[系统架构](#系统架构与部署拓扑) ·
[核心特性](#核心特性) ·
[快速开始](#快速开始) ·
[AI 安全边界](#ai-旁路治理与安全边界) ·
[策略研究结论](#策略基线与研究证否结论) ·
[测试与审计](#测试与架构审计) ·
[目录结构](#目录结构)

</div>

> [!NOTE]
> **开源参考实现（Single-Node First）**
> 本项目是一套面向 OKX 现货的量化交易与工程风控参考系统，已完成配置脱敏与**单机优先**改造：仅需 **1 台 Linux 主机** 即可运行完整交易、风控、看板与 AI 运维闭环，也支持按需扩展至 2~3 台节点。

> [!WARNING]
> **研究结论与实盘风险声明**
> 经三口径信号台账、3 折滚动样本外（WFV）与跨年份压力测试（2022 熊市 PF `0.873` / 2024 样本外 PF `1.861` / 2026 年 PF `1.214`，**DSR gap `-0.195` 未通过门禁**），内置策略**并非稳定 Alpha**。本项目默认锁定 `dry_run: true`，核心价值在于**量化工程架构、防漂移部署、多口径测量与 AI 受控运维隔离实践**，**不建议直接投入实盘资金**。

---

## 核心特性

| 模块 | 关键设计 | 工程亮点 |
|---|---|---|
| **交易内核** | Freqtrade Dry-Run + 冻结策略 `v4.9` | OKX 25 对现货、4 槽并发、`vol_target` 波动率定仓、三层硬刹车（单日上限 / 峰值回撤 / 月度熔断）、fail-closed 记账 |
| **确定性运维链** | systemd 定时器 + 65 顶层脚本（含 `ops/lib/` 共 73 文件） | 每小时链 [`cycle.sh`](deploy/ops/cycle.sh)（12 步）、每日链 [`daily_chain.sh`](deploy/ops/daily_chain.sh)（15 步）、每 6h [`backup_chain.sh`](deploy/ops/backup_chain.sh)、12 项 [`selfcheck.py`](deploy/ops/selfcheck.py)、5 分钟常驻 [`ft_agent.py`](deploy/ops/ft_agent.py) |
| **Zero-CDN WebUI** | 纯 Python 标准库后端 + 单页暗黑看板 | 零外部 pip/CDN 依赖，内置 **Mock 确定性仿真 / Live 实盘直连**双模，支持收益曲线、日历热力图、止损标尺、信号漏斗诊断与 Basic Auth 网关 |
| **受控 AI 总线** | `Hermes` 沙箱 + `opbus` / `opverbs` | 容器无交易密钥、无宿主机 Shell；动作收敛为 **37 个固定 argv 动词**（15 `READ` / 18 `WRITE` / 4 永拒 `L1`），配合 AST 策略闸门 [`strategy_gate.py`](deploy/ops/strategy_gate.py) |
| **防漂移部署** | 单一清单真源 + 原子校验落盘 | [`manifest.json`](deploy/manifest.json)（210 条部署映射 / 62 条 `canonical` 核验基线）+ [`apply_manifest.py`](deploy/tools/apply_manifest.py) + [`arch_audit.py`](deploy/tools/arch_audit.py) |

---

## 系统架构与部署拓扑

系统遵循 **「交易内核与 AI 彻底隔离 · 单机即可闭环 · 多机按需横向解耦」** 的纵深防御架构：

```mermaid
flowchart LR
    classDef core fill:#0f172a,stroke:#38bdf8,stroke-width:2px,color:#f8fafc
    classDef ops fill:#064e3b,stroke:#34d399,stroke-width:2px,color:#ecfdf5
    classDef web fill:#1e1b4b,stroke:#818cf8,stroke-width:2px,color:#eef2ff
    classDef ai fill:#3b0764,stroke:#c084fc,stroke-width:2px,color:#faf5ff
    classDef ext fill:#1f2937,stroke:#94a3b8,stroke-width:1.5px,color:#f1f5f9
    classDef opt fill:#27272a,stroke:#fbbf24,stroke-width:1.5px,stroke-dasharray:5 5,color:#fef3c7

    OKX(["OKX 公开行情<br/>4H K线 / 盘口数据"]):::ext

    subgraph Single["Primary 主节点 · 单台 Linux 主机即可独立闭环（179 条清单）"]
        direction TB
        subgraph L1["① 交易内核与数据层"]
            direction LR
            MKT["Market Collector<br/>4H 增量采集 · 数据审计"]:::core
            ENG["Freqtrade Engine (dry-run)<br/>127.0.0.1:8899 · 策略 v4.9<br/>25 对现货 · 4 槽 · vol_target"]:::core
            MKT -->|"Feather 同步"| ENG
        end
        subgraph L2["② 确定性运维与风控链 (systemd)"]
            direction LR
            OPS["周期调度链<br/>cycle (12步) · daily (15步)<br/>backup (6h) · 12 项 selfcheck"]:::ops
            GUARD["常驻风控守卫<br/>ft_agent 5m 巡检<br/>KILL 秒级熔断 · 分级告警"]:::ops
            OPS <--> GUARD
        end
        subgraph L3["③ 只读交互与受控 AI 旁路"]
            direction LR
            WEB["WebUI 只读看板<br/>server.py (:8765)<br/>auth_gate (:8766) · Zero-CDN"]:::web
            OPBUS["opbus + opverbs (37 动词)<br/>15 READ · 18 WRITE · 4 L1 永拒"]:::ai
            AI["Hermes 沙箱 (magpie)<br/>无交易密钥 · 只读挂载<br/>AST 策略闸门"]:::ai
            AI <-->|"固定 argv · 限流留痕"| OPBUS
        end
        ENG <-->|"REST 只读 / 启停"| OPS
        OPS -->|"reports / sqlite (ro)"| WEB
        OPS <-->|"受控执行 / 状态回传"| OPBUS
    end

    subgraph Surfaces["外部访问与通知"]
        direction TB
        USER(["浏览器终端<br/>HTTPS + Basic Auth"]):::ext
        TG(["Telegram Bot<br/>Critical 即时 · 晨报/周报"]):::ext
    end

    subgraph Optional["可选多机扩展 · 配置环境变量即启用"]
        direction TB
        BK["Backup 备机 (--node backup · 17 项)<br/>6h 异地归档 · 双向对称看门狗<br/>夜间唤醒调度"]:::opt
        WK["Worker 算力机 (--node worker · 14 项)<br/>REP-1 独立 SQLite 对账<br/>REP-2 回测农场 · S1~S4 情报"]:::opt
        BK -.->|"按需 / 夜间唤醒"| WK
    end

    OKX -->|"HTTPS 只读"| MKT
    WEB -->|"127.0.0.1:8766"| USER
    GUARD -->|"告警分级收敛"| TG
    AI -.->|"晨报 / 周报"| TG
    OPS -.->|"OFFSITE_DEST 异地备份 / 对称探测"| BK
    BK -.->|"主机失联 / 摘要异常直连告警"| TG
    WK -.->|"受限 SSH 只读拉取 & 回传"| OPS

    style Single fill:transparent,stroke:#38bdf8,stroke-width:1.5px,stroke-dasharray:4 4
    style Optional fill:transparent,stroke:#fbbf24,stroke-width:1.5px,stroke-dasharray:4 4
    style L1 fill:transparent,stroke:#334155,stroke-width:1px
    style L2 fill:transparent,stroke:#334155,stroke-width:1px
    style L3 fill:transparent,stroke:#334155,stroke-width:1px
```

### 纵深隔离设计

| 隔离边界 | 实现机制 | 防护目标 |
|---|---|---|
| **公网暴露面** | `server.py` 仅监听 `127.0.0.1:8765`，前置 `auth_gate.py`（`127.0.0.1:8766`，429 限流 + Basic Auth） | 杜绝引擎 REST 与后台面板直接暴露公网 |
| **凭证与密钥** | 容器 `mem_limit: 1g`、`.env` 权限 `600` 且**永不入备份包**；AI 沙箱零密钥挂载 | 即使备份泄露或沙箱越权，均无法触达交易所账户 |
| **AI 动作半径** | 仅开放只读快照 + `farm/staging` 写入；所有主机动作收敛为 `opverbs` 37 个固定 argv 动词 | 彻底阻断 Shell 注入与 LLM 直接下单/改参数风险 |
| **多机最小授权** | `serve_backup.py` 经 `authorized_keys` `command=` 强制入口 + 路径/大小/SHA-256 校验 | 算力节点仅可受限拉取备份与回传回测/对账结果 |

### 部署规模对比

默认通过环境变量 `FT_SINGLE_NODE=1`（见 [`common.py`](deploy/ops/lib/common.py)）启用**单机优先模式**：自动跳过跨机对账副本与 `primary-watch-backup.timer` 告警，不依赖外围节点即可跑通核心交易、风控与看板闭环。

| 运行规模 | 节点清单 | 核心能力 | 适用场景与边界 |
|---|---|---|---|
| **1 台主机（推荐起步）** | `--node primary`（179 项） | 完整交易引擎、行情采集、`cycle`/`daily`/`backup` 链、12 项 `selfcheck`、WebUI 看板、Hermes + `opbus`（含 `bt.run` 即时回测） | 零额外服务器成本，即装即跑；不含异地备份、跨机看门狗与异步回测农场 |
| **2 台主机（异地容灾）** | `primary` + `--node backup`（17 项） | 在单机闭环之上补齐**每 6h 异地备份**与**双向对称看门狗**，避免主力机失联静默 | 适合长期无人值守模拟/观察；如需独立对账，可将 `audit_replica.py` 迁移至备机 |
| **3 台主机（完整解耦）** | `primary` + `backup` + `--node worker`（14 项） | 完整复现三机解耦：独立 SQLite 复算（防单机盲区）、按需唤醒异步回测农场、本地 LLM 情报 S1~S4 | 需维护三机受限 SSH 密钥、备机 [`nightly.sh`](deploy/backup/nightly.sh) 与算力节点按需唤醒配置 |

---

## 快速开始

### 1. 30 秒本地体验 WebUI 看板（无需 Docker / Linux / 交易所密钥）

WebUI 完全基于 Python 标准库编写，所有前端脚本、图表库与字体已本地化（Zero-CDN），开箱内置 **确定性 Mock 仿真数据集**（45 天、51 笔历史成交、1 笔在持头寸）：

```bash
# Linux / macOS
WEBUI_DEFAULT_MODE=mock python3 webui/server.py --port 8765
```

```powershell
# Windows（自动探测本机 Python / py / uv 环境）
webui\start.bat
```

启动后访问 `http://127.0.0.1:8765/` 即可查看总览、权益曲线、持仓止损标尺、月度盈亏日历（支持下钻当日订单）、标的排行与风控状态。

<div align="center">
  <img src="webui/screenshot_overview_full.png" alt="ASTROLABE WebUI 看板预览" width="900" />
</div>

> [!TIP]
> **看板内置快捷键**：`1`~`9` 切换面板、`P` 隐私脱敏模式（Streamer Mode）、`M` 切换仿真/实盘模式、`R` 刷新、`F` 全屏、`?` 查看速查表。更多接口与网关部署详见 [webui/README.md](webui/README.md)。

---

### 2. 单机部署完整交易与运维闭环（Linux / Docker + systemd）

**前置要求**：Linux 主机、Python 3.10+、Docker Engine & Docker Compose v2、`systemd`。

1. **准备环境与脱敏配置**（切勿将 `.env` 或真实密钥提交至 Git）：
   ```bash
   cp deploy/engine/.env.example deploy/engine/.env
   cp deploy/engine/config.template.json deploy/engine/user_data/config.json
   # 编辑 deploy/engine/.env：保留 FT_SINGLE_NODE=1，填写 REST API 密码与 JWT 密钥
   # 编辑 deploy/engine/user_data/config.json：确认 dry_run=true，按需填入测试凭据
   chmod 600 deploy/engine/.env
   ```

2. **预览并原子落盘部署清单**（默认仅预览，加 `--apply` 后写入 `/srv/*`；支持本地沙箱预演）：
   ```bash
   # 本地无副作用预演：
   python3 deploy/tools/apply_manifest.py --node primary --root /tmp/astrolabe-stage --skip-chown

   # 生产主机正式预览与落盘（179 条 primary 清单）：
   python3 deploy/tools/apply_manifest.py --node primary
   python3 deploy/tools/apply_manifest.py --node primary --apply
   ```

3. **启动交易容器与核心自检**：
   ```bash
   docker compose -f deploy/engine/docker-compose.yml up -d
   # 切换为 v4.9 冻结基线（EmaBreakoutBreadth）并运行 12 项全检：
   python3 /srv/ft-dryrun/ops/selfcheck.py
   ```

4. **安装并启用 systemd 定时运维链**：
   ```bash
   cp deploy/units/*.service deploy/units/*.timer deploy/units/*.path /etc/systemd/system/
   systemctl daemon-reload
   systemctl enable --now ft-cycle.timer ft-daily.timer ft-backup.timer ft-agent.service ft-kill.path
   ```

<details>
<summary><b>可选：开启 2 节点 / 3 节点扩展配置指引</b></summary>

1. **备份与双向看门狗节点（BACKUP）**：
   - 在主力机 `/etc/ft-offsite.env` 配置 `OFFSITE_DEST` 与 `BACKUP_HOST`；
   - 在备机配置 `/etc/ft-watch.env`（设置 `PRIMARY_HOST`）并落盘 `python3 deploy/tools/apply_manifest.py --node backup --apply`（17 条）；
   - 在主力机启用 `primary-watch-backup.timer`，在备机启用 `primary-watch.timer`。
2. **独立对账、回测农场与情报节点（Worker）**：
   - 在 [`deploy/policy/autonomy.json`](deploy/policy/autonomy.json) 中配置 `farm.wake_mode` 与 `farm.wake_target`；
   - 在算力机配置 `PRIMARY_HOST` / `PRIMARY_SSH_TARGET`，落盘 `python3 deploy/tools/apply_manifest.py --node worker --apply`（14 条）并通过受限入口 [`serve_backup.py`](deploy/ops/serve_backup.py) 对接。

</details>

---

## AI 旁路治理与安全边界

系统将 AI 定位为**“沙箱内的受控值班员与研究员”**——遵循一条不可动摇的原则：**只可程序化放开“减少风险敞口”的动作，绝不放开“增加风险敞口”或直接下单的权限**。

### `opbus` 三档权限矩阵（共 37 个固定 argv 动词）

AI 容器（`magpie` / Hermes）无交易密钥、无宿主机 Shell，所有动作必须经 [`opverbs.py`](deploy/ops/opverbs.py) 校验标量参数并审计留痕（`hermes_decisions.jsonl`）：

| 权限级别 | 数量 | 约束机制 | 典型能力与边界 |
|---|---:|---|---|
| **`READ`** | 15 | 无副作用，随时放行 | 12 项 `selfcheck`、主机快照、`independent_global` 台账、P5 进度、告警查询、运行单测、生成只读研究汇总包 |
| **`WRITE`** | 18 | 速率限制 + 必填 `reason` + 审计 + 失败告警 + 自动 TTL 回退 | `ctl.pause` / `ctl.resume`、证据收紧广度闸门 `gate.set`（3..5 且 6h 回落）、有条件刹车 `ctl.kill`（需主机侧四条硬谓词至少一条成立）、即时回测 `bt.run`、触发 `autoapply` 候选校验（受 [`autonomy.json`](deploy/policy/autonomy.json) `min_dsr >= 0.95`、`verdicts=["skill"]`、`dry_run=true` 硬锁） |
| **`L1`（人工专属）** | 4 | **永远拒绝**，只可提交提案登记 | `change.param`（改策略参数）、`change.strategy`（切换策略类）、`whitelist`（改白名单）、`halt.reset`（解除硬熔断） |

### 代码级策略变体闸门（[`strategy_gate.py`](deploy/ops/strategy_gate.py)）
- **AST 静态安检**：强制 `IStrategy` 子类、导入白名单（仅允许 `math`/`numpy`/`pandas`/`talib`/`freqtrade` 等数值计算库，禁 `os`/`subprocess`/`socket`/`urllib`/`pickle`）、禁用 `eval`/`exec`/`open`/`__import__` 与 dunder 穿透、单文件 `<= 64KB` 且纯 LF。
- **物理隔离**：通过闸门的变体只允许进入临时回测容器运行，**绝不写入主引擎策略目录**。

---

## 策略基线与研究证否结论

### 冻结基线规范（`v4.9`，见 [`freeze.json`](deploy/engine/freeze.json)）

| 参数 / 机制 | 当前冻结口径 | 说明 |
|---|---|---|
| **策略类与周期** | `EmaBreakoutBreadth` / `4H` | 继承 [`EmaBreakout.py`](deploy/engine/EmaBreakout.py)（EMA20 > EMA60 + 收盘首破前 20 根最高价）；`startup_candle_count=399` 消除指标递归残差 |
| **交易池与仓位** | OKX 25 对现货 · 4 槽 · 4.0 USDT/仓 | `dry_run: true`、`dry_run_wallet: 100`；`vol_target` 按 30 根 4H 波动率等比缩放仓位（0.5x~1.0x，只缩不放） |
| **退出与硬风控** | 硬止损 `3%` · 跌破 EMA20 离场 · 最长持仓 7 天 | 含单日入场/名义上限、峰值回撤降半/熔断、单月亏损熔断（fail-closed）及交易所侧保护 |
| **信号广度闸门** | [`EmaBreakoutBreadth.py`](deploy/engine/EmaBreakoutBreadth.py) `MIN_SIGNAL_BREADTH=3` | 仅在同时出现 `>= 3` 个标的入场信号时放行（只做附加拒绝 + fail-open），降低平静期无效磨损 |
| **权威测量口径** | `independent_global`（全局单流）与独立窗口 | 严禁以重叠持仓虚增的“全信号口径”作为上线依据；执行成本盈亏平衡点约 `40–42 bps` |

### 5 条已被证否的研究方向（附样本外结论）

以下为本项目在多口径回测与滚动样本外检验（WFV）中证否的常见优化方向：

| 被证否方向 | 核心现象与实验数据 | 结论（为何不采纳） |
|---|---|---|
| **高波动减仓 / ATR 上限 / 移动止盈** | 三次同型反证（A1 波动过滤、trailing 止盈 `-17.98%`、ATR 上限 3 折 WFV 第 2 折失守 `ΔPF -0.156`） | 趋势突破策略利润高度依赖极端单边右尾；压低波动本质是**“用右尾收益换左尾平稳”** |
| **放宽广度闸门 / 扩容标的池（U1）** | 闸门 3→2 最大回撤放大至 `1.64×`；白名单 25→40 对成交增 25.7%，但总净利由 `+7.495U` 降至 `+3.852U` | 低流动性或边缘标的放大无效损耗，策略容量存在结构上限（~490 笔 / 11 个月） |
| **切至 1H 高频周期** | 1H 回测 902 笔 PF `0.968`（净亏 `-1.46U`），对比 4H 基线 289 笔 PF `1.214`（`+4.24U`） | 高频假突破激增，双边手续费与滑点彻底吞噬正期望 |
| **按历史利润剔除/优选标的** | 2025 年最差 5 对中有 4 对在 2026 年转正；第 3 折走前剔除使右尾收益被砍 `86%` | 跨周期交叉验证泛化力弱，属于典型事后过拟合 |
| **依赖 `price_side` 代理滑点** | 误将订单簿摆盘参数等效为实盘滑点保护 | 掩盖真实冲击成本；实际盈利极度依赖总摩擦成本 `<= 40 bps` |

---

## 测试与架构审计

项目内置零外部依赖单测套件与仓库级门禁，所有改动建议先通过以下三道本地校验：

```bash
# 1. 运行全量单元测试（共 13 个测试模块，Windows 下可通过 PYTHON 环境变量指定解释器）
sh deploy/tests/run_tests.sh

# 2. 校验 manifest 清单完整性、零 CRLF、Python 语法及 JSON 合法性
python3 deploy/sync.py --check-local

# 3. 严格模式架构审计（检查未声明投放、死链动词、canonical 节点约束等）
python3 deploy/tools/arch_audit.py --strict
```

**当前仓库校验基准状态**：
- `deploy/tests/run_tests.sh`：**12 / 13 通过**（0 失败；仅 `test_breadth_gate` 因本地无容器内 `freqtrade` 依赖自动记为 `SKIP`，在引擎容器内可全量执行）。
- `deploy/sync.py --check-local`：`OK (210 entries, 208 unique sources)`。
- `deploy/tools/arch_audit.py --strict`：退出码 `0`（0 结构性违规，0 警告）。

---

## 目录结构

```text
.
├── deploy/
│   ├── engine/          # Freqtrade compose、config.template.json、.env.example、freeze.json (v4.9) 与策略源码
│   ├── ops/             # 73 个运维/风控/台账/对账/门禁/opbus 文件（含 65 顶层脚本与 ops/lib/）
│   ├── units/           # 35 个 systemd service / timer / path 单元声明
│   ├── policy/          # 自主化与硬锁单一真源 autonomy.json
│   ├── tools/           # 原子部署 apply_manifest.py、架构审计 arch_audit.py 等
│   ├── market/          # OKX 公开 K 线增量采集器 collector.py
│   ├── runtime/         # 备份、异地推送与数据审计脚本
│   ├── hermes/          # Hermes Agent 配置、SOUL 规范、定时提示词与问答技能
│   ├── backup/ & intel/ # 可选多机扩展：备机看门狗调度与本地 LLM 情报流水线
│   ├── tests/           # 13 个自动化单测模块与统一入口 run_tests.sh
│   ├── manifest.json    # 210 条声明式部署清单（62 条 canonical 核验基线）
│   └── sync.py          # 清单一致性与同步校验脚本
├── webui/               # 零外部依赖 ASTROLABE 只读量化看板（Mock / Live 双模）
├── research/            # 槽位置换检验等独立量化研究脚本
├── .github/workflows/   # GitHub Actions CI 自动门禁（同步校验 / 架构审计 / 单元测试）
├── LICENSE              # MIT 开源许可证
└── README.md
```

### 关键模块入口

| 模块 | 入口文件 |
|---|---|
| **WebUI 看板与接口** | [webui/README.md](webui/README.md) · [webui/server.py](webui/server.py) · [webui/start.bat](webui/start.bat) |
| **策略内核与冻结基线** | [EmaBreakout.py](deploy/engine/EmaBreakout.py) · [EmaBreakoutBreadth.py](deploy/engine/EmaBreakoutBreadth.py) · [freeze.json](deploy/engine/freeze.json) |
| **AI 运维总线与门禁** | [opverbs.py](deploy/ops/opverbs.py) · [strategy_gate.py](deploy/ops/strategy_gate.py) · [autonomy.json](deploy/policy/autonomy.json) |
| **声明式部署与审计** | [manifest.json](deploy/manifest.json) · [apply_manifest.py](deploy/tools/apply_manifest.py) · [arch_audit.py](deploy/tools/arch_audit.py) |

---

## 免责声明

本项目仅供量化系统工程架构、自动化运维风控及回测研究学习参考。数字资产市场波动剧烈，任何回测结果或模拟盘（Dry-Run）表现均不构成投资建议或未来收益保证，使用者须自行评估并承担一切实盘风险。
