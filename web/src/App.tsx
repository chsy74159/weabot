import React, { useCallback, useEffect, useRef, useState } from 'react';
import {
  Activity,
  AlertOctagon,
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
  Zap,
} from 'lucide-react';
import type { DashboardSnapshot, RuntimeSettingsData, SystemVersionInfo } from './types/api';
import { api, getStoredToken, setStoredToken, UnauthorizedError } from './lib/apiClient';
import { WeabotWsClient, type WsConnectionStatus } from './lib/wsClient';
import { AuthGate } from './components/AuthGate';
import { ConfirmModal } from './components/ConfirmModal';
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
  const [actionBusy, setActionBusy] = useState(false);
  const [refreshingAccount, setRefreshingAccount] = useState(false);

  const [systemVersion, setSystemVersion] = useState<SystemVersionInfo | null>(null);
  const [commitsBehind, setCommitsBehind] = useState(0);
  const [updateModalOpen, setUpdateModalOpen] = useState(false);

  const [toast, setToast] = useState<{ msg: string; isError: boolean } | null>(null);
  const toastTimer = useRef<number | null>(null);
  const wsClientRef = useRef<WeabotWsClient | null>(null);

  const showToast = useCallback((msg: string, isError = false) => {
    setToast({ msg, isError });
    if (toastTimer.current !== null) window.clearTimeout(toastTimer.current);
    toastTimer.current = window.setTimeout(() => setToast(null), 4500);
  }, []);

  const checkAuth = useCallback(async () => {
    setAuthChecking(true);
    try {
      const st = await api.authStatus();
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
    } catch {
      setAuthenticated(false);
    } finally {
      setAuthChecking(false);
    }
  }, []);

  useEffect(() => {
    void checkAuth();
  }, [checkAuth]);

  const refreshAll = useCallback(async (forceBalanceRefresh = false) => {
    if (forceBalanceRefresh) setRefreshingAccount(true);
    try {
      const snap = await api.dashboard(forceBalanceRefresh);
      setSnapshot(snap);
      setServerOffsetSec(snap.ts - Date.now() / 1000);
    } catch (err) {
      if (err instanceof UnauthorizedError) {
        setAuthenticated(false);
      }
    } finally {
      if (forceBalanceRefresh) setRefreshingAccount(false);
    }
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

  const handleToggleBot = async () => {
    if (!snapshot) return;
    setActionBusy(true);
    try {
      if (snapshot.bot_running) {
        await api.stopBot();
        showToast('实盘自动交易已暂停');
      } else {
        await api.startBot(false);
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
      showToast(`紧急熔断已激活，已撤销 ${res.cancelled_orders} 笔挂单`, true);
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
      showToast('已解除紧急熔断并恢复实盘策略');
      setClearHaltOpen(false);
      await refreshAll();
    } catch (err) {
      showToast(err instanceof Error ? err.message : '解除熔断失败', true);
    } finally {
      setActionBusy(false);
    }
  };

  const handleSaveReflow = async (patch: Record<string, unknown>) => {
    setSavingReflow(true);
    try {
      const res = await api.updateSettings(patch);
      setRuntimeSettings(res.runtime);
      showToast('资金回流配置已保存');
      await refreshAll();
    } catch (err) {
      showToast(err instanceof Error ? err.message : '保存回流配置失败', true);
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
                  setStoredToken('');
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
                onClick={() => setTab(item.key)}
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
          <MarketsPage
            events={snapshot?.markets ?? []}
            signerReady={signerReady}
            serverOffsetSec={serverOffsetSec}
            onRefresh={() => void refreshAll()}
            onJumpToWeather={(city) => {
              setWeatherJumpCity(city);
              setTab('weather');
            }}
            onToast={showToast}
          />
        )}

        {tab === 'trading' && (
          <TradingPositionsPage
            snapshot={snapshot}
            serverOffsetSec={serverOffsetSec}
            onRefresh={() => void refreshAll()}
            onOpenReflowModal={() => void openReflowModal()}
            onToast={showToast}
          />
        )}

        {tab === 'weather' && (
          <WeatherOraclePage initialCity={weatherJumpCity} onToast={showToast} />
        )}

        {tab === 'strategies' && <StrategiesPage onToast={showToast} />}

        {tab === 'fast' && (
          <FastReactionPage
            fastStatus={snapshot?.fast_reaction ?? null}
            onRefresh={() => void refreshAll()}
            onToast={showToast}
          />
        )}

        {tab === 'settings' && (
          <SettingsPage
            onToast={showToast}
            systemVersion={systemVersion}
            commitsBehind={commitsBehind}
            onOpenUpdateModal={() => setUpdateModalOpen(true)}
            onRefreshVersion={refreshSystemVersion}
          />
        )}

        <LogDrawer
          logs={snapshot?.logs ?? []}
          onRefresh={() => void refreshAll()}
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
        description="紧急熔断将立即停止所有自动策略、撤销全部未成交挂单，并锁定 Fail-Closed 状态直至手动解除。\n\n确认立即执行吗？"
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
