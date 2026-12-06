import React, { useEffect, useState } from 'react';
import { Repeat, X } from 'lucide-react';
import type { ReflowTriggerMode, RuntimeSettingsData } from '../types/api';

interface ReflowSettingsModalProps {
  open: boolean;
  runtime: RuntimeSettingsData | null;
  saving?: boolean;
  onSave: (patch: Record<string, unknown>) => Promise<boolean>;
  onClose: () => void;
}

export const ReflowSettingsModal: React.FC<ReflowSettingsModalProps> = ({
  open,
  runtime,
  saving = false,
  onSave,
  onClose,
}) => {
  const [enabled, setEnabled] = useState(false);
  const [targetPrice, setTargetPrice] = useState('0.999');
  const [triggerMode, setTriggerMode] = useState<ReflowTriggerMode>('both');
  const [intervalHours, setIntervalHours] = useState(1.0);
  const [lowBalanceThreshold, setLowBalanceThreshold] = useState('10.0');
  const [cooldownSeconds, setCooldownSeconds] = useState(1800);
  const [orderType, setOrderType] = useState<'IOC' | 'FOK'>('IOC');

  useEffect(() => {
    if (!runtime || !open) return;
    setEnabled(runtime.reflow_enabled);
    setTargetPrice(runtime.reflow_target_price || runtime.reflow_min_bid || '0.999');
    setTriggerMode(runtime.reflow_trigger_mode || 'both');
    setIntervalHours(runtime.reflow_interval_hours ?? 1.0);
    setLowBalanceThreshold(runtime.reflow_low_balance_threshold || '10.0');
    setCooldownSeconds(runtime.reflow_cooldown_seconds ?? 1800);
    setOrderType(runtime.reflow_order_type || 'IOC');
  }, [runtime, open]);

  if (!open) return null;

  const handleSubmit = async (e: React.FormEvent) => {
    e.preventDefault();
    const ok = await onSave({
      reflow_enabled: enabled,
      reflow_target_price: targetPrice,
      reflow_min_bid: targetPrice,
      reflow_trigger_mode: triggerMode,
      reflow_interval_hours: Number(intervalHours),
      reflow_low_balance_threshold: lowBalanceThreshold,
      reflow_cooldown_seconds: Number(cooldownSeconds),
      reflow_order_type: orderType,
    });
    if (ok) {
      onClose();
    }
  };

  return (
    <div className="fixed inset-0 z-50 bg-black/75 backdrop-blur-sm flex items-center justify-center p-4">
      <div className="w-full max-w-lg rounded-2xl border border-slate-700 bg-[#131b2b] p-5 shadow-2xl">
        <div className="flex items-center justify-between mb-4">
          <div className="flex items-center gap-2">
            <Repeat className="h-5 w-5 text-amber-400" />
            <h3 className="text-base font-semibold text-slate-100">资金回流自动变现设置</h3>
          </div>
          <button onClick={onClose} className="text-slate-400 hover:text-slate-200 p-1">
            <X className="h-4 w-4" />
          </button>
        </div>

        <p className="text-xs text-slate-400 mb-4">
          当活跃胜券持仓买一价达到设定阈值（默认 0.999）时，自动以 IOC/FOK 市价提前平仓回收 USDC（自动跳过已可赎回仓位，内置防死锁冷却）。
        </p>

        <form onSubmit={handleSubmit} className="space-y-3.5 text-xs">
          <label className="flex items-center justify-between rounded-lg border border-slate-800 bg-slate-950/60 px-3 py-2.5 cursor-pointer">
            <span className="font-medium text-slate-200">开启自动资金回流</span>
            <input
              type="checkbox"
              checked={enabled}
              onChange={(e) => setEnabled(e.target.checked)}
              className="h-4 w-4 accent-emerald-500"
            />
          </label>

          <div className="grid grid-cols-2 gap-3">
            <div>
              <label className="block text-slate-400 mb-1">目标回流买一价 (默认 0.999)</label>
              <input
                type="number"
                step="0.001"
                min="0.50"
                max="1.00"
                value={targetPrice}
                onChange={(e) => setTargetPrice(e.target.value)}
                className="w-full rounded-lg border border-slate-700 bg-slate-950 px-3 py-1.5 font-mono text-slate-100"
              />
            </div>

            <div>
              <label className="block text-slate-400 mb-1">触发模式</label>
              <select
                value={triggerMode}
                onChange={(e) => setTriggerMode(e.target.value as ReflowTriggerMode)}
                className="w-full rounded-lg border border-slate-700 bg-slate-950 px-3 py-1.5 text-slate-100"
              >
                <option value="both">双重触发 (定时 + 低余额)</option>
                <option value="interval">仅定时周期触发</option>
                <option value="low_balance">仅低余额触发</option>
              </select>
            </div>

            <div>
              <label className="block text-slate-400 mb-1">定时巡检周期 (小时)</label>
              <input
                type="number"
                step="0.1"
                min="0.1"
                max="24"
                value={intervalHours}
                onChange={(e) => setIntervalHours(Number(e.target.value))}
                className="w-full rounded-lg border border-slate-700 bg-slate-950 px-3 py-1.5 font-mono text-slate-100"
              />
            </div>

            <div>
              <label className="block text-slate-400 mb-1">低余额触发线 (USDC)</label>
              <input
                type="number"
                step="1"
                min="0"
                value={lowBalanceThreshold}
                onChange={(e) => setLowBalanceThreshold(e.target.value)}
                className="w-full rounded-lg border border-slate-700 bg-slate-950 px-3 py-1.5 font-mono text-slate-100"
              />
            </div>

            <div>
              <label className="block text-slate-400 mb-1">防死锁冷却时间 (秒)</label>
              <input
                type="number"
                step="60"
                min="60"
                value={cooldownSeconds}
                onChange={(e) => setCooldownSeconds(Number(e.target.value))}
                className="w-full rounded-lg border border-slate-700 bg-slate-950 px-3 py-1.5 font-mono text-slate-100"
              />
            </div>

            <div>
              <label className="block text-slate-400 mb-1">平仓订单类型</label>
              <select
                value={orderType}
                onChange={(e) => setOrderType(e.target.value as 'IOC' | 'FOK')}
                className="w-full rounded-lg border border-slate-700 bg-slate-950 px-3 py-1.5 text-slate-100"
              >
                <option value="IOC">IOC (即时部分成交)</option>
                <option value="FOK">FOK (全部成交或取消)</option>
              </select>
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
              className="rounded-lg bg-emerald-600 hover:bg-emerald-500 px-4 py-1.5 font-semibold text-white disabled:opacity-50"
            >
              {saving ? '保存中...' : '保存回流设置'}
            </button>
          </div>
        </form>
      </div>
    </div>
  );
};
