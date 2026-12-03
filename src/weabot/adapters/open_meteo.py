"""Open-Meteo batched hourly forecast adapter anchored to exact settlement station coordinates."""

from __future__ import annotations

import logging
from datetime import datetime
from decimal import Decimal
from typing import Any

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
    rads = hourly.get("shortwave_radiation") or []

    points: list[HourlyForecastPoint] = []
    for idx, t_raw in enumerate(times):
        if idx >= len(temps) or temps[idx] is None:
            continue
        try:
            ts = int(t_raw) if isinstance(t_raw, (int, float)) else int(
                datetime.fromisoformat(str(t_raw).replace("Z", "+00:00")).timestamp()
            )
            points.append(
                HourlyForecastPoint(
                    ts=ts,
                    temp_c=Decimal(str(temps[idx])),
                    precip_prob=Decimal(str(p_probs[idx] if idx < len(p_probs) and p_probs[idx] is not None else 0)),
                    precip_mm=Decimal(str(p_mms[idx] if idx < len(p_mms) and p_mms[idx] is not None else 0)),
                    weather_code=int(codes[idx] if idx < len(codes) and codes[idx] is not None else 0),
                    wind_speed_kmh=Decimal(str(winds[idx] if idx < len(winds) and winds[idx] is not None else 0)),
                    shortwave_radiation=Decimal(str(rads[idx] if idx < len(rads) and rads[idx] is not None else 0)),
                )
            )
        except Exception:
            continue
    return points


class OpenMeteoAdapter:
    """Batch-fetches hourly NWP forecasts at exact airport station lat/lon/elevation."""

    def __init__(self, http_factory: HttpClientFactory, cache_ttl_seconds: float = 900.0):
        self._http = http_factory
        self._cache_ttl = cache_ttl_seconds
        self._cache: dict[str, tuple[float, list[HourlyForecastPoint]]] = {}

    def get_cached(self, city: str) -> list[HourlyForecastPoint]:
        item = self._cache.get(city)
        return list(item[1]) if item else []

    async def refresh_stations(
        self,
        stations: list[StationSpec],
        *,
        now_ts: float,
        force: bool = False,
    ) -> dict[str, list[HourlyForecastPoint]]:
        due = [
            s
            for s in stations
            if force or s.city not in self._cache or (now_ts - self._cache[s.city][0]) >= self._cache_ttl
        ]
        if not due:
            return {s.city: self.get_cached(s.city) for s in stations}

        client = self._http.get("weather")
        for i in range(0, len(due), 35):
            batch = due[i : i + 35]
            params = {
                "latitude": ",".join(str(s.lat) for s in batch),
                "longitude": ",".join(str(s.lon) for s in batch),
                "elevation": ",".join(str(s.elevation_m) for s in batch),
                "hourly": "temperature_2m,precipitation_probability,precipitation,weather_code,wind_speed_10m,shortwave_radiation",
                "timeformat": "unixtime",
                "timezone": "UTC",
                "forecast_days": "3",
            }
            try:
                resp = await client.get(OPEN_METEO_URL, params=params, timeout=15.0)
                if resp.status_code != 200:
                    raise RuntimeError(f"Open-Meteo HTTP {resp.status_code}")
                data = resp.json()
                items = data if isinstance(data, list) else [data]
                for station, item in zip(batch, items, strict=False):
                    pts = parse_open_meteo_hourly(item)
                    if pts:
                        self._cache[station.city] = (now_ts, pts)
            except Exception as e:
                logger.warning(f"[OpenMeteo] Batch forecast fetch failed: {e}")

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
            logger.debug(f"[OpenMeteo] Timezone lookup failed ({lat},{lon}): {e}")
            return None
