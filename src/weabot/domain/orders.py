"""Strict order state machine, tick-size quantization, and financial order domain objects."""

from __future__ import annotations

from dataclasses import dataclass, field
from decimal import ROUND_DOWN, Decimal
from typing import Literal

OrderSide = Literal["BUY", "SELL"]
OrderKind = Literal["MARKET_IOC", "MARKET_FOK", "LIMIT_GTC", "LIMIT_GTD"]
OutcomeSide = Literal["YES", "NO"]
OrderState = Literal[
    "INTENT_CREATED",
    "REJECTED_RISK",
    "SIGNED_PENDING",
    "LIVE_OPEN",
    "LIVE_DELAYED",
    "RECONCILING",
    "PARTIALLY_FILLED",
    "FILLED",
    "CANCEL_PENDING",
    "CANCELLED",
    "FAILED_FINAL",
]

TERMINAL_ORDER_STATES: frozenset[OrderState] = frozenset(
    {"REJECTED_RISK", "FILLED", "CANCELLED", "FAILED_FINAL"}
)

OPEN_ORDER_STATES: frozenset[OrderState] = frozenset(
    {"SIGNED_PENDING", "LIVE_OPEN", "LIVE_DELAYED", "RECONCILING", "PARTIALLY_FILLED", "CANCEL_PENDING"}
)

VALID_TRANSITIONS: dict[OrderState, frozenset[OrderState]] = {
    "INTENT_CREATED": frozenset({"REJECTED_RISK", "SIGNED_PENDING"}),
    "SIGNED_PENDING": frozenset({
        "LIVE_OPEN",
        "LIVE_DELAYED",
        "PARTIALLY_FILLED",
        "FILLED",
        "RECONCILING",
        "CANCEL_PENDING",
        "CANCELLED",
        "FAILED_FINAL",
    }),
    "LIVE_OPEN": frozenset({"PARTIALLY_FILLED", "FILLED", "CANCEL_PENDING", "CANCELLED", "RECONCILING", "FAILED_FINAL"}),
    "LIVE_DELAYED": frozenset({"LIVE_OPEN", "FILLED", "PARTIALLY_FILLED", "RECONCILING", "CANCEL_PENDING", "FAILED_FINAL", "CANCELLED"}),
    "RECONCILING": frozenset({"LIVE_OPEN", "LIVE_DELAYED", "PARTIALLY_FILLED", "FILLED", "CANCELLED", "FAILED_FINAL"}),
    "PARTIALLY_FILLED": frozenset({"FILLED", "CANCEL_PENDING", "CANCELLED", "RECONCILING"}),
    "CANCEL_PENDING": frozenset({"CANCELLED", "FILLED", "PARTIALLY_FILLED", "RECONCILING"}),
    "REJECTED_RISK": frozenset(),
    "FILLED": frozenset(),
    "CANCELLED": frozenset(),
    "FAILED_FINAL": frozenset(),
}


class InvalidStateTransitionError(ValueError):
    pass


def assert_valid_transition(current: OrderState, nxt: OrderState) -> None:
    if current == nxt:
        return
    if nxt not in VALID_TRANSITIONS[current]:
        raise InvalidStateTransitionError(f"Illegal order transition: {current} -> {nxt}")


def quantize_price_to_tick(price: Decimal, tick_size: Decimal) -> Decimal:
    """Quantize price strictly to market tick_size within [tick_size, 1 - tick_size]."""
    if tick_size <= Decimal("0"):
        tick_size = Decimal("0.01")
    steps = (price / tick_size).to_integral_value(rounding=ROUND_DOWN)
    q = steps * tick_size
    min_p = tick_size
    max_p = Decimal("1") - tick_size
    if q < min_p:
        return min_p
    if q > max_p:
        return max_p
    return q.normalize() if q == q.to_integral() else q.quantize(tick_size)


def quantize_shares(amount_usdc: Decimal, price: Decimal) -> Decimal:
    if price <= Decimal("0"):
        return Decimal("0")
    return (amount_usdc / price).quantize(Decimal("0.01"), rounding=ROUND_DOWN)


def compute_gtd_chain_expiration(now_ts: float, local_timeout_seconds: int) -> int:
    """Polymarket CLOB requires GTD expiration > now + 60s; pad with >=90s and enforce timeout locally."""
    if local_timeout_seconds <= 0:
        return 0
    return int(now_ts) + max(90, int(local_timeout_seconds) + 65)


@dataclass(frozen=True)
class OrderIntent:
    """Immutable trading intent emitted by a strategy or guardian before RiskGate & OMS."""

    idempotency_key: str
    strategy_id: str
    strategy_type: str
    city: str
    station_local_date: str
    event_id: str
    condition_id: str
    market_id: str
    market_question: str
    bucket_label: str
    token_id: str
    counter_token_id: str
    outcome: OutcomeSide
    side: OrderSide
    order_kind: OrderKind
    limit_price: Decimal
    amount_usdc: Decimal
    shares: Decimal
    tick_size: Decimal
    min_order_size: Decimal
    neg_risk: bool
    post_only: bool
    local_timeout_seconds: int = 0
    reason: str = ""
    position_id: str | None = None
    created_ts: float = 0.0
    metadata: dict[str, str] = field(default_factory=dict)
    strategy_name: str = ""
