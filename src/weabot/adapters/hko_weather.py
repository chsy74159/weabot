"""Hong Kong Observatory (HKO) Open Data adapter for official Hong Kong settlement observations."""

from __future__ import annotations

import asyncio
import csv
import io
import logging
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal
from typing import Any
from zoneinfo import ZoneInfo

import httpx

from ..domain.units import ObservationReading, build_observation_reading, round_half_up_int
from .http_factory import HttpClientFactory

logger = logging.getLogger("HkoWeatherAdapter")

HKO_1MIN_TEMP_CSV_URL = (
    "https://data.weather.gov.hk/weatherAPI/hko_data/regional-weather/latest_1min_temperature.csv"
)
HKO_MAXMIN_CSV_URL = (
    "https://data.weather.gov.hk/weatherAPI/hko_data/regional-weather/latest_since_midnight_maxmin.csv"
)
HKO_RHRREAD_URL = (
    "https://data.weather.gov.hk/weatherAPI/opendata/weather.php?dataType=rhrread&lang=en"
)

_HKO_TZ = ZoneInfo("Asia/Hong_Kong")
_HKO_STATION_NAMES = {"hk observatory", "hong kong observatory"}
_HKO_POLL_TTL_SECONDS = 300.0
_HKO_RETENTION_SECONDS = 36 * 3600
_HKO_RETRYABLE_STATUS_CODES = frozenset({429, 500, 502, 503, 504})
_HKO_RETRY_BACKOFF_SECONDS: tuple[float, ...] = (0.8,)


def _format_exc(exc: BaseException) -> str:
    cause = f" (cause={exc.__cause__!r})" if getattr(exc, "__cause__", None) else ""
    return f"{type(exc).__name__}: {exc!r}{cause}"


async def _get_with_retry(client: Any, url: str, *, timeout: float = 10.0) -> Any:
    max_retries = len(_HKO_RETRY_BACKOFF_SECONDS)
    for attempt in range(max_retries + 1):
        try:
            resp = await client.get(url, timeout=timeout)
            if resp.status_code in _HKO_RETRYABLE_STATUS_CODES and attempt < max_retries:
                await asyncio.sleep(_HKO_RETRY_BACKOFF_SECONDS[attempt])
                continue
            return resp
        except (httpx.TimeoutException, httpx.TransportError):
            if attempt < max_retries:
                await asyncio.sleep(_HKO_RETRY_BACKOFF_SECONDS[attempt])
                continue
            raise
    raise RuntimeError("HKO retry loop exhausted")


@dataclass
class HkoCacheEntry:
    readings: list[ObservationReading]
    fetched_ts: float
    expires_ts: float
    last_obs_ts: int
    last_error: str = ""


def _clean_decimal(raw: str | None) -> Decimal | None:
    if raw is None:
        return None
    cleaned = raw.strip().rstrip("*").strip()
    if not cleaned or cleaned.upper() in {"N/A", "NA", "-"}:
        return None
    try:
        return Decimal(cleaned)
    except Exception:
        return None


def _parse_hko_csv_ts(raw_dt: str) -> int | None:
    cleaned = (raw_dt or "").strip()
    if len(cleaned) < 12:
        return None
    try:
        dt = datetime.strptime(cleaned[:12], "%Y%m%d%H%M").replace(tzinfo=_HKO_TZ)
        return int(dt.timestamp())
    except Exception:
        return None


def parse_hko_1min_temp_csv(csv_text: str) -> tuple[int, Decimal] | None:
    """Parse latest_1min_temperature.csv for HK Observatory -> (obs_ts, temp_c)."""
    reader = csv.reader(io.StringIO(csv_text.lstrip("\ufeff")))
    header_skipped = False
    for row in reader:
        if len(row) < 3:
            continue
        if not header_skipped:
            header_skipped = True
            if "date" in row[0].lower():
                continue
        station_name = row[1].strip().lower()
        if station_name not in _HKO_STATION_NAMES:
            continue
        obs_ts = _parse_hko_csv_ts(row[0])
        temp_c = _clean_decimal(row[2])
        if obs_ts is not None and temp_c is not None:
            return obs_ts, temp_c
    return None


def parse_hko_maxmin_csv(csv_text: str) -> tuple[int, Decimal | None, Decimal | None] | None:
    """Parse latest_since_midnight_maxmin.csv for HK Observatory -> (obs_ts, max_c, min_c)."""
    reader = csv.reader(io.StringIO(csv_text.lstrip("\ufeff")))
    header_skipped = False
    for row in reader:
        if len(row) < 4:
            continue
        if not header_skipped:
            header_skipped = True
            if "date" in row[0].lower():
                continue
        station_name = row[1].strip().lower()
        if station_name not in _HKO_STATION_NAMES:
            continue
        obs_ts = _parse_hko_csv_ts(row[0])
        max_c = _clean_decimal(row[2])
        min_c = _clean_decimal(row[3])
        if obs_ts is not None and (max_c is not None or min_c is not None):
            return obs_ts, max_c, min_c
    return None


def parse_hko_rhrread_json(payload: dict) -> tuple[int, Decimal] | None:
    """Fallback parser for HKO rhrread JSON -> (obs_ts, temp_c)."""
    temp_block = payload.get("temperature") or {}
    rec_time = str(temp_block.get("recordTime") or payload.get("updateTime") or "").strip()
    if not rec_time:
        return None
    try:
        obs_ts = int(datetime.fromisoformat(rec_time.replace("Z", "+00:00")).timestamp())
    except Exception:
        return None
    for item in temp_block.get("data") or []:
        if not isinstance(item, dict):
            continue
        place = str(item.get("place") or "").strip().lower()
        if place in _HKO_STATION_NAMES and item.get("value") is not None:
            val = _clean_decimal(str(item["value"]))
            if val is not None:
                return obs_ts, val
    return None


class HkoWeatherAdapter:
    """Free Hong Kong Observatory Open Data poller with rolling in-memory history."""

    def __init__(self, http_factory: HttpClientFactory):
        self._http = http_factory
        self._cache: HkoCacheEntry | None = None

    def get_cached_readings(self) -> list[ObservationReading]:
        return list(self._cache.readings) if self._cache else []

    def get_cache_entry(self) -> HkoCacheEntry | None:
        return self._cache

    def needs_refresh(self, now_ts: float) -> bool:
        if self._cache is None:
            return True
        return now_ts >= self._cache.expires_ts

    async def refresh(self, *, now_ts: float, force: bool = False) -> list[ObservationReading]:
        if not force and not self.needs_refresh(now_ts):
            return self.get_cached_readings()

        client = self._http.get("weather")
        obs_ts: int | None = None
        temp_c: Decimal | None = None
        mm_ts: int | None = None
        max_c: Decimal | None = None
        min_c: Decimal | None = None
        last_error = ""

        try:
            resp_curr = await _get_with_retry(client, HKO_1MIN_TEMP_CSV_URL, timeout=10.0)
            if resp_curr.status_code == 200:
                parsed = parse_hko_1min_temp_csv(resp_curr.text)
                if parsed is not None:
                    obs_ts, temp_c = parsed
        except Exception as e:
            last_error = f"HKO 1-min CSV error: {_format_exc(e)}"
            logger.warning(f"[HKO] {last_error}")

        try:
            resp_mm = await _get_with_retry(client, HKO_MAXMIN_CSV_URL, timeout=10.0)
            if resp_mm.status_code == 200:
                parsed_mm = parse_hko_maxmin_csv(resp_mm.text)
                if parsed_mm is not None:
                    mm_ts, max_c, min_c = parsed_mm
                    if obs_ts is None:
                        obs_ts = mm_ts
        except Exception as e:
            logger.debug(f"[HKO] Max/min CSV error: {_format_exc(e)}")

        if obs_ts is None or temp_c is None:
            try:
                resp_rhr = await _get_with_retry(client, HKO_RHRREAD_URL, timeout=10.0)
                if resp_rhr.status_code == 200:
                    parsed_rhr = parse_hko_rhrread_json(resp_rhr.json() or {})
                    if parsed_rhr is not None:
                        obs_ts, temp_c = parsed_rhr
                        last_error = ""
            except Exception as e:
                last_error = f"HKO rhrread fallback error: {_format_exc(e)}"
                logger.warning(f"[HKO] {last_error}")

        prev_readings = self._cache.readings if self._cache else []
        prev_last_ts = self._cache.last_obs_ts if self._cache else 0

        if obs_ts is None or temp_c is None:
            self._cache = HkoCacheEntry(
                readings=prev_readings,
                fetched_ts=now_ts,
                expires_ts=now_ts + 120.0,
                last_obs_ts=prev_last_ts,
                last_error=last_error or "No HK Observatory reading found",
            )
            return list(prev_readings)

        if mm_ts is None or (
            datetime.fromtimestamp(mm_ts, tz=_HKO_TZ).date()
            != datetime.fromtimestamp(obs_ts, tz=_HKO_TZ).date()
        ):
            max_c = None
            min_c = None

        daily_max_int = round_half_up_int(max_c) if max_c is not None else None
        daily_min_int = round_half_up_int(min_c) if min_c is not None else None
        dt_str = datetime.fromtimestamp(obs_ts, tz=_HKO_TZ).strftime("%Y%m%d%H%M")
        mm_suffix = ""
        if max_c is not None or min_c is not None:
            mm_suffix = f" (Max {max_c if max_c is not None else '-'}C / Min {min_c if min_c is not None else '-'}C)"
        raw_line = f"HKO {dt_str} HKT HK Observatory {temp_c}C{mm_suffix}"

        reading = build_observation_reading(
            obs_ts=obs_ts,
            reported_temp_c=temp_c,
            settlement_unit="C",
            raw_metar=raw_line,
            daily_max_settlement=daily_max_int,
            daily_min_settlement=daily_min_int,
        )

        by_ts = {
            r.obs_ts: r
            for r in prev_readings
            if (now_ts - r.obs_ts) <= _HKO_RETENTION_SECONDS
        }
        by_ts[reading.obs_ts] = reading
        merged = sorted(by_ts.values(), key=lambda r: r.obs_ts)

        self._cache = HkoCacheEntry(
            readings=merged,
            fetched_ts=now_ts,
            expires_ts=now_ts + _HKO_POLL_TTL_SECONDS,
            last_obs_ts=merged[-1].obs_ts,
            last_error="",
        )
        return list(merged)
