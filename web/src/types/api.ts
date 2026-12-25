export type StrategyType =
  | 'tail_market_taker'
  | 'tail_limit_maker'
  | 'low_temp_no'
  | 'flash_dislocation'
  | 'high_temp_reversal';

export type ReversalTargetMode = 'buy_consensus_no' | 'buy_next_yes';

export type PeakCheckMode = 'time_or_weather' | 'time_and_weather' | 'weather_only' | 'time_only';
export type WeatherRiskAction = 'prohibit' | 'limit_amount';
export type ReflowTriggerMode = 'both' | 'interval' | 'low_balance';
export type RepricePolicy = 'cancel_and_cooldown' | 'cancel_and_reprice' | 'keep_until_expiry';

export interface StrategyConfig {
  id?: string;
  name: string;
  strategy_type: StrategyType;
  enabled: boolean;
  market_category: 'highest' | 'lowest' | 'both';
  order_size_mode: 'usdc' | 'shares';
  order_amount_usdc: string;
  order_shares: string;
  min_price: string;
  max_price: string;
  min_spread: string;
  max_spread: string;
  min_ask_depth_usdc: string;
  min_bid_depth_usdc: string;
  min_bid_price_enabled: boolean;
  min_bid_price: string;
  min_net_ev_per_usdc: string;
  sustain_seconds: number;
  duty_cycle_ratio: string;
  taker_order_type: 'IOC' | 'FOK';
  bid_solidity_enabled: boolean;
  max_bid_gap: string;
  min_bid2_entry_price: string;
  min_bid_total_depth_usdc: string;
  min_bids_count: number;
  weather_risk_enabled: boolean;
  disabled_cities: string[];
  max_limit_price: string;
  tick_step_mode: 'auto' | '0.001' | '0.01';
  post_only: boolean;
  strict_maker: boolean;
  limit_timeout_seconds: number;
  cancel_on_invalidation: boolean;
  min_bid2_price_enabled: boolean;
  min_bid2_price: string;
  min_bid2_support: string;
  min_bid2_depth_usdc: string;
  reprice_policy: RepricePolicy;
  no_max_price: string;
  require_fresh_metar?: boolean;
  require_peak_passed?: boolean;
  fast_trigger_price: string;
  fast_max_price_release: string;
  fast_timeout_release_seconds: number;
  flash_window_seconds: number;
  flash_drop_threshold: string;
  flash_target_side: 'BUY_NO' | 'BUY_YES' | 'BOTH';
  fast_no_max_price: string;
  fast_yes_min_price: string;
  fast_yes_max_price: string;
  rebound_confirm_seconds: number;
  rebound_min_rise?: string;
  rebound_watch_timeout_seconds?: number;
  rebound_max_spread?: string;
  rebound_min_bid_depth_usdc?: string;
  rebound_rival_max_bid?: string;
  rebound_require_fresh_metar?: boolean;
  rebound_upper_temp_buffer_c?: string;
  rebound_allow_post_peak_in_bucket?: boolean;
  safety_weather_check: boolean;
  safety_peak_time_check: boolean;
  safety_temp_gap: string;
  observe_only?: boolean;
  reversal_target_mode?: ReversalTargetMode;
  reversal_min_score?: number;
  reversal_consensus_min_bid?: string;
  reversal_consensus_max_bid?: string;
  reversal_min_entry_price?: string;
  reversal_max_entry_price?: string;
  reversal_hard_max_gap_c?: string;
  reversal_peak_buffer_hours?: string;
  reversal_auto_exit_enabled?: boolean;
  reversal_take_profit_multiple?: string;
  reversal_time_stop_hours?: string;
}

export interface TimerView {
  key?: string;
  status: string;
  elapsed_seconds: number;
  target_seconds: number;
  duty_cycle?: number;
  last_passed?: boolean;
  started_at?: number | null;
  remaining_seconds?: number;
  cooldown_until?: number | null;
}

export interface CandidateView {
  strategy_id: string;
  strategy_name: string;
  strategy_type: string;
  city: string;
  event_id: string;
  market_id: string;
  token_id: string;
  bucket_label: string;
  outcome: string;
  settlement_state: string;
  best_bid: string | null;
  best_ask: string | null;
  spread: string | null;
  ask_depth_usdc: string;
  net_ev_per_usdc: string | null;
  peak_passed: boolean;
  peak_reasons: string[];
  conditions?: Record<string, boolean>;
  timer: TimerView;
}

export interface PositionRecord {
  position_id: string;
  city: string;
  station_local_date: string;
  event_id: string;
  market_id: string;
  bucket_label: string;
  token_id: string;
  outcome: 'YES' | 'NO';
  shares: string;
  avg_entry_price: string;
  cost_basis_usdc: string;
  realized_pnl_usdc: string;
  mark_price?: string;
  market_value_usdc?: string;
  unrealized_pnl_usdc?: string;
  status: string;
  strategy_id: string;
  strategy_name?: string;
  opened_ts: number;
}

export interface OrderRecord {
  order_id: string;
  clob_order_id: string | null;
  strategy_id: string;
  strategy_name?: string;
  strategy_type: string;
  city: string;
  station_local_date: string;
  bucket_label: string;
  outcome: 'YES' | 'NO';
  side: 'BUY' | 'SELL';
  order_kind: string;
  limit_price: string;
  amount_usdc: string;
  shares_requested: string;
  shares_filled: string;
  avg_fill_price: string;
  fee_usdc: string;
  reserved_usdc: string;
  local_deadline_ts?: number;
  state: string;
  reason: string;
  error_msg: string;
  created_ts: number;
}

export interface FillRecord {
  fill_id: string;
  order_id: string;
  token_id: string;
  side: 'BUY' | 'SELL';
  outcome?: 'YES' | 'NO';
  shares: string;
  price: string;
  usdc_amount?: string;
  fee_usdc: string;
  ts: number;
  filled_ts?: number;
  city?: string;
  bucket_label?: string;
  strategy_id?: string;
  strategy_name?: string;
  strategy_type?: string;
  station_local_date?: string;
}

export interface LogEntry {
  ts: number;
  level: string;
  logger: string;
  message: string;
  city: string;
}

export interface ReflowStatus {
  enabled: boolean;
  target_price: string;
  trigger_mode: ReflowTriggerMode;
  interval_hours: number;
  low_balance_threshold: string;
  cooldown_seconds: number;
  cooldown_remaining_seconds: number;
  order_type: 'IOC' | 'FOK';
  today_count: number;
  today_amount_usdc: string;
  today_pnl_usdc: string;
  last_run_summary: string;
}

export interface FastReactionTargetView {
  event_id: string;
  city: string;
  target_date: string;
  bucket_label: string;
  yes_token_id: string;
  active_index: number;
  ladder_size: number;
  status: string;
  status_reason: string;
  yes_price: string;
  no_price: string;
  window_max_price: string;
  last_drop: string;
  rebound_stage?: string;
  rebound_trough?: string;
}

export interface FastReactionTemplate {
  key: string;
  name: string;
  description: string;
  config: Partial<StrategyConfig>;
}

export interface FastReactionStatus {
  enabled: boolean;
  ws_status: string;
  ws_tick_count: number;
  last_tick_ts: number;
  monitoring_count: number;
  subscribed_tokens: number;
  active_strategies: number;
  targets: FastReactionTargetView[];
  templates: FastReactionTemplate[];
}

export interface MarketBucketView {
  market_id: string;
  question: string;
  label: string;
  kind: string;
  lo_int: number | null;
  hi_int: number | null;
  unit: string;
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
  bid_depth_usdc?: string;
  net_ev_per_usdc: string | null;
  closed: boolean;
  conditions?: Record<string, boolean> | null;
  timer?: TimerView | null;
}

export interface MarketEventView {
  event_id: string;
  slug: string;
  title: string;
  category: 'highest' | 'lowest';
  city: string;
  name_cn: string;
  city_enabled?: boolean;
  target_date: string;
  local_time: string;
  tradability: string;
  is_tradable: boolean;
  observe_only_reason: string;
  icao: string;
  source_type: string;
  resolution_source: string;
  partition_valid: boolean;
  partition_reason: string;
  peak_passed?: boolean;
  peak_reason?: string;
  weather_summary?: {
    current_temp_c: string | null;
    today_max_c: string | null;
    today_min_c: string | null;
    max_temp_hour: number | null;
    min_temp_hour: number | null;
    today_max_precip_prob: string;
    today_total_precip_mm: string;
    weather_risk_level: string;
    is_severe_storm: boolean;
  } | null;
  weather_gate?: {
    can_trade: boolean;
    should_limit: boolean;
    max_amount_usdc: string | null;
    scenario: string;
    reason: string;
    ai_exempted: boolean;
    ai_confirmed_meltdown: boolean;
  } | null;
  ai_sentinel?: {
    verdict: string;
    decision?: string;
    reason: string;
  } | null;
  truth: {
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
  } | null;
  markets: MarketBucketView[];
}

export interface AllowanceHealthView {
  query_success: boolean;
  healthy: boolean;
  wallet_address: string;
  exchange_v3: string;
  position_manager_v2: string;
  pusd_allowance_v3_is_max: boolean;
  pusd_allowance_v3_display: string;
  v2_position_approved_v3: boolean;
  pusd_allowance_ctf_is_max: boolean;
  pusd_allowance_negrisk_is_max: boolean;
  issues: string[];
  checked_ts?: number;
}

export interface DashboardSnapshot {
  ts: number;
  signer_ready: boolean;
  wallet_address: string;
  bot_running: boolean;
  emergency_halted: boolean;
  emergency_reason: string;
  clob_ws_status: string;
  clob_ws_subscribed_tokens?: number;
  clob_ws_messages?: number;
  clob_ws_seq_gaps?: number;
  clob_ws_epoch_changes?: number;
  allowance_health?: AllowanceHealthView | null;
  nex_maintenance_active?: boolean;
  nex_maintenance_reason?: string;
  account: {
    cash_usdc: string;
    pusd_usdc?: string | null;
    available_pusd_usdc?: string | null;
    usdc_e_usdc?: string | null;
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
    total_options?: number;
    tradable_events: number;
    observe_only_events: number;
    enabled_strategies: number;
    today_spend_usdc?: string;
    today_trades?: number;
    open_orders_count?: number;
    open_orders_amount_usdc?: string;
    weather_pass_events?: number;
    weather_restricted_events?: number;
  };
  reflow?: ReflowStatus;
  fast_reaction?: FastReactionStatus;
  markets?: MarketEventView[];
  candidates: CandidateView[];
  positions: PositionRecord[];
  open_orders: OrderRecord[];
  recent_orders?: OrderRecord[];
  recent_fills: FillRecord[];
  logs: LogEntry[];
}

export interface StationView {
  city: string;
  name_cn: string;
  station_name: string;
  icao: string;
  source_type: string;
  tradable_policy: string;
  resolution_url: string;
  tz_name: string;
  local_time: string;
  lat: number;
  lon: number;
  elevation_m: number;
  unit: 'C' | 'F';
  schedule_type: string;
  is_active_market?: boolean;
  hard_min_peak_minute: number;
  peak_hour?: number;
  trough_hour?: number;
  peak_hour_override?: number | null;
  trough_hour_override?: number | null;
  is_coastal?: boolean;
  is_coastal_default?: boolean;
  is_coastal_override?: boolean | null;
  has_onshore_sectors?: boolean;
  default_foehn_sectors?: number[][];
  foehn_sector_start_deg?: number | null;
  foehn_sector_end_deg?: number | null;
  enabled: boolean;
  daily_cap_usdc: string;
  daily_cap_override_usdc?: string | null;
  default_daily_cap_usdc?: string;
  next_poll_in_seconds: number;
  last_error: string;
  weather_summary?: {
    current_temp_c: string | null;
    today_max_c: string | null;
    today_min_c: string | null;
    max_temp_hour: number | null;
    min_temp_hour: number | null;
    sunset_hour: number;
    today_max_precip_prob: string;
    today_total_precip_mm: string;
    weather_risk_level: string;
    peak_passed: boolean;
    peak_reason: string;
    bias_c: string | null;
    bias_level: string;
  };
  truth: {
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
  };
  peak_preview: {
    passed: boolean;
    reasons: string[];
    bias_c: string;
    severe_storm_blocked: boolean;
  } | null;
  ai_sentinel: {
    verdict: string;
    decision?: string;
    confidence?: number;
    risk_type?: string;
    reason: string;
  } | null;
  hourly_forecast: Array<{
    ts: number;
    local_hour: string;
    temp_c: string;
    precip_prob: string;
    precip_mm?: string;
    weather_code: number;
    shortwave_radiation: string;
    wind_direction_deg?: number | null;
    dewpoint_c?: string | null;
    relative_humidity_pct?: string | null;
    cloud_cover_pct?: string | null;
  }>;
}

export interface CityOverrideConfig {
  enabled: boolean;
  daily_cap_usdc: string | null;
  hard_min_peak_minute: number | null;
  hard_min_trough_minute: number | null;
  peak_hour?: number | null;
  trough_hour?: number | null;
  foehn_sector_start_deg?: number | null;
  foehn_sector_end_deg?: number | null;
  is_coastal_override?: boolean | null;
}

export interface RuntimeSettingsData {
  allow_multi_strategy_same_side: boolean;
  default_city_daily_cap_usdc: string;
  default_target_cap_usdc: string;
  low_default_target_cap_usdc: string;
  max_slippage: string;
  scan_interval_seconds: number;
  catalog_sync_seconds: number;
  forecast_sync_seconds: number;
  peak_default_hour: number;
  peak_check_mode: PeakCheckMode;
  peak_tolerance_deg: string;
  weather_risk_enabled: boolean;
  weather_risk_action: WeatherRiskAction;
  weather_risk_max_amount: string;
  weather_risk_trigger_rain: boolean;
  weather_risk_trigger_unstable: boolean;
  weather_risk_prob_threshold: number;
  weather_risk_restrict_no: boolean;
  weather_timing_risk_enabled: boolean;
  weather_timing_delay_minutes: number;
  weather_timing_buffer_minutes: number;
  trough_default_hour: number;
  trough_check_mode: PeakCheckMode;
  trough_tolerance_deg: string;
  low_temp_cold_front_guard: boolean;
  low_temp_cold_front_margin_deg: string;
  low_weather_risk_enabled: boolean;
  low_weather_risk_action: WeatherRiskAction;
  low_weather_risk_max_amount: string;
  low_weather_risk_trigger_rain: boolean;
  low_weather_risk_trigger_unstable: boolean;
  low_weather_risk_prob_threshold: number;
  low_weather_risk_restrict_no: boolean;
  low_weather_timing_risk_enabled: boolean;
  low_weather_timing_sunset_delay_minutes: number;
  fast_reaction_enabled: boolean;
  reflow_enabled: boolean;
  reflow_target_price: string;
  reflow_min_bid: string;
  reflow_trigger_mode: ReflowTriggerMode;
  reflow_interval_hours: number;
  reflow_low_balance_threshold: string;
  reflow_cooldown_seconds: number;
  reflow_order_type: 'IOC' | 'FOK';
  metar_hard_gate_enabled: boolean;
  metar_breach_guard_enabled: boolean;
  sustain_timer_mode: 'debounce_8s' | 'duty_cycle';
  guardian_enabled: boolean;
  stop_loss_temp_buffer_c: string;
  stop_loss_higher_bid_trigger: string;
  stop_loss_price_ratio: string;
  nex_maintenance_guard_enabled?: boolean;
  nex_maintenance_utc_hour?: number;
  nex_maintenance_utc_minute?: number;
  nex_maintenance_pre_cancel_minutes?: number;
  nex_maintenance_duration_minutes?: number;
  proxy_enabled: boolean | null;
  proxy_url: string | null;
  proxy_polymarket: boolean | null;
  proxy_weather: boolean | null;
  proxy_ai: boolean | null;
  ai_weather_eval_enabled: boolean | null;
  ai_base_url: string | null;
  ai_model: string | null;
  ai_timeout_seconds: number | null;
  has_runtime_ai_api_key?: boolean;
  ai_api_key_masked?: string;
  city_overrides: Record<string, CityOverrideConfig>;
}

export interface SettingsResponse {
  runtime: RuntimeSettingsData;
  env: {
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
  };
  proxy: {
    enabled: boolean;
    url: string;
    polymarket: boolean;
    weather: boolean;
    ai: boolean;
    source: 'runtime' | 'env';
  };
  ai: {
    enabled: boolean;
    base_url: string;
    model: string;
    timeout_seconds: number;
    has_api_key: boolean;
    presets: Record<string, { label: string; base_url: string; model: string }>;
  };
}

export interface GitChangelogItem {
  hash: string;
  author: string;
  message: string;
  date: string;
}

export interface SystemVersionInfo {
  success: boolean;
  is_git: boolean;
  error?: string;
  app_version: string;
  branch: string;
  current_commit: string;
  current_commit_full: string;
  commit_author: string;
  commit_message: string;
  commit_date: string;
  remote_url: string;
  has_local_changes: boolean;
  tracked_changes: string[];
  untracked_files: string[];
  is_updating: boolean;
  pid: number;
  restart_mode: string;
}

export interface SystemCheckUpdateResponse extends SystemVersionInfo {
  remote_commit?: string;
  has_update?: boolean;
  commits_behind?: number;
  changelog?: GitChangelogItem[];
  version_info?: SystemVersionInfo;
}

export interface SystemUpdateRequest {
  restart?: boolean;
  install_deps?: boolean;
  build_frontend?: boolean;
  force?: boolean;
  stash_local?: boolean;
}

export interface SystemUpdateResponse {
  success: boolean;
  updated?: boolean;
  restarted?: boolean;
  previous_commit?: string;
  new_commit?: string;
  logs?: string[];
  conflicts?: string[];
  error?: string;
  message?: string;
}

export interface SystemRestartResponse {
  success: boolean;
  restarted: boolean;
  message: string;
}
