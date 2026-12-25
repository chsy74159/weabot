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


def _parse_epoch(raw: Any) -> str | None:
    if raw is None:
        return None
    s = str(raw).strip()
    return s if s else None


def _parse_seq(raw: Any) -> int | None:
    if raw is None or isinstance(raw, bool):
        return None
    try:
        val = int(raw)
    except (TypeError, ValueError):
        return None
    return val if val >= 0 else None


def _parse_ts_ms(raw: Any) -> int | None:
    if raw is None or isinstance(raw, bool):
        return None
    try:
        val = int(str(raw).strip())
    except (TypeError, ValueError):
        return None
    return val if val > 0 else None


class PolymarketWsAdapter:
    """Maintains persistent CLOB Market WS stream with app-level PING, epoch/seq sync, and L2 updates."""

    def __init__(
        self,
        book_hub: OrderBookHub,
        clock: Clock,
        http_factory: HttpClientFactory | None = None,
        on_book_tick: Callable[[str], None] | None = None,
        on_reconnect: Callable[[], None] | None = None,
        on_book_resync: Callable[[str, str], None] | None = None,
        *,
        max_tokens: int = MAX_TOKENS_PER_CONN,
        app_ping_interval: float = 10.0,
        resync_cooldown_seconds: float = 3.0,
        no_snapshot_grace_seconds: float = 3.0,
    ):
        self._hub = book_hub
        self._clock = clock
        self._http = http_factory
        self._on_book_tick = on_book_tick
        self._on_reconnect = on_reconnect
        self._on_book_resync = on_book_resync
        self._max_tokens = max(1, int(max_tokens))
        self._app_ping_interval = max(1.0, float(app_ping_interval))
        self._resync_cooldown_seconds = max(0.0, float(resync_cooldown_seconds))
        self._no_snapshot_grace_seconds = max(0.0, float(no_snapshot_grace_seconds))

        self._lock = asyncio.Lock()
        self._subscribed: set[str] = set()
        self._desired_subscribed: set[str] = set()
        self._subscribed_at_ts: dict[str, float] = {}
        self._channel_initialized: bool = False
        self._reconnect_requested: bool = False
        self._running = False
        self._has_connected_once = False
        self._task: asyncio.Task[None] | None = None
        self._resync_tasks: set[asyncio.Task[None]] = set()
        self._pending_deferred_resyncs: set[str] = set()
        self._ws: Any = None
        self._status: str = "DISCONNECTED"
        self._ssl_ctx = build_ssl_context()
        self._message_count: int = 0
        self._reconnect_count: int = 0
        self._seq_gap_count: int = 0
        self._epoch_change_count: int = 0
        self._stale_drop_count: int = 0
        self._resync_last_ts: dict[str, float] = {}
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
    def seq_gap_count(self) -> int:
        return self._seq_gap_count

    @property
    def epoch_change_count(self) -> int:
        return self._epoch_change_count

    @property
    def stale_drop_count(self) -> int:
        return self._stale_drop_count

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
        if self._resync_tasks:
            snap = list(self._resync_tasks)
            for t in snap:
                t.cancel()
            await asyncio.gather(*snap, return_exceptions=True)
            self._resync_tasks.clear()
        self._resync_last_ts.clear()
        self._pending_deferred_resyncs.clear()
        self._subscribed_at_ts.clear()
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
        now_ts = self._clock.now_ts()
        self._subscribed = set(tokens)
        self._subscribed_at_ts = {tok: now_ts for tok in tokens}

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
                            self._resync_last_ts.pop(tok, None)
                            self._subscribed_at_ts.pop(tok, None)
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
                        add_ts = self._clock.now_ts()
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
                        for tok in added:
                            self._subscribed_at_ts[tok] = add_ts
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

    def _emit_book_resync(self, asset_id: str, reason: str) -> None:
        if self._on_book_resync is None:
            return
        try:
            self._on_book_resync(asset_id, reason)
        except Exception as e:
            logger.warning(f"[CLOB WS] on_book_resync callback error ({asset_id}): {e}")

    async def _resubscribe_token(self, token_id: str) -> None:
        """Bounce subscription for a single token so NEX pushes a fresh book snapshot with epoch/seq."""
        ws_to_close: Any = None
        async with self._lock:
            ws = self._ws
            if ws is None or not self._channel_initialized or token_id not in self._subscribed:
                return
            try:
                await ws.send(
                    json.dumps({"assets_ids": [token_id], "operation": "unsubscribe"})
                )
                await ws.send(
                    json.dumps(
                        {
                            "assets_ids": [token_id],
                            "operation": "subscribe",
                            "custom_feature_enabled": True,
                        }
                    )
                )
                self._subscribed_at_ts[token_id] = self._clock.now_ts()
            except Exception as e:
                logger.warning(
                    f"[CLOB WS] Resubscribe failed for {token_id} ({e}); forcing reconnect"
                )
                self._reconnect_requested = True
                ws_to_close = ws
        if ws_to_close is not None:
            try:
                await ws_to_close.close()
            except Exception:
                pass

    async def _deferred_resync_check(
        self,
        token_id: str,
        delay_seconds: float,
        emit_callback_reason: str | None = None,
    ) -> None:
        try:
            await asyncio.sleep(max(0.01, delay_seconds))
        finally:
            self._pending_deferred_resyncs.discard(token_id)
        if not self._running or token_id not in self._subscribed:
            return
        book = self._hub.get(token_id)
        if book is None or not book.has_snapshot or book.needs_resync or book.epoch is None:
            self._resync_last_ts[token_id] = self._clock.now_ts()
            await self._resubscribe_token(token_id)
            if emit_callback_reason:
                self._emit_book_resync(token_id, emit_callback_reason)

    def _schedule_deferred_resync(
        self,
        token_id: str,
        delay_seconds: float,
        emit_callback_reason: str | None = None,
    ) -> None:
        if token_id in self._pending_deferred_resyncs:
            return
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return
        if self._ws is not None and token_id in self._subscribed:
            self._pending_deferred_resyncs.add(token_id)
            task = loop.create_task(
                self._deferred_resync_check(token_id, delay_seconds, emit_callback_reason)
            )
            self._resync_tasks.add(task)
            task.add_done_callback(self._resync_tasks.discard)

    def _trigger_resync(self, token_id: str, reason: str, now_ts: float) -> None:
        if reason == "NO_SNAPSHOT" and self._no_snapshot_grace_seconds > 0.0:
            sub_ts = self._subscribed_at_ts.get(token_id, 0.0)
            if sub_ts > 0.0 and (now_ts - sub_ts) < self._no_snapshot_grace_seconds:
                logger.debug(
                    f"[CLOB WS] Dropped early pre-snapshot delta for freshly subscribed token {token_id}"
                )
                self._schedule_deferred_resync(
                    token_id,
                    self._no_snapshot_grace_seconds - (now_ts - sub_ts),
                    emit_callback_reason="NO_SNAPSHOT",
                )
                return
        last_ts = self._resync_last_ts.get(token_id, 0.0)
        if self._resync_cooldown_seconds > 0.0 and (now_ts - last_ts) < self._resync_cooldown_seconds:
            if reason in ("GAP", "EPOCH_CHANGED") or (
                (book := self._hub.get(token_id)) is not None and book.needs_resync
            ):
                self._emit_book_resync(token_id, reason)
            self._schedule_deferred_resync(
                token_id,
                self._resync_cooldown_seconds - (now_ts - last_ts),
                emit_callback_reason=None,
            )
            return
        self._resync_last_ts[token_id] = now_ts
        if len(self._resync_last_ts) > 1024:
            cutoff = now_ts - max(self._resync_cooldown_seconds * 4.0, 60.0)
            self._resync_last_ts = {
                tok: ts for tok, ts in self._resync_last_ts.items() if ts >= cutoff
            }
        if reason in ("GAP", "EPOCH_CHANGED"):
            logger.warning(
                f"[CLOB WS] Orderbook sync {reason} on token {token_id}; invalidated book and requesting resync"
            )
        else:
            logger.debug(
                f"[CLOB WS] Received delta without snapshot ({reason}) for token {token_id}; requesting resync"
            )
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            loop = None
        if loop is not None and self._ws is not None and token_id in self._subscribed:
            task = loop.create_task(self._resubscribe_token(token_id))
            self._resync_tasks.add(task)
            task.add_done_callback(self._resync_tasks.discard)
        self._emit_book_resync(token_id, reason)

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
                        self._subscribed_at_ts.clear()
                        self._resync_last_ts.clear()
                        self._pending_deferred_resyncs.clear()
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

            msg_epoch = _parse_epoch(item.get("epoch"))
            msg_seq = _parse_seq(item.get("seq"))
            msg_ts_ms = _parse_ts_ms(item.get("timestamp"))

            has_both_sides = "bids" in item and "asks" in item
            if (event_type in ("book", "market") or has_both_sides) and asset_id:
                bids = self._parse_levels(item.get("bids") or [])
                asks = self._parse_levels(item.get("asks") or [])
                applied = self._hub.get_or_create(asset_id).apply_snapshot(
                    bids,
                    asks,
                    now_ts,
                    epoch=msg_epoch,
                    seq=msg_seq,
                    server_ts_ms=msg_ts_ms,
                )
                if applied:
                    self._emit_book_tick(asset_id)
                else:
                    self._stale_drop_count += 1

            changes = item.get("price_changes") or item.get("changes")
            if isinstance(changes, list):
                grouped_order: list[tuple[str, str | None, int | None]] = []
                grouped: dict[
                    tuple[str, str | None, int | None],
                    list[tuple[Literal["BUY", "SELL"], Decimal, Decimal]],
                ] = {}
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
                    ch_epoch = _parse_epoch(ch.get("epoch")) or msg_epoch
                    ch_seq = _parse_seq(ch.get("seq"))
                    if ch_seq is None:
                        ch_seq = msg_seq
                    key = (tok, ch_epoch, ch_seq)
                    if key not in grouped:
                        grouped[key] = []
                        grouped_order.append(key)
                    grouped[key].append((side_raw, p, s))  # type: ignore[arg-type]

                for key in grouped_order:
                    tok, ch_epoch, ch_seq = key
                    delta = grouped[key]
                    status = self._hub.get_or_create(tok).apply_price_changes(
                        delta,
                        now_ts,
                        epoch=ch_epoch,
                        seq=ch_seq,
                        server_ts_ms=msg_ts_ms,
                    )
                    if status == "APPLIED":
                        self._emit_book_tick(tok)
                    elif status == "STALE":
                        self._stale_drop_count += 1
                    elif status == "GAP":
                        self._seq_gap_count += 1
                        self._trigger_resync(tok, status, now_ts)
                    elif status == "EPOCH_CHANGED":
                        self._epoch_change_count += 1
                        self._trigger_resync(tok, status, now_ts)
                    elif status == "NO_SNAPSHOT":
                        self._trigger_resync(tok, status, now_ts)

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
