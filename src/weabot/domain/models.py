"""Immutable market catalog and position domain structures."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date
from decimal import Decimal
from typing import Literal

from .fees import FeeSchedule
from .oracle import MarketCategory
from .partition import BucketBound, PartitionValidation
from .stations import VerificationResult


@dataclass(frozen=True)
class MarketOutcomeSpec:
    """Validated bucket market inside a daily temperature event."""

    market_id: str
    condition_id: str
    question: str
    group_item_title: str
    slug: str
    yes_token_id: str
    no_token_id: str
    bound: BucketBound
    tick_size: Decimal
    min_order_size: Decimal
    fee_schedule: FeeSchedule
    gamma_yes_price: Decimal = Decimal("0")
    gamma_no_price: Decimal = Decimal("0")
    closed: bool = False
    accepting_orders: bool = True
    resolved: bool = False
    winning_outcome: Literal["YES", "NO"] | None = None
    protocol_version: str = "v1"


@dataclass(frozen=True)
class WeatherEventSpec:
    """Validated Gamma daily temperature event paired with settlement verification."""

    event_id: str
    slug: str
    title: str
    category: MarketCategory
    city_hint: str
    target_date: date
    resolution_source: str
    description: str
    neg_risk: bool
    verification: VerificationResult
    partition: PartitionValidation
    markets: tuple[MarketOutcomeSpec, ...]
    closed: bool = False
    liquidity: Decimal = Decimal("0")
    volume: Decimal = Decimal("0")
    protocol_version: str = "v1"

    @property
    def is_tradable(self) -> bool:
        return (
            not self.closed
            and self.verification.tradability != "OBSERVE_ONLY"
            and self.verification.station is not None
            and self.partition.is_valid
            and len(self.markets) >= 2
        )

    @property
    def observe_only_reason(self) -> str:
        if self.closed:
            return "Event closed"
        if self.verification.tradability == "OBSERVE_ONLY":
            return self.verification.reason
        if self.verification.station is None:
            return "No resolved station metadata"
        if not self.partition.is_valid:
            return f"Invalid bracket partition: {self.partition.reason}"
        return ""


@dataclass(frozen=True)
class OpenPositionView:
    """Open position snapshot fed into PositionGuardian and RiskGate."""

    position_id: str
    city: str
    station_local_date: str
    event_id: str
    condition_id: str
    market_id: str
    market_question: str
    bucket_label: str
    token_id: str
    counter_token_id: str
    outcome: Literal["YES", "NO"]
    shares: Decimal
    avg_entry_price: Decimal
    cost_basis_usdc: Decimal
    neg_risk: bool
    tick_size: Decimal
    min_order_size: Decimal
    strategy_id: str
    opened_ts: float
    protocol_version: str = ""
    metadata: dict[str, str] = field(default_factory=dict)
