<div align="center">

<img src="assets/logo.svg" alt="ASTROLABE Logo" width="84" />

# ASTROLABE

**Multi-Exchange Spot Quant Kernel (OKX / Binance / Bybit), Deterministic Risk Ops & Sandboxed AI Control Plane — Single-Node First**

**English** · [简体中文](README.zh-CN.md)

[![CI](https://github.com/Hy1an/ASTROLABE/actions/workflows/ci.yml/badge.svg)](https://github.com/Hy1an/ASTROLABE/actions/workflows/ci.yml)
[![License: MIT](https://img.shields.io/badge/License-MIT-blue.svg)](LICENSE)
[![Python](https://img.shields.io/badge/Python-3.12%2B-3776AB?logo=python&logoColor=white)](#quick-start)
[![Mode](https://img.shields.io/badge/Trading-Dry--Run%20Only-10b981)](#strategy-baseline-and-research-findings)

[Key Features](#key-features) · [Architecture](#architecture) · [Quick Start](#quick-start) · [AI Security Boundaries](#ai-security-boundaries) · [Research Findings](#strategy-baseline-and-research-findings) · [Tests & Audits](#tests-and-audits)

<br/>

<img src="webui/astrolabe_dashboard.png" alt="ASTROLABE WebUI Dashboard Preview" width="92%" />

</div>

> [!IMPORTANT]
> **Single-Node First** reference implementation for quantitative trading engineering, locked to **`dry_run: true`** by default.  
> Across multi-stream signal ledgers and 3-fold walk-forward validation (DSR gap `-0.195`, failing the statistical skill gate), the built-in strategy is **not a persistent alpha**. The core value of this repository lies in **hard risk isolation, deterministic ops loops, drift-proof deployment, and a sandboxed AI control plane**. Not financial advice.

---

## Key Features

- **Trading Kernel & Isomorphic Risk Engine**: Built on Freqtrade Dry-Run (supporting OKX / Binance / Bybit spot via [`exchange.py`](deploy/ops/lib/exchange.py), 4 concurrent slots, frozen `v4.9` baseline on 25 OKX spot pairs). [`EmaBreakout.py`](deploy/engine/EmaBreakout.py) and [`strategy_mixins.py`](deploy/engine/strategy_mixins.py) offload hard circuit breakers, volatility scaling, and parameter loading to pure-stdlib [`risk_engine.py`](deploy/engine/risk_engine.py) and [`strategy_params.json`](deploy/engine/strategy_params.json) (fail-closed validated via [`schema.py`](deploy/ops/lib/schema.py) for research/live parity). Low-correlation alpha prototypes ([`VariantMeanReversion.py`](deploy/engine/variants/VariantMeanReversion.py), [`VariantXsecMomentum.py`](deploy/engine/variants/VariantXsecMomentum.py)), multi-exchange constraint modeling ([`exchange_constraints.py`](research/exchange_constraints.py)), and portfolio evaluation ([`portfolio_alpha.py`](research/portfolio_alpha.py)) live alongside in `variants/` and `research/`.
- **Deterministic Ops Loop**: `deploy/ops/` is organized into domain modules (`risk`/`farm`/`bus`/`reporting`/`sync`) behind a unified `python -m ops <command>` entrypoint, driven by streamlined `systemd` units (canonical schedule in [`SCHEDULING.md`](deploy/SCHEDULING.md)) spanning the 5-minute pulse guard (`ft-pulse.timer`), hourly sync (`cycle.sh`), daily audit chain (`daily_chain.sh`), and encrypted backups (`backup_chain.sh`).
- **Zero-Dependency Single-Process WebUI**: Pure Python stdlib backend serving zero-CDN static assets (with JSDoc + `tsc --noEmit` static verification on `webui/assets/*.js`). Listens on `127.0.0.1:8765` for Cloudflare Access / Tailscale zero-trust ingress (or switches on in-process Basic Auth + HTTP 429 rate limiting when `AUTH_USER`/`AUTH_PASS` are configured), supporting both **deterministic Mock simulation** and **Live engine mode** out of the box.
- **Framework-Agnostic Sandboxed AI Plane**: Slimmed-down [`SOUL.md`](deploy/hermes/SOUL.md) (~3.6 KB guardrails + routing index, loading `references/` on demand). The agent sandbox holds **zero exchange keys and zero host shell access**. Host actions run through the stdlib local MCP Server [`opbus_mcp.py`](deploy/ops/opbus_mcp.py) (typed JSON schemas over `stdio`/`unix`/loopback HTTP, compatible with `opbus.py`) backed by fixed-argv `opverbs`, while AI-generated strategy variants must pass static AST checks.
- **Declarative Drift-Proof Deployment**: Driven by [`manifest.json`](deploy/manifest.json) as the single source of truth, paired with atomic sync ([`apply_manifest.py`](deploy/tools/apply_manifest.py)), strict structural auditing ([`arch_audit.py`](deploy/tools/arch_audit.py)), and locked dev tooling ([`pyproject.toml`](pyproject.toml) / [`uv.lock`](uv.lock)).

---

## Architecture

Designed around **Single-Node First (`FT_SINGLE_NODE=1` by default) and strict isolation between trading execution and AI tooling**:

<div align="center">
  <img src="assets/architecture_overview.svg" alt="ASTROLABE System Architecture & Defense-in-Depth Topology" width="100%" />
</div>

### 1. Horizontal Scaling Topology (1 / 2 / 3 Nodes · 226 Manifest Entries)

| Deployment Tier | Node Flag | Scope & Capabilities |
|---|---|---|
| **1 Node (Recommended Default)** | `--node primary` (195 entries) | Full trading engine, multi-exchange market collector, deterministic risk/ops timers, single-process WebUI, and sandboxed AI MCP (`opbus_mcp`) |
| **2 Nodes (Off-Site DR)** | `primary` + `--node backup` (17 entries) | Adds 6-hour encrypted off-site backups and mutual symmetric watchdogs to detect primary host silence |
| **3 Nodes (Compute Decoupled)** | `primary` + `backup` + `--node worker` (14 entries) | Adds independent SQLite ledger reconciliation (preventing single-node blind spots), on-demand backtest farm, and local LLM intel pipeline |

### 2. Defense-in-Depth Security Boundaries

| Boundary | Enforcement Mechanism |
|---|---|
| **Public Exposure** | Single-process `server.py` binds strictly to `127.0.0.1:8765` behind Cloudflare Access / Tailscale zero-trust (or in-process Basic Auth + 429 lockout via `AUTH_USER`/`AUTH_PASS`) |
| **Secrets & Quotas** | Engine container capped at `mem_limit: 1g`; `.env` chmod `600` and excluded from all backup tarballs; AI sandbox mounts no exchange credentials |
| **Multi-Node Least Privilege** | `serve_backup.py` enforces restricted SSH `command=` entrypoints with path allowlists and SHA-256 verification |

<details>
<summary>Expand: Mermaid Topology Diagram Source</summary>

```mermaid
flowchart TB
    EX(["Exchange Public Market Data\n(OKX / Binance / Bybit)"]) --> MKT["Market Collector (4H)"]
    MKT -->|"Feather Sync"| ENG["Freqtrade Engine (dry-run · v4.9)"]
    ENG <-->|"REST / Control / Kill"| OPS["Deterministic Ops & Risk Chain (systemd)"]
    OPS -->|"Read-Only Snapshots / SQLite"| WEB["WebUI Single Process (:8765)"]
    WEB --> USER(["Browser Terminal"])
    OPS -->|"Severity-Gated Alerts"| TG(["Telegram Alerting"])
    OPS <-->|"Typed Dispatch"| OPBUS["opbus_mcp + opverbs (33 MCP Tools)"]
    OPBUS <-->|"Fixed Argv · Keyless"| AI["AI Agent Sandbox + AST Gate"]
    OPS -.->|"Off-Site Backup / Watchdog"| BK["Backup Node (--node backup)"]
    BK -.->|"On-Demand Wake"| WK["Worker Node (--node worker)"]
    WK -.->|"Restricted SSH Pull & Push"| OPS
```

</details>

---

## Quick Start

### 1. Preview WebUI Locally in 30 Seconds (No Docker / Linux / API Keys Required)

```bash
# Linux / macOS
WEBUI_DEFAULT_MODE=mock python3 webui/server.py --port 8765
```

```powershell
# Windows
webui\start.bat
```

Open `http://127.0.0.1:8765/` to explore the dashboard (seeded with a deterministic 45-day mock dataset; shortcuts: `1`–`9` switch tabs, `P` privacy blur, `M` toggle Mock/Live, `?` help). See [webui/README.md](webui/README.md) for API routes and gateway details.

### 2. Single-Node Linux Deployment (Docker + systemd)

```bash
# 1) Prepare environment, strategies, and sanitized config (never commit .env)
mkdir -p deploy/engine/user_data/strategies
cp deploy/engine/.env.example deploy/engine/.env
cp deploy/engine/config.template.json deploy/engine/user_data/config.json   # Or use config.binance.template.json for Binance Spot (raise MAX_STAKE_USDT >= 6.0 & MAX_RISK_USDT >= 0.30 in strategy_params.json for 5U MIN_NOTIONAL)
cp deploy/engine/EmaBreakout*.py deploy/engine/strategy_mixins.py deploy/engine/risk_engine.py deploy/engine/strategy_params.json deploy/engine/user_data/strategies/
chmod 600 deploy/engine/.env

# 2) Dry-run & apply the primary manifest atomically (use --root /tmp/stage --skip-chown for local staging)
python3 deploy/tools/apply_manifest.py --node primary
python3 deploy/tools/apply_manifest.py --node primary --apply

# 3) Start the engine and run the 12-point selfcheck
docker compose -f deploy/engine/docker-compose.yml up -d
python3 /srv/ft-dryrun/ops/selfcheck.py

# 4) Enable core single-node timers & risk guards (units are installed by step 2; skip primary-watch-backup.timer on single-node)
systemctl daemon-reload
systemctl enable --now ft-pulse.timer ft-cycle.timer ft-daily.timer ft-backup.timer ft-tests.timer ft-agent.service ft-kill.path ft-opbus-mcp.service astrolabe-webui.service
```

<details>
<summary>Optional: Scaling to 2 Nodes (Backup) or 3 Nodes (Worker)</summary>

1. **Backup Node (`backup`)**: Set `OFFSITE_DEST` and `BACKUP_HOST` in `/etc/ft-offsite.env` on primary, and `PRIMARY_HOST` in `/etc/ft-watch.env` on backup. Run `apply_manifest.py --node backup --apply`, then enable `primary-watch-backup.timer` and `primary-watch.timer`.
2. **Worker Node (`worker`)**: Configure `farm.wake_mode` and `farm.wake_target` in [`deploy/policy/autonomy.json`](deploy/policy/autonomy.json), set `PRIMARY_HOST` / `PRIMARY_SSH_TARGET` on the worker, and run `apply_manifest.py --node worker --apply` to sync via [`serve_backup.py`](deploy/ops/serve_backup.py).

</details>

---

## AI Security Boundaries

The AI plane strictly enforces **"grant only permissions that reduce risk exposure; never permit increasing exposure or placing live orders."** It is decoupled from any specific agent framework (with [`deploy/hermes/`](deploy/hermes/) included as a reference integration; the wake CLI can be swapped via `FT_AGENT_BIN`).

| Permission Tier | Verbs | Constraints | Representative Capabilities |
|---|---:|---|---|
| **`READ`** | 15 | Read-only / isolated summary writes; zero mutation of engine or config | `selfcheck`, host snapshot, `independent_global` ledger, P5 progress, alert history, unit tests, `research.pack` (weekly JSON pack) |
| **`WRITE`** | 18 | Rate-limited + mandatory `reason` audit + alerting + TTL auto-revert | `ctl.pause` (2h TTL) / `ctl.resume` (cannot override manual/brake pauses), tighten `gate.set` (12h revert), 4-predicate `ctl.kill` (recovered via `ttl_resume_kill.sh`), isolated `bt.run` (`strategy_gate.py` + separate `--strategy-path`) |
| **`L1` (Human-Only)** | 4 | **Always rejected for direct execution**; only allows filing proposals | `change.param` (unverified param edits), `change.strategy`, `whitelist`, `halt.reset` |

- **Boundary Between `L1 change.param` and Evidence-Gated Auto-Apply**: `L1 change.param` blocks unverified AI parameter edits. Conversely, `auto.candidate -> auto.apply` is a strictly evidence-gated pipeline governed by [`autonomy.json`](deploy/policy/autonomy.json) (requiring `DSR`, minimum sample size, `target_params` provenance, and `BOUNDS` allowlists), currently locked in `proposal_only` mode.
- **Static AST Strategy Gate** ([`strategy_gate.py`](deploy/ops/strategy_gate.py) & [`change.py`](deploy/ops/change.py)): AI-generated strategy variants must pass an AST allowlist (blocking `os`/`subprocess`/`socket`/`eval`/`open`/`setattr` and overrides of risk methods/constants), stay `<= 64KB`, use pure LF endings, and execute only inside an isolated temporary backtest container.
- **Dual-Locked Parameter Policy** ([`autonomy.json`](deploy/policy/autonomy.json)): Locked to `enabled: false` (`mode: "proposal_only"`) until strategy DSR passes the gate; guarded in code by fail-closed policy loading, `dry_run: true`, `min_dsr_prob >= 0.95` (strict `[0, 1]` probability validation), `verdicts: ["skill"]`, and explicit `ai_forbidden_verbs` (4) vs `always_human_only_verbs` (3).

---

## Strategy Baseline and Research Findings

**Frozen Baseline `v4.9`** ([`freeze.json`](deploy/engine/freeze.json)): [`EmaBreakoutBreadth`](deploy/engine/EmaBreakoutBreadth.py) (built on [`EmaBreakout.py`](deploy/engine/EmaBreakout.py): 4H `EMA20 > EMA60` + `HH20` breakout, `startup_candle_count=399`, 25 OKX spot pairs, 4 slots, `4.0 USDT` base stake, breadth gate `>= 3`, `-3%` hard stoploss, 7-day max hold). Smooth **30-bar realized volatility scaling** (`vol_target`, downscale only) is retained in the baseline after improving Calmar (MDD `18.6% → 16.0%`, net PnL `-8.9%`), whereas all hard-cutoff filters were falsified out-of-sample. Authoritative evaluation uses the `independent_global` single-stream ledger, with an estimated cost breakeven around `40–42 bps`.

### Falsified Common Optimizations

> **Strategic Pivot (P2)**: Core infrastructure is frozen; remaining research compute focuses on low-correlation multi-strategy portfolios (`farm` + `dsr.py` + `slot_permutation.py`), live slippage/fee reconciliation, and signal decay analysis — see [`research/ALPHA_FOCUS.md`](research/ALPHA_FOCUS.md).

| Hypothesis | Baseline & Sample Scope | Out-of-Sample Result | Why It Failed | Verification Tool / Evidence |
|---|---|---|---|---|
| **Hard volatility cutoff / ATR cap / trailing stop** | `v4.1` single-slot & `v4.6` 3-fold WFV (25 pairs, 4H) | Disproved 3×: trailing stop `-17.98%`; ATR cap failed Fold 2 of 3-fold WFV; `calib_blend` `dsr=0.0008` | Unlike smooth `vol_target` sizing, hard cutoffs/trailing stops amputate right-tail trend payoffs | [`variant_atrcap.py`](deploy/engine/variants/variant_atrcap.py) · [`calib_blend.py`](deploy/ops/calib_blend.py) |
| **Relax breadth gate / expand universe** | `v4.7` forward ledger & `2026-01~11` 40-pair backtest | Gate `3 → 2` widened drawdown `1.64×`; `25 → 40` pairs dropped net PnL (`+7.495U → +3.852U`) | Thin-liquidity tail pairs amplify fee/slippage drag; structural capacity caps near ~490 trades / 11 mo | [`prereg_conc.py`](deploy/ops/prereg_conc.py) · [`signal_ledger.py`](deploy/ops/signal_ledger.py) |
| **Switch to 1H higher-frequency bars** | `2026-01~11` matched 4H vs 1H comparison | 1H: 902 trades, PF `0.968` (`-1.46U`) vs 4H: 289 trades, PF `1.214` (`+4.24U`) | Spikes in false breakouts let two-way fees and slippage erode positive expectancy | [`farm_score.py`](deploy/ops/farm_score.py) · [`dsr.py`](deploy/ops/dsr.py) |
| **Pair selection / pruning by past PnL** | `v4.6` 3-fold rolling pair selection (25 pairs) | 4 of top-5 worst pairs turned profitable the next year; walk-forward pruning cut Fold-3 profit by `86%` | Cross-period pair ranking does not generalize (classic in-sample overfitting) | [`slot_permutation.py`](research/slot_permutation.py) |
| **Using `price_side` as slippage proxy** | `v4.0` dry-run fill audit | Backtests mistook orderbook side parameters for actual market impact protection | Hides execution slippage, causing systematically optimistic simulated PnL | [`trade_review.py`](deploy/ops/trade_review.py) |

---

## Tests and Audits

```bash
uv run ruff check deploy/ webui/ research/         # Lint & unused import checks
uv run pytest                                     # Full unit & boundary contract suite
sh deploy/tests/run_tests.sh                      # Pure-stdlib runner (host / container compatible)
uv run python deploy/sync.py --check-local        # Verify manifest integrity, zero CRLF, Python syntax & JSON
uv run python deploy/tools/arch_audit.py --strict # Strict structural architecture audit (0 errors, 0 warnings)
```

---

## Repository Structure

```text
.
├── assets/              # Project logo & vector architecture diagram (SVG)
├── deploy/
│   ├── engine/          # Freqtrade compose, freeze.json (v4.9), strategy_mixins.py & pure signal strategies
│   ├── ops/             # Modular ops package split by risk/farm/bus/reporting/sync (python -m ops)
│   ├── units/           # Streamlined 28 systemd service / timer / path units
│   ├── SCHEDULING.md    # Single canonical timeline-trigger-lock schedule ledger
│   ├── policy/          # Single source of truth for autonomy & hard locks (autonomy.json)
│   ├── tools/           # Atomic apply_manifest.py, strict arch_audit.py, etc.
│   ├── market/          # Multi-exchange public OHLCV incremental collector (collector.py: OKX / Binance / Bybit)
│   ├── runtime/         # Local backup, off-site push & multi-exchange data audit (data_audit.py)
│   ├── hermes/          # Optional AI agent integration (3.6 KB SOUL + on-demand references/)
│   ├── backup/ & intel/ # Optional multi-node scaling: backup watchdog & local LLM intel pipeline
│   ├── tests/           # Automated unit & boundary contract tests
│   ├── manifest.json    # Declarative deployment manifest (226 entries)
│   └── sync.py          # Manifest verification & synchronization tool
├── webui/               # Zero-dependency ASTROLABE read-only dashboard (JSDoc + tsc verified)
├── research/            # Alpha research focus, slot-permutation & portfolio validation scripts
├── pyproject.toml       # Unified Python dependencies, ruff & pytest configuration
├── uv.lock              # Locked dev dependency versions
├── .github/workflows/   # GitHub Actions CI verification gates
├── LICENSE              # MIT License
├── README.md            # English Documentation
└── README.zh-CN.md      # 简体中文文档
```

---

## Disclaimer

This repository is provided solely for educational and engineering reference in quantitative trading infrastructure, deterministic risk operations, and out-of-sample backtest methodology. Digital asset markets carry substantial risk; simulated or dry-run results do not guarantee future performance. Evaluate independently and assume full responsibility for any live deployment.
