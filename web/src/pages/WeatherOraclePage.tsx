import React, { useEffect, useMemo, useRef, useState } from 'react';
import {
  Brain,
  CheckSquare,
  CloudSun,
  ExternalLink,
  MapPin,
  RefreshCw,
  Search,
  Settings2,
  Square,
} from 'lucide-react';
import type { StationView } from '../types/api';
import { api } from '../lib/apiClient';
import { WeatherDualChart } from '../components/WeatherDualChart';
import { CityConfigModal } from '../components/CityConfigModal';

interface WeatherOraclePageProps {
  initialCity?: string | null;
  onInitialCityConsumed?: () => void;
  onToast: (msg: string, isError?: boolean) => void;
}

export const WeatherOraclePage: React.FC<WeatherOraclePageProps> = ({
  initialCity,
  onInitialCityConsumed,
  onToast,
}) => {
  const [stations, setStations] = useState<StationView[]>([]);
  const [selectedCity, setSelectedCity] = useState<string>('');
  const [search, setSearch] = useState('');
  const [cityGridScope, setCityGridScope] = useState<'active' | 'all'>('active');
  const [citySearch, setCitySearch] = useState('');
  const [loading, setLoading] = useState(false);
  const [refreshingCity, setRefreshingCity] = useState(false);
  const [modalStation, setModalStation] = useState<StationView | null>(null);
  const [savingCity, setSavingCity] = useState(false);
  const lastInitialCityRef = useRef<string | null>(null);

  const loadStations = async () => {
    setLoading(true);
    try {
      const res = await api.stations();
      setStations(res.stations);
      setSelectedCity((prev) => {
        if (prev && res.stations.some((s) => s.city === prev)) {
          return prev;
        }
        if (res.stations.length > 0) {
          const firstActive = res.stations.find((s) => s.is_active_market) ?? res.stations[0];
          return firstActive.city;
        }
        return prev;
      });
    } catch (err) {
      onToast(err instanceof Error ? err.message : '加载气象观测站失败', true);
    } finally {
      setLoading(false);
    }
  };

  useEffect(() => {
    void loadStations();
  }, []);

  useEffect(() => {
    if (!initialCity) {
      lastInitialCityRef.current = null;
      return;
    }
    if (initialCity !== lastInitialCityRef.current) {
      lastInitialCityRef.current = initialCity;
      setSelectedCity(initialCity);
      onInitialCityConsumed?.();
    }
  }, [initialCity, onInitialCityConsumed]);

  const filteredSidebar = useMemo(() => {
    const q = search.trim().toLowerCase();
    return stations
      .filter((s) => {
        if (!q) return true;
        return `${s.city} ${s.name_cn} ${s.icao}`.toLowerCase().includes(q);
      })
      .sort((a, b) => Number(Boolean(b.is_active_market)) - Number(Boolean(a.is_active_market)));
  }, [stations, search]);

  const current = useMemo(
    () => stations.find((s) => s.city === selectedCity) ?? filteredSidebar[0] ?? null,
    [stations, selectedCity, filteredSidebar],
  );

  const gridCities = useMemo(() => {
    const q = citySearch.trim().toLowerCase();
    return stations.filter((s) => {
      if (cityGridScope === 'active' && !s.is_active_market) return false;
      if (q && !`${s.city} ${s.name_cn} ${s.icao}`.toLowerCase().includes(q)) return false;
      return true;
    });
  }, [stations, cityGridScope, citySearch]);

  const handleRefreshStation = async (city: string) => {
    setRefreshingCity(true);
    try {
      const res = await api.refreshStation(city);
      setStations((prev) => prev.map((s) => (s.city === city ? res.station : s)));
      onToast(`${res.station.name_cn || city} 实测与预报已刷新`);
    } catch (err) {
      onToast(err instanceof Error ? err.message : '刷新气象数据失败', true);
    } finally {
      setRefreshingCity(false);
    }
  };

  const handleToggleCity = async (st: StationView) => {
    try {
      await api.toggleCity(st.city, !st.enabled);
      setStations((prev) =>
        prev.map((s) => (s.city === st.city ? { ...s, enabled: !st.enabled } : s)),
      );
      onToast(`${st.name_cn || st.city} 已${!st.enabled ? '允许交易' : '禁用'}`);
    } catch (err) {
      onToast(err instanceof Error ? err.message : '切换失败', true);
    }
  };

  const handleBulkToggle = async (enabled: boolean) => {
    const targetCities = gridCities.map((s) => s.city);
    if (targetCities.length === 0) return;
    try {
      await api.bulkToggleCities(targetCities, enabled);
      setStations((prev) =>
        prev.map((s) => (targetCities.includes(s.city) ? { ...s, enabled } : s)),
      );
      onToast(`已将当前列表 ${targetCities.length} 个城市全部${enabled ? '允许' : '禁用'}`);
    } catch (err) {
      onToast(err instanceof Error ? err.message : '批量更新失败', true);
    }
  };

  const handleSaveCityModal = async (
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
  ): Promise<boolean> => {
    setSavingCity(true);
    try {
      await api.updateCityConfig(city, payload);
      onToast(`已保存 ${city} 独立交易配置`);
      await loadStations();
      return true;
    } catch (err) {
      onToast(err instanceof Error ? err.message : '保存失败', true);
      return false;
    } finally {
      setSavingCity(false);
    }
  };

  return (
    <div className="space-y-5">
      {/* 上半部：城市列表 + 双轴交互图表 & 官方结算卡片 */}
      <div className="grid grid-cols-1 lg:grid-cols-12 gap-4">
        {/* 左侧站点目录 */}
        <div className="lg:col-span-4 rounded-xl border border-slate-800 bg-[#131b2b] p-3.5 shadow-lg flex flex-col max-h-[600px]">
          <div className="flex items-center justify-between mb-2.5">
            <span className="text-xs font-semibold text-slate-200 flex items-center gap-1.5">
              <CloudSun className="h-4 w-4 text-sky-400" />
              气象观测站目录 ({filteredSidebar.length})
            </span>
            <button
              onClick={loadStations}
              disabled={loading}
              className="text-xs text-slate-400 hover:text-cyan-300"
            >
              <RefreshCw className={`h-3.5 w-3.5 ${loading ? 'animate-spin' : ''}`} />
            </button>
          </div>

          <div className="relative mb-2.5">
            <Search className="h-3.5 w-3.5 text-slate-500 absolute left-2.5 top-2.5" />
            <input
              value={search}
              onChange={(e) => setSearch(e.target.value)}
              placeholder="搜索城市 / ICAO..."
              className="w-full rounded-lg border border-slate-700 bg-slate-950 pl-8 pr-3 py-1.5 text-xs text-slate-100 focus:border-cyan-500 focus:outline-none"
            />
          </div>

          <div className="flex-1 overflow-y-auto space-y-1.5 pr-1">
            {filteredSidebar.map((st) => {
              const active = current?.city === st.city;
              return (
                <button
                  key={st.city}
                  onClick={() => setSelectedCity(st.city)}
                  className={`w-full text-left rounded-lg border px-3 py-2 transition ${
                    active
                      ? 'border-cyan-500/60 bg-cyan-950/40'
                      : 'border-slate-800/80 bg-slate-950/50 hover:bg-slate-900'
                  }`}
                >
                  <div className="flex items-center justify-between gap-2">
                    <span className="text-xs font-semibold text-slate-100 truncate">
                      {st.name_cn ? `${st.name_cn} · ${st.city}` : st.city}
                    </span>
                    <div className="flex items-center gap-1 shrink-0">
                      {st.is_active_market && (
                        <span className="rounded bg-emerald-500/20 px-1.5 py-0.5 text-[10px] text-emerald-300">
                          活跃
                        </span>
                      )}
                      <span className="rounded bg-slate-800 px-1.5 py-0.5 text-[10px] font-mono text-slate-300">
                        {st.icao || st.source_type}
                      </span>
                    </div>
                  </div>
                  <div className="flex items-center justify-between mt-1 text-[11px] font-mono text-slate-400">
                    <span>当地 {st.local_time.slice(11)}</span>
                    <span>
                      预报高 {st.weather_summary?.today_max_c ?? '-'}°C · 降水{' '}
                      {st.weather_summary?.today_max_precip_prob ?? '0'}%
                    </span>
                  </div>
                </button>
              );
            })}
          </div>
        </div>

        {/* 右侧详情：双轴图表 + 官方结算卡片 */}
        <div className="lg:col-span-8 space-y-4">
          {!current ? (
            <div className="rounded-xl border border-slate-800 bg-[#131b2b] p-12 text-center text-sm text-slate-400">
              请从左侧选择一个城市查看气象雷达与官方结算实况
            </div>
          ) : (
            <>
              {/* 顶部摘要 + 双轴 Chart.js 折线柱状图 */}
              <div className="rounded-xl border border-slate-800 bg-[#131b2b] p-4 shadow-lg">
                <div className="flex flex-wrap items-start justify-between gap-2 mb-3">
                  <div>
                    <div className="flex items-center gap-2">
                      <h3 className="text-base font-bold text-slate-100">
                        {current.name_cn ? `${current.name_cn} (${current.city})` : current.city}
                      </h3>
                      <span className="rounded bg-slate-800 px-2 py-0.5 text-xs font-mono text-cyan-300">
                        {current.station_name}
                      </span>
                    </div>
                    <p className="text-xs text-slate-400 mt-1 font-mono">
                      当地时间 {current.local_time} · 坐标 ({current.lat.toFixed(3)},{' '}
                      {current.lon.toFixed(3)}) 海拔 {current.elevation_m}m · 达峰设定{' '}
                      {current.peak_hour ?? 16}:00 / 达谷 {current.trough_hour ?? 8}:00
                    </p>
                  </div>

                  <div className="flex items-center gap-2">
                    <button
                      onClick={() => setModalStation(current)}
                      className="inline-flex items-center gap-1 rounded-lg border border-slate-700 bg-slate-800 hover:bg-slate-700 px-2.5 py-1.5 text-xs text-slate-200"
                    >
                      <Settings2 className="h-3.5 w-3.5" />
                      单城设置
                    </button>
                    <button
                      onClick={() => handleRefreshStation(current.city)}
                      disabled={refreshingCity}
                      className="inline-flex items-center gap-1 rounded-lg bg-cyan-600 hover:bg-cyan-500 disabled:opacity-50 px-3 py-1.5 text-xs font-medium text-white"
                    >
                      <RefreshCw className={`h-3.5 w-3.5 ${refreshingCity ? 'animate-spin' : ''}`} />
                      立即刷新
                    </button>
                  </div>
                </div>

                {/* 气象状态条 + AI 裁决徽章 */}
                <div className="flex flex-wrap items-center gap-2 mb-3 text-xs">
                  <span
                    className={`rounded-md px-2 py-0.5 font-medium ${
                      current.weather_summary?.peak_passed
                        ? 'bg-emerald-500/15 text-emerald-300 border border-emerald-500/30'
                        : 'bg-slate-800 text-slate-300'
                    }`}
                  >
                    {current.weather_summary?.peak_reason || '等待气象数据'}
                  </span>
                  <span className="rounded-md bg-slate-900 border border-slate-800 px-2 py-0.5 font-mono text-sky-300">
                    最大降水概率 {current.weather_summary?.today_max_precip_prob ?? '0'}% (
                    {current.weather_summary?.today_total_precip_mm ?? '0'}mm)
                  </span>
                  {current.ai_sentinel && (
                    <span
                      className={`inline-flex items-center gap-1 rounded-md px-2 py-0.5 border ${
                        current.ai_sentinel.decision === 'MELTDOWN' ||
                        current.ai_sentinel.verdict === 'VETO_BLOCK'
                          ? 'bg-rose-500/15 border-rose-500/40 text-rose-300'
                          : 'bg-emerald-500/15 border-emerald-500/40 text-emerald-300'
                      }`}
                      title={current.ai_sentinel.reason}
                    >
                      <Brain className="h-3.5 w-3.5" />
                      AI 暴风雨裁决: {current.ai_sentinel.decision || current.ai_sentinel.verdict} —{' '}
                      {current.ai_sentinel.reason}
                    </span>
                  )}
                </div>

                <WeatherDualChart points={current.hourly_forecast} unit={current.unit} />
              </div>

              {/* 官方结算站实况卡片 */}
              <div className="rounded-xl border border-slate-800 bg-[#131b2b] p-4 shadow-lg">
                <div className="flex flex-wrap items-center justify-between gap-2 mb-3">
                  <div className="flex items-center gap-2">
                    <span className="text-sm font-semibold text-slate-100">
                      官方结算观测实况 (仅展示与可选门控，不阻塞默认交易)
                    </span>
                    <span className="rounded bg-indigo-500/20 border border-indigo-500/30 px-2 py-0.5 text-[11px] font-mono text-indigo-300">
                      {current.source_type} · {current.icao || 'HKO'}
                    </span>
                  </div>
                  {current.resolution_url && /^https?:\/\//i.test(current.resolution_url) && (
                    <a
                      href={current.resolution_url}
                      target="_blank"
                      rel="noopener noreferrer"
                      className="inline-flex items-center gap-1 text-xs text-cyan-400 hover:text-cyan-300 underline"
                    >
                      官方结算页面
                      <ExternalLink className="h-3.5 w-3.5" />
                    </a>
                  )}
                </div>

                <div className="grid grid-cols-2 md:grid-cols-4 gap-3 text-xs">
                  <div className="rounded-lg bg-slate-950/70 border border-slate-800 p-2.5">
                    <div className="text-slate-400 text-[11px]">最新实测温度</div>
                    <div className="text-lg font-bold font-mono text-emerald-300 mt-0.5">
                      {current.truth.latest_temp_int != null
                        ? `${current.truth.latest_temp_int}°${current.unit}`
                        : '暂无'}
                    </div>
                    <div className="text-[10px] text-slate-500 font-mono">
                      {current.truth.precision_grade ?? '-'} · 观测 {current.truth.obs_count} 次
                    </div>
                  </div>

                  <div className="rounded-lg bg-slate-950/70 border border-slate-800 p-2.5">
                    <div className="text-slate-400 text-[11px]">当日实测最高边界</div>
                    <div className="text-lg font-bold font-mono text-orange-300 mt-0.5">
                      {current.truth.max_lower_bound != null
                        ? current.truth.max_lower_bound === current.truth.max_upper_bound
                          ? `${current.truth.max_lower_bound}°${current.unit}`
                          : `${current.truth.max_lower_bound}..${current.truth.max_upper_bound}°${current.unit}`
                        : '-'}
                    </div>
                    <div className="text-[10px] text-slate-500 font-mono">
                      最低 {current.truth.min_lower_bound ?? '-'}°{current.unit}
                    </div>
                  </div>

                  <div className="rounded-lg bg-slate-950/70 border border-slate-800 p-2.5">
                    <div className="text-slate-400 text-[11px]">实测 vs 模型偏差</div>
                    <div
                      className={`text-lg font-bold font-mono mt-0.5 ${
                        current.weather_summary?.bias_level === 'HIGH'
                          ? 'text-rose-400'
                          : current.weather_summary?.bias_level === 'MEDIUM'
                          ? 'text-amber-300'
                          : 'text-emerald-300'
                      }`}
                    >
                      {current.weather_summary?.bias_c != null
                        ? `${Number(current.weather_summary.bias_c) >= 0 ? '+' : ''}${current.weather_summary.bias_c}°C`
                        : '-'}
                    </div>
                    <div className="text-[10px] text-slate-500">
                      偏差等级: {current.weather_summary?.bias_level ?? 'LOW'}
                    </div>
                  </div>

                  <div className="rounded-lg bg-slate-950/70 border border-slate-800 p-2.5">
                    <div className="text-slate-400 text-[11px]">报文时效 / 下次轮询</div>
                    <div className="text-lg font-bold font-mono text-slate-200 mt-0.5">
                      {current.truth.report_age_seconds != null
                        ? `${Math.round(current.truth.report_age_seconds / 60)}m 前`
                        : '-'}
                    </div>
                    <div className="text-[10px] text-slate-500 font-mono">
                      下次拉取 {current.next_poll_in_seconds}s
                    </div>
                  </div>
                </div>

                {current.truth.raw_metar && (
                  <div className="mt-3 rounded-lg bg-slate-950 border border-slate-800 px-3 py-2 font-mono text-[11px] text-slate-300 break-all">
                    RAW METAR: {current.truth.raw_metar}
                  </div>
                )}
              </div>
            </>
          )}
        </div>
      </div>

      {/* 下半部：城市交易管理网格（支持活跃/全部切换、批量允许/禁用、点击弹窗单城限额与达峰） */}
      <div className="rounded-xl border border-slate-800 bg-[#131b2b] p-4 shadow-lg">
        <div className="flex flex-wrap items-center justify-between gap-3 mb-3">
          <div className="flex items-center gap-2">
            <MapPin className="h-4 w-4 text-cyan-400" />
            <h3 className="text-sm font-semibold text-slate-100">
              城市交易管理与单城限额配置 ({gridCities.length})
            </h3>
            <div className="flex rounded-lg border border-slate-700 overflow-hidden text-xs ml-2">
              <button
                onClick={() => setCityGridScope('active')}
                className={`px-2.5 py-1 ${
                  cityGridScope === 'active'
                    ? 'bg-cyan-600 text-white'
                    : 'bg-slate-900 text-slate-400'
                }`}
              >
                当前活跃城市
              </button>
              <button
                onClick={() => setCityGridScope('all')}
                className={`px-2.5 py-1 ${
                  cityGridScope === 'all' ? 'bg-cyan-600 text-white' : 'bg-slate-900 text-slate-400'
                }`}
              >
                全部预设城市
              </button>
            </div>
          </div>

          <div className="flex flex-wrap items-center gap-2">
            <input
              value={citySearch}
              onChange={(e) => setCitySearch(e.target.value)}
              placeholder="筛选城市..."
              className="rounded-lg border border-slate-700 bg-slate-950 px-2.5 py-1 text-xs text-slate-100 w-40"
            />
            <button
              onClick={() => handleBulkToggle(true)}
              className="rounded-lg border border-emerald-500/40 bg-emerald-500/15 hover:bg-emerald-500/25 px-2.5 py-1 text-xs text-emerald-300"
            >
              全部允许
            </button>
            <button
              onClick={() => handleBulkToggle(false)}
              className="rounded-lg border border-rose-500/40 bg-rose-500/15 hover:bg-rose-500/25 px-2.5 py-1 text-xs text-rose-300"
            >
              全部禁用
            </button>
          </div>
        </div>

        <div className="grid grid-cols-2 sm:grid-cols-3 md:grid-cols-4 lg:grid-cols-6 gap-2">
          {gridCities.map((st) => (
            <div
              key={st.city}
              className={`rounded-lg border p-2.5 text-xs transition ${
                st.enabled
                  ? 'border-emerald-500/30 bg-emerald-950/20'
                  : 'border-slate-800 bg-slate-950/60 opacity-65'
              }`}
            >
              <div className="flex items-center justify-between gap-1 mb-1">
                <button
                  onClick={() => handleToggleCity(st)}
                  className="text-slate-300 hover:text-emerald-400"
                  title="即时开关该城市"
                >
                  {st.enabled ? (
                    <CheckSquare className="h-4 w-4 text-emerald-400" />
                  ) : (
                    <Square className="h-4 w-4 text-slate-500" />
                  )}
                </button>
                <button
                  onClick={() => setModalStation(st)}
                  className="text-[11px] text-cyan-400 hover:underline truncate font-medium"
                >
                  配置
                </button>
              </div>
              <div
                onClick={() => setModalStation(st)}
                className="cursor-pointer font-semibold text-slate-100 truncate"
              >
                {st.name_cn || st.city}
              </div>
              <div className="text-[10px] font-mono text-slate-400 truncate mt-0.5">
                上限 ${st.daily_cap_usdc} · 峰{st.peak_hour ?? 16}h
              </div>
            </div>
          ))}
        </div>
      </div>

      <CityConfigModal
        station={modalStation}
        saving={savingCity}
        onSave={handleSaveCityModal}
        onClose={() => setModalStation(null)}
      />
    </div>
  );
};
