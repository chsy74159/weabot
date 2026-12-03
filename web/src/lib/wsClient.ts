import type { DashboardSnapshot } from '../types/api';
import { api } from './apiClient';

export type WsConnectionStatus = 'CONNECTED' | 'CONNECTING' | 'DISCONNECTED';

export class WeabotWsClient {
  private ws: WebSocket | null = null;
  private heartbeatTimer: number | null = null;
  private reconnectTimer: number | null = null;
  private closedByUser = false;
  private backoffMs = 1500;

  private readonly onSnapshot: (snap: DashboardSnapshot) => void;
  private readonly onStatus: (status: WsConnectionStatus) => void;
  private readonly onUnauthorized: () => void;

  constructor(opts: {
    onSnapshot: (snap: DashboardSnapshot) => void;
    onStatus: (status: WsConnectionStatus) => void;
    onUnauthorized: () => void;
  }) {
    this.onSnapshot = opts.onSnapshot;
    this.onStatus = opts.onStatus;
    this.onUnauthorized = opts.onUnauthorized;
  }

  start(): void {
    this.closedByUser = false;
    void this.connect();
  }

  stop(): void {
    this.closedByUser = true;
    this.cleanupSocket();
    this.onStatus('DISCONNECTED');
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
    } catch {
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
          this.onSnapshot(msg.data as DashboardSnapshot);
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
