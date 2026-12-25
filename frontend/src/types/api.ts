import type { ProviderTelemetry } from "../components/TelemetryMonitoringPanel";

export type TradingMode = "paper" | "live";

export interface BrokerOrderSummary {
  order_id: string;
  symbol: string;
  side: string;
  order_type: string;
  status: string;
  quantity: string | number | null;
  price: string | number | null;
  currency: string;
  ordered_at: string | null;
  filled_quantity: string | number | null;
  average_filled_price: string | number | null;
  filled_amount: string | number | null;
}

export interface UnresolvedLiveOrder {
  journal_id: number;
  order_id: string;
  client_order_id?: string;
  idempotency_key: string;
  symbol: string;
  name: string;
  side: string;
  order_type: string;
  quantity: number;
  price: number;
  filled_quantity: number;
  filled_price: number;
  status: string;
  diagnosis: string;
  can_auto_reconcile: boolean;
  blocks_new_buy: boolean;
  operator_action: string;
  created_at: string | null;
  updated_at: string | null;
}

export interface UnresolvedLiveOrdersResponse {
  allow_live_trading: boolean;
  count: number;
  orders: UnresolvedLiveOrder[];
}

export interface LinkBrokerOrderRequest {
  broker_order_id: string;
  operator_note: string;
  dry_run?: boolean;
  confirm_price_mismatch?: boolean;
}

export interface LinkBrokerOrderResponse {
  dry_run: boolean;
  linked: boolean;
  journal_id: number;
  previous_order_id: string;
  client_order_id?: string;
  broker_order_id: string;
  matched?: boolean;
  price_mismatch?: boolean;
  time_diff_seconds?: number | null;
  requires_price_mismatch_confirmation?: boolean;
  reconciled_count?: number;
  status?: string;
  filled_quantity?: number;
  filled_price?: number;
  blocks_new_buy?: boolean;
  diagnosis?: string;
  broker_order: BrokerOrderSummary;
}

export interface IntegrationStatus {
  configured: boolean;
  ok: boolean;
  status?: string;
  keyword_only_check?: boolean;
  verification_note?: string;
  follow_up_action?: string;
  last_error: string | null;
  last_error_at: string | null;
  last_ok_at?: string | null;
  online?: boolean;
  model?: string;
}

export interface IntegrationHealth {
  opendart: IntegrationStatus;
  telegram: IntegrationStatus;
}

export interface ConnectionHealth {
  mode: string;
  connected: boolean;
  source?: string;
  last_error?: string | null;
  last_check?: string | null;
  latency_ms?: number | null;
}

export interface MarketSessionInfo {
  market?: string;
  is_regular_open?: boolean;
  is_holiday?: boolean;
  reason?: string;
  session_label?: string;
  status_text?: string;
  session_kst_desc?: string;
  next_open?: string | null;
  source?: string;
}

export interface UniverseMeta {
  scanned_at?: string | null;
  total_candidates?: number;
  selected_count?: number;
  excluded_count?: number;
  markets?: string[];
  source?: string;
  KR?: {
    limitation_reason?: string;
    total_scanned?: number;
    [key: string]: unknown;
  };
  [key: string]: unknown;
}

export interface SafetyStatus {
  new_buy_allowed: boolean;
  circuit_breaker_triggered: boolean;
  daily_pnl_pct: number;
  daily_loss_limit_pct: number;
  open_positions: number;
  max_positions: number;
  block_reasons: string[];
  pause_reason?: string;
  reasons?: string[];
  pending_orders?: number;
}

export interface BalanceInfo {
  mode?: string;
  connected?: boolean;
  cash_krw: number;
  stock_eval_krw: number;
  total_equity_krw: number;
  daily_start_equity_krw?: number;
  daily_pnl_krw: number;
  daily_pnl_pct: number;
  realized_pnl_krw: number;
  win_count?: number;
  loss_count?: number;
}

export interface IndexQuoteInfo {
  price?: number;
  change_pct: number;
}

export interface MarketRegimeInfo {
  regime?: string;
  label?: string;
  summary?: string;
  recommended_cash_pct?: number;
  risk_level?: string;
  updated_at?: string | null;
  kospi?: IndexQuoteInfo;
  kosdaq?: IndexQuoteInfo;
}

export interface MacroBriefingInfo {
  summary?: string;
  provider?: string;
  updated_at?: string | null;
  usd_krw?: number;
  usd_krw_change_pct: number;
}

export interface PositionItem {
  id: number;
  market: string;
  currency: string;
  security_type: string;
  symbol: string;
  name: string;
  quantity: number;
  avg_price: number;
  current_price: number;
  peak_price: number;
  pnl_krw: number;
  pnl_pct: number;
  holding_days: number;
  max_holding_days: number;
  stop_loss_pct: number;
  breakeven_active?: boolean;
  breakeven_trigger_pct?: number;
  breakeven_floor_pct?: number;
  trailing_active: boolean;
  trailing_trigger_pct: number;
  trailing_drop_pct: number;
  peak_drawdown_pct: number;
  last_stop_check_at: string | null;
  entry_reason: string;
  exit_conditions: string;
}

export interface CandidateItem {
  id: number;
  market: string;
  currency: string;
  security_type: string;
  symbol: string;
  name: string;
  scan_source: string;
  price: number;
  change_pct: number;
  alpha_score: number;
  final_decision: string;
  selection_status: string;
  score_breakdown: {
    trend?: number;
    liquidity?: number;
    volatility?: number;
    overheat_penalty?: number;
    [key: string]: number | string | undefined;
  };
  data_source: string;
  data_timestamp: string;
  gemini_explanation: {
    status?: string;
    selection_reason?: string;
    risk_factors?: string;
    missing_info?: string;
    [key: string]: string | undefined;
  };
  confidence: number;
  funnel_stage: string;
  block_reason: string;
  reasoning: string;
  ai_provider: string;
  created_at: string;
}

export interface OrderItem {
  id: number;
  market: string;
  currency: string;
  order_id: string;
  symbol: string;
  name: string;
  side: string;
  order_type: string;
  quantity: number;
  filled_quantity: number;
  filled_price: number;
  fee_krw: number;
  tax_krw: number;
  slippage_bps: number;
  execution_assumption: string;
  realized_pnl_krw: number;
  status: string;
  reason: string;
  ai_provider: string;
  eligible_after?: string | null;
  created_at: string;
}

export interface PendingOrderPolicy {
  summary: string;
  buy_cancel_conditions: string[];
  buy_hold_conditions: string[];
  sell_hold_conditions: string[];
  sell_cancel_conditions: string[];
  partial_fill_note: string;
}

export interface SystemLogItem {
  id: number;
  level: string;
  module: string;
  message: string;
  details: string;
  created_at: string;
}

export interface EquityCurvePoint {
  date: string;
  total_equity_krw: number;
  daily_start_equity_krw: number;
  daily_pnl_krw: number;
  daily_pnl_pct: number;
  realized_pnl_krw: number;
  win_count: number;
  loss_count: number;
  config_changed: string | null;
}

export interface TelemetryProviderSummary {
  daily_limit?: number;
  daily_token_limit?: number;
  primary_model?: string;
  configured?: boolean;
  online?: boolean;
  endpoint?: string;
  timeout_s?: number;
  today?: {
    calls?: number;
    success?: number;
    errors?: number;
    fallbacks?: number;
    rate_429?: number;
    tokens?: number;
    avg_latency_ms?: number;
    max_latency_ms?: number;
    last_error?: string | null;
  };
  all_time?: {
    calls?: number;
    errors?: number;
    fallbacks?: number;
    tokens?: number;
    avg_latency_ms?: number;
  };
  recent_event?: {
    operation: string;
    model: string;
    success: boolean;
    latency_ms: number;
    error_message: string | null;
    time_kst: string;
  } | null;
  [key: string]: unknown;
}

export interface DashboardOverview {
  timestamp: string;
  active_mode: TradingMode;
  configured_mode: TradingMode;
  live_trading_blocked: boolean;
  paper_disclaimer: string;
  connection_health: ConnectionHealth;
  integration_health?: IntegrationHealth;
  pending_order_policy?: PendingOrderPolicy;
  market_sessions: Record<string, MarketSessionInfo>;
  universe_meta: UniverseMeta | null;
  cost_assumptions: Record<string, unknown>;
  safety: SafetyStatus;
  balance: BalanceInfo;
  market_regime: MarketRegimeInfo | null;
  macro_briefing: MacroBriefingInfo | null;
  positions: PositionItem[];
  candidates: CandidateItem[];
  orders: OrderItem[];
  telemetry: Record<string, ProviderTelemetry>;
  telemetry_meta: {
    reference_date?: string;
    [key: string]: unknown;
  };
  logs: SystemLogItem[];
  equity_curve: EquityCurvePoint[];
}

export interface RiskConfig {
  daily_loss_limit_pct: number;
  stop_loss_pct: number;
  breakeven_trigger_pct?: number;
  breakeven_floor_pct?: number;
  trailing_trigger_pct: number;
  trailing_drop_pct: number;
  max_positions: number;
  max_position_pct: number;
  max_holding_days: number;
  exit_on_below_ma20: boolean;
  min_cash_reserve_pct: number;
  stale_quote_seconds: number;
}

export interface RuntimeConfig {
  trading_mode: TradingMode;
  new_buy_enabled: boolean;
  pause_reason: string;
  paper_capital: {
    initial_capital_krw: number;
  };
  risk: RiskConfig;
  costs: {
    assumption_note: string;
    kr_fee_rate: number;
    kr_sell_tax_rate: number;
    kr_slippage_bps: number;
  };
  universe: {
    markets: string[];
    scan_top_volume_count: number;
    scan_top_surge_count: number;
    include_etf: boolean;
    exclude_managed: boolean;
    min_history_days: number;
    min_trading_value_krw: number;
    max_atr_pct: number;
    overheat_rsi: number;
    overheat_disparity_pct: number;
    min_alpha_score?: number;
    block_overheated?: boolean;
    max_intraday_gap_pct?: number;
    excluded_symbols: string[];
  };
  ai: {
    explanation_only: boolean;
    primary_screener: string;
    primary_decision: string;
    enable_fallback: boolean;
    min_buy_confidence: number;
    min_call_interval_sec: number;
    max_calls_per_cycle: number;
  };
}

export interface SettingPreset {
  id: number;
  name: string;
  description: string;
  config: RuntimeConfig;
}

export interface SettingHistoryItem {
  id: number;
  setting_key: string;
  preset_name: string | null;
  new_value: RuntimeConfig;
  changed_at: string;
}

export interface FunnelStageItem {
  stage: string;
  label: string;
  count: number;
}

export interface FunnelBlockerItem {
  reason: string;
  count: number;
  pct: number;
  config_hint: string;
}

export interface ExitReasonKpi {
  reason: string;
  count: number;
  wins: number;
  win_rate_pct: number;
  total_pnl_krw: number;
  avg_pnl_krw: number;
}

export interface TimeBucketKpi {
  bucket: string;
  count: number;
  win_rate_pct: number;
  total_pnl_krw: number;
}

export interface FunnelResponse {
  days: number;
  funnel: FunnelStageItem[];
  stage_counts?: Record<string, number>;
  kpi: {
    total_closed_trades: number;
    win_rate_pct: number;
    wins: number;
    losses: number;
    profit_factor: number;
    total_fee_krw: number;
    total_tax_krw: number;
    total_realized_pnl_krw: number;
    net_pnl_krw: number;
  };
  blockers: FunnelBlockerItem[];
  exit_reasons: ExitReasonKpi[];
  time_buckets: TimeBucketKpi[];
}

export interface BacktestSeriesResult {
  return_pct: number;
  mdd_pct: number;
  win_rate: number;
  equity_curve: Array<{ date: string; equity: number }>;
  [key: string]: unknown;
}

export interface SplitBacktestPeriod {
  start_date: string;
  end_date: string;
  return_pct: number;
  max_drawdown_pct: number;
  trades: number;
  win_rate_pct: number;
  total_cost_paid: number;
}

export interface BacktestCompareResponse {
  symbol: string;
  days: number;
  current: BacktestSeriesResult;
  candidate: BacktestSeriesResult;
  split_backtest?: {
    market?: string;
    symbol: string;
    execution_rule: string;
    verifiable: boolean;
    insufficient_data_reason?: string;
    train_period: SplitBacktestPeriod;
    validation_period: SplitBacktestPeriod;
    limitations?: string[];
  };
  [key: string]: unknown;
}

export interface ReportItem {
  id: number;
  report_type: string;
  symbol: string | null;
  stock_name: string | null;
  title: string;
  content_md: string;
  model_used: string;
  created_at: string;
}
