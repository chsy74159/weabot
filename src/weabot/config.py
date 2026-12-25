"""Environment (read-only secrets) and operator runtime configuration."""

from __future__ import annotations

import ipaddress
import json
import logging
import os
import re
import socket
import threading
from collections.abc import Callable
from decimal import Decimal
from pathlib import Path
from typing import Any, Literal
from urllib.parse import urlparse

from pydantic import BaseModel, Field, SecretStr, field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

_logger = logging.getLogger("Config")

_ALLOWED_PROXY_SCHEMES = {"http", "https", "socks5", "socks5h"}
_URL_CREDENTIALS_RE = re.compile(r"([a-zA-Z][a-zA-Z0-9+.-]*://)([^/\s]+@)")


def redact_url_credentials(url: str) -> str:
    """Strip embedded userinfo (`user:pass@` or `user@`) from URLs before logging/API exposure."""
    if not url:
        return url
    return _URL_CREDENTIALS_RE.sub(r"\1***@", url)


def _is_disallowed_ip(ip: ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
        if _is_disallowed_ip(ip.ipv4_mapped):
            return True
    return bool(
        ip.is_loopback
        or ip.is_private
        or ip.is_link_local
        or ip.is_multicast
        or ip.is_reserved
        or ip.is_unspecified
        or not ip.is_global
    )


def validate_ai_base_url(value: str | None) -> str | None:
    """Validate AI base URL syntax and block obvious SSRF targets (non-HTTPS, localhost, private IPs)."""
    if value is None:
        return None
    cleaned = value.strip()
    if not cleaned:
        return ""
    parsed = urlparse(cleaned)
    if parsed.scheme.lower() != "https":
        raise ValueError("AI Base URL must use https://")
    if parsed.username is not None or parsed.password is not None:
        raise ValueError("AI Base URL must not contain embedded credentials")
    _ = parsed.port  # raises ValueError if port is invalid
    raw_host = parsed.hostname
    if not raw_host:
        raise ValueError("AI Base URL must include a valid hostname")
    host = raw_host.strip().lower().rstrip(".")
    if not host or "%" in host:
        raise ValueError("AI Base URL contains an invalid hostname")
    if (
        host == "localhost"
        or host.endswith(".localhost")
        or host.endswith(".local")
        or host.endswith(".internal")
    ):
        raise ValueError(f"AI Base URL hostname '{host}' is not allowed")
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        pass
    else:
        if _is_disallowed_ip(ip):
            raise ValueError(f"AI Base URL IP '{host}' is not a global routable address")
    return cleaned


def assert_safe_ai_url(url: str) -> str:
    """Perform static URL validation plus DNS resolution SSRF check (fail closed)."""
    validated = validate_ai_base_url(url)
    if not validated:
        raise ValueError("AI Base URL must not be empty")
    parsed = urlparse(validated)
    host = (parsed.hostname or "").strip().lower().rstrip(".")
    port = parsed.port or 443
    try:
        ip: ipaddress.IPv4Address | ipaddress.IPv6Address | None = ipaddress.ip_address(host)
    except ValueError:
        ip = None

    if ip is not None:
        if _is_disallowed_ip(ip):
            raise ValueError(f"AI Base URL IP '{host}' is not a global routable address")
        return validated

    try:
        infos = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    except OSError as exc:
        raise ValueError(f"Failed to resolve AI host '{host}': {exc}") from exc
    if not infos:
        raise ValueError(f"DNS returned no addresses for AI host '{host}'")
    for info in infos:
        addr_raw = str(info[4][0]).split("%", 1)[0]
        try:
            resolved_ip = ipaddress.ip_address(addr_raw)
        except ValueError as exc:
            raise ValueError(f"Invalid resolved IP '{addr_raw}' for AI host '{host}'") from exc
        if _is_disallowed_ip(resolved_ip):
            raise ValueError(
                f"AI host '{host}' resolved to disallowed non-global IP '{resolved_ip}'"
            )
    return validated


def validate_proxy_url(value: str | None) -> str | None:
    if value is None:
        return None
    cleaned = value.strip()
    if not cleaned:
        return ""
    parsed = urlparse(cleaned)
    if parsed.scheme.lower() not in _ALLOWED_PROXY_SCHEMES or not parsed.hostname:
        raise ValueError(
            "Proxy URL must use http://, https://, socks5://, or socks5h:// with a valid host"
        )
    return cleaned


class EnvSettings(BaseSettings):
    """Read-only configuration loaded exclusively from environment / .env."""

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
        case_sensitive=False,
    )

    host: str = Field(default="127.0.0.1", alias="HOST")
    port: int = Field(default=8001, alias="PORT")
    api_auth_token: SecretStr = Field(default=SecretStr(""), alias="API_AUTH_TOKEN")
    allow_insecure_remote: bool = Field(default=False, alias="ALLOW_INSECURE_REMOTE")
    api_allowed_origins: str = Field(default="", alias="API_ALLOWED_ORIGINS")
    trusted_proxy_cidrs: str = Field(default="127.0.0.1/32,::1/128", alias="TRUSTED_PROXY_CIDRS")
    restart_mode: Literal["auto", "exit"] = Field(default="auto", alias="RESTART_MODE")

    weabot_data_dir: Path = Field(default=Path("./data"), alias="WEABOT_DATA_DIR")
    weabot_log_dir: Path = Field(default=Path("./logs"), alias="WEABOT_LOG_DIR")

    polymarket_private_key: SecretStr = Field(default=SecretStr(""), alias="POLYMARKET_PRIVATE_KEY")
    polymarket_funder_address: str = Field(default="", alias="POLYMARKET_FUNDER_ADDRESS")
    polymarket_signature_type: int = Field(default=2, alias="POLYMARKET_SIGNATURE_TYPE")
    polygon_rpc_urls: str = Field(
        default="https://polygon-bor-rpc.publicnode.com,https://polygon.drpc.org,https://rpc-mainnet.matic.quiknode.pro",
        alias="POLYGON_RPC_URLS",
    )

    clob_api_key: SecretStr = Field(default=SecretStr(""), alias="CLOB_API_KEY")
    clob_api_secret: SecretStr = Field(default=SecretStr(""), alias="CLOB_API_SECRET")
    clob_api_passphrase: SecretStr = Field(default=SecretStr(""), alias="CLOB_API_PASSPHRASE")

    proxy_enabled: bool = Field(default=False, alias="PROXY_ENABLED")
    proxy_url: str = Field(default="", alias="PROXY_URL")
    proxy_polymarket: bool = Field(default=True, alias="PROXY_POLYMARKET")
    proxy_weather: bool = Field(default=False, alias="PROXY_WEATHER")
    proxy_ai: bool = Field(default=True, alias="PROXY_AI")

    ai_sentinel_enabled: bool = Field(default=False, alias="AI_SENTINEL_ENABLED")
    ai_base_url: str = Field(default="https://api.deepseek.com/v1", alias="AI_BASE_URL")
    ai_api_key: SecretStr = Field(default=SecretStr(""), alias="AI_API_KEY")
    ai_model: str = Field(default="deepseek-chat", alias="AI_MODEL")
    ai_timeout_seconds: float = Field(default=5.0, alias="AI_TIMEOUT_SECONDS")

    def model_post_init(self, __context: Any) -> None:
        from .logging_utils import register_redact_secrets

        register_redact_secrets(
            self.polymarket_private_key.get_secret_value(),
            self.clob_api_secret.get_secret_value(),
            self.clob_api_passphrase.get_secret_value(),
            self.api_auth_token.get_secret_value(),
            self.ai_api_key.get_secret_value(),
        )

    @field_validator("polymarket_signature_type")
    @classmethod
    def _validate_sig_type(cls, v: int) -> int:
        if v not in (0, 1, 2, 3):
            raise ValueError("POLYMARKET_SIGNATURE_TYPE must be 0, 1, 2, or 3")
        return v

    @field_validator("api_allowed_origins")
    @classmethod
    def _validate_allowed_origins(cls, v: str) -> str:
        origins = [o.strip() for o in v.split(",") if o.strip()]
        if "*" in origins:
            raise ValueError("API_ALLOWED_ORIGINS must not contain wildcard '*'")
        return v

    @property
    def rpc_urls(self) -> list[str]:
        return [u.strip() for u in self.polygon_rpc_urls.split(",") if u.strip()]

    @property
    def allowed_origins(self) -> list[str]:
        return [
            o.strip()
            for o in self.api_allowed_origins.split(",")
            if o.strip() and o.strip() != "*"
        ]

    @property
    def trusted_proxy_cidrs_list(self) -> list[str]:
        return [c.strip() for c in self.trusted_proxy_cidrs.split(",") if c.strip()]

    @property
    def has_private_key(self) -> bool:
        return bool(self.polymarket_private_key.get_secret_value().strip())

    @property
    def has_preconfigured_clob_creds(self) -> bool:
        return bool(
            self.clob_api_key.get_secret_value().strip()
            and self.clob_api_secret.get_secret_value().strip()
            and self.clob_api_passphrase.get_secret_value().strip()
        )

    @property
    def auth_enabled(self) -> bool:
        return bool(self.api_auth_token.get_secret_value().strip())

    @property
    def masked_funder_address(self) -> str:
        addr = self.polymarket_funder_address.strip()
        if len(addr) < 10:
            return addr or ""
        return f"{addr[:6]}...{addr[-4:]}"

    def proxy_for(self, route: Literal["polymarket", "weather", "ai"]) -> str | None:
        if not self.proxy_enabled or not self.proxy_url.strip():
            return None
        enabled = {
            "polymarket": self.proxy_polymarket,
            "weather": self.proxy_weather,
            "ai": self.proxy_ai,
        }[route]
        return self.proxy_url.strip() if enabled else None

    def env_diagnostics(self) -> dict[str, Any]:
        """Safe, read-only diagnostics summary for API / UI (never exposes secrets)."""
        return {
            "host": self.host,
            "port": self.port,
            "auth_enabled": self.auth_enabled,
            "allow_insecure_remote": self.allow_insecure_remote,
            "has_private_key": self.has_private_key,
            "masked_funder_address": self.masked_funder_address,
            "signature_type": self.polymarket_signature_type,
            "has_preconfigured_clob_creds": self.has_preconfigured_clob_creds,
            "rpc_count": len(self.rpc_urls),
            "proxy_enabled": self.proxy_enabled,
            "proxy_polymarket": self.proxy_polymarket,
            "proxy_weather": self.proxy_weather,
            "proxy_ai": self.proxy_ai,
            "ai_sentinel_enabled": self.ai_sentinel_enabled,
            "ai_model": self.ai_model,
            "has_ai_api_key": bool(self.ai_api_key.get_secret_value().strip()),
        }


class CityOverride(BaseModel):
    enabled: bool = True
    daily_cap_usdc: Decimal | None = Field(default=None, ge=Decimal("0"))
    hard_min_peak_minute: int | None = Field(default=None, ge=0, le=1439)
    hard_min_trough_minute: int | None = Field(default=None, ge=0, le=1439)
    peak_hour: int | None = Field(default=None, ge=0, le=23)
    trough_hour: int | None = Field(default=None, ge=0, le=23)
    foehn_sector_start_deg: int | None = Field(default=None, ge=0, le=360)
    foehn_sector_end_deg: int | None = Field(default=None, ge=0, le=360)
    is_coastal_override: bool | None = None

    @model_validator(mode="after")
    def _sync_hours_and_minutes(self) -> CityOverride:
        if self.peak_hour is not None and self.hard_min_peak_minute is None:
            self.hard_min_peak_minute = self.peak_hour * 60
        elif self.hard_min_peak_minute is not None and self.peak_hour is None:
            self.peak_hour = self.hard_min_peak_minute // 60
        if self.trough_hour is not None and self.hard_min_trough_minute is None:
            self.hard_min_trough_minute = self.trough_hour * 60
        elif self.hard_min_trough_minute is not None and self.trough_hour is None:
            self.trough_hour = self.hard_min_trough_minute // 60
        return self

    @model_validator(mode="after")
    def _validate_foehn_sector_pair(self) -> CityOverride:
        if (self.foehn_sector_start_deg is None) != (self.foehn_sector_end_deg is None):
            raise ValueError(
                "foehn_sector_start_deg and foehn_sector_end_deg must both be provided or both omitted"
            )
        return self


PeakCheckMode = Literal["time_or_weather", "time_and_weather", "weather_only", "time_only"]
WeatherRiskAction = Literal["prohibit", "limit_amount"]
ReflowTriggerMode = Literal["both", "interval", "low_balance"]
SustainTimerMode = Literal["debounce_8s", "duty_cycle"]


class RuntimeSettings(BaseModel):
    """Operator runtime settings persisted in data/runtime_config.json."""

    # Persisted bot run state (auto-restored on clean restart; never mutated via PUT /api/settings)
    bot_running: bool = False

    # General trading & caps (aligned with original Weatherbot defaults)
    allow_multi_strategy_same_side: bool = False
    default_city_daily_cap_usdc: Decimal = Field(default=Decimal("50"), ge=Decimal("1"))
    default_target_cap_usdc: Decimal = Field(default=Decimal("50"), ge=Decimal("1"))
    low_default_target_cap_usdc: Decimal = Field(default=Decimal("50"), ge=Decimal("1"))
    max_slippage: Decimal = Field(default=Decimal("0.01"), ge=Decimal("0"), le=Decimal("0.1"))
    scan_interval_seconds: float = Field(default=5.0, ge=1.0, le=60.0)
    catalog_sync_seconds: float = Field(default=120.0, ge=30.0, le=900.0)
    forecast_sync_seconds: float = Field(default=900.0, ge=120.0, le=3600.0)

    # High-temp peak & weather/timing risk controls (original Weatherbot baseline)
    peak_default_hour: int = Field(default=16, ge=0, le=23)
    peak_check_mode: PeakCheckMode = "time_or_weather"
    peak_tolerance_deg: Decimal = Field(default=Decimal("0.4"), ge=Decimal("0"), le=Decimal("5"))
    weather_risk_enabled: bool = False
    weather_risk_action: WeatherRiskAction = "prohibit"
    weather_risk_max_amount: Decimal = Field(default=Decimal("2.0"), ge=Decimal("1"))
    weather_risk_trigger_rain: bool = True
    weather_risk_trigger_unstable: bool = True
    weather_risk_prob_threshold: int = Field(default=50, ge=0, le=100)
    weather_risk_restrict_no: bool = False
    weather_timing_risk_enabled: bool = False
    weather_timing_delay_minutes: int = Field(default=60, ge=0, le=360)
    weather_timing_buffer_minutes: int = Field(default=60, ge=0, le=360)

    # Low-temp trough, cold-front & weather/timing risk controls
    trough_default_hour: int = Field(default=8, ge=0, le=23)
    trough_check_mode: PeakCheckMode = "time_or_weather"
    trough_tolerance_deg: Decimal = Field(default=Decimal("0.4"), ge=Decimal("0"), le=Decimal("5"))
    low_temp_cold_front_guard: bool = True
    low_temp_cold_front_margin_deg: Decimal = Field(
        default=Decimal("0.5"), ge=Decimal("0"), le=Decimal("5")
    )
    low_weather_risk_enabled: bool = False
    low_weather_risk_action: WeatherRiskAction = "prohibit"
    low_weather_risk_max_amount: Decimal = Field(default=Decimal("2.0"), ge=Decimal("1"))
    low_weather_risk_trigger_rain: bool = True
    low_weather_risk_trigger_unstable: bool = True
    low_weather_risk_prob_threshold: int = Field(default=50, ge=0, le=100)
    low_weather_risk_restrict_no: bool = False
    low_weather_timing_risk_enabled: bool = False
    low_weather_timing_sunset_delay_minutes: int = Field(default=0, ge=0, le=360)

    # Fast reaction global switch
    fast_reaction_enabled: bool = False

    # Capital reflow (original Weatherbot state machine, default OFF)
    reflow_enabled: bool = False
    reflow_target_price: Decimal = Field(
        default=Decimal("0.999"), ge=Decimal("0.50"), le=Decimal("1.0")
    )
    reflow_min_bid: Decimal = Field(
        default=Decimal("0.999"), ge=Decimal("0.50"), le=Decimal("1.0")
    )
    reflow_trigger_mode: ReflowTriggerMode = "both"
    reflow_interval_hours: float = Field(default=1.0, ge=0.1, le=24.0)
    reflow_low_balance_threshold: Decimal = Field(default=Decimal("10.0"), ge=Decimal("0"))
    reflow_cooldown_seconds: int = Field(default=1800, ge=60, le=86400)
    reflow_order_type: Literal["IOC", "FOK"] = "IOC"

    # Optional advanced enhancements from Weabot 2.0 (default OFF to match original behavior)
    metar_hard_gate_enabled: bool = False
    metar_breach_guard_enabled: bool = False
    sustain_timer_mode: SustainTimerMode = "debounce_8s"
    guardian_enabled: bool = False
    stop_loss_temp_buffer_c: Decimal = Field(default=Decimal("0.3"), ge=Decimal("0"))
    stop_loss_higher_bid_trigger: Decimal = Field(
        default=Decimal("0.45"), gt=Decimal("0.05"), lt=Decimal("0.99")
    )
    stop_loss_price_ratio: Decimal = Field(
        default=Decimal("0.82"), gt=Decimal("0.1"), lt=Decimal("0.99")
    )

    # Optional NEX daily maintenance window guard (default OFF; Polymarket NEX ~15:00 UTC 15-60m)
    nex_maintenance_guard_enabled: bool = False
    nex_maintenance_utc_hour: int = Field(default=15, ge=0, le=23)
    nex_maintenance_utc_minute: int = Field(default=0, ge=0, le=59)
    nex_maintenance_pre_cancel_minutes: int = Field(default=5, ge=0, le=60)
    nex_maintenance_duration_minutes: int = Field(default=60, ge=5, le=180)

    # Optional runtime proxy overrides (None = inherit from .env)
    proxy_enabled: bool | None = None
    proxy_url: str | None = None
    proxy_polymarket: bool | None = None
    proxy_weather: bool | None = None
    proxy_ai: bool | None = None

    # Optional runtime AI advisor overrides (None = inherit from .env)
    ai_weather_eval_enabled: bool | None = None
    ai_base_url: str | None = None
    ai_model: str | None = None
    ai_timeout_seconds: float | None = Field(default=None, ge=1.0, le=30.0)
    ai_api_key: str | None = None

    city_overrides: dict[str, CityOverride] = Field(default_factory=dict)

    @model_validator(mode="before")
    @classmethod
    def _sync_reflow_aliases(cls, data: Any) -> Any:
        if isinstance(data, dict):
            d = dict(data)
            if "reflow_target_price" in d and "reflow_min_bid" not in d:
                d["reflow_min_bid"] = d["reflow_target_price"]
            elif "reflow_min_bid" in d and "reflow_target_price" not in d:
                d["reflow_target_price"] = d["reflow_min_bid"]
            return d
        return data

    @field_validator("proxy_url")
    @classmethod
    def _validate_proxy_url(cls, v: str | None) -> str | None:
        return validate_proxy_url(v)

    @field_validator("ai_base_url")
    @classmethod
    def _validate_ai_base_url(cls, v: str | None) -> str | None:
        return validate_ai_base_url(v)

    def safe_dump_json(self) -> dict[str, Any]:
        """Serialize runtime settings for API responses with AI API key and proxy credentials masked."""
        data = self.model_dump(mode="json")
        if data.get("proxy_url"):
            data["proxy_url"] = redact_url_credentials(str(data["proxy_url"]))
        raw_key = (self.ai_api_key or "").strip()
        data["has_runtime_ai_api_key"] = bool(raw_key)
        if len(raw_key) >= 8:
            data["ai_api_key_masked"] = f"{raw_key[:4]}...{raw_key[-4:]}"
        elif raw_key:
            data["ai_api_key_masked"] = "****"
        else:
            data["ai_api_key_masked"] = ""
        data.pop("ai_api_key", None)
        return data


class RuntimeConfigStore:
    """Thread-safe atomic JSON store for RuntimeSettings."""

    def __init__(self, path: Path, initial: RuntimeSettings | None = None):
        self._path = path
        self._bak_path = path.with_name(f"{path.name}.bak")
        self._lock = threading.RLock()
        self._settings = initial or RuntimeSettings()
        self._load_or_init()

    def _load_or_init(self) -> None:
        with self._lock:
            self._path.parent.mkdir(parents=True, exist_ok=True)
            if self._path.exists():
                try:
                    raw = json.loads(self._path.read_text(encoding="utf-8"))
                    self._settings = RuntimeSettings.model_validate(raw)
                    if self._settings.ai_api_key:
                        from .logging_utils import register_redact_secrets

                        register_redact_secrets(self._settings.ai_api_key)
                    return
                except Exception as exc:
                    _logger.warning(
                        "Failed to load %s (%s); attempting .bak fallback",
                        self._path,
                        exc,
                    )
                    if self._bak_path.exists():
                        raw_bak = json.loads(self._bak_path.read_text(encoding="utf-8"))
                        self._settings = RuntimeSettings.model_validate(raw_bak)
                        self._persist_locked()
                        return
                    raise
            if self._bak_path.exists():
                try:
                    raw_bak = json.loads(self._bak_path.read_text(encoding="utf-8"))
                    self._settings = RuntimeSettings.model_validate(raw_bak)
                    self._persist_locked()
                    return
                except Exception as exc:
                    _logger.warning("Failed to load backup %s (%s)", self._bak_path, exc)
            self._persist_locked()

    def _write_atomic(self, target: Path, payload: str) -> None:
        tmp = target.with_name(f"{target.name}.tmp")
        with open(tmp, "w", encoding="utf-8") as f:
            f.write(payload)
            f.flush()
            os.fsync(f.fileno())
        if os.name != "nt":
            os.chmod(tmp, 0o600)
        os.replace(tmp, target)

    def _persist_locked(self) -> None:
        if self._settings.ai_api_key:
            from .logging_utils import register_redact_secrets

            register_redact_secrets(self._settings.ai_api_key)
        self._path.parent.mkdir(parents=True, exist_ok=True)
        payload = json.dumps(
            self._settings.model_dump(mode="json"), indent=2, ensure_ascii=False
        )
        self._write_atomic(self._path, payload)
        self._write_atomic(self._bak_path, payload)

    @property
    def settings(self) -> RuntimeSettings:
        with self._lock:
            return self._settings.model_copy(deep=True)

    def update(self, patch: dict[str, Any]) -> RuntimeSettings:
        with self._lock:
            merged = self._settings.model_dump(mode="python")
            merged.update(patch)
            validated = RuntimeSettings.model_validate(merged)
            self._settings = validated
            self._persist_locked()
            return self._settings.model_copy(deep=True)

    def mutate_city_overrides(
        self, mutator: Callable[[dict[str, CityOverride]], Any]
    ) -> RuntimeSettings:
        """Atomically read, mutate, validate, and persist city_overrides under lock."""
        with self._lock:
            merged = self._settings.model_dump(mode="python")
            overrides: dict[str, CityOverride] = {
                k: v.model_copy(deep=True) for k, v in self._settings.city_overrides.items()
            }
            res = mutator(overrides)
            if isinstance(res, dict):
                overrides = res
            merged["city_overrides"] = overrides
            validated = RuntimeSettings.model_validate(merged)
            self._settings = validated
            self._persist_locked()
            return self._settings.model_copy(deep=True)

    def replace(self, settings: RuntimeSettings) -> RuntimeSettings:
        with self._lock:
            self._settings = settings.model_copy(deep=True)
            self._persist_locked()
            return self._settings.model_copy(deep=True)


def load_env_settings(env_file: str | Path | None = ".env") -> EnvSettings:
    """Load EnvSettings directly from .env without injecting secrets into os.environ."""
    target = Path(env_file) if env_file else None
    return EnvSettings(_env_file=target if target and target.exists() else None)
