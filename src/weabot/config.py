"""Environment (read-only secrets) and operator runtime configuration."""

from __future__ import annotations

import json
import os
import threading
from decimal import Decimal
from pathlib import Path
from typing import Any, Literal
from urllib.parse import urlparse

from dotenv import load_dotenv
from pydantic import BaseModel, Field, SecretStr, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

_ALLOWED_PROXY_SCHEMES = {"http", "https", "socks5", "socks5h"}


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

    weabot_data_dir: Path = Field(default=Path("./data"), alias="WEABOT_DATA_DIR")
    weabot_log_dir: Path = Field(default=Path("./logs"), alias="WEABOT_LOG_DIR")

    polymarket_private_key: SecretStr = Field(default=SecretStr(""), alias="POLYMARKET_PRIVATE_KEY")
    polymarket_funder_address: str = Field(default="", alias="POLYMARKET_FUNDER_ADDRESS")
    polymarket_signature_type: int = Field(default=2, alias="POLYMARKET_SIGNATURE_TYPE")
    polygon_rpc_urls: str = Field(
        default="https://polygon-rpc.com,https://rpc.ankr.com/polygon",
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

    @field_validator("polymarket_signature_type")
    @classmethod
    def _validate_sig_type(cls, v: int) -> int:
        if v not in (0, 1, 2, 3):
            raise ValueError("POLYMARKET_SIGNATURE_TYPE must be 0, 1, 2, or 3")
        return v

    @property
    def rpc_urls(self) -> list[str]:
        return [u.strip() for u in self.polygon_rpc_urls.split(",") if u.strip()]

    @property
    def allowed_origins(self) -> list[str]:
        return [o.strip() for o in self.api_allowed_origins.split(",") if o.strip()]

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


class RuntimeSettings(BaseModel):
    """Non-secret operator settings persisted in data/runtime_config.json."""

    allow_multi_strategy_same_side: bool = False
    default_city_daily_cap_usdc: Decimal = Field(default=Decimal("30"), ge=Decimal("1"))
    default_target_cap_usdc: Decimal = Field(default=Decimal("15"), ge=Decimal("1"))
    scan_interval_seconds: float = Field(default=5.0, ge=1.0, le=60.0)
    catalog_sync_seconds: float = Field(default=120.0, ge=30.0, le=900.0)
    forecast_sync_seconds: float = Field(default=900.0, ge=120.0, le=3600.0)

    guardian_enabled: bool = True
    stop_loss_temp_buffer_c: Decimal = Field(default=Decimal("0.3"), ge=Decimal("0"))
    stop_loss_higher_bid_trigger: Decimal = Field(
        default=Decimal("0.45"), gt=Decimal("0.05"), lt=Decimal("0.99")
    )
    stop_loss_price_ratio: Decimal = Field(
        default=Decimal("0.82"), gt=Decimal("0.1"), lt=Decimal("0.99")
    )
    reflow_enabled: bool = True
    reflow_min_bid: Decimal = Field(
        default=Decimal("0.998"), ge=Decimal("0.95"), le=Decimal("0.999")
    )

    # Optional runtime proxy overrides (None = inherit from .env)
    proxy_enabled: bool | None = None
    proxy_url: str | None = None
    proxy_polymarket: bool | None = None
    proxy_weather: bool | None = None
    proxy_ai: bool | None = None

    city_overrides: dict[str, CityOverride] = Field(default_factory=dict)

    @field_validator("proxy_url")
    @classmethod
    def _validate_proxy_url(cls, v: str | None) -> str | None:
        return validate_proxy_url(v)


class RuntimeConfigStore:
    """Thread-safe atomic JSON store for RuntimeSettings."""

    def __init__(self, path: Path, initial: RuntimeSettings | None = None):
        self._path = path
        self._lock = threading.RLock()
        self._settings = initial or RuntimeSettings()
        self._load_or_init()

    def _load_or_init(self) -> None:
        with self._lock:
            self._path.parent.mkdir(parents=True, exist_ok=True)
            if self._path.exists():
                raw = json.loads(self._path.read_text(encoding="utf-8"))
                self._settings = RuntimeSettings.model_validate(raw)
            else:
                self._persist_locked()

    def _persist_locked(self) -> None:
        self._path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self._path.with_suffix(".json.tmp")
        payload = self._settings.model_dump(mode="json")
        tmp.write_text(json.dumps(payload, indent=2, ensure_ascii=False), encoding="utf-8")
        os.replace(tmp, self._path)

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

    def replace(self, settings: RuntimeSettings) -> RuntimeSettings:
        with self._lock:
            self._settings = settings.model_copy(deep=True)
            self._persist_locked()
            return self._settings.model_copy(deep=True)


def load_env_settings(env_file: str | Path | None = ".env") -> EnvSettings:
    """Explicitly load .env before reading EnvSettings (fixes startup guard drift)."""
    if env_file and Path(env_file).exists():
        load_dotenv(dotenv_path=env_file, override=False)
    return EnvSettings(_env_file=env_file if env_file and Path(env_file).exists() else None)
