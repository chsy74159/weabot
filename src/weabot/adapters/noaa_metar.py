"""NOAA Aviation Weather Center METAR adapter + NWS precision enrichment + adaptive TTL."""

from __future__ import annotations

import asyncio
import logging
import math
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from typing import Any

import httpx

from ..domain.stations import StationSpec
from ..domain.units import ObservationReading, build_observation_reading, parse_metar_remarks
from .http_factory import HttpClientFactory

logger = logging.getLogger("NoaaMetarAdapter")

AWC_METAR_URL = "https://aviationweather.gov/api/data/metar"
AWC_STATIONINFO_URL = "https://aviationweather.gov/api/data/stationinfo"
NWS_STATION_URL = "https://api.weather.gov/stations/{icao}"
NWS_OBS_URL = "https://api.weather.gov/stations/{icao}/observations/latest"

_RETENTION_SECONDS = 48 * 3600
_BATCH_MAX_STATIONS = 15
_INCREMENTAL_MAX_AGE_SECONDS = 2.5 * 3600
_INCREMENTAL_HOURS = "3"
_FULL_HOURS = "24"
_RETRYABLE_STATUS_CODES = frozenset({429, 500, 502, 503, 504})
_RETRY_BACKOFF_SECONDS: tuple[float, ...] = (0.8, 1.8)
_KT_TO_KMH = Decimal("1.852")
_MPS_TO_KMH = Decimal("3.6")
_PRECISION_RANK: dict[str, int] = {
    "QUANTIZED_F": 0,
    "EXACT_T_GROUP_F": 1,
    "EXACT_C": 2,
}


def _opt_decimal(val: Any) -> Decimal | None:
    if val is None or val == "":
        return None
    try:
        d = Decimal(str(val))
        return d if d.is_finite() else None
    except Exception:
        return None


def _opt_wind_dir(val: Any) -> int | None:
    if val is None or val == "" or str(val).strip().upper() == "VRB":
        return None
    try:
        deg = int(round(float(val)))
        return deg % 360 if 0 <= deg <= 360 else None
    except Exception:
        return None


def _nws_speed_to_kmh(obj: Any) -> Decimal | None:
    if not isinstance(obj, dict):
        return None
    val = _opt_decimal(obj.get("value"))
    if val is None or val < Decimal("0"):
        return None
    unit_code = str(obj.get("unitCode") or "").lower()
    if "m_s-1" in unit_code or "m/s" in unit_code:
        return val * _MPS_TO_KMH
    if "kt" in unit_code or "knot" in unit_code:
        return val * _KT_TO_KMH
    return val


def _weather_richness(r: ObservationReading) -> int:
    return int(r.dewpoint_c is not None) + int(r.wind_speed_kmh is not None) + int(r.wind_dir_deg is not None)


def _format_exc(exc: BaseException) -> str:
    cause = f" (cause={exc.__cause__!r})" if getattr(exc, "__cause__", None) else ""
    return f"{type(exc).__name__}: {exc!r}{cause}"


def _is_retryable_exc(exc: BaseException) -> bool:
    return isinstance(exc, (httpx.TimeoutException, httpx.TransportError))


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
    target_icao = station.icao.upper()
    for ob in items:
        if not isinstance(ob, dict):
            continue
        try:
            if str(ob.get("icaoId") or "").upper() != target_icao:
                continue
            temp_val = ob.get("temp")
            if temp_val is None or temp_val == "":
                continue
            raw_obs_time = ob.get("obsTime")
            obs_ts = int(raw_obs_time) if raw_obs_time is not None and raw_obs_time != "" else 0
            if not obs_ts and ob.get("reportTime"):
                obs_ts = int(
                    datetime.fromisoformat(
                        str(ob["reportTime"]).replace("Z", "+00:00")
                    ).timestamp()
                )
            if not obs_ts:
                continue
            raw_metar = str(ob.get("rawOb") or "")
            nws_c = nws_exact_c_by_ts.get(obs_ts) if nws_exact_c_by_ts else None
            fb_dewp = _opt_decimal(ob.get("dewp"))
            fb_wdir = _opt_wind_dir(ob.get("wdir"))
            fb_wspd_kt = _opt_decimal(ob.get("wspd"))
            fb_wgst_kt = _opt_decimal(ob.get("wgst"))
            if fb_wspd_kt == Decimal("0") and fb_wdir == 0:
                fb_wdir = None
            readings.append(
                build_observation_reading(
                    obs_ts=obs_ts,
                    reported_temp_c=Decimal(str(temp_val)),
                    settlement_unit=station.unit,
                    raw_metar=raw_metar,
                    nws_exact_temp_c=nws_c,
                    fallback_dewpoint_c=fb_dewp,
                    fallback_wind_dir_deg=fb_wdir,
                    fallback_wind_speed_kmh=(
                        fb_wspd_kt * _KT_TO_KMH
                        if fb_wspd_kt is not None and fb_wspd_kt >= Decimal("0")
                        else None
                    ),
                    fallback_wind_gust_kmh=(
                        fb_wgst_kt * _KT_TO_KMH
                        if fb_wgst_kt is not None and fb_wgst_kt >= Decimal("0")
                        else None
                    ),
                )
            )
        except Exception as e:
            logger.warning(
                f"[NOAA METAR] Skipping malformed observation for {target_icao}: {_format_exc(e)}"
            )
            continue
    readings.sort(key=lambda r: r.obs_ts)
    return readings


def _merge_readings_48h(
    prev_readings: list[ObservationReading],
    new_readings: list[ObservationReading],
    now_ts: float,
) -> list[ObservationReading]:
    """Merge cached and newly fetched readings by obs_ts, preserving higher precision within 48h."""
    merged_by_ts: dict[int, ObservationReading] = {}
    for r in prev_readings:
        existing = merged_by_ts.get(r.obs_ts)
        if existing is None:
            merged_by_ts[r.obs_ts] = r
        else:
            r_rank = _PRECISION_RANK.get(r.precision_grade, 0)
            e_rank = _PRECISION_RANK.get(existing.precision_grade, 0)
            if r_rank > e_rank or (r_rank == e_rank and _weather_richness(r) >= _weather_richness(existing)):
                merged_by_ts[r.obs_ts] = r
    for r in new_readings:
        existing = merged_by_ts.get(r.obs_ts)
        if existing is None:
            merged_by_ts[r.obs_ts] = r
        else:
            r_rank = _PRECISION_RANK.get(r.precision_grade, 0)
            e_rank = _PRECISION_RANK.get(existing.precision_grade, 0)
            if r_rank > e_rank or (r_rank == e_rank and _weather_richness(r) >= _weather_richness(existing)):
                merged_by_ts[r.obs_ts] = r

    cutoff_ts = now_ts - _RETENTION_SECONDS
    retained = [r for r in merged_by_ts.values() if r.obs_ts >= cutoff_ts]
    if not retained and not new_readings and prev_readings:
        # Never wipe a non-empty cache with [] when AWC omits or returns empty for a station.
        return sorted(prev_readings, key=lambda r: r.obs_ts)
    retained.sort(key=lambda r: r.obs_ts)
    return retained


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

    def _use_incremental_window(self, icao: str, now_ts: float) -> bool:
        entry = self._cache.get(icao.upper())
        if entry is None or not entry.readings or entry.last_obs_ts <= 0:
            return False
        age = now_ts - entry.last_obs_ts
        return 0.0 <= age <= _INCREMENTAL_MAX_AGE_SECONDS

    async def _fetch_awc_batch(
        self,
        client: Any,
        ids_param: str,
        hours: str,
    ) -> list[dict[str, Any]]:
        max_retries = len(_RETRY_BACKOFF_SECONDS)
        for attempt in range(max_retries + 1):
            try:
                resp = await client.get(
                    AWC_METAR_URL,
                    params={"ids": ids_param, "format": "json", "hours": hours},
                    timeout=12.0,
                )
                if resp.status_code == 204:
                    return []
                if resp.status_code != 200:
                    if resp.status_code in _RETRYABLE_STATUS_CODES and attempt < max_retries:
                        await asyncio.sleep(_RETRY_BACKOFF_SECONDS[attempt])
                        continue
                    raise RuntimeError(f"AWC METAR HTTP {resp.status_code}")
                raw_items = resp.json()
                return raw_items if isinstance(raw_items, list) else []
            except Exception as e:
                if _is_retryable_exc(e) and attempt < max_retries:
                    await asyncio.sleep(_RETRY_BACKOFF_SECONDS[attempt])
                    continue
                raise
        return []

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

        cold_due: list[StationSpec] = []
        warm_due: list[StationSpec] = []
        for s in sorted(due, key=lambda st: st.icao.upper()):
            if self._use_incremental_window(s.icao, now_ts):
                warm_due.append(s)
            else:
                cold_due.append(s)

        client = self._http.get("weather")
        for group, hours in ((cold_due, _FULL_HOURS), (warm_due, _INCREMENTAL_HOURS)):
            for i in range(0, len(group), _BATCH_MAX_STATIONS):
                batch = group[i : i + _BATCH_MAX_STATIONS]
                ids_param = ",".join(s.icao.upper() for s in batch)
                try:
                    raw_items = await self._fetch_awc_batch(client, ids_param, hours)

                    for station in batch:
                        icao_key = station.icao.upper()
                        readings = parse_awc_metar_items(raw_items, station)
                        # If US ASOS latest report lacks T-group, try free NWS latest obs once
                        if (
                            station.schedule_type == "US_ASOS"
                            and readings
                            and readings[-1].precision_grade == "QUANTIZED_F"
                        ):
                            nws_reading = await self._try_fetch_nws_exact(
                                station, readings[-1].obs_ts
                            )
                            if (
                                nws_reading is not None
                                and _PRECISION_RANK.get(nws_reading.precision_grade, 0)
                                > _PRECISION_RANK.get(readings[-1].precision_grade, 0)
                            ):
                                readings[-1] = nws_reading

                        prev = self._cache.get(icao_key)
                        prev_readings = prev.readings if prev else []
                        merged_readings = _merge_readings_48h(prev_readings, readings, now_ts)
                        latest_fetched = readings[-1] if readings else None
                        latest_merged = merged_readings[-1] if merged_readings else None
                        is_new = bool(
                            latest_fetched is not None
                            and (prev is None or latest_fetched.obs_ts > prev.last_obs_ts)
                        )
                        ttl = compute_adaptive_ttl(station, latest_merged, is_new, now_ts)
                        self._cache[icao_key] = StationMetarCacheEntry(
                            icao=icao_key,
                            readings=merged_readings,
                            fetched_ts=now_ts,
                            expires_ts=now_ts + ttl,
                            last_obs_ts=(
                                latest_merged.obs_ts
                                if latest_merged is not None
                                else (prev.last_obs_ts if prev else 0)
                            ),
                        )
                except Exception as e:
                    err_text = _format_exc(e)
                    logger.warning(
                        f"[NOAA METAR] Batch fetch error ({ids_param}, hours={hours}): {err_text}"
                    )
                    for station in batch:
                        icao_key = station.icao.upper()
                        prev = self._cache.get(icao_key)
                        self._cache[icao_key] = StationMetarCacheEntry(
                            icao=icao_key,
                            readings=prev.readings if prev else [],
                            fetched_ts=now_ts,
                            expires_ts=now_ts + 120.0,
                            last_obs_ts=prev.last_obs_ts if prev else 0,
                            last_error=err_text,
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
            temp_obj = props.get("temperature") or {}
            temp_val = temp_obj.get("value")
            if ts_str is None or temp_val is None:
                return None
            obs_ts = int(datetime.fromisoformat(str(ts_str).replace("Z", "+00:00")).timestamp())
            if abs(obs_ts - target_obs_ts) > 60:
                return None
            raw_metar = str(props.get("rawMessage") or "")
            remarks = parse_metar_remarks(raw_metar)
            unit_code = str(temp_obj.get("unitCode") or "").strip()
            is_deg_c = (not unit_code) or unit_code == "degC" or unit_code.endswith(":degC")
            if not is_deg_c:
                if remarks.exact_temp_c is None:
                    return None
                exact_c = remarks.exact_temp_c
                nws_exact_c: Decimal | None = None
            else:
                exact_c = Decimal(str(temp_val))
                if not exact_c.is_finite():
                    return None
                has_non_integer_c = exact_c != exact_c.to_integral_value()
                has_t_group = remarks.exact_temp_c is not None
                nws_exact_c = exact_c if (has_t_group or has_non_integer_c) else None
            dew_obj = props.get("dewpoint") or {}
            dew_unit = str(dew_obj.get("unitCode") or "").strip()
            fb_dew_c: Decimal | None = None
            if (not dew_unit) or dew_unit == "degC" or dew_unit.endswith(":degC"):
                fb_dew_c = _opt_decimal(dew_obj.get("value"))
            wdir_obj = props.get("windDirection") or {}
            fb_wdir = _opt_wind_dir(wdir_obj.get("value"))
            fb_wspd = _nws_speed_to_kmh(props.get("windSpeed"))
            fb_wgst = _nws_speed_to_kmh(props.get("windGust"))
            if fb_wspd == Decimal("0") and fb_wdir == 0:
                fb_wdir = None
            return build_observation_reading(
                obs_ts=obs_ts,
                reported_temp_c=exact_c,
                settlement_unit=station.unit,
                raw_metar=raw_metar,
                nws_exact_temp_c=nws_exact_c,
                fallback_dewpoint_c=fb_dew_c,
                fallback_wind_dir_deg=fb_wdir,
                fallback_wind_speed_kmh=fb_wspd,
                fallback_wind_gust_kmh=fb_wgst,
            )
        except Exception:
            return None

    @staticmethod
    def _is_us_icao(code: str) -> bool:
        return len(code) == 4 and (
            code.startswith("K") or code.startswith(("PA", "PH", "TJ"))
        )

    async def _fetch_nws_station_info(self, code: str) -> dict[str, Any] | None:
        """Fetch current US ASOS sensor coordinates & elevation from NWS api.weather.gov."""
        client = self._http.get("weather")
        try:
            resp = await client.get(
                NWS_STATION_URL.format(icao=code),
                headers={"Accept": "application/geo+json"},
                timeout=6.0,
            )
            if resp.status_code != 200:
                return None
            payload = resp.json() or {}
            geom = payload.get("geometry") or {}
            coords = geom.get("coordinates")
            if not isinstance(coords, (list, tuple)) or len(coords) < 2:
                return None
            lon = float(coords[0])
            lat = float(coords[1])
            if not (-90.0 <= lat <= 90.0 and -180.0 <= lon <= 180.0):
                return None
            props = payload.get("properties") or {}
            elev_obj = props.get("elevation") or {}
            elev_val = elev_obj.get("value")
            elev_m = 0.0
            if elev_val is not None:
                parsed_elev = float(elev_val)
                if math.isfinite(parsed_elev):
                    elev_m = parsed_elev
                    unit_code = str(elev_obj.get("unitCode") or "").lower()
                    if "ft" in unit_code or "foot" in unit_code or "feet" in unit_code:
                        elev_m *= 0.3048
            site_name = str(props.get("name") or code).strip()
            return {
                "icaoId": code,
                "lat": round(lat, 5),
                "lon": round(lon, 5),
                "elev": round(elev_m, 1),
                "country": "US",
                "site": site_name,
                "source": "NWS",
            }
        except Exception as e:
            logger.debug(f"[NOAA METAR] NWS station lookup failed ({code}): {_format_exc(e)}")
            return None

    async def fetch_station_info(self, icao: str) -> dict[str, Any] | None:
        """Look up airport coordinates, elevation, and country for an unregistered ICAO.

        For US ASOS stations, prefers NWS api.weather.gov sensor coordinates over AWC
        stationinfo (which may retain legacy WMO coordinates) and falls back to AWC.
        """
        code = (icao or "").strip().upper()
        if not code:
            return None
        is_us_prefix = self._is_us_icao(code)
        if is_us_prefix:
            nws_info = await self._fetch_nws_station_info(code)
            if nws_info is not None:
                return nws_info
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
                    if not is_us_prefix and str(item.get("country") or "").upper() == "US":
                        nws_info = await self._fetch_nws_station_info(code)
                        if nws_info is not None:
                            return nws_info
                    return item
        except Exception as e:
            logger.debug(f"[NOAA METAR] stationinfo lookup failed ({code}): {_format_exc(e)}")
        return None
