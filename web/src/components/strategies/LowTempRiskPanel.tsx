import React from 'react';
import type { PeakCheckMode, RuntimeSettingsData, WeatherRiskAction } from '../../types/api';

interface LowTempRiskPanelProps {
  runtime: RuntimeSettingsData;
  onUpdate: (patch: Partial<RuntimeSettingsData>) => void;
}

/** Low-temperature trough detection, cold-front guard, and weather risk panel. */
export const LowTempRiskPanel: React.FC<LowTempRiskPanelProps> = ({ runtime, onUpdate }) => {
  return (
    <div className="space-y-3">
      <div className="grid grid-cols-2 sm:grid-cols-3 gap-2.5">
        <div>
          <label className="block text-slate-400 mb-1">默认达谷小时 (当地)</label>
          <input
            type="number"
            min="0"
            max="23"
            value={runtime.trough_default_hour}
            onChange={(e) => onUpdate({ trough_default_hour: Number(e.target.value) })}
            className="w-full rounded-lg border border-slate-700 bg-slate-950 px-2.5 py-1.5 font-mono text-slate-100"
          />
        </div>
        <div>
          <label className="block text-slate-400 mb-1">达谷判定模式</label>
          <select
            value={runtime.trough_check_mode}
            onChange={(e) => onUpdate({ trough_check_mode: e.target.value as PeakCheckMode })}
            className="w-full rounded-lg border border-slate-700 bg-slate-950 px-2.5 py-1.5 text-slate-100"
          >
            <option value="time_or_weather">时间或气象 (默认)</option>
            <option value="time_and_weather">时间且气象</option>
            <option value="weather_only">仅气象预测谷值</option>
            <option value="time_only">仅时间窗口</option>
          </select>
        </div>
        <div>
          <label className="block text-slate-400 mb-1">多谷延迟容差 (°C)</label>
          <input
            type="number"
            step="0.1"
            value={runtime.trough_tolerance_deg}
            onChange={(e) => onUpdate({ trough_tolerance_deg: e.target.value })}
            className="w-full rounded-lg border border-slate-700 bg-slate-950 px-2.5 py-1.5 font-mono text-slate-100"
          />
        </div>
        <div>
          <label className="block text-slate-400 mb-1">低温单标的限额 (U)</label>
          <input
            type="number"
            step="1"
            value={runtime.low_default_target_cap_usdc}
            onChange={(e) => onUpdate({ low_default_target_cap_usdc: e.target.value })}
            className="w-full rounded-lg border border-slate-700 bg-slate-950 px-2.5 py-1.5 font-mono text-slate-100"
          />
        </div>
        <div>
          <label className="block text-slate-400 mb-1">冷锋探底缓冲 (°C)</label>
          <input
            type="number"
            step="0.1"
            value={runtime.low_temp_cold_front_margin_deg}
            onChange={(e) => onUpdate({ low_temp_cold_front_margin_deg: e.target.value })}
            className="w-full rounded-lg border border-slate-700 bg-slate-950 px-2.5 py-1.5 font-mono text-slate-100"
          />
        </div>
        <div className="flex items-end pb-1">
          <label className="inline-flex items-center gap-1.5 text-sky-300">
            <input
              type="checkbox"
              checked={runtime.low_temp_cold_front_guard}
              onChange={(e) => onUpdate({ low_temp_cold_front_guard: e.target.checked })}
              className="accent-sky-500"
            />
            冷锋二次探底保护
          </label>
        </div>
      </div>

      {/* 低温气象与日落时序风控 */}
      <div className="rounded-lg border border-slate-800 bg-slate-950/60 p-3 space-y-2.5">
        <div className="flex flex-wrap items-center justify-between gap-2">
          <label className="inline-flex items-center gap-2 font-semibold text-slate-200">
            <input
              type="checkbox"
              checked={runtime.low_weather_risk_enabled}
              onChange={(e) => onUpdate({ low_weather_risk_enabled: e.target.checked })}
              className="accent-emerald-500"
            />
            启用低温盘气象风控
          </label>
          <label className="inline-flex items-center gap-2 text-sky-300">
            <input
              type="checkbox"
              checked={runtime.low_weather_timing_risk_enabled}
              onChange={(e) => onUpdate({ low_weather_timing_risk_enabled: e.target.checked })}
              className="accent-sky-500"
            />
            启用日落/晨间时序风控
          </label>
        </div>

        <div className="grid grid-cols-2 sm:grid-cols-4 gap-2.5">
          <div>
            <label className="block text-slate-400 mb-1">风控动作</label>
            <select
              value={runtime.low_weather_risk_action}
              onChange={(e) =>
                onUpdate({ low_weather_risk_action: e.target.value as WeatherRiskAction })
              }
              className="w-full rounded border border-slate-700 bg-slate-950 px-2 py-1 text-slate-100"
            >
              <option value="prohibit">禁止买入</option>
              <option value="limit_amount">限额买入</option>
            </select>
          </div>
          <div>
            <label className="block text-slate-400 mb-1">限额上限 (USDC)</label>
            <input
              type="number"
              step="0.5"
              value={runtime.low_weather_risk_max_amount}
              onChange={(e) => onUpdate({ low_weather_risk_max_amount: e.target.value })}
              className="w-full rounded border border-slate-700 bg-slate-950 px-2 py-1 font-mono text-slate-100"
            />
          </div>
          <div>
            <label className="block text-slate-400 mb-1">降水概率阈值 (%)</label>
            <input
              type="number"
              min="0"
              max="100"
              value={runtime.low_weather_risk_prob_threshold}
              onChange={(e) =>
                onUpdate({ low_weather_risk_prob_threshold: Number(e.target.value) })
              }
              className="w-full rounded border border-slate-700 bg-slate-950 px-2 py-1 font-mono text-slate-100"
            />
          </div>
          <div>
            <label className="block text-slate-400 mb-1">日落后延后 (分钟)</label>
            <input
              type="number"
              value={runtime.low_weather_timing_sunset_delay_minutes}
              onChange={(e) =>
                onUpdate({
                  low_weather_timing_sunset_delay_minutes: Number(e.target.value),
                })
              }
              className="w-full rounded border border-slate-700 bg-slate-950 px-2 py-1 font-mono text-slate-100"
            />
          </div>
        </div>

        <div className="flex flex-wrap gap-4 pt-1 text-slate-300">
          <label className="inline-flex items-center gap-1.5">
            <input
              type="checkbox"
              checked={runtime.low_weather_risk_trigger_rain}
              onChange={(e) => onUpdate({ low_weather_risk_trigger_rain: e.target.checked })}
            />
            降雨触发
          </label>
          <label className="inline-flex items-center gap-1.5">
            <input
              type="checkbox"
              checked={runtime.low_weather_risk_trigger_unstable}
              onChange={(e) => onUpdate({ low_weather_risk_trigger_unstable: e.target.checked })}
            />
            雷暴/不稳定天气触发
          </label>
          <label className="inline-flex items-center gap-1.5">
            <input
              type="checkbox"
              checked={runtime.low_weather_risk_restrict_no}
              onChange={(e) => onUpdate({ low_weather_risk_restrict_no: e.target.checked })}
            />
            同样限制买 NO
          </label>
        </div>
      </div>
    </div>
  );
};
