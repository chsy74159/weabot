export type StrategyType =
  | 'tail_market_taker'
  | 'tail_limit_maker'
  | 'low_temp_no'
  | 'flash_dislocation';

export interface TimerSnapshot {
  key: string;
  status: 'IDLE' | 'TIMING' | 'TRIGGERED' | string;
  elapsed_seconds: number;
  target_seconds: number;
  duty_cycle: number;
  last_passed: boolean;
}

export interface CandidateEvaluation {
  strategy_id: string;
  strategy_name: string;
  strategy_type: StrategyType | string;
  city: string;
  event_id: string;
  market_id: string;
  token_id: string;
  bucket_label: string;
  outcome: 'YES' | 'NO' | string;
  settlement_state: string;
  best_bid: string | null;
  best_ask: string | null;
  spread: string | null;
  ask_depth_usdc: string;
  net_ev_per_usdc: string | null;
  peak_passed: boolean;
  peak_reasons: string[];
  timer: TimerSnapshot;
}

export interface PositionRecord {
  position_id: string;
  city: string;
  station_local_date: string;
  event_id: string;
  market_id: string;
  market_question: string;
  bucket_label: string;
  token_id: string;
  outcome: 'YES' | 'NO' | string;
  shares: string;
  avg_entry_price: string;
  cost_basis_usdc: string;
  realized_pnl_usdc: string;
  status: 'OPEN' | 'CLOSED' | 'REDEEMABLE' | 'SETTLED' | string;
  strategy_id: string;
  opened_ts: number;
  closed_ts: number | null;
  mark_price?: string;
  market_value_usdc?: string;
  unrealized_pnl_usdc?: string;
}

export interface OrderRecord {
  order_id: string;
  idempotency_key: string;
  clob_order_id: string | null;
  strategy_id: string;
  strategy_type: string;
  city: string;
  station_local_date: string;
  bucket_label: string;
  token_id: string;
  outcome: string;
  side: 'BUY' | 'SELL' | string;
  order_kind: string;
  limit_price: string;
  amount_usdc: string;
  reserved_usdc: string;
  shares_requested: string;
  shares_filled: string;
  avg_fill_price: string;
  fee_usdc: string;
  state: string;
  reason: string;
  error_msg: string;
  created_ts: number;
  updated_ts: number;
}

export interface FillRecord {
  fill_id: string;
  order_id: string;
  token_id: string;
  side: string;
  shares: string;
  price: string;
  usdc_amount: string;
  fee_usdc: string;
  ts: number;
  city: string;
  bucket_label: string;
  outcome: string;
  strategy_type: string;
}

export interface LogEntry {
  ts: number;
  level: string;
  logger: string;
  city: string;
  message: string;
}

export interface DashboardSnapshot {
  ts: number;
  signer_ready: boolean;
  wallet_address: string;
  bot_running: boolean;
  emergency_halted: boolean;
  emergency_reason: string;
  clob_ws_status: string;
  account: {
    cash_usdc: string;
    reserved_usdc: string;
    available_usdc: string;
    position_value_usdc: string;
    equity_usdc: string;
    realized_pnl_usdc: string;
    unrealized_pnl_usdc: string;
    pol_balance: string;
    live_balance_available: boolean;
  };
  summary: {
    total_events: number;
    tradable_events: number;
    observe_only_events: number;
    enabled_strategies: number;
  };
  candidates: CandidateEvaluation[];
  positions: PositionRecord[];
  open_orders: OrderRecord[];
  recent_fills: FillRecord[];
  logs: LogEntry[];
}

export interface StationTruthSummary {
  obs_count: number;
  latest_temp_int: number | null;
  latest_temp_c: string | null;
  precision_grade: string | null;
  max_lower_bound: number | null;
  max_upper_bound: number | null;
  min_lower_bound: number | null;
  min_upper_bound: number | null;
  is_fresh: boolean;
  report_age_seconds: number | null;
  raw_metar: string;
}

export interface MarketBucketView {
  market_id: string;
  question: string;
  label: string;
  kind: string;
  lo_int: number | null;
  hi_int: number | null;
  unit: 'C' | 'F';
  yes_token_id: string;
  no_token_id: string;
  tick_size: string;
  min_order_size: string;
  fees_enabled: boolean;
  settlement_state: string;
  yes_best_bid: string | null;
  yes_best_ask: string | null;
  no_best_bid: string | null;
  no_best_ask: string | null;
  spread: string | null;
  ask_depth_usdc: string;
  net_ev_per_usdc: string | null;
  closed: boolean;
}

export type TradabilityPolicy =
  | 'TRADABLE_NOAA_METAR'
  | 'TRADABLE_WUNDERGROUND'
  | 'TRADABLE_HKO'
  | 'TRADABLE_CITY'
  | 'OBSERVE_ONLY';

export interface MarketEventView {
  event_id: string;
  slug: string;
  title: string;
  category: 'highest' | 'lowest';
  city: string;
  name_cn: string;
  target_date: string;
  local_time: string;
  tradability: TradabilityPolicy;
  is_tradable: boolean;
  observe_only_reason: string;
  icao: string;
  source_type: string;
  resolution_source: string;
  partition_valid: boolean;
  partition_reason: string;
  truth: StationTruthSummary | null;
  markets: MarketBucketView[];
}

export interface HourlyForecastPointView {
  ts: number;
  local_hour: string;
  temp_c: string;
  precip_prob: string;
  weather_code: number;
  shortwave_radiation: string;
}

export interface StationView {
  city: string;
  name_cn: string;
  station_name: string;
  icao: string;
  source_type: string;
  tradable_policy: TradabilityPolicy;
  resolution_url: string;
  tz_name: string;
  local_time: string;
  lat: number;
  lon: number;
  elevation_m: number;
  unit: 'C' | 'F';
  schedule_type: string;
  hard_min_peak_minute: number;
  enabled: boolean;
  daily_cap_usdc: string;
  next_poll_in_seconds: number;
  last_error: string;
  truth: StationTruthSummary;
  peak_preview: {
    passed: boolean;
    reasons: string[];
    bias_c: string;
    severe_storm_blocked: boolean;
  } | null;
  ai_sentinel: {
    verdict: string;
    reason: string;
  } | null;
  hourly_forecast: HourlyForecastPointView[];
}

export interface StrategyConfig {
  id: string;
  name: string;
  strategy_type: StrategyType;
  enabled: boolean;
  market_category: 'highest' | 'lowest' | 'both';
  order_amount_usdc: string;
  min_price: string;
  max_price: string;
  max_spread: string;
  min_ask_depth_usdc: string;
  min_bid_depth_usdc: string;
  min_net_ev_per_usdc: string;
  sustain_seconds: number;
  duty_cycle_ratio: string;
  taker_order_type: 'IOC' | 'FOK';
  post_only: boolean;
  limit_timeout_seconds: number;
  min_bid2_support: string;
  min_bid2_depth_usdc: string;
  reprice_policy: 'CANCEL_ONLY' | 'REPRICE_BEST_BID';
  flash_window_seconds: number;
  flash_drop_threshold: string;
  flash_target_side: 'BUY_NO' | 'BUY_YES' | 'BOTH';
}

export interface CityOverride {
  enabled: boolean;
  daily_cap_usdc: string | null;
  hard_min_peak_minute: number | null;
  hard_min_trough_minute: number | null;
}

export interface RuntimeSettings {
  allow_multi_strategy_same_side: boolean;
  default_city_daily_cap_usdc: string;
  default_target_cap_usdc: string;
  scan_interval_seconds: number;
  catalog_sync_seconds: number;
  forecast_sync_seconds: number;
  guardian_enabled: boolean;
  stop_loss_temp_buffer_c: string;
  stop_loss_higher_bid_trigger: string;
  stop_loss_price_ratio: string;
  reflow_enabled: boolean;
  reflow_min_bid: string;
  proxy_enabled: boolean | null;
  proxy_url: string | null;
  proxy_polymarket: boolean | null;
  proxy_weather: boolean | null;
  proxy_ai: boolean | null;
  city_overrides: Record<string, CityOverride>;
}

export interface ProxySettings {
  enabled: boolean;
  url: string;
  polymarket: boolean;
  weather: boolean;
  ai: boolean;
  source: 'runtime' | 'env';
}

export interface EnvDiagnostics {
  host: string;
  port: number;
  auth_enabled: boolean;
  allow_insecure_remote: boolean;
  has_private_key: boolean;
  masked_funder_address: string;
  signature_type: number;
  has_preconfigured_clob_creds: boolean;
  rpc_count: number;
  proxy_enabled: boolean;
  proxy_polymarket: boolean;
  proxy_weather: boolean;
  proxy_ai: boolean;
  ai_sentinel_enabled: boolean;
  ai_model: string;
  has_ai_api_key: boolean;
}

export interface SettingsResponse {
  runtime: RuntimeSettings;
  env: EnvDiagnostics;
  proxy: ProxySettings;
}
