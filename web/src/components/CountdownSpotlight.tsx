import React from 'react';
import { Timer, Zap } from 'lucide-react';
import type { CandidateView } from '../types/api';
import { CountdownBar } from './CountdownBar';

interface CountdownSpotlightProps {
  candidates: CandidateView[];
  serverOffsetSec: number;
}

export const CountdownSpotlight: React.FC<CountdownSpotlightProps> = ({
  candidates,
  serverOffsetSec,
}) => {
  const active = candidates.filter((c) =>
    ['TIMING', 'TRIGGERED', 'COOLDOWN'].includes(c.timer.status),
  );
  if (active.length === 0) return null;

  return (
    <div className="mb-4 rounded-xl border border-cyan-500/30 bg-gradient-to-r from-cyan-950/60 via-[#131b2b] to-emerald-950/50 p-3.5 shadow-lg">
      <div className="flex items-center justify-between mb-2.5">
        <div className="flex items-center gap-2 text-xs font-semibold text-cyan-300">
          <Timer className="h-4 w-4 animate-pulse" />
          <span>倒计时聚光灯 · 当前有 {active.length} 个达标/冷却候选标的</span>
        </div>
        <span className="text-[11px] text-slate-400">满足持续维持时间后将自动实盘执行</span>
      </div>

      <div className="grid grid-cols-1 md:grid-cols-2 lg:grid-cols-3 gap-2.5">
        {active.slice(0, 6).map((c) => (
          <div
            key={`${c.strategy_id}:${c.token_id}`}
            className="rounded-lg border border-slate-700/80 bg-slate-950/70 p-2.5"
          >
            <div className="flex items-center justify-between gap-2 mb-1.5">
              <div className="truncate">
                <span className="text-xs font-semibold text-slate-100">{c.city}</span>
                <span className="mx-1.5 text-xs text-cyan-300 font-mono">{c.bucket_label}</span>
                <span
                  className={`rounded px-1.5 py-0.5 text-[10px] font-bold ${
                    c.outcome === 'YES'
                      ? 'bg-emerald-500/15 text-emerald-300'
                      : 'bg-rose-500/15 text-rose-300'
                  }`}
                >
                  买 {c.outcome}
                </span>
              </div>
              <span className="text-[10px] text-slate-400 truncate max-w-[110px] flex items-center gap-1">
                <Zap className="h-3 w-3 text-amber-400 shrink-0" />
                {c.strategy_name}
              </span>
            </div>

            <div className="flex items-center justify-between text-[11px] font-mono text-slate-300 mb-1.5">
              <span>买一 {c.best_bid ?? '-'}</span>
              <span>卖一 {c.best_ask ?? '-'}</span>
              <span>点差 {c.spread ?? '-'}</span>
              <span>深度 ${c.ask_depth_usdc}</span>
            </div>

            <CountdownBar timer={c.timer} serverOffsetSec={serverOffsetSec} />
          </div>
        ))}
      </div>
    </div>
  );
};
