"""Open-Meteo batched hourly forecast + sunset + daily observed min/max tracker."""

from __future__ import annotations

import logging
from datetime import date, datetime
from decimal import Decimal
from typing import Any
from zoneinfo import ZoneInfo

from ..domain.oracle import HourlyForecastPoint
from ..domain.stations import StationSpec
from .http_factory import HttpClientFactory

logger = logging.getLogger("OpenMeteoAdapter")

OPEN_METEO_URL = "https://api.open-meteo.com/v1/forecast"


def parse_open_meteo_hourly(payload: dict[str, Any]) -> list[HourlyForecastPoint]:
    hourly = payload.get("hourly") or {}
    times = hourly.get("time") or []
    temps = hourly.get("temperature_2m") or []
    p_probs = hourly.get("precipitation_probability") or []
    p_mms = hourly.get("precipitation") or []
    codes = hourly.get("weather_code") or []
    winds = hourly.get("wind_speed_10m") or []
    wind_dirs = hourly.get("wind_direction_10m") or []
    dewpoints = hourly.get("dew_point_2m") or []
    rhs = hourly.get("relative_humidity_2m") or []
    clouds = hourly.get("cloud_cover") or []
    rads = hourly.get("shortwave_radiation") or []

    points: list[HourlyForecastPoint] = []
    for idx, t_raw in enumerate(times):
        if idx >= len(temps) or temps[idx] is None:
            continue
        try:
            ts = (
                int(t_raw)
                if isinstance(t_raw, (int, float))
                else int(datetime.fromisoformat(str(t_raw).replace("Z", "+00:00")).timestamp())
            )
            wdir_raw = wind_dirs[idx] if idx < len(wind_dirs) else None
            dew_raw = dewpoints[idx] if idx < len(dewpoints) else None
            rh_raw = rhs[idx] if idx < len(rhs) else None
            cloud_raw = clouds[idx] if idx < len(clouds) else None
            points.append(
                HourlyForecastPoint(
                    ts=ts,
                    temp_c=Decimal(str(temps[idx])),
                    precip_prob=Decimal(
                        str(p_probs[idx] if idx < len(p_probs) and p_probs[idx] is not None else 0)
                    ),
                    precip_mm=Decimal(
                        str(p_mms[idx] if idx < len(p_mms) and p_mms[idx] is not None else 0)
                    ),
                    weather_code=int(
                        codes[idx] if idx < len(codes) and codes[idx] is not None else 0
                    ),
                    wind_speed_kmh=Decimal(
                        str(winds[idx] if idx < len(winds) and winds[idx] is not None else 0)
                    ),
                    shortwave_radiation=Decimal(
                        str(rads[idx] if idx < len(rads) and rads[idx] is not None else 0)
                    ),
                    wind_direction_deg=(
                        int(round(float(wdir_raw))) % 360 if wdir_raw is not None else None
                    ),
                    dewpoint_c=Decimal(str(dew_raw)) if dew_raw is not None else None,
                    relative_humidity_pct=Decimal(str(rh_raw)) if rh_raw is not None else None,
                    cloud_cover_pct=Decimal(str(cloud_raw)) if cloud_raw is not None else None,
                )
            )
        except Exception:
            continue
    return points


def parse_open_meteo_sunsets(payload: dict[str, Any], tz_name: str) -> dict[date, int]:
    """Extract local integer sunset hour per calendar date."""
    daily = payload.get("daily") or {}
    sunsets = daily.get("sunset") or []
    tz = ZoneInfo(tz_name)
    out: dict[date, int] = {}
    for raw in sunsets:
        if raw is None:
            continue
        try:
            if isinstance(raw, (int, float)):
                dt = datetime.fromtimestamp(int(raw), tz=tz)
            else:
                dt = datetime.fromisoformat(str(raw).replace("Z", "+00:00")).astimezone(tz)
            out[dt.date()] = dt.hour
        except Exception:
            continue
    return out


class OpenMeteoAdapter:
    """Batch-fetches hourly NWP forecasts & sunsets at exact station lat/lon/elevation."""

    def __init__(self, http_factory: HttpClientFactory, cache_ttl_seconds: float = 900.0):
        self._http = http_factory
        self._cache_ttl = float(cache_ttl_seconds)
        self._cache: dict[str, tuple[float, list[HourlyForecastPoint]]] = {}
        self._sunsets: dict[str, dict[date, int]] = {}
        self._failed_ts: dict[str, float] = {}
        # Per-city daily observed tracker: city -> (local_date, min_c, max_c)
        self._observed_tracker: dict[str, tuple[date, Decimal, Decimal]] = {}

    def set_cache_ttl(self, cache_ttl_seconds: float) -> None:
        self._cache_ttl = max(1.0, float(cache_ttl_seconds))

    def get_cached(self, city: str) -> list[HourlyForecastPoint]:
        item = self._cache.get(city)
        return list(item[1]) if item else []

    def get_cache_meta(self, city: str, now_ts: float) -> tuple[float, bool, bool]:
        """Return (updated_ts, is_stale, is_fallback)."""
        item = self._cache.get(city)
        if not item:
            return 0.0, True, True
        updated_ts = item[0]
        stale_limit = max(3600.0, self._cache_ttl * 3.0)
        is_stale = (now_ts - updated_ts) > stale_limit
        return updated_ts, is_stale, False

    def get_sunset_hour(self, city: str, target_date: date) -> int:
        return self._sunsets.get(city, {}).get(target_date, 18)

    def get_tracked_extremes(self, city: str, target_date: date) -> tuple[Decimal | None, Decimal | None]:
        """Return (tracked_min_c, tracked_max_c) for city on target_date."""
        rec = self._observed_tracker.get(city)
        if rec is None or rec[0] != target_date:
            return None, None
        return rec[1], rec[2]

    def _update_observed_tracker(
        self, station: StationSpec, pts: list[HourlyForecastPoint], now_ts: float
    ) -> None:
        if not pts:
            return
        tz = ZoneInfo(station.tz_name)
        local_today = datetime.fromtimestamp(now_ts, tz=tz).date()
        today_pts = [p for p in pts if datetime.fromtimestamp(p.ts, tz=tz).date() == local_today]
        if not today_pts:
            return
        nearest = min(today_pts, key=lambda p: abs(p.ts - now_ts))
        cur_c = nearest.temp_c
        prev = self._observed_tracker.get(station.city)
        if prev is None or prev[0] != local_today:
            self._observed_tracker[station.city] = (local_today, cur_c, cur_c)
        else:
            self._observed_tracker[station.city] = (
                local_today,
                min(prev[1], cur_c),
                max(prev[2], cur_c),
            )

    async def refresh_stations(
        self,
        stations: list[StationSpec],
        *,
        now_ts: float,
        force: bool = False,
    ) -> dict[str, list[HourlyForecastPoint]]:
        due: list[StationSpec] = []
        for s in stations:
            if force:
                due.append(s)
                continue
            last_fail = self._failed_ts.get(s.city)
            if last_fail is not None and (now_ts - last_fail) < 90.0:
                continue
            cached = self._cache.get(s.city)
            if cached is None or (now_ts - cached[0]) >= self._cache_ttl:
                due.append(s)

        if not due:
            return {s.city: self.get_cached(s.city) for s in stations}

        client = self._http.get("weather")
        for i in range(0, len(due), 35):
            batch = due[i : i + 35]
            params = {
                "latitude": ",".join(str(s.lat) for s in batch),
                "longitude": ",".join(str(s.lon) for s in batch),
                "elevation": ",".join(str(s.elevation_m) for s in batch),
                "hourly": "temperature_2m,precipitation_probability,precipitation,weather_code,wind_speed_10m,wind_direction_10m,dew_point_2m,relative_humidity_2m,cloud_cover,shortwave_radiation",
                "daily": "sunset",
                "timeformat": "unixtime",
                "timezone": "UTC",
                "past_days": "2",
                "forecast_days": "3",
            }
            try:
                resp = await client.get(OPEN_METEO_URL, params=params, timeout=15.0)
                if resp.status_code != 200:
                    raise RuntimeError(f"Open-Meteo HTTP {resp.status_code}")
                data = resp.json()
                items = data if isinstance(data, list) else [data]
                for idx, station in enumerate(batch):
                    item = items[idx] if idx < len(items) else None
                    if not isinstance(item, dict) or item.get("error"):
                        self._failed_ts[station.city] = now_ts
                        continue
                    pts = parse_open_meteo_hourly(item)
                    if pts:
                        self._cache[station.city] = (now_ts, pts)
                        self._sunsets[station.city] = parse_open_meteo_sunsets(item, station.tz_name)
                        self._update_observed_tracker(station, pts, now_ts)
                        self._failed_ts.pop(station.city, None)
                    else:
                        self._failed_ts[station.city] = now_ts
            except Exception as e:
                for station in batch:
                    self._failed_ts[station.city] = now_ts
                cause = f" (cause={e.__cause__!r})" if getattr(e, "__cause__", None) else ""
                logger.warning(
                    f"[OpenMeteo] Batch forecast fetch failed: {type(e).__name__}: {e!r}{cause}"
                )

        return {s.city: self.get_cached(s.city) for s in stations}

    async def resolve_timezone(self, lat: float, lon: float) -> str | None:
        """Resolve an IANA timezone name for dynamically discovered airport coordinates."""
        client = self._http.get("weather")
        try:
            resp = await client.get(
                OPEN_METEO_URL,
                params={
                    "latitude": str(lat),
                    "longitude": str(lon),
                    "hourly": "temperature_2m",
                    "timezone": "auto",
                    "forecast_days": "1",
                },
                timeout=8.0,
            )
            if resp.status_code != 200:
                return None
            tz_name = str((resp.json() or {}).get("timezone") or "").strip()
            return tz_name or None
        except Exception as e:
            logger.debug(
                f"[OpenMeteo] Timezone lookup failed ({lat},{lon}): {type(e).__name__}: {e!r}"
            )
            return None
