import React, { useCallback, useEffect, useRef, useState } from 'react';
import {
  Activity,
  AlertOctagon,
  AlertTriangle,
  CloudDownload,
  CloudSun,
  Layers,
  LogOut,
  Pause,
  Play,
  Radio,
  ReceiptText,
  RefreshCw,
  Repeat,
  Settings,
  Sliders,
  WifiOff,
  X,
  Zap,
} from 'lucide-react';
import type { DashboardSnapshot, RuntimeSettingsData, SystemVersionInfo } from './types/api';
import { api, clearStoredToken, getStoredToken, UnauthorizedError } from './lib/apiClient';
import { WeabotWsClient, type WsConnectionStatus } from './lib/wsClient';
import { AuthGate } from './components/AuthGate';
import { ConfirmModal } from './components/ConfirmModal';
import { ErrorBoundary } from './components/ErrorBoundary';
import { KpiStrip } from './components/KpiStrip';
import { CountdownSpotlight } from './components/CountdownSpotlight';
import { LogDrawer } from './components/LogDrawer';
import { ReflowSettingsModal } from './components/ReflowSettingsModal';
import { SystemUpdateModal } from './components/SystemUpdateModal';
import { MarketsPage } from './pages/MarketsPage';
import { TradingPositionsPage } from './pages/TradingPositionsPage';
import { WeatherOraclePage } from './pages/WeatherOraclePage';
import { StrategiesPage } from './pages/StrategiesPage';
import { FastReactionPage } from './pages/FastReactionPage';
import { SettingsPage } from './pages/SettingsPage';

type TabKey = 'markets' | 'trading' | 'weather' | 'strategies' | 'fast' | 'settings';

export const App: React.FC = () => {
  const [authChecking, setAuthChecking] = useState(true);
  const [authRequired, setAuthRequired] = useState(false);
  const [authenticated, setAuthenticated] = useState(false);
  const [authInitError, setAuthInitError] = useState<string | null>(null);
  const [authRetrying, setAuthRetrying] = useState(false);

  const [tab, setTab] = useState<TabKey>('markets');
  const [weatherJumpCity, setWeatherJumpCity] = useState<string | null>(null);
  const [snapshot, setSnapshot] = useState<DashboardSnapshot | null>(null);
  const [serverOffsetSec, setServerOffsetSec] = useState(0);
  const [wsStatus, setWsStatus] = useState<WsConnectionStatus>('DISCONNECTED');

  const [runtimeSettings, setRuntimeSettings] = useState<RuntimeSettingsData | null>(null);
  const [reflowModalOpen, setReflowModalOpen] = useState(false);
  const [savingReflow, setSavingReflow] = useState(false);

  const [estopConfirmOpen, setEstopConfirmOpen] = useState(false);
  const [clearHaltOpen, setClearHaltOpen] = useState(false);
  const [remoteCancelWarning, setRemoteCancelWarning] = useState<string | null>(null);
  const [actionBusy, setActionBusy] = useState(false);
  const [refreshingAccount, setRefreshingAccount] = useState(false);

  const [systemVersion, setSystemVersion] = useState<SystemVersionInfo | null>(null);
  const [commitsBehind, setCommitsBehind] = useState(0);
  const [updateModalOpen, setUpdateModalOpen] = useState(false);

  const [toast, setToast] = useState<{ msg: string; isError: boolean } | null>(null);
  const toastTimer = useRef<number | null>(null);
  const wsClientRef = useRef<WeabotWsClient | null>(null);
  const prevOpenOrdersCountRef = useRef<number>(0);

  const showToast = useCallback((msg: string, isError = false) => {
    setToast({ msg, isError });
    if (toastTimer.current !== null) window.clearTimeout(toastTimer.current);
    toastTimer.current = window.setTimeout(() => {
      toastTimer.current = null;
      setToast(null);
    }, 4500);
  }, []);

  useEffect(() => {
    return () => {
      if (toastTimer.current !== null) {
        window.clearTimeout(toastTimer.current);
        toastTimer.current = null;
      }
    };
  }, []);

  const checkAuth = useCallback(async (isRetry = false) => {
    if (isRetry) {
      setAuthRetrying(true);
    } else {
      setAuthChecking(true);
    }
    try {
      const st = await api.authStatus();
      setAuthInitError(null);
      setAuthRequired(st.auth_required);
      if (!st.auth_required) {
        setAuthenticated(true);
      } else {
        const stored = getStoredToken();
        if (stored) {
          try {
            await api.verifyToken(stored);
            setAuthenticated(true);
          } catch {
            setAuthenticated(false);
          }
        } else {
          setAuthenticated(false);
        }
      }
    } catch (err) {
      setAuthenticated(false);
      const detail = err instanceof Error ? err.message.trim() : '';
      setAuthInitError(
        detail
          ? `无法连接后端服务（${detail}），请检查服务是否启动或网络代理状态`
          : '无法连接后端服务，请检查服务是否启动或网络代理状态',
      );
    } finally {
      setAuthChecking(false);
      setAuthRetrying(false);
    }
  }, []);

  useEffect(() => {
    void checkAuth(false);
  }, [checkAuth]);

  useEffect(() => {
    if (!authInitError || authRetrying) return;
    const timer = window.setTimeout(() => {
      void checkAuth(true);
    }, 5000);
    return () => {
      window.clearTimeout(timer);
    };
  }, [authInitError, authRetrying, checkAuth]);

  const refreshAll = useCallback(
    async (forceBalanceRefresh = false, showErrorToast = forceBalanceRefresh) => {
      if (forceBalanceRefresh) setRefreshingAccount(true);
      try {
        const snap = await api.dashboard(forceBalanceRefresh);
        setSnapshot(snap);
        setServerOffsetSec(snap.ts - Date.now() / 1000);
      } catch (err) {
        if (err instanceof UnauthorizedError) {
          setAuthenticated(false);
        } else if (showErrorToast) {
          showToast(err instanceof Error ? err.message : '刷新账户与盘口数据失败', true);
        }
      } finally {
        if (forceBalanceRefresh) setRefreshingAccount(false);
      }
    },
    [showToast],
  );

  const handleConsumeJumpCity = useCallback(() => {
    setWeatherJumpCity(null);
  }, []);

  const openReflowModal = useCallback(async () => {
    try {
      const res = await api.settings();
      setRuntimeSettings(res.runtime);
      setReflowModalOpen(true);
    } catch (err) {
      showToast(err instanceof Error ? err.message : '加载回流配置失败', true);
    }
  }, [showToast]);

  const refreshSystemVersion = useCallback(async (): Promise<SystemVersionInfo | null> => {
    try {
      const info = await api.systemVersion();
      setSystemVersion(info);
      return info;
    } catch {
      return null;
    }
  }, []);

  useEffect(() => {
    if (!authenticated) return;
    void refreshAll();
    void refreshSystemVersion();
    const client = new WeabotWsClient({
      onSnapshot: (snap, offset) => {
        setSnapshot(snap);
        setServerOffsetSec(offset);
      },
      onStatus: setWsStatus,
      onUnauthorized: () => setAuthenticated(false),
    });
    wsClientRef.current = client;
    client.start();
    return () => {
      client.stop();
      wsClientRef.current = null;
    };
  }, [authenticated, refreshAll, refreshSystemVersion]);

  useEffect(() => {
    if (!snapshot) return;
    const currentOpenOrders = snapshot.open_orders.length;
    if (remoteCancelWarning && prevOpenOrdersCountRef.current > 0 && currentOpenOrders === 0) {
      setRemoteCancelWarning(null);
    }
    prevOpenOrdersCountRef.current = currentOpenOrders;
  }, [snapshot, remoteCancelWarning]);

  const handleToggleBot = async () => {
    if (!snapshot) return;
    setActionBusy(true);
    try {
      if (snapshot.bot_running) {
        await api.stopBot();
        showToast('实盘自动交易已暂停');
      } else {
        await api.startBot(false);
        setRemoteCancelWarning(null);
        showToast('实盘自动交易已启动');
      }
      await refreshAll();
    } catch (err) {
      showToast(err instanceof Error ? err.message : '切换机器人状态失败', true);
    } finally {
      setActionBusy(false);
    }
  };

  const handleScanNow = async () => {
    setActionBusy(true);
    try {
      const res = await api.scanNow();
      showToast(`已立即扫描全盘口，本次触发执行 ${res.executed} 笔`);
      await refreshAll();
    } catch (err) {
      showToast(err instanceof Error ? err.message : '立即扫描失败', true);
    } finally {
      setActionBusy(false);
    }
  };

  const handleConfirmEstop = async () => {
    setActionBusy(true);
    try {
      const res = await api.emergencyHalt();
      if (res.remote_cancel_ok === false) {
        const warnMsg =
          '紧急熔断已激活，但远端 CLOB 撤单失败！交易所可能仍有活跃挂单，系统正逐笔对账，请立即核查订单页或交易所。';
        setRemoteCancelWarning(warnMsg);
        showToast(warnMsg, true);
      } else {
        setRemoteCancelWarning(null);
        showToast(`紧急熔断已激活，已撤销 ${res.cancelled_orders} 笔挂单`);
      }
      setEstopConfirmOpen(false);
      await refreshAll();
    } catch (err) {
      showToast(err instanceof Error ? err.message : '触发熔断失败', true);
    } finally {
      setActionBusy(false);
    }
  };

  const handleClearHalt = async () => {
    setActionBusy(true);
    try {
      await api.startBot(true);
      setRemoteCancelWarning(null);
      showToast('已解除紧急熔断并恢复实盘策略');
      setClearHaltOpen(false);
      await refreshAll();
    } catch (err) {
      showToast(err instanceof Error ? err.message : '解除熔断失败', true);
    } finally {
      setActionBusy(false);
    }
  };

  const handleSaveReflow = async (patch: Record<string, unknown>): Promise<boolean> => {
    setSavingReflow(true);
    try {
      const res = await api.updateSettings(patch);
      setRuntimeSettings(res.runtime);
      showToast('资金回流配置已保存');
      await refreshAll();
      return true;
    } catch (err) {
      showToast(err instanceof Error ? err.message : '保存回流配置失败', true);
      return false;
    } finally {
      setSavingReflow(false);
    }
  };

  if (authChecking) {
    return (
      <div className="min-h-screen bg-[#0b0f19] flex items-center justify-center text-sm text-slate-400">
        正在连接 Weabot 2.0 引擎...
      </div>
    );
  }

  if (authInitError) {
    return (
      <div className="min-h-screen bg-[#0b0f19] flex items-center justify-center p-4">
        <div className="w-full max-w-md rounded-2xl border border-rose-500/35 bg-[#131b2b] p-6 shadow-2xl">
          <div className="flex items-center gap-3 mb-4">
            <div className="h-10 w-10 rounded-xl bg-rose-500/15 border border-rose-500/30 flex items-center justify-center text-rose-400">
              <WifiOff className="h-5 w-5" />
            </div>
            <div>
              <h1 className="text-lg font-semibold text-slate-100">无法连接 Weabot 2.0 后端服务</h1>
              <p className="text-xs text-slate-400">初始化鉴权状态探测失败，控制台暂未就绪</p>
            </div>
          </div>

          <div className="rounded-lg border border-rose-500/35 bg-rose-950/50 px-3.5 py-2.5 text-xs text-rose-200 leading-relaxed mb-4">
            {authInitError}
          </div>

          <p className="text-xs text-slate-400 mb-4">
            系统将每 5 秒自动尝试重连，您也可以确认后端进程或代理状态后点击下方按钮立即重试。
          </p>

          <button
            type="button"
            onClick={() => void checkAuth(true)}
            disabled={authRetrying}
            className="w-full inline-flex items-center justify-center gap-2 rounded-lg bg-cyan-600 hover:bg-cyan-500 disabled:opacity-60 px-4 py-2.5 text-sm font-medium text-white transition"
          >
            <RefreshCw className={`h-4 w-4 ${authRetrying ? 'animate-spin' : ''}`} />
            <span>{authRetrying ? '正在重新连接...' : '重新连接'}</span>
          </button>
        </div>
      </div>
    );
  }

  if (authRequired && !authenticated) {
    return <AuthGate onAuthenticated={() => setAuthenticated(true)} />;
  }

  const signerReady = snapshot?.signer_ready ?? false;
  const botRunning = snapshot?.bot_running ?? false;
  const emergencyHalted = snapshot?.emergency_halted ?? false;

  const navItems: Array<{ key: TabKey; label: string; icon: React.ReactNode; badge?: string }> = [
    {
      key: 'markets',
      label: '实时气温盘口大厅',
      icon: <Layers className="h-4 w-4" />,
      badge: snapshot ? String(snapshot.summary.total_events) : undefined,
    },
    {
      key: 'trading',
      label: '交易记录与持仓',
      icon: <ReceiptText className="h-4 w-4" />,
      badge: snapshot?.open_orders.length ? String(snapshot.open_orders.length) : undefined,
    },
    {
      key: 'weather',
      label: '城市气象雷达',
      icon: <CloudSun className="h-4 w-4" />,
    },
    {
      key: 'strategies',
      label: '策略设置',
      icon: <Sliders className="h-4 w-4" />,
      badge: snapshot ? String(snapshot.summary.enabled_strategies) : undefined,
    },
    {
      key: 'fast',
      label: '迅捷下单',
      icon: <Zap className="h-4 w-4" />,
      badge: snapshot?.fast_reaction?.enabled ? 'ON' : undefined,
    },
    {
      key: 'settings',
      label: '系统与网络配置',
      icon: <Settings className="h-4 w-4" />,
    },
  ];

  return (
    <div className="min-h-screen bg-[#0b0f19] text-slate-100 flex flex-col">
      {/* 顶部常驻控制栏 */}
      <header className="sticky top-0 z-30 border-b border-slate-800/90 bg-[#0d1320]/95 backdrop-blur">
        <div className="max-w-[1440px] mx-auto px-4 py-2.5 flex flex-wrap items-center justify-between gap-3">
          {/* 左侧品牌与模式状态 */}
          <div className="flex flex-wrap items-center gap-2.5">
            <div className="h-8 w-8 rounded-lg bg-gradient-to-br from-cyan-500 to-emerald-500 flex items-center justify-center text-slate-950 font-black text-sm shadow">
              W
            </div>
            <div>
              <div className="flex items-center gap-2">
                <span className="text-sm font-bold text-slate-100">Weabot 2.0</span>
                <span
                  className={`rounded-full px-2 py-0.5 text-[10px] font-semibold ${
                    signerReady
                      ? 'bg-emerald-500/15 text-emerald-300 border border-emerald-500/40'
                      : 'bg-amber-500/15 text-amber-300 border border-amber-500/40'
                  }`}
                >
                  {signerReady ? '纯实盘模式 · 签名就绪' : '只读观摩 · 未配置私钥'}
                </span>
              </div>
              <div className="flex items-center gap-2 text-[10px] font-mono text-slate-400">
                <span className="inline-flex items-center gap-1">
                  <Radio
                    className={`h-3 w-3 ${
                      wsStatus === 'CONNECTED'
                        ? 'text-emerald-400'
                        : wsStatus === 'CONNECTING'
                        ? 'text-amber-400 animate-pulse'
                        : 'text-rose-400'
                    }`}
                  />
                  UI WS: {wsStatus}
                </span>
                <span>
                  · CLOB WS: {snapshot?.clob_ws_status ?? 'DISCONNECTED'} (订阅{' '}
                  {snapshot?.clob_ws_subscribed_tokens ?? 0})
                </span>
              </div>
            </div>
          </div>

          {/* 右侧核心控制按钮组 */}
          <div className="flex flex-wrap items-center gap-2">
            <button
              onClick={() => setUpdateModalOpen(true)}
              title="查看系统版本与一键更新"
              className="relative inline-flex items-center gap-1.5 rounded-lg border border-cyan-500/35 bg-cyan-500/10 hover:bg-cyan-500/20 px-3 py-1.5 text-xs text-cyan-300"
            >
              <CloudDownload className="h-3.5 w-3.5" />
              <span className="font-mono">
                {systemVersion?.current_commit && systemVersion.current_commit !== 'unknown'
                  ? `v${systemVersion.current_commit}`
                  : '系统更新'}
              </span>
              {commitsBehind > 0 && (
                <span className="inline-flex h-2 w-2 rounded-full bg-amber-400 animate-ping" />
              )}
            </button>

            <button
              onClick={openReflowModal}
              className="inline-flex items-center gap-1.5 rounded-lg border border-amber-500/35 bg-amber-500/10 hover:bg-amber-500/20 px-3 py-1.5 text-xs text-amber-300"
            >
              <Repeat className="h-3.5 w-3.5" />
              资金回流: {snapshot?.reflow?.enabled ? '开' : '关'}
            </button>

            <button
              onClick={handleScanNow}
              disabled={actionBusy}
              className="inline-flex items-center gap-1.5 rounded-lg border border-slate-700 bg-slate-800 hover:bg-slate-700 px-3 py-1.5 text-xs text-slate-200 disabled:opacity-50"
            >
              <RefreshCw className={`h-3.5 w-3.5 ${actionBusy ? 'animate-spin' : ''}`} />
              立即扫描
            </button>

            <button
              onClick={handleToggleBot}
              disabled={actionBusy || (!botRunning && (!signerReady || emergencyHalted))}
              title={
                !signerReady
                  ? '请先在根目录 .env 配置 POLYMARKET_PRIVATE_KEY 后重启'
                  : emergencyHalted
                  ? '请先解除紧急熔断'
                  : ''
              }
              className={`inline-flex items-center gap-1.5 rounded-lg px-3.5 py-1.5 text-xs font-semibold text-white transition disabled:opacity-40 ${
                botRunning
                  ? 'bg-amber-600 hover:bg-amber-500'
                  : 'bg-emerald-600 hover:bg-emerald-500'
              }`}
            >
              {botRunning ? <Pause className="h-3.5 w-3.5" /> : <Play className="h-3.5 w-3.5" />}
              {botRunning ? '暂停策略' : '启动策略'}
            </button>

            <button
              onClick={() => setEstopConfirmOpen(true)}
              disabled={actionBusy}
              className="inline-flex items-center gap-1.5 rounded-lg bg-rose-600 hover:bg-rose-500 px-3 py-1.5 text-xs font-bold text-white shadow"
            >
              <AlertOctagon className="h-3.5 w-3.5" />
              紧急熔断
            </button>

            {authRequired && (
              <button
                onClick={() => {
                  clearStoredToken();
                  setAuthenticated(false);
                }}
                title="退出登录"
                className="rounded-lg border border-slate-700 bg-slate-900 hover:bg-slate-800 p-1.5 text-slate-400 hover:text-slate-200"
              >
                <LogOut className="h-4 w-4" />
              </button>
            )}
          </div>
        </div>

        {/* 6 大标签页导航栏 */}
        <div className="max-w-[1440px] mx-auto px-4 flex items-center gap-1 overflow-x-auto border-t border-slate-800/70">
          {navItems.map((item) => {
            const active = tab === item.key;
            return (
              <button
                key={item.key}
                onClick={() => {
                  if (item.key !== 'weather') setWeatherJumpCity(null);
                  setTab(item.key);
                }}
                className={`inline-flex items-center gap-1.5 px-3.5 py-2.5 text-xs font-medium whitespace-nowrap border-b-2 transition ${
                  active
                    ? 'border-cyan-400 text-cyan-300 bg-cyan-500/5'
                    : 'border-transparent text-slate-400 hover:text-slate-200'
                }`}
              >
                {item.icon}
                <span>{item.label}</span>
                {item.badge && (
                  <span
                    className={`rounded-full px-1.5 py-0.5 text-[10px] font-mono ${
                      item.badge === 'ON'
                        ? 'bg-fuchsia-500/25 text-fuchsia-300'
                        : 'bg-slate-800 text-slate-300'
                    }`}
                  >
                    {item.badge}
                  </span>
                )}
              </button>
            );
          })}
        </div>
      </header>

      {/* 远端撤单失败持久告警横幅 */}
      {remoteCancelWarning && (
        <div role="alert" className="bg-red-950/95 border-b-2 border-red-500 shadow-lg">
          <div className="max-w-[1440px] mx-auto px-4 py-3 flex flex-wrap items-center justify-between gap-3 text-xs">
            <div className="flex items-center gap-2.5 text-red-100 font-semibold">
              <AlertTriangle className="h-4 w-4 text-red-400 shrink-0 animate-pulse" />
              <span>{remoteCancelWarning}</span>
            </div>
            <div className="flex items-center gap-2">
              <button
                type="button"
                onClick={() => setTab('trading')}
                className="rounded-lg border border-red-400/50 bg-red-900/70 hover:bg-red-800 px-2.5 py-1 font-medium text-red-100 transition"
              >
                核查订单页
              </button>
              <button
                type="button"
                onClick={() => setRemoteCancelWarning(null)}
                aria-label="忽略远端撤单告警"
                className="inline-flex items-center gap-1 rounded-lg border border-red-500/40 bg-red-950 hover:bg-red-900 px-2.5 py-1 text-red-200 transition"
              >
                <X className="h-3.5 w-3.5" />
                <span>忽略</span>
              </button>
            </div>
          </div>
        </div>
      )}

      {/* 紧急熔断横幅 */}
      {emergencyHalted && (
        <div className="bg-rose-950/90 border-b border-rose-500/50">
          <div className="max-w-[1440px] mx-auto px-4 py-2.5 flex flex-wrap items-center justify-between gap-2 text-xs">
            <div className="flex items-center gap-2 text-rose-200 font-medium">
              <Activity className="h-4 w-4 text-rose-400 animate-pulse" />
              <span>紧急熔断已激活 (Fail-Closed)：{snapshot?.emergency_reason || '自动交易已锁定'}</span>
            </div>
            <button
              onClick={() => setClearHaltOpen(true)}
              className="rounded-lg bg-rose-600 hover:bg-rose-500 px-3 py-1 font-semibold text-white"
            >
              解除熔断并启动
            </button>
          </div>
        </div>
      )}

      {/* Protocol V2 / ExchangeV3 链上授权异常横幅 */}
      {signerReady &&
        snapshot?.allowance_health &&
        (!snapshot.allowance_health.query_success || !snapshot.allowance_health.healthy) && (
          <div className="bg-amber-950/90 border-b border-amber-500/50">
            <div className="max-w-[1440px] mx-auto px-4 py-2.5 flex flex-wrap items-center justify-between gap-2 text-xs">
              <div className="flex items-center gap-2 text-amber-200 font-medium">
                <AlertTriangle className="h-4 w-4 shrink-0 text-amber-400" />
                <span>
                  {snapshot.allowance_health.query_success
                    ? 'Protocol V2 / ExchangeV3 链上授权异常：'
                    : 'Protocol V2 / ExchangeV3 链上授权体检未完成：'}
                  {snapshot.allowance_health.issues?.length
                    ? snapshot.allowance_health.issues.join('；')
                    : 'Polygon RPC 不可用'}
                </span>
              </div>
              <button
                type="button"
                onClick={() => void refreshAll(true, true)}
                className="rounded-lg border border-amber-400/50 bg-amber-900/70 hover:bg-amber-800 px-2.5 py-1 font-medium text-amber-100 transition"
              >
                重新体检
              </button>
            </div>
          </div>
        )}

      {/* NEX 每日维护窗口保护横幅 */}
      {snapshot?.nex_maintenance_active && (
        <div className="bg-cyan-950/85 border-b border-cyan-500/40">
          <div className="max-w-[1440px] mx-auto px-4 py-2 flex flex-wrap items-center justify-between gap-2 text-xs text-cyan-200">
            <div className="flex items-center gap-2 font-medium">
              <AlertTriangle className="h-4 w-4 shrink-0 text-cyan-400" />
              <span>{snapshot.nex_maintenance_reason || 'NEX 每日维护窗口保护中，暂停自动开仓与挂单'}</span>
            </div>
            <button
              type="button"
              onClick={() => setTab('strategies')}
              className="rounded-lg border border-cyan-400/40 bg-cyan-900/60 hover:bg-cyan-800 px-2.5 py-1 font-medium text-cyan-100 transition"
            >
              调整窗口
            </button>
          </div>
        </div>
      )}

      {/* 主内容区域：常驻 5 卡 KPI + 聚光灯 + 当前标签页 + 底部实时日志抽屉 */}
      <main className="flex-1 max-w-[1440px] w-full mx-auto px-4 py-4">
        <KpiStrip
          snapshot={snapshot}
          refreshing={refreshingAccount}
          onRefresh={() => void refreshAll(true)}
          onOpenReflowModal={() => void openReflowModal()}
        />

        <CountdownSpotlight
          candidates={snapshot?.candidates ?? []}
          serverOffsetSec={serverOffsetSec}
        />

        {tab === 'markets' && (
          <ErrorBoundary fallbackTitle="实时气温盘口大厅渲染异常" onReset={() => void refreshAll(false, true)}>
            <MarketsPage
              events={snapshot?.markets ?? []}
              signerReady={signerReady}
              serverOffsetSec={serverOffsetSec}
              onRefresh={() => void refreshAll(false, true)}
              onJumpToWeather={(city) => {
                setWeatherJumpCity(city);
                setTab('weather');
              }}
              onToast={showToast}
            />
          </ErrorBoundary>
        )}

        {tab === 'trading' && (
          <ErrorBoundary fallbackTitle="交易记录与持仓页面渲染异常" onReset={() => void refreshAll(false, true)}>
            <TradingPositionsPage
              snapshot={snapshot}
              serverOffsetSec={serverOffsetSec}
              onRefresh={() => void refreshAll(false, true)}
              onOpenReflowModal={() => void openReflowModal()}
              onToast={showToast}
            />
          </ErrorBoundary>
        )}

        {tab === 'weather' && (
          <ErrorBoundary fallbackTitle="城市气象雷达页面渲染异常" onReset={() => void refreshAll(false, true)}>
            <WeatherOraclePage
              initialCity={weatherJumpCity}
              onInitialCityConsumed={handleConsumeJumpCity}
              onToast={showToast}
            />
          </ErrorBoundary>
        )}

        {tab === 'strategies' && (
          <ErrorBoundary fallbackTitle="策略设置页面渲染异常" onReset={() => void refreshAll(false, true)}>
            <StrategiesPage onToast={showToast} />
          </ErrorBoundary>
        )}

        {tab === 'fast' && (
          <ErrorBoundary fallbackTitle="迅捷下单页面渲染异常" onReset={() => void refreshAll(false, true)}>
            <FastReactionPage
              fastStatus={snapshot?.fast_reaction ?? null}
              onRefresh={() => void refreshAll(false, true)}
              onToast={showToast}
            />
          </ErrorBoundary>
        )}

        {tab === 'settings' && (
          <ErrorBoundary fallbackTitle="系统与网络配置页面渲染异常" onReset={() => void refreshAll(false, true)}>
            <SettingsPage
              onToast={showToast}
              systemVersion={systemVersion}
              commitsBehind={commitsBehind}
              onOpenUpdateModal={() => setUpdateModalOpen(true)}
              onRefreshVersion={refreshSystemVersion}
            />
          </ErrorBoundary>
        )}

        <LogDrawer
          logs={snapshot?.logs ?? []}
          onRefresh={() => void refreshAll(false, true)}
          onToast={showToast}
        />
      </main>

      {/* 弹窗集合 */}
      <ReflowSettingsModal
        open={reflowModalOpen}
        runtime={runtimeSettings}
        saving={savingReflow}
        onSave={handleSaveReflow}
        onClose={() => setReflowModalOpen(false)}
      />

      <ConfirmModal
        open={estopConfirmOpen}
        title="确认触发紧急熔断 (E-STOP)"
        description={
          '紧急熔断将立即停止所有自动策略、撤销全部未成交挂单，并锁定 Fail-Closed 状态直至手动解除。\n\n确认立即执行吗？'
        }
        confirmLabel="立即熔断"
        loading={actionBusy}
        onConfirm={handleConfirmEstop}
        onCancel={() => setEstopConfirmOpen(false)}
      />

      <ConfirmModal
        open={clearHaltOpen}
        title="确认解除紧急熔断并恢复实盘"
        description="请确认已排查完导致熔断的异常原因。确认后将解除 Fail-Closed 锁定并恢复实盘策略运行。"
        confirmLabel="解除熔断并启动"
        danger={false}
        loading={actionBusy}
        onConfirm={handleClearHalt}
        onCancel={() => setClearHaltOpen(false)}
      />

      <SystemUpdateModal
        open={updateModalOpen}
        versionInfo={systemVersion}
        onClose={() => setUpdateModalOpen(false)}
        onVersionRefresh={refreshSystemVersion}
        onUpdateStatusChange={setCommitsBehind}
        onToast={showToast}
      />

      {/* 非阻塞 Toast 通知 */}
      {toast && (
        <div
          className={`fixed bottom-5 right-5 z-50 max-w-sm rounded-xl border px-4 py-2.5 text-xs font-medium shadow-2xl ${
            toast.isError
              ? 'border-rose-500/50 bg-rose-950/95 text-rose-200'
              : 'border-emerald-500/50 bg-emerald-950/95 text-emerald-200'
          }`}
        >
          {toast.msg}
        </div>
      )}
    </div>
  );
};

export default App;
