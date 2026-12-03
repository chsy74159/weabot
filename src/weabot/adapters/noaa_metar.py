"""NOAA Aviation Weather Center METAR adapter + NWS precision enrichment + adaptive TTL."""

from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from typing import Any

from ..domain.stations import StationSpec
from ..domain.units import ObservationReading, build_observation_reading
from .http_factory import HttpClientFactory

logger = logging.getLogger("NoaaMetarAdapter")

AWC_METAR_URL = "https://aviationweather.gov/api/data/metar"
AWC_STATIONINFO_URL = "https://aviationweather.gov/api/data/stationinfo"
NWS_OBS_URL = "https://api.weather.gov/stations/{icao}/observations/latest"


@dataclass
class StationMetarCacheEntry:
    icao: str
    readings: list[ObservationReading]
    fetched_ts: float
    expires_ts: float
    last_obs_ts: int
    last_error: str = ""


def compute_adaptive_ttl(
    station: StationSpec,
    latest_reading: ObservationReading | None,
    is_new_report: bool,
    now_ts: float,
) -> float:
    """Compute next poll delay aligned to US ASOS (:55) or Global ICAO (:04/:34) release schedule."""
    if not is_new_report or latest_reading is None:
        return 120.0

    obs_dt = datetime.fromtimestamp(latest_reading.obs_ts, tz=timezone.utc)
    if station.schedule_type == "US_ASOS":
        if not latest_reading.is_speci and obs_dt.minute >= 45:
            target = (obs_dt + timedelta(hours=1)).replace(minute=55, second=0, microsecond=0)
        else:
            target = obs_dt.replace(minute=55, second=0, microsecond=0)
            if target.timestamp() <= latest_reading.obs_ts:
                target = (obs_dt + timedelta(hours=1)).replace(minute=55, second=0, microsecond=0)
        ttl = target.timestamp() - now_ts
        return max(120.0, min(3700.0, ttl))

    # Global ICAO: half-hourly :00/:30 with ~4m NOAA ingest lag
    if obs_dt.minute < 30:
        target = obs_dt.replace(minute=34, second=0, microsecond=0)
    else:
        target = (obs_dt + timedelta(hours=1)).replace(minute=4, second=0, microsecond=0)
    if target.timestamp() <= latest_reading.obs_ts:
        target = target + timedelta(minutes=30)
    ttl = target.timestamp() - now_ts
    return max(120.0, min(1900.0, ttl))


def parse_awc_metar_items(
    items: list[dict[str, Any]],
    station: StationSpec,
    *,
    nws_exact_c_by_ts: dict[int, Decimal] | None = None,
) -> list[ObservationReading]:
    readings: list[ObservationReading] = []
    for ob in items:
        if str(ob.get("icaoId") or "").upper() != station.icao.upper():
            continue
        temp_val = ob.get("temp")
        if temp_val is None:
            continue
        obs_ts = int(ob.get("obsTime") or 0)
        if not obs_ts and ob.get("reportTime"):
            try:
                obs_ts = int(
                    datetime.fromisoformat(
                        str(ob["reportTime"]).replace("Z", "+00:00")
                    ).timestamp()
                )
            except Exception:
                continue
        if not obs_ts:
            continue
        raw_metar = str(ob.get("rawOb") or "")
        nws_c = nws_exact_c_by_ts.get(obs_ts) if nws_exact_c_by_ts else None
        readings.append(
            build_observation_reading(
                obs_ts=obs_ts,
                reported_temp_c=Decimal(str(temp_val)),
                settlement_unit=station.unit,
                raw_metar=raw_metar,
                nws_exact_temp_c=nws_c,
            )
        )
    readings.sort(key=lambda r: r.obs_ts)
    return readings


class NoaaMetarAdapter:
    """Batched free NOAA Aviation Weather METAR poller with NWS T-group fallback."""

    def __init__(self, http_factory: HttpClientFactory):
        self._http = http_factory
        self._cache: dict[str, StationMetarCacheEntry] = {}

    def get_cached_readings(self, icao: str) -> list[ObservationReading]:
        entry = self._cache.get(icao.upper())
        return list(entry.readings) if entry else []

    def get_cache_entry(self, icao: str) -> StationMetarCacheEntry | None:
        return self._cache.get(icao.upper())

    def needs_refresh(self, icao: str, now_ts: float) -> bool:
        entry = self._cache.get(icao.upper())
        if entry is None:
            return True
        return now_ts >= entry.expires_ts

    async def refresh_stations(
        self,
        stations: list[StationSpec],
        *,
        now_ts: float,
        force: bool = False,
    ) -> dict[str, list[ObservationReading]]:
        due = [
            s
            for s in stations
            if s.icao and (force or self.needs_refresh(s.icao, now_ts))
        ]
        if not due:
            return {s.icao: self.get_cached_readings(s.icao) for s in stations if s.icao}

        client = self._http.get("weather")
        # Batch up to 25 ICAO codes per AWC request
        for i in range(0, len(due), 25):
            batch = due[i : i + 25]
            ids_param = ",".join(s.icao for s in batch)
            try:
                resp = await client.get(
                    AWC_METAR_URL,
                    params={"ids": ids_param, "format": "json", "hours": "24"},
                    timeout=12.0,
                )
                if resp.status_code != 200:
                    raise RuntimeError(f"AWC METAR HTTP {resp.status_code}")
                raw_items = resp.json()
                if not isinstance(raw_items, list):
                    raw_items = []

                for station in batch:
                    readings = parse_awc_metar_items(raw_items, station)
                    # If US ASOS latest report lacks T-group, try free NWS latest obs once
                    if (
                        station.schedule_type == "US_ASOS"
                        and readings
                        and readings[-1].precision_grade == "QUANTIZED_F"
                    ):
                        nws_reading = await self._try_fetch_nws_exact(station, readings[-1].obs_ts)
                        if nws_reading is not None:
                            readings[-1] = nws_reading

                    prev = self._cache.get(station.icao)
                    latest = readings[-1] if readings else None
                    is_new = bool(
                        latest is not None
                        and (prev is None or latest.obs_ts > prev.last_obs_ts)
                    )
                    ttl = compute_adaptive_ttl(station, latest, is_new, now_ts)
                    self._cache[station.icao] = StationMetarCacheEntry(
                        icao=station.icao,
                        readings=readings,
                        fetched_ts=now_ts,
                        expires_ts=now_ts + ttl,
                        last_obs_ts=latest.obs_ts if latest else (prev.last_obs_ts if prev else 0),
                    )
            except Exception as e:
                logger.warning(f"[NOAA METAR] Batch fetch error ({ids_param}): {e}")
                for station in batch:
                    prev = self._cache.get(station.icao)
                    self._cache[station.icao] = StationMetarCacheEntry(
                        icao=station.icao,
                        readings=prev.readings if prev else [],
                        fetched_ts=now_ts,
                        expires_ts=now_ts + 120.0,
                        last_obs_ts=prev.last_obs_ts if prev else 0,
                        last_error=str(e),
                    )

        return {s.icao: self.get_cached_readings(s.icao) for s in stations if s.icao}

    async def _try_fetch_nws_exact(
        self, station: StationSpec, target_obs_ts: int
    ) -> ObservationReading | None:
        client = self._http.get("weather")
        try:
            resp = await client.get(
                NWS_OBS_URL.format(icao=station.icao),
                headers={"Accept": "application/geo+json"},
                timeout=6.0,
            )
            if resp.status_code != 200:
                return None
            props = (resp.json() or {}).get("properties") or {}
            ts_str = props.get("timestamp")
            temp_val = (props.get("temperature") or {}).get("value")
            if ts_str is None or temp_val is None:
                return None
            obs_ts = int(datetime.fromisoformat(str(ts_str).replace("Z", "+00:00")).timestamp())
            if abs(obs_ts - target_obs_ts) > 900:
                return None
            exact_c = Decimal(str(temp_val))
            return build_observation_reading(
                obs_ts=target_obs_ts,
                reported_temp_c=exact_c,
                settlement_unit=station.unit,
                raw_metar=str(props.get("rawMessage") or ""),
                nws_exact_temp_c=exact_c,
            )
        except Exception:
            return None

    async def fetch_station_info(self, icao: str) -> dict[str, Any] | None:
        """Look up airport coordinates, elevation, and country for an unregistered ICAO."""
        code = (icao or "").strip().upper()
        if not code:
            return None
        client = self._http.get("weather")
        try:
            resp = await client.get(
                AWC_STATIONINFO_URL,
                params={"ids": code, "format": "json"},
                timeout=8.0,
            )
            if resp.status_code != 200:
                return None
            payload = resp.json()
            items = payload.get("value") if isinstance(payload, dict) else payload
            if not isinstance(items, list):
                return None
            for item in items:
                if not isinstance(item, dict):
                    continue
                item_id = str(item.get("icaoId") or item.get("id") or "").upper()
                if item_id == code and item.get("lat") is not None and item.get("lon") is not None:
                    return item
        except Exception as e:
            logger.debug(f"[NOAA METAR] stationinfo lookup failed ({code}): {e}")
        return None
