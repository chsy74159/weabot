import type { DashboardSnapshot } from '../types/api';
import { api, UnauthorizedError } from './apiClient';

export type WsConnectionStatus = 'CONNECTED' | 'CONNECTING' | 'DISCONNECTED';

export class WeabotWsClient {
  private ws: WebSocket | null = null;
  private heartbeatTimer: number | null = null;
  private reconnectTimer: number | null = null;
  private fallbackPollTimer: number | null = null;
  private closedByUser = false;
  private backoffMs = 1500;
  private lastSnapshotAtMs = 0;

  private readonly onSnapshot: (snap: DashboardSnapshot, serverOffsetSec: number) => void;
  private readonly onStatus: (status: WsConnectionStatus) => void;
  private readonly onUnauthorized: () => void;

  private readonly handleVisibility = () => {
    if (!this.closedByUser && document.visibilityState === 'visible') {
      void this.pullHttpSnapshot();
    }
  };

  private readonly handleFocus = () => {
    if (!this.closedByUser) {
      void this.pullHttpSnapshot();
    }
  };

  constructor(opts: {
    onSnapshot: (snap: DashboardSnapshot, serverOffsetSec: number) => void;
    onStatus: (status: WsConnectionStatus) => void;
    onUnauthorized: () => void;
  }) {
    this.onSnapshot = opts.onSnapshot;
    this.onStatus = opts.onStatus;
    this.onUnauthorized = opts.onUnauthorized;
  }

  start(): void {
    this.closedByUser = false;
    window.addEventListener('focus', this.handleFocus);
    document.addEventListener('visibilitychange', this.handleVisibility);
    // 5s HTTP fallback polling whenever WS is dead or snapshot > 6s stale
    if (this.fallbackPollTimer === null) {
      this.fallbackPollTimer = window.setInterval(() => {
        const stale = Date.now() - this.lastSnapshotAtMs > 6000;
        if (!this.closedByUser && (this.ws?.readyState !== WebSocket.OPEN || stale)) {
          void this.pullHttpSnapshot();
        }
      }, 5000);
    }
    void this.connect();
  }

  stop(): void {
    this.closedByUser = true;
    window.removeEventListener('focus', this.handleFocus);
    document.removeEventListener('visibilitychange', this.handleVisibility);
    if (this.fallbackPollTimer !== null) {
      window.clearInterval(this.fallbackPollTimer);
      this.fallbackPollTimer = null;
    }
    this.cleanupSocket();
    this.onStatus('DISCONNECTED');
  }

  async pullHttpSnapshot(): Promise<void> {
    try {
      const snap = await api.dashboard();
      this.deliverSnapshot(snap);
    } catch (err) {
      if (err instanceof UnauthorizedError) {
        this.onUnauthorized();
      }
    }
  }

  private deliverSnapshot(snap: DashboardSnapshot): void {
    this.lastSnapshotAtMs = Date.now();
    const offset = snap.ts - Date.now() / 1000;
    this.onSnapshot(snap, offset);
  }

  private cleanupSocket(): void {
    if (this.heartbeatTimer !== null) {
      window.clearInterval(this.heartbeatTimer);
      this.heartbeatTimer = null;
    }
    if (this.reconnectTimer !== null) {
      window.clearTimeout(this.reconnectTimer);
      this.reconnectTimer = null;
    }
    if (this.ws !== null) {
      this.ws.onopen = null;
      this.ws.onmessage = null;
      this.ws.onerror = null;
      this.ws.onclose = null;
      if (this.ws.readyState === WebSocket.OPEN || this.ws.readyState === WebSocket.CONNECTING) {
        this.ws.close();
      }
      this.ws = null;
    }
  }

  private async connect(): Promise<void> {
    if (this.closedByUser) return;
    this.cleanupSocket();
    this.onStatus('CONNECTING');

    let query = '';
    try {
      const auth = await api.authStatus();
      if (auth.auth_required) {
        const { ticket } = await api.issueWsTicket();
        query = `?ticket=${encodeURIComponent(ticket)}`;
      }
    } catch (err) {
      if (err instanceof UnauthorizedError) {
        this.onUnauthorized();
        return;
      }
      this.onStatus('DISCONNECTED');
      this.scheduleReconnect();
      return;
    }

    if (this.closedByUser) return;
    const proto = window.location.protocol === 'https:' ? 'wss:' : 'ws:';
    const url = `${proto}//${window.location.host}/ws${query}`;
    const socket = new WebSocket(url);
    this.ws = socket;

    socket.onopen = () => {
      this.backoffMs = 1500;
      this.onStatus('CONNECTED');
      this.heartbeatTimer = window.setInterval(() => {
        if (socket.readyState === WebSocket.OPEN) {
          socket.send('ping');
        }
      }, 15000);
    };

    socket.onmessage = (ev) => {
      if (ev.data === 'pong') return;
      try {
        const msg = JSON.parse(ev.data as string);
        if (msg?.type === 'snapshot' && msg.data) {
          this.deliverSnapshot(msg.data as DashboardSnapshot);
        }
      } catch {
        // ignore malformed frames
      }
    };

    socket.onclose = (ev) => {
      if (this.heartbeatTimer !== null) {
        window.clearInterval(this.heartbeatTimer);
        this.heartbeatTimer = null;
      }
      this.onStatus('DISCONNECTED');
      if (ev.code === 1008) {
        this.onUnauthorized();
        return;
      }
      if (!this.closedByUser) {
        this.scheduleReconnect();
      }
    };

    socket.onerror = () => {
      // handled cleanly by onclose
    };
  }

  private scheduleReconnect(): void {
    if (this.closedByUser || this.reconnectTimer !== null) return;
    const delay = this.backoffMs;
    this.backoffMs = Math.min(this.backoffMs * 1.5, 15000);
    this.reconnectTimer = window.setTimeout(() => {
      this.reconnectTimer = null;
      void this.connect();
    }, delay);
  }
}
