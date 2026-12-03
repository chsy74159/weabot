import { useCallback, useEffect, useRef, useState } from 'react';
import {
  AlertOctagon,
  CloudSun,
  LayoutDashboard,
  Play,
  RefreshCw,
  Settings,
  ShieldAlert,
  Sliders,
  Square,
  TrendingUp,
} from 'lucide-react';
import { AuthGate } from './components/AuthGate';
import { api, UnauthorizedError } from './lib/apiClient';
import { WeabotWsClient, type WsConnectionStatus } from './lib/wsClient';
import { DashboardPage } from './pages/DashboardPage';
import { MarketsPage } from './pages/MarketsPage';
import { SettingsPage } from './pages/SettingsPage';
import { StrategiesPage } from './pages/StrategiesPage';
import { WeatherOraclePage } from './pages/WeatherOraclePage';
import type { DashboardSnapshot } from './types/api';

type TabId = 'dashboard' | 'markets' | 'weather' | 'strategies' | 'settings';

export function App() {
  const [tab, setTab] = useState<TabId>('dashboard');
  const [authRequired, setAuthRequired] = useState(false);
  const [snapshot, setSnapshot] = useState<DashboardSnapshot | null>(null);
  const [wsStatus, setWsStatus] = useState<WsConnectionStatus>('DISCONNECTED');
  const [toast, setToast] = useState<{ msg: string; isError: boolean } | null>(null);
  const [confirmClearHaltModal, setConfirmClearHaltModal] = useState(false);
  const [scanning, setScanning] = useState(false);

  const wsRef = useRef<WeabotWsClient | null>(null);

  const notify = useCallback((msg: string, isError = false) => {
    setToast({ msg, isError });
    window.setTimeout(() => setToast(null), 4500);
  }, []);

  const refreshDashboard = useCallback(async () => {
    try {
      const snap = await api.dashboard();
      setSnapshot(snap);
      setAuthRequired(false);
    } catch (err) {
      if (err instanceof UnauthorizedError) {
        setAuthRequired(true);
      }
    }
  }, []);

  useEffect(() => {
    void refreshDashboard();
    const client = new WeabotWsClient({
      onSnapshot: (snap) => {
        setSnapshot(snap);
        setAuthRequired(false);
      },
      onStatus: setWsStatus,
      onUnauthorized: () => setAuthRequired(true),
    });
    wsRef.current = client;
    client.start();
    return () => client.stop();
  }, [refreshDashboard]);

  const handleToggleBot = async () => {
    if (!snapshot) return;
    if (snapshot.emergency_halted) {
      setConfirmClearHaltModal(true);
      return;
    }
    try {
      if (snapshot.bot_running) {
        await api.stopBot();
        notify('Trading loop paused');
      } else {
        await api.startBot(false);
        notify('Trading loop started');
      }
      await refreshDashboard();
    } catch (e) {
      notify(e instanceof Error ? e.message : 'Action failed', true);
    }
  };

  const handleClearEmergencyHalt = async () => {
    setConfirmClearHaltModal(false);
    try {
      await api.startBot(true);
      notify('Emergency halt cleared & bot resumed');
      await refreshDashboard();
    } catch (e) {
      notify(e instanceof Error ? e.message : 'Failed to clear halt', true);
    }
  };

  const handleEmergencyHalt = async () => {
    try {
      const res = await api.emergencyHalt();
      notify(`EMERGENCY HALT active · cancelled ${res.cancelled_orders} order(s)`, true);
      await refreshDashboard();
    } catch (e) {
      notify(e instanceof Error ? e.message : 'Emergency halt failed', true);
    }
  };

  const handleScanNow = async () => {
    setScanning(true);
    try {
      const res = await api.scanNow();
      notify(`Scan completed (${res.executed} order action(s))`);
      await refreshDashboard();
    } catch (e) {
      notify(e instanceof Error ? e.message : 'Scan failed', true);
    } finally {
      setScanning(false);
    }
  };

  if (authRequired) {
    return (
      <AuthGate
        onAuthenticated={() => {
          setAuthRequired(false);
          void refreshDashboard();
          wsRef.current?.start();
        }}
      />
    );
  }

  const signerReady = snapshot?.signer_ready ?? false;
  const halted = snapshot?.emergency_halted ?? false;
  const running = snapshot?.bot_running ?? false;

  return (
    <div className="min-h-screen bg-slate-950 text-slate-100 flex flex-col">
      {/* Top Control Header */}
      <header className="sticky top-0 z-30 border-b border-slate-800 bg-slate-950/95 backdrop-blur">
        <div className="max-w-7xl mx-auto px-4 py-3 flex flex-wrap items-center justify-between gap-3">
          <div className="flex items-center gap-3">
            <div className="h-8 w-8 rounded-lg bg-emerald-500/20 border border-emerald-500/40 flex items-center justify-center text-emerald-400 font-bold text-sm">
              W2
            </div>
            <div>
              <div className="text-sm font-semibold tracking-tight">Weabot 2.0</div>
              <div className="text-[11px] text-slate-400 font-mono">
                NOAA/METAR Live Engine · WS {wsStatus}
              </div>
            </div>
          </div>

          <div className="flex flex-wrap items-center gap-2">
            {/* Signer Status Badge */}
            <span
              className={`rounded-lg border px-2.5 py-1 text-[11px] font-mono ${
                signerReady
                  ? 'border-emerald-500/40 bg-emerald-500/10 text-emerald-300'
                  : 'border-amber-500/40 bg-amber-500/10 text-amber-300'
              }`}
              title={snapshot?.wallet_address || 'Set POLYMARKET_PRIVATE_KEY in .env to enable live execution'}
            >
              {signerReady ? 'LIVE · SIGNER READY' : 'READ-ONLY · NO KEY'}
            </span>

            <button
              onClick={() => void handleScanNow()}
              disabled={scanning}
              className="flex items-center gap-1.5 rounded-lg border border-slate-700 bg-slate-800 hover:bg-slate-700 px-3 py-1.5 text-xs text-slate-200"
            >
              <RefreshCw className={`h-3.5 w-3.5 ${scanning ? 'animate-spin' : ''}`} />
              Scan Now
            </button>

            <button
              onClick={() => void handleToggleBot()}
              disabled={!halted && !running && !signerReady}
              title={!signerReady ? 'Configure POLYMARKET_PRIVATE_KEY in .env first' : undefined}
              className={`flex items-center gap-1.5 rounded-lg px-3 py-1.5 text-xs font-medium text-white transition disabled:opacity-50 ${
                halted
                  ? 'bg-amber-600 hover:bg-amber-500'
                  : running
                    ? 'bg-slate-700 hover:bg-slate-600'
                    : 'bg-emerald-600 hover:bg-emerald-500'
              }`}
            >
              {halted ? (
                <>
                  <ShieldAlert className="h-3.5 w-3.5" />
                  Clear Halt & Start
                </>
              ) : running ? (
                <>
                  <Square className="h-3.5 w-3.5" />
                  Pause Bot
                </>
              ) : (
                <>
                  <Play className="h-3.5 w-3.5" />
                  Start Bot
                </>
              )}
            </button>

            <button
              onClick={() => void handleEmergencyHalt()}
              className="flex items-center gap-1.5 rounded-lg border border-rose-500/50 bg-rose-600/20 hover:bg-rose-600/30 px-3 py-1.5 text-xs font-medium text-rose-300"
            >
              <AlertOctagon className="h-3.5 w-3.5" />
              E-STOP
            </button>
          </div>
        </div>

        {/* Navigation Tabs */}
        <div className="max-w-7xl mx-auto px-4 flex gap-1 overflow-x-auto">
          {(
            [
              ['dashboard', 'Dashboard', LayoutDashboard],
              ['markets', 'Markets', TrendingUp],
              ['weather', 'Weather Oracle', CloudSun],
              ['strategies', 'Strategies & Guardian', Sliders],
              ['settings', 'Settings & VPS', Settings],
            ] as const
          ).map(([id, label, Icon]) => (
            <button
              key={id}
              onClick={() => setTab(id)}
              className={`flex items-center gap-1.5 border-b-2 px-3 py-2 text-xs font-medium whitespace-nowrap transition ${
                tab === id
                  ? 'border-emerald-400 text-emerald-300'
                  : 'border-transparent text-slate-400 hover:text-slate-200'
              }`}
            >
              <Icon className="h-3.5 w-3.5" />
              {label}
            </button>
          ))}
        </div>
      </header>

      {/* Emergency Halt Banner */}
      {halted && (
        <div className="bg-rose-950/80 border-b border-rose-500/40 px-4 py-2 text-xs text-rose-200 flex items-center justify-center gap-2">
          <ShieldAlert className="h-4 w-4 text-rose-400" />
          <span>
            <strong>EMERGENCY HALT ACTIVE:</strong> {snapshot?.emergency_reason || 'Fail-Closed lock engaged'}
          </span>
        </div>
      )}

      {/* Main Content */}
      <main className="flex-1 max-w-7xl w-full mx-auto px-4 py-5">
        {tab === 'dashboard' && (
          <DashboardPage
            snapshot={snapshot}
            onRefresh={() => void refreshDashboard()}
            onNotify={notify}
          />
        )}
        {tab === 'markets' && <MarketsPage onNotify={notify} />}
        {tab === 'weather' && <WeatherOraclePage onNotify={notify} />}
        {tab === 'strategies' && <StrategiesPage onNotify={notify} />}
        {tab === 'settings' && <SettingsPage onNotify={notify} />}
      </main>

      {/* Toast Notification */}
      {toast && (
        <div
          className={`fixed bottom-4 right-4 z-50 rounded-xl border px-4 py-2.5 text-xs font-medium shadow-xl ${
            toast.isError
              ? 'border-rose-500/40 bg-rose-950/95 text-rose-200'
              : 'border-emerald-500/40 bg-emerald-950/95 text-emerald-200'
          }`}
        >
          {toast.msg}
        </div>
      )}

      {/* Confirm Clear Emergency Halt Modal */}
      {confirmClearHaltModal && (
        <div className="fixed inset-0 z-50 bg-black/70 flex items-center justify-center p-4">
          <div className="max-w-sm w-full rounded-2xl border border-amber-500/40 bg-slate-900 p-5 space-y-4">
            <h3 className="text-base font-semibold text-amber-300">Clear Emergency Halt & Resume?</h3>
            <p className="text-xs text-slate-300">
              Reason: <span className="font-mono">{snapshot?.emergency_reason}</span>. Confirming
              will clear the Fail-Closed lock, log an audit entry, and start the trading loop.
            </p>
            <div className="flex justify-end gap-2">
              <button
                onClick={() => setConfirmClearHaltModal(false)}
                className="rounded-lg border border-slate-700 px-3 py-1.5 text-xs text-slate-300"
              >
                Keep Halted
              </button>
              <button
                onClick={() => void handleClearEmergencyHalt()}
                className="rounded-lg bg-amber-600 hover:bg-amber-500 px-3 py-1.5 text-xs font-medium text-white"
              >
                Clear Halt & Start
              </button>
            </div>
          </div>
        </div>
      )}
    </div>
  );
}

export default App;
