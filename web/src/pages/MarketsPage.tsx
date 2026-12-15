import React, { useMemo, useState } from 'react';
import {
  Ban,
  CheckCircle2,
  CloudRain,
  LineChart,
  RefreshCw,
  Search,
  ShoppingCart,
  XCircle,
} from 'lucide-react';
import type { MarketBucketView, MarketEventView } from '../types/api';
import { api } from '../lib/apiClient';
import { CountdownBar } from '../components/CountdownBar';
import { ConfirmModal } from '../components/ConfirmModal';

interface MarketsPageProps {
  events: MarketEventView[];
  signerReady: boolean;
  serverOffsetSec: number;
  onRefresh: () => void;
  onJumpToWeather: (city: string) => void;
  onToast: (msg: string, isError?: boolean) => void;
}

type FilterMode =
  | 'all'
  | 'highest'
  | 'lowest'
  | 'timing'
  | 'past_peak'
  | 'high_price'
  | 'tradable'
  | 'observe';

export const MarketsPage: React.FC<MarketsPageProps> = ({
  events,
  signerReady,
  serverOffsetSec,
  onRefresh,
  onJumpToWeather,
  onToast,
}) => {
  const [search, setSearch] = useState('');
  const [filter, setFilter] = useState<FilterMode>('all');
  const [buyTarget, setBuyTarget] = useState<{
    ev: MarketEventView;
    bucket: MarketBucketView;
    outcome: 'YES' | 'NO';
    amount: string;
  } | null>(null);
  const [busy, setBusy] = useState(false);

  const filtered = useMemo(() => {
    const q = search.trim().toLowerCase();
    return events.filter((ev) => {
      if (q) {
        const hay = `${ev.city} ${ev.name_cn} ${ev.icao} ${ev.title}`.toLowerCase();
        if (!hay.includes(q)) return false;
      }
      if (filter === 'highest') return ev.category === 'highest';
      if (filter === 'lowest') return ev.category === 'lowest';
      if (filter === 'tradable') return ev.is_tradable;
      if (filter === 'observe') return !ev.is_tradable;
      if (filter === 'past_peak') return Boolean(ev.peak_passed);
      if (filter === 'timing') {
        return ev.markets.some((m) =>
          ['TIMING', 'TRIGGERED', 'COOLDOWN'].includes(m.timer?.status ?? ''),
        );
      }
      if (filter === 'high_price') {
        return ev.markets.some((m) => {
          const a = Number(m.yes_best_ask ?? 0);
          return a >= 0.90 && a <= 0.995;
        });
      }
      return true;
    });
  }, [events, search, filter]);

  const handleToggleCity = async (ev: MarketEventView) => {
    const nextEnabled = !(ev.city_enabled ?? true);
    try {
      await api.toggleCity(ev.city, nextEnabled);
      onToast(`${ev.name_cn || ev.city} 已${nextEnabled ? '恢复允许交易' : '禁用自动交易'}`);
      onRefresh();
    } catch (err) {
      onToast(err instanceof Error ? err.message : '切换城市状态失败', true);
    }
  };

  const handleConfirmManualBuy = async () => {
    if (!buyTarget) return;
    setBusy(true);
    try {
      const res = await api.manualBuy({
        event_id: buyTarget.ev.event_id,
        market_id: buyTarget.bucket.market_id,
        outcome: buyTarget.outcome,
        amount_usdc: buyTarget.amount,
      });
      onToast(`实盘下单已提交：${res.message}`);
      setBuyTarget(null);
      onRefresh();
    } catch (err) {
      onToast(err instanceof Error ? err.message : '手动下单失败', true);
    } finally {
      setBusy(false);
    }
  };

  const renderCondIcon = (ok: boolean | undefined, title: string) => {
    if (ok === undefined) {
      return (
        <span title={title} className="text-slate-600">
          ·
        </span>
      );
    }
    return ok ? (
      <span title={`${title}: 满足`} className="inline-flex">
        <CheckCircle2 className="h-3.5 w-3.5 text-emerald-400" />
      </span>
    ) : (
      <span title={`${title}: 未满足`} className="inline-flex">
        <XCircle className="h-3.5 w-3.5 text-rose-400/80" />
      </span>
    );
  };

  return (
    <div className="space-y-4">
      {/* 搜索与快捷筛选栏 */}
      <div className="flex flex-wrap items-center justify-between gap-3 rounded-xl border border-slate-800 bg-[#131b2b] p-3">
        <div className="relative flex-1 min-w-[200px] max-w-sm">
          <Search className="h-4 w-4 text-slate-500 absolute left-3 top-2.5" />
          <input
            value={search}
            onChange={(e) => setSearch(e.target.value)}
            placeholder="搜索城市 / 中文名 / ICAO / 盘口标题..."
            className="w-full rounded-lg border border-slate-700 bg-slate-950 pl-9 pr-3 py-1.5 text-xs text-slate-100 focus:border-cyan-500 focus:outline-none"
          />
        </div>

        <div className="flex flex-wrap items-center gap-1.5">
          {(
            [
              ['all', `全部 (${events.length})`],
              ['highest', '☀️ 高温盘'],
              ['lowest', '❄️ 低温盘'],
              ['timing', '⏱ 倒计时中'],
              ['past_peak', '✅ 已达峰/谷'],
              ['high_price', '🎯 高价尾盘'],
              ['tradable', '可交易'],
              ['observe', '仅观察'],
            ] as [FilterMode, string][]
          ).map(([k, label]) => (
            <button
              key={k}
              onClick={() => setFilter(k)}
              className={`rounded-lg px-2.5 py-1 text-xs transition ${
                filter === k
                  ? 'bg-cyan-500/20 text-cyan-300 border border-cyan-500/40 font-medium'
                  : 'bg-slate-900/70 text-slate-400 hover:text-slate-200 border border-slate-800'
              }`}
            >
              {label}
            </button>
          ))}

          <button
            onClick={onRefresh}
            className="ml-1 inline-flex items-center gap-1 rounded-lg border border-slate-700 bg-slate-800 hover:bg-slate-700 px-3 py-1 text-xs text-slate-200"
          >
            <RefreshCw className="h-3.5 w-3.5" />
            刷新
          </button>
        </div>
      </div>

      {/* 事件盘口卡片列表 */}
      {filtered.length === 0 ? (
        <div className="rounded-xl border border-slate-800 bg-[#131b2b] p-10 text-center text-sm text-slate-400">
          当前筛选条件下暂无活跃气温盘口（系统每 2 秒通过 WebSocket 实时同步）
        </div>
      ) : (
        <div className="space-y-4">
          {filtered.map((ev) => {
            const ws = ev.weather_summary;
            const wg = ev.weather_gate;
            const cityEnabled = ev.city_enabled ?? true;

            return (
              <div
                key={ev.event_id}
                className={`rounded-xl border bg-[#131b2b]/95 shadow-lg overflow-hidden ${
                  !cityEnabled
                    ? 'border-rose-500/30 opacity-75'
                    : ev.is_tradable
                    ? 'border-slate-800'
                    : 'border-amber-500/30'
                }`}
              >
                {/* 事件头部信息 */}
                <div className="flex flex-wrap items-center justify-between gap-2 px-4 py-3 bg-slate-900/70 border-b border-slate-800">
                  <div className="flex flex-wrap items-center gap-2">
                    <span
                      className={`rounded-md px-2 py-0.5 text-[11px] font-semibold ${
                        ev.category === 'highest'
                          ? 'bg-orange-500/15 text-orange-300 border border-orange-500/30'
                          : 'bg-sky-500/15 text-sky-300 border border-sky-500/30'
                      }`}
                    >
                      {ev.category === 'highest' ? '☀️ 最高温' : '❄️ 最低温'}
                    </span>
                    <span className="text-sm font-bold text-slate-100">
                      {ev.name_cn ? `${ev.name_cn} (${ev.city})` : ev.city}
                    </span>
                    <span className="text-xs font-mono text-slate-400">{ev.target_date}</span>
                    {ev.local_time && (
                      <span className="text-xs font-mono text-cyan-300/90">
                        当地 {ev.local_time.slice(11)}
                      </span>
                    )}
                    {ev.icao && (
                      <span className="rounded bg-slate-800 px-1.5 py-0.5 text-[11px] font-mono text-slate-300">
                        {ev.icao}
                      </span>
                    )}
                    <span
                      className={`rounded-full px-2 py-0.5 text-[11px] font-medium ${
                        ev.is_tradable
                          ? 'bg-emerald-500/15 text-emerald-300 border border-emerald-500/30'
                          : 'bg-amber-500/15 text-amber-300 border border-amber-500/30'
                      }`}
                      title={ev.observe_only_reason}
                    >
                      {ev.is_tradable ? '可交易' : '仅观察'}
                    </span>
                    <span
                      className={`rounded-full px-2 py-0.5 text-[11px] ${
                        ev.peak_passed
                          ? 'bg-emerald-500/15 text-emerald-300'
                          : 'bg-slate-800 text-slate-400'
                      }`}
                      title={ev.peak_reason}
                    >
                      {ev.peak_passed
                        ? ev.category === 'highest'
                          ? '已达峰'
                          : '已达谷'
                        : ev.category === 'highest'
                        ? '未达峰'
                        : '未达谷'}
                    </span>
                  </div>

                  {/* 气象摘要 + 快捷操作 */}
                  <div className="flex flex-wrap items-center gap-2 text-xs">
                    {ws && (
                      <div className="flex items-center gap-2 rounded-lg bg-slate-950/70 border border-slate-800 px-2.5 py-1 font-mono text-[11px]">
                        <span className="text-slate-300">
                          实况 {ws.current_temp_c ?? '-'}°C
                        </span>
                        {ev.category === 'lowest' ? (
                          <span className="text-sky-300">
                            低 {ws.today_min_c ?? '-'}°C({ws.min_temp_hour ?? '-'}h)
                          </span>
                        ) : (
                          <span className="text-orange-300">
                            高 {ws.today_max_c ?? '-'}°C({ws.max_temp_hour ?? '-'}h)
                          </span>
                        )}
                        <span className="text-sky-300 flex items-center gap-0.5">
                          <CloudRain className="h-3 w-3" />
                          {ws.today_max_precip_prob}%
                        </span>
                        {ev.truth?.latest_temp_int != null && (
                          <span className="text-emerald-300" title={ev.truth.raw_metar}>
                            METAR {ev.truth.latest_temp_int}°
                          </span>
                        )}
                      </div>
                    )}

                    {wg && !wg.can_trade && (
                      <span
                        className="rounded-md bg-rose-500/15 border border-rose-500/40 px-2 py-0.5 text-[11px] text-rose-300"
                        title={wg.reason}
                      >
                        风控拦截: {wg.scenario}
                      </span>
                    )}
                    {wg && wg.ai_exempted && (
                      <span className="rounded-md bg-emerald-500/15 border border-emerald-500/40 px-2 py-0.5 text-[11px] text-emerald-300">
                        AI 豁免放行
                      </span>
                    )}

                    <button
                      onClick={() => onJumpToWeather(ev.city)}
                      className="inline-flex items-center gap-1 rounded-md border border-slate-700 bg-slate-800/80 hover:bg-slate-700 px-2 py-1 text-[11px] text-sky-300"
                    >
                      <LineChart className="h-3 w-3" />
                      查看曲线
                    </button>
                    <button
                      onClick={() => handleToggleCity(ev)}
                      className={`inline-flex items-center gap-1 rounded-md border px-2 py-1 text-[11px] ${
                        cityEnabled
                          ? 'border-rose-500/30 bg-rose-500/10 hover:bg-rose-500/20 text-rose-300'
                          : 'border-emerald-500/30 bg-emerald-500/10 hover:bg-emerald-500/20 text-emerald-300'
                      }`}
                    >
                      <Ban className="h-3 w-3" />
                      {cityEnabled ? '禁用此城' : '启用此城'}
                    </button>
                  </div>
                </div>

                {/* 温度档位行情表 */}
                <div className="overflow-x-auto">
                  <table className="w-full text-left text-xs">
                    <thead className="bg-slate-950/60 text-[11px] text-slate-400 border-b border-slate-800/80">
                      <tr>
                        <th className="px-3 py-2">温度档位</th>
                        <th className="px-3 py-2">结算状态</th>
                        <th className="px-3 py-2">YES 买一 / 卖一</th>
                        <th className="px-3 py-2">NO 买一 / 卖一</th>
                        <th className="px-3 py-2">点差</th>
                        <th className="px-3 py-2">深度 (U)</th>
                        <th className="px-3 py-2 text-center" title="峰谷 / 价格 / 点差 / 深度 / 气象">
                          条件检查
                        </th>
                        <th className="px-3 py-2">维持倒计时</th>
                        <th className="px-3 py-2 text-right">快捷操作</th>
                      </tr>
                    </thead>
                    <tbody className="divide-y divide-slate-800/60">
                      {ev.markets.map((m) => {
                        const askNum = Number(m.yes_best_ask ?? 0);
                        const highlight = askNum >= 0.96 && askNum <= 0.992;
                        return (
                          <tr
                            key={m.market_id}
                            className={`hover:bg-slate-900/50 transition ${
                              highlight ? 'bg-emerald-950/20' : ''
                            }`}
                          >
                            <td className="px-3 py-2 font-mono font-semibold text-slate-100">
                              {m.label}
                            </td>
                            <td className="px-3 py-2">
                              <span
                                className={`rounded px-1.5 py-0.5 text-[10px] font-mono ${
                                  m.settlement_state === 'LOCKED_WIN'
                                    ? 'bg-emerald-500/20 text-emerald-300'
                                    : m.settlement_state === 'ELIMINATED'
                                    ? 'bg-rose-500/15 text-rose-400'
                                    : m.settlement_state === 'QUANTIZATION_AMBIGUOUS'
                                    ? 'bg-amber-500/15 text-amber-300'
                                    : 'bg-slate-800 text-slate-400'
                                }`}
                              >
                                {m.settlement_state === 'LOCKED_WIN'
                                  ? '锁定胜出'
                                  : m.settlement_state === 'ELIMINATED'
                                  ? '已淘汰'
                                  : m.settlement_state === 'QUANTIZATION_AMBIGUOUS'
                                  ? '量化模糊'
                                  : '交易中'}
                              </span>
                            </td>
                            <td className="px-3 py-2 font-mono">
                              <span className="text-emerald-400">{m.yes_best_bid ?? '-'}</span>
                              <span className="text-slate-600 mx-1">/</span>
                              <span className="text-cyan-300 font-semibold">
                                {m.yes_best_ask ?? '-'}
                              </span>
                            </td>
                            <td className="px-3 py-2 font-mono text-slate-300">
                              <span>{m.no_best_bid ?? '-'}</span>
                              <span className="text-slate-600 mx-1">/</span>
                              <span>{m.no_best_ask ?? '-'}</span>
                            </td>
                            <td className="px-3 py-2 font-mono text-slate-300">
                              {m.spread ?? '-'}
                            </td>
                            <td className="px-3 py-2 font-mono text-slate-300">
                              ${m.ask_depth_usdc}
                            </td>
                            <td className="px-3 py-2 text-center space-x-1">
                              {renderCondIcon(m.conditions?.peak, '达峰/达谷')}
                              {renderCondIcon(m.conditions?.temp_ok, '防超温/邻档突破')}
                              {renderCondIcon(m.conditions?.price, '价格区间')}
                              {renderCondIcon(m.conditions?.spread, '点差')}
                              {renderCondIcon(m.conditions?.liquidity, '深度')}
                              {renderCondIcon(m.conditions?.weather_risk, '气象风控')}
                            </td>
                            <td className="px-3 py-2">
                              {m.timer ? (
                                <CountdownBar
                                  timer={m.timer}
                                  serverOffsetSec={serverOffsetSec}
                                  compact
                                />
                              ) : (
                                <span className="text-[11px] text-slate-600">-</span>
                              )}
                            </td>
                            <td className="px-3 py-2 text-right">
                              <button
                                disabled={!signerReady || m.closed}
                                onClick={() =>
                                  setBuyTarget({ ev, bucket: m, outcome: 'YES', amount: '5' })
                                }
                                title={
                                  signerReady
                                    ? '快捷市价 IOC 买入 5 USDC YES'
                                    : '未配置实盘私钥（只读模式）'
                                }
                                className="inline-flex items-center gap-1 rounded-md border border-emerald-500/40 bg-emerald-500/15 hover:bg-emerald-500/25 disabled:opacity-40 disabled:cursor-not-allowed px-2.5 py-1 text-[11px] font-medium text-emerald-300 transition"
                              >
                                <ShoppingCart className="h-3 w-3" />
                                买入 5U
                              </button>
                            </td>
                          </tr>
                        );
                      })}
                    </tbody>
                  </table>
                </div>
              </div>
            );
          })}
        </div>
      )}

      {/* 手动下单二次确认弹窗 */}
      <ConfirmModal
        open={buyTarget !== null}
        title="确认实盘快捷买入"
        description={
          buyTarget
            ? `标的：${buyTarget.ev.name_cn || buyTarget.ev.city} · ${buyTarget.bucket.label}\n方向：买入 ${buyTarget.outcome}（IOC 市价单）\n金额：${buyTarget.amount} USDC\n参考卖一价：${buyTarget.bucket.yes_best_ask ?? '-'}\n\n注意：当前为纯实盘模式，确认后将立即提交链上签名订单！`
            : ''
        }
        confirmLabel="确认实盘买入"
        danger={false}
        loading={busy}
        onConfirm={handleConfirmManualBuy}
        onCancel={() => setBuyTarget(null)}
      />
    </div>
  );
};
