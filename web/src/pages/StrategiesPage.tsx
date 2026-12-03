import React, { useEffect, useState } from 'react';
import { Plus, Power, Save, Shield, Trash2 } from 'lucide-react';
import type { RuntimeSettings, StrategyConfig, StrategyType } from '../types/api';
import { api } from '../lib/apiClient';

interface StrategiesPageProps {
  onNotify: (msg: string, isError?: boolean) => void;
}

const EMPTY_FORM: StrategyConfig = {
  id: '',
  name: 'Custom NOAA Strategy',
  strategy_type: 'tail_market_taker',
  enabled: true,
  market_category: 'highest',
  order_amount_usdc: '5',
  min_price: '0.96',
  max_price: '0.99',
  max_spread: '0.02',
  min_ask_depth_usdc: '5',
  min_bid_depth_usdc: '10',
  min_net_ev_per_usdc: '0.002',
  sustain_seconds: 900,
  duty_cycle_ratio: '0.95',
  taker_order_type: 'IOC',
  post_only: true,
  limit_timeout_seconds: 60,
  min_bid2_support: '0.93',
  min_bid2_depth_usdc: '5',
  reprice_policy: 'REPRICE_BEST_BID',
  flash_window_seconds: 2.0,
  flash_drop_threshold: '0.18',
  flash_target_side: 'BOTH',
};

export const StrategiesPage: React.FC<StrategiesPageProps> = ({ onNotify }) => {
  const [strategies, setStrategies] = useState<StrategyConfig[]>([]);
  const [runtime, setRuntime] = useState<RuntimeSettings | null>(null);
  const [form, setForm] = useState<StrategyConfig>(EMPTY_FORM);
  const [saving, setSaving] = useState(false);

  const load = async () => {
    try {
      const [sRes, cfgRes] = await Promise.all([api.strategies(), api.settings()]);
      setStrategies(sRes.strategies);
      setRuntime(cfgRes.runtime);
    } catch (e) {
      onNotify(e instanceof Error ? e.message : 'Failed to load strategies', true);
    }
  };

  useEffect(() => {
    void load();
  }, []);

  const handleToggle = async (id: string) => {
    try {
      const res = await api.toggleStrategy(id);
      setStrategies((prev) => prev.map((s) => (s.id === id ? res.strategy : s)));
      onNotify(`Strategy ${res.strategy.name} ${res.strategy.enabled ? 'enabled' : 'paused'}`);
    } catch (e) {
      onNotify(e instanceof Error ? e.message : 'Toggle failed', true);
    }
  };

  const handleDelete = async (id: string) => {
    try {
      await api.deleteStrategy(id);
      setStrategies((prev) => prev.filter((s) => s.id !== id));
      onNotify('Strategy deleted');
    } catch (e) {
      onNotify(e instanceof Error ? e.message : 'Delete failed', true);
    }
  };

  const handleSaveStrategy = async (e: React.FormEvent) => {
    e.preventDefault();
    setSaving(true);
    try {
      if (form.id) {
        const res = await api.updateStrategy(form.id, form);
        setStrategies((prev) => prev.map((s) => (s.id === form.id ? res.strategy : s)));
        onNotify(`Updated strategy: ${res.strategy.name}`);
      } else {
        const payload = { ...form, id: `strat_${Date.now()}` };
        const res = await api.createStrategy(payload);
        setStrategies((prev) => [...prev, res.strategy]);
        onNotify(`Created strategy: ${res.strategy.name}`);
      }
      setForm(EMPTY_FORM);
    } catch (err) {
      onNotify(err instanceof Error ? err.message : 'Invalid strategy parameters', true);
    } finally {
      setSaving(false);
    }
  };

  const handleSaveGuardian = async () => {
    if (!runtime) return;
    try {
      const res = await api.updateSettings({
        guardian_enabled: runtime.guardian_enabled,
        stop_loss_temp_buffer_c: runtime.stop_loss_temp_buffer_c,
        stop_loss_higher_bid_trigger: runtime.stop_loss_higher_bid_trigger,
        stop_loss_price_ratio: runtime.stop_loss_price_ratio,
        reflow_enabled: runtime.reflow_enabled,
        reflow_min_bid: runtime.reflow_min_bid,
      });
      setRuntime(res.runtime);
      onNotify('Position Guardian & Reflow parameters saved');
    } catch (e) {
      onNotify(e instanceof Error ? e.message : 'Failed to save guardian settings', true);
    }
  };

  return (
    <div className="space-y-6">
      <div className="grid grid-cols-1 xl:grid-cols-12 gap-6">
        {/* Existing Strategies */}
        <div className="xl:col-span-7 space-y-3">
          <h2 className="text-sm font-semibold text-slate-100">Configured Strategies ({strategies.length})</h2>
          {strategies.map((s) => (
            <div
              key={s.id}
              className="rounded-xl border border-slate-800 bg-slate-900/60 p-4 flex flex-col sm:flex-row sm:items-center justify-between gap-3"
            >
              <div className="space-y-1">
                <div className="flex items-center gap-2">
                  <span className="text-sm font-semibold text-slate-100">{s.name}</span>
                  <span className="rounded bg-slate-800 px-1.5 py-0.5 text-[10px] font-mono text-sky-300">
                    {s.strategy_type}
                  </span>
                  <span className="rounded bg-slate-800 px-1.5 py-0.5 text-[10px] font-mono text-slate-300">
                    {s.market_category}
                  </span>
                </div>
                <div className="text-xs font-mono text-slate-400">
                  Amount: ${s.order_amount_usdc} · Price: [{s.min_price}, {s.max_price}] · MaxSpr:{' '}
                  {s.max_spread} · Sustain: {s.sustain_seconds}s (duty {s.duty_cycle_ratio})
                </div>
              </div>

              <div className="flex items-center gap-2 shrink-0">
                <button
                  onClick={() => setForm(s)}
                  className="rounded-lg border border-slate-700 bg-slate-800 hover:bg-slate-700 px-2.5 py-1.5 text-xs text-slate-200"
                >
                  Edit
                </button>
                <button
                  onClick={() => void handleToggle(s.id)}
                  className={`flex items-center gap-1 rounded-lg px-2.5 py-1.5 text-xs font-medium ${
                    s.enabled
                      ? 'bg-emerald-600/20 border border-emerald-500/40 text-emerald-300'
                      : 'bg-slate-800 border border-slate-700 text-slate-400'
                  }`}
                >
                  <Power className="h-3.5 w-3.5" />
                  {s.enabled ? 'ON' : 'OFF'}
                </button>
                <button
                  onClick={() => void handleDelete(s.id)}
                  className="rounded-lg border border-rose-500/30 bg-rose-500/10 hover:bg-rose-500/20 p-1.5 text-rose-300"
                >
                  <Trash2 className="h-3.5 w-3.5" />
                </button>
              </div>
            </div>
          ))}
        </div>

        {/* Create / Edit Strategy Form */}
        <form
          onSubmit={handleSaveStrategy}
          className="xl:col-span-5 rounded-xl border border-slate-800 bg-slate-900/70 p-4 space-y-3 h-fit"
        >
          <div className="flex items-center justify-between">
            <h3 className="text-sm font-semibold text-slate-100 flex items-center gap-1.5">
              <Plus className="h-4 w-4 text-emerald-400" />
              {form.id ? `Edit: ${form.name}` : 'Create Strategy'}
            </h3>
            {form.id && (
              <button
                type="button"
                onClick={() => setForm(EMPTY_FORM)}
                className="text-xs text-slate-400 hover:text-slate-200"
              >
                Reset
              </button>
            )}
          </div>

          <div className="grid grid-cols-2 gap-3 text-xs">
            <div className="col-span-2">
              <label className="block text-slate-400 mb-1">Strategy Name</label>
              <input
                value={form.name}
                onChange={(e) => setForm({ ...form, name: e.target.value })}
                className="w-full rounded-lg border border-slate-700 bg-slate-950 px-2.5 py-1.5 text-slate-100"
              />
            </div>

            <div>
              <label className="block text-slate-400 mb-1">Type</label>
              <select
                value={form.strategy_type}
                onChange={(e) => setForm({ ...form, strategy_type: e.target.value as StrategyType })}
                className="w-full rounded-lg border border-slate-700 bg-slate-950 px-2.5 py-1.5 text-slate-100"
              >
                <option value="tail_market_taker">tail_market_taker</option>
                <option value="tail_limit_maker">tail_limit_maker</option>
                <option value="low_temp_no">low_temp_no</option>
                <option value="flash_dislocation">flash_dislocation</option>
              </select>
            </div>

            <div>
              <label className="block text-slate-400 mb-1">Category</label>
              <select
                value={form.market_category}
                onChange={(e) =>
                  setForm({ ...form, market_category: e.target.value as 'highest' | 'lowest' | 'both' })
                }
                className="w-full rounded-lg border border-slate-700 bg-slate-950 px-2.5 py-1.5 text-slate-100"
              >
                <option value="highest">highest</option>
                <option value="lowest">lowest</option>
                <option value="both">both</option>
              </select>
            </div>

            <div>
              <label className="block text-slate-400 mb-1">Order Amount (USDC)</label>
              <input
                value={form.order_amount_usdc}
                onChange={(e) => setForm({ ...form, order_amount_usdc: e.target.value })}
                className="w-full rounded-lg border border-slate-700 bg-slate-950 px-2.5 py-1.5 font-mono text-slate-100"
              />
            </div>

            <div>
              <label className="block text-slate-400 mb-1">Sustain Seconds</label>
              <input
                type="number"
                value={form.sustain_seconds}
                onChange={(e) => setForm({ ...form, sustain_seconds: Number(e.target.value) })}
                className="w-full rounded-lg border border-slate-700 bg-slate-950 px-2.5 py-1.5 font-mono text-slate-100"
              />
            </div>

            <div>
              <label className="block text-slate-400 mb-1">Min Price</label>
              <input
                value={form.min_price}
                onChange={(e) => setForm({ ...form, min_price: e.target.value })}
                className="w-full rounded-lg border border-slate-700 bg-slate-950 px-2.5 py-1.5 font-mono text-slate-100"
              />
            </div>

            <div>
              <label className="block text-slate-400 mb-1">Max Price</label>
              <input
                value={form.max_price}
                onChange={(e) => setForm({ ...form, max_price: e.target.value })}
                className="w-full rounded-lg border border-slate-700 bg-slate-950 px-2.5 py-1.5 font-mono text-slate-100"
              />
            </div>

            <div>
              <label className="block text-slate-400 mb-1">Max Spread</label>
              <input
                value={form.max_spread}
                onChange={(e) => setForm({ ...form, max_spread: e.target.value })}
                className="w-full rounded-lg border border-slate-700 bg-slate-950 px-2.5 py-1.5 font-mono text-slate-100"
              />
            </div>

            <div>
              <label className="block text-slate-400 mb-1">Min Net EV / USDC</label>
              <input
                value={form.min_net_ev_per_usdc}
                onChange={(e) => setForm({ ...form, min_net_ev_per_usdc: e.target.value })}
                className="w-full rounded-lg border border-slate-700 bg-slate-950 px-2.5 py-1.5 font-mono text-slate-100"
              />
            </div>
          </div>

          <button
            type="submit"
            disabled={saving}
            className="w-full flex items-center justify-center gap-1.5 rounded-lg bg-emerald-600 hover:bg-emerald-500 px-3 py-2 text-xs font-medium text-white"
          >
            <Save className="h-3.5 w-3.5" />
            {saving ? 'Saving...' : form.id ? 'Update Strategy' : 'Create Strategy'}
          </button>
        </form>
      </div>

      {/* Position Guardian & Reflow */}
      {runtime && (
        <div className="rounded-xl border border-slate-800 bg-slate-900/60 p-4 space-y-3">
          <div className="flex items-center justify-between">
            <h2 className="text-sm font-semibold text-slate-100 flex items-center gap-2">
              <Shield className="h-4 w-4 text-emerald-400" />
              Position Guardian (Stop-Loss & 0.998 Binary-Mirrored Reflow)
            </h2>
            <button
              onClick={() => void handleSaveGuardian()}
              className="rounded-lg bg-slate-800 hover:bg-slate-700 border border-slate-700 px-3 py-1.5 text-xs text-slate-100"
            >
              Save Guardian Config
            </button>
          </div>
          <div className="grid grid-cols-2 md:grid-cols-6 gap-3 text-xs">
            <label className="flex items-center gap-2 text-slate-200">
              <input
                type="checkbox"
                checked={runtime.guardian_enabled}
                onChange={(e) => setRuntime({ ...runtime, guardian_enabled: e.target.checked })}
              />
              Stop-Loss Enabled
            </label>
            <div>
              <label className="block text-slate-400 mb-1">Temp Buffer (°C)</label>
              <input
                value={runtime.stop_loss_temp_buffer_c}
                onChange={(e) => setRuntime({ ...runtime, stop_loss_temp_buffer_c: e.target.value })}
                className="w-full rounded border border-slate-700 bg-slate-950 px-2 py-1 font-mono"
              />
            </div>
            <div>
              <label className="block text-slate-400 mb-1">Rival Bid Trigger</label>
              <input
                value={runtime.stop_loss_higher_bid_trigger}
                onChange={(e) => setRuntime({ ...runtime, stop_loss_higher_bid_trigger: e.target.value })}
                className="w-full rounded border border-slate-700 bg-slate-950 px-2 py-1 font-mono"
              />
            </div>
            <div>
              <label className="block text-slate-400 mb-1">Entry Ratio Floor</label>
              <input
                value={runtime.stop_loss_price_ratio}
                onChange={(e) => setRuntime({ ...runtime, stop_loss_price_ratio: e.target.value })}
                className="w-full rounded border border-slate-700 bg-slate-950 px-2 py-1 font-mono"
              />
            </div>
            <label className="flex items-center gap-2 text-slate-200">
              <input
                type="checkbox"
                checked={runtime.reflow_enabled}
                onChange={(e) => setRuntime({ ...runtime, reflow_enabled: e.target.checked })}
              />
              Reflow Enabled
            </label>
            <div>
              <label className="block text-slate-400 mb-1">Reflow Min Bid</label>
              <input
                value={runtime.reflow_min_bid}
                onChange={(e) => setRuntime({ ...runtime, reflow_min_bid: e.target.value })}
                className="w-full rounded border border-slate-700 bg-slate-950 px-2 py-1 font-mono"
              />
            </div>
          </div>
        </div>
      )}
    </div>
  );
};
