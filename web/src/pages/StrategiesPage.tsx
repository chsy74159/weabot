import React, { useEffect, useState } from 'react';
import {
  ChevronDown,
  ChevronUp,
  Copy,
  Flame,
  Plus,
  Save,
  ShieldAlert,
  Snowflake,
  Trash2,
} from 'lucide-react';
import type {
  PeakCheckMode,
  RepricePolicy,
  RuntimeSettingsData,
  StrategyConfig,
  StrategyType,
  WeatherRiskAction,
} from '../types/api';
import { api } from '../lib/apiClient';
import { ConfirmModal } from '../components/ConfirmModal';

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
      : `${category === 'highest' ? '高温' : '低温'}排除档买 NO`,
  strategy_type: type,
  enabled: true,
  market_category: category,
  order_size_mode: 'usdc',
  order_amount_usdc: '5',
  order_shares: '10',
  min_price: type === 'low_temp_no' ? '0.001' : type === 'tail_limit_maker' ? '0.95' : '0.97',
  max_price: type === 'low_temp_no' ? '0.10' : type === 'tail_limit_maker' ? '0.985' : '0.99',
  min_spread: type === 'tail_limit_maker' ? '0.001' : '0.0',
  max_spread: '0.02',
  min_ask_depth_usdc: '5',
  min_bid_depth_usdc: '5',
  min_bid_price_enabled: false,
  min_bid_price: type === 'low_temp_no' ? '0.001' : '0.95',
  min_net_ev_per_usdc: '0',
  sustain_seconds: type === 'tail_limit_maker' ? 10 : type === 'low_temp_no' ? 60 : 300,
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
  safety_weather_check: true,
  safety_peak_time_check: true,
  safety_temp_gap: '1.0',
});

export const StrategiesPage: React.FC<StrategiesPageProps> = ({ onToast }) => {
  const [subTab, setSubTab] = useState<'highest' | 'lowest'>('highest');
  const [strategies, setStrategies] = useState<StrategyConfig[]>([]);
  const [runtime, setRuntime] = useState<RuntimeSettingsData | null>(null);
  const [form, setForm] = useState<StrategyConfig>(() => makeBlankStrategy('highest'));
  const [editingId, setEditingId] = useState<string | null>(null);
  const [advancedOpen, setAdvancedOpen] = useState(false);
  const [saving, setSaving] = useState(false);
  const [deleteTarget, setDeleteTarget] = useState<StrategyConfig | null>(null);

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
      const payload: StrategyConfig = {
        ...form,
        market_category: subTab,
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
                      ? { ...form, strategy_type: nextType }
                      : makeBlankStrategy(subTab, nextType),
                  );
                }}
                className="w-full rounded-lg border border-slate-700 bg-slate-950 px-2.5 py-1.5 text-slate-100"
              >
                <option value="tail_market_taker">尾盘市价吃单 (market_taker)</option>
                <option value="tail_limit_maker">尾盘限价挂单 (limit_maker)</option>
                <option value="low_temp_no">
                  排除档买 NO ({subTab === 'highest' ? '最低温档' : '最高温档'})
                </option>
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

            <div>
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
              <label className="block text-slate-400 mb-1">最低盘口深度 (USDC)</label>
              <input
                type="number"
                step="1"
                min="0"
                value={form.min_ask_depth_usdc}
                onChange={(e) =>
                  setForm({
                    ...form,
                    min_ask_depth_usdc: e.target.value,
                    min_bid_depth_usdc: e.target.value,
                  })
                }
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
                受全局气象风控约束
              </label>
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
            </div>

            {form.min_bid_price_enabled && (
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

            {form.bid_solidity_enabled && (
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
                <div className="space-y-3">
                  <div className="grid grid-cols-2 sm:grid-cols-3 gap-2.5">
                    <div>
                      <label className="block text-slate-400 mb-1">默认达峰小时 (当地)</label>
                      <input
                        type="number"
                        min="0"
                        max="23"
                        value={runtime.peak_default_hour}
                        onChange={(e) =>
                          setRuntime({ ...runtime, peak_default_hour: Number(e.target.value) })
                        }
                        className="w-full rounded-lg border border-slate-700 bg-slate-950 px-2.5 py-1.5 font-mono text-slate-100"
                      />
                    </div>
                    <div>
                      <label className="block text-slate-400 mb-1">达峰判定模式</label>
                      <select
                        value={runtime.peak_check_mode}
                        onChange={(e) =>
                          setRuntime({
                            ...runtime,
                            peak_check_mode: e.target.value as PeakCheckMode,
                          })
                        }
                        className="w-full rounded-lg border border-slate-700 bg-slate-950 px-2.5 py-1.5 text-slate-100"
                      >
                        <option value="time_or_weather">时间或气象 (默认)</option>
                        <option value="time_and_weather">时间且气象</option>
                        <option value="weather_only">仅气象预测峰值</option>
                        <option value="time_only">仅时间窗口</option>
                      </select>
                    </div>
                    <div>
                      <label className="block text-slate-400 mb-1">多峰延迟容差 (°C)</label>
                      <input
                        type="number"
                        step="0.1"
                        value={runtime.peak_tolerance_deg}
                        onChange={(e) =>
                          setRuntime({ ...runtime, peak_tolerance_deg: e.target.value })
                        }
                        className="w-full rounded-lg border border-slate-700 bg-slate-950 px-2.5 py-1.5 font-mono text-slate-100"
                      />
                    </div>
                    <div>
                      <label className="block text-slate-400 mb-1">高温单标的限额 (U)</label>
                      <input
                        type="number"
                        step="1"
                        value={runtime.default_target_cap_usdc}
                        onChange={(e) =>
                          setRuntime({ ...runtime, default_target_cap_usdc: e.target.value })
                        }
                        className="w-full rounded-lg border border-slate-700 bg-slate-950 px-2.5 py-1.5 font-mono text-slate-100"
                      />
                    </div>
                    <div>
                      <label className="block text-slate-400 mb-1">市价最大滑点</label>
                      <input
                        type="number"
                        step="0.005"
                        value={runtime.max_slippage}
                        onChange={(e) => setRuntime({ ...runtime, max_slippage: e.target.value })}
                        className="w-full rounded-lg border border-slate-700 bg-slate-950 px-2.5 py-1.5 font-mono text-slate-100"
                      />
                    </div>
                  </div>

                  {/* 高温气象与时序风控 */}
                  <div className="rounded-lg border border-slate-800 bg-slate-950/60 p-3 space-y-2.5">
                    <div className="flex flex-wrap items-center justify-between gap-2">
                      <label className="inline-flex items-center gap-2 font-semibold text-slate-200">
                        <input
                          type="checkbox"
                          checked={runtime.weather_risk_enabled}
                          onChange={(e) =>
                            setRuntime({ ...runtime, weather_risk_enabled: e.target.checked })
                          }
                          className="accent-emerald-500"
                        />
                        启用高温气象降水风控
                      </label>
                      <label className="inline-flex items-center gap-2 text-cyan-300">
                        <input
                          type="checkbox"
                          checked={runtime.weather_timing_risk_enabled}
                          onChange={(e) =>
                            setRuntime({
                              ...runtime,
                              weather_timing_risk_enabled: e.target.checked,
                            })
                          }
                          className="accent-cyan-500"
                        />
                        启用场景 A/B 精细时序风控
                      </label>
                    </div>

                    <div className="grid grid-cols-2 sm:grid-cols-3 gap-2.5">
                      <div>
                        <label className="block text-slate-400 mb-1">风控动作</label>
                        <select
                          value={runtime.weather_risk_action}
                          onChange={(e) =>
                            setRuntime({
                              ...runtime,
                              weather_risk_action: e.target.value as WeatherRiskAction,
                            })
                          }
                          className="w-full rounded border border-slate-700 bg-slate-950 px-2 py-1 text-slate-100"
                        >
                          <option value="prohibit">禁止买入</option>
                          <option value="limit_amount">限额买入</option>
                        </select>
                      </div>
                      <div>
                        <label className="block text-slate-400 mb-1">限额上限 (USDC)</label>
                        <input
                          type="number"
                          step="0.5"
                          value={runtime.weather_risk_max_amount}
                          onChange={(e) =>
                            setRuntime({ ...runtime, weather_risk_max_amount: e.target.value })
                          }
                          className="w-full rounded border border-slate-700 bg-slate-950 px-2 py-1 font-mono text-slate-100"
                        />
                      </div>
                      <div>
                        <label className="block text-slate-400 mb-1">降水概率阈值 (%)</label>
                        <input
                          type="number"
                          min="0"
                          max="100"
                          value={runtime.weather_risk_prob_threshold}
                          onChange={(e) =>
                            setRuntime({
                              ...runtime,
                              weather_risk_prob_threshold: Number(e.target.value),
                            })
                          }
                          className="w-full rounded border border-slate-700 bg-slate-950 px-2 py-1 font-mono text-slate-100"
                        />
                      </div>
                      <div>
                        <label className="block text-slate-400 mb-1">场景A 峰前延后 (分)</label>
                        <input
                          type="number"
                          value={runtime.weather_timing_delay_minutes}
                          onChange={(e) =>
                            setRuntime({
                              ...runtime,
                              weather_timing_delay_minutes: Number(e.target.value),
                            })
                          }
                          className="w-full rounded border border-slate-700 bg-slate-950 px-2 py-1 font-mono text-slate-100"
                        />
                      </div>
                      <div>
                        <label className="block text-slate-400 mb-1">场景A/B 缓冲 (分)</label>
                        <input
                          type="number"
                          value={runtime.weather_timing_buffer_minutes}
                          onChange={(e) =>
                            setRuntime({
                              ...runtime,
                              weather_timing_buffer_minutes: Number(e.target.value),
                            })
                          }
                          className="w-full rounded border border-slate-700 bg-slate-950 px-2 py-1 font-mono text-slate-100"
                        />
                      </div>
                    </div>

                    <div className="flex flex-wrap gap-4 pt-1 text-slate-300">
                      <label className="inline-flex items-center gap-1.5">
                        <input
                          type="checkbox"
                          checked={runtime.weather_risk_trigger_rain}
                          onChange={(e) =>
                            setRuntime({ ...runtime, weather_risk_trigger_rain: e.target.checked })
                          }
                        />
                        降雨触发
                      </label>
                      <label className="inline-flex items-center gap-1.5">
                        <input
                          type="checkbox"
                          checked={runtime.weather_risk_trigger_unstable}
                          onChange={(e) =>
                            setRuntime({
                              ...runtime,
                              weather_risk_trigger_unstable: e.target.checked,
                            })
                          }
                        />
                        雷暴/不稳定天气触发
                      </label>
                      <label className="inline-flex items-center gap-1.5">
                        <input
                          type="checkbox"
                          checked={runtime.weather_risk_restrict_no}
                          onChange={(e) =>
                            setRuntime({ ...runtime, weather_risk_restrict_no: e.target.checked })
                          }
                        />
                        同样限制买 NO
                      </label>
                    </div>
                  </div>
                </div>
              ) : (
                <div className="space-y-3">
                  <div className="grid grid-cols-2 sm:grid-cols-3 gap-2.5">
                    <div>
                      <label className="block text-slate-400 mb-1">默认达谷小时 (当地)</label>
                      <input
                        type="number"
                        min="0"
                        max="23"
                        value={runtime.trough_default_hour}
                        onChange={(e) =>
                          setRuntime({ ...runtime, trough_default_hour: Number(e.target.value) })
                        }
                        className="w-full rounded-lg border border-slate-700 bg-slate-950 px-2.5 py-1.5 font-mono text-slate-100"
                      />
                    </div>
                    <div>
                      <label className="block text-slate-400 mb-1">达谷判定模式</label>
                      <select
                        value={runtime.trough_check_mode}
                        onChange={(e) =>
                          setRuntime({
                            ...runtime,
                            trough_check_mode: e.target.value as PeakCheckMode,
                          })
                        }
                        className="w-full rounded-lg border border-slate-700 bg-slate-950 px-2.5 py-1.5 text-slate-100"
                      >
                        <option value="time_or_weather">时间或气象 (默认)</option>
                        <option value="time_and_weather">时间且气象</option>
                        <option value="weather_only">仅气象预测谷值</option>
                        <option value="time_only">仅时间窗口</option>
                      </select>
                    </div>
                    <div>
                      <label className="block text-slate-400 mb-1">多谷延迟容差 (°C)</label>
                      <input
                        type="number"
                        step="0.1"
                        value={runtime.trough_tolerance_deg}
                        onChange={(e) =>
                          setRuntime({ ...runtime, trough_tolerance_deg: e.target.value })
                        }
                        className="w-full rounded-lg border border-slate-700 bg-slate-950 px-2.5 py-1.5 font-mono text-slate-100"
                      />
                    </div>
                    <div>
                      <label className="block text-slate-400 mb-1">低温单标的限额 (U)</label>
                      <input
                        type="number"
                        step="1"
                        value={runtime.low_default_target_cap_usdc}
                        onChange={(e) =>
                          setRuntime({ ...runtime, low_default_target_cap_usdc: e.target.value })
                        }
                        className="w-full rounded-lg border border-slate-700 bg-slate-950 px-2.5 py-1.5 font-mono text-slate-100"
                      />
                    </div>
                    <div>
                      <label className="block text-slate-400 mb-1">冷锋探底缓冲 (°C)</label>
                      <input
                        type="number"
                        step="0.1"
                        value={runtime.low_temp_cold_front_margin_deg}
                        onChange={(e) =>
                          setRuntime({ ...runtime, low_temp_cold_front_margin_deg: e.target.value })
                        }
                        className="w-full rounded-lg border border-slate-700 bg-slate-950 px-2.5 py-1.5 font-mono text-slate-100"
                      />
                    </div>
                    <div className="flex items-end pb-1">
                      <label className="inline-flex items-center gap-1.5 text-sky-300">
                        <input
                          type="checkbox"
                          checked={runtime.low_temp_cold_front_guard}
                          onChange={(e) =>
                            setRuntime({ ...runtime, low_temp_cold_front_guard: e.target.checked })
                          }
                          className="accent-sky-500"
                        />
                        冷锋二次探底保护
                      </label>
                    </div>
                  </div>

                  {/* 低温气象与日落时序风控 */}
                  <div className="rounded-lg border border-slate-800 bg-slate-950/60 p-3 space-y-2.5">
                    <div className="flex flex-wrap items-center justify-between gap-2">
                      <label className="inline-flex items-center gap-2 font-semibold text-slate-200">
                        <input
                          type="checkbox"
                          checked={runtime.low_weather_risk_enabled}
                          onChange={(e) =>
                            setRuntime({ ...runtime, low_weather_risk_enabled: e.target.checked })
                          }
                          className="accent-emerald-500"
                        />
                        启用低温盘气象风控
                      </label>
                      <label className="inline-flex items-center gap-2 text-sky-300">
                        <input
                          type="checkbox"
                          checked={runtime.low_weather_timing_risk_enabled}
                          onChange={(e) =>
                            setRuntime({
                              ...runtime,
                              low_weather_timing_risk_enabled: e.target.checked,
                            })
                          }
                          className="accent-sky-500"
                        />
                        启用日落/晨间时序风控
                      </label>
                    </div>

                    <div className="grid grid-cols-2 sm:grid-cols-3 gap-2.5">
                      <div>
                        <label className="block text-slate-400 mb-1">风控动作</label>
                        <select
                          value={runtime.low_weather_risk_action}
                          onChange={(e) =>
                            setRuntime({
                              ...runtime,
                              low_weather_risk_action: e.target.value as WeatherRiskAction,
                            })
                          }
                          className="w-full rounded border border-slate-700 bg-slate-950 px-2 py-1 text-slate-100"
                        >
                          <option value="prohibit">禁止买入</option>
                          <option value="limit_amount">限额买入</option>
                        </select>
                      </div>
                      <div>
                        <label className="block text-slate-400 mb-1">限额上限 (USDC)</label>
                        <input
                          type="number"
                          step="0.5"
                          value={runtime.low_weather_risk_max_amount}
                          onChange={(e) =>
                            setRuntime({ ...runtime, low_weather_risk_max_amount: e.target.value })
                          }
                          className="w-full rounded border border-slate-700 bg-slate-950 px-2 py-1 font-mono text-slate-100"
                        />
                      </div>
                      <div>
                        <label className="block text-slate-400 mb-1">日落后延后 (分钟)</label>
                        <input
                          type="number"
                          value={runtime.low_weather_timing_sunset_delay_minutes}
                          onChange={(e) =>
                            setRuntime({
                              ...runtime,
                              low_weather_timing_sunset_delay_minutes: Number(e.target.value),
                            })
                          }
                          className="w-full rounded border border-slate-700 bg-slate-950 px-2 py-1 font-mono text-slate-100"
                        />
                      </div>
                    </div>
                  </div>
                </div>
              )}

              {/* 高级增强开关（默认关闭，收纳 METAR 硬门控与 Position Guardian 止损） */}
              <div className="rounded-lg border border-amber-500/30 bg-amber-950/15 overflow-hidden">
                <button
                  type="button"
                  onClick={() => setAdvancedOpen((v) => !v)}
                  className="w-full flex items-center justify-between px-3 py-2 text-xs font-semibold text-amber-300"
                >
                  <span className="flex items-center gap-1.5">
                    <ShieldAlert className="h-4 w-4" />
                    高级增强开关（Weabot 2.0 扩展，默认关闭以贴合原版行为）
                  </span>
                  {advancedOpen ? <ChevronUp className="h-4 w-4" /> : <ChevronDown className="h-4 w-4" />}
                </button>
                {advancedOpen && (
                  <div className="p-3 pt-1 space-y-2.5 border-t border-amber-500/20">
                    <label className="flex items-center justify-between text-slate-200">
                      <span>METAR 实测硬门控（强制要求最新 METAR 且实测降温回落 1°C/2°F）</span>
                      <input
                        type="checkbox"
                        checked={runtime.metar_hard_gate_enabled}
                        onChange={(e) =>
                          setRuntime({ ...runtime, metar_hard_gate_enabled: e.target.checked })
                        }
                        className="accent-amber-500"
                      />
                    </label>
                    <label className="flex items-center justify-between text-slate-200">
                      <span>仅叠加 METAR 实测超温拦截（不强制要求降温回落）</span>
                      <input
                        type="checkbox"
                        checked={runtime.metar_breach_guard_enabled}
                        onChange={(e) =>
                          setRuntime({ ...runtime, metar_breach_guard_enabled: e.target.checked })
                        }
                        className="accent-amber-500"
                      />
                    </label>
                    <div className="flex items-center justify-between text-slate-200">
                      <span>持续倒计时器算法</span>
                      <select
                        value={runtime.sustain_timer_mode}
                        onChange={(e) =>
                          setRuntime({
                            ...runtime,
                            sustain_timer_mode: e.target.value as 'debounce_8s' | 'duty_cycle',
                          })
                        }
                        className="rounded border border-slate-700 bg-slate-950 px-2 py-1 text-slate-100"
                      >
                        <option value="debounce_8s">原版 8s 防抖连续计时 (默认)</option>
                        <option value="duty_cycle">滚动占空比计时 (Weabot 2.0)</option>
                      </select>
                    </div>
                    <div className="pt-2 border-t border-slate-800 space-y-2">
                      <label className="flex items-center justify-between text-rose-300 font-semibold">
                        <span>Position Guardian 自动市价止损（高风险，默认关闭）</span>
                        <input
                          type="checkbox"
                          checked={runtime.guardian_enabled}
                          onChange={(e) =>
                            setRuntime({ ...runtime, guardian_enabled: e.target.checked })
                          }
                          className="accent-rose-500"
                        />
                      </label>
                      {runtime.guardian_enabled && (
                        <div className="grid grid-cols-3 gap-2">
                          <div>
                            <label className="block text-[10px] text-slate-400">上界温度缓冲 °C</label>
                            <input
                              type="number"
                              step="0.1"
                              value={runtime.stop_loss_temp_buffer_c}
                              onChange={(e) =>
                                setRuntime({ ...runtime, stop_loss_temp_buffer_c: e.target.value })
                              }
                              className="w-full rounded border border-slate-700 bg-slate-950 px-2 py-1 font-mono text-slate-100"
                            />
                          </div>
                          <div>
                            <label className="block text-[10px] text-slate-400">邻档买一触发线</label>
                            <input
                              type="number"
                              step="0.05"
                              value={runtime.stop_loss_higher_bid_trigger}
                              onChange={(e) =>
                                setRuntime({
                                  ...runtime,
                                  stop_loss_higher_bid_trigger: e.target.value,
                                })
                              }
                              className="w-full rounded border border-slate-700 bg-slate-950 px-2 py-1 font-mono text-slate-100"
                            />
                          </div>
                          <div>
                            <label className="block text-[10px] text-slate-400">回撤比例线</label>
                            <input
                              type="number"
                              step="0.02"
                              value={runtime.stop_loss_price_ratio}
                              onChange={(e) =>
                                setRuntime({ ...runtime, stop_loss_price_ratio: e.target.value })
                              }
                              className="w-full rounded border border-slate-700 bg-slate-950 px-2 py-1 font-mono text-slate-100"
                            />
                          </div>
                        </div>
                      )}
                    </div>
                  </div>
                )}
              </div>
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
                  <div className="text-[11px] text-cyan-300 mt-0.5">{typeLabel(s.strategy_type)}</div>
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
                  区间: {s.min_price}~{s.max_price}
                </span>
                <span>
                  点差: {s.min_spread}~{s.max_spread}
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
