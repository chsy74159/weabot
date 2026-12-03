import React, { useEffect, useState } from 'react';
import { Lock, RotateCcw, Save, Wifi } from 'lucide-react';
import type { EnvDiagnostics, ProxySettings, RuntimeSettings, StationView } from '../types/api';
import { api } from '../lib/apiClient';

interface SettingsPageProps {
  onNotify: (msg: string, isError?: boolean) => void;
}

export const SettingsPage: React.FC<SettingsPageProps> = ({ onNotify }) => {
  const [runtime, setRuntime] = useState<RuntimeSettings | null>(null);
  const [env, setEnv] = useState<EnvDiagnostics | null>(null);
  const [proxy, setProxy] = useState<ProxySettings | null>(null);
  const [stations, setStations] = useState<StationView[]>([]);
  const [proxyResult, setProxyResult] = useState<{ ok: boolean; text: string } | null>(null);
  const [savingProxy, setSavingProxy] = useState(false);

  const load = async () => {
    try {
      const [cfg, st] = await Promise.all([api.settings(), api.stations()]);
      setRuntime(cfg.runtime);
      setEnv(cfg.env);
      setProxy(cfg.proxy);
      setStations(st.stations.filter((s) => s.tradable_policy !== 'OBSERVE_ONLY'));
    } catch (e) {
      onNotify(e instanceof Error ? e.message : 'Failed to load settings', true);
    }
  };

  useEffect(() => {
    void load();
  }, []);

  const handleSaveRuntime = async () => {
    if (!runtime) return;
    try {
      const res = await api.updateSettings({
        allow_multi_strategy_same_side: runtime.allow_multi_strategy_same_side,
        default_city_daily_cap_usdc: runtime.default_city_daily_cap_usdc,
        default_target_cap_usdc: runtime.default_target_cap_usdc,
        scan_interval_seconds: runtime.scan_interval_seconds,
        catalog_sync_seconds: runtime.catalog_sync_seconds,
        city_overrides: runtime.city_overrides,
      });
      setRuntime(res.runtime);
      setProxy(res.proxy);
      onNotify('Runtime settings persisted');
    } catch (e) {
      onNotify(e instanceof Error ? e.message : 'Save failed', true);
    }
  };

  const handleSaveProxy = async () => {
    if (!proxy) return;
    setSavingProxy(true);
    try {
      const res = await api.updateSettings({
        proxy_enabled: proxy.enabled,
        proxy_url: proxy.url.trim(),
        proxy_polymarket: proxy.polymarket,
        proxy_weather: proxy.weather,
        proxy_ai: proxy.ai,
      });
      setRuntime(res.runtime);
      setEnv(res.env);
      setProxy(res.proxy);
      onNotify('Proxy settings hot-reloaded');
    } catch (e) {
      onNotify(e instanceof Error ? e.message : 'Proxy save failed', true);
    } finally {
      setSavingProxy(false);
    }
  };

  const handleResetProxy = async () => {
    setSavingProxy(true);
    try {
      const res = await api.updateSettings({ reset_proxy_to_env: true });
      setRuntime(res.runtime);
      setEnv(res.env);
      setProxy(res.proxy);
      onNotify('Proxy settings reset to .env defaults');
    } catch (e) {
      onNotify(e instanceof Error ? e.message : 'Reset failed', true);
    } finally {
      setSavingProxy(false);
    }
  };

  const handleProxyTest = async (target: 'gamma' | 'clob' | 'noaa' | 'open_meteo') => {
    setProxyResult({ ok: true, text: `Testing ${target}...` });
    try {
      const res = await api.proxyTest(target);
      setProxyResult(
        res.ok
          ? { ok: true, text: `${target}: OK (HTTP ${res.status_code})` }
          : { ok: false, text: `${target}: FAILED (${res.error || res.status_code})` },
      );
    } catch (e) {
      setProxyResult({
        ok: false,
        text: `${target}: ERROR (${e instanceof Error ? e.message : 'unknown'})`,
      });
    }
  };

  const toggleCity = (city: string) => {
    if (!runtime) return;
    const prev = runtime.city_overrides[city] ?? {
      enabled: true,
      daily_cap_usdc: null,
      hard_min_peak_minute: null,
      hard_min_trough_minute: null,
    };
    setRuntime({
      ...runtime,
      city_overrides: {
        ...runtime.city_overrides,
        [city]: { ...prev, enabled: !prev.enabled },
      },
    });
  };

  return (
    <div className="space-y-6">
      <div className="grid grid-cols-1 lg:grid-cols-2 gap-6">
        {/* Runtime Risk & Quotas */}
        {runtime && (
          <div className="rounded-xl border border-slate-800 bg-slate-900/60 p-4 space-y-4">
            <div className="flex items-center justify-between">
              <h2 className="text-sm font-semibold text-slate-100">Runtime Risk & Polling</h2>
              <button
                onClick={() => void handleSaveRuntime()}
                className="flex items-center gap-1.5 rounded-lg bg-emerald-600 hover:bg-emerald-500 px-3 py-1.5 text-xs font-medium text-white"
              >
                <Save className="h-3.5 w-3.5" />
                Save
              </button>
            </div>

            <div className="grid grid-cols-2 gap-3 text-xs">
              <div>
                <label className="block text-slate-400 mb-1">Default City Daily Cap (USDC)</label>
                <input
                  value={runtime.default_city_daily_cap_usdc}
                  onChange={(e) =>
                    setRuntime({ ...runtime, default_city_daily_cap_usdc: e.target.value })
                  }
                  className="w-full rounded-lg border border-slate-700 bg-slate-950 px-2.5 py-1.5 font-mono"
                />
              </div>
              <div>
                <label className="block text-slate-400 mb-1">Default Target Cap (USDC)</label>
                <input
                  value={runtime.default_target_cap_usdc}
                  onChange={(e) =>
                    setRuntime({ ...runtime, default_target_cap_usdc: e.target.value })
                  }
                  className="w-full rounded-lg border border-slate-700 bg-slate-950 px-2.5 py-1.5 font-mono"
                />
              </div>
              <div>
                <label className="block text-slate-400 mb-1">Strategy Scan Interval (s)</label>
                <input
                  type="number"
                  value={runtime.scan_interval_seconds}
                  onChange={(e) =>
                    setRuntime({ ...runtime, scan_interval_seconds: Number(e.target.value) })
                  }
                  className="w-full rounded-lg border border-slate-700 bg-slate-950 px-2.5 py-1.5 font-mono"
                />
              </div>
              <label className="flex items-center gap-2 text-slate-200 mt-5">
                <input
                  type="checkbox"
                  checked={runtime.allow_multi_strategy_same_side}
                  onChange={(e) =>
                    setRuntime({ ...runtime, allow_multi_strategy_same_side: e.target.checked })
                  }
                />
                Allow Same-Side Multi-Strategy
              </label>
            </div>
          </div>
        )}

        {/* Read-Only VPS .env Diagnostics */}
        {env && (
          <div className="rounded-xl border border-slate-800 bg-slate-900/60 p-4 space-y-4">
            <div className="flex items-center justify-between">
              <h2 className="text-sm font-semibold text-slate-100 flex items-center gap-2">
                <Lock className="h-4 w-4 text-emerald-400" />
                VPS Environment & Credential Health (Read-Only)
              </h2>
            </div>

            <div className="grid grid-cols-2 gap-2 text-xs font-mono">
              <div className="rounded bg-slate-950 border border-slate-800 p-2">
                Bind: {env.host}:{env.port}
              </div>
              <div className="rounded bg-slate-950 border border-slate-800 p-2">
                API Auth: {env.auth_enabled ? 'ENABLED' : 'LOCAL_OPEN'}
              </div>
              <div className="rounded bg-slate-950 border border-slate-800 p-2">
                Private Key: {env.has_private_key ? 'LOADED_IN_SIGNER' : 'NOT_SET'}
              </div>
              <div className="rounded bg-slate-950 border border-slate-800 p-2">
                Funder: {env.masked_funder_address || 'EOA'} (sig={env.signature_type})
              </div>
              <div className="rounded bg-slate-950 border border-slate-800 p-2">
                Polygon RPCs: {env.rpc_count}
              </div>
              <div className="rounded bg-slate-950 border border-slate-800 p-2">
                AI Sentinel: {env.ai_sentinel_enabled ? env.ai_model : 'DISABLED'}
              </div>
            </div>
            <p className="text-[11px] text-slate-400">
              Secrets (POLYMARKET_PRIVATE_KEY, CLOB_API_*, API_AUTH_TOKEN) are strictly read-only from
              server `.env` and never transmitted or editable through the browser.
            </p>
          </div>
        )}
      </div>

      {/* Hot-Reloadable Network Proxy & Connectivity */}
      {proxy && (
        <div className="rounded-xl border border-slate-800 bg-slate-900/60 p-4 space-y-4">
          <div className="flex flex-wrap items-center justify-between gap-2">
            <div className="flex items-center gap-2">
              <Wifi className="h-4 w-4 text-sky-400" />
              <h2 className="text-sm font-semibold text-slate-100">
                Network Proxy Routing (Hot Reload)
              </h2>
              <span
                className={`rounded px-2 py-0.5 text-[10px] font-mono ${
                  proxy.source === 'runtime'
                    ? 'bg-sky-500/20 text-sky-300 border border-sky-500/30'
                    : 'bg-slate-800 text-slate-400 border border-slate-700'
                }`}
              >
                source: {proxy.source === 'runtime' ? 'runtime_config.json' : '.env'}
              </span>
            </div>
            <div className="flex items-center gap-2">
              {proxy.source === 'runtime' && (
                <button
                  disabled={savingProxy}
                  onClick={() => void handleResetProxy()}
                  className="flex items-center gap-1 rounded-lg border border-slate-700 bg-slate-800 hover:bg-slate-700 px-2.5 py-1.5 text-xs text-slate-200 disabled:opacity-50"
                >
                  <RotateCcw className="h-3.5 w-3.5" />
                  Reset to .env
                </button>
              )}
              <button
                disabled={savingProxy}
                onClick={() => void handleSaveProxy()}
                className="flex items-center gap-1.5 rounded-lg bg-sky-600 hover:bg-sky-500 px-3 py-1.5 text-xs font-medium text-white disabled:opacity-50"
              >
                <Save className="h-3.5 w-3.5" />
                Save & Apply
              </button>
            </div>
          </div>

          <div className="grid grid-cols-1 md:grid-cols-3 gap-4 text-xs items-end">
            <label className="flex items-center gap-2 text-slate-200 pb-1.5">
              <input
                type="checkbox"
                checked={proxy.enabled}
                onChange={(e) => setProxy({ ...proxy, enabled: e.target.checked })}
              />
              Enable Explicit Proxy
            </label>
            <div className="md:col-span-2">
              <label className="block text-slate-400 mb-1">
                Proxy URL (http://, https://, socks5://)
              </label>
              <input
                value={proxy.url}
                placeholder="http://127.0.0.1:7897"
                onChange={(e) => setProxy({ ...proxy, url: e.target.value })}
                className="w-full rounded-lg border border-slate-700 bg-slate-950 px-2.5 py-1.5 font-mono text-slate-100"
              />
            </div>
          </div>

          <div className="flex flex-wrap items-center gap-6 text-xs text-slate-200">
            <label className="flex items-center gap-2">
              <input
                type="checkbox"
                checked={proxy.polymarket}
                disabled={!proxy.enabled}
                onChange={(e) => setProxy({ ...proxy, polymarket: e.target.checked })}
              />
              Polymarket (Gamma / CLOB)
            </label>
            <label className="flex items-center gap-2">
              <input
                type="checkbox"
                checked={proxy.weather}
                disabled={!proxy.enabled}
                onChange={(e) => setProxy({ ...proxy, weather: e.target.checked })}
              />
              Weather (NOAA / Open-Meteo)
            </label>
            <label className="flex items-center gap-2">
              <input
                type="checkbox"
                checked={proxy.ai}
                disabled={!proxy.enabled}
                onChange={(e) => setProxy({ ...proxy, ai: e.target.checked })}
              />
              AI Sentinel
            </label>
          </div>

          <p className="text-[11px] text-slate-400">
            When disabled, HTTP clients follow OS/environment proxy settings automatically. When enabled,
            only checked routes use the explicit Proxy URL and unchecked routes connect directly. Changes
            rebuild HTTP pools immediately without restarting the server.
          </p>

          <div className="pt-2 border-t border-slate-800 flex flex-wrap items-center gap-2">
            <span className="text-xs text-slate-400 mr-1">Connectivity Test:</span>
            {(['gamma', 'clob', 'noaa', 'open_meteo'] as const).map((t) => (
              <button
                key={t}
                onClick={() => void handleProxyTest(t)}
                className="rounded border border-slate-700 bg-slate-800 hover:bg-slate-700 px-2.5 py-1 text-xs text-slate-200"
              >
                Test {t}
              </button>
            ))}
            {proxyResult && (
              <span
                className={`text-xs font-mono ${
                  proxyResult.ok ? 'text-emerald-300' : 'text-rose-400'
                }`}
              >
                {proxyResult.text}
              </span>
            )}
          </div>
        </div>
      )}

      {/* City Enablement Grid */}
      {runtime && (
        <div className="rounded-xl border border-slate-800 bg-slate-900/60 p-4 space-y-3">
          <div className="flex items-center justify-between">
            <h2 className="text-sm font-semibold text-slate-100">
              Tradable Cities ({stations.length})
            </h2>
            <span className="text-xs text-slate-400">Click a city to toggle trading, then Save above</span>
          </div>
          <div className="grid grid-cols-2 sm:grid-cols-4 md:grid-cols-6 gap-2">
            {stations.map((s) => {
              const enabled = runtime.city_overrides[s.city]?.enabled ?? true;
              return (
                <button
                  key={s.city}
                  onClick={() => toggleCity(s.city)}
                  className={`rounded-lg border px-2.5 py-1.5 text-left text-xs transition ${
                    enabled
                      ? 'border-emerald-500/40 bg-emerald-500/10 text-slate-100'
                      : 'border-slate-800 bg-slate-950 text-slate-500'
                  }`}
                >
                  <div className="font-medium truncate">{s.city}</div>
                  <div className="text-[10px] font-mono">{s.icao || s.source_type}</div>
                </button>
              );
            })}
          </div>
        </div>
      )}
    </div>
  );
};
