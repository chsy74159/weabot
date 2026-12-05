import React, { useEffect, useState } from 'react';
import type { TimerView } from '../types/api';

interface CountdownBarProps {
  timer: TimerView;
  serverOffsetSec: number;
  compact?: boolean;
}

function formatSec(sec: number): string {
  const s = Math.max(0, Math.round(sec));
  const mm = Math.floor(s / 60);
  const ss = s % 60;
  return mm > 0 ? `${mm}分${String(ss).padStart(2, '0')}秒` : `${ss}秒`;
}

export const CountdownBar: React.FC<CountdownBarProps> = ({
  timer,
  serverOffsetSec,
  compact = false,
}) => {
  const [nowSec, setNowSec] = useState(() => Date.now() / 1000 + serverOffsetSec);

  useEffect(() => {
    if (timer.status !== 'TIMING' && timer.status !== 'COOLDOWN') return;
    const id = window.setInterval(() => {
      setNowSec(Date.now() / 1000 + serverOffsetSec);
    }, 250);
    return () => window.clearInterval(id);
  }, [timer.status, serverOffsetSec]);

  if (timer.status === 'COOLDOWN') {
    const rem = timer.cooldown_until
      ? Math.max(0, timer.cooldown_until - nowSec)
      : timer.remaining_seconds ?? 0;
    return (
      <div className={compact ? 'min-w-[96px]' : 'w-full'}>
        <div className="flex items-center justify-between text-[11px] font-mono text-amber-300 mb-0.5">
          <span>冷却中</span>
          <span>{formatSec(rem)}</span>
        </div>
        <div className="h-1.5 rounded-full bg-slate-800 overflow-hidden">
          <div className="h-full bg-amber-500/80 w-full animate-pulse" />
        </div>
      </div>
    );
  }

  if (timer.status === 'TRIGGERED') {
    return (
      <div className={compact ? 'min-w-[96px]' : 'w-full'}>
        <div className="flex items-center justify-between text-[11px] font-mono text-emerald-300 mb-0.5">
          <span>已达标触发</span>
          <span>100%</span>
        </div>
        <div className="h-1.5 rounded-full bg-slate-800 overflow-hidden">
          <div className="h-full bg-emerald-400 w-full" />
        </div>
      </div>
    );
  }

  if (timer.status !== 'TIMING') {
    return (
      <span className="text-[11px] text-slate-500 font-mono">待机</span>
    );
  }

  const target = Math.max(1, timer.target_seconds || 1);
  const elapsed =
    timer.started_at != null ? Math.max(0, nowSec - timer.started_at) : timer.elapsed_seconds;
  const remaining = Math.max(0, target - elapsed);
  const pct = Math.min(100, Math.max(0, (elapsed / target) * 100));

  return (
    <div className={compact ? 'min-w-[110px]' : 'w-full'}>
      <div className="flex items-center justify-between text-[11px] font-mono text-cyan-300 mb-0.5">
        <span>倒计时</span>
        <span>剩 {formatSec(remaining)}</span>
      </div>
      <div className="h-1.5 rounded-full bg-slate-800 overflow-hidden">
        <div
          className="h-full bg-gradient-to-r from-cyan-500 to-emerald-400 transition-all duration-200"
          style={{ width: `${pct.toFixed(1)}%` }}
        />
      </div>
    </div>
  );
};
