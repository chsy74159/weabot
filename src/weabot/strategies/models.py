"""Strict Pydantic models for trading strategies (aligned with original Weatherbot)."""

from __future__ import annotations

from decimal import Decimal
from typing import Any, Literal
from uuid import uuid4

from pydantic import BaseModel, Field, field_validator, model_validator

StrategyType = Literal[
    "tail_market_taker",
    "tail_limit_maker",
    "low_temp_no",
    "flash_dislocation",
    "high_temp_reversal",
]
TakerOrderType = Literal["IOC", "FOK"]
OrderSizeMode = Literal["usdc", "shares"]
TickStepMode = Literal["auto", "0.001", "0.01"]
RepricePolicy = Literal[
    "cancel_and_cooldown",
    "cancel_and_reprice",
    "keep_until_expiry",
]
FlashTargetSide = Literal["BUY_NO", "BUY_YES", "BOTH"]
ReversalTargetMode = Literal["buy_consensus_no", "buy_next_yes"]

_LEGACY_REPRICE_MAP: dict[str, str] = {
    "CANCEL_ONLY": "cancel_and_cooldown",
    "REPRICE_BEST_BID": "cancel_and_reprice",
}


class StrategyConfig(BaseModel):
    """Strictly validated strategy configuration covering all Weatherbot strategy modes."""

    id: str = Field(default_factory=lambda: f"strat_{uuid4().hex[:10]}")
    name: str = Field(min_length=1, max_length=80)
    strategy_type: StrategyType
    enabled: bool = True
    market_category: Literal["highest", "lowest", "both"] = "highest"

    # Sizing
    order_size_mode: OrderSizeMode = "usdc"
    order_amount_usdc: Decimal = Field(default=Decimal("5"), ge=Decimal("1"), le=Decimal("5000"))
    order_shares: Decimal = Field(default=Decimal("10"), ge=Decimal("1"), le=Decimal("50000"))

    # Price, spread, liquidity & sustain parameters
    min_price: Decimal = Field(default=Decimal("0.97"), gt=Decimal("0"), lt=Decimal("1"))
    max_price: Decimal = Field(default=Decimal("0.99"), gt=Decimal("0"), lt=Decimal("1"))
    min_spread: Decimal = Field(default=Decimal("0.0"), ge=Decimal("0"), lt=Decimal("1"))
    max_spread: Decimal = Field(default=Decimal("0.02"), ge=Decimal("0"), lt=Decimal("1"))
    min_ask_depth_usdc: Decimal = Field(default=Decimal("5"), ge=Decimal("0"))
    min_bid_depth_usdc: Decimal = Field(default=Decimal("5"), ge=Decimal("0"))
    min_bid_price_enabled: bool = False
    min_bid_price: Decimal = Field(default=Decimal("0.95"), ge=Decimal("0"), lt=Decimal("1"))
    # Default 0 = disabled (original Weatherbot does not block 0.99 fills via hardcoded EV)
    min_net_ev_per_usdc: Decimal = Field(default=Decimal("0"), ge=Decimal("-0.5"), le=Decimal("1"))
    sustain_seconds: int = Field(default=300, ge=0, le=86400)
    duty_cycle_ratio: Decimal = Field(default=Decimal("0.95"), ge=Decimal("0.5"), le=Decimal("1.0"))
    taker_order_type: TakerOrderType = "IOC"

    # Optional bid solidity check (original Weatherbot)
    bid_solidity_enabled: bool = False
    max_bid_gap: Decimal = Field(default=Decimal("0.03"), ge=Decimal("0"), lt=Decimal("1"))
    min_bid2_entry_price: Decimal = Field(default=Decimal("0.92"), ge=Decimal("0"), lt=Decimal("1"))
    min_bid_total_depth_usdc: Decimal = Field(default=Decimal("10"), ge=Decimal("0"))
    min_bids_count: int = Field(default=2, ge=1, le=20)

    # Per-strategy weather risk opt-out & city exclusions
    weather_risk_enabled: bool = True
    disabled_cities: list[str] = Field(default_factory=list)

    # Limit Maker specific
    max_limit_price: Decimal = Field(default=Decimal("0.985"), gt=Decimal("0"), lt=Decimal("1"))
    tick_step_mode: TickStepMode = "auto"
    post_only: bool = True
    strict_maker: bool = True
    limit_timeout_seconds: int = Field(default=60, ge=0, le=3600)
    cancel_on_invalidation: bool = True
    min_bid2_price_enabled: bool = True
    min_bid2_price: Decimal = Field(default=Decimal("0.85"), ge=Decimal("0"), lt=Decimal("1"))
    min_bid2_support: Decimal = Field(default=Decimal("0.85"), ge=Decimal("0"), lt=Decimal("1"))
    min_bid2_depth_usdc: Decimal = Field(default=Decimal("0"), ge=Decimal("0"))
    reprice_policy: RepricePolicy = "cancel_and_cooldown"

    # Elimination-tier Buy NO (works on BOTH highest & lowest markets!)
    no_max_price: Decimal = Field(default=Decimal("0.99"), gt=Decimal("0"), lt=Decimal("1"))
    # Fail-closed: refuse to enter on Open-Meteo NWP evidence when station METAR is missing/stale.
    # Only an irreversible METAR elimination may authorize a NO entry (default ON).
    require_fresh_metar: bool = True
    # Require daily peak/trough timing gate before entering Buy NO (default ON; target-date gate still enforced when OFF).
    require_peak_passed: bool = True

    # Fast Reaction / Flash Dislocation specific
    fast_trigger_price: Decimal = Field(default=Decimal("0.80"), gt=Decimal("0"), lt=Decimal("1"))
    fast_max_price_release: Decimal = Field(
        default=Decimal("0.99"), gt=Decimal("0"), le=Decimal("1")
    )
    fast_timeout_release_seconds: int = Field(default=300, ge=5, le=86400)
    flash_window_seconds: float = Field(default=1.0, ge=0.2, le=600.0)
    flash_drop_threshold: Decimal = Field(
        default=Decimal("0.50"), ge=Decimal("0.01"), lt=Decimal("0.95")
    )
    flash_target_side: FlashTargetSide = "BUY_NO"
    fast_no_max_price: Decimal = Field(default=Decimal("0.40"), gt=Decimal("0"), lt=Decimal("1"))
    fast_yes_min_price: Decimal = Field(default=Decimal("0.15"), gt=Decimal("0"), lt=Decimal("1"))
    fast_yes_max_price: Decimal = Field(default=Decimal("0.45"), gt=Decimal("0"), lt=Decimal("1"))
    rebound_confirm_seconds: float = Field(default=1.0, ge=0.0, le=30.0)
    rebound_min_rise: Decimal = Field(default=Decimal("0"), ge=Decimal("0"), lt=Decimal("0.90"))
    rebound_watch_timeout_seconds: float = Field(default=60.0, ge=1.0, le=600.0)
    rebound_max_spread: Decimal = Field(default=Decimal("0"), ge=Decimal("0"), lt=Decimal("1"))
    rebound_min_bid_depth_usdc: Decimal = Field(default=Decimal("0"), ge=Decimal("0"))
    rebound_rival_max_bid: Decimal = Field(default=Decimal("0"), ge=Decimal("0"), lt=Decimal("1"))
    rebound_require_fresh_metar: bool = False
    rebound_upper_temp_buffer_c: Decimal = Field(
        default=Decimal("0"), ge=Decimal("0"), le=Decimal("5")
    )
    rebound_allow_post_peak_in_bucket: bool = False
    safety_weather_check: bool = True
    safety_peak_time_check: bool = True
    safety_temp_gap: Decimal = Field(default=Decimal("1.0"), ge=Decimal("0"), le=Decimal("10"))

    # High-Temp Reversal Hunter (Type A upward breakout)
    observe_only: bool = False
    reversal_target_mode: ReversalTargetMode = "buy_consensus_no"
    reversal_min_score: int = Field(default=45, ge=10, le=100)
    reversal_consensus_min_bid: Decimal = Field(
        default=Decimal("0.80"), ge=Decimal("0.50"), lt=Decimal("1")
    )
    reversal_consensus_max_bid: Decimal = Field(
        default=Decimal("0.96"), gt=Decimal("0.50"), lt=Decimal("1")
    )
    reversal_min_entry_price: Decimal = Field(
        default=Decimal("0.02"), gt=Decimal("0"), lt=Decimal("0.50")
    )
    reversal_max_entry_price: Decimal = Field(
        default=Decimal("0.22"), gt=Decimal("0"), le=Decimal("0.50")
    )
    reversal_hard_max_gap_c: Decimal = Field(
        default=Decimal("2.2"), gt=Decimal("0"), le=Decimal("6")
    )
    reversal_peak_buffer_hours: Decimal = Field(
        default=Decimal("0.5"), ge=Decimal("-2"), le=Decimal("4")
    )
    reversal_auto_exit_enabled: bool = True
    reversal_take_profit_multiple: Decimal = Field(
        default=Decimal("2.5"), ge=Decimal("1.2"), le=Decimal("20")
    )
    reversal_time_stop_hours: Decimal = Field(
        default=Decimal("1.0"), ge=Decimal("0.25"), le=Decimal("6")
    )

    @field_validator("reprice_policy", mode="before")
    @classmethod
    def _normalize_reprice_policy(cls, v: Any) -> Any:
        if isinstance(v, str) and v in _LEGACY_REPRICE_MAP:
            return _LEGACY_REPRICE_MAP[v]
        return v

    @model_validator(mode="before")
    @classmethod
    def _sync_compat_fields(cls, data: Any) -> Any:
        if isinstance(data, dict):
            d = dict(data)
            if "strict_maker" in d and "post_only" not in d:
                d["post_only"] = d["strict_maker"]
            elif "post_only" in d and "strict_maker" not in d:
                d["strict_maker"] = d["post_only"]
            if "min_bid2_price" in d and "min_bid2_support" not in d:
                d["min_bid2_support"] = d["min_bid2_price"]
            elif "min_bid2_support" in d and "min_bid2_price" not in d:
                d["min_bid2_price"] = d["min_bid2_support"]
            if "max_limit_price" not in d and d.get("strategy_type") == "tail_limit_maker" and "max_price" in d:
                d["max_limit_price"] = d["max_price"]
            return d
        return data

    @model_validator(mode="after")
    def _check_bounds(self) -> StrategyConfig:
        if self.min_price > self.max_price:
            raise ValueError("min_price must be <= max_price")
        if self.min_spread > self.max_spread:
            raise ValueError("min_spread must be <= max_spread")
        if self.fast_yes_min_price > self.fast_yes_max_price:
            raise ValueError("fast_yes_min_price must be <= fast_yes_max_price")
        if self.fast_trigger_price >= self.fast_max_price_release:
            raise ValueError("fast_trigger_price must be < fast_max_price_release")
        if self.reversal_consensus_min_bid > self.reversal_consensus_max_bid:
            raise ValueError("reversal_consensus_min_bid must be <= reversal_consensus_max_bid")
        if self.reversal_min_entry_price > self.reversal_max_entry_price:
            raise ValueError("reversal_min_entry_price must be <= reversal_max_entry_price")
        # Elimination-tier Buy NO filters on the YES ask and hard-requires ask < 0.50 (low_temp_eliminator).
        # Any band outside (0, 0.50] makes cond_price permanently unsatisfiable -> strategy silently never fires.
        if self.strategy_type == "low_temp_no":
            if self.min_price >= Decimal("0.50") or self.max_price > Decimal("0.50"):
                raise ValueError(
                    "low_temp_no 用 YES 卖一价过滤且硬性要求 < 0.50；"
                    "min_price/max_price 必须落在 (0, 0.50]（典型 0.001 / 0.10），否则策略永不触发"
                )
            if self.no_max_price < Decimal("0.50"):
                raise ValueError(
                    "low_temp_no 要求 NO 买价 >= 0.50 且 <= no_max_price；no_max_price 必须 >= 0.50"
                )
        self.post_only = self.strict_maker
        self.min_bid2_support = self.min_bid2_price
        return self


class StrategyUpdate(BaseModel):
    """Partial update payload validated against full StrategyConfig invariants."""

    name: str | None = Field(default=None, min_length=1, max_length=80)
    strategy_type: StrategyType | None = None
    enabled: bool | None = None
    market_category: Literal["highest", "lowest", "both"] | None = None
    order_size_mode: OrderSizeMode | None = None
    order_amount_usdc: Decimal | None = Field(default=None, ge=Decimal("1"), le=Decimal("5000"))
    order_shares: Decimal | None = Field(default=None, ge=Decimal("1"), le=Decimal("50000"))
    min_price: Decimal | None = Field(default=None, gt=Decimal("0"), lt=Decimal("1"))
    max_price: Decimal | None = Field(default=None, gt=Decimal("0"), lt=Decimal("1"))
    min_spread: Decimal | None = Field(default=None, ge=Decimal("0"), lt=Decimal("1"))
    max_spread: Decimal | None = Field(default=None, ge=Decimal("0"), lt=Decimal("1"))
    min_ask_depth_usdc: Decimal | None = Field(default=None, ge=Decimal("0"))
    min_bid_depth_usdc: Decimal | None = Field(default=None, ge=Decimal("0"))
    min_bid_price_enabled: bool | None = None
    min_bid_price: Decimal | None = Field(default=None, ge=Decimal("0"), lt=Decimal("1"))
    min_net_ev_per_usdc: Decimal | None = Field(default=None, ge=Decimal("-0.5"), le=Decimal("1"))
    sustain_seconds: int | None = Field(default=None, ge=0, le=86400)
    duty_cycle_ratio: Decimal | None = Field(default=None, ge=Decimal("0.5"), le=Decimal("1.0"))
    taker_order_type: TakerOrderType | None = None
    bid_solidity_enabled: bool | None = None
    max_bid_gap: Decimal | None = Field(default=None, ge=Decimal("0"), lt=Decimal("1"))
    min_bid2_entry_price: Decimal | None = Field(default=None, ge=Decimal("0"), lt=Decimal("1"))
    min_bid_total_depth_usdc: Decimal | None = Field(default=None, ge=Decimal("0"))
    min_bids_count: int | None = Field(default=None, ge=1, le=20)
    weather_risk_enabled: bool | None = None
    disabled_cities: list[str] | None = None
    max_limit_price: Decimal | None = Field(default=None, gt=Decimal("0"), lt=Decimal("1"))
    tick_step_mode: TickStepMode | None = None
    post_only: bool | None = None
    strict_maker: bool | None = None
    limit_timeout_seconds: int | None = Field(default=None, ge=0, le=3600)
    cancel_on_invalidation: bool | None = None
    min_bid2_price_enabled: bool | None = None
    min_bid2_price: Decimal | None = Field(default=None, ge=Decimal("0"), lt=Decimal("1"))
    min_bid2_support: Decimal | None = Field(default=None, ge=Decimal("0"), lt=Decimal("1"))
    min_bid2_depth_usdc: Decimal | None = Field(default=None, ge=Decimal("0"))
    reprice_policy: RepricePolicy | None = None
    no_max_price: Decimal | None = Field(default=None, gt=Decimal("0"), lt=Decimal("1"))
    require_fresh_metar: bool | None = None
    require_peak_passed: bool | None = None
    fast_trigger_price: Decimal | None = Field(default=None, gt=Decimal("0"), lt=Decimal("1"))
    fast_max_price_release: Decimal | None = Field(default=None, gt=Decimal("0"), le=Decimal("1"))
    fast_timeout_release_seconds: int | None = Field(default=None, ge=5, le=86400)
    flash_window_seconds: float | None = Field(default=None, ge=0.2, le=600.0)
    flash_drop_threshold: Decimal | None = Field(default=None, ge=Decimal("0.01"), lt=Decimal("0.95"))
    flash_target_side: FlashTargetSide | None = None
    fast_no_max_price: Decimal | None = Field(default=None, gt=Decimal("0"), lt=Decimal("1"))
    fast_yes_min_price: Decimal | None = Field(default=None, gt=Decimal("0"), lt=Decimal("1"))
    fast_yes_max_price: Decimal | None = Field(default=None, gt=Decimal("0"), lt=Decimal("1"))
    rebound_confirm_seconds: float | None = Field(default=None, ge=0.0, le=30.0)
    rebound_min_rise: Decimal | None = Field(default=None, ge=Decimal("0"), lt=Decimal("0.90"))
    rebound_watch_timeout_seconds: float | None = Field(default=None, ge=1.0, le=600.0)
    rebound_max_spread: Decimal | None = Field(default=None, ge=Decimal("0"), lt=Decimal("1"))
    rebound_min_bid_depth_usdc: Decimal | None = Field(default=None, ge=Decimal("0"))
    rebound_rival_max_bid: Decimal | None = Field(default=None, ge=Decimal("0"), lt=Decimal("1"))
    rebound_require_fresh_metar: bool | None = None
    rebound_upper_temp_buffer_c: Decimal | None = Field(
        default=None, ge=Decimal("0"), le=Decimal("5")
    )
    rebound_allow_post_peak_in_bucket: bool | None = None
    safety_weather_check: bool | None = None
    safety_peak_time_check: bool | None = None
    safety_temp_gap: Decimal | None = Field(default=None, ge=Decimal("0"), le=Decimal("10"))

    observe_only: bool | None = None
    reversal_target_mode: ReversalTargetMode | None = None
    reversal_min_score: int | None = Field(default=None, ge=10, le=100)
    reversal_consensus_min_bid: Decimal | None = Field(
        default=None, ge=Decimal("0.50"), lt=Decimal("1")
    )
    reversal_consensus_max_bid: Decimal | None = Field(
        default=None, gt=Decimal("0.50"), lt=Decimal("1")
    )
    reversal_min_entry_price: Decimal | None = Field(
        default=None, gt=Decimal("0"), lt=Decimal("0.50")
    )
    reversal_max_entry_price: Decimal | None = Field(
        default=None, gt=Decimal("0"), le=Decimal("0.50")
    )
    reversal_hard_max_gap_c: Decimal | None = Field(
        default=None, gt=Decimal("0"), le=Decimal("6")
    )
    reversal_peak_buffer_hours: Decimal | None = Field(
        default=None, ge=Decimal("-2"), le=Decimal("4")
    )
    reversal_auto_exit_enabled: bool | None = None
    reversal_take_profit_multiple: Decimal | None = Field(
        default=None, ge=Decimal("1.2"), le=Decimal("20")
    )
    reversal_time_stop_hours: Decimal | None = Field(
        default=None, ge=Decimal("0.25"), le=Decimal("6")
    )

    @field_validator("reprice_policy", mode="before")
    @classmethod
    def _normalize_reprice_policy(cls, v: Any) -> Any:
        if isinstance(v, str) and v in _LEGACY_REPRICE_MAP:
            return _LEGACY_REPRICE_MAP[v]
        return v
