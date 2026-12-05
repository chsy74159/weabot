"""Constant-time Bearer token auth and single-use short-lived WebSocket tickets."""

from __future__ import annotations

import hmac
import math
import secrets
import threading
import time
from collections import deque

from fastapi import HTTPException, Request, status

from ..config import EnvSettings


class IpAuthRateLimiter:
    """Thread-safe sliding-window per-IP rate limiter for authentication endpoints."""

    def __init__(self, *, max_attempts: int = 15, window_seconds: float = 60.0):
        self._max_attempts = max_attempts
        self._window_seconds = window_seconds
        self._lock = threading.Lock()
        self._hits: dict[str, deque[float]] = {}

    def check_and_record(self, client_ip: str, *, now_ts: float | None = None) -> tuple[bool, int]:
        now = now_ts if now_ts is not None else time.monotonic()
        cutoff = now - self._window_seconds
        key = client_ip or "unknown"
        with self._lock:
            if len(self._hits) > 512:
                stale_keys = [
                    k for k, dq in self._hits.items() if not dq or dq[-1] < cutoff
                ]
                for k in stale_keys:
                    self._hits.pop(k, None)
            dq = self._hits.setdefault(key, deque())
            while dq and dq[0] < cutoff:
                dq.popleft()
            if len(dq) >= self._max_attempts:
                retry_after = max(1, math.ceil(self._window_seconds - (now - dq[0])))
                return False, retry_after
            dq.append(now)
            return True, 0


def extract_client_ip(request: Request) -> str:
    """Extract client IP; trust X-Real-IP only when peer is a local reverse proxy (Caddy)."""
    peer = request.client.host if request.client else ""
    if peer in ("127.0.0.1", "::1", "localhost"):
        x_real_ip = (request.headers.get("X-Real-IP") or "").strip()
        if x_real_ip:
            return x_real_ip
    return peer or "unknown"


class WsTicketManager:
    """Issues short-lived single-use tickets so API_AUTH_TOKEN never appears in WS URLs."""

    def __init__(self, ttl_seconds: float = 30.0):
        self._ttl = ttl_seconds
        self._lock = threading.Lock()
        self._tickets: dict[str, float] = {}

    def issue(self) -> tuple[str, float]:
        ticket = secrets.token_urlsafe(32)
        exp = time.time() + self._ttl
        with self._lock:
            self._prune_locked()
            self._tickets[ticket] = exp
        return ticket, exp

    def consume(self, ticket: str | None) -> bool:
        if not ticket:
            return False
        now = time.time()
        with self._lock:
            self._prune_locked()
            exp = self._tickets.pop(ticket, None)
        return exp is not None and now <= exp

    def _prune_locked(self) -> None:
        now = time.time()
        expired = [k for k, v in self._tickets.items() if v < now]
        for k in expired:
            self._tickets.pop(k, None)


def extract_bearer_token(request: Request) -> str:
    auth = request.headers.get("Authorization") or ""
    if auth.lower().startswith("bearer "):
        return auth[7:].strip()
    x_token = request.headers.get("X-API-Token") or ""
    return x_token.strip()


def verify_token_value(candidate: str, env: EnvSettings) -> bool:
    expected = env.api_auth_token.get_secret_value().strip()
    if not expected:
        return True
    if not candidate:
        return False
    return hmac.compare_digest(candidate, expected)


def enforce_http_auth(request: Request, env: EnvSettings) -> None:
    if not env.auth_enabled:
        return
    token = extract_bearer_token(request)
    if not verify_token_value(token, env):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid or missing Bearer API token",
            headers={"WWW-Authenticate": "Bearer"},
        )
