# ASTROLABE (星盘) 量化监控看板 WebUI

> 系统定名：**ASTROLABE（星盘）—— 测方位不掌舵**  
> 策略规范：**v4.5 (EmaBreakout)** ｜ 标的白名单：**OKX 25对现货** ｜ 预热柱线数：**startup_candle_count=399**

面向自主投资系统的高性能全景监控看板，支持生产直连与确定性仿真双模运行，全景呈现账户资产水位、每日交易量与盈亏、日历热力图、在持仓位止损距离、AI 决策链路与风控熔断指标。

![ASTROLABE 看板全景预览](astrolabe_dashboard.png)

---

---

## 快速启动

看板后端采用纯 Python 标准库编写（无需安装任何外部 pip 依赖），前端采用单页架构与 Zero-CDN 本地托管图表/字体资源。

### 启动与运行

#### 方案一：本地零配置极速预览（双击或命令行）

直接运行 Windows 智能批处理：
```cmd
start.bat
```
或直接通过 Python 启动：
```bash
python server.py --port 8765
```
> **提示**：本地默认进入**仿真模式**，内置基于确定性回测参数的高保真数据集（45天、51笔真实成交、1笔在持头寸），无需服务器或 API 即可全功能完整预览。实盘模式直连则无缝呈现 25 对现货生产全量监控。

#### 方案二：生产主机部署与公网网关

`primary` 生产环境部署、Basic Auth 网关、`cloudflared` 公网隧道、`/vendor/*` 本地化与日常发布/回滚流程，详见 [生产部署与运维](#readme-deploy)。

### 文件架构

```
webui/
  ├── server.py       # 双模后端服务（实盘直连 / 确定性量化回测仿真，纯标准库）
  ├── index.html      # 现代暗黑量化金融终端单页应用（Chart.js / 日历热力图 / 止损标尺）
  ├── start.bat       # Windows 智能自适应环境启动脚本
  ├── astrolabe/      # 后端核心包（含内建单进程鉴权 auth.py / 指标 / 信号 / 静态路由）
  ├── deploy/         # vendor 本地化与图标子集化辅助脚本（systemd 单元统一收敛在 deploy/units/）
  └── README.md       # 本说明文档（WebUI 唯一说明文档）
```

> 2026-11-25 起前端由单文件拆为 `index.html` + `assets/app.css` + 6 个 JS 文件，详见 [生产部署与运维](#readme-deploy) 的「2026-11-25 前端拆分」小节。

---

## 核心功能

### 核心功能矩阵

| 模块 | 功能说明 | 核心特性 |
|---|---|---|
| **📊 资产总览** | 累计净收益、胜率、盈亏比(PF)、单笔期望、最大回撤(MDD)与账户资金分布 | 动态跳字动效、资金使用率进度条 (上限 16U)、Top5 盈利标的排行、**一键隐私脱敏 (Streamer Mode)** |
| **📈 曲线图表** | 资产权益走势（累计收益曲线 / 单日收益柱状图）、交易频次分布、日胜率轨迹 | 平滑贝塞尔曲线、十字悬停交互、周期联动、**星期收益表现 (Day-of-Week Alpha)** |
| **🔄 当前持仓** | 实时在持头寸监控，标的方向（做多/做空）、持仓耗时与浮动盈亏 | **止损安全垫标尺**（开仓价、最新价、硬止损 -3.0% 相对位置与安全缓冲%） |
| **📅 日历明细** | **月度收益日历热力图 (PnL Calendar Heatmap)** 与每日详细流水 | **8列排布（含周累计汇总）**、红绿盈亏深浅色阶、**点击任意日期即刻穿透查看当日交易下钻 (Drill-Down Modal)** |
| **📋 历史成交** | 历史完整成交订单明细，支持多维度检索与分析 | 搜索、盈亏/出场原因过滤、分页控制、**点击任意订单弹窗拆解进出场全量费率与持仓报告 (Trade Detail Modal)** |
| **🏆 标的排行** | OKX 现货标的对比全景（实盘支持 25 对白名单，仿真内置 8 对基线） | **标的利润贡献度环形图 (Doughnut)**、金银铜牌榜、胜率排行、均笔收益与最佳/最差单笔对比矩阵 |
| **🛡️ 风控与冻结** | 实时风控水位（仓位占用、敞口限额、24h日亏上限、MDD熔断）、v4.5 冻结规范 | 策略参数不可篡改校验 (SHA-256)、单仓 4.0U、最大并发 4 仓、小时探针 P5 零漂移验证 |
| **🤖 决策链路** | AI 策略评估链路与信号漏斗（`lfm2-2_6b v4.5`） | 突破确认/滤网拦截原因、决策耗时与置信度条、沙盒只读隔离状态 |
| **🧠 行情情报** | 链上流动性与宏观情绪快报（情报流水线每日产出） | 覆盖度与新奇度标签、结构化 Markdown 阅读 |
| **📋 巡检晨报** | `ft-agent` 自动化巡检晨报全文展示 | 异地备份状态、环境状态、定时任务运行情况 |
| **🔔 系统警报** | 系统运行与日审日志记录（`alerts.jsonl`） | 按级别过滤（错误 / 警告 / 常规）、时间戳检索 |
| **🔄 双模切换与诊断** | **仿真回测 / 实盘生产 0ms 无缝切换** ｜ **实盘连接诊断向导横幅** | 记忆偏好持久化 (`localStorage`)、端口与数据库自动探测、断连指引与一键切回仿真演示 |
| **⌨️ 全局快捷键** | 键盘沉浸式控制系统 (Google 快捷键规范) | `1`~`9` 切Tab、`P` 隐私切换、`R` 刷新、`M` 模式切换、`F` 全屏、`?` 帮助速查 |

---

## API 规范与快捷键

### 核心 API 端点

| 路由 | 方法 | 参数 | 说明 |
|---|---|---|---|
| `/` | GET | - | WebUI 前端单页应用 |
| `/api/status` | GET | `mock=true/false` | 系统核心状态、引擎配置、账户资金、风控水位、冻结规范 |
| `/api/trades/summary` | GET | `days=7/30/90/365`, `mock` | 核心 KPI 统计汇总（总盈亏、胜率、PF、MDD、期望值） |
| `/api/trades/daily` | GET | `days`, `mock` | 每日收益、成交笔数、胜率、手续费明细 |
| `/api/trades/equity` | GET | `days`, `mock` | 资金权益走势曲线序列点 |
| `/api/trades/pairs` | GET | `days`, `mock` | 现货标的盈亏与胜率对比数据 |
| `/api/trades/open` | GET | `mock` | 活跃在持头寸、标记价格与止损基准 |
| `/api/trades/history` | GET | `days`, `mock` | 历史成交订单流水明细 |
| `/api/decisions` | GET | `mock` | AI 策略评估决策漏斗与置信度记录 |
| `/api/intel` | GET | `mock` | 链上与宏观行情监测情报 |
| `/api/agent` | GET | `mock` | ft-agent 巡检晨报内容 |
| `/api/alerts` | GET | `mock` | 系统警报日志 |
| `/api/export/trades.csv` | GET | `days`, `mock` | 历史成交流水 CSV 下载 |
| `/api/export/daily.csv` | GET | `days`, `mock` | 每日绩效流水 CSV 下载 |
| `/api/healthz` | GET | - | 服务健康检查探针 |

### 全局快捷键（Google 快捷键规范）

| 按键 | 功能 |
|---|---|
| `1` ~ `9` | 切换 Tab |
| `P` | 隐私脱敏切换（Streamer Mode） |
| `R` | 刷新 |
| `M` | 模式切换（仿真 / 实盘） |
| `F` | 全屏 |
| `?` | 帮助速查 |

### 部署与运维补充接口

- `GET /api/signal`：信号诊断，按策略入场规则逐对判定（详见下文「2026-11-15 新增『信号诊断』页」）。
- `GET /api/signal/history?days=30`：历史信号回放，找出 `enter_long == 1` 的收盘并按 trades 表 `open_date` ±4 小时匹配是否成交。
- `GET /api/bundle`：一次请求返回全部 13 个面板数据，前端 `refresh()` 优先走它，失败自动回退到逐接口并发。
- `/vendor/*`：`server.py` 静态路由（白名单扩展名 + 路径穿越拦截），服务本地图表引擎与字体。
- `/assets/*`：`server.py` 静态路由（白名单扩展名 `.js/.css` + 路径穿越拦截），服务拆分后的外部化前端资源。

---

## 生产部署与运维

<a id="readme-deploy"></a>

> 本章为部署运维正本；安全与回滚另见 [安全与回滚](#安全与回滚)。

### 部署概览

主机：primary · <PRIMARY_HOST>:22 · Debian 13 · systemd

#### 组成

| 组件 | 路径 | 监听 | 运行身份 |
|---|---|---|---|
| 看板后端（纯标准库单进程） | /srv/webui/server.py | 127.0.0.1:8765 | astrolabe-webui |
| 前端单页 | /srv/webui/index.html | - | - |
| 本地静态资源（图表引擎/字体） | /srv/webui/vendor/ | 由 server.py 提供 /vendor/* | - |
| 外部化前端资源（app.css + 6 个 JS） | /srv/webui/assets/ | 由 server.py 提供 /assets/* | - |
| 内建可选认证与限流 | /srv/webui/astrolabe/auth.py | 单进程内建（默认零认证，设 AUTH_USER/AUTH_PASS 开启 Basic Auth） | - |
| 服务单元 | /etc/systemd/system/astrolabe-webui.service | - | - |
| 可选凭据 | /etc/astrolabe-webui.env（600 root） | - | - |

公网入口：cloudflared 隧道（推荐结合 Cloudflare Access 零信任，或启用 `/etc/astrolabe-webui.env` 内建 Basic Auth）直接反代：
`webui.example.com -> http://127.0.0.1:8765`
（不再需要独立 `auth_gate.py` 与 `:8766` 双跳代理）

#### 数据来源（全部只读）

- FT_API=http://127.0.0.1:8899（ft-dryrun 容器，Freqtrade REST）
- FT_ROOT=/srv/ft-dryrun（tradesv3.sqlite、reports/*.json、freeze.json、intel/）
- AGENT_OUT=/srv/ft-agent/out/latest.md（巡检晨报）

两个单元都开了 ProtectSystem=strict / ProtectHome / PrivateTmp / NoNewPrivileges，
看板进程以 audit-replica 身份读取 /srv/ft-dryrun（该目录 700，属主 audit-replica）。

#### 访问

https://webui.example.com/ —— HTTP Basic Auth

- 账号密码：`/etc/astrolabe-webui.env`（只有 root 可读，不要在聊天里贴内容）
- 查看：`cat /etc/astrolabe-webui.env`
- 改密码：改 `AUTH_PASS` 后 `systemctl restart astrolabe-webui`（若已采用 Cloudflare Access / Tailscale 零信任，可直接留空 `/etc/astrolabe-webui.env` 零认证直连）

### 前端资源本地化（2026-11-15）

原来 index.html 从 cdn.jsdelivr.net 与 fonts.googleapis.com 拉 Chart.js / 字体，
国内网络或 CDN 不可达时 `<script>` 会阻塞解析，整页白屏、点什么都没反应。
现已全部本地化：

- /vendor/chart.umd.min.js（205 KB）
- /vendor/chartjs-adapter-date-fns.bundle.min.js（51 KB）
- /vendor/fonts.css + /vendor/fonts/*.woff2（Google Sans / Roboto Mono latin 子集，16 个文件，共约 414 KB）

> **2026-11-24 起 vendor 已入库**：20 个文件随 `deploy/manifest.json` 声明式同步（`src: webui/vendor/*`，`dest: /srv/webui/vendor/*`），全新节点不再需要手工 `scp` + `fetch_vendor.py`。
- /vendor/material-symbols.css + /vendor/fonts/material-symbols-outlined.woff2（图标子集，约 72 KB；全量字体 4 MB，按 `webui/deploy/icons.txt` 子集化）

重新抓取（换版本时）：在仓库根目录本地跑，产物直接落到 `webui/vendor/`，再按需更新 manifest 条目数：

```bash
sed 's#OUT = "/srv/webui/vendor"#OUT = "webui/vendor"#' webui/deploy/fetch_vendor.py > /tmp/fv.py
python3 /tmp/fv.py && python3 deploy/sync.py --check-local
```

（旧流程是 `scp` 上 primary 后手工执行——那个流程已被 manifest 声明式同步取代。）

server.py 新增 `/vendor/*` 静态路由（白名单扩展名 + 路径穿越拦截）。

### 日常运维

```bash
systemctl status astrolabe-webui
journalctl -u astrolabe-webui -f
curl -s -o /dev/null -w '%{http_code}\n' http://127.0.0.1:8765/api/healthz   # 200
```

### 更新代码

本地 `<REPO_ROOT>\webui` 改完后，优先使用声明式三节点同步工具校验并推送（服务通过 `server.py` 注入 `window.__ASTROLABE_DEFAULT_MODE__` 自动切为实盘默认值，无需再手工 `scp` 或 `sed -i gIsMock`）：

```bash
python deploy/sync.py --check-local
python deploy/sync.py --apply --node primary
ssh primary 'systemctl restart astrolabe-webui'
```

### 2026-11-15 修复记录

1. **index.html 内联脚本语法错误**：`renderEquityChart()` 里 `const ctx` 声明了两次
   （2354 行与 2389 行），JS 解析直接失败 → 整页无数据、点击无反应。
   已删除重复声明，并用 `node --check` 校验通过。
2. **前端资源本地化**（见上节），消除 CDN 依赖。
3. **渲染容错**：`renderCurrentView()` 改为逐模块 try/catch，
   单个面板报错不再拖垮整页。

### 2026-11-15 性能优化

| 项目 | 优化前 | 优化后 |
|---|---|---|
| 图标字体 | 4.0 MB（全量可变字体） | 55 KB（icon_names 只保留 52 个实际图标） |
| vendor 总量 | 4.6 MB | 772 KB |
| 静态资源缓存 | no-cache，每次全量重下 | `max-age=31536000, immutable` + ETag（二次访问 304） |
| HTTP 连接 | HTTP/1.0，每个请求一条 TCP | HTTP/1.1 keep-alive，11 个接口 1 条连接 |
| 每次请求的 DB 查询 | 静态资源也查 trades 表 | 仅 /api/* 查，且 5 秒 TTL 缓存 |

其他修复：
- 余额字段：Freqtrade 返回的是 `currencies[]` 嵌套结构，服务端归一化出顶层 `total/free/used`，前端也做了兼容回退。修复前「可用资金 / 占用保证金」显示 `--`，
  现在显示 20.0000 / 0.0000 USDT。
- 空态提示：无成交时「每日净收益」卡片中央显示「引擎运行中，暂无成交数据」，
  不再是一片空白。
- 图标一致性：把 📊 / ☕ 等 emoji 换成 Material 图标，避免缺少 emoji 字体时显示豆腐块。
- 决策链路：修复 `undefined` 字段（pair 缺失、model 为 none、confidence 为 null 时的显示）。
- 轮询：页面切到后台时暂停 30 秒轮询，切回前台立即刷新一次。

图标子集重新生成（页面新增图标时需要更新列表）：

```bash
ssh primary 'python3 /tmp/fetch_vendor.py'   # 先 scp deploy/fetch_vendor.py 上去
```

图标名列表见 `webui/deploy/icons.txt`，提取脚本 `webui/deploy/extract_icons.py`。

### 2026-11-15 移动端适配与细节优化

- **响应式布局**：≤900px 顶栏自动换行、隐藏次要按钮（快捷键帮助 / 全屏 / 刷新倒计时）、
  标题与图标缩小、卡片内边距收紧、图表高度 220px；≤560px 隐藏 7/30/90/全部 时间切换。
  实测 390px（手机）与 768px（平板）均无横向溢出（scrollWidth == clientWidth）。
- **当前持仓页**：顶部新增 4 格概览（在持仓位 / 总浮动盈亏 / 平均收益率 / 占用保证金），
  不再是一张卡片配大片空白；隐私模式下数值同样脱敏。
- **胜率演化曲线**：无成交日改为 null + spanGaps，避免曲线被 0% 拉出误导性低谷。
- 回归：11 个页面 × 实盘/仿真两种模式扫描 undefined / NaN / [object Object]，均为空。

### 2026-11-15 新增「信号诊断」页

回答「引擎为什么一直不开仓」：按策略入场规则实时计算 8 对标的的状态。

- 数据源：Freqtrade `/api/v1/pair_candles?pair=...&timeframe=4h&limit=2`，返回的
  `columns` 里已包含策略算好的 `ema20` / `ema60` / `hh20`，无需服务端重算指标。
- 服务端 `get_signal_data()`（server.py）：对 `FROZEN_PAIRS` 逐对取最新一根 4H K 线，判定
  `trend_ok = ema20 > ema60`、`breakout_ok = close > hh20 and volume > 0`，
  并给出 `gap_pct = (hh20 - close) / close * 100`（还差多少突破）、`dev_ema20_pct`（距 EMA20 的偏离）、
  `age_hours`（K 线新鲜度）。新接口：`GET /api/signal`。
- 前端：新增导航页「信号诊断」（`page-signal`，图标 sensors），顶部 4 格概览
  （趋势成立 N/8、入场信号成立、K 线新鲜、周期与更新时间），下方表格逐对展示
  现价 / EMA20-EMA60 / 前 20 根最高价 / 距突破 / 距 EMA20 / 状态徽章（信号成立 / 等突破 / 趋势未成立）。
- 价格小数位按量级自适应（≥100 用 2 位、≥1 用 3 位、<1 用 5 位），避免 DOGE 这类低价币显示成 0.06。

### 2026-11-15 /api/bundle 与历史信号回放

#### /api/bundle

一次请求返回全部面板数据，前端 `refresh()` 优先走它，失败自动回退到逐接口并发。

- 服务端把 13 个面板放进 `ThreadPoolExecutor(max_workers=8)` 并发计算（串行反而更慢）。
- 为此把 `/api/status`、`/api/alerts`、`/api/agent`、`/api/intel`、`/api/decisions`
  的内联负载抽成了 `build_status_payload` / `build_alerts` / `build_agent` /
  `build_intel` / `build_decisions`，原分支改为 `self.j(build_x(...))`。
  重构前后 7 个稳定接口的 md5 完全一致，行为未变。
- 瓶颈在 Freqtrade API（单次 250~400ms，并发会排队），因此给 K 线类数据加了 TTL 缓存：
  `/api/signal` 60 秒、`/api/signal/history` 300 秒（4H K 线一天只变 6 次）。
- 实测（公网）：11 次并发请求 1.78~3.86s，bundle 0.9~2.2s，约快一倍。

#### 历史信号回放

信号诊断页下半部分新增卡片，回答「历史上出现过信号吗、当时为什么没成交」。

- `GET /api/signal/history?days=30`：逐对取 `days*6+10` 根 4H K 线，找出策略自算的
  `enter_long == 1` 的收盘，再按 trades 表 `open_date` ±4 小时匹配是否真的成交。
- 未成交时给出原因：引擎启动前（读 freqtrade.log 首行得到启动时间）/ 引擎运行中但被风控闸门拦截。
- 当前结果：近 30 天 3 次信号（BTC 10-21、UNI 11-04 两次），全部发生在 11-08 16:37 UTC
  引擎启动之前，所以 0 成交。

### 回滚

```bash
systemctl disable --now astrolabe-webui
cp -a /etc/cloudflared/config.yml.bak-astrolabe /etc/cloudflared/config.yml
systemctl restart cloudflared
# DNS 记录 webui.example.com 需在 Cloudflare 面板删除
```

### 已知状态

- ft-dryrun 的 tradesv3.sqlite 当前 0 笔成交（引擎 2026-11-14 16:10 起跑，心跳正常），
  实盘模式下交易类面板为空；右上角切「仿真」可看完整演示数据（+0.6182 U / 胜率 62.5%）。
- 看板对 Freqtrade 只读，不下单、不改参数。

### 2026-11-25 前端拆分：内联 CSS/JS → 外部静态资源（零框架、零构建）

原 `index.html` 是 4,742 行 / 217 KB 的单文件（1,248 行内联 CSS + 2,714 行内联 JS），
每次改动都是整页重下、无法按文件 review、任何一处语法错误都会让整页白屏。
现拆成 1 个 HTML + 7 个外部资源，**没有引入任何框架、打包器或 npm 依赖**，
仍由同一份 `server.py`（纯标准库）直出。

| 资源 | 行数 | 字节 | 职责 | 对应原 index.html 行 |
|---|---:|---:|---|---|
| `webui/index.html` | 784 | 39 KB | 只保留 DOM 结构与 7 个 `<link>/<script>` 引用 | 1-12, 1263-2025, 4742-4743 |
| `webui/assets/app.css` | 1,248 | 44 KB | 原 `<style>` 整段原样搬移（未重排 / 未压缩 / 未改选择器） | 14-1261 |
| `webui/assets/core.js` | 361 | 15 KB | 全局状态、snackbar、隐私模式、页面导航、模式/全屏/自动刷新、导出 | 2027-2387 |
| `webui/assets/ui.js` | 455 | 20 KB | 弹窗/模态（含 top-layer 退出动画）、快捷键、格式化工具、`api()` 与连接状态 | 2388-2842 |
| `webui/assets/charts.js` | 503 | 23 KB | 图表主题/默认值、KPI、余额、迷你资金曲线、资金曲线与每日净收益 Chart 实例 | 2843-3345 |
| `webui/assets/pages.js` | 684 | 36 KB | 信号诊断、当前持仓、日历热力图、每日页、历史成交分页、标的排行、表格排序 | 3346-4029 |
| `webui/assets/panels.js` | 576 | 34 KB | 复制工具、风险面板、决策链路、情报/Agent、告警、`timeSince` | 4030-4605 |
| `webui/assets/boot.js` | 135 | 5 KB | `refresh()`（`/api/bundle` + 逐接口回退）、visibilitychange 轮询、首屏初始化 | 4606-4740 |

**加载顺序**（顺序即语义，不能调换）：

```html
<link rel="stylesheet" href="/vendor/fonts.css">
<link rel="stylesheet" href="/vendor/material-symbols.css?v=2">
<link rel="stylesheet" href="/assets/app.css">      <!-- 原 <style> 的位置，级联顺序不变 -->
<script src="/vendor/chart.umd.min.js"></script>    <!-- Chart 必须在业务脚本之前 -->
<script src="/vendor/chartjs-adapter-date-fns.bundle.min.js"></script>
...
<script src="/assets/core.js"></script>
<script src="/assets/ui.js"></script>
<script src="/assets/charts.js"></script>
<script src="/assets/pages.js"></script>
<script src="/assets/panels.js"></script>
<script src="/assets/boot.js"></script>             <!-- 最后：顶层立即执行代码在这里 -->
```

拆分是**逐行切片**，不是重写：6 个 JS 文件按上表顺序拼起来与原内联脚本
（index.html:2027-4740）**字节完全一致**，`app.css` 与原 `<style>` 体
（index.html:14-1261）字节完全一致。因此没有函数改名、没有变量改名、没有
`import/export`、没有 `type="module"`（classic script 共享同一个全局词法环境，
`let/const` 顶层声明跨脚本依旧可见，执行时机与拆分前一致）。

`server.py` 新增 `/assets/*` 静态路由（白名单扩展名 `.js/.css` + 路径穿越拦截），
缓存策略与 `/vendor/*` 的 1 年 immutable 不同：资源随版本变动，走 `no-cache` + ETag
条件请求，部署后不会被旧缓存绊住。CSP 无需改动——`script-src 'self' 'unsafe-inline'`、
`style-src 'self' 'unsafe-inline'` 已同时允许外部同源资源、`server.py` 注入的
`window.__ASTROLABE_DEFAULT_MODE__` 内联小脚本，以及 DOM 上的 `style="..."` 属性。

部署：7 个资源已在 `deploy/manifest.json` 声明（`node: primary`，`dest: /srv/webui/assets/<同名>`，
`0644 root:root`），`python deploy/sync.py --apply --node primary` 会一并推送，无需手工 scp。
回滚只需把 `webui/index.html` 换回拆分前版本（旧文件自带内联 CSS/JS，与新资源并存不冲突）。

---

## 安全与回滚

### 访问控制（Basic Auth）

- 公网入口：https://webui.example.com/ —— HTTP Basic Auth。
- 账号密码：`/etc/astrolabe-webui.env`（只有 root 可读，不要在聊天里贴内容）。
- 查看：`cat /etc/astrolabe-webui.env`。
- 改密码：改 `AUTH_PASS` 后 `systemctl restart astrolabe-webui`（或使用 Cloudflare Access / Tailscale）。
- 凭据文件（可选）：`/etc/astrolabe-webui.env`（600 root）。
- 单进程可选认证：`/srv/webui/astrolabe/auth.py` 收编在 `server.py`（`127.0.0.1:8765`），零双跳代理进程。
- systemd 加固：`astrolabe-webui.service` 开启 `ProtectSystem=strict / ProtectHome / PrivateTmp / NoNewPrivileges`，
  看板进程以 `audit-replica` 身份读取 `/srv/ft-dryrun`（该目录 700，属主 `audit-replica`）。
- 看板对 Freqtrade 只读，不下单、不改参数。

### 回滚步骤

```bash
systemctl disable --now astrolabe-webui
cp -a /etc/cloudflared/config.yml.bak-astrolabe /etc/cloudflared/config.yml
systemctl restart cloudflared
# DNS 记录 webui.example.com 需在 Cloudflare 面板删除
```

- 前端拆分回滚：只需把 `webui/index.html` 换回拆分前版本（旧文件自带内联 CSS/JS，与新资源并存不冲突）。
- 公网入口回滚依赖原配置备份 `/etc/cloudflared/config.yml.bak-astrolabe`。

---

## 相关链接
- 看板全景预览图：[astrolabe_dashboard.png](astrolabe_dashboard.png)
- 公网访问入口：https://webui.example.com/ （HTTP Basic Auth）
- cloudflared 隧道路由：`webui.example.com -> http://127.0.0.1:8765`（隧道 your-tunnel）
- cloudflared 原配置备份：`/etc/cloudflared/config.yml.bak-astrolabe`
- 图标名列表：`webui/deploy/icons.txt`；提取脚本：`webui/deploy/extract_icons.py`
- 静态资源抓取脚本：`webui/deploy/fetch_vendor.py`
- 声明式同步清单：`deploy/manifest.json`；同步工具：`deploy/sync.py`
- 信号诊断数据源接口：`/api/v1/pair_candles?pair=...&timeframe=4h&limit=2`（Freqtrade REST）
- 巡检晨报：`/srv/ft-agent/out/latest.md`
- 历史成交库：`/srv/ft-dryrun/tradesv3.sqlite`
