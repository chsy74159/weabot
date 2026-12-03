import React, { useState } from 'react';
import {
  Activity,
  AlertTriangle,
  CheckCircle2,
  Clock,
  Terminal,
  Trash2,
  XCircle,
} from 'lucide-react';
import type { DashboardSnapshot } from '../types/api';
import { api } from '../lib/apiClient';
import { CountdownBar } from '../components/CountdownBar';

interface DashboardPageProps {
  snapshot: DashboardSnapshot | null;
  onRefresh: () => void;
  onNotify: (msg: string, isError?: boolean) => void;
}

export const DashboardPage: React.FC<DashboardPageProps> = ({
  snapshot,
  onRefresh,
  onNotify,
}) => {
  const [busyId, setBusyId] = useState<string | null>(null);

  if (!snapshot) {
    return (
      <div className="rounded-xl border border-slate-800 bg-slate-900/50 p-8 text-center text-sm text-slate-400">
        Loading terminal snapshot...
      </div>
    );
  }

  const handleCancelOrder = async (orderId: string) => {
    setBusyId(orderId);
    try {
      await api.cancelOrder(orderId);
      onNotify(`Order ${orderId} cancelled`);
      onRefresh();
    } catch (e) {
      onNotify(e instanceof Error ? e.message : 'Cancel failed', true);
    } finally {
      setBusyId(null);
    }
  };

  const handleCancelAll = async () => {
    setBusyId('cancel_all');
    try {
      const res = await api.cancelAllOrders();
      onNotify(`Cancelled ${res.cancelled} open order(s)`);
      onRefresh();
    } catch (e) {
      onNotify(e instanceof Error ? e.message : 'Cancel all failed', true);
    } finally {
      setBusyId(null);
    }
  };

  const handleClosePosition = async (positionId: string) => {
    setBusyId(positionId);
    try {
      const res = await api.closePosition(positionId);
      onNotify(res.message || 'Position closed');
      onRefresh();
    } catch (e) {
      onNotify(e instanceof Error ? e.message : 'Close position failed', true);
    } finally {
      setBusyId(null);
    }
  };

  const openPositions = snapshot.positions.filter((p) => p.status === 'OPEN');

  return (
    <div className="space-y-6">
      {/* KPI Cards */}
      <div className="grid grid-cols-2 md:grid-cols-3 lg:grid-cols-6 gap-3">
        <div className="rounded-xl border border-slate-800 bg-slate-900/70 p-4">
          <div className="text-[11px] uppercase tracking-wider text-slate-400">Total Equity</div>
          <div className="mt-1 text-xl font-semibold font-mono text-slate-100">
            ${snapshot.account.equity_usdc}
          </div>
          <div className="mt-1 text-[11px] text-slate-500">Live Polygon Ledger</div>
        </div>
        <div className="rounded-xl border border-slate-800 bg-slate-900/70 p-4">
          <div className="text-[11px] uppercase tracking-wider text-slate-400">Wallet USDC</div>
          <div className="mt-1 text-xl font-semibold font-mono text-emerald-400">
            ${snapshot.account.cash_usdc}
          </div>
          <div className="mt-1 text-[11px] text-slate-500">
            Avail ${snapshot.account.available_usdc} · Res ${snapshot.account.reserved_usdc}
          </div>
        </div>
        <div className="rounded-xl border border-slate-800 bg-slate-900/70 p-4">
          <div className="text-[11px] uppercase tracking-wider text-slate-400">Open Exposure</div>
          <div className="mt-1 text-xl font-semibold font-mono text-sky-400">
            ${snapshot.account.position_value_usdc}
          </div>
          <div className="mt-1 text-[11px] text-slate-500">
            {openPositions.length} open position(s)
          </div>
        </div>
        <div className="rounded-xl border border-slate-800 bg-slate-900/70 p-4">
          <div className="text-[11px] uppercase tracking-wider text-slate-400">Realized PnL</div>
          <div
            className={`mt-1 text-xl font-semibold font-mono ${
              Number(snapshot.account.realized_pnl_usdc) >= 0 ? 'text-emerald-400' : 'text-rose-400'
            }`}
          >
            ${snapshot.account.realized_pnl_usdc}
          </div>
          <div className="mt-1 text-[11px] text-slate-500">
            Unrealized: ${snapshot.account.unrealized_pnl_usdc}
          </div>
        </div>
        <div className="rounded-xl border border-slate-800 bg-slate-900/70 p-4">
          <div className="text-[11px] uppercase tracking-wider text-slate-400">Tradable Coverage</div>
          <div className="mt-1 text-xl font-semibold font-mono text-slate-100">
            {snapshot.summary.tradable_events} / {snapshot.summary.total_events}
          </div>
          <div className="mt-1 text-[11px] text-amber-400">
            {snapshot.summary.observe_only_events} Observe-Only
          </div>
        </div>
        <div className="rounded-xl border border-slate-800 bg-slate-900/70 p-4">
          <div className="text-[11px] uppercase tracking-wider text-slate-400">CLOB Market WS</div>
          <div className="mt-1 text-sm font-semibold font-mono text-slate-100 flex items-center gap-1.5">
            <span
              className={`h-2 w-2 rounded-full ${
                snapshot.clob_ws_status === 'CONNECTED'
                  ? 'bg-emerald-400'
                  : snapshot.clob_ws_status === 'CONNECTING'
                    ? 'bg-amber-400'
                    : 'bg-rose-400'
              }`}
            />
            {snapshot.clob_ws_status}
          </div>
          <div className="mt-1 text-[11px] text-slate-500">
            {snapshot.summary.enabled_strategies} active · POL {snapshot.account.pol_balance}
          </div>
        </div>
      </div>

      {/* Duty-Cycle Spotlight */}
      <section className="rounded-xl border border-slate-800 bg-slate-900/60 p-4">
        <div className="flex items-center justify-between mb-3">
          <h2 className="text-sm font-semibold text-slate-100 flex items-center gap-2">
            <Clock className="h-4 w-4 text-sky-400" />
            Duty-Cycle Candidates (NOAA/METAR Verified)
          </h2>
          <span className="text-xs text-slate-400 font-mono">
            {snapshot.candidates.length} tracked
          </span>
        </div>

        {snapshot.candidates.length === 0 ? (
          <div className="text-xs text-slate-500 py-6 text-center">
            No buckets currently inside strategy target price band. Check Markets tab for all active events.
          </div>
        ) : (
          <div className="grid grid-cols-1 md:grid-cols-2 xl:grid-cols-3 gap-3">
            {snapshot.candidates.map((c) => (
              <div
                key={`${c.strategy_id}:${c.token_id}`}
                className="rounded-lg border border-slate-800 bg-slate-950/70 p-3 space-y-2"
              >
                <div className="flex items-start justify-between gap-2">
                  <div>
                    <div className="text-sm font-medium text-slate-100">
                      {c.city} · <span className="font-mono text-sky-300">{c.bucket_label}</span>
                    </div>
                    <div className="text-[11px] text-slate-400">
                      {c.strategy_name} ({c.outcome})
                    </div>
                  </div>
                  <span
                    className={`rounded px-1.5 py-0.5 text-[10px] font-mono ${
                      c.settlement_state === 'LOCKED_WIN'
                        ? 'bg-emerald-500/20 text-emerald-300'
                        : c.settlement_state === 'ELIMINATED'
                          ? 'bg-rose-500/20 text-rose-300'
                          : 'bg-slate-800 text-slate-300'
                    }`}
                  >
                    {c.settlement_state}
                  </span>
                </div>

                <div className="grid grid-cols-4 gap-1 text-[11px] font-mono text-slate-300">
                  <div>Bid: {c.best_bid ?? '-'}</div>
                  <div>Ask: {c.best_ask ?? '-'}</div>
                  <div>Spr: {c.spread ?? '-'}</div>
                  <div>EV: {c.net_ev_per_usdc ?? '-'}</div>
                </div>

                <CountdownBar timer={c.timer} snapshotTs={snapshot.ts} />

                <div className="flex items-start gap-1.5 text-[11px] text-slate-400">
                  {c.peak_passed ? (
                    <CheckCircle2 className="h-3.5 w-3.5 text-emerald-400 shrink-0 mt-0.5" />
                  ) : (
                    <AlertTriangle className="h-3.5 w-3.5 text-amber-400 shrink-0 mt-0.5" />
                  )}
                  <span className="line-clamp-2">{c.peak_reasons.join('; ')}</span>
                </div>
              </div>
            ))}
          </div>
        )}
      </section>

      {/* Positions & Open Orders */}
      <div className="grid grid-cols-1 xl:grid-cols-2 gap-6">
        {/* Open Positions */}
        <section className="rounded-xl border border-slate-800 bg-slate-900/60 p-4">
          <div className="flex items-center justify-between mb-3">
            <h2 className="text-sm font-semibold text-slate-100 flex items-center gap-2">
              <Activity className="h-4 w-4 text-emerald-400" />
              Positions & Guardian ({snapshot.positions.length})
            </h2>
          </div>

          {snapshot.positions.length === 0 ? (
            <div className="text-xs text-slate-500 py-6 text-center">No positions recorded yet.</div>
          ) : (
            <div className="space-y-2 max-h-80 overflow-y-auto pr-1">
              {snapshot.positions.map((p) => (
                <div
                  key={p.position_id}
                  className="rounded-lg border border-slate-800 bg-slate-950/70 p-3 flex items-center justify-between gap-3"
                >
                  <div className="min-w-0">
                    <div className="flex items-center gap-2">
                      <span className="text-sm font-medium text-slate-100 truncate">
                        {p.city} · {p.bucket_label}
                      </span>
                      <span
                        className={`rounded px-1.5 py-0.5 text-[10px] font-mono ${
                          p.outcome === 'YES'
                            ? 'bg-emerald-500/15 text-emerald-300'
                            : 'bg-rose-500/15 text-rose-300'
                        }`}
                      >
                        {p.outcome}
                      </span>
                      <span className="rounded bg-slate-800 px-1.5 py-0.5 text-[10px] font-mono text-slate-300">
                        {p.status}
                      </span>
                    </div>
                    <div className="text-xs font-mono text-slate-400 mt-1">
                      {p.shares} sh @ {Number(p.avg_entry_price).toFixed(3)} · Cost ${p.cost_basis_usdc}
                      {p.status === 'OPEN' && p.unrealized_pnl_usdc !== undefined && (
                        <span
                          className={`ml-2 ${
                            Number(p.unrealized_pnl_usdc) >= 0 ? 'text-emerald-400' : 'text-rose-400'
                          }`}
                        >
                          uPnL ${p.unrealized_pnl_usdc}
                        </span>
                      )}
                      {p.status !== 'OPEN' && (
                        <span className="ml-2 text-slate-300">rPnL ${p.realized_pnl_usdc}</span>
                      )}
                    </div>
                  </div>

                  {p.status === 'OPEN' && (
                    <button
                      onClick={() => handleClosePosition(p.position_id)}
                      disabled={busyId === p.position_id}
                      className="shrink-0 rounded-lg border border-rose-500/40 bg-rose-500/10 hover:bg-rose-500/20 px-2.5 py-1.5 text-xs text-rose-300 disabled:opacity-50"
                    >
                      {busyId === p.position_id ? 'Closing...' : 'Market Close'}
                    </button>
                  )}
                </div>
              ))}
            </div>
          )}
        </section>

        {/* Open Orders */}
        <section className="rounded-xl border border-slate-800 bg-slate-900/60 p-4">
          <div className="flex items-center justify-between mb-3">
            <h2 className="text-sm font-semibold text-slate-100 flex items-center gap-2">
              <XCircle className="h-4 w-4 text-amber-400" />
              Active OMS Orders ({snapshot.open_orders.length})
            </h2>
            {snapshot.open_orders.length > 0 && (
              <button
                onClick={handleCancelAll}
                disabled={busyId === 'cancel_all'}
                className="flex items-center gap-1 rounded-lg border border-rose-500/40 bg-rose-500/10 hover:bg-rose-500/20 px-2.5 py-1 text-xs text-rose-300"
              >
                <Trash2 className="h-3.5 w-3.5" />
                Cancel All
              </button>
            )}
          </div>

          {snapshot.open_orders.length === 0 ? (
            <div className="text-xs text-slate-500 py-6 text-center">No pending/open orders in OMS.</div>
          ) : (
            <div className="space-y-2 max-h-80 overflow-y-auto pr-1">
              {snapshot.open_orders.map((o) => (
                <div
                  key={o.order_id}
                  className="rounded-lg border border-slate-800 bg-slate-950/70 p-3 flex items-center justify-between gap-3"
                >
                  <div className="min-w-0">
                    <div className="flex items-center gap-2">
                      <span className="text-sm font-medium text-slate-100">
                        {o.side} {o.outcome} · {o.city} {o.bucket_label}
                      </span>
                      <span className="rounded bg-amber-500/15 px-1.5 py-0.5 text-[10px] font-mono text-amber-300">
                        {o.state}
                      </span>
                    </div>
                    <div className="text-xs font-mono text-slate-400 mt-1">
                      {o.order_kind} · ${o.amount_usdc} @ {o.limit_price} · Filled {o.shares_filled}/{o.shares_requested}
                    </div>
                  </div>
                  <button
                    onClick={() => handleCancelOrder(o.order_id)}
                    disabled={busyId === o.order_id}
                    className="shrink-0 rounded-lg border border-slate-700 hover:border-rose-500/50 bg-slate-900 px-2.5 py-1 text-xs text-slate-200 hover:text-rose-300"
                  >
                    Cancel
                  </button>
                </div>
              ))}
            </div>
          )}
        </section>
      </div>

      {/* Execution & System Logs */}
      <section className="rounded-xl border border-slate-800 bg-slate-900/60 p-4">
        <div className="flex items-center justify-between mb-3">
          <h2 className="text-sm font-semibold text-slate-100 flex items-center gap-2">
            <Terminal className="h-4 w-4 text-slate-400" />
            Live Ring-Buffer Event Feed
          </h2>
          <span className="text-xs text-slate-500 font-mono">Latest {snapshot.logs.length}</span>
        </div>
        <div className="max-h-56 overflow-y-auto rounded-lg bg-slate-950 border border-slate-800 p-3 font-mono text-xs space-y-1">
          {snapshot.logs.length === 0 ? (
            <div className="text-slate-500">No log entries yet.</div>
          ) : (
            snapshot.logs.map((log, idx) => (
              <div key={`${log.ts}-${idx}`} className="flex items-start gap-2">
                <span className="text-slate-500 shrink-0">
                  {new Date(log.ts * 1000).toLocaleTimeString()}
                </span>
                <span
                  className={`shrink-0 ${
                    log.level === 'ERROR' || log.level === 'CRITICAL'
                      ? 'text-rose-400'
                      : log.level === 'WARNING'
                        ? 'text-amber-400'
                        : 'text-emerald-400'
                  }`}
                >
                  [{log.level}]
                </span>
                {log.city && <span className="text-sky-400 shrink-0">[{log.city}]</span>}
                <span className="text-slate-300 break-all">{log.message}</span>
              </div>
            ))
          )}
        </div>
      </section>
    </div>
  );
};
