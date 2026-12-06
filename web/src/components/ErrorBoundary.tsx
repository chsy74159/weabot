import React from 'react';
import { AlertTriangle, RefreshCw, RotateCcw } from 'lucide-react';

interface ErrorBoundaryProps {
  children: React.ReactNode;
  fallbackTitle?: string;
  fullScreen?: boolean;
  onReset?: () => void;
}

interface ErrorBoundaryState {
  hasError: boolean;
  error: Error | null;
}

/** Dark-themed React error boundary with reset and reload recovery actions. */
export class ErrorBoundary extends React.Component<ErrorBoundaryProps, ErrorBoundaryState> {
  constructor(props: ErrorBoundaryProps) {
    super(props);
    this.state = { hasError: false, error: null };
  }

  static getDerivedStateFromError(error: Error): ErrorBoundaryState {
    return { hasError: true, error };
  }

  componentDidCatch(error: Error, info: React.ErrorInfo): void {
    console.error('[ErrorBoundary] Uncaught render error:', error, info.componentStack);
  }

  private handleReset = (): void => {
    this.setState({ hasError: false, error: null });
    this.props.onReset?.();
  };

  private handleReload = (): void => {
    window.location.reload();
  };

  render(): React.ReactNode {
    if (!this.state.hasError) {
      return this.props.children;
    }

    const { fallbackTitle = '页面渲染发生异常', fullScreen = false } = this.props;
    const message = this.state.error?.message?.trim() || '未知前端渲染错误';

    const card = (
      <div className="w-full max-w-lg rounded-2xl border border-rose-500/40 bg-[#131b2b] p-6 shadow-2xl text-slate-100">
        <div className="flex items-start gap-3 mb-4">
          <div className="h-10 w-10 shrink-0 rounded-xl bg-rose-500/15 border border-rose-500/35 flex items-center justify-center text-rose-400">
            <AlertTriangle className="h-5 w-5" />
          </div>
          <div className="min-w-0">
            <h2 className="text-base font-bold text-slate-100">{fallbackTitle}</h2>
            <p className="text-xs text-slate-400 mt-0.5">
              组件渲染过程中捕获到异常，顶部控制与熔断栏仍可正常操作
            </p>
          </div>
        </div>

        <div className="rounded-lg border border-rose-500/30 bg-slate-950/80 px-3.5 py-2.5 font-mono text-xs text-rose-200 break-words mb-5">
          {message}
        </div>

        <div className="flex flex-wrap items-center justify-end gap-2.5">
          <button
            type="button"
            onClick={this.handleReset}
            className="inline-flex items-center gap-1.5 rounded-lg border border-slate-700 bg-slate-800 hover:bg-slate-700 px-3.5 py-2 text-xs font-medium text-slate-200 transition"
          >
            <RotateCcw className="h-3.5 w-3.5" />
            重置当前视图
          </button>
          <button
            type="button"
            onClick={this.handleReload}
            className="inline-flex items-center gap-1.5 rounded-lg bg-cyan-600 hover:bg-cyan-500 px-3.5 py-2 text-xs font-semibold text-white transition"
          >
            <RefreshCw className="h-3.5 w-3.5" />
            刷新控制台页面
          </button>
        </div>
      </div>
    );

    if (fullScreen) {
      return (
        <div className="min-h-screen bg-[#0b0f19] flex items-center justify-center p-4">
          {card}
        </div>
      );
    }

    return <div className="py-8 flex items-center justify-center">{card}</div>;
  }
}
