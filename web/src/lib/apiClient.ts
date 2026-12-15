import type {
  DashboardSnapshot,
  FastReactionStatus,
  FillRecord,
  MarketEventView,
  OrderRecord,
  PositionRecord,
  ReflowStatus,
  SettingsResponse,
  StationView,
  StrategyConfig,
  SystemCheckUpdateResponse,
  SystemRestartResponse,
  SystemUpdateRequest,
  SystemUpdateResponse,
  SystemVersionInfo,
} from '../types/api';

const TOKEN_STORAGE_KEY = 'weabot_api_token';

export function getStoredToken(): string {
  const sessionToken = sessionStorage.getItem(TOKEN_STORAGE_KEY);
  if (sessionToken) {
    if (localStorage.getItem(TOKEN_STORAGE_KEY) !== null) {
      localStorage.removeItem(TOKEN_STORAGE_KEY);
    }
    return sessionToken;
  }
  const legacyToken = localStorage.getItem(TOKEN_STORAGE_KEY);
  if (legacyToken !== null) {
    localStorage.removeItem(TOKEN_STORAGE_KEY);
    const trimmed = legacyToken.trim();
    if (trimmed) {
      sessionStorage.setItem(TOKEN_STORAGE_KEY, trimmed);
      return trimmed;
    }
  }
  return '';
}

export function setStoredToken(token: string): void {
  const trimmed = token.trim();
  localStorage.removeItem(TOKEN_STORAGE_KEY);
  if (trimmed) {
    sessionStorage.setItem(TOKEN_STORAGE_KEY, trimmed);
  } else {
    sessionStorage.removeItem(TOKEN_STORAGE_KEY);
  }
}

export function clearStoredToken(): void {
  sessionStorage.removeItem(TOKEN_STORAGE_KEY);
  localStorage.removeItem(TOKEN_STORAGE_KEY);
}

export class UnauthorizedError extends Error {
  constructor(message = '未授权访问') {
    super(message);
    this.name = 'UnauthorizedError';
  }
}

async function request<T>(path: string, init: RequestInit = {}): Promise<T> {
  const token = getStoredToken();
  const headers = new Headers(init.headers ?? {});
  if (token) {
    headers.set('Authorization', `Bearer ${token}`);
  }
  if (init.body && !headers.has('Content-Type')) {
    headers.set('Content-Type', 'application/json');
  }

  const resp = await fetch(path, { ...init, headers });
  if (resp.status === 401) {
    throw new UnauthorizedError('访问令牌缺失或无效');
  }
  if (!resp.ok) {
    let detail = `HTTP ${resp.status}`;
    try {
      const errJson = await resp.json();
      if (errJson?.detail) {
        detail = typeof errJson.detail === 'string' ? errJson.detail : JSON.stringify(errJson.detail);
      }
    } catch {
      // ignore JSON parse failure
    }
    throw new Error(detail);
  }
  return resp.json() as Promise<T>;
}

export const api = {
  authStatus: () => request<{ auth_required: boolean }>('/api/auth/status'),
  verifyToken: (token: string) =>
    request<{ valid: boolean; auth_required: boolean }>('/api/auth/verify', {
      method: 'POST',
      body: JSON.stringify({ token }),
    }),
  issueWsTicket: () =>
    request<{ ticket: string; expires_at: number }>('/api/auth/ws-ticket', { method: 'POST' }),

  dashboard: (refresh = false) =>
    request<DashboardSnapshot>(refresh ? '/api/dashboard?refresh=true' : '/api/dashboard'),
  startBot: (clearEmergencyHalt = false) =>
    request<{ ok: boolean; message: string; bot_running: boolean; emergency_halted: boolean }>(
      '/api/bot/start',
      { method: 'POST', body: JSON.stringify({ clear_emergency_halt: clearEmergencyHalt }) },
    ),
  stopBot: () => request<{ ok: boolean; bot_running: boolean }>('/api/bot/stop', { method: 'POST' }),
  emergencyHalt: () =>
    request<{ ok: boolean; emergency_halted: boolean; cancelled_orders: number; remote_cancel_ok: boolean }>(
      '/api/bot/emergency-halt',
      { method: 'POST' },
    ),
  scanNow: () => request<{ ok: boolean; executed: number }>('/api/bot/scan-now', { method: 'POST' }),

  markets: () => request<{ events: MarketEventView[] }>('/api/markets'),
  stations: () => request<{ stations: StationView[] }>('/api/weather/stations'),
  refreshStation: (city: string) =>
    request<{ station: StationView }>(`/api/weather/stations/${encodeURIComponent(city)}/refresh`, {
      method: 'POST',
    }),

  toggleCity: (city: string, enabled: boolean) =>
    request<{ ok: boolean; city: string; enabled: boolean }>('/api/cities/toggle', {
      method: 'POST',
      body: JSON.stringify({ city, enabled }),
    }),
  bulkToggleCities: (cities: string[], enabled: boolean) =>
    request<{ ok: boolean; count: number; enabled: boolean }>('/api/cities/bulk-toggle', {
      method: 'POST',
      body: JSON.stringify({ cities, enabled }),
    }),
  updateCityConfig: (
    city: string,
    body: {
      enabled: boolean;
      daily_cap_usdc: string | null;
      peak_hour: number | null;
      trough_hour: number | null;
      foehn_sector_start_deg?: number | null;
      foehn_sector_end_deg?: number | null;
      is_coastal_override?: boolean | null;
    },
  ) =>
    request<{ ok: boolean }>(`/api/cities/${encodeURIComponent(city)}`, {
      method: 'PUT',
      body: JSON.stringify(body),
    }),

  strategies: () => request<{ strategies: StrategyConfig[] }>('/api/strategies'),
  createStrategy: (s: Partial<StrategyConfig>) =>
    request<{ strategy: StrategyConfig }>('/api/strategies', {
      method: 'POST',
      body: JSON.stringify(s),
    }),
  updateStrategy: (id: string, patch: Partial<StrategyConfig>) =>
    request<{ strategy: StrategyConfig }>(`/api/strategies/${encodeURIComponent(id)}`, {
      method: 'PUT',
      body: JSON.stringify(patch),
    }),
  deleteStrategy: (id: string) =>
    request<{ ok: boolean }>(`/api/strategies/${encodeURIComponent(id)}`, { method: 'DELETE' }),
  toggleStrategy: (id: string) =>
    request<{ strategy: StrategyConfig }>(`/api/strategies/${encodeURIComponent(id)}/toggle`, {
      method: 'POST',
    }),
  cloneStrategy: (id: string) =>
    request<{ strategy: StrategyConfig }>(`/api/strategies/${encodeURIComponent(id)}/clone`, {
      method: 'POST',
    }),

  fastReactionStatus: () => request<FastReactionStatus>('/api/fast-reaction/status'),
  toggleFastReaction: (enabled: boolean) =>
    request<{ ok: boolean; enabled: boolean; status: FastReactionStatus }>('/api/fast-reaction/toggle', {
      method: 'POST',
      body: JSON.stringify({ enabled }),
    }),

  reflowStatus: () => request<ReflowStatus>('/api/reflow/status'),
  runReflowNow: () =>
    request<{ ok: boolean; executed: number; accepted: number; summary: string; status: ReflowStatus }>(
      '/api/reflow/run',
      { method: 'POST' },
    ),

  manualBuy: (body: { event_id: string; market_id: string; outcome: 'YES' | 'NO'; amount_usdc: string }) =>
    request<{ ok: boolean; order_id: string; state: string; message: string }>('/api/trades/manual-buy', {
      method: 'POST',
      body: JSON.stringify(body),
    }),

  orders: (limit = 150) => request<{ orders: OrderRecord[] }>(`/api/orders?limit=${limit}`),
  cancelOrder: (orderId: string) =>
    request<{ ok: boolean }>(`/api/orders/${encodeURIComponent(orderId)}/cancel`, { method: 'POST' }),
  cancelAllOrders: () =>
    request<{ ok: boolean; cancelled: number }>('/api/orders/cancel-all', { method: 'POST' }),

  positions: () =>
    request<{ positions: PositionRecord[]; fills: FillRecord[] }>('/api/positions'),
  closePosition: (positionId: string) =>
    request<{ ok: boolean; order_id: string; message: string }>(
      `/api/positions/${encodeURIComponent(positionId)}/close`,
      { method: 'POST' },
    ),

  settings: () => request<SettingsResponse>('/api/settings'),
  updateSettings: (patch: Record<string, unknown>) =>
    request<SettingsResponse>('/api/settings', {
      method: 'PUT',
      body: JSON.stringify(patch),
    }),
  proxyTest: (target: 'gamma' | 'clob' | 'noaa' | 'open_meteo') =>
    request<{ ok: boolean; status_code?: number; latency_ms?: number; error?: string; target: string }>(
      '/api/system/proxy-test',
      { method: 'POST', body: JSON.stringify({ target }) },
    ),
  aiTest: (body: { base_url?: string; api_key?: string; model?: string; timeout_seconds?: number }) =>
    request<{ ok: boolean; status_code?: number; latency_ms?: number; model?: string; preview?: string; error?: string }>(
      '/api/ai/test',
      { method: 'POST', body: JSON.stringify(body) },
    ),
  systemVersion: () => request<SystemVersionInfo>('/api/system/version'),
  systemCheckUpdate: () =>
    request<SystemCheckUpdateResponse>('/api/system/check-update', { method: 'POST' }),
  systemUpdate: (body: SystemUpdateRequest) =>
    request<SystemUpdateResponse>('/api/system/update', {
      method: 'POST',
      body: JSON.stringify(body),
    }),
  systemRestart: (delay = 1.5) =>
    request<SystemRestartResponse>('/api/system/restart', {
      method: 'POST',
      body: JSON.stringify({ delay }),
    }),
  downloadLogs: async () => {
    const token = getStoredToken();
    const headers = new Headers();
    if (token) headers.set('Authorization', `Bearer ${token}`);
    const resp = await fetch('/api/logs/export', { headers });
    if (resp.status === 401) {
      throw new UnauthorizedError('访问令牌缺失或无效');
    }
    if (!resp.ok) throw new Error(`下载日志失败: HTTP ${resp.status}`);
    const blob = await resp.blob();
    const url = URL.createObjectURL(blob);
    const a = document.createElement('a');
    a.href = url;
    a.download = `weabot_logs_${new Date().toISOString().slice(0, 19).replace(/[:T]/g, '-')}.log`;
    document.body.appendChild(a);
    a.click();
    a.remove();
    URL.revokeObjectURL(url);
  },
};
