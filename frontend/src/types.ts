export type Tone = "neutral" | "good" | "warn" | "bad" | "info";

export interface User {
  id: number;
  email: string;
  created_at?: string;
}

export interface RiskConfig {
  risk_per_trade_pct: number;
  max_daily_loss_pct: number;
  max_drawdown_pct: number;
  max_open_positions: number;
  max_exposure_lots_per_currency: number;
  max_consecutive_losses: number;
  cooldown_minutes: number;
  stop_loss_atr_mult: number;
  take_profit_atr_mult: number;
  max_spread_pips: number;
  min_confidence: number;
  max_lots_per_trade: number;
  retrain_every_trades: number;
  retrain_cooldown_minutes: number;
  retrain_after_hours: number;
  [key: string]: number;
}

export interface UserSettings {
  pairs: string[];
  timeframe: string;
  strategy: string;
  model_algorithm: string;
  risk: RiskConfig;
  auto_status: "stopped" | "running" | "paused" | string;
  gateway: "simulated" | "metaapi" | "mt5_native" | string;
  symbol_prefix: string;
  symbol_suffix: string;
  live_armed: boolean;
  live_armed_at: string | null;
  notifications: Record<string, boolean>;
  [key: string]: any;
}

export interface Halt {
  type: string;
  reason: string;
  until: string | null;
  since?: string | null;
}

export interface AccountSnapshot {
  account: any | null;
  error: string | null;
  equity: number | null;
  balance: number | null;
  peak_equity: number | null;
  day_start_equity: number | null;
  daily_pnl: number | null;
  daily_pnl_pct: number | null;
  drawdown_pct: number | null;
  floating_pnl: number | null;
  halt: Halt | null;
  auto_status: string;
  gateway: string;
  live_armed: boolean;
  [key: string]: any;
}

export interface SymbolInfo {
  code: string;
  display: string;
  base: string;
  quote: string;
  kind: string;
  digits: number;
  pip: number;
  contract_size: number;
  spread_pips: number;
  commission_per_lot: number;
  min_lots: number;
  lot_step: number;
  data_ticker: string;
  note: string;
}

export interface TimeframeInfo {
  code: string;
  label: string;
  horizon_bars: number;
  seconds: number;
}

export interface Candle {
  t: number;
  o: number;
  h: number;
  l: number;
  c: number;
  v: number;
}

export interface Trade {
  id: string;
  gateway: string;
  broker_position_id?: string | null;
  symbol: string;
  side: "buy" | "sell" | string;
  lots: number;
  entry_price: number;
  exit_price?: number | null;
  stop_loss?: number | null;
  take_profit?: number | null;
  entry_time?: string | null;
  exit_time?: string | null;
  status: string;
  exit_reason?: string | null;
  costs?: number | null;
  gross_pnl?: number | null;
  pnl?: number | null;
  unrealized_pnl?: number | null;
  [key: string]: any;
}

export interface Option {
  code: string;
  label: string;
}

export interface SystemStatus {
  version: string;
  started_at: string;
  uptime_seconds: number;
  market: any;
  engine: { running: boolean; last_tick_at: string | null; last_error: string | null; adaptive_enabled?: boolean };
  hub: { clients: number };
  counts: { users: number; trades: number; models: number };
  config: Record<string, any>;
  options: {
    symbols: SymbolInfo[];
    timeframes: TimeframeInfo[];
    strategies: string[];
    algorithms: string[];
  };
  disclosures: string[];
}

export interface BacktestSymbolResult {
  symbol: string;
  timeframe?: string;
  strategy?: string;
  bars?: number;
  data_source?: string;
  data_start?: string;
  data_end?: string;
  initial_balance?: number;
  cost_model?: string;
  error?: string;
  summary?: any;
  benchmark?: { buy_hold_return_pct?: number | null; signals_generated?: number };
}

export interface BacktestResult {
  id?: number;
  strategy: string;
  timeframe: string;
  algorithm: string | null;
  initial_balance: number;
  test_frac: number;
  risk?: RiskConfig;
  portfolio: {
    net_pnl: number;
    return_pct: number | null;
    final_equity: number;
    trades: number;
    win_rate: number | null;
    profit_factor: number | null;
  };
  symbols: Record<string, BacktestSymbolResult>;
  errors?: Record<string, string>;
  notes?: string[];
  data_source?: string;
  created_at?: string;
  requested_symbols?: string[];
}
