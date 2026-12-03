import type {
  DashboardSnapshot,
  MarketEventView,
  OrderRecord,
  PositionRecord,
  FillRecord,
  SettingsResponse,
  StationView,
  StrategyConfig,
} from '../types/api';

const TOKEN_STORAGE_KEY = 'weabot_api_token';

export function getStoredToken(): string {
  return localStorage.getItem(TOKEN_STORAGE_KEY) ?? '';
}

export function setStoredToken(token: string): void {
  if (token.trim()) {
    localStorage.setItem(TOKEN_STORAGE_KEY, token.trim());
  } else {
    localStorage.removeItem(TOKEN_STORAGE_KEY);
  }
}

export class UnauthorizedError extends Error {
  constructor(message = 'Unauthorized') {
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
    throw new UnauthorizedError('Bearer token missing or invalid');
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
  issueWsTicket: () => request<{ ticket: string; expires_at: number }>('/api/auth/ws-ticket', { method: 'POST' }),

  dashboard: () => request<DashboardSnapshot>('/api/dashboard'),
  startBot: (clearEmergencyHalt = false) =>
    request<{ ok: boolean; message: string; bot_running: boolean; emergency_halted: boolean }>(
      '/api/bot/start',
      { method: 'POST', body: JSON.stringify({ clear_emergency_halt: clearEmergencyHalt }) },
    ),
  stopBot: () => request<{ ok: boolean; bot_running: boolean }>('/api/bot/stop', { method: 'POST' }),
  emergencyHalt: () =>
    request<{ ok: boolean; emergency_halted: boolean; cancelled_orders: number }>(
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

  strategies: () => request<{ strategies: StrategyConfig[] }>('/api/strategies'),
  createStrategy: (s: StrategyConfig) =>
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

  orders: () => request<{ orders: OrderRecord[] }>('/api/orders'),
  cancelOrder: (orderId: string) =>
    request<{ ok: boolean }>(`/api/orders/${encodeURIComponent(orderId)}/cancel`, { method: 'POST' }),
  cancelAllOrders: () => request<{ ok: boolean; cancelled: number }>('/api/orders/cancel-all', { method: 'POST' }),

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
    request<{ ok: boolean; status_code?: number; error?: string; target: string }>(
      '/api/system/proxy-test',
      { method: 'POST', body: JSON.stringify({ target }) },
    ),
};
