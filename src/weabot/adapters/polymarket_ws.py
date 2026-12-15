"""TLS-verified Polymarket CLOB Market WebSocket client with app-level PING heartbeat and bounded subscriptions."""

from __future__ import annotations

import asyncio
import json
import logging
from decimal import Decimal
from typing import Any, Callable, Iterable, Literal

import websockets

from ..domain.clock import Clock
from ..domain.orderbook import OrderBookHub
from .http_factory import HttpClientFactory, build_ssl_context

logger = logging.getLogger("PolymarketWsAdapter")

CLOB_WS_URL = "wss://ws-subscriptions-clob.polymarket.com/ws/market"
MAX_TOKENS_PER_CONN = 450
SUB_CHUNK_SIZE = 200


def _chunked(items: list[str], size: int) -> list[list[str]]:
    return [items[i : i + size] for i in range(0, len(items), size)]


class PolymarketWsAdapter:
    """Maintains persistent CLOB Market WS stream with app-level PING, bounded subscriptions, and L2 updates."""

    def __init__(
        self,
        book_hub: OrderBookHub,
        clock: Clock,
        http_factory: HttpClientFactory | None = None,
        on_book_tick: Callable[[str], None] | None = None,
        on_reconnect: Callable[[], None] | None = None,
        *,
        max_tokens: int = MAX_TOKENS_PER_CONN,
        app_ping_interval: float = 10.0,
    ):
        self._hub = book_hub
        self._clock = clock
        self._http = http_factory
        self._on_book_tick = on_book_tick
        self._on_reconnect = on_reconnect
        self._max_tokens = max(1, int(max_tokens))
        self._app_ping_interval = max(1.0, float(app_ping_interval))

        self._lock = asyncio.Lock()
        self._subscribed: set[str] = set()
        self._desired_subscribed: set[str] = set()
        self._channel_initialized: bool = False
        self._reconnect_requested: bool = False
        self._running = False
        self._has_connected_once = False
        self._task: asyncio.Task[None] | None = None
        self._ws: Any = None
        self._status: str = "DISCONNECTED"
        self._ssl_ctx = build_ssl_context()
        self._message_count: int = 0
        self._reconnect_count: int = 0
        self._last_message_ts: float = 0.0

    def _resolve_proxy(self) -> str | Literal[True] | None:
        if self._http is None:
            return True
        proxy_enabled, proxy_url = self._http.proxy_for("polymarket")
        if proxy_url:
            return proxy_url
        if proxy_enabled:
            return None
        return True

    @property
    def status(self) -> str:
        return self._status

    @property
    def subscribed_count(self) -> int:
        return len(self.subscribed_tokens)

    @property
    def subscribed_tokens(self) -> set[str]:
        if self._ws is None:
            return set(self._desired_subscribed)
        return set(self._subscribed)

    @property
    def message_count(self) -> int:
        return self._message_count

    @property
    def reconnect_count(self) -> int:
        return self._reconnect_count

    @property
    def last_message_ts(self) -> float:
        return self._last_message_ts

    async def start(self) -> None:
        if self._running:
            return
        self._running = True
        self._task = asyncio.create_task(self._run_loop())

    async def reconnect(self) -> None:
        if not self._running:
            return
        self._reconnect_requested = True
        ws = self._ws
        if ws is not None:
            try:
                await ws.close()
            except Exception:
                pass
        else:
            await self.stop()
            await self.start()

    async def stop(self) -> None:
        self._running = False
        self._reconnect_requested = False
        if self._ws is not None:
            try:
                await self._ws.close()
            except Exception:
                pass
            self._ws = None
        if self._task is not None:
            self._task.cancel()
            try:
                await self._task
            except asyncio.CancelledError:
                pass
            self._task = None
        self._channel_initialized = False
        self._subscribed = set()
        self._status = "DISCONNECTED"

    def _enforce_cap(self, token_ids: Iterable[str]) -> set[str]:
        """Preserve caller priority order when given a list/sequence, capped at max_tokens."""
        out: list[str] = []
        seen: set[str] = set()
        for tok in token_ids:
            if not tok or tok in seen:
                continue
            seen.add(tok)
            out.append(tok)
            if len(out) >= self._max_tokens:
                break
        if isinstance(token_ids, (set, frozenset)) and len(token_ids) > self._max_tokens:
            logger.warning(
                f"[CLOB WS] Subscription set ({len(token_ids)}) exceeded cap ({self._max_tokens}); truncated."
            )
        elif isinstance(token_ids, (list, tuple)) and len(token_ids) > self._max_tokens:
            logger.warning(
                f"[CLOB WS] Subscription list ({len(token_ids)}) exceeded cap ({self._max_tokens}); keeping top {self._max_tokens} priority tokens."
            )
        return set(out)

    async def _send_initial_subscriptions(self, ws: Any, tokens: set[str]) -> None:
        """Send initial market channel frame and any overflow subscribe chunks."""
        if not tokens:
            self._subscribed = set()
            return
        chunks = _chunked(sorted(tokens), SUB_CHUNK_SIZE)
        for idx, chunk in enumerate(chunks):
            if idx == 0:
                payload: dict[str, Any] = {
                    "assets_ids": chunk,
                    "type": "market",
                    "custom_feature_enabled": True,
                }
            else:
                payload = {
                    "assets_ids": chunk,
                    "operation": "subscribe",
                    "custom_feature_enabled": True,
                }
            await ws.send(json.dumps(payload))
            if idx == 0:
                self._channel_initialized = True
        self._subscribed = set(tokens)

    async def set_subscriptions(self, token_ids: Iterable[str]) -> None:
        capped = self._enforce_cap(token_ids)
        ws_to_close: Any = None
        async with self._lock:
            self._desired_subscribed = set(capped)
            ws = self._ws
            if ws is None:
                return
            try:
                if not self._channel_initialized:
                    if not capped:
                        self._subscribed = set()
                        return
                    await self._send_initial_subscriptions(ws, capped)
                else:
                    added = capped - self._subscribed
                    removed = self._subscribed - capped
                    if not added and not removed:
                        return
                    if removed:
                        for tok in removed:
                            self._hub.invalidate_snapshot(tok)
                        for chunk in _chunked(sorted(removed), SUB_CHUNK_SIZE):
                            await ws.send(
                                json.dumps(
                                    {
                                        "assets_ids": chunk,
                                        "operation": "unsubscribe",
                                    }
                                )
                            )
                    if added:
                        for chunk in _chunked(sorted(added), SUB_CHUNK_SIZE):
                            await ws.send(
                                json.dumps(
                                    {
                                        "assets_ids": chunk,
                                        "operation": "subscribe",
                                        "custom_feature_enabled": True,
                                    }
                                )
                            )
                    self._subscribed = set(capped)
            except Exception as e:
                logger.warning(f"[CLOB WS] Subscription send failed ({e}); forcing reconnect")
                self._reconnect_requested = True
                ws_to_close = ws
        if ws_to_close is not None:
            try:
                await ws_to_close.close()
            except Exception:
                pass

    async def _app_ping_loop(self, ws: Any) -> None:
        """Send Polymarket CLOB application-level text PING every 10s to prevent 1008 no ping received."""
        try:
            while self._running and self._ws is ws:
                await asyncio.sleep(self._app_ping_interval)
                if not self._running or self._ws is not ws:
                    break
                if self._subscribed and (self._clock.now_ts() - self._last_message_ts) > 45.0:
                    logger.warning(
                        "[CLOB WS] No frame/PONG received for >45s on active connection; closing socket to reconnect"
                    )
                    try:
                        await ws.close()
                    except Exception:
                        pass
                    break
                async with self._lock:
                    if self._ws is ws:
                        await ws.send("PING")
        except asyncio.CancelledError:
            raise
        except Exception as e:
            logger.warning(f"[CLOB WS] App PING loop failed ({e}); closing socket to reconnect")
            if self._running and self._ws is ws:
                try:
                    await ws.close()
                except Exception:
                    pass

    def _emit_on_reconnect(self) -> None:
        if self._on_reconnect is None:
            return
        try:
            self._on_reconnect()
        except Exception as e:
            logger.warning(f"[CLOB WS] on_reconnect callback error: {e}")

    def _emit_book_tick(self, asset_id: str) -> None:
        if self._on_book_tick is None:
            return
        try:
            self._on_book_tick(asset_id)
        except Exception as e:
            logger.warning(f"[CLOB WS] on_book_tick callback error ({asset_id}): {e}")

    async def _run_loop(self) -> None:
        backoff = 1.0
        while self._running:
            ping_task: asyncio.Task[None] | None = None
            conn_start_mono = asyncio.get_running_loop().time()
            connected_at_mono: float | None = None
            start_msg_count = self._message_count
            try:
                self._status = "CONNECTING"
                proxy = self._resolve_proxy()
                async with websockets.connect(
                    CLOB_WS_URL,
                    ssl=self._ssl_ctx,
                    proxy=proxy,
                    ping_interval=20.0,
                    ping_timeout=15.0,
                    max_size=4 * 1024 * 1024,
                ) as ws:
                    connected_at_mono = asyncio.get_running_loop().time()
                    async with self._lock:
                        self._ws = ws
                        self._channel_initialized = False
                        self._subscribed = set()
                        self._last_message_ts = self._clock.now_ts()
                        self._status = "CONNECTED"
                        if self._has_connected_once:
                            self._reconnect_count += 1
                            self._emit_on_reconnect()
                        self._has_connected_once = True

                        if self._desired_subscribed:
                            await self._send_initial_subscriptions(ws, self._desired_subscribed)

                    ping_task = asyncio.create_task(self._app_ping_loop(ws))

                    async for raw_msg in ws:
                        if not self._running:
                            break
                        if isinstance(raw_msg, str):
                            self._handle_message(raw_msg)
            except asyncio.CancelledError:
                break
            except Exception as e:
                self._status = "ERROR"
                if (
                    connected_at_mono is not None
                    and (asyncio.get_running_loop().time() - connected_at_mono) >= 30.0
                ):
                    backoff = 1.0
                err_msg = str(e) or repr(e)
                logger.warning(f"[CLOB WS] Disconnected ({err_msg}); reconnecting in {backoff:.1f}s")
                await asyncio.sleep(backoff)
                backoff = min(backoff * 2.0, 30.0)
            else:
                if self._running:
                    if self._reconnect_requested:
                        self._reconnect_requested = False
                        backoff = 1.0
                    else:
                        conn_elapsed = asyncio.get_running_loop().time() - conn_start_mono
                        if self._message_count > start_msg_count or conn_elapsed >= 30.0:
                            backoff = 1.0
                        logger.warning(f"[CLOB WS] Stream closed cleanly; reconnecting in {backoff:.1f}s")
                        await asyncio.sleep(backoff)
                        backoff = min(backoff * 2.0, 30.0)
            finally:
                if ping_task is not None:
                    ping_task.cancel()
                    try:
                        await ping_task
                    except asyncio.CancelledError:
                        pass
                async with self._lock:
                    self._ws = None
                    self._channel_initialized = False
                    self._subscribed = set()
        self._status = "DISCONNECTED"

    def _handle_message(self, raw_msg: str) -> None:
        stripped = raw_msg.strip()
        if not stripped:
            return
        if stripped.upper() == "PONG":
            self._last_message_ts = self._clock.now_ts()
            return
        try:
            payload = json.loads(stripped)
        except Exception:
            return
        items = payload if isinstance(payload, list) else [payload]
        now_ts = self._clock.now_ts()
        self._message_count += 1
        self._last_message_ts = now_ts

        for item in items:
            if not isinstance(item, dict):
                continue
            event_type = str(item.get("event_type") or item.get("type") or "").lower()
            asset_id = str(item.get("asset_id") or item.get("token_id") or item.get("assetId") or "")

            if event_type == "tick_size_change" and asset_id:
                raw_tick = item.get("new_tick_size") or item.get("tick_size") or item.get("minimum_tick_size")
                if raw_tick is not None:
                    try:
                        tick_val = Decimal(str(raw_tick))
                        if tick_val > Decimal("0"):
                            self._hub.set_tick_size(asset_id, tick_val)
                    except Exception:
                        pass
                continue

            raw_book_tick = item.get("tick_size") or item.get("minimum_tick_size")
            if raw_book_tick is not None and asset_id:
                try:
                    tick_val = Decimal(str(raw_book_tick))
                    if tick_val > Decimal("0"):
                        self._hub.set_tick_size(asset_id, tick_val)
                except Exception:
                    pass

            has_both_sides = "bids" in item and "asks" in item
            if (event_type in ("book", "market") or has_both_sides) and asset_id:
                bids = self._parse_levels(item.get("bids") or [])
                asks = self._parse_levels(item.get("asks") or [])
                self._hub.get_or_create(asset_id).apply_snapshot(bids, asks, now_ts)
                self._emit_book_tick(asset_id)

            changes = item.get("price_changes") or item.get("changes")
            if isinstance(changes, list):
                grouped: dict[str, list[tuple[Literal["BUY", "SELL"], Decimal, Decimal]]] = {}
                for ch in changes:
                    if not isinstance(ch, dict):
                        continue
                    tok = str(ch.get("asset_id") or ch.get("token_id") or asset_id)
                    if not tok:
                        continue
                    side_raw = str(ch.get("side") or "").upper()
                    if side_raw not in ("BUY", "SELL"):
                        continue
                    try:
                        p = Decimal(str(ch["price"]))
                        s = Decimal(str(ch["size"]))
                    except Exception:
                        continue
                    grouped.setdefault(tok, []).append((side_raw, p, s))  # type: ignore[arg-type]

                for tok, delta in grouped.items():
                    self._hub.get_or_create(tok).apply_price_changes(delta, now_ts)
                    self._emit_book_tick(tok)

    @staticmethod
    def _parse_levels(levels: list[Any]) -> list[tuple[Decimal, Decimal]]:
        out: list[tuple[Decimal, Decimal]] = []
        for lvl in levels:
            try:
                if isinstance(lvl, dict):
                    p = Decimal(str(lvl.get("price", lvl.get("p", "0"))))
                    s = Decimal(str(lvl.get("size", lvl.get("s", "0"))))
                elif isinstance(lvl, (list, tuple)) and len(lvl) >= 2:
                    p = Decimal(str(lvl[0]))
                    s = Decimal(str(lvl[1]))
                else:
                    continue
                if p > 0 and s > 0:
                    out.append((p, s))
            except Exception:
                continue
        return out
