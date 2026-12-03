"""TLS-verified Polymarket CLOB Market WebSocket client feeding OrderBookHub."""

from __future__ import annotations

import asyncio
import json
import logging
from decimal import Decimal
from typing import Any, Callable, Literal

import websockets

from ..domain.clock import Clock
from ..domain.orderbook import OrderBookHub
from .http_factory import build_ssl_context

logger = logging.getLogger("PolymarketWsAdapter")

CLOB_WS_URL = "wss://ws-subscriptions-clob.polymarket.com/ws/market"


class PolymarketWsAdapter:
    """Maintains persistent CLOB Market WS stream with verified TLS and clean L2 updates."""

    def __init__(
        self,
        book_hub: OrderBookHub,
        clock: Clock,
        on_book_tick: Callable[[str], None] | None = None,
        on_reconnect: Callable[[], None] | None = None,
    ):
        self._hub = book_hub
        self._clock = clock
        self._on_book_tick = on_book_tick
        self._on_reconnect = on_reconnect
        self._subscribed: set[str] = set()
        self._running = False
        self._task: asyncio.Task[None] | None = None
        self._ws: Any = None
        self._status: str = "DISCONNECTED"
        self._ssl_ctx = build_ssl_context()

    @property
    def status(self) -> str:
        return self._status

    async def start(self) -> None:
        if self._running:
            return
        self._running = True
        self._task = asyncio.create_task(self._run_loop())

    async def stop(self) -> None:
        self._running = False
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
        self._status = "DISCONNECTED"

    async def set_subscriptions(self, token_ids: set[str]) -> None:
        added = token_ids - self._subscribed
        removed = self._subscribed - token_ids
        self._subscribed = set(token_ids)
        if self._ws is None:
            return
        try:
            if added:
                await self._ws.send(
                    json.dumps(
                        {
                            "assets_ids": list(added),
                            "type": "market",
                            "custom_feature_enabled": True,
                        }
                    )
                )
            if removed:
                await self._ws.send(
                    json.dumps(
                        {
                            "assets_ids": list(removed),
                            "operation": "unsubscribe",
                        }
                    )
                )
        except Exception as e:
            logger.debug(f"[CLOB WS] Subscription delta failed: {e}")

    async def _run_loop(self) -> None:
        backoff = 1.0
        first_connect = True
        while self._running:
            try:
                self._status = "CONNECTING"
                async with websockets.connect(
                    CLOB_WS_URL,
                    ssl=self._ssl_ctx,
                    ping_interval=15.0,
                    ping_timeout=10.0,
                    max_size=4 * 1024 * 1024,
                ) as ws:
                    self._ws = ws
                    self._status = "CONNECTED"
                    backoff = 1.0
                    if not first_connect and self._on_reconnect is not None:
                        self._on_reconnect()
                    first_connect = False

                    if self._subscribed:
                        await ws.send(
                            json.dumps(
                                {
                                    "assets_ids": list(self._subscribed),
                                    "type": "market",
                                    "custom_feature_enabled": True,
                                }
                            )
                        )

                    async for raw_msg in ws:
                        if not self._running:
                            break
                        if isinstance(raw_msg, str):
                            self._handle_message(raw_msg)
            except asyncio.CancelledError:
                break
            except Exception as e:
                self._status = "ERROR"
                logger.warning(f"[CLOB WS] Disconnected ({e}); reconnecting in {backoff:.1f}s")
                await asyncio.sleep(backoff)
                backoff = min(backoff * 1.5, 20.0)
            finally:
                self._ws = None
        self._status = "DISCONNECTED"

    def _handle_message(self, raw_msg: str) -> None:
        try:
            payload = json.loads(raw_msg)
        except Exception:
            return
        items = payload if isinstance(payload, list) else [payload]
        now_ts = self._clock.now_ts()

        for item in items:
            if not isinstance(item, dict):
                continue
            event_type = str(item.get("event_type") or item.get("type") or "")
            asset_id = str(item.get("asset_id") or item.get("token_id") or item.get("assetId") or "")

            if (event_type in ("book", "market") or "bids" in item or "asks" in item) and asset_id:
                bids = self._parse_levels(item.get("bids") or [])
                asks = self._parse_levels(item.get("asks") or [])
                self._hub.get_or_create(asset_id).apply_snapshot(bids, asks, now_ts)
                if self._on_book_tick:
                    self._on_book_tick(asset_id)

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
                    if self._on_book_tick:
                        self._on_book_tick(tok)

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
