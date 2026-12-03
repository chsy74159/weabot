"""Typed API request/response schemas."""

from __future__ import annotations

from decimal import Decimal
from typing import Literal

from pydantic import BaseModel, Field, field_validator

from ..config import CityOverride, validate_proxy_url


class AuthVerifyRequest(BaseModel):
    token: str = ""


class BotStartRequest(BaseModel):
    clear_emergency_halt: bool = False


class RuntimeSettingsUpdate(BaseModel):
    allow_multi_strategy_same_side: bool | None = None
    default_city_daily_cap_usdc: Decimal | None = Field(default=None, ge=Decimal("1"))
    default_target_cap_usdc: Decimal | None = Field(default=None, ge=Decimal("1"))
    scan_interval_seconds: float | None = Field(default=None, ge=1.0, le=60.0)
    catalog_sync_seconds: float | None = Field(default=None, ge=30.0, le=900.0)
    forecast_sync_seconds: float | None = Field(default=None, ge=120.0, le=3600.0)
    guardian_enabled: bool | None = None
    stop_loss_temp_buffer_c: Decimal | None = Field(default=None, ge=Decimal("0"))
    stop_loss_higher_bid_trigger: Decimal | None = Field(
        default=None, gt=Decimal("0.05"), lt=Decimal("0.99")
    )
    stop_loss_price_ratio: Decimal | None = Field(
        default=None, gt=Decimal("0.1"), lt=Decimal("0.99")
    )
    reflow_enabled: bool | None = None
    reflow_min_bid: Decimal | None = Field(
        default=None, ge=Decimal("0.95"), le=Decimal("0.999")
    )
    proxy_enabled: bool | None = None
    proxy_url: str | None = None
    proxy_polymarket: bool | None = None
    proxy_weather: bool | None = None
    proxy_ai: bool | None = None
    reset_proxy_to_env: bool = False
    city_overrides: dict[str, CityOverride] | None = None

    @field_validator("proxy_url")
    @classmethod
    def _validate_proxy_url(cls, v: str | None) -> str | None:
        return validate_proxy_url(v)


class ProxyTestRequest(BaseModel):
    target: Literal["gamma", "clob", "noaa", "open_meteo"] = "noaa"
