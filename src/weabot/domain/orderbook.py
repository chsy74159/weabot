"""Local L2 OrderBook maintainer and YES/NO binary mirror depth synthesizer."""

from __future__ import annotations

from collections import deque
from dataclasses import dataclass
from decimal import Decimal
from typing import Callable, Iterable, Literal

_ONE = Decimal("1")
_ZERO = Decimal("0")

DeltaSyncStatus = Literal["APPLIED", "STALE", "GAP", "EPOCH_CHANGED", "NO_SNAPSHOT"]


@dataclass(frozen=True)
class PriceLevel:
    price: Decimal
    size: Decimal


@dataclass(frozen=True)
class BookPriceSample:
    ts: float
    best_bid: Decimal | None
    best_ask: Decimal | None


@dataclass(frozen=True)
class BinaryTopOfBook:
    """Effective top-of-book for an outcome token after merging binary complement mirror liquidity."""

    token_id: str
    best_bid: Decimal | None
    best_bid_size: Decimal
    best_bid2: Decimal | None
    bid2_depth_usdc: Decimal
    best_ask: Decimal | None
    best_ask_size: Decimal
    ask_depth_usdc: Decimal
    bid_depth_usdc: Decimal
    spread: Decimal | None
    mid_price: Decimal | None
    updated_ts: float
    bids_count: int = 0


class L2OrderBook:
    """In-memory L2 orderbook for a single CLOB token_id with NEX epoch/seq sync tracking."""

    def __init__(
        self,
        token_id: str,
        on_update: Callable[[str, float], None] | None = None,
    ):
        self.token_id = token_id
        self._on_update = on_update
        self.bids: dict[Decimal, Decimal] = {}
        self.asks: dict[Decimal, Decimal] = {}
        self.updated_ts: float = 0.0
        self.has_snapshot: bool = False
        self.epoch: str | None = None
        self.seq: int | None = None
        self.server_ts_ms: int = 0
        self.needs_resync: bool = False

    def apply_snapshot(
        self,
        bids: Iterable[tuple[Decimal, Decimal]],
        asks: Iterable[tuple[Decimal, Decimal]],
        ts: float,
        *,
        epoch: str | None = None,
        seq: int | None = None,
        server_ts_ms: int | None = None,
    ) -> bool:
        """Apply full L2 snapshot with NEX epoch/seq & server timestamp monotonicity guards.

        Returns True if the snapshot was applied (or refreshed updated_ts), False if dropped as stale.
        """
        new_bids = {p: s for p, s in bids if _ZERO < p < _ONE and s > _ZERO}
        new_asks = {p: s for p, s in asks if _ZERO < p < _ONE and s > _ZERO}
        norm_epoch = str(epoch).strip() if epoch is not None and str(epoch).strip() else None
        norm_seq = int(seq) if seq is not None else None
        norm_ts_ms = int(server_ts_ms) if server_ts_ms is not None and int(server_ts_ms) > 0 else 0

        if norm_epoch is not None and norm_seq is not None:
            if (
                self.has_snapshot
                and not self.needs_resync
                and self.epoch == norm_epoch
                and self.seq is not None
                and norm_seq < self.seq
            ):
                return False
            if (
                self.has_snapshot
                and not self.needs_resync
                and self.epoch is not None
                and self.epoch != norm_epoch
                and norm_ts_ms > 0
                and self.server_ts_ms > 0
                and norm_ts_ms < self.server_ts_ms
            ):
                return False
            self.bids = new_bids
            self.asks = new_asks
            self.updated_ts = float(ts)
            self.has_snapshot = True
            self.needs_resync = False
            self.epoch = norm_epoch
            self.seq = norm_seq
            if norm_ts_ms > self.server_ts_ms:
                self.server_ts_ms = norm_ts_ms
            if self._on_update is not None and self.updated_ts > 0.0:
                self._on_update(self.token_id, self.updated_ts)
            return True

        # Unsequenced snapshot (e.g. REST GET /book without epoch/seq)
        if self.has_snapshot and not self.needs_resync and self.epoch is not None:
            if norm_ts_ms > 0 and self.server_ts_ms > 0 and norm_ts_ms < self.server_ts_ms:
                return False
            if new_bids == self.bids and new_asks == self.asks:
                # Proactive refresh confirmed identical book: keep WS (epoch, seq) baseline intact.
                self.updated_ts = float(ts)
                if norm_ts_ms > self.server_ts_ms:
                    self.server_ts_ms = norm_ts_ms
                if self._on_update is not None and self.updated_ts > 0.0:
                    self._on_update(self.token_id, self.updated_ts)
                return True

        self.bids = new_bids
        self.asks = new_asks
        self.updated_ts = float(ts)
        self.has_snapshot = True
        self.needs_resync = False
        self.epoch = None
        self.seq = None
        if norm_ts_ms > self.server_ts_ms:
            self.server_ts_ms = norm_ts_ms
        if self._on_update is not None and self.updated_ts > 0.0:
            self._on_update(self.token_id, self.updated_ts)
        return True

    def invalidate(self, *, needs_resync: bool = False) -> None:
        """Clear cached levels and sync state so re-subscription or resync forces a clean snapshot."""
        self.bids.clear()
        self.asks.clear()
        self.updated_ts = 0.0
        self.has_snapshot = False
        self.epoch = None
        self.seq = None
        self.server_ts_ms = 0
        self.needs_resync = needs_resync

    def apply_price_changes(
        self,
        changes: Iterable[tuple[Literal["BUY", "SELL"], Decimal, Decimal]],
        ts: float,
        *,
        epoch: str | None = None,
        seq: int | None = None,
        server_ts_ms: int | None = None,
    ) -> DeltaSyncStatus:
        """Apply incremental L2 updates with NEX epoch/seq continuity verification.

        When epoch & seq are provided:
        - Requires an existing non-dirty snapshot (else returns NO_SNAPSHOT).
        - Drops duplicate/out-of-order seq <= current seq (returns STALE).
        - Invalidates the book on epoch switch (EPOCH_CHANGED) or seq jump > seq + 1 (GAP).
        """
        norm_epoch = str(epoch).strip() if epoch is not None and str(epoch).strip() else None
        norm_seq = int(seq) if seq is not None else None
        norm_ts_ms = int(server_ts_ms) if server_ts_ms is not None and int(server_ts_ms) > 0 else 0

        if norm_epoch is not None and norm_seq is not None:
            if not self.has_snapshot or self.needs_resync:
                self.needs_resync = True
                return "NO_SNAPSHOT"
            if self.epoch is None or self.seq is None:
                # Unsequenced REST snapshot cannot safely anchor incremental NEX deltas of unknown base seq.
                self.invalidate(needs_resync=True)
                return "NO_SNAPSHOT"
            else:
                if norm_epoch != self.epoch:
                    self.invalidate(needs_resync=True)
                    return "EPOCH_CHANGED"
                if norm_seq <= self.seq:
                    return "STALE"
                if norm_seq > self.seq + 1:
                    self.invalidate(needs_resync=True)
                    return "GAP"
                self.seq = norm_seq

        for side, price, size in changes:
            if price <= _ZERO or price >= _ONE:
                continue
            target = self.bids if side == "BUY" else self.asks
            if size <= _ZERO:
                target.pop(price, None)
            else:
                target[price] = size
        self.updated_ts = float(ts)
        if norm_ts_ms > self.server_ts_ms:
            self.server_ts_ms = norm_ts_ms
        if self._on_update is not None and self.updated_ts > 0.0:
            self._on_update(self.token_id, self.updated_ts)
        return "APPLIED"

    def sorted_bids(self) -> list[PriceLevel]:
        return [PriceLevel(p, s) for p, s in sorted(self.bids.items(), key=lambda kv: kv[0], reverse=True)]

    def sorted_asks(self) -> list[PriceLevel]:
        return [PriceLevel(p, s) for p, s in sorted(self.asks.items(), key=lambda kv: kv[0])]


def _merge_levels(
    direct: dict[Decimal, Decimal],
    complement: dict[Decimal, Decimal],
) -> dict[Decimal, Decimal]:
    """Merge direct book with complement mirror using max() to prevent CLOB mirror double-counting."""
    merged: dict[Decimal, Decimal] = dict(direct)
    for comp_price, size in complement.items():
        if size <= _ZERO:
            continue
        mirror_price = _ONE - comp_price
        if _ZERO < mirror_price < _ONE:
            prev = merged.get(mirror_price, _ZERO)
            merged[mirror_price] = max(prev, size)
    return merged


def synthesize_binary_book(
    token_book: L2OrderBook,
    counter_book: L2OrderBook | None,
) -> tuple[list[PriceLevel], list[PriceLevel]]:
    """Compute effective bids & asks merging direct book with counter-token complement."""
    if counter_book is None:
        return token_book.sorted_bids(), token_book.sorted_asks()

    eff_bids_map = _merge_levels(token_book.bids, counter_book.asks)
    eff_asks_map = _merge_levels(token_book.asks, counter_book.bids)
    bids = [PriceLevel(p, s) for p, s in sorted(eff_bids_map.items(), key=lambda kv: kv[0], reverse=True)]
    asks = [PriceLevel(p, s) for p, s in sorted(eff_asks_map.items(), key=lambda kv: kv[0])]
    return bids, asks


def compute_top_of_book(
    token_book: L2OrderBook,
    counter_book: L2OrderBook | None,
    *,
    depth_band: Decimal = Decimal("0.03"),
) -> BinaryTopOfBook:
    bids, asks = synthesize_binary_book(token_book, counter_book)

    best_bid = bids[0].price if bids else None
    best_bid_size = bids[0].size if bids else _ZERO
    best_bid2 = bids[1].price if len(bids) > 1 else None
    bid2_depth_usdc = (bids[1].price * bids[1].size) if len(bids) > 1 else _ZERO

    best_ask = asks[0].price if asks else None
    best_ask_size = asks[0].size if asks else _ZERO

    ask_depth_usdc = _ZERO
    if best_ask is not None:
        ceiling = best_ask + depth_band
        for lvl in asks:
            if lvl.price <= ceiling:
                ask_depth_usdc += lvl.price * lvl.size
            else:
                break

    bid_depth_usdc = _ZERO
    if best_bid is not None:
        floor = best_bid - depth_band
        for lvl in bids:
            if lvl.price >= floor:
                bid_depth_usdc += lvl.price * lvl.size
            else:
                break

    spread = (best_ask - best_bid) if (best_ask is not None and best_bid is not None) else None
    mid = ((best_ask + best_bid) / Decimal("2")) if (best_ask is not None and best_bid is not None) else None
    active_ts: list[float] = []
    if token_book.updated_ts > 0 and (token_book.bids or token_book.asks):
        active_ts.append(token_book.updated_ts)
    if (
        counter_book is not None
        and counter_book.updated_ts > 0
        and (counter_book.bids or counter_book.asks)
    ):
        active_ts.append(counter_book.updated_ts)
    if active_ts:
        updated_ts = min(active_ts)
    else:
        updated_ts = max(token_book.updated_ts, counter_book.updated_ts if counter_book else 0.0)

    return BinaryTopOfBook(
        token_id=token_book.token_id,
        best_bid=best_bid,
        best_bid_size=best_bid_size,
        best_bid2=best_bid2,
        bid2_depth_usdc=bid2_depth_usdc,
        best_ask=best_ask,
        best_ask_size=best_ask_size,
        ask_depth_usdc=ask_depth_usdc,
        bid_depth_usdc=bid_depth_usdc,
        spread=spread,
        mid_price=mid,
        updated_ts=updated_ts,
        bids_count=len(bids),
    )


def simulate_buy_vwap(
    asks: list[PriceLevel],
    amount_usdc: Decimal,
    max_price: Decimal,
) -> tuple[Decimal, Decimal, Decimal]:
    """Walk ask levels up to max_price. Returns (filled_usdc, filled_shares, vwap)."""
    remaining_usdc = amount_usdc
    total_shares = _ZERO
    total_cost = _ZERO
    for lvl in asks:
        if lvl.price > max_price or remaining_usdc <= _ZERO:
            break
        lvl_cost = lvl.price * lvl.size
        if lvl_cost <= remaining_usdc:
            total_cost += lvl_cost
            total_shares += lvl.size
            remaining_usdc -= lvl_cost
        else:
            part_shares = remaining_usdc / lvl.price
            total_cost += remaining_usdc
            total_shares += part_shares
            remaining_usdc = _ZERO
            break
    vwap = (total_cost / total_shares) if total_shares > _ZERO else _ZERO
    return total_cost, total_shares, vwap


def simulate_sell_vwap(
    bids: list[PriceLevel],
    shares_to_sell: Decimal,
    min_price: Decimal,
) -> tuple[Decimal, Decimal, Decimal]:
    """Walk bid levels down to min_price. Returns (received_usdc, sold_shares, vwap)."""
    remaining_shares = shares_to_sell
    sold_shares = _ZERO
    received_usdc = _ZERO
    for lvl in bids:
        if lvl.price < min_price or remaining_shares <= _ZERO:
            break
        take = min(remaining_shares, lvl.size)
        sold_shares += take
        received_usdc += take * lvl.price
        remaining_shares -= take
    vwap = (received_usdc / sold_shares) if sold_shares > _ZERO else _ZERO
    return received_usdc, sold_shares, vwap


class OrderBookHub:
    """Central in-memory registry of L2 orderbooks keyed by token_id."""

    _HISTORY_RETENTION_SECONDS = 1800.0

    def __init__(self) -> None:
        self._books: dict[str, L2OrderBook] = {}
        self._pairs: dict[str, str] = {}
        self._tick_sizes: dict[str, Decimal] = {}
        self._price_history: dict[str, deque[BookPriceSample]] = {}

    def set_tick_size(self, token_id: str, tick_size: Decimal | str | float) -> None:
        if not token_id:
            return
        try:
            val = Decimal(str(tick_size))
        except Exception:
            return
        if val > _ZERO:
            self._tick_sizes[token_id] = val

    def get_tick_size(self, token_id: str, default: Decimal | None = None) -> Decimal | None:
        return self._tick_sizes.get(token_id, default)

    def register_pair(self, yes_token_id: str, no_token_id: str) -> None:
        if yes_token_id and no_token_id:
            self._pairs[yes_token_id] = no_token_id
            self._pairs[no_token_id] = yes_token_id
            self.get_or_create(yes_token_id)
            self.get_or_create(no_token_id)

    def _record_price_sample(self, token_id: str, ts: float) -> None:
        top = self.top_of_book(token_id)
        if top is None or (top.best_bid is None and top.best_ask is None):
            return
        dq = self._price_history.get(token_id)
        if dq is None:
            dq = deque()
            self._price_history[token_id] = dq
        if dq and ts < dq[-1].ts:
            return
        sample = BookPriceSample(ts=ts, best_bid=top.best_bid, best_ask=top.best_ask)
        if dq:
            dt = ts - dq[-1].ts
            if dt < 15.0 and dq[-1].best_bid == sample.best_bid and dq[-1].best_ask == sample.best_ask:
                return
            # Coalesce rapid updates only within the same fixed 5s bucket and never overwrite dq[0] anchor.
            if len(dq) >= 2 and int(ts // 5.0) == int(dq[-1].ts // 5.0):
                dq[-1] = sample
            else:
                dq.append(sample)
        else:
            dq.append(sample)
        cutoff = ts - self._HISTORY_RETENTION_SECONDS
        while dq and dq[0].ts < cutoff:
            dq.popleft()

    def _on_book_updated(self, token_id: str, ts: float) -> None:
        self._record_price_sample(token_id, ts)
        counter_id = self._pairs.get(token_id)
        if counter_id and counter_id in self._books:
            self._record_price_sample(counter_id, ts)

    def get_price_history(
        self,
        token_id: str,
        *,
        since_ts: float,
        until_ts: float | None = None,
    ) -> list[BookPriceSample]:
        dq = self._price_history.get(token_id)
        if not dq:
            return []
        return [
            s
            for s in dq
            if s.ts >= since_ts and (until_ts is None or s.ts <= until_ts)
        ]

    def get_or_create(self, token_id: str) -> L2OrderBook:
        book = self._books.get(token_id)
        if book is None:
            book = L2OrderBook(token_id, on_update=self._on_book_updated)
            self._books[token_id] = book
        return book

    def get(self, token_id: str) -> L2OrderBook | None:
        return self._books.get(token_id)

    def counter_token(self, token_id: str) -> str | None:
        return self._pairs.get(token_id)

    def top_of_book(self, token_id: str) -> BinaryTopOfBook | None:
        book = self._books.get(token_id)
        if book is None or book.needs_resync:
            return None
        c_id = self._pairs.get(token_id)
        c_book = self._books.get(c_id) if c_id else None
        if c_book is not None and c_book.needs_resync:
            return None
        return compute_top_of_book(book, c_book)

    def effective_asks(self, token_id: str) -> list[PriceLevel]:
        book = self._books.get(token_id)
        if book is None or book.needs_resync:
            return []
        c_id = self._pairs.get(token_id)
        c_book = self._books.get(c_id) if c_id else None
        if c_book is not None and c_book.needs_resync:
            return []
        _, asks = synthesize_binary_book(book, c_book)
        return asks

    def effective_bids(self, token_id: str) -> list[PriceLevel]:
        book = self._books.get(token_id)
        if book is None or book.needs_resync:
            return []
        c_id = self._pairs.get(token_id)
        c_book = self._books.get(c_id) if c_id else None
        if c_book is not None and c_book.needs_resync:
            return []
        bids, _ = synthesize_binary_book(book, c_book)
        return bids

    def invalidate_snapshot(self, token_id: str, *, needs_resync: bool = False) -> None:
        book = self._books.get(token_id)
        if book is not None:
            book.invalidate(needs_resync=needs_resync)
        self._price_history.pop(token_id, None)

    def prune_tokens(self, active_tokens: set[str]) -> None:
        for tok in [t for t in self._books if t not in active_tokens]:
            self._books.pop(tok, None)
            self._pairs.pop(tok, None)
            self._tick_sizes.pop(tok, None)
            self._price_history.pop(tok, None)
        for tok in [t for t in self._tick_sizes if t not in active_tokens]:
            self._tick_sizes.pop(tok, None)
        for tok in [t for t in self._price_history if t not in active_tokens]:
            self._price_history.pop(tok, None)
        for tok, c_tok in list(self._pairs.items()):
            if tok not in active_tokens or c_tok not in active_tokens:
                self._pairs.pop(tok, None)
