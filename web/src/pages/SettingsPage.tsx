import React, { useEffect, useState } from 'react';
import {
  Brain,
  CheckCircle2,
  CloudDownload,
  Eye,
  EyeOff,
  GitBranch,
  Globe,
  Loader2,
  Lock,
  RefreshCw,
  RotateCcw,
  Save,
  Server,
  Wifi,
  XCircle,
} from 'lucide-react';
import type { SettingsResponse, SystemVersionInfo } from '../types/api';
import { api } from '../lib/apiClient';

interface SettingsPageProps {
  onToast: (msg: string, isError?: boolean) => void;
  systemVersion?: SystemVersionInfo | null;
  commitsBehind?: number;
  onOpenUpdateModal?: () => void;
  onRefreshVersion?: () => Promise<SystemVersionInfo | null>;
}

export const SettingsPage: React.FC<SettingsPageProps> = ({
  onToast,
  systemVersion = null,
  commitsBehind = 0,
  onOpenUpdateModal,
  onRefreshVersion,
}) => {
  const [data, setData] = useState<SettingsResponse | null>(null);
  const [saving, setSaving] = useState(false);

  // Proxy form
  const [proxyEnabled, setProxyEnabled] = useState(false);
  const [proxyUrl, setProxyUrl] = useState('');
  const [proxyUrlDirty, setProxyUrlDirty] = useState(false);
  const [proxyPolymarket, setProxyPolymarket] = useState(true);
  const [proxyWeather, setProxyWeather] = useState(false);
  const [proxyAi, setProxyAi] = useState(true);
  const [proxyResults, setProxyResults] = useState<
    Record<string, { ok: boolean; testing?: boolean; latency_ms?: number; detail: string }>
  >({});

  // AI form
  const [aiEnabled, setAiEnabled] = useState(false);
  const [aiBaseUrl, setAiBaseUrl] = useState('https://api.deepseek.com/v1');
  const [aiModel, setAiModel] = useState('deepseek-chat');
  const [aiTimeout, setAiTimeout] = useState(5.0);
  const [aiApiKey, setAiApiKey] = useState('');
  const [showAiKey, setShowAiKey] = useState(false);
  const [aiTestResult, setAiTestResult] = useState<{
    ok: boolean;
    latency_ms?: number;
    detail: string;
  } | null>(null);
  const [testingAi, setTestingAi] = useState(false);

  // Polling & global
  const [scanInterval, setScanInterval] = useState(5.0);
  const [catalogSync, setCatalogSync] = useState(120.0);
  const [forecastSync, setForecastSync] = useState(900.0);
  const [cityCap, setCityCap] = useState('50');
  const [allowMultiSameSide, setAllowMultiSameSide] = useState(false);

  const hydrate = (res: SettingsResponse) => {
    setData(res);
    setProxyEnabled(res.proxy.enabled);
    setProxyUrl(res.proxy.url);
    setProxyUrlDirty(false);
    setProxyPolymarket(res.proxy.polymarket);
    setProxyWeather(res.proxy.weather);
    setProxyAi(res.proxy.ai);

    setAiEnabled(res.ai.enabled);
    setAiBaseUrl(res.ai.base_url);
    setAiModel(res.ai.model);
    setAiTimeout(res.ai.timeout_seconds);

    setScanInterval(res.runtime.scan_interval_seconds);
    setCatalogSync(res.runtime.catalog_sync_seconds);
    setForecastSync(res.runtime.forecast_sync_seconds);
    setCityCap(res.runtime.default_city_daily_cap_usdc);
    setAllowMultiSameSide(res.runtime.allow_multi_strategy_same_side);
  };

  useEffect(() => {
    void api
      .settings()
      .then(hydrate)
      .catch((err) => onToast(err instanceof Error ? err.message : '加载系统配置失败', true));
  }, []);

  const handleSaveProxy = async (resetToEnv = false) => {
    setSaving(true);
    try {
      const payload: Record<string, unknown> = resetToEnv
        ? { reset_proxy_to_env: true }
        : {
            proxy_enabled: proxyEnabled,
            proxy_polymarket: proxyPolymarket,
            proxy_weather: proxyWeather,
            proxy_ai: proxyAi,
          };
      if (!resetToEnv && (proxyUrlDirty || (proxyUrl.trim() === '' && Boolean(data?.proxy.url)))) {
        payload.proxy_url = proxyUrl.trim();
      }
      const res = await api.updateSettings(payload);
      hydrate(res);
      onToast(resetToEnv ? '代理已重置为 .env 默认配置并热重载' : '代理配置已保存并热重载 CLOB WS');
    } catch (err) {
      onToast(err instanceof Error ? err.message : '保存代理失败', true);
    } finally {
      setSaving(false);
    }
  };

  const handleTestProxy = async (target: 'gamma' | 'clob' | 'noaa' | 'open_meteo') => {
    setProxyResults((p) => ({
      ...p,
      [target]: { ok: false, testing: true, detail: '测试中...' },
    }));
    try {
      const res = await api.proxyTest(target);
      setProxyResults((p) => ({
        ...p,
        [target]: {
          ok: res.ok,
          testing: false,
          latency_ms: res.latency_ms,
          detail: res.ok
            ? `HTTP ${res.status_code} (${res.latency_ms ?? '-'}ms)`
            : res.error || '连接失败',
        },
      }));
    } catch (err) {
      setProxyResults((p) => ({
        ...p,
        [target]: {
          ok: false,
          testing: false,
          detail: err instanceof Error ? err.message : '请求失败',
        },
      }));
    }
  };

  const handleSaveAi = async () => {
    setSaving(true);
    try {
      const patch: Record<string, unknown> = {
        ai_weather_eval_enabled: aiEnabled,
        ai_base_url: aiBaseUrl.trim(),
        ai_model: aiModel.trim(),
        ai_timeout_seconds: Number(aiTimeout),
      };
      if (aiApiKey.trim()) {
        patch.ai_api_key = aiApiKey.trim();
      }
      const res = await api.updateSettings(patch);
      hydrate(res);
      setAiApiKey('');
      onToast('AI 暴风雨裁决配置已保存');
    } catch (err) {
      onToast(err instanceof Error ? err.message : '保存 AI 配置失败', true);
    } finally {
      setSaving(false);
    }
  };

  const handleTestAi = async () => {
    setTestingAi(true);
    setAiTestResult(null);
    try {
      const res = await api.aiTest({
        base_url: aiBaseUrl.trim(),
        api_key: aiApiKey.trim() || undefined,
        model: aiModel.trim(),
        timeout_seconds: Number(aiTimeout),
      });
      setAiTestResult({
        ok: res.ok,
        latency_ms: res.latency_ms,
        detail: res.ok
          ? `连接成功 (${res.latency_ms}ms) · 响应: ${res.preview ?? 'OK'}`
          : res.error || '测试失败',
      });
    } catch (err) {
      setAiTestResult({ ok: false, detail: err instanceof Error ? err.message : '测试异常' });
    } finally {
      setTestingAi(false);
    }
  };

  const handleSavePolling = async () => {
    setSaving(true);
    try {
      const res = await api.updateSettings({
        scan_interval_seconds: Number(scanInterval),
        catalog_sync_seconds: Number(catalogSync),
        forecast_sync_seconds: Number(forecastSync),
        default_city_daily_cap_usdc: cityCap,
        allow_multi_strategy_same_side: allowMultiSameSide,
      });
      hydrate(res);
      onToast('全局轮询与限额参数已保存');
    } catch (err) {
      onToast(err instanceof Error ? err.message : '保存失败', true);
    } finally {
      setSaving(false);
    }
  };

  return (
    <div className="space-y-5">
      <div className="grid grid-cols-1 lg:grid-cols-2 gap-5">
        {/* 1. 网络代理与四端点连通性测试 */}
        <div className="rounded-xl border border-slate-800 bg-[#131b2b] p-4 shadow-lg space-y-3.5 text-xs">
          <div className="flex items-center justify-between">
            <h3 className="text-sm font-semibold text-slate-100 flex items-center gap-2">
              <Globe className="h-4 w-4 text-cyan-400" />
              网络代理与分流路由
            </h3>
            <span className="rounded bg-slate-800 px-2 py-0.5 text-[10px] font-mono text-cyan-300">
              来源: {data?.proxy.source === 'runtime' ? 'runtime_config.json' : '.env'}
            </span>
          </div>

          <label className="flex items-center justify-between rounded-lg border border-slate-800 bg-slate-950/60 px-3 py-2">
            <span className="text-slate-200 font-medium">启用 HTTP / SOCKS5 代理</span>
            <input
              type="checkbox"
              checked={proxyEnabled}
              onChange={(e) => setProxyEnabled(e.target.checked)}
              className="h-4 w-4 accent-cyan-500"
            />
          </label>

          <div>
            <label className="block text-slate-400 mb-1">代理服务器地址</label>
            <input
              value={proxyUrl}
              onChange={(e) => {
                setProxyUrl(e.target.value);
                setProxyUrlDirty(true);
              }}
              placeholder="http://127.0.0.1:7890 或 socks5://127.0.0.1:1080"
              className="w-full rounded-lg border border-slate-700 bg-slate-950 px-3 py-1.5 font-mono text-slate-100"
            />
          </div>

          <div className="flex flex-wrap gap-4 text-slate-300">
            <label className="inline-flex items-center gap-1.5">
              <input
                type="checkbox"
                checked={proxyPolymarket}
                onChange={(e) => setProxyPolymarket(e.target.checked)}
              />
              Polymarket (Gamma/CLOB/WS)
            </label>
            <label className="inline-flex items-center gap-1.5">
              <input
                type="checkbox"
                checked={proxyWeather}
                onChange={(e) => setProxyWeather(e.target.checked)}
              />
              气象源 (NOAA/Open-Meteo)
            </label>
            <label className="inline-flex items-center gap-1.5">
              <input
                type="checkbox"
                checked={proxyAi}
                onChange={(e) => setProxyAi(e.target.checked)}
              />
              AI 模型接口
            </label>
          </div>

          <div className="flex flex-wrap gap-2">
            <button
              onClick={() => handleSaveProxy(false)}
              disabled={saving}
              className="inline-flex items-center gap-1 rounded-lg bg-cyan-600 hover:bg-cyan-500 px-3.5 py-1.5 font-semibold text-white"
            >
              <Save className="h-3.5 w-3.5" />
              保存并热重载
            </button>
            <button
              onClick={() => handleSaveProxy(true)}
              disabled={saving}
              className="inline-flex items-center gap-1 rounded-lg border border-slate-700 bg-slate-800 hover:bg-slate-700 px-3 py-1.5 text-slate-300"
            >
              <RotateCcw className="h-3.5 w-3.5" />
              重置为 .env
            </button>
          </div>

          {/* 四端点独立测试 */}
          <div className="pt-3 border-t border-slate-800 space-y-2">
            <div className="text-[11px] text-slate-400 flex items-center gap-1.5">
              <Wifi className="h-3.5 w-3.5 text-emerald-400" />
              四端点连通性与延迟测试
            </div>
            <div className="grid grid-cols-2 gap-2">
              {(
                [
                  ['gamma', 'Polymarket Gamma'],
                  ['clob', 'Polymarket CLOB'],
                  ['noaa', 'NOAA METAR'],
                  ['open_meteo', 'Open-Meteo 预报'],
                ] as const
              ).map(([k, label]) => {
                const res = proxyResults[k];
                return (
                  <button
                    key={k}
                    onClick={() => handleTestProxy(k)}
                    disabled={Boolean(res?.testing)}
                    className="text-left rounded-lg border border-slate-700/80 bg-slate-950/70 hover:bg-slate-900 disabled:opacity-75 p-2 transition"
                  >
                    <div className="flex items-center justify-between">
                      <span className="font-medium text-slate-200">{label}</span>
                      {res &&
                        (res.testing ? (
                          <Loader2 className="h-3.5 w-3.5 text-cyan-400 animate-spin" />
                        ) : res.ok ? (
                          <CheckCircle2 className="h-3.5 w-3.5 text-emerald-400" />
                        ) : (
                          <XCircle className="h-3.5 w-3.5 text-rose-400" />
                        ))}
                    </div>
                    <div className="text-[10px] font-mono text-slate-400 mt-1 truncate">
                      {res ? res.detail : '点击测试连通性'}
                    </div>
                  </button>
                );
              })}
            </div>
          </div>
        </div>

        {/* 2. AI 暴风雨风控可视化配置与连通测试 */}
        <div className="rounded-xl border border-slate-800 bg-[#131b2b] p-4 shadow-lg space-y-3.5 text-xs">
          <div className="flex items-center justify-between">
            <h3 className="text-sm font-semibold text-slate-100 flex items-center gap-2">
              <Brain className="h-4 w-4 text-fuchsia-400" />
              AI 暴风雨按需裁决配置 (600s 缓存 · Fail-Safe)
            </h3>
            <span className="text-[10px] text-slate-400">仅在高温盘触发雷暴/不稳定预警时调用</span>
          </div>

          <label className="flex items-center justify-between rounded-lg border border-slate-800 bg-slate-950/60 px-3 py-2">
            <span className="text-slate-200 font-medium">启用 AI 暴风雨智能豁免 / 熔断裁决</span>
            <input
              type="checkbox"
              checked={aiEnabled}
              onChange={(e) => setAiEnabled(e.target.checked)}
              className="h-4 w-4 accent-fuchsia-500"
            />
          </label>

          {/* 3 套一键模型预设 */}
          <div className="flex flex-wrap gap-2">
            {Object.entries(data?.ai.presets ?? {}).map(([k, p]) => (
              <button
                key={k}
                type="button"
                onClick={() => {
                  setAiBaseUrl(p.base_url);
                  setAiModel(p.model);
                }}
                className="rounded-lg border border-slate-700 bg-slate-900 hover:border-fuchsia-500/50 px-2.5 py-1 text-[11px] text-slate-200"
              >
                预设: {p.label}
              </button>
            ))}
          </div>

          <div className="grid grid-cols-2 gap-3">
            <div className="col-span-2">
              <label className="block text-slate-400 mb-1">OpenAI 兼容 Base URL</label>
              <input
                value={aiBaseUrl}
                onChange={(e) => setAiBaseUrl(e.target.value)}
                className="w-full rounded-lg border border-slate-700 bg-slate-950 px-3 py-1.5 font-mono text-slate-100"
              />
            </div>
            <div>
              <label className="block text-slate-400 mb-1">模型名称 (Model)</label>
              <input
                value={aiModel}
                onChange={(e) => setAiModel(e.target.value)}
                className="w-full rounded-lg border border-slate-700 bg-slate-950 px-3 py-1.5 font-mono text-slate-100"
              />
            </div>
            <div>
              <label className="block text-slate-400 mb-1">超时时间 (秒)</label>
              <input
                type="number"
                step="0.5"
                min="1"
                max="30"
                value={aiTimeout}
                onChange={(e) => setAiTimeout(Number(e.target.value))}
                className="w-full rounded-lg border border-slate-700 bg-slate-950 px-3 py-1.5 font-mono text-slate-100"
              />
            </div>
            <div className="col-span-2">
              <label className="block text-slate-400 mb-1">
                AI API Key{' '}
                <span className="text-emerald-400 font-mono">
                  ({data?.ai.has_api_key ? `已配置 ${data.runtime.ai_api_key_masked || '(.env)'}` : '未配置'})
                </span>
              </label>
              <div className="relative">
                <input
                  type={showAiKey ? 'text' : 'password'}
                  value={aiApiKey}
                  onChange={(e) => setAiApiKey(e.target.value)}
                  placeholder="留空则保持当前已保存密钥不变"
                  className="w-full rounded-lg border border-slate-700 bg-slate-950 pl-3 pr-9 py-1.5 font-mono text-slate-100"
                />
                <button
                  type="button"
                  onClick={() => setShowAiKey((v) => !v)}
                  className="absolute right-2.5 top-2 text-slate-400 hover:text-slate-200"
                >
                  {showAiKey ? <EyeOff className="h-4 w-4" /> : <Eye className="h-4 w-4" />}
                </button>
              </div>
            </div>
          </div>

          <div className="flex flex-wrap gap-2">
            <button
              onClick={handleSaveAi}
              disabled={saving}
              className="inline-flex items-center gap-1 rounded-lg bg-fuchsia-600 hover:bg-fuchsia-500 px-3.5 py-1.5 font-semibold text-white"
            >
              <Save className="h-3.5 w-3.5" />
              保存 AI 配置
            </button>
            <button
              onClick={handleTestAi}
              disabled={testingAi}
              className="inline-flex items-center gap-1 rounded-lg border border-fuchsia-500/40 bg-fuchsia-500/15 hover:bg-fuchsia-500/25 px-3 py-1.5 text-fuchsia-300"
            >
              {testingAi ? '测试中...' : '测试 AI 连通性'}
            </button>
          </div>

          {aiTestResult && (
            <div
              className={`rounded-lg border px-3 py-2 font-mono text-[11px] ${
                aiTestResult.ok
                  ? 'border-emerald-500/40 bg-emerald-500/10 text-emerald-300'
                  : 'border-rose-500/40 bg-rose-500/10 text-rose-300'
              }`}
            >
              {aiTestResult.detail}
            </div>
          )}
        </div>
      </div>

      <div className="grid grid-cols-1 lg:grid-cols-2 gap-5">
        {/* 3. 全局轮询与限额参数 */}
        <div className="rounded-xl border border-slate-800 bg-[#131b2b] p-4 shadow-lg space-y-3.5 text-xs">
          <h3 className="text-sm font-semibold text-slate-100 flex items-center gap-2">
            <Server className="h-4 w-4 text-emerald-400" />
            全局扫描周期与仓位限额
          </h3>

          <div className="grid grid-cols-2 gap-3">
            <div>
              <label className="block text-slate-400 mb-1">策略扫描周期 (秒)</label>
              <input
                type="number"
                step="1"
                min="1"
                max="60"
                value={scanInterval}
                onChange={(e) => setScanInterval(Number(e.target.value))}
                className="w-full rounded-lg border border-slate-700 bg-slate-950 px-2.5 py-1.5 font-mono text-slate-100"
              />
            </div>
            <div>
              <label className="block text-slate-400 mb-1">Gamma 目录同步 (秒)</label>
              <input
                type="number"
                step="10"
                min="30"
                max="900"
                value={catalogSync}
                onChange={(e) => setCatalogSync(Number(e.target.value))}
                className="w-full rounded-lg border border-slate-700 bg-slate-950 px-2.5 py-1.5 font-mono text-slate-100"
              />
            </div>
            <div>
              <label className="block text-slate-400 mb-1">Open-Meteo 预报同步 (秒)</label>
              <input
                type="number"
                step="60"
                min="120"
                max="3600"
                value={forecastSync}
                onChange={(e) => setForecastSync(Number(e.target.value))}
                className="w-full rounded-lg border border-slate-700 bg-slate-950 px-2.5 py-1.5 font-mono text-slate-100"
              />
            </div>
            <div>
              <label className="block text-slate-400 mb-1">默认单城每日上限 (USDC)</label>
              <input
                type="number"
                step="5"
                min="1"
                value={cityCap}
                onChange={(e) => setCityCap(e.target.value)}
                className="w-full rounded-lg border border-slate-700 bg-slate-950 px-2.5 py-1.5 font-mono text-slate-100"
              />
            </div>
          </div>

          <label className="flex items-center justify-between rounded-lg border border-slate-800 bg-slate-950/60 px-3 py-2">
            <span className="text-slate-200">允许多策略叠加买入同一温度档位 (同向)</span>
            <input
              type="checkbox"
              checked={allowMultiSameSide}
              onChange={(e) => setAllowMultiSameSide(e.target.checked)}
              className="h-4 w-4 accent-emerald-500"
            />
          </label>

          <button
            onClick={handleSavePolling}
            disabled={saving}
            className="inline-flex items-center gap-1 rounded-lg bg-emerald-600 hover:bg-emerald-500 px-3.5 py-1.5 font-semibold text-white"
          >
            <Save className="h-3.5 w-3.5" />
            保存全局运行参数
          </button>
        </div>

        {/* 4. 钱包与安全诊断（严格只读 .env） */}
        <div className="rounded-xl border border-slate-800 bg-[#131b2b] p-4 shadow-lg space-y-3 text-xs">
          <div className="flex items-center justify-between">
            <h3 className="text-sm font-semibold text-slate-100 flex items-center gap-2">
              <Lock className="h-4 w-4 text-amber-400" />
              实盘钱包与安全诊断 (仅从 .env 只读加载)
            </h3>
          </div>
          <p className="text-[11px] text-slate-400">
            出于私钥安全底线，钱包私钥 (`POLYMARKET_PRIVATE_KEY`) 绝不通过浏览器传输或编辑。如需配置实盘，请直接修改项目根目录的 <code className="text-cyan-300">.env</code> 后重启服务。
          </p>

          {data && (
            <div className="grid grid-cols-2 gap-2.5 font-mono text-[11px]">
              <div className="rounded-lg bg-slate-950/70 border border-slate-800 p-2.5">
                <div className="text-slate-500 font-sans">签名私钥状态</div>
                <div
                  className={`mt-1 font-semibold ${
                    data.env.has_private_key ? 'text-emerald-400' : 'text-amber-300'
                  }`}
                >
                  {data.env.has_private_key ? '已加载 (实盘就绪)' : '未配置 (只读观摩模式)'}
                </div>
              </div>
              <div className="rounded-lg bg-slate-950/70 border border-slate-800 p-2.5">
                <div className="text-slate-500 font-sans">代理钱包 (Funder)</div>
                <div className="mt-1 text-slate-200">
                  {data.env.masked_funder_address || '未配置'}
                </div>
              </div>
              <div className="rounded-lg bg-slate-950/70 border border-slate-800 p-2.5">
                <div className="text-slate-500 font-sans">服务监听 / 远程鉴权</div>
                <div className="mt-1 text-slate-200">
                  {data.env.host}:{data.env.port} ·{' '}
                  {data.env.auth_enabled ? 'Token 已开启' : '本地无鉴权'}
                </div>
              </div>
              <div className="rounded-lg bg-slate-950/70 border border-slate-800 p-2.5">
                <div className="text-slate-500 font-sans">签名类型 / Polygon RPC</div>
                <div className="mt-1 text-slate-200">
                  Type {data.env.signature_type} · {data.env.rpc_count} 个节点
                </div>
              </div>
            </div>
          )}
        </div>
      </div>

      {/* 5. 系统版本与一键更新 */}
      <div className="rounded-xl border border-slate-800 bg-[#131b2b] p-4 shadow-lg space-y-3 text-xs">
        <div className="flex flex-wrap items-center justify-between gap-2">
          <div className="flex items-center gap-2">
            <GitBranch className="h-4 w-4 text-cyan-400" />
            <h3 className="text-sm font-semibold text-slate-100">系统版本与一键更新</h3>
            <span className="rounded-full bg-cyan-500/15 border border-cyan-500/30 px-2 py-0.5 text-[10px] font-mono text-cyan-300">
              v{systemVersion?.app_version ?? '2.0.0'}
              {systemVersion?.current_commit && systemVersion.current_commit !== 'unknown'
                ? ` · ${systemVersion.current_commit}`
                : ''}
            </span>
            {commitsBehind > 0 && (
              <span className="rounded-full bg-amber-500/15 border border-amber-500/40 px-2 py-0.5 text-[10px] font-semibold text-amber-300">
                发现 {commitsBehind} 个新提交
              </span>
            )}
          </div>
          <div className="flex items-center gap-2">
            {onRefreshVersion && (
              <button
                type="button"
                onClick={() => void onRefreshVersion()}
                className="inline-flex items-center gap-1 rounded-lg border border-slate-700 bg-slate-800 hover:bg-slate-700 px-3 py-1.5 text-slate-200"
              >
                <RefreshCw className="h-3.5 w-3.5" />
                刷新版本
              </button>
            )}
            {onOpenUpdateModal && (
              <button
                type="button"
                onClick={onOpenUpdateModal}
                className="inline-flex items-center gap-1.5 rounded-lg bg-cyan-600 hover:bg-cyan-500 px-3.5 py-1.5 font-semibold text-white"
              >
                <CloudDownload className="h-3.5 w-3.5" />
                打开更新控制台
              </button>
            )}
          </div>
        </div>

        <div className="grid grid-cols-1 md:grid-cols-4 gap-2.5 font-mono text-[11px]">
          <div className="rounded-lg bg-slate-950/70 border border-slate-800 p-2.5">
            <div className="text-slate-500 font-sans">当前分支 / 状态</div>
            <div className="mt-1 text-slate-200 truncate">
              {systemVersion?.is_git
                ? `${systemVersion.branch} · ${
                    systemVersion.has_local_changes ? '有本地修改 (已保护)' : '工作区纯净'
                  }`
                : systemVersion?.error || '未检测到 Git 仓库'}
            </div>
          </div>
          <div className="rounded-lg bg-slate-950/70 border border-slate-800 p-2.5">
            <div className="text-slate-500 font-sans">最新提交说明</div>
            <div className="mt-1 text-slate-200 truncate" title={systemVersion?.commit_message}>
              {systemVersion?.commit_message || '--'}
            </div>
          </div>
          <div className="rounded-lg bg-slate-950/70 border border-slate-800 p-2.5">
            <div className="text-slate-500 font-sans">提交时间</div>
            <div className="mt-1 text-slate-300 truncate">
              {systemVersion?.commit_date ? systemVersion.commit_date.slice(0, 19) : '--'}
            </div>
          </div>
          <div className="rounded-lg bg-slate-950/70 border border-slate-800 p-2.5">
            <div className="text-slate-500 font-sans">远端仓库 / 重启模式</div>
            <div className="mt-1 text-slate-300 truncate" title={systemVersion?.remote_url}>
              {systemVersion?.restart_mode ?? 'standalone'} · {systemVersion?.remote_url || '--'}
            </div>
          </div>
        </div>
      </div>
    </div>
  );
};
