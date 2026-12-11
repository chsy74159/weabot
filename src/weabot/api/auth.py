"""Constant-time Bearer token auth and single-use short-lived WebSocket tickets."""

from __future__ import annotations

import hmac
import ipaddress
import math
import secrets
import threading
import time
from collections import deque
from collections.abc import Sequence

from fastapi import HTTPException, Request, status

from ..config import EnvSettings


class IpAuthRateLimiter:
    """Thread-safe sliding-window per-IP rate limiter for authentication endpoints."""

    MAX_KEYS = 10_000

    def __init__(
        self,
        *,
        max_attempts: int = 15,
        window_seconds: float = 60.0,
        max_keys: int = MAX_KEYS,
    ):
        self._max_attempts = max_attempts
        self._window_seconds = window_seconds
        self._max_keys = max(1, int(max_keys))
        self._lock = threading.Lock()
        self._hits: dict[str, deque[float]] = {}

    def _prune_stale_locked(self, cutoff: float) -> None:
        if len(self._hits) > 512:
            stale_keys = [
                k for k, dq in self._hits.items() if not dq or dq[-1] < cutoff
            ]
            for k in stale_keys:
                self._hits.pop(k, None)

    def _enforce_cap_locked(self) -> None:
        while len(self._hits) > self._max_keys:
            oldest_key = next(iter(self._hits))
            self._hits.pop(oldest_key, None)

    def _is_blocked_locked(self, key: str, now: float) -> tuple[bool, int]:
        cutoff = now - self._window_seconds
        dq = self._hits.get(key)
        if dq is None:
            return False, 0
        while dq and dq[0] < cutoff:
            dq.popleft()
        if not dq:
            self._hits.pop(key, None)
            return False, 0
        if len(dq) >= self._max_attempts:
            retry_after = max(1, math.ceil(self._window_seconds - (now - dq[0])))
            return True, retry_after
        return False, 0

    def _record_failure_locked(self, key: str, now: float) -> tuple[bool, int]:
        cutoff = now - self._window_seconds
        self._prune_stale_locked(cutoff)
        dq = self._hits.pop(key, None)
        if dq is None:
            dq = deque()
        else:
            while dq and dq[0] < cutoff:
                dq.popleft()
        dq.append(now)
        self._hits[key] = dq
        self._enforce_cap_locked()
        if len(dq) >= self._max_attempts:
            retry_after = max(1, math.ceil(self._window_seconds - (now - dq[0])))
            return True, retry_after
        return False, 0

    def is_blocked(self, client_ip: str, *, now_ts: float | None = None) -> tuple[bool, int]:
        now = now_ts if now_ts is not None else time.monotonic()
        key = client_ip or "unknown"
        with self._lock:
            return self._is_blocked_locked(key, now)

    def record_failure(self, client_ip: str, *, now_ts: float | None = None) -> tuple[bool, int]:
        now = now_ts if now_ts is not None else time.monotonic()
        key = client_ip or "unknown"
        with self._lock:
            return self._record_failure_locked(key, now)

    def record_success(self, client_ip: str) -> None:
        key = client_ip or "unknown"
        with self._lock:
            self._hits.pop(key, None)

    def check_and_record(self, client_ip: str, *, now_ts: float | None = None) -> tuple[bool, int]:
        now = now_ts if now_ts is not None else time.monotonic()
        key = client_ip or "unknown"
        with self._lock:
            blocked, retry_after = self._is_blocked_locked(key, now)
            if blocked:
                return False, retry_after
            self._record_failure_locked(key, now)
            return True, 0


def _is_trusted_proxy_ip(
    peer_ip: ipaddress.IPv4Address | ipaddress.IPv6Address,
    trusted_proxy_cidrs: Sequence[str],
) -> bool:
    for raw_cidr in trusted_proxy_cidrs:
        cidr = raw_cidr.strip()
        if not cidr:
            continue
        try:
            net = ipaddress.ip_network(cidr, strict=False)
        except ValueError:
            continue
        if peer_ip in net:
            return True
        if isinstance(peer_ip, ipaddress.IPv6Address) and peer_ip.ipv4_mapped is not None:
            if peer_ip.ipv4_mapped in net:
                return True
    return False


def extract_client_ip(
    request: Request,
    trusted_proxy_cidrs: Sequence[str] | None = None,
) -> str:
    """Extract client IP; trust X-Real-IP only when peer matches a configured trusted proxy CIDR."""
    peer = (request.client.host if request.client else "").strip()
    peer_norm = "127.0.0.1" if peer.lower() == "localhost" else peer
    cidrs = trusted_proxy_cidrs if trusted_proxy_cidrs is not None else ("127.0.0.1/32", "::1/128")

    try:
        peer_ip = ipaddress.ip_address(peer_norm)
    except ValueError:
        return peer or "unknown"

    if _is_trusted_proxy_ip(peer_ip, cidrs):
        x_real_ip = (request.headers.get("X-Real-IP") or "").strip()
        if x_real_ip:
            try:
                parsed_real = ipaddress.ip_address(x_real_ip)
                return str(parsed_real)
            except ValueError:
                pass
    return peer or "unknown"


class WsTicketManager:
    """Issues short-lived single-use tickets so API_AUTH_TOKEN never appears in WS URLs."""

    MAX_ACTIVE_TICKETS = 256

    def __init__(self, ttl_seconds: float = 30.0, max_tickets: int = MAX_ACTIVE_TICKETS):
        self._ttl = ttl_seconds
        self._max_tickets = max(1, int(max_tickets))
        self._lock = threading.Lock()
        self._tickets: dict[str, float] = {}

    def issue(self) -> tuple[str, float]:
        ticket = secrets.token_urlsafe(32)
        now_mono = time.monotonic()
        mono_exp = now_mono + self._ttl
        wall_exp = time.time() + self._ttl
        with self._lock:
            self._prune_locked(now_mono)
            while len(self._tickets) >= self._max_tickets:
                oldest_ticket = next(iter(self._tickets))
                self._tickets.pop(oldest_ticket, None)
            self._tickets[ticket] = mono_exp
        return ticket, wall_exp

    def consume(self, ticket: str | None) -> bool:
        if not ticket:
            return False
        now_mono = time.monotonic()
        with self._lock:
            self._prune_locked(now_mono)
            exp = self._tickets.pop(ticket, None)
        return exp is not None and now_mono <= exp

    def _prune_locked(self, now_mono: float | None = None) -> None:
        now = time.monotonic() if now_mono is None else now_mono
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
    return hmac.compare_digest(candidate.encode("utf-8"), expected.encode("utf-8"))


def enforce_http_auth(
    request: Request,
    env: EnvSettings,
    rate_limiter: IpAuthRateLimiter | None = None,
    trusted_proxy_cidrs: Sequence[str] | None = None,
) -> None:
    if not env.auth_enabled:
        return
    client_ip: str | None = None
    if rate_limiter is not None:
        cidrs = (
            trusted_proxy_cidrs
            if trusted_proxy_cidrs is not None
            else env.trusted_proxy_cidrs_list
        )
        client_ip = extract_client_ip(request, trusted_proxy_cidrs=cidrs)
        blocked, retry_after = rate_limiter.is_blocked(client_ip)
        if blocked:
            raise HTTPException(
                status_code=status.HTTP_429_TOO_MANY_REQUESTS,
                detail="认证请求过于频繁，请稍后重试",
                headers={"Retry-After": str(retry_after)},
            )
    token = extract_bearer_token(request)
    if not verify_token_value(token, env):
        if rate_limiter is not None and client_ip is not None:
            rate_limiter.record_failure(client_ip)
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid or missing Bearer API token",
            headers={"WWW-Authenticate": "Bearer"},
        )
    if rate_limiter is not None and client_ip is not None:
        rate_limiter.record_success(client_ip)
