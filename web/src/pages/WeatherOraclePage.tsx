import React, { useEffect, useState } from 'react';
import { CloudSun, RefreshCw, Search, ShieldAlert, ShieldCheck } from 'lucide-react';
import type { StationView } from '../types/api';
import { api } from '../lib/apiClient';

interface WeatherOraclePageProps {
  onNotify: (msg: string, isError?: boolean) => void;
}

export const WeatherOraclePage: React.FC<WeatherOraclePageProps> = ({ onNotify }) => {
  const [stations, setStations] = useState<StationView[]>([]);
  const [selectedCity, setSelectedCity] = useState<string>('New York');
  const [search, setSearch] = useState('');
  const [loading, setLoading] = useState(true);
  const [refreshing, setRefreshing] = useState(false);

  const load = async () => {
    setLoading(true);
    try {
      const res = await api.stations();
      setStations(res.stations);
      if (res.stations.length > 0 && !res.stations.some((s) => s.city === selectedCity)) {
        setSelectedCity(res.stations[0].city);
      }
    } catch (e) {
      onNotify(e instanceof Error ? e.message : 'Failed to load stations', true);
    } finally {
      setLoading(false);
    }
  };

  useEffect(() => {
    void load();
  }, []);

  const handleRefreshStation = async (city: string) => {
    setRefreshing(true);
    try {
      const res = await api.refreshStation(city);
      setStations((prev) => prev.map((s) => (s.city === city ? res.station : s)));
      onNotify(`Refreshed METAR & forecast for ${city}`);
    } catch (e) {
      onNotify(e instanceof Error ? e.message : 'Refresh failed', true);
    } finally {
      setRefreshing(false);
    }
  };

  const filtered = stations.filter((s) => {
    if (!search.trim()) return true;
    const q = search.trim().toLowerCase();
    return (
      s.city.toLowerCase().includes(q) ||
      s.name_cn.toLowerCase().includes(q) ||
      s.icao.toLowerCase().includes(q)
    );
  });

  const active = stations.find((s) => s.city === selectedCity) ?? filtered[0] ?? null;

  const renderSvgCurve = (st: StationView) => {
    const pts = st.hourly_forecast;
    if (pts.length < 2) {
      return (
        <div className="h-44 flex items-center justify-center text-xs text-slate-500">
          No hourly forecast cached yet. Click Refresh Station to fetch airport-coordinate NWP data.
        </div>
      );
    }
    const vals = pts.map((p) => Number(p.temp_c));
    const minV = Math.min(...vals) - 1;
    const maxV = Math.max(...vals) + 1;
    const w = 640;
    const h = 160;
    const padX = 24;
    const padY = 16;

    const coords = pts.map((p, idx) => {
      const x = padX + (idx / (pts.length - 1)) * (w - padX * 2);
      const y = h - padY - ((Number(p.temp_c) - minV) / Math.max(1, maxV - minV)) * (h - padY * 2);
      return { x, y, label: p.local_hour, val: Number(p.temp_c) };
    });

    const polyline = coords.map((c) => `${c.x.toFixed(1)},${c.y.toFixed(1)}`).join(' ');
    const peakHour = st.hard_min_peak_minute / 60;
    const peakX = padX + (Math.min(23.9, peakHour) / 23) * (w - padX * 2);

    return (
      <svg viewBox={`0 0 ${w} ${h}`} className="w-full h-44 overflow-visible">
        <line
          x1={peakX}
          y1={padY}
          x2={peakX}
          y2={h - padY}
          stroke="#f59e0b"
          strokeDasharray="4 4"
          strokeWidth="1.5"
        />
        <text x={peakX + 4} y={padY + 10} fill="#fbbf24" fontSize="10" fontFamily="monospace">
          HardPeak {Math.floor(st.hard_min_peak_minute / 60)}:
          {String(st.hard_min_peak_minute % 60).padStart(2, '0')}
        </text>
        <polyline fill="none" stroke="#38bdf8" strokeWidth="2.5" points={polyline} />
        {coords.map((c, idx) => (
          <g key={idx}>
            <circle cx={c.x} cy={c.y} r="3" fill="#0ea5e9" />
            {idx % 3 === 0 && (
              <text
                x={c.x}
                y={h - 2}
                textAnchor="middle"
                fill="#64748b"
                fontSize="9"
                fontFamily="monospace"
              >
                {c.label}
              </text>
            )}
          </g>
        ))}
      </svg>
    );
  };

  return (
    <div className="grid grid-cols-1 lg:grid-cols-12 gap-4">
      {/* Station Directory */}
      <div className="lg:col-span-4 rounded-xl border border-slate-800 bg-slate-900/60 p-3 space-y-3">
        <div className="relative">
          <Search className="h-3.5 w-3.5 text-slate-400 absolute left-2.5 top-2.5" />
          <input
            value={search}
            onChange={(e) => setSearch(e.target.value)}
            placeholder="Search city or ICAO (e.g. KLGA, EGLC)..."
            className="w-full rounded-lg border border-slate-700 bg-slate-950 pl-8 pr-3 py-1.5 text-xs text-slate-100 focus:border-emerald-500 focus:outline-none"
          />
        </div>
        <div className="max-h-[560px] overflow-y-auto space-y-1 pr-1">
          {filtered.map((s) => (
            <button
              key={s.city}
              onClick={() => setSelectedCity(s.city)}
              className={`w-full text-left rounded-lg px-3 py-2 text-xs transition flex items-center justify-between ${
                active?.city === s.city
                  ? 'bg-emerald-600/20 border border-emerald-500/40 text-slate-100'
                  : 'hover:bg-slate-800/60 text-slate-300 border border-transparent'
              }`}
            >
              <div>
                <div className="font-medium">
                  {s.city} <span className="text-slate-500">{s.name_cn}</span>
                </div>
                <div className="text-[11px] font-mono text-slate-400">
                  {s.icao || 'NO-ICAO'} · {s.unit}° · {s.schedule_type}
                </div>
              </div>
              <span
                className={`rounded px-1.5 py-0.5 text-[10px] font-mono ${
                  s.tradable_policy !== 'OBSERVE_ONLY'
                    ? 'bg-emerald-500/15 text-emerald-300'
                    : 'bg-amber-500/15 text-amber-300'
                }`}
              >
                {s.tradable_policy === 'TRADABLE_NOAA_METAR'
                  ? 'NOAA'
                  : s.tradable_policy === 'TRADABLE_WUNDERGROUND'
                    ? 'WU'
                    : s.tradable_policy === 'TRADABLE_HKO'
                      ? 'HKO'
                      : s.tradable_policy === 'TRADABLE_CITY'
                        ? 'CITY'
                        : 'OBS'}
              </span>
            </button>
          ))}
        </div>
      </div>

      {/* Station Telemetry Detail */}
      <div className="lg:col-span-8 space-y-4">
        {!active ? (
          <div className="rounded-xl border border-slate-800 bg-slate-900/50 p-8 text-center text-sm text-slate-400">
            {loading ? 'Loading stations...' : 'Select a station'}
          </div>
        ) : (
          <>
            <div className="rounded-xl border border-slate-800 bg-slate-900/60 p-4 space-y-4">
              <div className="flex flex-wrap items-start justify-between gap-3">
                <div>
                  <div className="flex items-center gap-2">
                    <CloudSun className="h-5 w-5 text-sky-400" />
                    <h2 className="text-base font-semibold text-slate-100">
                      {active.city} ({active.station_name})
                    </h2>
                    {active.tradable_policy !== 'OBSERVE_ONLY' ? (
                      <span className="inline-flex items-center gap-1 rounded-full bg-emerald-500/15 px-2 py-0.5 text-[11px] font-mono text-emerald-300">
                        <ShieldCheck className="h-3 w-3" /> {active.tradable_policy}
                      </span>
                    ) : (
                      <span className="inline-flex items-center gap-1 rounded-full bg-amber-500/15 px-2 py-0.5 text-[11px] font-mono text-amber-300">
                        <ShieldAlert className="h-3 w-3" /> OBSERVE_ONLY ({active.source_type})
                      </span>
                    )}
                  </div>
                  <div className="text-xs font-mono text-slate-400 mt-1">
                    Airport Coords: {active.lat.toFixed(4)}, {active.lon.toFixed(4)} ({active.elevation_m}m) ·
                    TZ: {active.tz_name} ({active.local_time}) · Next METAR poll: {active.next_poll_in_seconds}s
                  </div>
                </div>

                <button
                  onClick={() => void handleRefreshStation(active.city)}
                  disabled={refreshing}
                  className="flex items-center gap-1.5 rounded-lg bg-slate-800 hover:bg-slate-700 border border-slate-700 px-3 py-1.5 text-xs text-slate-100"
                >
                  <RefreshCw className={`h-3.5 w-3.5 ${refreshing ? 'animate-spin' : ''}`} />
                  Refresh Station
                </button>
              </div>

              <div className="grid grid-cols-2 md:grid-cols-4 gap-3 font-mono">
                <div className="rounded-lg border border-slate-800 bg-slate-950 p-3">
                  <div className="text-[11px] text-slate-400">Latest Settlement</div>
                  <div className="text-lg font-semibold text-slate-100 mt-0.5">
                    {active.truth.latest_temp_int ?? '-'}°{active.unit}
                  </div>
                  <div className="text-[11px] text-sky-400">
                    {active.truth.precision_grade ?? 'NO_OBS'}
                  </div>
                </div>
                <div className="rounded-lg border border-slate-800 bg-slate-950 p-3">
                  <div className="text-[11px] text-slate-400">Daily Max Bounds</div>
                  <div className="text-lg font-semibold text-emerald-400 mt-0.5">
                    {active.truth.max_lower_bound ?? '-'}..{active.truth.max_upper_bound ?? '-'}°{active.unit}
                  </div>
                  <div className="text-[11px] text-slate-500">{active.truth.obs_count} reports today</div>
                </div>
                <div className="rounded-lg border border-slate-800 bg-slate-950 p-3">
                  <div className="text-[11px] text-slate-400">Daily Min Bounds</div>
                  <div className="text-lg font-semibold text-sky-300 mt-0.5">
                    {active.truth.min_lower_bound ?? '-'}..{active.truth.min_upper_bound ?? '-'}°{active.unit}
                  </div>
                  <div className="text-[11px] text-slate-500">
                    Age: {active.truth.report_age_seconds ?? '-'}s
                  </div>
                </div>
                <div className="rounded-lg border border-slate-800 bg-slate-950 p-3">
                  <div className="text-[11px] text-slate-400">Daily Cap / Status</div>
                  <div className="text-lg font-semibold text-slate-100 mt-0.5">
                    ${active.daily_cap_usdc}
                  </div>
                  <div className={`text-[11px] ${active.enabled ? 'text-emerald-400' : 'text-rose-400'}`}>
                    {active.enabled ? 'City Enabled' : 'City Disabled'}
                  </div>
                </div>
              </div>

              {active.truth.raw_metar && (
                <div className="rounded-lg border border-slate-800 bg-slate-950 px-3 py-2 text-xs font-mono text-emerald-300 break-all">
                  {active.truth.raw_metar}
                </div>
              )}

              {active.peak_preview && (
                <div className="rounded-lg border border-slate-800 bg-slate-950 p-3 text-xs space-y-1">
                  <div className="font-semibold text-slate-200">
                    Peak Gate Status:{' '}
                    <span className={active.peak_preview.passed ? 'text-emerald-400' : 'text-amber-400'}>
                      {active.peak_preview.passed ? 'PASSED' : 'BLOCKED'}
                    </span>{' '}
                    <span className="text-slate-400 font-mono">(Bias: {active.peak_preview.bias_c}°C)</span>
                  </div>
                  <div className="text-slate-400">{active.peak_preview.reasons.join(' · ')}</div>
                </div>
              )}

              <div>
                <div className="text-xs font-medium text-slate-300 mb-2">
                  Airport-Coordinate Hourly Temperature Curve (°C)
                </div>
                <div className="rounded-lg border border-slate-800 bg-slate-950 p-3">
                  {renderSvgCurve(active)}
                </div>
              </div>
            </div>
          </>
        )}
      </div>
    </div>
  );
};
