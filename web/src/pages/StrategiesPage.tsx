import React, { useEffect, useState } from 'react';
import { Copy, Flame, Plus, Save, Snowflake, Trash2 } from 'lucide-react';
import type {
  RepricePolicy,
  ReversalTargetMode,
  RuntimeSettingsData,
  StrategyConfig,
  StrategyType,
} from '../types/api';
import { api } from '../lib/apiClient';
import { ConfirmModal } from '../components/ConfirmModal';
import { HighTempRiskPanel } from '../components/strategies/HighTempRiskPanel';
import { LowTempRiskPanel } from '../components/strategies/LowTempRiskPanel';
import { AdvancedRiskPanel } from '../components/strategies/AdvancedRiskPanel';

interface StrategiesPageProps {
  onToast: (msg: string, isError?: boolean) => void;
}

const makeBlankStrategy = (
  category: 'highest' | 'lowest',
  type: StrategyType = 'tail_market_taker',
): StrategyConfig => ({
  name:
    type === 'tail_market_taker'
      ? `${category === 'highest' ? '高温' : '低温'}尾盘市价吃单`
      : type === 'tail_limit_maker'
      ? `${category === 'highest' ? '高温' : '低温'}尾盘限价挂单`
      : type === 'high_temp_reversal'
      ? '高温高价反转猎杀 (A型向上突破)'
      : `${category === 'highest' ? '高温' : '低温'}排除档买 NO`,
  strategy_type: type,
  enabled: true,
  market_category: type === 'high_temp_reversal' ? 'highest' : category,
  order_size_mode: 'usdc',
  order_amount_usdc: type === 'high_temp_reversal' ? '2' : '5',
  order_shares: '10',
  min_price:
    type === 'low_temp_no'
      ? '0.001'
      : type === 'high_temp_reversal'
      ? '0.02'
      : type === 'tail_limit_maker'
      ? '0.95'
      : '0.97',
  max_price:
    type === 'low_temp_no'
      ? '0.10'
      : type === 'high_temp_reversal'
      ? '0.22'
      : type === 'tail_limit_maker'
      ? '0.985'
      : '0.99',
  min_spread: type === 'tail_limit_maker' ? '0.001' : '0.0',
  max_spread: type === 'high_temp_reversal' ? '0.04' : '0.02',
  min_ask_depth_usdc: '5',
  min_bid_depth_usdc: type === 'high_temp_reversal' ? '2' : '5',
  min_bid_price_enabled: false,
  min_bid_price: type === 'low_temp_no' ? '0.001' : '0.95',
  min_net_ev_per_usdc: type === 'high_temp_reversal' ? '0.15' : '0',
  sustain_seconds:
    type === 'tail_limit_maker'
      ? 10
      : type === 'high_temp_reversal'
      ? 30
      : type === 'low_temp_no'
      ? 60
      : 300,
  duty_cycle_ratio: '0.95',
  taker_order_type: 'IOC',
  bid_solidity_enabled: false,
  max_bid_gap: '0.03',
  min_bid2_entry_price: '0.92',
  min_bid_total_depth_usdc: '10',
  min_bids_count: 2,
  weather_risk_enabled: true,
  disabled_cities: [],
  max_limit_price: '0.985',
  tick_step_mode: 'auto',
  post_only: true,
  strict_maker: true,
  limit_timeout_seconds: 60,
  cancel_on_invalidation: true,
  min_bid2_price_enabled: true,
  min_bid2_price: '0.85',
  min_bid2_support: '0.85',
  min_bid2_depth_usdc: '0',
  reprice_policy: 'cancel_and_cooldown',
  no_max_price: '0.99',
  require_fresh_metar: true,
  require_peak_passed: true,
  fast_trigger_price: '0.80',
  fast_max_price_release: '0.99',
  fast_timeout_release_seconds: 300,
  flash_window_seconds: 1.0,
  flash_drop_threshold: '0.50',
  flash_target_side: 'BUY_NO',
  fast_no_max_price: '0.40',
  fast_yes_min_price: '0.15',
  fast_yes_max_price: '0.45',
  rebound_confirm_seconds: 1.0,
  rebound_min_rise: '0',
  rebound_watch_timeout_seconds: 60,
  rebound_max_spread: '0',
  rebound_min_bid_depth_usdc: '0',
  rebound_rival_max_bid: '0',
  rebound_require_fresh_metar: false,
  rebound_upper_temp_buffer_c: '0',
  rebound_allow_post_peak_in_bucket: false,
  safety_weather_check: true,
  safety_peak_time_check: true,
  safety_temp_gap: '1.0',
  observe_only: type === 'high_temp_reversal',
  reversal_target_mode: 'buy_consensus_no',
  reversal_min_score: 45,
  reversal_consensus_min_bid: '0.80',
  reversal_consensus_max_bid: '0.96',
  reversal_min_entry_price: '0.02',
  reversal_max_entry_price: '0.22',
  reversal_hard_max_gap_c: '2.2',
  reversal_peak_buffer_hours: '0.5',
  reversal_auto_exit_enabled: true,
  reversal_take_profit_multiple: '2.5',
  reversal_time_stop_hours: '1.0',
});

export const StrategiesPage: React.FC<StrategiesPageProps> = ({ onToast }) => {
  const [subTab, setSubTab] = useState<'highest' | 'lowest'>('highest');
  const [strategies, setStrategies] = useState<StrategyConfig[]>([]);
  const [runtime, setRuntime] = useState<RuntimeSettingsData | null>(null);
  const [form, setForm] = useState<StrategyConfig>(() => makeBlankStrategy('highest'));
  const [editingId, setEditingId] = useState<string | null>(null);
  const [saving, setSaving] = useState(false);
  const [deleteTarget, setDeleteTarget] = useState<StrategyConfig | null>(null);

  const updateRuntime = (patch: Partial<RuntimeSettingsData>) => {
    setRuntime((prev) => (prev ? { ...prev, ...patch } : prev));
  };

  const loadAll = async () => {
    try {
      const [sRes, cfgRes] = await Promise.all([api.strategies(), api.settings()]);
      setStrategies(sRes.strategies);
      setRuntime(cfgRes.runtime);
    } catch (err) {
      onToast(err instanceof Error ? err.message : '加载策略与风控配置失败', true);
    }
  };

  useEffect(() => {
    void loadAll();
  }, []);

  const switchSubTab = (next: 'highest' | 'lowest') => {
    setSubTab(next);
    setEditingId(null);
    setForm(makeBlankStrategy(next, 'tail_market_taker'));
  };

  const tabStrategies = strategies.filter(
    (s) =>
      s.strategy_type !== 'flash_dislocation' &&
      (s.market_category === subTab || s.market_category === 'both'),
  );

  const handleSaveStrategy = async (e: React.FormEvent) => {
    e.preventDefault();
    setSaving(true);
    try {
      const isReversal = form.strategy_type === 'high_temp_reversal';
      const clampedScore =
        typeof form.reversal_min_score === 'number' && Number.isFinite(form.reversal_min_score)
          ? Math.min(100, Math.max(10, Math.round(form.reversal_min_score)))
          : 45;
      const payload: StrategyConfig = {
        ...form,
        market_category: isReversal ? 'highest' : form.market_category || subTab,
        min_price: isReversal ? form.reversal_min_entry_price ?? form.min_price : form.min_price,
        max_price: isReversal ? form.reversal_max_entry_price ?? form.max_price : form.max_price,
        reversal_min_score: isReversal ? clampedScore : form.reversal_min_score,
        post_only: form.strict_maker,
        min_bid2_support: form.min_bid2_price,
      };
      if (editingId) {
        await api.updateStrategy(editingId, payload);
        onToast('策略参数已更新');
      } else {
        await api.createStrategy(payload);
        onToast('新策略已创建并保存');
      }
      setEditingId(null);
      setForm(makeBlankStrategy(subTab, form.strategy_type));
      await loadAll();
    } catch (err) {
      onToast(err instanceof Error ? err.message : '保存策略失败', true);
    } finally {
      setSaving(false);
    }
  };

  const handleToggle = async (s: StrategyConfig) => {
    if (!s.id) return;
    try {
      await api.toggleStrategy(s.id);
      onToast(`策略「${s.name}」已${s.enabled ? '停用' : '启用'}`);
      await loadAll();
    } catch (err) {
      onToast(err instanceof Error ? err.message : '切换失败', true);
    }
  };

  const handleClone = async (s: StrategyConfig) => {
    if (!s.id) return;
    try {
      await api.cloneStrategy(s.id);
      onToast(`已克隆策略「${s.name}」`);
      await loadAll();
    } catch (err) {
      onToast(err instanceof Error ? err.message : '克隆失败', true);
    }
  };

  const handleConfirmDelete = async () => {
    if (!deleteTarget?.id) return;
    try {
      await api.deleteStrategy(deleteTarget.id);
      onToast(`策略「${deleteTarget.name}」已删除`);
      setDeleteTarget(null);
      await loadAll();
    } catch (err) {
      onToast(err instanceof Error ? err.message : '删除失败', true);
    }
  };

  const handleSaveRisk = async () => {
    if (!runtime) return;
    setSaving(true);
    try {
      const res = await api.updateSettings({
        default_target_cap_usdc: runtime.default_target_cap_usdc,
        low_default_target_cap_usdc: runtime.low_default_target_cap_usdc,
        max_slippage: runtime.max_slippage,
        peak_default_hour: runtime.peak_default_hour,
        peak_check_mode: runtime.peak_check_mode,
        peak_tolerance_deg: runtime.peak_tolerance_deg,
        weather_risk_enabled: runtime.weather_risk_enabled,
        weather_risk_action: runtime.weather_risk_action,
        weather_risk_max_amount: runtime.weather_risk_max_amount,
        weather_risk_trigger_rain: runtime.weather_risk_trigger_rain,
        weather_risk_trigger_unstable: runtime.weather_risk_trigger_unstable,
        weather_risk_prob_threshold: runtime.weather_risk_prob_threshold,
        weather_risk_restrict_no: runtime.weather_risk_restrict_no,
        weather_timing_risk_enabled: runtime.weather_timing_risk_enabled,
        weather_timing_delay_minutes: runtime.weather_timing_delay_minutes,
        weather_timing_buffer_minutes: runtime.weather_timing_buffer_minutes,
        trough_default_hour: runtime.trough_default_hour,
        trough_check_mode: runtime.trough_check_mode,
        trough_tolerance_deg: runtime.trough_tolerance_deg,
        low_temp_cold_front_guard: runtime.low_temp_cold_front_guard,
        low_temp_cold_front_margin_deg: runtime.low_temp_cold_front_margin_deg,
        low_weather_risk_enabled: runtime.low_weather_risk_enabled,
        low_weather_risk_action: runtime.low_weather_risk_action,
        low_weather_risk_max_amount: runtime.low_weather_risk_max_amount,
        low_weather_risk_trigger_rain: runtime.low_weather_risk_trigger_rain,
        low_weather_risk_trigger_unstable: runtime.low_weather_risk_trigger_unstable,
        low_weather_risk_prob_threshold: runtime.low_weather_risk_prob_threshold,
        low_weather_risk_restrict_no: runtime.low_weather_risk_restrict_no,
        low_weather_timing_risk_enabled: runtime.low_weather_timing_risk_enabled,
        low_weather_timing_sunset_delay_minutes: runtime.low_weather_timing_sunset_delay_minutes,
        metar_hard_gate_enabled: runtime.metar_hard_gate_enabled,
        metar_breach_guard_enabled: runtime.metar_breach_guard_enabled,
        sustain_timer_mode: runtime.sustain_timer_mode,
        guardian_enabled: runtime.guardian_enabled,
        stop_loss_temp_buffer_c: runtime.stop_loss_temp_buffer_c,
        stop_loss_higher_bid_trigger: runtime.stop_loss_higher_bid_trigger,
        stop_loss_price_ratio: runtime.stop_loss_price_ratio,
        nex_maintenance_guard_enabled: Boolean(runtime.nex_maintenance_guard_enabled),
        nex_maintenance_utc_hour: Math.min(
          23,
          Math.max(0, Math.trunc(Number(runtime.nex_maintenance_utc_hour ?? 15))),
        ),
        nex_maintenance_utc_minute: Math.min(
          59,
          Math.max(0, Math.trunc(Number(runtime.nex_maintenance_utc_minute ?? 0))),
        ),
        nex_maintenance_pre_cancel_minutes: Math.min(
          60,
          Math.max(0, Math.trunc(Number(runtime.nex_maintenance_pre_cancel_minutes ?? 5))),
        ),
        nex_maintenance_duration_minutes: Math.min(
          180,
          Math.max(5, Math.trunc(Number(runtime.nex_maintenance_duration_minutes ?? 60))),
        ),
      });
      setRuntime(res.runtime);
      onToast(`${subTab === 'highest' ? '高温盘' : '低温盘'}风控与增强参数已保存`);
    } catch (err) {
      onToast(err instanceof Error ? err.message : '保存风控参数失败', true);
    } finally {
      setSaving(false);
    }
  };

  const typeLabel = (t: StrategyType) =>
    t === 'tail_market_taker'
      ? '尾盘市价吃单 (Taker)'
      : t === 'tail_limit_maker'
      ? '尾盘限价挂单 (Maker)'
      : t === 'high_temp_reversal'
      ? '高价反转猎杀 (A型突破)'
      : '排除档买 NO';

  return (
    <div className="space-y-5">
      {/* ☀️ 高温盘 / ❄️ 低温盘 双子标签切换 */}
      <div className="flex items-center gap-2 border-b border-slate-800 pb-3">
        <button
          onClick={() => switchSubTab('highest')}
          className={`inline-flex items-center gap-2 rounded-xl px-4 py-2 text-sm font-semibold transition ${
            subTab === 'highest'
              ? 'bg-orange-500/20 text-orange-300 border border-orange-500/40'
              : 'bg-slate-900/70 text-slate-400 hover:text-slate-200 border border-slate-800'
          }`}
        >
          <Flame className="h-4 w-4" />
          ☀️ 高温盘策略与风控
        </button>
        <button
          onClick={() => switchSubTab('lowest')}
          className={`inline-flex items-center gap-2 rounded-xl px-4 py-2 text-sm font-semibold transition ${
            subTab === 'lowest'
              ? 'bg-sky-500/20 text-sky-300 border border-sky-500/40'
              : 'bg-slate-900/70 text-slate-400 hover:text-slate-200 border border-slate-800'
          }`}
        >
          <Snowflake className="h-4 w-4" />
          ❄️ 低温盘策略与风控
        </button>
      </div>

      <div className="grid grid-cols-1 lg:grid-cols-12 gap-5">
        {/* 左栏：策略创建/编辑器 */}
        <form
          onSubmit={handleSaveStrategy}
          className="lg:col-span-6 rounded-xl border border-slate-800 bg-[#131b2b] p-4 shadow-lg space-y-3.5 text-xs"
        >
          <div className="flex items-center justify-between">
            <h3 className="text-sm font-semibold text-slate-100 flex items-center gap-1.5">
              <Plus className="h-4 w-4 text-emerald-400" />
              {editingId ? '编辑策略' : `新建${subTab === 'highest' ? '高温盘' : '低温盘'}策略`}
            </h3>
            {editingId && (
              <button
                type="button"
                onClick={() => {
                  setEditingId(null);
                  setForm(makeBlankStrategy(subTab));
                }}
                className="text-slate-400 hover:text-slate-200 underline"
              >
                取消编辑
              </button>
            )}
          </div>

          <div className="grid grid-cols-2 gap-3">
            <div>
              <label className="block text-slate-400 mb-1">策略名称</label>
              <input
                value={form.name}
                onChange={(e) => setForm({ ...form, name: e.target.value })}
                required
                className="w-full rounded-lg border border-slate-700 bg-slate-950 px-2.5 py-1.5 text-slate-100"
              />
            </div>

            <div>
              <label className="block text-slate-400 mb-1">策略类型</label>
              <select
                value={form.strategy_type}
                onChange={(e) => {
                  const nextType = e.target.value as StrategyType;
                  setForm(
                    editingId
                      ? {
                          ...form,
                          strategy_type: nextType,
                          market_category:
                            nextType === 'high_temp_reversal' ? 'highest' : form.market_category,
                          ...(nextType === 'high_temp_reversal'
                            ? {
                                reversal_min_entry_price: form.reversal_min_entry_price ?? '0.02',
                                reversal_max_entry_price: form.reversal_max_entry_price ?? '0.22',
                              }
                            : {}),
                        }
                      : {
                          ...makeBlankStrategy(subTab, nextType),
                          market_category:
                            nextType === 'high_temp_reversal' ? 'highest' : form.market_category,
                        },
                  );
                }}
                className="w-full rounded-lg border border-slate-700 bg-slate-950 px-2.5 py-1.5 text-slate-100"
              >
                <option value="tail_market_taker">尾盘市价吃单 (market_taker)</option>
                <option value="tail_limit_maker">尾盘限价挂单 (limit_maker)</option>
                <option value="low_temp_no">
                  排除档买 NO ({subTab === 'highest' ? '最低温档' : '最高温档'})
                </option>
                {(subTab === 'highest' || form.strategy_type === 'high_temp_reversal') && (
                  <option value="high_temp_reversal">高价反转猎杀 (A型向上突破)</option>
                )}
              </select>
            </div>

            <div className="col-span-2">
              <label className="block text-slate-400 mb-1">适用盘口类别</label>
              <select
                value={form.strategy_type === 'high_temp_reversal' ? 'highest' : form.market_category}
                disabled={form.strategy_type === 'high_temp_reversal'}
                onChange={(e) =>
                  setForm({
                    ...form,
                    market_category: e.target.value as 'highest' | 'lowest' | 'both',
                  })
                }
                className="w-full rounded-lg border border-slate-700 bg-slate-950 px-2.5 py-1.5 text-slate-100 disabled:opacity-60"
              >
                <option value="highest">仅高温盘 (highest)</option>
                <option value="lowest">仅低温盘 (lowest)</option>
                <option value="both">高/低温通用 (both)</option>
              </select>
            </div>

            <div>
              <label className="block text-slate-400 mb-1">下单量模式</label>
              <select
                value={form.order_size_mode}
                onChange={(e) =>
                  setForm({ ...form, order_size_mode: e.target.value as 'usdc' | 'shares' })
                }
                className="w-full rounded-lg border border-slate-700 bg-slate-950 px-2.5 py-1.5 text-slate-100"
              >
                <option value="usdc">按固定金额 (USDC)</option>
                <option value="shares">按固定份额 (Shares)</option>
              </select>
            </div>

            {form.order_size_mode === 'usdc' ? (
              <div>
                <label className="block text-slate-400 mb-1">单笔金额 (USDC)</label>
                <input
                  type="number"
                  step="0.5"
                  min="1"
                  value={form.order_amount_usdc}
                  onChange={(e) => setForm({ ...form, order_amount_usdc: e.target.value })}
                  className="w-full rounded-lg border border-slate-700 bg-slate-950 px-2.5 py-1.5 font-mono text-slate-100"
                />
              </div>
            ) : (
              <div>
                <label className="block text-slate-400 mb-1">单笔份额 (Shares)</label>
                <input
                  type="number"
                  step="1"
                  min="1"
                  value={form.order_shares}
                  onChange={(e) => setForm({ ...form, order_shares: e.target.value })}
                  className="w-full rounded-lg border border-slate-700 bg-slate-950 px-2.5 py-1.5 font-mono text-slate-100"
                />
              </div>
            )}

            {form.strategy_type !== 'high_temp_reversal' && (
              <>
                <div>
                  <label className="block text-slate-400 mb-1">
                    {form.strategy_type === 'low_temp_no' ? 'YES 卖一最低价' : '触发最低价'}
                  </label>
                  <input
                    type="number"
                    step="0.001"
                    value={form.min_price}
                    onChange={(e) => setForm({ ...form, min_price: e.target.value })}
                    className="w-full rounded-lg border border-slate-700 bg-slate-950 px-2.5 py-1.5 font-mono text-slate-100"
                  />
                </div>

                <div>
                  <label className="block text-slate-400 mb-1">
                    {form.strategy_type === 'low_temp_no' ? 'YES 卖一最高价' : '触发最高价'}
                  </label>
                  <input
                    type="number"
                    step="0.001"
                    value={form.max_price}
                    onChange={(e) => setForm({ ...form, max_price: e.target.value })}
                    className="w-full rounded-lg border border-slate-700 bg-slate-950 px-2.5 py-1.5 font-mono text-slate-100"
                  />
                </div>
              </>
            )}

            <div>
              <label className="block text-slate-400 mb-1">最小点差 (min_spread)</label>
              <input
                type="number"
                step="0.001"
                value={form.min_spread}
                onChange={(e) => setForm({ ...form, min_spread: e.target.value })}
                className="w-full rounded-lg border border-slate-700 bg-slate-950 px-2.5 py-1.5 font-mono text-slate-100"
              />
            </div>

            <div>
              <label className="block text-slate-400 mb-1">最大点差 (max_spread)</label>
              <input
                type="number"
                step="0.001"
                value={form.max_spread}
                onChange={(e) => setForm({ ...form, max_spread: e.target.value })}
                className="w-full rounded-lg border border-slate-700 bg-slate-950 px-2.5 py-1.5 font-mono text-slate-100"
              />
            </div>

            <div className="col-span-2">
              <label className="block text-slate-400 mb-1">持续维持时间 (秒)</label>
              <input
                type="number"
                min="0"
                value={form.sustain_seconds}
                onChange={(e) => setForm({ ...form, sustain_seconds: Number(e.target.value) })}
                className="w-full rounded-lg border border-slate-700 bg-slate-950 px-2.5 py-1.5 font-mono text-slate-100"
              />
            </div>

            <div>
              <label className="block text-slate-400 mb-1">最低卖盘深度 (USDC)</label>
              <input
                type="number"
                step="1"
                min="0"
                value={form.min_ask_depth_usdc}
                onChange={(e) => setForm({ ...form, min_ask_depth_usdc: e.target.value })}
                className="w-full rounded-lg border border-slate-700 bg-slate-950 px-2.5 py-1.5 font-mono text-slate-100"
              />
            </div>

            <div>
              <label className="block text-slate-400 mb-1">最低买盘深度 (USDC)</label>
              <input
                type="number"
                step="1"
                min="0"
                value={form.min_bid_depth_usdc}
                onChange={(e) => setForm({ ...form, min_bid_depth_usdc: e.target.value })}
                className="w-full rounded-lg border border-slate-700 bg-slate-950 px-2.5 py-1.5 font-mono text-slate-100"
              />
            </div>
          </div>

          {/* 策略专属参数区 */}
          {form.strategy_type === 'tail_market_taker' && (
            <div className="grid grid-cols-2 gap-3 rounded-lg border border-slate-800 bg-slate-950/60 p-3">
              <div>
                <label className="block text-slate-400 mb-1">吃单类型</label>
                <select
                  value={form.taker_order_type}
                  onChange={(e) =>
                    setForm({ ...form, taker_order_type: e.target.value as 'IOC' | 'FOK' })
                  }
                  className="w-full rounded-lg border border-slate-700 bg-slate-950 px-2.5 py-1.5 text-slate-100"
                >
                  <option value="IOC">IOC (即时部分成交)</option>
                  <option value="FOK">FOK (全部成交或取消)</option>
                </select>
              </div>
              <div>
                <label className="block text-slate-400 mb-1">可选最小费后 Net EV (0=关闭)</label>
                <input
                  type="number"
                  step="0.001"
                  value={form.min_net_ev_per_usdc}
                  onChange={(e) => setForm({ ...form, min_net_ev_per_usdc: e.target.value })}
                  className="w-full rounded-lg border border-slate-700 bg-slate-950 px-2.5 py-1.5 font-mono text-slate-100"
                />
              </div>
            </div>
          )}

          {form.strategy_type === 'tail_limit_maker' && (
            <div className="space-y-2.5 rounded-lg border border-cyan-500/30 bg-slate-950/60 p-3">
              <div className="text-[11px] font-semibold text-cyan-300">
                限价挂单 (Maker) 抢买一与撤单保护参数
              </div>
              <div className="grid grid-cols-2 gap-2.5">
                <div>
                  <label className="block text-slate-400 mb-1">最高挂单价上限</label>
                  <input
                    type="number"
                    step="0.001"
                    value={form.max_limit_price}
                    onChange={(e) => setForm({ ...form, max_limit_price: e.target.value })}
                    className="w-full rounded-lg border border-slate-700 bg-slate-950 px-2.5 py-1.5 font-mono text-slate-100"
                  />
                </div>
                <div>
                  <label className="block text-slate-400 mb-1">加价步长 (Tick Step)</label>
                  <select
                    value={form.tick_step_mode}
                    onChange={(e) =>
                      setForm({
                        ...form,
                        tick_step_mode: e.target.value as 'auto' | '0.001' | '0.01',
                      })
                    }
                    className="w-full rounded-lg border border-slate-700 bg-slate-950 px-2.5 py-1.5 text-slate-100"
                  >
                    <option value="auto">自动识别 (auto)</option>
                    <option value="0.001">0.001</option>
                    <option value="0.01">0.01</option>
                  </select>
                </div>
                <div>
                  <label className="block text-slate-400 mb-1">挂单超时 (秒, 0=GTC)</label>
                  <input
                    type="number"
                    min="0"
                    value={form.limit_timeout_seconds}
                    onChange={(e) =>
                      setForm({ ...form, limit_timeout_seconds: Number(e.target.value) })
                    }
                    className="w-full rounded-lg border border-slate-700 bg-slate-950 px-2.5 py-1.5 font-mono text-slate-100"
                  />
                </div>
                <div>
                  <label className="block text-slate-400 mb-1">超时处理策略</label>
                  <select
                    value={form.reprice_policy}
                    onChange={(e) =>
                      setForm({ ...form, reprice_policy: e.target.value as RepricePolicy })
                    }
                    className="w-full rounded-lg border border-slate-700 bg-slate-950 px-2.5 py-1.5 text-slate-100"
                  >
                    <option value="cancel_and_cooldown">撤单并冷却 (默认)</option>
                    <option value="cancel_and_reprice">撤单并按最新买一重挂</option>
                    <option value="keep_until_expiry">保持至链上到期</option>
                  </select>
                </div>
                <div>
                  <label className="block text-slate-400 mb-1">买二支撑最低保护价</label>
                  <input
                    type="number"
                    step="0.01"
                    value={form.min_bid2_price}
                    onChange={(e) => setForm({ ...form, min_bid2_price: e.target.value })}
                    className="w-full rounded-lg border border-slate-700 bg-slate-950 px-2.5 py-1.5 font-mono text-slate-100"
                  />
                </div>
                <div className="flex flex-col justify-center gap-1.5 pt-2">
                  <label className="inline-flex items-center gap-2 text-slate-300">
                    <input
                      type="checkbox"
                      checked={form.strict_maker}
                      onChange={(e) => setForm({ ...form, strict_maker: e.target.checked })}
                      className="accent-cyan-500"
                    />
                    严格挂单 (Strict Maker / Post-Only)
                  </label>
                  <label className="inline-flex items-center gap-2 text-slate-300">
                    <input
                      type="checkbox"
                      checked={form.cancel_on_invalidation}
                      onChange={(e) => setForm({ ...form, cancel_on_invalidation: e.target.checked })}
                      className="accent-cyan-500"
                    />
                    买二跌破保护价立即撤单
                  </label>
                </div>
              </div>
            </div>
          )}

          {form.strategy_type === 'low_temp_no' && (
            <div className="grid grid-cols-2 gap-3 rounded-lg border border-indigo-500/30 bg-slate-950/60 p-3">
              <div>
                <label className="block text-slate-400 mb-1">NO 最高买入价上限</label>
                <input
                  type="number"
                  step="0.001"
                  value={form.no_max_price}
                  onChange={(e) => setForm({ ...form, no_max_price: e.target.value })}
                  className="w-full rounded-lg border border-slate-700 bg-slate-950 px-2.5 py-1.5 font-mono text-slate-100"
                />
              </div>
              <div>
                <label className="block text-slate-400 mb-1">吃单类型</label>
                <select
                  value={form.taker_order_type}
                  onChange={(e) =>
                    setForm({ ...form, taker_order_type: e.target.value as 'IOC' | 'FOK' })
                  }
                  className="w-full rounded-lg border border-slate-700 bg-slate-950 px-2.5 py-1.5 text-slate-100"
                >
                  <option value="IOC">IOC</option>
                  <option value="FOK">FOK</option>
                </select>
              </div>
              <div className="col-span-2">
                <label className="inline-flex items-center gap-1.5 text-slate-300 cursor-pointer">
                  <input
                    type="checkbox"
                    checked={form.require_fresh_metar !== false}
                    onChange={(e) => setForm({ ...form, require_fresh_metar: e.target.checked })}
                    className="accent-indigo-500"
                  />
                  仅在站点 METAR 实测新鲜时入场（推荐开启；关闭后允许用气象模型兜底判断）
                </label>
              </div>
              <div className="col-span-2">
                <label className="inline-flex items-center gap-1.5 text-slate-300 cursor-pointer">
                  <input
                    type="checkbox"
                    checked={form.require_peak_passed !== false}
                    onChange={(e) => setForm({ ...form, require_peak_passed: e.target.checked })}
                    className="accent-indigo-500"
                  />
                  {form.market_category === 'lowest'
                    ? '要求已过达谷条件（关闭后进入目标日期即可提前买 NO，仍保留目标日期/LOCKED_WIN/METAR红线）'
                    : form.market_category === 'both'
                    ? '要求已过达峰/达谷条件（关闭后进入目标日期即可提前买 NO，仍保留目标日期/LOCKED_WIN/METAR红线）'
                    : '要求已过达峰条件（关闭后进入目标日期即可提前买 NO，仍保留目标日期/LOCKED_WIN/METAR红线）'}
                </label>
              </div>
            </div>
          )}

          {form.strategy_type === 'high_temp_reversal' && (
            <div className="space-y-3 rounded-lg border border-amber-500/35 bg-amber-950/15 p-3">
              <div className="flex flex-wrap items-center justify-between gap-2">
                <span className="font-semibold text-amber-300">高价反转猎杀专属参数 (S1–S8 打分制)</span>
                <label className="inline-flex items-center gap-1.5 text-amber-200 cursor-pointer">
                  <input
                    type="checkbox"
                    checked={Boolean(form.observe_only)}
                    onChange={(e) => setForm({ ...form, observe_only: e.target.checked })}
                    className="accent-amber-500"
                  />
                  仅观察信号模式 (不发实盘单)
                </label>
              </div>

              <div className="grid grid-cols-2 gap-3">
                <div>
                  <label className="block text-slate-400 mb-1">下单标的模式</label>
                  <select
                    value={form.reversal_target_mode ?? 'buy_consensus_no'}
                    onChange={(e) =>
                      setForm({
                        ...form,
                        reversal_target_mode: e.target.value as ReversalTargetMode,
                      })
                    }
                    className="w-full rounded-lg border border-slate-700 bg-slate-950 px-2.5 py-1.5 text-slate-100"
                  >
                    <option value="buy_consensus_no">买共识档 B 的 NO (默认稳健)</option>
                    <option value="buy_next_yes">买下一高温档 B+1 的 YES (高赔率)</option>
                  </select>
                </div>

                <div>
                  <label className="block text-slate-400 mb-1">吃单类型</label>
                  <select
                    value={form.taker_order_type}
                    onChange={(e) =>
                      setForm({ ...form, taker_order_type: e.target.value as 'IOC' | 'FOK' })
                    }
                    className="w-full rounded-lg border border-slate-700 bg-slate-950 px-2.5 py-1.5 text-slate-100"
                  >
                    <option value="IOC">IOC (即时部分成交)</option>
                    <option value="FOK">FOK (全部成交或取消)</option>
                  </select>
                </div>

                <div>
                  <label className="block text-slate-400 mb-1">触发总分阈值 (10–100)</label>
                  <input
                    type="number"
                    min="10"
                    max="100"
                    value={form.reversal_min_score ?? ''}
                    placeholder="45"
                    onChange={(e) => {
                      const raw = e.target.value.trim();
                      if (raw === '') {
                        setForm({ ...form, reversal_min_score: undefined });
                        return;
                      }
                      const parsed = Number(raw);
                      if (Number.isFinite(parsed)) {
                        setForm({ ...form, reversal_min_score: parsed });
                      }
                    }}
                    onBlur={() => {
                      if (form.reversal_min_score == null || !Number.isFinite(form.reversal_min_score)) {
                        setForm({ ...form, reversal_min_score: 45 });
                      }
                    }}
                    className="w-full rounded-lg border border-slate-700 bg-slate-950 px-2.5 py-1.5 font-mono text-slate-100"
                  />
                </div>

                <div>
                  <label className="block text-slate-400 mb-1">最低费后净 EV</label>
                  <input
                    type="number"
                    step="0.01"
                    value={form.min_net_ev_per_usdc}
                    onChange={(e) => setForm({ ...form, min_net_ev_per_usdc: e.target.value })}
                    className="w-full rounded-lg border border-slate-700 bg-slate-950 px-2.5 py-1.5 font-mono text-slate-100"
                  />
                </div>

                <div>
                  <label className="block text-slate-400 mb-1">共识档 B 最低买一价</label>
                  <input
                    type="number"
                    step="0.01"
                    value={form.reversal_consensus_min_bid ?? '0.80'}
                    onChange={(e) =>
                      setForm({ ...form, reversal_consensus_min_bid: e.target.value })
                    }
                    className="w-full rounded-lg border border-slate-700 bg-slate-950 px-2.5 py-1.5 font-mono text-slate-100"
                  />
                </div>

                <div>
                  <label className="block text-slate-400 mb-1">共识档 B 最高买一价</label>
                  <input
                    type="number"
                    step="0.01"
                    value={form.reversal_consensus_max_bid ?? '0.96'}
                    onChange={(e) =>
                      setForm({ ...form, reversal_consensus_max_bid: e.target.value })
                    }
                    className="w-full rounded-lg border border-slate-700 bg-slate-950 px-2.5 py-1.5 font-mono text-slate-100"
                  />
                </div>

                <div>
                  <label className="block text-slate-400 mb-1">目标入场最低价</label>
                  <input
                    type="number"
                    step="0.001"
                    value={form.reversal_min_entry_price ?? '0.02'}
                    onChange={(e) =>
                      setForm({
                        ...form,
                        reversal_min_entry_price: e.target.value,
                        min_price: e.target.value,
                      })
                    }
                    className="w-full rounded-lg border border-slate-700 bg-slate-950 px-2.5 py-1.5 font-mono text-slate-100"
                  />
                </div>

                <div>
                  <label className="block text-slate-400 mb-1">目标入场最高价</label>
                  <input
                    type="number"
                    step="0.001"
                    value={form.reversal_max_entry_price ?? '0.22'}
                    onChange={(e) =>
                      setForm({
                        ...form,
                        reversal_max_entry_price: e.target.value,
                        max_price: e.target.value,
                      })
                    }
                    className="w-full rounded-lg border border-slate-700 bg-slate-950 px-2.5 py-1.5 font-mono text-slate-100"
                  />
                </div>

                <div>
                  <label className="block text-slate-400 mb-1">最大允许突破温差 (°C)</label>
                  <input
                    type="number"
                    step="0.1"
                    value={form.reversal_hard_max_gap_c ?? '2.2'}
                    onChange={(e) =>
                      setForm({ ...form, reversal_hard_max_gap_c: e.target.value })
                    }
                    className="w-full rounded-lg border border-slate-700 bg-slate-950 px-2.5 py-1.5 font-mono text-slate-100"
                  />
                </div>

                <div>
                  <label className="block text-slate-400 mb-1">峰值时间缓冲 (小时)</label>
                  <input
                    type="number"
                    step="0.25"
                    value={form.reversal_peak_buffer_hours ?? '0.5'}
                    onChange={(e) =>
                      setForm({ ...form, reversal_peak_buffer_hours: e.target.value })
                    }
                    className="w-full rounded-lg border border-slate-700 bg-slate-950 px-2.5 py-1.5 font-mono text-slate-100"
                  />
                </div>
              </div>

              <div className="border-t border-amber-500/20 pt-2 space-y-2">
                <label className="inline-flex items-center gap-1.5 text-slate-200 cursor-pointer">
                  <input
                    type="checkbox"
                    checked={form.reversal_auto_exit_enabled ?? true}
                    onChange={(e) =>
                      setForm({ ...form, reversal_auto_exit_enabled: e.target.checked })
                    }
                    className="accent-amber-500"
                  />
                  启用专属自动出场 (倍数止盈 + 过峰未破止损)
                </label>
                {(form.reversal_auto_exit_enabled ?? true) && (
                  <div className="grid grid-cols-2 gap-3">
                    <div>
                      <label className="block text-slate-400 mb-1">止盈倍数 (相对入场价)</label>
                      <input
                        type="number"
                        step="0.1"
                        value={form.reversal_take_profit_multiple ?? '2.5'}
                        onChange={(e) =>
                          setForm({ ...form, reversal_take_profit_multiple: e.target.value })
                        }
                        className="w-full rounded-lg border border-slate-700 bg-slate-950 px-2.5 py-1.5 font-mono text-slate-100"
                      />
                    </div>
                    <div>
                      <label className="block text-slate-400 mb-1">过峰未击穿退出 (小时)</label>
                      <input
                        type="number"
                        step="0.25"
                        value={form.reversal_time_stop_hours ?? '1.0'}
                        onChange={(e) =>
                          setForm({ ...form, reversal_time_stop_hours: e.target.value })
                        }
                        className="w-full rounded-lg border border-slate-700 bg-slate-950 px-2.5 py-1.5 font-mono text-slate-100"
                      />
                    </div>
                  </div>
                )}
              </div>
            </div>
          )}

          {/* 通用勾选：最低买一、买盘厚度、天气风控豁免 */}
          <div className="space-y-2 rounded-lg border border-slate-800 bg-slate-950/50 p-3">
            <div className="flex flex-wrap items-center gap-4">
              <label className="inline-flex items-center gap-1.5 text-slate-300">
                <input
                  type="checkbox"
                  checked={form.weather_risk_enabled}
                  onChange={(e) => setForm({ ...form, weather_risk_enabled: e.target.checked })}
                  className="accent-emerald-500"
                />
                {form.strategy_type === 'high_temp_reversal'
                  ? '启用峰前不稳定降水否决 (非雨后放晴时拦截强降水)'
                  : '受全局气象风控约束'}
              </label>
              {form.strategy_type !== 'high_temp_reversal' && (
                <>
                  <label className="inline-flex items-center gap-1.5 text-slate-300">
                    <input
                      type="checkbox"
                      checked={form.min_bid_price_enabled}
                      onChange={(e) => setForm({ ...form, min_bid_price_enabled: e.target.checked })}
                      className="accent-emerald-500"
                    />
                    启用最低买一价门槛
                  </label>
                  <label className="inline-flex items-center gap-1.5 text-slate-300">
                    <input
                      type="checkbox"
                      checked={form.bid_solidity_enabled}
                      onChange={(e) => setForm({ ...form, bid_solidity_enabled: e.target.checked })}
                      className="accent-emerald-500"
                    />
                    启用买盘厚度校验 (Bid Solidity)
                  </label>
                </>
              )}
            </div>

            {form.strategy_type !== 'high_temp_reversal' && form.min_bid_price_enabled && (
              <div className="w-44">
                <label className="block text-slate-400 mb-1">最低买一价</label>
                <input
                  type="number"
                  step="0.01"
                  value={form.min_bid_price}
                  onChange={(e) => setForm({ ...form, min_bid_price: e.target.value })}
                  className="w-full rounded border border-slate-700 bg-slate-950 px-2 py-1 font-mono text-slate-100"
                />
              </div>
            )}

            {form.strategy_type !== 'high_temp_reversal' && form.bid_solidity_enabled && (
              <div className="grid grid-cols-2 sm:grid-cols-4 gap-2 pt-1">
                <div>
                  <label className="block text-[10px] text-slate-400">最大买一二差</label>
                  <input
                    type="number"
                    step="0.01"
                    value={form.max_bid_gap}
                    onChange={(e) => setForm({ ...form, max_bid_gap: e.target.value })}
                    className="w-full rounded border border-slate-700 bg-slate-950 px-2 py-1 font-mono text-slate-100"
                  />
                </div>
                <div>
                  <label className="block text-[10px] text-slate-400">入场最低买二价</label>
                  <input
                    type="number"
                    step="0.01"
                    value={form.min_bid2_entry_price}
                    onChange={(e) => setForm({ ...form, min_bid2_entry_price: e.target.value })}
                    className="w-full rounded border border-slate-700 bg-slate-950 px-2 py-1 font-mono text-slate-100"
                  />
                </div>
                <div>
                  <label className="block text-[10px] text-slate-400">买1+2总深度U</label>
                  <input
                    type="number"
                    step="1"
                    value={form.min_bid_total_depth_usdc}
                    onChange={(e) => setForm({ ...form, min_bid_total_depth_usdc: e.target.value })}
                    className="w-full rounded border border-slate-700 bg-slate-950 px-2 py-1 font-mono text-slate-100"
                  />
                </div>
                <div>
                  <label className="block text-[10px] text-slate-400">最少买盘档数</label>
                  <input
                    type="number"
                    min="1"
                    value={form.min_bids_count}
                    onChange={(e) => setForm({ ...form, min_bids_count: Number(e.target.value) })}
                    className="w-full rounded border border-slate-700 bg-slate-950 px-2 py-1 font-mono text-slate-100"
                  />
                </div>
              </div>
            )}
          </div>

          <button
            type="submit"
            disabled={saving}
            className="w-full inline-flex items-center justify-center gap-1.5 rounded-lg bg-emerald-600 hover:bg-emerald-500 disabled:opacity-50 py-2 font-semibold text-white transition"
          >
            <Save className="h-4 w-4" />
            {editingId ? '保存修改' : '保存并添加策略'}
          </button>
        </form>

        {/* 右栏：独立高/低温达峰与气象时序风控面板 */}
        <div className="lg:col-span-6 space-y-4">
          {runtime && (
            <div className="rounded-xl border border-slate-800 bg-[#131b2b] p-4 shadow-lg text-xs space-y-3.5">
              <div className="flex items-center justify-between">
                <h3 className="text-sm font-semibold text-slate-100">
                  {subTab === 'highest'
                    ? '☀️ 高温盘达峰判定与降水时序风控'
                    : '❄️ 低温盘达谷、冷锋保护与降水时序风控'}
                </h3>
                <button
                  onClick={handleSaveRisk}
                  disabled={saving}
                  className="inline-flex items-center gap-1 rounded-lg bg-cyan-600 hover:bg-cyan-500 px-3 py-1.5 font-semibold text-white"
                >
                  <Save className="h-3.5 w-3.5" />
                  保存风控
                </button>
              </div>

              {subTab === 'highest' ? (
                <HighTempRiskPanel runtime={runtime} onUpdate={updateRuntime} />
              ) : (
                <LowTempRiskPanel runtime={runtime} onUpdate={updateRuntime} />
              )}

              <AdvancedRiskPanel runtime={runtime} onUpdate={updateRuntime} />
            </div>
          )}
        </div>
      </div>

      {/* 已配置策略卡片列表 */}
      <div className="rounded-xl border border-slate-800 bg-[#131b2b] p-4 shadow-lg">
        <h3 className="text-sm font-semibold text-slate-100 mb-3">
          {subTab === 'highest' ? '高温盘' : '低温盘'}已配置策略 ({tabStrategies.length})
        </h3>
        <div className="grid grid-cols-1 md:grid-cols-2 lg:grid-cols-3 gap-3">
          {tabStrategies.map((s) => (
            <div
              key={s.id}
              className={`rounded-xl border p-3.5 text-xs space-y-2 ${
                s.enabled
                  ? 'border-emerald-500/35 bg-slate-950/70'
                  : 'border-slate-800 bg-slate-950/40 opacity-70'
              }`}
            >
              <div className="flex items-start justify-between gap-2">
                <div>
                  <div className="font-semibold text-slate-100">{s.name}</div>
                  <div className="text-[11px] text-cyan-300 mt-0.5">
                    {typeLabel(s.strategy_type)}
                    {s.market_category === 'both' && (
                      <span className="ml-1.5 rounded bg-indigo-500/20 px-1.5 py-0.5 text-[10px] text-indigo-300">
                        高/低温通用
                      </span>
                    )}
                    {s.strategy_type === 'high_temp_reversal' && s.observe_only && (
                      <span className="ml-1.5 rounded bg-amber-500/20 px-1.5 py-0.5 text-[10px] text-amber-300 border border-amber-500/30">
                        仅观察
                      </span>
                    )}
                    {s.strategy_type === 'low_temp_no' && s.require_peak_passed === false && (
                      <span className="ml-1.5 rounded bg-amber-500/20 px-1.5 py-0.5 text-[10px] text-amber-300 border border-amber-500/30">
                        {s.market_category === 'lowest'
                          ? '免达谷'
                          : s.market_category === 'both'
                          ? '免达峰/谷'
                          : '免达峰'}
                      </span>
                    )}
                  </div>
                </div>
                <button
                  onClick={() => handleToggle(s)}
                  className={`rounded-full px-2.5 py-0.5 text-[11px] font-medium ${
                    s.enabled
                      ? 'bg-emerald-500/20 text-emerald-300 border border-emerald-500/40'
                      : 'bg-slate-800 text-slate-400'
                  }`}
                >
                  {s.enabled ? '运行中' : '已停用'}
                </button>
              </div>

              <div className="grid grid-cols-2 gap-1 font-mono text-[11px] text-slate-300">
                <span>
                  区间:{' '}
                  {s.strategy_type === 'high_temp_reversal'
                    ? `${s.reversal_min_entry_price ?? s.min_price}~${s.reversal_max_entry_price ?? s.max_price}`
                    : `${s.min_price}~${s.max_price}`}
                </span>
                <span>
                  {s.strategy_type === 'high_temp_reversal'
                    ? `阈值: >=${s.reversal_min_score ?? 45}分`
                    : `点差: ${s.min_spread}~${s.max_spread}`}
                </span>
                <span>
                  维持: {s.sustain_seconds}s
                </span>
                <span>
                  量: {s.order_size_mode === 'shares' ? `${s.order_shares}份` : `$${s.order_amount_usdc}`}
                </span>
              </div>

              <div className="flex items-center justify-end gap-1.5 pt-2 border-t border-slate-800">
                <button
                  onClick={() => {
                    setEditingId(s.id ?? null);
                    setForm(s);
                    window.scrollTo({ top: 0, behavior: 'smooth' });
                  }}
                  className="rounded border border-slate-700 bg-slate-800 hover:bg-slate-700 px-2.5 py-1 text-[11px] text-slate-200"
                >
                  编辑
                </button>
                <button
                  onClick={() => handleClone(s)}
                  className="inline-flex items-center gap-1 rounded border border-cyan-500/30 bg-cyan-500/10 hover:bg-cyan-500/20 px-2 py-1 text-[11px] text-cyan-300"
                >
                  <Copy className="h-3 w-3" />
                  克隆
                </button>
                <button
                  onClick={() => setDeleteTarget(s)}
                  className="inline-flex items-center gap-1 rounded border border-rose-500/30 bg-rose-500/10 hover:bg-rose-500/20 px-2 py-1 text-[11px] text-rose-300"
                >
                  <Trash2 className="h-3 w-3" />
                  删除
                </button>
              </div>
            </div>
          ))}
        </div>
      </div>

      <ConfirmModal
        open={deleteTarget !== null}
        title="确认删除策略"
        description={`确认删除策略「${deleteTarget?.name ?? ''}」吗？此操作不可撤销。`}
        confirmLabel="确认删除"
        onConfirm={handleConfirmDelete}
        onCancel={() => setDeleteTarget(null)}
      />
    </div>
  );
};
