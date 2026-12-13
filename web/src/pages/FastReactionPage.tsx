import React, { useEffect, useState } from 'react';
import { Copy, Plus, Radio, Save, Sparkles, Trash2, Zap } from 'lucide-react';
import type { FastReactionStatus, FastReactionTemplate, StrategyConfig } from '../types/api';
import { api } from '../lib/apiClient';
import { ConfirmModal } from '../components/ConfirmModal';

interface FastReactionPageProps {
  fastStatus: FastReactionStatus | null;
  onRefresh: () => void;
  onToast: (msg: string, isError?: boolean) => void;
}

const makeBlankFast = (): StrategyConfig => ({
  name: '迅捷标准平衡 (BUY_NO)',
  strategy_type: 'flash_dislocation',
  enabled: true,
  market_category: 'highest',
  order_size_mode: 'usdc',
  order_amount_usdc: '5',
  order_shares: '10',
  min_price: '0.01',
  max_price: '0.99',
  min_spread: '0.0',
  max_spread: '0.10',
  min_ask_depth_usdc: '5',
  min_bid_depth_usdc: '5',
  min_bid_price_enabled: false,
  min_bid_price: '0.01',
  min_net_ev_per_usdc: '0',
  sustain_seconds: 0,
  duty_cycle_ratio: '0.95',
  taker_order_type: 'IOC',
  bid_solidity_enabled: false,
  max_bid_gap: '0.03',
  min_bid2_entry_price: '0.92',
  min_bid_total_depth_usdc: '10',
  min_bids_count: 2,
  weather_risk_enabled: false,
  disabled_cities: [],
  max_limit_price: '0.985',
  tick_step_mode: 'auto',
  post_only: false,
  strict_maker: false,
  limit_timeout_seconds: 60,
  cancel_on_invalidation: false,
  min_bid2_price_enabled: false,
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
});

export const FastReactionPage: React.FC<FastReactionPageProps> = ({
  fastStatus,
  onRefresh,
  onToast,
}) => {
  const [strategies, setStrategies] = useState<StrategyConfig[]>([]);
  const [localStatus, setLocalStatus] = useState<FastReactionStatus | null>(fastStatus);
  const [form, setForm] = useState<StrategyConfig>(makeBlankFast);
  const [editingId, setEditingId] = useState<string | null>(null);
  const [saving, setSaving] = useState(false);
  const [deleteTarget, setDeleteTarget] = useState<StrategyConfig | null>(null);

  const status = fastStatus ?? localStatus;

  const loadData = async () => {
    try {
      const [sRes, fRes] = await Promise.all([api.strategies(), api.fastReactionStatus()]);
      setStrategies(sRes.strategies.filter((s) => s.strategy_type === 'flash_dislocation'));
      setLocalStatus(fRes);
    } catch (err) {
      onToast(err instanceof Error ? err.message : '加载迅捷下单状态失败', true);
    }
  };

  useEffect(() => {
    void loadData();
  }, []);

  const handleToggleMaster = async () => {
    const next = !(status?.enabled ?? false);
    try {
      const res = await api.toggleFastReaction(next);
      setLocalStatus(res.status);
      onToast(`迅捷下单引擎已${next ? '启动' : '关闭'}`);
      onRefresh();
    } catch (err) {
      onToast(err instanceof Error ? err.message : '切换总开关失败', true);
    }
  };

  const applyTemplate = (tpl: FastReactionTemplate) => {
    setEditingId(null);
    setForm({
      ...makeBlankFast(),
      ...tpl.config,
      name: tpl.name,
      strategy_type: 'flash_dislocation',
      market_category: 'highest',
    });
    onToast(`已套用预设模板「${tpl.name}」，确认参数后点击保存即可生效`);
  };

  const handleSave = async (e: React.FormEvent) => {
    e.preventDefault();
    setSaving(true);
    try {
      const payload: StrategyConfig = {
        ...form,
        strategy_type: 'flash_dislocation',
        market_category: 'highest',
      };
      if (editingId) {
        await api.updateStrategy(editingId, payload);
        onToast('迅捷策略已更新');
      } else {
        await api.createStrategy(payload);
        onToast('迅捷策略已创建');
      }
      setEditingId(null);
      setForm(makeBlankFast());
      await loadData();
      onRefresh();
    } catch (err) {
      onToast(err instanceof Error ? err.message : '保存迅捷策略失败', true);
    } finally {
      setSaving(false);
    }
  };

  const handleDelete = async () => {
    if (!deleteTarget?.id) return;
    try {
      await api.deleteStrategy(deleteTarget.id);
      onToast(`已删除迅捷策略「${deleteTarget.name}」`);
      setDeleteTarget(null);
      await loadData();
    } catch (err) {
      onToast(err instanceof Error ? err.message : '删除失败', true);
    }
  };

  return (
    <div className="space-y-5">
      {/* 顶部控制与 WS 实时遥测栏 */}
      <div className="flex flex-wrap items-center justify-between gap-4 rounded-xl border border-fuchsia-500/35 bg-gradient-to-r from-fuchsia-950/35 via-[#131b2b] to-slate-900 p-4 shadow-lg">
        <div className="flex items-center gap-3">
          <div className="h-10 w-10 rounded-xl bg-fuchsia-500/20 border border-fuchsia-500/40 flex items-center justify-center text-fuchsia-300">
            <Zap className="h-5 w-5" />
          </div>
          <div>
            <div className="flex items-center gap-2">
              <h2 className="text-base font-bold text-slate-100">迅捷下单引擎 (CLOB WebSocket 毫秒级驱动)</h2>
              <span
                className={`rounded-full px-2 py-0.5 text-[11px] font-semibold ${
                  status?.enabled
                    ? 'bg-emerald-500/20 text-emerald-300 border border-emerald-500/40'
                    : 'bg-slate-800 text-slate-400'
                }`}
              >
                {status?.enabled ? '引擎已开启' : '引擎已关闭'}
              </span>
            </div>
            <div className="flex flex-wrap items-center gap-3 mt-1 text-xs font-mono text-slate-400">
              <span className="inline-flex items-center gap-1">
                <Radio
                  className={`h-3.5 w-3.5 ${
                    status?.ws_status === 'CONNECTED' ? 'text-emerald-400 animate-pulse' : 'text-amber-400'
                  }`}
                />
                CLOB WS: {status?.ws_status ?? 'DISCONNECTED'}
              </span>
              <span>盯盘标的: {status?.monitoring_count ?? 0}</span>
              <span>订阅 Token: {status?.subscribed_tokens ?? 0}</span>
              <span>WS Tick 计数: {status?.ws_tick_count ?? 0}</span>
            </div>
          </div>
        </div>

        <button
          onClick={handleToggleMaster}
          className={`rounded-xl px-4 py-2 text-xs font-semibold text-white transition ${
            status?.enabled
              ? 'bg-rose-600 hover:bg-rose-500'
              : 'bg-fuchsia-600 hover:bg-fuchsia-500'
          }`}
        >
          {status?.enabled ? '关闭迅捷引擎' : '启动迅捷引擎'}
        </button>
      </div>

      {/* 一键预设模板 */}
      {status?.templates && status.templates.length > 0 && (
        <div className="rounded-xl border border-slate-800 bg-[#131b2b] p-4 shadow-lg">
          <div className="flex items-center gap-2 text-xs font-semibold text-amber-300 mb-2.5">
            <Sparkles className="h-4 w-4" />
            <span>一键预设策略模板（含 0.95+ 高位回落反弹，点击自动填充下方编辑器）</span>
          </div>
          <div className="grid grid-cols-1 sm:grid-cols-2 lg:grid-cols-3 xl:grid-cols-5 gap-2.5">
            {status.templates.map((tpl) => (
              <button
                key={tpl.key}
                onClick={() => applyTemplate(tpl)}
                className="text-left rounded-lg border border-slate-700/80 hover:border-fuchsia-500/60 bg-slate-950/70 hover:bg-fuchsia-950/20 p-3 transition"
              >
                <div className="text-xs font-semibold text-slate-100">{tpl.name}</div>
                <div className="text-[11px] text-slate-400 mt-1 leading-relaxed">
                  {tpl.description}
                </div>
              </button>
            ))}
          </div>
        </div>
      )}

      {/* 实时阶梯盯盘标的表格 */}
      <div className="rounded-xl border border-slate-800 bg-[#131b2b] p-4 shadow-lg">
        <h3 className="text-sm font-semibold text-slate-100 mb-3">
          实时高温阶梯盯盘标的 ({status?.targets?.length ?? 0})
        </h3>
        <div className="overflow-x-auto">
          <table className="w-full text-left text-xs">
            <thead className="bg-slate-950/70 text-[11px] text-slate-400 border-b border-slate-800">
              <tr>
                <th className="px-3 py-2">城市</th>
                <th className="px-3 py-2">目标日期</th>
                <th className="px-3 py-2">当前盯盘档位</th>
                <th className="px-3 py-2">阶梯进度</th>
                <th className="px-3 py-2">YES 现价</th>
                <th className="px-3 py-2">NO 买价</th>
                <th className="px-3 py-2">窗口最高 / 跌幅</th>
                <th className="px-3 py-2">状态</th>
                <th className="px-3 py-2">说明</th>
              </tr>
            </thead>
            <tbody className="divide-y divide-slate-800/60 font-mono text-[11px]">
              {(status?.targets ?? []).length === 0 ? (
                <tr>
                  <td colSpan={9} className="px-3 py-6 text-center text-slate-500 font-sans">
                    当前暂无高温盘盯盘标的（开启迅捷引擎并启用至少 1 条迅捷策略后自动同步）
                  </td>
                </tr>
              ) : (
                status!.targets.map((t) => (
                  <tr key={t.event_id} className="hover:bg-slate-900/50">
                    <td className="px-3 py-2 font-sans font-semibold text-slate-100">{t.city}</td>
                    <td className="px-3 py-2 text-slate-400">{t.target_date}</td>
                    <td className="px-3 py-2 text-cyan-300 font-semibold">{t.bucket_label}</td>
                    <td className="px-3 py-2 text-slate-400">
                      {t.active_index + 1} / {t.ladder_size}
                    </td>
                    <td className="px-3 py-2 text-emerald-300">{t.yes_price}</td>
                    <td className="px-3 py-2 text-rose-300">{t.no_price}</td>
                    <td className="px-3 py-2 text-amber-300">
                      {t.window_max_price} / -{t.last_drop}
                    </td>
                    <td className="px-3 py-2 font-sans">
                      <span
                        className={`rounded px-1.5 py-0.5 text-[10px] font-semibold ${
                          t.rebound_stage === 'HOLD_CONFIRM'
                            ? 'bg-cyan-500/20 text-cyan-300'
                            : t.rebound_stage === 'SEEKING_BOTTOM'
                            ? 'bg-amber-500/20 text-amber-300'
                            : t.status === 'MONITORING'
                            ? 'bg-emerald-500/20 text-emerald-300'
                            : t.status === 'TRIGGERED'
                            ? 'bg-fuchsia-500/20 text-fuchsia-300'
                            : t.status === 'RELEASED'
                            ? 'bg-amber-500/20 text-amber-300'
                            : 'bg-slate-800 text-slate-400'
                        }`}
                      >
                        {t.rebound_stage === 'HOLD_CONFIRM'
                          ? '反弹企稳'
                          : t.rebound_stage === 'SEEKING_BOTTOM'
                          ? '寻底中'
                          : t.status}
                      </span>
                    </td>
                    <td className="px-3 py-2 font-sans text-slate-400">{t.status_reason}</td>
                  </tr>
                ))
              )}
            </tbody>
          </table>
        </div>
      </div>

      {/* 下半部：迅捷策略编辑器 + 策略卡片 */}
      <div className="grid grid-cols-1 lg:grid-cols-12 gap-5">
        <form
          onSubmit={handleSave}
          className="lg:col-span-6 rounded-xl border border-slate-800 bg-[#131b2b] p-4 shadow-lg space-y-3 text-xs"
        >
          <div className="flex items-center justify-between">
            <h3 className="text-sm font-semibold text-slate-100 flex items-center gap-1.5">
              <Plus className="h-4 w-4 text-fuchsia-400" />
              {editingId ? '编辑迅捷策略' : '创建迅捷下单策略'}
            </h3>
            {editingId && (
              <button
                type="button"
                onClick={() => {
                  setEditingId(null);
                  setForm(makeBlankFast());
                }}
                className="text-slate-400 underline"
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
              <label className="block text-slate-400 mb-1">方向模式</label>
              <select
                value={form.flash_target_side}
                onChange={(e) =>
                  setForm({
                    ...form,
                    flash_target_side: e.target.value as 'BUY_NO' | 'BUY_YES' | 'BOTH',
                  })
                }
                className="w-full rounded-lg border border-slate-700 bg-slate-950 px-2.5 py-1.5 text-slate-100"
              >
                <option value="BUY_NO">闪崩顺势追空 (BUY_NO · 豁免气象)</option>
                <option value="BUY_YES">假摔反弹抄底 (BUY_YES · 5重防护)</option>
                <option value="BOTH">双向捕捉 (BOTH · 追空 + 抄底)</option>
              </select>
            </div>
            <div>
              <label className="block text-slate-400 mb-1">盯盘触发价 (YES &gt;=)</label>
              <input
                type="number"
                step="0.01"
                value={form.fast_trigger_price}
                onChange={(e) => setForm({ ...form, fast_trigger_price: e.target.value })}
                className="w-full rounded-lg border border-slate-700 bg-slate-950 px-2.5 py-1.5 font-mono text-slate-100"
              />
            </div>
            <div>
              <label className="block text-slate-400 mb-1">高价释放上限 (YES &gt;=)</label>
              <input
                type="number"
                step="0.005"
                value={form.fast_max_price_release}
                onChange={(e) => setForm({ ...form, fast_max_price_release: e.target.value })}
                className="w-full rounded-lg border border-slate-700 bg-slate-950 px-2.5 py-1.5 font-mono text-slate-100"
              />
            </div>
            <div>
              <label className="block text-slate-400 mb-1">滑窗时间 (秒)</label>
              <input
                type="number"
                step="0.1"
                min="0.2"
                value={form.flash_window_seconds}
                onChange={(e) => setForm({ ...form, flash_window_seconds: Number(e.target.value) })}
                className="w-full rounded-lg border border-slate-700 bg-slate-950 px-2.5 py-1.5 font-mono text-slate-100"
              />
            </div>
            <div>
              <label className="block text-slate-400 mb-1">触发跌幅阈值 (Drop &gt;=)</label>
              <input
                type="number"
                step="0.01"
                value={form.flash_drop_threshold}
                onChange={(e) => setForm({ ...form, flash_drop_threshold: e.target.value })}
                className="w-full rounded-lg border border-slate-700 bg-slate-950 px-2.5 py-1.5 font-mono text-slate-100"
              />
            </div>
            <div>
              <label className="block text-slate-400 mb-1">下单量模式</label>
              <select
                value={form.order_size_mode}
                onChange={(e) =>
                  setForm({
                    ...form,
                    order_size_mode: e.target.value as 'usdc' | 'shares',
                  })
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
                <label className="block text-slate-400 mb-1">单笔份额 (Shares · 最小5股)</label>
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
              <label className="block text-slate-400 mb-1">超时退订时间 (秒)</label>
              <input
                type="number"
                value={form.fast_timeout_release_seconds}
                onChange={(e) =>
                  setForm({ ...form, fast_timeout_release_seconds: Number(e.target.value) })
                }
                className="w-full rounded-lg border border-slate-700 bg-slate-950 px-2.5 py-1.5 font-mono text-slate-100"
              />
            </div>
            <div>
              <label className="block text-slate-400 mb-1">市价成交方式</label>
              <select
                value={form.taker_order_type}
                onChange={(e) =>
                  setForm({
                    ...form,
                    taker_order_type: e.target.value as 'IOC' | 'FOK',
                  })
                }
                className="w-full rounded-lg border border-slate-700 bg-slate-950 px-2.5 py-1.5 text-slate-100"
              >
                <option value="IOC">IOC (部分成交，余单立撤)</option>
                <option value="FOK">FOK (全部成交，否则取消)</option>
              </select>
            </div>
          </div>

          {(form.flash_target_side === 'BUY_NO' || form.flash_target_side === 'BOTH') && (
            <div className="rounded-lg border border-rose-500/30 bg-slate-950/60 p-3">
              <label className="block text-slate-300 mb-1">BUY_NO 最高买入价上限 (防追高)</label>
              <input
                type="number"
                step="0.01"
                value={form.fast_no_max_price}
                onChange={(e) => setForm({ ...form, fast_no_max_price: e.target.value })}
                className="w-48 rounded border border-slate-700 bg-slate-950 px-2.5 py-1.5 font-mono text-slate-100"
              />
            </div>
          )}

          {(form.flash_target_side === 'BUY_YES' || form.flash_target_side === 'BOTH') && (
            <div className="rounded-lg border border-emerald-500/30 bg-slate-950/60 p-3 space-y-2.5">
              <div className="text-[11px] font-semibold text-emerald-300">
                BUY_YES 高位回落反弹状态机 &amp; 全维度安全防护
              </div>
              <div className="grid grid-cols-2 sm:grid-cols-4 gap-2">
                <div>
                  <label className="block text-[10px] text-slate-400">YES 最低价</label>
                  <input
                    type="number"
                    step="0.01"
                    value={form.fast_yes_min_price}
                    onChange={(e) => setForm({ ...form, fast_yes_min_price: e.target.value })}
                    className="w-full rounded border border-slate-700 bg-slate-950 px-2 py-1 font-mono text-slate-100"
                  />
                </div>
                <div>
                  <label className="block text-[10px] text-slate-400">YES 最高价</label>
                  <input
                    type="number"
                    step="0.01"
                    value={form.fast_yes_max_price}
                    onChange={(e) => setForm({ ...form, fast_yes_max_price: e.target.value })}
                    className="w-full rounded border border-slate-700 bg-slate-950 px-2 py-1 font-mono text-slate-100"
                  />
                </div>
                <div>
                  <label className="block text-[10px] text-slate-400">最小反弹幅度 (0=关)</label>
                  <input
                    type="number"
                    step="0.01"
                    min="0"
                    value={form.rebound_min_rise ?? '0'}
                    onChange={(e) => setForm({ ...form, rebound_min_rise: e.target.value })}
                    className="w-full rounded border border-slate-700 bg-slate-950 px-2 py-1 font-mono text-slate-100"
                  />
                </div>
                <div>
                  <label className="block text-[10px] text-slate-400">反弹企稳 (秒)</label>
                  <input
                    type="number"
                    step="0.1"
                    min="0"
                    value={form.rebound_confirm_seconds}
                    onChange={(e) =>
                      setForm({ ...form, rebound_confirm_seconds: Number(e.target.value) })
                    }
                    className="w-full rounded border border-slate-700 bg-slate-950 px-2 py-1 font-mono text-slate-100"
                  />
                </div>
                <div>
                  <label className="block text-[10px] text-slate-400">寻底超时 (秒)</label>
                  <input
                    type="number"
                    step="5"
                    min="1"
                    value={form.rebound_watch_timeout_seconds ?? 60}
                    onChange={(e) =>
                      setForm({ ...form, rebound_watch_timeout_seconds: Number(e.target.value) })
                    }
                    className="w-full rounded border border-slate-700 bg-slate-950 px-2 py-1 font-mono text-slate-100"
                  />
                </div>
                <div>
                  <label className="block text-[10px] text-slate-400">最大点差 (0=关)</label>
                  <input
                    type="number"
                    step="0.01"
                    min="0"
                    value={form.rebound_max_spread ?? '0'}
                    onChange={(e) => setForm({ ...form, rebound_max_spread: e.target.value })}
                    className="w-full rounded border border-slate-700 bg-slate-950 px-2 py-1 font-mono text-slate-100"
                  />
                </div>
                <div>
                  <label className="block text-[10px] text-slate-400">买盘托底 ($)</label>
                  <input
                    type="number"
                    step="1"
                    min="0"
                    value={form.rebound_min_bid_depth_usdc ?? '0'}
                    onChange={(e) =>
                      setForm({ ...form, rebound_min_bid_depth_usdc: e.target.value })
                    }
                    className="w-full rounded border border-slate-700 bg-slate-950 px-2 py-1 font-mono text-slate-100"
                  />
                </div>
                <div>
                  <label className="block text-[10px] text-slate-400">竞争档上限 (0=关)</label>
                  <input
                    type="number"
                    step="0.01"
                    min="0"
                    value={form.rebound_rival_max_bid ?? '0'}
                    onChange={(e) => setForm({ ...form, rebound_rival_max_bid: e.target.value })}
                    className="w-full rounded border border-slate-700 bg-slate-950 px-2 py-1 font-mono text-slate-100"
                  />
                </div>
                <div>
                  <label className="block text-[10px] text-slate-400">上限缓冲 (°C)</label>
                  <input
                    type="number"
                    step="0.1"
                    min="0"
                    value={form.rebound_upper_temp_buffer_c ?? '0'}
                    onChange={(e) =>
                      setForm({ ...form, rebound_upper_temp_buffer_c: e.target.value })
                    }
                    className="w-full rounded border border-slate-700 bg-slate-950 px-2 py-1 font-mono text-slate-100"
                  />
                </div>
                <div>
                  <label className="block text-[10px] text-slate-400">最大温差 (°C)</label>
                  <input
                    type="number"
                    step="0.1"
                    value={form.safety_temp_gap}
                    onChange={(e) => setForm({ ...form, safety_temp_gap: e.target.value })}
                    className="w-full rounded border border-slate-700 bg-slate-950 px-2 py-1 font-mono text-slate-100"
                  />
                </div>
              </div>
              <div className="flex flex-wrap gap-4 text-slate-300">
                <label className="inline-flex items-center gap-1.5">
                  <input
                    type="checkbox"
                    checked={form.safety_weather_check}
                    onChange={(e) => setForm({ ...form, safety_weather_check: e.target.checked })}
                  />
                  启用降雨/雷暴拦截
                </label>
                <label className="inline-flex items-center gap-1.5">
                  <input
                    type="checkbox"
                    checked={form.safety_peak_time_check}
                    onChange={(e) => setForm({ ...form, safety_peak_time_check: e.target.checked })}
                  />
                  达峰后禁止抄底 (金牌豁免除外)
                </label>
                <label className="inline-flex items-center gap-1.5">
                  <input
                    type="checkbox"
                    checked={form.rebound_allow_post_peak_in_bucket ?? false}
                    onChange={(e) =>
                      setForm({ ...form, rebound_allow_post_peak_in_bucket: e.target.checked })
                    }
                  />
                  过峰且实测落档内放行
                </label>
                <label className="inline-flex items-center gap-1.5">
                  <input
                    type="checkbox"
                    checked={form.rebound_require_fresh_metar ?? false}
                    onChange={(e) =>
                      setForm({ ...form, rebound_require_fresh_metar: e.target.checked })
                    }
                  />
                  强制新鲜 METAR 实测
                </label>
              </div>
            </div>
          )}

          <button
            type="submit"
            disabled={saving}
            className="w-full inline-flex items-center justify-center gap-1.5 rounded-lg bg-fuchsia-600 hover:bg-fuchsia-500 disabled:opacity-50 py-2 font-semibold text-white"
          >
            <Save className="h-4 w-4" />
            {editingId ? '保存迅捷策略修改' : '添加迅捷策略'}
          </button>
        </form>

        {/* 右侧：迅捷策略卡片 */}
        <div className="lg:col-span-6 space-y-3">
          {strategies.length === 0 ? (
            <div className="rounded-xl border border-slate-800 bg-[#131b2b] p-8 text-center text-xs text-slate-500">
              尚未创建迅捷策略，可点击上方 4 套模板一键填充创建
            </div>
          ) : (
            strategies.map((s) => (
              <div
                key={s.id}
                className={`rounded-xl border p-4 text-xs space-y-2 ${
                  s.enabled
                    ? 'border-fuchsia-500/40 bg-[#131b2b]'
                    : 'border-slate-800 bg-[#131b2b]/60 opacity-70'
                }`}
              >
                <div className="flex items-center justify-between">
                  <div>
                    <span className="font-semibold text-slate-100">{s.name}</span>
                    <span
                      className={`ml-2 rounded px-1.5 py-0.5 text-[10px] font-bold ${
                        s.flash_target_side === 'BUY_NO'
                          ? 'bg-rose-500/20 text-rose-300'
                          : s.flash_target_side === 'BOTH'
                          ? 'bg-fuchsia-500/20 text-fuchsia-300'
                          : 'bg-emerald-500/20 text-emerald-300'
                      }`}
                    >
                      {s.flash_target_side}
                    </span>
                  </div>
                  <button
                    onClick={async () => {
                      if (!s.id) return;
                      try {
                        await api.toggleStrategy(s.id);
                        onToast(`迅捷策略「${s.name}」已${s.enabled ? '停用' : '启用'}`);
                        await loadData();
                        onRefresh();
                      } catch (err) {
                        onToast(err instanceof Error ? err.message : '切换迅捷策略状态失败', true);
                      }
                    }}
                    className={`rounded-full px-2.5 py-0.5 text-[11px] font-medium ${
                      s.enabled
                        ? 'bg-emerald-500/20 text-emerald-300 border border-emerald-500/40'
                        : 'bg-slate-800 text-slate-400'
                    }`}
                  >
                    {s.enabled ? '已启用' : '已停用'}
                  </button>
                </div>

                <div className="grid grid-cols-3 gap-1.5 font-mono text-[11px] text-slate-300">
                  <span>盯盘 &gt;={s.fast_trigger_price}</span>
                  <span>
                    {s.flash_window_seconds}s 跌 &gt;={s.flash_drop_threshold}
                  </span>
                  <span>
                    {s.order_size_mode === 'shares'
                      ? `份额 ${s.order_shares} 股`
                      : `金额 $${s.order_amount_usdc}`}
                  </span>
                </div>
                {(s.flash_target_side === 'BUY_YES' || s.flash_target_side === 'BOTH') &&
                  Number(s.rebound_min_rise ?? 0) > 0 && (
                    <div className="flex flex-wrap gap-2 font-mono text-[10px] text-emerald-300/90">
                      <span>区间 {s.fast_yes_min_price}~{s.fast_yes_max_price}</span>
                      <span>反弹 &gt;=+{s.rebound_min_rise}</span>
                      <span>企稳 {s.rebound_confirm_seconds}s</span>
                      {Number(s.rebound_rival_max_bid ?? 0) > 0 && (
                        <span>竞争档 &lt;{s.rebound_rival_max_bid}</span>
                      )}
                    </div>
                  )}

                <div className="flex justify-end gap-1.5 pt-2 border-t border-slate-800">
                  <button
                    onClick={() => {
                      setEditingId(s.id ?? null);
                      setForm({ ...makeBlankFast(), ...s });
                    }}
                    className="rounded border border-slate-700 bg-slate-800 px-2.5 py-1 text-[11px] text-slate-200"
                  >
                    编辑
                  </button>
                  <button
                    onClick={async () => {
                      if (!s.id) return;
                      try {
                        await api.cloneStrategy(s.id);
                        onToast(`已克隆「${s.name}」`);
                        await loadData();
                      } catch (err) {
                        onToast(err instanceof Error ? err.message : '克隆迅捷策略失败', true);
                      }
                    }}
                    className="inline-flex items-center gap-1 rounded border border-cyan-500/30 bg-cyan-500/10 px-2 py-1 text-[11px] text-cyan-300"
                  >
                    <Copy className="h-3 w-3" />
                    克隆
                  </button>
                  <button
                    onClick={() => setDeleteTarget(s)}
                    className="inline-flex items-center gap-1 rounded border border-rose-500/30 bg-rose-500/10 px-2 py-1 text-[11px] text-rose-300"
                  >
                    <Trash2 className="h-3 w-3" />
                    删除
                  </button>
                </div>
              </div>
            ))
          )}
        </div>
      </div>

      <ConfirmModal
        open={deleteTarget !== null}
        title="确认删除迅捷策略"
        description={`确认删除迅捷策略「${deleteTarget?.name ?? ''}」？`}
        confirmLabel="确认删除"
        onConfirm={handleDelete}
        onCancel={() => setDeleteTarget(null)}
      />
    </div>
  );
};
