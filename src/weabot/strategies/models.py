"""Strict Pydantic models for trading strategies."""

from __future__ import annotations

from decimal import Decimal
from typing import Literal
from uuid import uuid4

from pydantic import BaseModel, Field, model_validator

StrategyType = Literal[
    "tail_market_taker",
    "tail_limit_maker",
    "low_temp_no",
    "flash_dislocation",
]
TakerOrderType = Literal["IOC", "FOK"]
RepricePolicy = Literal["CANCEL_ONLY", "REPRICE_BEST_BID"]


class StrategyConfig(BaseModel):
    """Strictly validated strategy configuration (rejects unknown strategy_type)."""

    id: str = Field(default_factory=lambda: f"strat_{uuid4().hex[:10]}")
    name: str = Field(min_length=1, max_length=80)
    strategy_type: StrategyType
    enabled: bool = True
    market_category: Literal["highest", "lowest", "both"] = "highest"
    order_amount_usdc: Decimal = Field(default=Decimal("5"), ge=Decimal("1"), le=Decimal("5000"))

    # Tail / Maker / Low-temp parameters
    min_price: Decimal = Field(default=Decimal("0.96"), gt=Decimal("0"), lt=Decimal("1"))
    max_price: Decimal = Field(default=Decimal("0.99"), gt=Decimal("0"), lt=Decimal("1"))
    max_spread: Decimal = Field(default=Decimal("0.02"), ge=Decimal("0"), lt=Decimal("1"))
    min_ask_depth_usdc: Decimal = Field(default=Decimal("5"), ge=Decimal("0"))
    min_bid_depth_usdc: Decimal = Field(default=Decimal("10"), ge=Decimal("0"))
    min_net_ev_per_usdc: Decimal = Field(default=Decimal("0.002"), ge=Decimal("-0.5"), le=Decimal("1"))
    sustain_seconds: int = Field(default=900, ge=0, le=86400)
    duty_cycle_ratio: Decimal = Field(default=Decimal("0.95"), ge=Decimal("0.5"), le=Decimal("1.0"))
    taker_order_type: TakerOrderType = "IOC"

    # Limit Maker specific
    post_only: bool = True
    limit_timeout_seconds: int = Field(default=60, ge=10, le=3600)
    min_bid2_support: Decimal = Field(default=Decimal("0.93"), ge=Decimal("0"), lt=Decimal("1"))
    min_bid2_depth_usdc: Decimal = Field(default=Decimal("5"), ge=Decimal("0"))
    reprice_policy: RepricePolicy = "REPRICE_BEST_BID"

    # Flash Dislocation specific
    flash_window_seconds: float = Field(default=2.0, ge=0.2, le=30.0)
    flash_drop_threshold: Decimal = Field(default=Decimal("0.18"), gt=Decimal("0.02"), lt=Decimal("0.95"))
    flash_target_side: Literal["BUY_NO", "BUY_YES", "BOTH"] = "BOTH"

    @model_validator(mode="after")
    def _check_bounds(self) -> StrategyConfig:
        if self.min_price > self.max_price:
            raise ValueError("min_price must be <= max_price")
        if self.strategy_type == "low_temp_no" and self.market_category == "highest":
            self.market_category = "lowest"
        return self


class StrategyUpdate(BaseModel):
    """Partial update payload validated against full StrategyConfig invariants."""

    name: str | None = Field(default=None, min_length=1, max_length=80)
    strategy_type: StrategyType | None = None
    enabled: bool | None = None
    market_category: Literal["highest", "lowest", "both"] | None = None
    order_amount_usdc: Decimal | None = Field(default=None, ge=Decimal("1"), le=Decimal("5000"))
    min_price: Decimal | None = Field(default=None, gt=Decimal("0"), lt=Decimal("1"))
    max_price: Decimal | None = Field(default=None, gt=Decimal("0"), lt=Decimal("1"))
    max_spread: Decimal | None = Field(default=None, ge=Decimal("0"), lt=Decimal("1"))
    min_ask_depth_usdc: Decimal | None = Field(default=None, ge=Decimal("0"))
    min_bid_depth_usdc: Decimal | None = Field(default=None, ge=Decimal("0"))
    min_net_ev_per_usdc: Decimal | None = Field(default=None, ge=Decimal("-0.5"), le=Decimal("1"))
    sustain_seconds: int | None = Field(default=None, ge=0, le=86400)
    duty_cycle_ratio: Decimal | None = Field(default=None, ge=Decimal("0.5"), le=Decimal("1.0"))
    taker_order_type: TakerOrderType | None = None
    post_only: bool | None = None
    limit_timeout_seconds: int | None = Field(default=None, ge=10, le=3600)
    min_bid2_support: Decimal | None = Field(default=None, ge=Decimal("0"), lt=Decimal("1"))
    min_bid2_depth_usdc: Decimal | None = Field(default=None, ge=Decimal("0"))
    reprice_policy: RepricePolicy | None = None
    flash_window_seconds: float | None = Field(default=None, ge=0.2, le=30.0)
    flash_drop_threshold: Decimal | None = Field(default=None, gt=Decimal("0.02"), lt=Decimal("0.95"))
    flash_target_side: Literal["BUY_NO", "BUY_YES", "BOTH"] | None = None
