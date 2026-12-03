import React, { useEffect, useState } from 'react';
import { RefreshCw, Search, ShieldCheck, ShieldOff } from 'lucide-react';
import type { MarketEventView } from '../types/api';
import { api } from '../lib/apiClient';

interface MarketsPageProps {
  onNotify: (msg: string, isError?: boolean) => void;
}

export const MarketsPage: React.FC<MarketsPageProps> = ({ onNotify }) => {
  const [events, setEvents] = useState<MarketEventView[]>([]);
  const [loading, setLoading] = useState(true);
  const [filterTradability, setFilterTradability] = useState<'ALL' | 'TRADABLE' | 'OBSERVE'>('ALL');
  const [filterCategory, setFilterCategory] = useState<'ALL' | 'highest' | 'lowest'>('ALL');
  const [query, setQuery] = useState('');

  const load = async () => {
    setLoading(true);
    try {
      const res = await api.markets();
      setEvents(res.events);
    } catch (e) {
      onNotify(e instanceof Error ? e.message : 'Failed to load markets', true);
    } finally {
      setLoading(false);
    }
  };

  useEffect(() => {
    void load();
  }, []);

  const filtered = events.filter((ev) => {
    if (filterTradability === 'TRADABLE' && !ev.is_tradable) return false;
    if (filterTradability === 'OBSERVE' && ev.is_tradable) return false;
    if (filterCategory !== 'ALL' && ev.category !== filterCategory) return false;
    if (query.trim()) {
      const q = query.trim().toLowerCase();
      return (
        ev.city.toLowerCase().includes(q) ||
        ev.icao.toLowerCase().includes(q) ||
        ev.title.toLowerCase().includes(q)
      );
    }
    return true;
  });

  return (
    <div className="space-y-4">
      <div className="flex flex-wrap items-center justify-between gap-3 rounded-xl border border-slate-800 bg-slate-900/70 p-3">
        <div className="flex flex-wrap items-center gap-2">
          {(['ALL', 'TRADABLE', 'OBSERVE'] as const).map((tab) => (
            <button
              key={tab}
              onClick={() => setFilterTradability(tab)}
              className={`rounded-lg px-3 py-1.5 text-xs font-medium transition ${
                filterTradability === tab
                  ? 'bg-emerald-600 text-white'
                  : 'bg-slate-800 text-slate-300 hover:bg-slate-700'
              }`}
            >
              {tab === 'ALL'
                ? `All (${events.length})`
                : tab === 'TRADABLE'
                  ? `Tradable (${events.filter((e) => e.is_tradable).length})`
                  : `Observe-Only (${events.filter((e) => !e.is_tradable).length})`}
            </button>
          ))}
          <select
            value={filterCategory}
            onChange={(e) => setFilterCategory(e.target.value as 'ALL' | 'highest' | 'lowest')}
            className="rounded-lg border border-slate-700 bg-slate-950 px-2.5 py-1.5 text-xs text-slate-200"
          >
            <option value="ALL">All Categories</option>
            <option value="highest">Highest Temp</option>
            <option value="lowest">Lowest Temp</option>
          </select>
        </div>

        <div className="flex items-center gap-2">
          <div className="relative">
            <Search className="h-3.5 w-3.5 text-slate-400 absolute left-2.5 top-2.5" />
            <input
              value={query}
              onChange={(e) => setQuery(e.target.value)}
              placeholder="City or ICAO..."
              className="rounded-lg border border-slate-700 bg-slate-950 pl-8 pr-3 py-1.5 text-xs text-slate-100 focus:border-emerald-500 focus:outline-none"
            />
          </div>
          <button
            onClick={() => void load()}
            className="flex items-center gap-1.5 rounded-lg border border-slate-700 bg-slate-800 hover:bg-slate-700 px-3 py-1.5 text-xs text-slate-200"
          >
            <RefreshCw className={`h-3.5 w-3.5 ${loading ? 'animate-spin' : ''}`} />
            Refresh
          </button>
        </div>
      </div>

      {filtered.length === 0 ? (
        <div className="rounded-xl border border-slate-800 bg-slate-900/50 p-10 text-center text-sm text-slate-400">
          {loading ? 'Discovering Polymarket temperature events...' : 'No matching events found.'}
        </div>
      ) : (
        <div className="space-y-4">
          {filtered.map((ev) => (
            <div
              key={ev.event_id}
              className="rounded-xl border border-slate-800 bg-slate-900/60 p-4 space-y-3"
            >
              <div className="flex flex-wrap items-start justify-between gap-2">
                <div>
                  <div className="flex items-center gap-2 flex-wrap">
                    <h3 className="text-sm font-semibold text-slate-100">{ev.title}</h3>
                    {ev.is_tradable ? (
                      <span className="inline-flex items-center gap-1 rounded-full bg-emerald-500/15 border border-emerald-500/30 px-2 py-0.5 text-[11px] font-mono text-emerald-300">
                        <ShieldCheck className="h-3 w-3" />
                        TRADABLE · {ev.icao || ev.source_type}
                      </span>
                    ) : (
                      <span className="inline-flex items-center gap-1 rounded-full bg-amber-500/15 border border-amber-500/30 px-2 py-0.5 text-[11px] font-mono text-amber-300">
                        <ShieldOff className="h-3 w-3" />
                        OBSERVE_ONLY
                      </span>
                    )}
                    <span className="rounded bg-slate-800 px-2 py-0.5 text-[11px] font-mono text-slate-300">
                      {ev.category.toUpperCase()} · {ev.target_date}
                    </span>
                  </div>
                  <div className="text-xs text-slate-400 mt-1 font-mono">
                    {ev.city} {ev.name_cn ? `(${ev.name_cn})` : ''} · Local {ev.local_time || '-'} · Source:{' '}
                    {ev.source_type}
                    {!ev.is_tradable && ev.observe_only_reason && (
                      <span className="text-amber-400 ml-2">[{ev.observe_only_reason}]</span>
                    )}
                  </div>
                </div>

                {ev.truth && (
                  <div className="rounded-lg border border-slate-800 bg-slate-950 px-3 py-1.5 text-xs font-mono text-slate-300">
                    Obs: {ev.truth.latest_temp_int ?? '-'} | Max: {ev.truth.max_lower_bound ?? '-'} | Min:{' '}
                    {ev.truth.min_upper_bound ?? '-'} |{' '}
                    <span className={ev.truth.is_fresh ? 'text-emerald-400' : 'text-rose-400'}>
                      {ev.truth.precision_grade ?? 'NO_OBS'}
                    </span>
                  </div>
                )}
              </div>

              <div className="overflow-x-auto">
                <table className="w-full text-left text-xs font-mono">
                  <thead className="text-[11px] text-slate-400 border-b border-slate-800">
                    <tr>
                      <th className="py-1.5 pr-3">Bucket</th>
                      <th className="py-1.5 pr-3">Settlement</th>
                      <th className="py-1.5 pr-3">YES Bid / Ask</th>
                      <th className="py-1.5 pr-3">NO Bid / Ask</th>
                      <th className="py-1.5 pr-3">Spread</th>
                      <th className="py-1.5 pr-3">Ask Depth</th>
                      <th className="py-1.5 pr-3">Net EV</th>
                      <th className="py-1.5">Tick / Min</th>
                    </tr>
                  </thead>
                  <tbody className="divide-y divide-slate-800/60">
                    {ev.markets.map((m) => (
                      <tr key={m.market_id} className="hover:bg-slate-800/30">
                        <td className="py-1.5 pr-3 text-slate-100 font-medium">{m.label}</td>
                        <td className="py-1.5 pr-3">
                          <span
                            className={`rounded px-1.5 py-0.5 text-[10px] ${
                              m.settlement_state === 'LOCKED_WIN'
                                ? 'bg-emerald-500/20 text-emerald-300'
                                : m.settlement_state === 'ELIMINATED'
                                  ? 'bg-rose-500/20 text-rose-300'
                                  : m.settlement_state === 'QUANTIZATION_AMBIGUOUS'
                                    ? 'bg-amber-500/20 text-amber-300'
                                    : 'bg-slate-800 text-slate-300'
                            }`}
                          >
                            {m.settlement_state}
                          </span>
                        </td>
                        <td className="py-1.5 pr-3 text-emerald-300">
                          {m.yes_best_bid ?? '-'} / {m.yes_best_ask ?? '-'}
                        </td>
                        <td className="py-1.5 pr-3 text-rose-300">
                          {m.no_best_bid ?? '-'} / {m.no_best_ask ?? '-'}
                        </td>
                        <td className="py-1.5 pr-3 text-slate-300">{m.spread ?? '-'}</td>
                        <td className="py-1.5 pr-3 text-slate-300">${m.ask_depth_usdc}</td>
                        <td className="py-1.5 pr-3 text-sky-300">{m.net_ev_per_usdc ?? '-'}</td>
                        <td className="py-1.5 text-slate-400">
                          {m.tick_size} / {m.min_order_size}
                        </td>
                      </tr>
                    ))}
                  </tbody>
                </table>
              </div>
            </div>
          ))}
        </div>
      )}
    </div>
  );
};
