import React from 'react';
import {
  Activity,
  CloudSun,
  Coins,
  RefreshCw,
  Repeat,
  ShoppingBag,
} from 'lucide-react';
import type { DashboardSnapshot } from '../types/api';

interface KpiStripProps {
  snapshot: DashboardSnapshot | null;
  refreshing?: boolean;
  onRefresh: () => void;
  onOpenReflowModal: () => void;
}

export const KpiStrip: React.FC<KpiStripProps> = ({
  snapshot,
  refreshing = false,
  onRefresh,
  onOpenReflowModal,
}) => {
  const acct = snapshot?.account;
  const sum = snapshot?.summary;
  const reflow = snapshot?.reflow;

  const rPnl = Number(acct?.realized_pnl_usdc ?? 0);
  const uPnl = Number(acct?.unrealized_pnl_usdc ?? 0);
  const passEvents = sum?.weather_pass_events ?? 0;
  const restEvents = sum?.weather_restricted_events ?? 0;
  const totalWx = passEvents + restEvents;
  const passRate = totalWx > 0 ? Math.round((passEvents / totalWx) * 100) : 100;

  return (
    <div className="grid grid-cols-1 sm:grid-cols-2 lg:grid-cols-5 gap-3 mb-4">
      {/* 1. 总资产 */}
      <div className="rounded-xl border border-slate-800 bg-[#131b2b]/95 p-3.5 shadow-lg">
        <div className="flex items-center justify-between text-xs text-slate-400 mb-1.5">
          <span className="flex items-center gap-1.5">
            <Coins className="h-3.5 w-3.5 text-emerald-400" />
            实盘总资产 (USDC)
          </span>
          <button
            onClick={onRefresh}
            disabled={refreshing}
            title="立即刷新资产与盘口"
            className="text-slate-400 hover:text-emerald-400 transition disabled:opacity-50"
          >
            <RefreshCw className={`h-3.5 w-3.5 ${refreshing ? 'animate-spin text-emerald-400' : ''}`} />
          </button>
        </div>
        <div className="text-xl font-bold font-mono text-slate-100">
          ${acct?.equity_usdc ?? '0.00'}
        </div>
        <div className="mt-1.5 flex flex-wrap gap-x-3 gap-y-0.5 text-[11px] text-slate-400 font-mono">
          <span>可用 ${acct?.available_usdc ?? '0.00'}</span>
          {acct?.available_pusd_usdc != null &&
            acct?.usdc_e_usdc != null &&
            Number(acct.usdc_e_usdc) > 0 && (
              <span className="text-amber-300">pUSD ${acct.available_pusd_usdc}</span>
            )}
          <span>持仓 ${acct?.position_value_usdc ?? '0.00'}</span>
          <span className="text-indigo-300">POL {acct?.pol_balance ?? '0'}</span>
        </div>
      </div>

      {/* 2. 今日交易与挂单 */}
      <div className="rounded-xl border border-slate-800 bg-[#131b2b]/95 p-3.5 shadow-lg">
        <div className="flex items-center justify-between text-xs text-slate-400 mb-1.5">
          <span className="flex items-center gap-1.5">
            <ShoppingBag className="h-3.5 w-3.5 text-cyan-400" />
            今日交易与挂单
          </span>
          <span className="text-[11px] font-mono text-slate-500">
            挂单 {sum?.open_orders_count ?? 0}
          </span>
        </div>
        <div className="text-xl font-bold font-mono text-cyan-300">
          ${sum?.today_spend_usdc ?? '0.00'}
          <span className="ml-1.5 text-xs font-normal text-slate-400">
            / {sum?.today_trades ?? 0} 笔
          </span>
        </div>
        <div className="mt-1.5 flex items-center justify-between text-[11px] font-mono">
          <span className={uPnl >= 0 ? 'text-emerald-400' : 'text-rose-400'}>
            浮盈 {uPnl >= 0 ? '+' : ''}${uPnl.toFixed(2)}
          </span>
          <span className={rPnl >= 0 ? 'text-emerald-300' : 'text-rose-300'}>
            已实现 {rPnl >= 0 ? '+' : ''}${rPnl.toFixed(2)}
          </span>
        </div>
      </div>

      {/* 3. 今日资金回流 */}
      <div
        onClick={onOpenReflowModal}
        className="rounded-xl border border-slate-800 hover:border-cyan-500/40 bg-[#131b2b]/95 p-3.5 shadow-lg cursor-pointer transition"
      >
        <div className="flex items-center justify-between text-xs text-slate-400 mb-1.5">
          <span className="flex items-center gap-1.5">
            <Repeat className="h-3.5 w-3.5 text-amber-400" />
            资金回流 (点此设置)
          </span>
          <span
            className={`rounded-full px-1.5 py-0.5 text-[10px] font-medium ${
              reflow?.enabled
                ? 'bg-emerald-500/15 text-emerald-300 border border-emerald-500/30'
                : 'bg-slate-800 text-slate-400'
            }`}
          >
            {reflow?.enabled ? '自动已开' : '默认关闭'}
          </span>
        </div>
        <div className="text-xl font-bold font-mono text-amber-300">
          ${reflow?.today_amount_usdc ?? '0.00'}
          <span className="ml-1.5 text-xs font-normal text-slate-400">
            / {reflow?.today_count ?? 0} 笔
          </span>
        </div>
        <div className="mt-1.5 flex items-center justify-between text-[11px] text-slate-400 font-mono">
          <span>阈值 {reflow?.target_price ?? '0.999'}</span>
          <span>
            {(reflow?.cooldown_remaining_seconds ?? 0) > 0
              ? `冷却 ${Math.ceil(reflow!.cooldown_remaining_seconds)}s`
              : '就绪'}
          </span>
        </div>
      </div>

      {/* 4. 监控盘口与选项 */}
      <div className="rounded-xl border border-slate-800 bg-[#131b2b]/95 p-3.5 shadow-lg">
        <div className="flex items-center justify-between text-xs text-slate-400 mb-1.5">
          <span className="flex items-center gap-1.5">
            <Activity className="h-3.5 w-3.5 text-indigo-400" />
            监控盘口与策略
          </span>
          <span className="text-[11px] font-mono text-emerald-400">
            策略 {sum?.enabled_strategies ?? 0} 启用
          </span>
        </div>
        <div className="text-xl font-bold font-mono text-slate-100">
          {sum?.tradable_events ?? 0}
          <span className="text-xs font-normal text-slate-400">
            {' '}
            / {sum?.total_events ?? 0} 盘口
          </span>
        </div>
        <div className="mt-1.5 flex items-center justify-between text-[11px] text-slate-400 font-mono">
          <span>选项 {sum?.total_options ?? 0} 档</span>
          <span>仅观察 {sum?.observe_only_events ?? 0}</span>
        </div>
      </div>

      {/* 5. 气象风控放行率 */}
      <div className="rounded-xl border border-slate-800 bg-[#131b2b]/95 p-3.5 shadow-lg">
        <div className="flex items-center justify-between text-xs text-slate-400 mb-1.5">
          <span className="flex items-center gap-1.5">
            <CloudSun className="h-3.5 w-3.5 text-sky-400" />
            气象风控放行率
          </span>
          <span className="text-[11px] font-mono text-sky-300">{passRate}%</span>
        </div>
        <div className="text-xl font-bold font-mono text-emerald-300">
          {passEvents} 放行
          <span className="ml-1.5 text-xs font-normal text-amber-400">
            / {restEvents} 受限
          </span>
        </div>
        <div className="mt-2 h-1.5 rounded-full bg-slate-800 overflow-hidden">
          <div
            className="h-full bg-gradient-to-r from-sky-500 to-emerald-400"
            style={{ width: `${passRate}%` }}
          />
        </div>
      </div>
    </div>
  );
};
