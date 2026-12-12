import React, { useEffect, useState } from 'react';
import {
  ChevronDown,
  ChevronUp,
  Clock,
  DollarSign,
  Play,
  RefreshCw,
  Repeat,
  Settings,
  XCircle,
} from 'lucide-react';
import type { DashboardSnapshot, OrderRecord, PositionRecord } from '../types/api';
import { api } from '../lib/apiClient';
import { ConfirmModal } from '../components/ConfirmModal';

interface TradingPositionsPageProps {
  snapshot: DashboardSnapshot | null;
  serverOffsetSec: number;
  onRefresh: () => void;
  onOpenReflowModal: () => void;
  onToast: (msg: string, isError?: boolean) => void;
}

export const TradingPositionsPage: React.FC<TradingPositionsPageProps> = ({
  snapshot,
  serverOffsetSec,
  onRefresh,
  onOpenReflowModal,
  onToast,
}) => {
  const [nowSec, setNowSec] = useState(() => Date.now() / 1000 + serverOffsetSec);
  const [posExpanded, setPosExpanded] = useState(true);
  const [historyFilter, setHistoryFilter] = useState<'ALL' | 'FILLED' | 'CANCELLED' | 'FAILED'>('ALL');
  const [busy, setBusy] = useState(false);

  const [confirmState, setConfirmState] = useState<{
    title: string;
    description: string;
    confirmLabel: string;
    danger?: boolean;
    action: () => Promise<void>;
  } | null>(null);

  const openOrders = snapshot?.open_orders ?? [];
  const allPositions = snapshot?.positions ?? [];
  const openPositions = allPositions.filter((p) => p.status === 'OPEN');
  const recentOrders = snapshot?.recent_orders ?? [];
  const reflow = snapshot?.reflow;

  useEffect(() => {
    if (openOrders.length === 0) return;
    setNowSec(Date.now() / 1000 + serverOffsetSec);
    const id = window.setInterval(() => setNowSec(Date.now() / 1000 + serverOffsetSec), 500);
    return () => window.clearInterval(id);
  }, [openOrders.length, serverOffsetSec]);

  const filteredHistory = recentOrders.filter((o) => {
    if (historyFilter === 'ALL') return true;
    if (historyFilter === 'FILLED') return o.state === 'FILLED' || o.state === 'PARTIALLY_FILLED';
    if (historyFilter === 'CANCELLED') return o.state === 'CANCELLED' || o.state === 'EXPIRED';
    return o.state.includes('FAILED') || o.state.includes('REJECTED');
  });

  const executeConfirm = async () => {
    if (!confirmState) return;
    setBusy(true);
    try {
      await confirmState.action();
      setConfirmState(null);
      onRefresh();
    } catch (err) {
      onToast(err instanceof Error ? err.message : '操作执行失败', true);
    } finally {
      setBusy(false);
    }
  };

  const handleRunReflowNow = async () => {
    setBusy(true);
    try {
      const res = await api.runReflowNow();
      onToast(res.summary);
      onRefresh();
    } catch (err) {
      onToast(err instanceof Error ? err.message : '执行资金回流失败', true);
    } finally {
      setBusy(false);
    }
  };

  const renderStateBadge = (state: string) => {
    const map: Record<string, { label: string; cls: string }> = {
      FILLED: { label: '已成交', cls: 'bg-emerald-500/20 text-emerald-300' },
      PARTIALLY_FILLED: { label: '部分成交', cls: 'bg-cyan-500/20 text-cyan-300' },
      LIVE_OPEN: { label: '挂单中', cls: 'bg-blue-500/20 text-blue-300' },
      LIVE_DELAYED: { label: '延迟对账', cls: 'bg-amber-500/20 text-amber-300' },
      RECONCILING: { label: '对账中', cls: 'bg-amber-500/20 text-amber-300' },
      CANCELLED: { label: '已撤单', cls: 'bg-slate-700 text-slate-300' },
      EXPIRED: { label: '已过期', cls: 'bg-slate-700 text-slate-400' },
      FAILED_FINAL: { label: '下单失败', cls: 'bg-rose-500/20 text-rose-300' },
    };
    const m = map[state] ?? { label: state, cls: 'bg-slate-800 text-slate-300' };
    return <span className={`rounded px-1.5 py-0.5 text-[10px] font-medium ${m.cls}`}>{m.label}</span>;
  };

  return (
    <div className="space-y-5">
      {/* 资金回流快捷控制条 */}
      <div className="flex flex-wrap items-center justify-between gap-3 rounded-xl border border-amber-500/30 bg-[#131b2b] p-4 shadow-lg">
        <div className="flex flex-wrap items-center gap-3">
          <div className="h-9 w-9 rounded-lg bg-amber-500/15 border border-amber-500/30 flex items-center justify-center text-amber-400">
            <Repeat className="h-5 w-5" />
          </div>
          <div>
            <div className="flex items-center gap-2 text-sm font-semibold text-slate-100">
              <span>资金回流自动变现</span>
              <span
                className={`rounded-full px-2 py-0.5 text-[11px] ${
                  reflow?.enabled
                    ? 'bg-emerald-500/15 text-emerald-300'
                    : 'bg-slate-800 text-slate-400'
                }`}
              >
                {reflow?.enabled ? '自动已启用' : '默认关闭'}
              </span>
            </div>
            <p className="text-xs text-slate-400 mt-0.5">
              目标买一价 ≥ <span className="font-mono text-amber-300">{reflow?.target_price ?? '0.999'}</span>
              {' · '}
              冷却剩余{' '}
              <span className="font-mono text-cyan-300">
                {Math.ceil(reflow?.cooldown_remaining_seconds ?? 0)}s
              </span>
              {' · '}
              最近状态：{reflow?.last_run_summary ?? '尚未触发'}
            </p>
          </div>
        </div>

        <div className="flex items-center gap-2">
          <button
            onClick={onOpenReflowModal}
            className="inline-flex items-center gap-1.5 rounded-lg border border-slate-700 bg-slate-800 hover:bg-slate-700 px-3 py-1.5 text-xs text-slate-200"
          >
            <Settings className="h-3.5 w-3.5" />
            回流设置
          </button>
          <button
            disabled={busy || !snapshot?.signer_ready}
            onClick={() =>
              setConfirmState({
                title: '确认立即执行资金回流',
                description: `将立即扫描所有活跃持仓，对买一价 >= ${reflow?.target_price ?? '0.999'} 的胜券仓位执行 ${reflow?.order_type ?? 'IOC'} 市价变现。`,
                confirmLabel: '立即回流',
                danger: false,
                action: handleRunReflowNow,
              })
            }
            className="inline-flex items-center gap-1.5 rounded-lg bg-amber-600 hover:bg-amber-500 disabled:opacity-40 px-3.5 py-1.5 text-xs font-semibold text-white"
          >
            <Play className="h-3.5 w-3.5" />
            立即回流
          </button>
        </div>
      </div>

      {/* 活跃限价挂单区 */}
      <div className="rounded-xl border border-slate-800 bg-[#131b2b] p-4 shadow-lg">
        <div className="flex items-center justify-between mb-3">
          <div className="flex items-center gap-2">
            <Clock className="h-4 w-4 text-cyan-400" />
            <h3 className="text-sm font-semibold text-slate-100">
              当前活跃挂单 ({openOrders.length})
            </h3>
          </div>
          {openOrders.length > 0 && (
            <button
              onClick={() =>
                setConfirmState({
                  title: '确认一键全部撤单',
                  description: `即将撤销全部 ${openOrders.length} 笔活跃挂单，并释放对应冻结 USDC。确认继续吗？`,
                  confirmLabel: '全部撤单',
                  action: async () => {
                    const res = await api.cancelAllOrders();
                    onToast(`已撤销 ${res.cancelled} 笔活跃挂单`);
                  },
                })
              }
              className="rounded-lg border border-rose-500/40 bg-rose-500/15 hover:bg-rose-500/25 px-3 py-1 text-xs font-medium text-rose-300"
            >
              一键全部撤单
            </button>
          )}
        </div>

        {openOrders.length === 0 ? (
          <div className="text-xs text-slate-500 py-5 text-center border border-dashed border-slate-800 rounded-lg">
            当前暂无未成交的活跃挂单
          </div>
        ) : (
          <div className="grid grid-cols-1 md:grid-cols-2 lg:grid-cols-3 gap-3">
            {openOrders.map((o: OrderRecord) => {
              const remSec =
                o.local_deadline_ts && o.local_deadline_ts > 0
                  ? Math.max(0, Math.round(o.local_deadline_ts - nowSec))
                  : null;
              return (
                <div
                  key={o.order_id}
                  className="rounded-lg border border-slate-700/80 bg-slate-950/70 p-3 text-xs space-y-2"
                >
                  <div className="flex items-center justify-between">
                    <div>
                      <span className="font-semibold text-slate-100">{o.city}</span>
                      <span className="ml-1.5 font-mono text-cyan-300">{o.bucket_label}</span>
                    </div>
                    {renderStateBadge(o.state)}
                  </div>
                  <div className="flex items-center justify-between font-mono text-[11px] text-slate-300">
                    <span>
                      {o.side === 'BUY' ? '买' : '卖'} {o.outcome} ({o.order_kind})
                    </span>
                    <span>
                      ${o.amount_usdc} @ {o.limit_price}
                    </span>
                  </div>
                  <div className="flex items-center justify-between text-[11px] text-slate-400">
                    <span>
                      已成 {o.shares_filled} / {o.shares_requested} 份
                    </span>
                    {remSec !== null && (
                      <span className="font-mono text-amber-300">过期剩 {remSec}s</span>
                    )}
                  </div>
                  <div className="flex items-center justify-between pt-1.5 border-t border-slate-800">
                    <span
                      className="text-[11px] text-slate-400 truncate max-w-[180px]"
                      title={[
                        o.strategy_name && o.strategy_name !== o.strategy_id
                          ? `${o.strategy_name} (${o.strategy_id})`
                          : o.strategy_id,
                        o.reason,
                      ]
                        .filter(Boolean)
                        .join('\n')}
                    >
                      {o.strategy_name || o.strategy_id}
                    </span>
                    <button
                      onClick={() =>
                        setConfirmState({
                          title: '确认撤销挂单',
                          description: `撤销 ${o.city} ${o.bucket_label} (${o.side} ${o.outcome} @ ${o.limit_price})？`,
                          confirmLabel: '确认撤单',
                          action: async () => {
                            await api.cancelOrder(o.order_id);
                            onToast('挂单已撤销');
                          },
                        })
                      }
                      className="inline-flex items-center gap-1 rounded bg-rose-500/15 hover:bg-rose-500/25 border border-rose-500/40 px-2 py-0.5 text-[11px] text-rose-300"
                    >
                      <XCircle className="h-3 w-3" />
                      撤单
                    </button>
                  </div>
                </div>
              );
            })}
          </div>
        )}
      </div>

      {/* 当前持仓区 (可折叠，任意价格支持 IOC 市价平仓) */}
      <div className="rounded-xl border border-slate-800 bg-[#131b2b] p-4 shadow-lg">
        <div className="flex items-center justify-between mb-3">
          <button
            onClick={() => setPosExpanded((v) => !v)}
            className="flex items-center gap-2 text-sm font-semibold text-slate-100"
          >
            <DollarSign className="h-4 w-4 text-emerald-400" />
            <span>当前持仓 ({openPositions.length} 笔活跃 / {allPositions.length} 总计)</span>
            {posExpanded ? <ChevronUp className="h-4 w-4" /> : <ChevronDown className="h-4 w-4" />}
          </button>
          <button
            onClick={onRefresh}
            className="inline-flex items-center gap-1 rounded-md border border-slate-700 bg-slate-800 px-2.5 py-1 text-xs text-slate-300"
          >
            <RefreshCw className="h-3.5 w-3.5" />
            刷新持仓
          </button>
        </div>

        {posExpanded && (
          <>
            {openPositions.length === 0 ? (
              <div className="text-xs text-slate-500 py-5 text-center border border-dashed border-slate-800 rounded-lg">
                当前暂无活跃持仓
              </div>
            ) : (
              <div className="grid grid-cols-1 md:grid-cols-2 lg:grid-cols-3 gap-3">
                {openPositions.map((p: PositionRecord) => {
                  const uPnl = Number(p.unrealized_pnl_usdc ?? 0);
                  const cost = Number(p.cost_basis_usdc ?? 0);
                  const pct = cost > 0 ? (uPnl / cost) * 100 : 0;
                  return (
                    <div
                      key={p.position_id}
                      className="rounded-lg border border-slate-700/80 bg-slate-950/70 p-3 text-xs space-y-2"
                    >
                      <div className="flex items-center justify-between">
                        <div>
                          <span className="font-semibold text-slate-100">{p.city}</span>
                          <span className="ml-1.5 font-mono text-cyan-300">{p.bucket_label}</span>
                        </div>
                        <span
                          className={`rounded px-1.5 py-0.5 text-[10px] font-bold ${
                            p.outcome === 'YES'
                              ? 'bg-emerald-500/20 text-emerald-300'
                              : 'bg-rose-500/20 text-rose-300'
                          }`}
                        >
                          持有 {p.outcome}
                        </span>
                      </div>

                      <div className="grid grid-cols-2 gap-1.5 font-mono text-[11px] text-slate-300">
                        <span>份额: {p.shares}</span>
                        <span>均价: {p.avg_entry_price}</span>
                        <span>现价: {p.mark_price ?? '-'}</span>
                        <span>市值: ${p.market_value_usdc ?? '-'}</span>
                      </div>

                      <div
                        className="text-[11px] text-slate-400 truncate"
                        title={
                          p.strategy_name && p.strategy_name !== p.strategy_id
                            ? `${p.strategy_name} (${p.strategy_id})`
                            : p.strategy_id
                        }
                      >
                        策略: {p.strategy_name || p.strategy_id}
                      </div>

                      <div className="flex items-center justify-between pt-1.5 border-t border-slate-800">
                        <span
                          className={`font-mono font-semibold ${
                            uPnl >= 0 ? 'text-emerald-400' : 'text-rose-400'
                          }`}
                        >
                          {uPnl >= 0 ? '+' : ''}${uPnl.toFixed(2)} ({pct >= 0 ? '+' : ''}
                          {pct.toFixed(1)}%)
                        </span>
                        <button
                          disabled={busy || !snapshot?.signer_ready}
                          title={
                            snapshot?.signer_ready
                              ? '立即以 IOC 市价卖出平仓'
                              : '未配置实盘私钥（只读模式）'
                          }
                          onClick={() =>
                            setConfirmState({
                              title: '确认 IOC 市价平仓',
                              description: `标的：${p.city} ${p.bucket_label} (${p.outcome})\n持仓份额：${p.shares} 份\n当前参考买一价：${p.mark_price ?? '-'}\n\n确认立即以 IOC 市价卖出平仓？`,
                              confirmLabel: '确认平仓',
                              action: async () => {
                                const res = await api.closePosition(p.position_id);
                                onToast(`平仓指令已提交：${res.message}`);
                              },
                            })
                          }
                          className="rounded-md bg-rose-600/80 hover:bg-rose-500 disabled:opacity-40 disabled:cursor-not-allowed px-2.5 py-1 text-[11px] font-medium text-white"
                        >
                          IOC 市价平仓
                        </button>
                      </div>
                    </div>
                  );
                })}
              </div>
            )}
          </>
        )}
      </div>

      {/* 完整 12 列交易与订单流水表 */}
      <div className="rounded-xl border border-slate-800 bg-[#131b2b] p-4 shadow-lg">
        <div className="flex flex-wrap items-center justify-between gap-2 mb-3">
          <h3 className="text-sm font-semibold text-slate-100">
            交易记录与订单流水 ({filteredHistory.length})
          </h3>
          <div className="flex items-center gap-1.5">
            {(
              [
                ['ALL', '全部'],
                ['FILLED', '已成交'],
                ['CANCELLED', '已撤/过期'],
                ['FAILED', '失败/拦截'],
              ] as const
            ).map(([k, label]) => (
              <button
                key={k}
                onClick={() => setHistoryFilter(k)}
                className={`rounded-md px-2.5 py-1 text-xs ${
                  historyFilter === k
                    ? 'bg-cyan-500/20 text-cyan-300 border border-cyan-500/40'
                    : 'bg-slate-900 text-slate-400 hover:text-slate-200'
                }`}
              >
                {label}
              </button>
            ))}
          </div>
        </div>

        <div className="overflow-x-auto">
          <table className="w-full text-left text-xs">
            <thead className="bg-slate-950/70 text-[11px] text-slate-400 border-b border-slate-800">
              <tr>
                <th className="px-2.5 py-2">时间</th>
                <th className="px-2.5 py-2">城市</th>
                <th className="px-2.5 py-2">温度档位</th>
                <th className="px-2.5 py-2">方向</th>
                <th className="px-2.5 py-2">订单类型</th>
                <th className="px-2.5 py-2">策略</th>
                <th className="px-2.5 py-2">委托价</th>
                <th className="px-2.5 py-2">成交均价</th>
                <th className="px-2.5 py-2">成交/委托份额</th>
                <th className="px-2.5 py-2">金额(U)</th>
                <th className="px-2.5 py-2">手续费</th>
                <th className="px-2.5 py-2">状态</th>
              </tr>
            </thead>
            <tbody className="divide-y divide-slate-800/60 font-mono text-[11px]">
              {filteredHistory.length === 0 ? (
                <tr>
                  <td colSpan={12} className="px-3 py-8 text-center text-slate-500 font-sans">
                    暂无历史订单与成交记录
                  </td>
                </tr>
              ) : (
                filteredHistory.map((o) => (
                  <tr key={o.order_id} className="hover:bg-slate-900/50">
                    <td className="px-2.5 py-2 text-slate-400 whitespace-nowrap">
                      {new Date(o.created_ts * 1000).toLocaleString('zh-CN', { hour12: false })}
                    </td>
                    <td className="px-2.5 py-2 font-sans text-slate-100">{o.city}</td>
                    <td className="px-2.5 py-2 text-cyan-300">{o.bucket_label}</td>
                    <td className="px-2.5 py-2">
                      <span
                        className={
                          o.side === 'BUY' ? 'text-emerald-400 font-semibold' : 'text-amber-300 font-semibold'
                        }
                      >
                        {o.side === 'BUY' ? '买' : '卖'} {o.outcome}
                      </span>
                    </td>
                    <td className="px-2.5 py-2 text-slate-300">{o.order_kind}</td>
                    <td
                      className="px-2.5 py-2 font-sans text-slate-200 max-w-[180px] truncate"
                      title={[
                        o.strategy_name && o.strategy_name !== o.strategy_id
                          ? `${o.strategy_name} (${o.strategy_id})`
                          : o.strategy_id,
                        o.reason,
                      ]
                        .filter(Boolean)
                        .join('\n')}
                    >
                      {o.strategy_name || o.strategy_id}
                    </td>
                    <td className="px-2.5 py-2 text-slate-300">{o.limit_price}</td>
                    <td className="px-2.5 py-2 text-emerald-300">
                      {Number(o.avg_fill_price) > 0 ? o.avg_fill_price : '-'}
                    </td>
                    <td className="px-2.5 py-2 text-slate-300">
                      {o.shares_filled} / {o.shares_requested}
                    </td>
                    <td className="px-2.5 py-2 text-slate-100">${o.amount_usdc}</td>
                    <td className="px-2.5 py-2 text-slate-400">${o.fee_usdc}</td>
                    <td className="px-2.5 py-2 font-sans" title={o.error_msg || o.reason}>
                      {renderStateBadge(o.state)}
                    </td>
                  </tr>
                ))
              )}
            </tbody>
          </table>
        </div>
      </div>

      <ConfirmModal
        open={confirmState !== null}
        title={confirmState?.title ?? ''}
        description={confirmState?.description ?? ''}
        confirmLabel={confirmState?.confirmLabel}
        danger={confirmState?.danger ?? true}
        loading={busy}
        onConfirm={executeConfirm}
        onCancel={() => setConfirmState(null)}
      />
    </div>
  );
};
