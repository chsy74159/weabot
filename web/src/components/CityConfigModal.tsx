import React, { useEffect, useState } from 'react';
import { MapPin, X } from 'lucide-react';
import type { StationView } from '../types/api';

interface CityConfigModalProps {
  station: StationView | null;
  saving?: boolean;
  onSave: (
    city: string,
    payload: {
      enabled: boolean;
      daily_cap_usdc: string | null;
      peak_hour: number | null;
      trough_hour: number | null;
      foehn_sector_start_deg?: number | null;
      foehn_sector_end_deg?: number | null;
      is_coastal_override?: boolean | null;
    },
  ) => Promise<boolean>;
  onClose: () => void;
}

export const CityConfigModal: React.FC<CityConfigModalProps> = ({
  station,
  saving = false,
  onSave,
  onClose,
}) => {
  const [enabled, setEnabled] = useState(true);
  const [dailyCap, setDailyCap] = useState('');
  const [peakHour, setPeakHour] = useState('');
  const [troughHour, setTroughHour] = useState('');
  const [foehnStart, setFoehnStart] = useState('');
  const [foehnEnd, setFoehnEnd] = useState('');
  const [foehnError, setFoehnError] = useState<string | null>(null);
  const [coastalMode, setCoastalMode] = useState<'default' | 'coastal' | 'inland'>('default');

  useEffect(() => {
    if (!station) return;
    setEnabled(station.enabled);
    setDailyCap(station.daily_cap_override_usdc != null ? station.daily_cap_override_usdc : '');
    setPeakHour(station.peak_hour_override != null ? String(station.peak_hour_override) : '');
    setTroughHour(station.trough_hour_override != null ? String(station.trough_hour_override) : '');
    setFoehnStart(
      station.foehn_sector_start_deg != null ? String(station.foehn_sector_start_deg) : '',
    );
    setFoehnEnd(
      station.foehn_sector_end_deg != null ? String(station.foehn_sector_end_deg) : '',
    );
    setFoehnError(null);
    setCoastalMode(
      station.is_coastal_override === true
        ? 'coastal'
        : station.is_coastal_override === false
        ? 'inland'
        : 'default',
    );
  }, [station]);

  if (!station) return null;

  const canForceCoastal = Boolean(station.has_onshore_sectors || station.is_coastal_default);

  const defaultFoehnLabel =
    station.default_foehn_sectors && station.default_foehn_sectors.length > 0
      ? station.default_foehn_sectors.map(([s, e]) => `${s}°–${e}°`).join(', ')
      : '未预设';

  const handleSubmit = async (e: React.FormEvent) => {
    e.preventDefault();
    const startTrimmed = foehnStart.trim();
    const endTrimmed = foehnEnd.trim();
    const hasFoehnStart = startTrimmed !== '';
    const hasFoehnEnd = endTrimmed !== '';
    if (hasFoehnStart !== hasFoehnEnd) {
      setFoehnError('焚风起始角与结束角需同时填写或同时留空');
      return;
    }
    setFoehnError(null);
    const ok = await onSave(station.city, {
      enabled,
      daily_cap_usdc: dailyCap.trim() ? dailyCap.trim() : null,
      peak_hour: peakHour.trim() !== '' ? Number(peakHour) : null,
      trough_hour: troughHour.trim() !== '' ? Number(troughHour) : null,
      foehn_sector_start_deg: hasFoehnStart ? Number(startTrimmed) : null,
      foehn_sector_end_deg: hasFoehnEnd ? Number(endTrimmed) : null,
      is_coastal_override:
        coastalMode === 'coastal' ? true : coastalMode === 'inland' ? false : null,
    });
    if (ok) {
      onClose();
    }
  };

  return (
    <div className="fixed inset-0 z-50 bg-black/75 backdrop-blur-sm flex items-center justify-center p-4">
      <div className="w-full max-w-md rounded-2xl border border-slate-700 bg-[#131b2b] p-5 shadow-2xl">
        <div className="flex items-center justify-between mb-4">
          <div className="flex items-center gap-2">
            <MapPin className="h-5 w-5 text-cyan-400" />
            <div>
              <h3 className="text-base font-semibold text-slate-100">
                单城交易配置 · {station.name_cn || station.city}
              </h3>
              <p className="text-[11px] text-slate-400 font-mono">
                {station.city} ({station.icao || station.source_type}) · 时区 {station.tz_name}
              </p>
            </div>
          </div>
          <button onClick={onClose} className="text-slate-400 hover:text-slate-200 p-1">
            <X className="h-4 w-4" />
          </button>
        </div>

        <form onSubmit={handleSubmit} className="space-y-3.5 text-xs">
          <label className="flex items-center justify-between rounded-lg border border-slate-800 bg-slate-950/60 px-3 py-2.5 cursor-pointer">
            <span className="font-medium text-slate-200">允许该城市自动交易</span>
            <input
              type="checkbox"
              checked={enabled}
              onChange={(e) => setEnabled(e.target.checked)}
              className="h-4 w-4 accent-emerald-500"
            />
          </label>

          <div>
            <label className="block text-slate-400 mb-1">单城每日买入上限 (USDC，留空走全局默认)</label>
            <input
              type="number"
              step="1"
              min="0"
              value={dailyCap}
              onChange={(e) => setDailyCap(e.target.value)}
              placeholder={`默认 $${station.default_daily_cap_usdc || station.daily_cap_usdc || '50'}（留空走全局默认）`}
              className="w-full rounded-lg border border-slate-700 bg-slate-950 px-3 py-1.5 font-mono text-slate-100"
            />
            <div className="flex gap-1.5 mt-1.5">
              {['10', '20', '50', '100'].map((v) => (
                <button
                  key={v}
                  type="button"
                  onClick={() => setDailyCap(v)}
                  className="rounded border border-slate-700 bg-slate-900 hover:bg-slate-800 px-2 py-0.5 text-[11px] font-mono text-slate-300"
                >
                  ${v}
                </button>
              ))}
            </div>
          </div>

          <div className="grid grid-cols-2 gap-3">
            <div>
              <label className="block text-slate-400 mb-1">自定义高温达峰小时 (0-23)</label>
              <input
                type="number"
                min="0"
                max="23"
                value={peakHour}
                onChange={(e) => setPeakHour(e.target.value)}
                placeholder={`默认 ${station.peak_hour ?? 16}（留空走全局默认）`}
                className="w-full rounded-lg border border-slate-700 bg-slate-950 px-3 py-1.5 font-mono text-slate-100"
              />
            </div>

            <div>
              <label className="block text-slate-400 mb-1">自定义低温达谷小时 (0-23)</label>
              <input
                type="number"
                min="0"
                max="23"
                value={troughHour}
                onChange={(e) => setTroughHour(e.target.value)}
                placeholder={`默认 ${station.trough_hour ?? 8}（留空走全局默认）`}
                className="w-full rounded-lg border border-slate-700 bg-slate-950 px-3 py-1.5 font-mono text-slate-100"
              />
            </div>
          </div>

          <div className="rounded-lg border border-amber-500/25 bg-slate-950/60 p-3 space-y-2.5">
            <div className="text-[11px] font-medium text-amber-300">
              反转策略气象地形画像 (可选 · 内置焚风: {defaultFoehnLabel})
            </div>
            <div className="grid grid-cols-2 gap-2.5">
              <div>
                <label className="block text-slate-400 mb-1">焚风起始角 (0-360°)</label>
                <input
                  type="number"
                  min="0"
                  max="360"
                  value={foehnStart}
                  onChange={(e) => {
                    setFoehnStart(e.target.value);
                    setFoehnError(null);
                  }}
                  placeholder="留空走内置"
                  className={`w-full rounded-lg border ${
                    foehnError ? 'border-rose-500/70' : 'border-slate-700'
                  } bg-slate-950 px-2.5 py-1.5 font-mono text-slate-100`}
                />
              </div>
              <div>
                <label className="block text-slate-400 mb-1">焚风结束角 (0-360°)</label>
                <input
                  type="number"
                  min="0"
                  max="360"
                  value={foehnEnd}
                  onChange={(e) => {
                    setFoehnEnd(e.target.value);
                    setFoehnError(null);
                  }}
                  placeholder="留空走内置"
                  className={`w-full rounded-lg border ${
                    foehnError ? 'border-rose-500/70' : 'border-slate-700'
                  } bg-slate-950 px-2.5 py-1.5 font-mono text-slate-100`}
                />
              </div>
            </div>
            {foehnError && (
              <p className="text-[11px] text-rose-400" role="alert">
                {foehnError}
              </p>
            )}
            <div>
              <label className="block text-slate-400 mb-1">
                沿海海风属性 (内置默认: {station.is_coastal_default ? '沿海' : '内陆'})
              </label>
              <select
                value={coastalMode}
                onChange={(e) =>
                  setCoastalMode(e.target.value as 'default' | 'coastal' | 'inland')
                }
                className="w-full rounded-lg border border-slate-700 bg-slate-950 px-2.5 py-1.5 text-slate-100"
              >
                <option value="default">跟随内置默认</option>
                <option value="coastal" disabled={!canForceCoastal}>
                  {canForceCoastal ? '强制设为沿海站' : '强制设为沿海站 (当前站无向岸风扇区预设)'}
                </option>
                <option value="inland">强制设为内陆站</option>
              </select>
              {!canForceCoastal && coastalMode === 'coastal' && (
                <p className="mt-1 text-[11px] text-amber-300/90">
                  当前站无向岸风扇区预设，历史“强制沿海”配置不会触发海风因子；建议改回“跟随内置默认”或“强制设为内陆站”。
                </p>
              )}
            </div>
          </div>

          <div className="flex justify-end gap-2 pt-3 border-t border-slate-800">
            <button
              type="button"
              onClick={onClose}
              className="rounded-lg border border-slate-700 bg-slate-800 px-4 py-1.5 text-slate-300"
            >
              取消
            </button>
            <button
              type="submit"
              disabled={saving}
              className="rounded-lg bg-cyan-600 hover:bg-cyan-500 px-4 py-1.5 font-semibold text-white disabled:opacity-50"
            >
              {saving ? '保存中...' : '保存城市配置'}
            </button>
          </div>
        </form>
      </div>
    </div>
  );
};
