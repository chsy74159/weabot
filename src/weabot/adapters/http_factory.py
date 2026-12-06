"""Shared TLS-verified httpx.AsyncClient pool manager with per-route proxy support."""

from __future__ import annotations

import ssl
from typing import Any, Literal

import certifi
import httpx

from ..config import EnvSettings, RuntimeConfigStore, redact_url_credentials

ProxyRoute = Literal["polymarket", "weather", "ai"]


def build_ssl_context() -> ssl.SSLContext:
    """Standard TLS verification using certifi CA bundle (never verify=False)."""
    return ssl.create_default_context(cafile=certifi.where())


class HttpClientFactory:
    """Manages reusable AsyncClient pools per proxy route with hot-reload support."""

    def __init__(self, env: EnvSettings, runtime_store: RuntimeConfigStore | None = None):
        self._env = env
        self._runtime_store = runtime_store
        self._clients: dict[ProxyRoute, httpx.AsyncClient] = {}
        self._ssl_ctx = build_ssl_context()

    def _effective_proxy_raw(self) -> dict[str, Any]:
        rt = self._runtime_store.settings if self._runtime_store is not None else None
        has_override = bool(
            rt is not None
            and any(
                v is not None
                for v in (
                    rt.proxy_enabled,
                    rt.proxy_url,
                    rt.proxy_polymarket,
                    rt.proxy_weather,
                    rt.proxy_ai,
                )
            )
        )
        enabled = (
            rt.proxy_enabled
            if rt is not None and rt.proxy_enabled is not None
            else self._env.proxy_enabled
        )
        url = (
            rt.proxy_url
            if rt is not None and rt.proxy_url is not None
            else self._env.proxy_url.strip()
        )
        polymarket = (
            rt.proxy_polymarket
            if rt is not None and rt.proxy_polymarket is not None
            else self._env.proxy_polymarket
        )
        weather = (
            rt.proxy_weather
            if rt is not None and rt.proxy_weather is not None
            else self._env.proxy_weather
        )
        ai = (
            rt.proxy_ai
            if rt is not None and rt.proxy_ai is not None
            else self._env.proxy_ai
        )
        return {
            "enabled": enabled,
            "url": url,
            "polymarket": polymarket,
            "weather": weather,
            "ai": ai,
            "source": "runtime" if has_override else "env",
        }

    def effective_proxy_dict(self) -> dict[str, Any]:
        cfg = self._effective_proxy_raw()
        cfg["url"] = redact_url_credentials(str(cfg.get("url") or ""))
        return cfg

    def raw_proxy_url(self) -> str | None:
        cfg = self._effective_proxy_raw()
        if not cfg.get("enabled"):
            return None
        url = str(cfg.get("url") or "").strip()
        return url or None

    def proxy_for(self, route: ProxyRoute) -> tuple[bool, str | None]:
        cfg = self._effective_proxy_raw()
        enabled = bool(cfg["enabled"])
        url = str(cfg["url"] or "").strip()
        if not enabled or not url:
            return enabled, None
        return enabled, (url if bool(cfg[route]) else None)

    def get(self, route: ProxyRoute) -> httpx.AsyncClient:
        client = self._clients.get(route)
        if client is not None and not client.is_closed:
            return client

        proxy_enabled, proxy = self.proxy_for(route)
        limits = httpx.Limits(
            max_keepalive_connections=30,
            max_connections=100,
            keepalive_expiry=60.0,
        )
        kwargs: dict = {
            "http2": True,
            "verify": self._ssl_ctx,
            # When proxy is enabled, enforce explicit per-route proxy settings;
            # when disabled, respect OS/environment proxy settings (e.g. Windows system proxy).
            "trust_env": not proxy_enabled,
            "limits": limits,
            "timeout": httpx.Timeout(12.0, connect=8.0),
            "headers": {
                "User-Agent": "Weabot/2.0 (METAR-NOAA Quant Engine)",
                "Accept": "application/json",
            },
        }
        if proxy:
            kwargs["proxy"] = proxy
        client = httpx.AsyncClient(**kwargs)
        self._clients[route] = client
        return client

    async def reset(self) -> None:
        """Hot-reload client pools after proxy configuration changes."""
        old_clients = list(self._clients.values())
        self._clients.clear()
        for client in old_clients:
            if not client.is_closed:
                await client.aclose()

    async def close_all(self) -> None:
        await self.reset()
