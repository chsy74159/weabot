import React, { useMemo, useState } from 'react';
import { ChevronDown, ChevronUp, Download, RefreshCw, Terminal } from 'lucide-react';
import type { LogEntry } from '../types/api';
import { api } from '../lib/apiClient';

interface LogDrawerProps {
  logs: LogEntry[];
  onRefresh: () => void;
  onToast: (msg: string, isError?: boolean) => void;
}

type LogFilter = 'ALL' | 'FAST' | 'REFLOW' | 'ORDER' | 'ERROR';

export const LogDrawer: React.FC<LogDrawerProps> = ({ logs, onRefresh, onToast }) => {
  const [expanded, setExpanded] = useState(true);
  const [filter, setFilter] = useState<LogFilter>('ALL');

  const filtered = useMemo(() => {
    if (filter === 'ALL') return logs;
    if (filter === 'FAST') return logs.filter((l) => l.message.includes('迅捷下单'));
    if (filter === 'REFLOW') return logs.filter((l) => l.message.includes('资金回流'));
    if (filter === 'ORDER')
      return logs.filter(
        (l) => l.message.includes('下单') || l.message.includes('买入') || l.message.includes('挂单'),
      );
    return logs.filter(
      (l) => l.level === 'ERROR' || l.level === 'CRITICAL' || l.level === 'WARNING',
    );
  }, [logs, filter]);

  const handleDownload = async () => {
    try {
      await api.downloadLogs();
      onToast('已导出系统日志 (.log)');
    } catch (err) {
      onToast(err instanceof Error ? err.message : '导出日志失败', true);
    }
  };

  return (
    <div className="mt-6 rounded-xl border border-slate-800 bg-[#0d1320] shadow-xl overflow-hidden">
      <div className="flex flex-wrap items-center justify-between gap-2 px-4 py-2.5 bg-[#131b2b] border-b border-slate-800">
        <button
          onClick={() => setExpanded((v) => !v)}
          className="flex items-center gap-2 text-xs font-semibold text-slate-200 hover:text-cyan-300 transition"
        >
          <Terminal className="h-4 w-4 text-emerald-400" />
          <span>实时系统日志终端 ({filtered.length})</span>
          {expanded ? <ChevronDown className="h-4 w-4" /> : <ChevronUp className="h-4 w-4" />}
        </button>

        <div className="flex flex-wrap items-center gap-1.5">
          {(
            [
              ['ALL', '全部'],
              ['ORDER', '交易/挂单'],
              ['FAST', '迅捷下单'],
              ['REFLOW', '资金回流'],
              ['ERROR', '告警/错误'],
            ] as [LogFilter, string][]
          ).map(([k, label]) => (
            <button
              key={k}
              onClick={() => setFilter(k)}
              className={`rounded-md px-2 py-1 text-[11px] transition ${
                filter === k
                  ? 'bg-cyan-500/20 text-cyan-300 border border-cyan-500/40'
                  : 'text-slate-400 hover:text-slate-200 bg-slate-900/60'
              }`}
            >
              {label}
            </button>
          ))}

          <button
            onClick={onRefresh}
            className="ml-1 inline-flex items-center gap-1 rounded-md border border-slate-700 bg-slate-800/80 hover:bg-slate-700 px-2.5 py-1 text-[11px] text-slate-200"
          >
            <RefreshCw className="h-3 w-3" />
            刷新
          </button>
          <button
            onClick={handleDownload}
            className="inline-flex items-center gap-1 rounded-md border border-emerald-500/40 bg-emerald-500/15 hover:bg-emerald-500/25 px-2.5 py-1 text-[11px] text-emerald-300"
          >
            <Download className="h-3 w-3" />
            下载日志 (.log)
          </button>
        </div>
      </div>

      {expanded && (
        <div className="max-h-56 overflow-y-auto p-3 font-mono text-[11px] leading-relaxed space-y-1">
          {filtered.length === 0 ? (
            <div className="text-slate-500 text-center py-6">暂无匹配的实时日志记录</div>
          ) : (
            filtered.map((entry, idx) => {
              const t = new Date(entry.ts * 1000).toLocaleTimeString('zh-CN', { hour12: false });
              const color =
                entry.level === 'ERROR' || entry.level === 'CRITICAL'
                  ? 'text-rose-400'
                  : entry.level === 'WARNING'
                  ? 'text-amber-300'
                  : entry.message.includes('[迅捷下单]')
                  ? 'text-fuchsia-300'
                  : entry.message.includes('[资金回流]')
                  ? 'text-cyan-300'
                  : 'text-slate-300';
              return (
                <div key={`${entry.ts}-${idx}`} className="flex gap-2 hover:bg-slate-900/60 px-1.5 rounded">
                  <span className="text-slate-500 shrink-0">[{t}]</span>
                  <span
                    className={`shrink-0 w-16 font-semibold ${
                      entry.level === 'ERROR' || entry.level === 'CRITICAL'
                        ? 'text-rose-400'
                        : entry.level === 'WARNING'
                        ? 'text-amber-400'
                        : 'text-emerald-400'
                    }`}
                  >
                    {entry.level}
                  </span>
                  <span className={`${color} break-all`}>{entry.message}</span>
                </div>
              );
            })
          )}
        </div>
      )}
    </div>
  );
};
