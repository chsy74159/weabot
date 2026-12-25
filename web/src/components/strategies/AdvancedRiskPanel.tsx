import React, { useEffect, useState } from 'react';
import { ChevronDown, ChevronUp, ShieldAlert } from 'lucide-react';
import type { RuntimeSettingsData } from '../../types/api';

interface ClampedIntInputProps {
  value: number;
  fallback: number;
  min: number;
  max: number;
  onCommit: (value: number) => void;
  className?: string;
}

const ClampedIntInput: React.FC<ClampedIntInputProps> = ({
  value,
  fallback,
  min,
  max,
  onCommit,
  className,
}) => {
  const [draft, setDraft] = useState(String(value));
  const [focused, setFocused] = useState(false);

  useEffect(() => {
    if (!focused) {
      setDraft(String(value));
    }
  }, [value, focused]);

  return (
    <input
      type="number"
      min={min}
      max={max}
      value={draft}
      onFocus={() => setFocused(true)}
      onChange={(e) => {
        const raw = e.target.value;
        setDraft(raw);
        if (raw.trim() === '') return;
        const parsed = Number(raw);
        if (Number.isInteger(parsed) && parsed >= min && parsed <= max) {
          onCommit(parsed);
        }
      }}
      onBlur={() => {
        setFocused(false);
        const trimmed = draft.trim();
        const parsed = trimmed === '' ? Number.NaN : Number(trimmed);
        const base = Number.isFinite(parsed) ? Math.trunc(parsed) : fallback;
        const clamped = Math.min(max, Math.max(min, base));
        setDraft(String(clamped));
        if (clamped !== value) {
          onCommit(clamped);
        }
      }}
      onKeyDown={(e) => {
        if (e.key === 'Enter') {
          e.preventDefault();
          e.currentTarget.blur();
        }
      }}
      className={className}
    />
  );
};

interface AdvancedRiskPanelProps {
  runtime: RuntimeSettingsData;
  onUpdate: (patch: Partial<RuntimeSettingsData>) => void;
}

/** Collapsible advanced METAR hard-gate, timer mode, and Position Guardian stop-loss panel. */
export const AdvancedRiskPanel: React.FC<AdvancedRiskPanelProps> = ({ runtime, onUpdate }) => {
  const [open, setOpen] = useState(false);

  return (
    <div className="rounded-lg border border-amber-500/30 bg-amber-950/15 overflow-hidden">
      <button
        type="button"
        onClick={() => setOpen((v) => !v)}
        className="w-full flex items-center justify-between px-3 py-2 text-xs font-semibold text-amber-300"
      >
        <span className="flex items-center gap-1.5">
          <ShieldAlert className="h-4 w-4" />
          高级增强开关（Weabot 2.0 扩展，默认关闭以贴合原版行为）
        </span>
        {open ? <ChevronUp className="h-4 w-4" /> : <ChevronDown className="h-4 w-4" />}
      </button>
      {open && (
        <div className="p-3 pt-1 space-y-2.5 border-t border-amber-500/20">
          <label className="flex items-center justify-between text-slate-200">
            <span>METAR 实测硬门控（强制要求最新 METAR 且实测降温回落 1°C/2°F）</span>
            <input
              type="checkbox"
              checked={runtime.metar_hard_gate_enabled}
              onChange={(e) => onUpdate({ metar_hard_gate_enabled: e.target.checked })}
              className="accent-amber-500"
            />
          </label>
          <label className="flex items-center justify-between text-slate-200">
            <span>仅叠加 METAR 实测超温拦截（不强制要求降温回落）</span>
            <input
              type="checkbox"
              checked={runtime.metar_breach_guard_enabled}
              onChange={(e) => onUpdate({ metar_breach_guard_enabled: e.target.checked })}
              className="accent-amber-500"
            />
          </label>
          <div className="flex items-center justify-between text-slate-200">
            <span>持续倒计时器算法</span>
            <select
              value={runtime.sustain_timer_mode}
              onChange={(e) =>
                onUpdate({
                  sustain_timer_mode: e.target.value as 'debounce_8s' | 'duty_cycle',
                })
              }
              className="rounded border border-slate-700 bg-slate-950 px-2 py-1 text-slate-100"
            >
              <option value="debounce_8s">原版 8s 防抖连续计时 (默认)</option>
              <option value="duty_cycle">滚动占空比计时 (Weabot 2.0)</option>
            </select>
          </div>
          <div className="pt-2 border-t border-slate-800 space-y-2">
            <label className="flex items-center justify-between text-rose-300 font-semibold">
              <span>Position Guardian 自动市价止损（高风险，默认关闭）</span>
              <input
                type="checkbox"
                checked={runtime.guardian_enabled}
                onChange={(e) => onUpdate({ guardian_enabled: e.target.checked })}
                className="accent-rose-500"
              />
            </label>
            {runtime.guardian_enabled && (
              <div className="grid grid-cols-3 gap-2">
                <div>
                  <label className="block text-[10px] text-slate-400">上界温度缓冲 °C</label>
                  <input
                    type="number"
                    step="0.1"
                    value={runtime.stop_loss_temp_buffer_c}
                    onChange={(e) => onUpdate({ stop_loss_temp_buffer_c: e.target.value })}
                    className="w-full rounded border border-slate-700 bg-slate-950 px-2 py-1 font-mono text-slate-100"
                  />
                </div>
                <div>
                  <label className="block text-[10px] text-slate-400">邻档买一触发线</label>
                  <input
                    type="number"
                    step="0.05"
                    value={runtime.stop_loss_higher_bid_trigger}
                    onChange={(e) => onUpdate({ stop_loss_higher_bid_trigger: e.target.value })}
                    className="w-full rounded border border-slate-700 bg-slate-950 px-2 py-1 font-mono text-slate-100"
                  />
                </div>
                <div>
                  <label className="block text-[10px] text-slate-400">回撤比例线</label>
                  <input
                    type="number"
                    step="0.02"
                    value={runtime.stop_loss_price_ratio}
                    onChange={(e) => onUpdate({ stop_loss_price_ratio: e.target.value })}
                    className="w-full rounded border border-slate-700 bg-slate-950 px-2 py-1 font-mono text-slate-100"
                  />
                </div>
              </div>
            )}
          </div>
          <div className="pt-2 border-t border-slate-800 space-y-2">
            <label className="flex items-center justify-between text-cyan-300 font-semibold">
              <span>NEX 每日维护窗口保护（自动暂停新开仓并预撤限价买单，默认关闭）</span>
              <input
                type="checkbox"
                checked={Boolean(runtime.nex_maintenance_guard_enabled)}
                onChange={(e) => onUpdate({ nex_maintenance_guard_enabled: e.target.checked })}
                className="accent-cyan-500"
              />
            </label>
            {runtime.nex_maintenance_guard_enabled && (
              <div className="grid grid-cols-4 gap-2">
                <div>
                  <label className="block text-[10px] text-slate-400">维护开始 (UTC时)</label>
                  <ClampedIntInput
                    min={0}
                    max={23}
                    value={runtime.nex_maintenance_utc_hour ?? 15}
                    fallback={15}
                    onCommit={(v) => onUpdate({ nex_maintenance_utc_hour: v })}
                    className="w-full rounded border border-slate-700 bg-slate-950 px-2 py-1 font-mono text-slate-100"
                  />
                </div>
                <div>
                  <label className="block text-[10px] text-slate-400">维护开始 (UTC分)</label>
                  <ClampedIntInput
                    min={0}
                    max={59}
                    value={runtime.nex_maintenance_utc_minute ?? 0}
                    fallback={0}
                    onCommit={(v) => onUpdate({ nex_maintenance_utc_minute: v })}
                    className="w-full rounded border border-slate-700 bg-slate-950 px-2 py-1 font-mono text-slate-100"
                  />
                </div>
                <div>
                  <label className="block text-[10px] text-slate-400">提前撤单 (分钟)</label>
                  <ClampedIntInput
                    min={0}
                    max={60}
                    value={runtime.nex_maintenance_pre_cancel_minutes ?? 5}
                    fallback={5}
                    onCommit={(v) => onUpdate({ nex_maintenance_pre_cancel_minutes: v })}
                    className="w-full rounded border border-slate-700 bg-slate-950 px-2 py-1 font-mono text-slate-100"
                  />
                </div>
                <div>
                  <label className="block text-[10px] text-slate-400">持续时长 (分钟)</label>
                  <ClampedIntInput
                    min={5}
                    max={180}
                    value={runtime.nex_maintenance_duration_minutes ?? 60}
                    fallback={60}
                    onCommit={(v) => onUpdate({ nex_maintenance_duration_minutes: v })}
                    className="w-full rounded border border-slate-700 bg-slate-950 px-2 py-1 font-mono text-slate-100"
                  />
                </div>
              </div>
            )}
          </div>
        </div>
      )}
    </div>
  );
};
