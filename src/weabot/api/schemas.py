"""Typed API request/response schemas."""

from __future__ import annotations

from decimal import Decimal
from typing import Literal

from pydantic import BaseModel, Field, field_validator, model_validator

from ..config import (
    CityOverride,
    PeakCheckMode,
    ReflowTriggerMode,
    SustainTimerMode,
    WeatherRiskAction,
    validate_ai_base_url,
    validate_proxy_url,
)


class AuthVerifyRequest(BaseModel):
    token: str = ""


class BotStartRequest(BaseModel):
    clear_emergency_halt: bool = False


class ManualBuyRequest(BaseModel):
    event_id: str = Field(min_length=1)
    market_id: str = Field(min_length=1)
    outcome: Literal["YES", "NO"] = "YES"
    amount_usdc: Decimal = Field(default=Decimal("5"), ge=Decimal("1"), le=Decimal("5000"))


class FastReactionToggleRequest(BaseModel):
    enabled: bool


class CityToggleRequest(BaseModel):
    city: str = Field(min_length=1)
    enabled: bool


class CityBulkToggleRequest(BaseModel):
    cities: list[str] = Field(default_factory=list)
    enabled: bool


class CityConfigUpdateRequest(BaseModel):
    enabled: bool = True
    daily_cap_usdc: Decimal | None = Field(default=None, ge=Decimal("0"))
    peak_hour: int | None = Field(default=None, ge=0, le=23)
    trough_hour: int | None = Field(default=None, ge=0, le=23)
    foehn_sector_start_deg: int | None = Field(default=None, ge=0, le=360)
    foehn_sector_end_deg: int | None = Field(default=None, ge=0, le=360)
    is_coastal_override: bool | None = None

    @model_validator(mode="after")
    def _validate_foehn_sector_pair(self) -> CityConfigUpdateRequest:
        if (self.foehn_sector_start_deg is None) != (self.foehn_sector_end_deg is None):
            raise ValueError(
                "foehn_sector_start_deg and foehn_sector_end_deg must both be provided or both omitted"
            )
        return self


class AiTestRequest(BaseModel):
    base_url: str | None = None
    api_key: str | None = None
    model: str | None = None
    timeout_seconds: float | None = Field(default=None, ge=1.0, le=30.0)

    @field_validator("base_url")
    @classmethod
    def _validate_base_url(cls, v: str | None) -> str | None:
        return validate_ai_base_url(v)


class RuntimeSettingsUpdate(BaseModel):
    allow_multi_strategy_same_side: bool | None = None
    default_city_daily_cap_usdc: Decimal | None = Field(default=None, ge=Decimal("1"))
    default_target_cap_usdc: Decimal | None = Field(default=None, ge=Decimal("1"))
    low_default_target_cap_usdc: Decimal | None = Field(default=None, ge=Decimal("1"))
    max_slippage: Decimal | None = Field(default=None, ge=Decimal("0"), le=Decimal("0.1"))
    scan_interval_seconds: float | None = Field(default=None, ge=1.0, le=60.0)
    catalog_sync_seconds: float | None = Field(default=None, ge=30.0, le=900.0)
    forecast_sync_seconds: float | None = Field(default=None, ge=120.0, le=3600.0)

    # High-temp peak & weather/timing risk
    peak_default_hour: int | None = Field(default=None, ge=0, le=23)
    peak_check_mode: PeakCheckMode | None = None
    peak_tolerance_deg: Decimal | None = Field(default=None, ge=Decimal("0"), le=Decimal("5"))
    weather_risk_enabled: bool | None = None
    weather_risk_action: WeatherRiskAction | None = None
    weather_risk_max_amount: Decimal | None = Field(default=None, ge=Decimal("1"))
    weather_risk_trigger_rain: bool | None = None
    weather_risk_trigger_unstable: bool | None = None
    weather_risk_prob_threshold: int | None = Field(default=None, ge=0, le=100)
    weather_risk_restrict_no: bool | None = None
    weather_timing_risk_enabled: bool | None = None
    weather_timing_delay_minutes: int | None = Field(default=None, ge=0, le=360)
    weather_timing_buffer_minutes: int | None = Field(default=None, ge=0, le=360)

    # Low-temp trough, cold-front & weather/timing risk
    trough_default_hour: int | None = Field(default=None, ge=0, le=23)
    trough_check_mode: PeakCheckMode | None = None
    trough_tolerance_deg: Decimal | None = Field(default=None, ge=Decimal("0"), le=Decimal("5"))
    low_temp_cold_front_guard: bool | None = None
    low_temp_cold_front_margin_deg: Decimal | None = Field(default=None, ge=Decimal("0"), le=Decimal("5"))
    low_weather_risk_enabled: bool | None = None
    low_weather_risk_action: WeatherRiskAction | None = None
    low_weather_risk_max_amount: Decimal | None = Field(default=None, ge=Decimal("1"))
    low_weather_risk_trigger_rain: bool | None = None
    low_weather_risk_trigger_unstable: bool | None = None
    low_weather_risk_prob_threshold: int | None = Field(default=None, ge=0, le=100)
    low_weather_risk_restrict_no: bool | None = None
    low_weather_timing_risk_enabled: bool | None = None
    low_weather_timing_sunset_delay_minutes: int | None = Field(default=None, ge=0, le=360)

    # Fast reaction
    fast_reaction_enabled: bool | None = None

    # Capital reflow
    reflow_enabled: bool | None = None
    reflow_target_price: Decimal | None = Field(
        default=None, ge=Decimal("0.50"), le=Decimal("1.0")
    )
    reflow_min_bid: Decimal | None = Field(
        default=None, ge=Decimal("0.50"), le=Decimal("1.0")
    )
    reflow_trigger_mode: ReflowTriggerMode | None = None
    reflow_interval_hours: float | None = Field(default=None, ge=0.1, le=24.0)
    reflow_low_balance_threshold: Decimal | None = Field(default=None, ge=Decimal("0"))
    reflow_cooldown_seconds: int | None = Field(default=None, ge=60, le=86400)
    reflow_order_type: Literal["IOC", "FOK"] | None = None

    # Optional advanced enhancements
    metar_hard_gate_enabled: bool | None = None
    metar_breach_guard_enabled: bool | None = None
    sustain_timer_mode: SustainTimerMode | None = None
    guardian_enabled: bool | None = None
    stop_loss_temp_buffer_c: Decimal | None = Field(default=None, ge=Decimal("0"))
    stop_loss_higher_bid_trigger: Decimal | None = Field(
        default=None, gt=Decimal("0.05"), lt=Decimal("0.99")
    )
    stop_loss_price_ratio: Decimal | None = Field(
        default=None, gt=Decimal("0.1"), lt=Decimal("0.99")
    )

    # NEX daily maintenance window guard
    nex_maintenance_guard_enabled: bool | None = None
    nex_maintenance_utc_hour: int | None = Field(default=None, ge=0, le=23)
    nex_maintenance_utc_minute: int | None = Field(default=None, ge=0, le=59)
    nex_maintenance_pre_cancel_minutes: int | None = Field(default=None, ge=0, le=60)
    nex_maintenance_duration_minutes: int | None = Field(default=None, ge=5, le=180)

    # Proxy overrides
    proxy_enabled: bool | None = None
    proxy_url: str | None = None
    proxy_polymarket: bool | None = None
    proxy_weather: bool | None = None
    proxy_ai: bool | None = None
    reset_proxy_to_env: bool = False

    # AI runtime overrides
    ai_weather_eval_enabled: bool | None = None
    ai_base_url: str | None = None
    ai_model: str | None = None
    ai_timeout_seconds: float | None = Field(default=None, ge=1.0, le=30.0)
    ai_api_key: str | None = None

    city_overrides: dict[str, CityOverride] | None = None

    @field_validator("proxy_url")
    @classmethod
    def _validate_proxy_url(cls, v: str | None) -> str | None:
        return validate_proxy_url(v)

    @field_validator("ai_base_url")
    @classmethod
    def _validate_ai_base_url(cls, v: str | None) -> str | None:
        return validate_ai_base_url(v)


class ProxyTestRequest(BaseModel):
    target: Literal["gamma", "clob", "noaa", "open_meteo"] = "noaa"


class SystemUpdateRequest(BaseModel):
    restart: bool = True
    install_deps: bool = True
    build_frontend: bool = True
    force: bool = False
    stash_local: bool = True


class SystemRestartRequest(BaseModel):
    delay: float = Field(default=1.5, ge=0.5, le=10.0)
