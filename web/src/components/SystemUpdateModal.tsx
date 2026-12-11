import React, { useCallback, useEffect, useRef, useState } from 'react';
import {
  AlertTriangle,
  CheckCircle2,
  CloudDownload,
  GitBranch,
  Power,
  RefreshCw,
  RotateCw,
  Terminal,
  X,
} from 'lucide-react';
import type { SystemCheckUpdateResponse, SystemVersionInfo } from '../types/api';
import { api } from '../lib/apiClient';
import { ConfirmModal } from './ConfirmModal';

interface SystemUpdateModalProps {
  open: boolean;
  versionInfo: SystemVersionInfo | null;
  onClose: () => void;
  onVersionRefresh: () => Promise<SystemVersionInfo | null>;
  onUpdateStatusChange: (commitsBehind: number) => void;
  onToast: (msg: string, isError?: boolean) => void;
}

export const SystemUpdateModal: React.FC<SystemUpdateModalProps> = ({
  open,
  versionInfo,
  onClose,
  onVersionRefresh,
  onUpdateStatusChange,
  onToast,
}) => {
  const [checking, setChecking] = useState(false);
  const [checkResult, setCheckResult] = useState<SystemCheckUpdateResponse | null>(null);

  const [installDeps, setInstallDeps] = useState(true);
  const [buildFrontend, setBuildFrontend] = useState(true);
  const [autoRestart, setAutoRestart] = useState(true);
  const [stashLocal, setStashLocal] = useState(true);
  const [forceOverwrite, setForceOverwrite] = useState(false);

  const [updating, setUpdating] = useState(false);
  const [logs, setLogs] = useState<string[]>([]);
  const [terminalStatus, setTerminalStatus] = useState<string>('就绪');
  const [terminalFailed, setTerminalFailed] = useState(false);

  const [restarting, setRestarting] = useState(false);
  const [restartSeconds, setRestartSeconds] = useState(1);
  const [restartReady, setRestartReady] = useState(false);
  const [restartTimedOut, setRestartTimedOut] = useState(false);

  const [forceConfirmOpen, setForceConfirmOpen] = useState(false);
  const [restartConfirmOpen, setRestartConfirmOpen] = useState(false);

  const logsEndRef = useRef<HTMLDivElement | null>(null);
  const pollDelayTimer = useRef<number | null>(null);
  const pollInterval = useRef<number | null>(null);
  const reloadTimer = useRef<number | null>(null);
  const mountedRef = useRef(true);
  const pollSessionRef = useRef(0);
  const healthInFlightRef = useRef(false);

  const clearPollTimers = useCallback(() => {
    pollSessionRef.current += 1;
    healthInFlightRef.current = false;
    if (pollDelayTimer.current !== null) {
      window.clearTimeout(pollDelayTimer.current);
      pollDelayTimer.current = null;
    }
    if (pollInterval.current !== null) {
      window.clearInterval(pollInterval.current);
      pollInterval.current = null;
    }
    if (reloadTimer.current !== null) {
      window.clearTimeout(reloadTimer.current);
      reloadTimer.current = null;
    }
  }, []);

  useEffect(() => {
    mountedRef.current = true;
    return () => {
      mountedRef.current = false;
      clearPollTimers();
    };
  }, [clearPollTimers]);

  useEffect(() => {
    logsEndRef.current?.scrollIntoView({ behavior: 'smooth' });
  }, [logs]);

  const handleCheckUpdates = useCallback(async () => {
    setChecking(true);
    try {
      const res = await api.systemCheckUpdate();
      setCheckResult(res);
      if (res.success) {
        onUpdateStatusChange(res.commits_behind ?? 0);
      }
    } catch (err) {
      const msg = err instanceof Error ? err.message : '检查远端更新失败';
      setCheckResult({
        success: false,
        is_git: versionInfo?.is_git ?? false,
        error: msg,
        app_version: versionInfo?.app_version ?? '2.0.0',
        branch: versionInfo?.branch ?? 'unknown',
        current_commit: versionInfo?.current_commit ?? 'unknown',
        current_commit_full: versionInfo?.current_commit_full ?? '',
        commit_author: versionInfo?.commit_author ?? '',
        commit_message: versionInfo?.commit_message ?? '',
        commit_date: versionInfo?.commit_date ?? '',
        remote_url: versionInfo?.remote_url ?? '',
        has_local_changes: versionInfo?.has_local_changes ?? false,
        tracked_changes: versionInfo?.tracked_changes ?? [],
        untracked_files: versionInfo?.untracked_files ?? [],
        is_updating: false,
        pid: versionInfo?.pid ?? 0,
        restart_mode: versionInfo?.restart_mode ?? 'standalone',
      });
    } finally {
      setChecking(false);
    }
  }, [onUpdateStatusChange, versionInfo]);

  useEffect(() => {
    if (!open) return;
    setRestartTimedOut(false);
    void onVersionRefresh().then(() => {
      void handleCheckUpdates();
    });
    // Only trigger automatically when modal opens
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [open]);

  const startPollOnlineAndReload = useCallback(
    (prevPid?: number) => {
      clearPollTimers();
      const session = pollSessionRef.current;
      setRestarting(true);
      setRestartReady(false);
      setRestartTimedOut(false);
      setRestartSeconds(1);

      let attempt = 0;
      let sawDrop = false;

      pollDelayTimer.current = window.setTimeout(() => {
        if (!mountedRef.current || pollSessionRef.current !== session) return;
        pollInterval.current = window.setInterval(async () => {
          if (!mountedRef.current || pollSessionRef.current !== session) {
            clearPollTimers();
            return;
          }
          if (healthInFlightRef.current) return;
          healthInFlightRef.current = true;
          attempt += 1;
          setRestartSeconds(Math.max(1, Math.round(attempt * 1.5)));

          try {
            const resp = await fetch('/api/health', { cache: 'no-store' });
            if (!mountedRef.current || pollSessionRef.current !== session) return;
            if (resp.ok) {
              const data = (await resp.json()) as { pid?: number };
              if (!mountedRef.current || pollSessionRef.current !== session) return;
              const pidChanged =
                typeof data.pid === 'number' &&
                typeof prevPid === 'number' &&
                prevPid > 0 &&
                data.pid !== prevPid;
              if (sawDrop || pidChanged) {
                clearPollTimers();
                if (!mountedRef.current) return;
                setRestartReady(true);
                reloadTimer.current = window.setTimeout(() => {
                  reloadTimer.current = null;
                  if (mountedRef.current) {
                    window.location.reload();
                  }
                }, 700);
                return;
              }
            } else {
              sawDrop = true;
            }
          } catch {
            if (!mountedRef.current || pollSessionRef.current !== session) return;
            sawDrop = true;
          } finally {
            if (pollSessionRef.current === session) {
              healthInFlightRef.current = false;
            }
          }

          if (attempt >= 40 && mountedRef.current && pollSessionRef.current === session) {
            clearPollTimers();
            setRestartTimedOut(true);
          }
        }, 1500);
      }, 1800);
    },
    [clearPollTimers],
  );

  const handleClose = useCallback(() => {
    if (updating || (restarting && !restartTimedOut)) return;
    clearPollTimers();
    setRestarting(false);
    setRestartReady(false);
    setRestartTimedOut(false);
    onClose();
  }, [clearPollTimers, onClose, restartTimedOut, restarting, updating]);

  const runExecuteUpdate = async () => {
    setForceConfirmOpen(false);
    setUpdating(true);
    setTerminalFailed(false);
    setTerminalStatus('执行中...');
    setLogs(['> 正在启动版本升级引擎...']);

    const prevPid =
      checkResult?.version_info?.pid ?? checkResult?.pid ?? versionInfo?.pid;

    try {
      const res = await api.systemUpdate({
        restart: autoRestart,
        install_deps: installDeps,
        build_frontend: buildFrontend,
        force: forceOverwrite,
        stash_local: stashLocal,
      });

      if (res.logs && res.logs.length > 0) {
        setLogs(res.logs);
      }

      if (!res.success) {
        setTerminalStatus('升级失败');
        setTerminalFailed(true);
        onToast(`系统更新失败: ${res.error || '未知错误'}`, true);
        return;
      }

      setTerminalStatus('更新成功');
      onUpdateStatusChange(0);

      if (res.restarted) {
        onToast(res.message || '系统更新成功，正在平滑重启...');
        startPollOnlineAndReload(prevPid);
      } else {
        onToast(res.message || `已更新至版本 ${res.new_commit || ''}`);
        await onVersionRefresh();
        await handleCheckUpdates();
      }
    } catch (err) {
      const msg = err instanceof Error ? err.message : String(err);
      setTerminalStatus('请求异常');
      setTerminalFailed(true);
      setLogs((prev) => [...prev, `❌ 升级请求异常: ${msg}`]);
      onToast(`升级请求异常: ${msg}`, true);
    } finally {
      setUpdating(false);
    }
  };

  const handleClickUpdate = () => {
    if (forceOverwrite) {
      setForceConfirmOpen(true);
      return;
    }
    void runExecuteUpdate();
  };

  const handleConfirmRestartOnly = async () => {
    setRestartConfirmOpen(false);
    const prevPid =
      checkResult?.version_info?.pid ?? checkResult?.pid ?? versionInfo?.pid;
    try {
      const res = await api.systemRestart(1.5);
      if (res.success) {
        onToast(res.message);
        startPollOnlineAndReload(prevPid);
      } else {
        onToast(res.message || '下发重启指令失败', true);
      }
    } catch (err) {
      // Only fall back to polling on actual network transport failure (process exited rapidly);
      // surface HTTP 4xx/5xx API errors (thrown as Error / UnauthorizedError by apiClient).
      if (err instanceof TypeError) {
        startPollOnlineAndReload(prevPid);
        return;
      }
      onToast(err instanceof Error ? err.message : '下发重启指令失败', true);
    }
  };

  if (!open) return null;

  const info =
    checkResult?.version_info ?? (checkResult?.current_commit ? checkResult : versionInfo);
  const shortCommit = info?.current_commit || 'unknown';
  const branch = info?.branch || 'main';
  const hasUpdate = Boolean(checkResult?.success && checkResult?.has_update);
  const behind = checkResult?.commits_behind ?? 0;
  const changelog = checkResult?.changelog ?? [];
  const isGitReady = Boolean(info?.is_git);

  return (
    <>
      <div className="fixed inset-0 z-50 bg-black/75 backdrop-blur-sm flex items-center justify-center p-4">
        <div className="w-full max-w-2xl rounded-2xl border border-slate-700 bg-[#131b2b] shadow-2xl overflow-hidden flex flex-col max-h-[90vh]">
          {/* Header */}
          <div className="px-5 py-4 border-b border-slate-800 flex items-center justify-between bg-slate-900/70">
            <div className="flex items-center gap-3">
              <div className="h-9 w-9 rounded-xl bg-cyan-500/15 border border-cyan-500/40 flex items-center justify-center text-cyan-300">
                <CloudDownload className="h-5 w-5" />
              </div>
              <div>
                <div className="flex items-center gap-2">
                  <h3 className="text-sm font-bold text-slate-100">系统版本与一键更新控制台</h3>
                  <span className="rounded-full px-2 py-0.5 text-[10px] font-mono bg-cyan-500/15 text-cyan-300 border border-cyan-500/30">
                    v{info?.app_version ?? '2.0.0'} · {shortCommit}
                  </span>
                </div>
                <p className="text-[11px] text-slate-400 mt-0.5">
                  支持远端 Git 差异检查、Stash 保护拉取、依赖/前端自动构建与平滑重启
                </p>
              </div>
            </div>
            <button
              onClick={handleClose}
              disabled={updating || (restarting && !restartTimedOut)}
              className="rounded-lg p-1.5 text-slate-400 hover:bg-slate-800 hover:text-slate-200 disabled:opacity-40"
            >
              <X className="h-4 w-4" />
            </button>
          </div>

          {/* Body */}
          <div className="p-5 space-y-4 overflow-y-auto text-xs">
            {/* 1. Local Version Card */}
            <div className="rounded-xl border border-slate-800 bg-slate-900/60 p-4 space-y-2.5">
              <div className="flex flex-wrap items-center justify-between gap-2">
                <div className="flex items-center gap-2 text-slate-200 font-semibold">
                  <GitBranch className="h-4 w-4 text-cyan-400" />
                  <span>本地 Git 版本状态</span>
                  <span className="font-mono text-[11px] text-slate-400">({branch})</span>
                </div>
                <div className="flex items-center gap-2">
                  <span className="rounded bg-slate-800 px-2 py-0.5 text-[10px] font-mono text-slate-300">
                    重启模式: {info?.restart_mode ?? 'standalone'}
                  </span>
                  {info?.has_local_changes ? (
                    <span className="rounded-full px-2 py-0.5 text-[10px] font-semibold bg-amber-500/15 text-amber-300 border border-amber-500/40">
                      本地有 {info.tracked_changes?.length ?? 0} 处修改 (自动暂存保护)
                    </span>
                  ) : (
                    <span className="rounded-full px-2 py-0.5 text-[10px] font-semibold bg-emerald-500/15 text-emerald-300 border border-emerald-500/40">
                      工作区纯净
                    </span>
                  )}
                </div>
              </div>

              {!isGitReady ? (
                <div className="rounded-lg border border-amber-500/40 bg-amber-950/30 px-3 py-2 text-amber-300">
                  {info?.error || '当前目录不是 Git 仓库或未检测到 git 命令'}
                </div>
              ) : (
                <div className="grid grid-cols-1 sm:grid-cols-2 gap-2 text-[11px] font-mono">
                  <div className="rounded-lg bg-slate-950/60 border border-slate-800/80 px-3 py-2">
                    <div className="text-slate-500 font-sans">当前提交</div>
                    <div className="text-slate-200 mt-0.5 truncate" title={info?.commit_message}>
                      {shortCommit} · {info?.commit_message || '无提交说明'}
                    </div>
                  </div>
                  <div className="rounded-lg bg-slate-950/60 border border-slate-800/80 px-3 py-2">
                    <div className="text-slate-500 font-sans">提交时间 / 远端</div>
                    <div className="text-slate-300 mt-0.5 truncate" title={info?.remote_url}>
                      {info?.commit_date ? info.commit_date.slice(0, 19) : '--'}
                    </div>
                  </div>
                </div>
              )}
            </div>

            {/* 2. Remote Diff & Changelog */}
            <div
              className={`rounded-xl border p-3.5 space-y-3 ${
                checkResult && !checkResult.success
                  ? 'border-amber-500/40 bg-amber-950/30'
                  : hasUpdate
                  ? 'border-indigo-500/50 bg-indigo-950/40'
                  : 'border-emerald-500/40 bg-emerald-950/25'
              }`}
            >
              <div className="flex flex-wrap items-center justify-between gap-2">
                <div className="flex items-center gap-2.5">
                  {checking ? (
                    <RefreshCw className="h-4 w-4 text-cyan-400 animate-spin" />
                  ) : checkResult && !checkResult.success ? (
                    <AlertTriangle className="h-4 w-4 text-amber-400" />
                  ) : hasUpdate ? (
                    <CloudDownload className="h-4 w-4 text-amber-400" />
                  ) : (
                    <CheckCircle2 className="h-4 w-4 text-emerald-400" />
                  )}
                  <div>
                    <div className="font-semibold text-slate-100">
                      {checking
                        ? '正在连接远端 Git 仓库检查更新...'
                        : checkResult && !checkResult.success
                        ? '检查远端更新失败'
                        : hasUpdate
                        ? `发现新版本！远端领先 ${behind} 个提交`
                        : '当前已是最新版本'}
                    </div>
                    <div className="text-[11px] text-slate-400 font-mono">
                      {checking
                        ? `目标分支: origin/${branch}`
                        : checkResult && !checkResult.success
                        ? checkResult.error || '无法连接远端仓库，请检查网络或代理设置'
                        : hasUpdate
                        ? `远端最新提交: ${checkResult?.remote_commit || '--'} (origin/${branch})`
                        : `与远端 origin/${branch} 保持同步 (${shortCommit})`}
                    </div>
                  </div>
                </div>

                <button
                  type="button"
                  onClick={() => void handleCheckUpdates()}
                  disabled={checking || updating}
                  className="inline-flex items-center gap-1.5 rounded-lg border border-slate-700 bg-slate-800 hover:bg-slate-700 px-3 py-1.5 text-[11px] text-slate-200 disabled:opacity-50"
                >
                  <RefreshCw className={`h-3.5 w-3.5 ${checking ? 'animate-spin' : ''}`} />
                  重新检查
                </button>
              </div>

              {hasUpdate && changelog.length > 0 && (
                <div className="rounded-lg border border-slate-800 bg-slate-950/70 p-2.5 space-y-1.5 max-h-40 overflow-y-auto">
                  <div className="text-[10px] text-slate-400 font-mono mb-1">
                    更新日志 (共 {changelog.length} 条新提交)
                  </div>
                  {changelog.map((c) => (
                    <div
                      key={c.hash}
                      className="flex items-center justify-between gap-2 border-b border-slate-800/70 pb-1 last:border-0 last:pb-0 text-[11px]"
                    >
                      <div className="flex items-center gap-2 min-w-0">
                        <span className="shrink-0 rounded border border-purple-500/30 bg-purple-500/10 px-1.5 py-0.5 font-mono text-[10px] text-purple-300">
                          {c.hash}
                        </span>
                        <span className="text-slate-200 truncate" title={c.message}>
                          {c.message}
                        </span>
                      </div>
                      <span className="shrink-0 font-mono text-[10px] text-slate-400">
                        {c.author} · {c.date ? c.date.slice(0, 10) : ''}
                      </span>
                    </div>
                  ))}
                </div>
              )}
            </div>

            {/* 3. Upgrade Options */}
            <div className="rounded-xl border border-slate-800 bg-slate-900/60 p-4 space-y-2.5">
              <div className="font-semibold text-slate-300">升级选项与安全保护</div>
              <div className="grid grid-cols-1 sm:grid-cols-2 gap-2.5">
                <label className="flex items-center gap-2 text-slate-300 cursor-pointer">
                  <input
                    type="checkbox"
                    checked={installDeps}
                    onChange={(e) => setInstallDeps(e.target.checked)}
                    disabled={updating}
                    className="h-4 w-4 accent-cyan-500"
                  />
                  <span>自动同步 Python 依赖 (pyproject.toml)</span>
                </label>
                <label className="flex items-center gap-2 text-slate-300 cursor-pointer">
                  <input
                    type="checkbox"
                    checked={buildFrontend}
                    onChange={(e) => setBuildFrontend(e.target.checked)}
                    disabled={updating}
                    className="h-4 w-4 accent-cyan-500"
                  />
                  <span>自动构建前端界面 (npm run build)</span>
                </label>
                <label className="flex items-center gap-2 text-slate-300 cursor-pointer">
                  <input
                    type="checkbox"
                    checked={autoRestart}
                    onChange={(e) => setAutoRestart(e.target.checked)}
                    disabled={updating}
                    className="h-4 w-4 accent-cyan-500"
                  />
                  <span>更新后自动平滑重启服务</span>
                </label>
                <label className="flex items-center gap-2 text-slate-300 cursor-pointer">
                  <input
                    type="checkbox"
                    checked={stashLocal}
                    onChange={(e) => setStashLocal(e.target.checked)}
                    disabled={updating || forceOverwrite}
                    className="h-4 w-4 accent-cyan-500"
                  />
                  <span>自动暂存并还原本地修改 (git stash)</span>
                </label>
                <label className="flex items-center gap-2 text-rose-300 cursor-pointer sm:col-span-2">
                  <input
                    type="checkbox"
                    checked={forceOverwrite}
                    onChange={(e) => setForceOverwrite(e.target.checked)}
                    disabled={updating}
                    className="h-4 w-4 accent-rose-500"
                  />
                  <span>强制覆盖更新 (工作区改动将备份至 git stash，以远端代码为准)</span>
                </label>
              </div>
            </div>

            {/* 4. Terminal Execution Log */}
            {logs.length > 0 && (
              <div className="rounded-xl border border-slate-800 bg-black/90 p-3.5 space-y-2">
                <div className="flex items-center justify-between border-b border-slate-800 pb-1.5 text-[11px]">
                  <span className="font-mono text-emerald-400 flex items-center gap-1.5">
                    <Terminal className="h-3.5 w-3.5" />
                    升级执行控制台
                  </span>
                  <span
                    className={`font-mono ${
                      terminalFailed
                        ? 'text-rose-400'
                        : updating
                        ? 'text-amber-400 animate-pulse'
                        : 'text-emerald-400'
                    }`}
                  >
                    {terminalStatus}
                  </span>
                </div>
                <div className="h-36 overflow-y-auto font-mono text-[11px] space-y-0.5 pr-1">
                  {logs.map((line, idx) => {
                    let cls = 'text-slate-300';
                    if (line.includes('❌') || line.includes('失败')) cls = 'text-rose-400';
                    else if (line.includes('⚠️')) cls = 'text-amber-400';
                    else if (line.includes('🎉') || line.includes('完成') || line.includes('成功'))
                      cls = 'text-emerald-400 font-semibold';
                    return (
                      <div key={idx} className={cls}>
                        {line}
                      </div>
                    );
                  })}
                  <div ref={logsEndRef} />
                </div>
              </div>
            )}

            {/* 5. Restarting Banner */}
            {restarting && (
              <div className="rounded-xl border border-indigo-500/50 bg-indigo-950/60 p-4 text-center space-y-1.5">
                <div className="inline-flex h-9 w-9 items-center justify-center rounded-full bg-indigo-500/20 text-indigo-300">
                  {restartReady ? (
                    <CheckCircle2 className="h-5 w-5 text-emerald-400" />
                  ) : (
                    <RotateCw className="h-5 w-5 animate-spin" />
                  )}
                </div>
                <div className="font-bold text-sm text-slate-100">
                  {restartReady
                    ? '新服务进程已就绪，正在刷新控制台...'
                    : restartTimedOut
                    ? '服务重启等待超时，请检查日志或手动刷新页面'
                    : '正在平滑重启服务...'}
                </div>
                {!restartReady && !restartTimedOut && (
                  <p className="text-[11px] text-indigo-200/80 font-mono">
                    正在自动轮询 /api/health 就绪状态 ({restartSeconds}s)...
                  </p>
                )}
              </div>
            )}
          </div>

          {/* Footer */}
          <div className="px-5 py-3.5 border-t border-slate-800 bg-slate-900/60 flex flex-wrap items-center justify-between gap-2">
            <button
              type="button"
              onClick={() => setRestartConfirmOpen(true)}
              disabled={updating || restarting}
              className="inline-flex items-center gap-1.5 rounded-xl border border-slate-700 bg-slate-800 hover:bg-slate-700 px-3 py-2 text-xs text-slate-200 disabled:opacity-50"
            >
              <Power className="h-3.5 w-3.5 text-amber-400" />
              仅平滑重启服务
            </button>

            <div className="flex items-center gap-2">
              <button
                type="button"
                onClick={handleClose}
                disabled={updating || (restarting && !restartTimedOut)}
                className="rounded-xl bg-slate-800 hover:bg-slate-700 px-4 py-2 text-xs font-semibold text-slate-300 disabled:opacity-50"
              >
                关闭
              </button>
              <button
                type="button"
                onClick={handleClickUpdate}
                disabled={updating || restarting || !isGitReady}
                className={`inline-flex items-center gap-1.5 rounded-xl px-4 py-2 text-xs font-bold text-white transition disabled:opacity-50 ${
                  hasUpdate
                    ? 'bg-gradient-to-r from-emerald-600 to-teal-600 hover:from-emerald-500 hover:to-teal-500 shadow-lg shadow-emerald-600/25'
                    : 'bg-gradient-to-r from-cyan-600 to-blue-600 hover:from-cyan-500 hover:to-blue-500'
                }`}
              >
                <CloudDownload className={`h-4 w-4 ${updating ? 'animate-bounce' : ''}`} />
                {updating
                  ? '正在升级代码中...'
                  : hasUpdate
                  ? `立即一键更新 (${behind} 个新提交)`
                  : '重新拉取 / 同步构建'}
              </button>
            </div>
          </div>
        </div>
      </div>

      <ConfirmModal
        open={forceConfirmOpen}
        title="确认强制覆盖更新"
        description={
          '强制覆盖模式会先将当前工作区改动（含未追踪文件）安全备份到 git stash，然后将本地代码重置为远端最新提交并重建前端。\n\n确认继续执行吗？'
        }
        confirmLabel="确认强制更新"
        onConfirm={() => void runExecuteUpdate()}
        onCancel={() => setForceConfirmOpen(false)}
      />

      <ConfirmModal
        open={restartConfirmOpen}
        title="确认平滑重启后台服务"
        description={
          '重启前会先暂停自动策略触发，服务将短暂中断 2~5 秒并在就绪后自动刷新控制台页面。\n\n确认立即重启吗？'
        }
        confirmLabel="立即重启"
        danger={false}
        onConfirm={() => void handleConfirmRestartOnly()}
        onCancel={() => setRestartConfirmOpen(false)}
      />
    </>
  );
};
