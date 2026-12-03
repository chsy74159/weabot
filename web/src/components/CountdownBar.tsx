import React, { useEffect, useState } from 'react';
import type { TimerSnapshot } from '../types/api';

interface CountdownBarProps {
  timer: TimerSnapshot;
  snapshotTs: number;
}

export const CountdownBar: React.FC<CountdownBarProps> = ({ timer, snapshotTs }) => {
  const [nowSec, setNowSec] = useState(() => Date.now() / 1000);

  useEffect(() => {
    if (timer.status !== 'TIMING' || timer.target_seconds <= 0) return;
    const id = window.setInterval(() => setNowSec(Date.now() / 1000), 500);
    return () => window.clearInterval(id);
  }, [timer.status, timer.target_seconds]);

  if (timer.target_seconds <= 0) {
    return (
      <div className="text-[11px] font-mono text-emerald-400">
        Instant ({timer.status})
      </div>
    );
  }

  const drift = timer.status === 'TIMING' && timer.last_passed ? Math.max(0, nowSec - snapshotTs) : 0;
  const effectiveElapsed = Math.min(timer.target_seconds, timer.elapsed_seconds + drift);
  const pct = Math.min(100, Math.round((effectiveElapsed / timer.target_seconds) * 100));

  return (
    <div className="space-y-1">
      <div className="flex items-center justify-between text-[11px] font-mono">
        <span className={timer.status === 'TRIGGERED' ? 'text-emerald-400' : 'text-slate-300'}>
          {Math.round(effectiveElapsed)}s / {timer.target_seconds}s
        </span>
        <span className="text-slate-400">
          duty {(timer.duty_cycle * 100).toFixed(0)}%
        </span>
      </div>
      <div className="h-1.5 w-full rounded-full bg-slate-800 overflow-hidden">
        <div
          className={`h-full transition-all duration-300 ${
            timer.status === 'TRIGGERED'
              ? 'bg-emerald-400'
              : timer.last_passed
                ? 'bg-sky-400'
                : 'bg-amber-400'
          }`}
          style={{ width: `${pct}%` }}
        />
      </div>
    </div>
  );
};
