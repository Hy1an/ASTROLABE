// ASTROLABE WebUI 零构建离线类型声明（仅供 tsc --noEmit 使用，浏览器不加载）

interface Window {
  __ASTROLABE_DEFAULT_MODE__?: "mock" | "live";
  webkitFullscreenElement?: Element | null;
  msFullscreenElement?: Element | null;
  webkitExitFullscreen?: () => Promise<void>;
  msExitFullscreen?: () => Promise<void>;
}

interface HTMLElement {
  _animId?: number | null;
  webkitRequestFullscreen?: () => Promise<void>;
  msRequestFullscreen?: () => Promise<void>;
}

interface Document {
  webkitFullscreenElement?: Element | null;
  msFullscreenElement?: Element | null;
  webkitExitFullscreen?: () => Promise<void>;
  msExitFullscreen?: () => Promise<void>;
  startViewTransition?: (cb: () => void) => { finished: Promise<void> };
}

interface HTMLDialogElement {
  closedBy?: string;
}

interface HTMLTableElement {
  startViewTransition?: (cb: () => void) => { finished: Promise<void> };
}

interface Element {
  moveBefore?: (node: Node, child: Node | null) => void;
}

interface RequestInit {
  priority?: "high" | "low" | "auto";
}

interface ChartInstance {
  canvas: HTMLCanvasElement;
  destroy(): void;
  resize(): void;
  update(mode?: string): void;
}

declare class Chart {
  canvas: HTMLCanvasElement;
  destroy(): void;
  resize(): void;
  update(mode?: string): void;
  constructor(ctx: CanvasRenderingContext2D | HTMLCanvasElement, config: Record<string, unknown>);
}

declare interface ChartTheme {
  key: "dark" | "light";
  surface: string;
  outline: string;
  textPrimary: string;
  textSecondary: string;
  grid: string;
  tick: string;
  green: string;
  red: string;
  purple: string;
  fillPos: string;
  fillNeg: string;
  fillPurple: string;
  barPos: string;
  barNeg: string;
  barBlue: string;
  mutedLine: string;
  palette: string[];
}

declare interface AstrolabeSummary {
  total: number;
  total_pnl: number;
  wins: number;
  win_rate: number;
  open: number;
  profit_factor: number | null;
  expectancy?: number | null;
  max_drawdown: number;
  total_volume?: number;
  total_fees?: number;
}

declare interface TradeRecord {
  id: number | string;
  trade_id?: number | string;
  pair: string;
  open_date: string;
  close_date?: string | null;
  open_rate: number;
  close_rate?: number | null;
  current_rate?: number | null;
  amount: number;
  stake_amount?: number;
  fee_open?: number;
  fee_close?: number;
  close_profit?: number | null;
  close_profit_abs?: number | null;
  profit_abs?: number | null;
  profit_ratio?: number | null;
  profit_pct?: number | null;
  unrealized_profit?: number | null;
  stop_loss?: number | null;
  stop_loss_abs?: number | null;
  stop_loss_pct?: number | null;
  exit_reason?: string | null;
  is_short?: boolean | number;
}

declare interface DailyStat {
  day: string;
  trades: number;
  wins: number;
  losses: number;
  pnl: number;
  cum_pnl: number;
  volume: number;
  fees: number;
  win_rate: number;
}

declare interface EquityPoint {
  ts: string;
  cum: number;
  pnl: number;
  pair?: string;
}

declare interface PairStat {
  pair: string;
  trades: number;
  wins: number;
  win_rate: number;
  pnl: number;
  volume: number;
  avg_pct: number;
  best_pct: number;
  worst_pct: number;
}

declare interface OpenTradesPayload {
  live?: TradeRecord[];
  db?: TradeRecord[];
  error?: string | null;
}

declare interface SignalPairItem {
  pair: string;
  signal: "enter" | "wait_breakout" | "no_trend" | "error";
  trend_ok?: boolean;
  breakout_ok?: boolean;
  close?: number | null;
  ema20?: number | null;
  ema60?: number | null;
  hh20?: number | null;
  gap_pct?: number | null;
  dev_ema20_pct?: number | null;
  age_hours?: number | null;
  error?: string;
}

declare interface SignalSnapshot {
  timeframe?: string;
  rule?: string;
  updated?: string;
  trend_count?: number;
  signal_count?: number;
  pairs?: SignalPairItem[];
}

declare interface SignalHistoryRow {
  pair: string;
  ts: string;
  close: number;
  traded: boolean;
  trade_id?: number | string | null;
  pnl?: number | null;
  reason?: string;
}

declare interface SignalHistory {
  days: number;
  count: number;
  traded_count: number;
  engine_start?: string | null;
  updated?: string;
  rows: SignalHistoryRow[];
}

declare interface AlertItem {
  ts?: string;
  time?: string;
  level?: string;
  severity?: string;
  tag?: string;
  msg?: string;
  message?: string;
  text?: string;
  delivered?: boolean;
}

declare interface IntelItem {
  name: string;
  content?: string;
  meta?: {
    generated_at?: string;
    model?: string;
    novelty?: { new?: number };
    [key: string]: unknown;
  };
}

declare interface DecisionItem {
  ts?: string;
  status?: string;
  menu?: string;
  pair?: string;
  choice?: string;
  reason?: string;
  model?: string;
  confidence?: number | null;
  latency_ms?: number | null;
}

declare interface AgentSnapshot {
  content?: string;
}

declare interface AstrolabeStatus {
  error?: string;
  ping?: { status?: string };
  engine?: { error?: string; state?: string; strategy?: string; dry_run?: boolean; max_open_trades?: number };
  freeze?: Record<string, unknown> & {
    version?: string;
    strategy?: string;
    frozen_at?: string;
    startup_candle_count?: number;
    pairs?: string[];
    stake_amount?: number;
    max_open_trades?: number;
    dry_run_wallet?: number;
    stoploss?: number;
    fee?: number;
    strategy_sha256?: string;
    sha256?: string;
    config_sha256?: string;
  };
  balance?: Record<string, unknown> & {
    error?: string;
    currencies?: Array<{ currency?: string; balance?: number; free?: number; used?: number }>;
    starting_balance?: number;
    total?: number;
    free?: number;
    used?: number;
    profit_all_coin?: number;
    profit_closed_coin?: number;
  };
  risk?: Record<string, unknown>;
  p5?: Record<string, unknown>;
  p5_progress?: Record<string, unknown>;
  audit?: Record<string, unknown>;
  digest?: { status?: string; backup_jp_status?: string; [key: string]: unknown };
  host?: Record<string, unknown>;
  drift?: Record<string, unknown>;
  farm_gaps?: Record<string, unknown>;
  proposals?: Array<Record<string, unknown>>;
  signal_ledger?: Record<string, unknown>;
}

declare interface BundlePayload {
  error?: string;
  summary?: AstrolabeSummary;
  status?: AstrolabeStatus;
  daily?: DailyStat[];
  equity?: EquityPoint[];
  pairs?: PairStat[];
  history?: TradeRecord[];
  open?: OpenTradesPayload;
  alerts?: AlertItem[];
  agent?: AgentSnapshot | null;
  intel?: IntelItem[] | null;
  decisions?: DecisionItem[] | null;
  signal?: SignalSnapshot | null;
  signal_history?: SignalHistory | null;
}
