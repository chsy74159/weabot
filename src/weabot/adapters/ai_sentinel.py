"""Asynchronous Veto-Only AI Anomaly Sentinel (never overrides deterministic blocks)."""

from __future__ import annotations

import json
import logging
from dataclasses import dataclass
from typing import Literal

from ..config import EnvSettings
from ..domain.oracle import HourlyForecastPoint, StationDailyTruth
from ..domain.stations import StationSpec
from .http_factory import HttpClientFactory

logger = logging.getLogger("AiSentinel")

SentinelVerdict = Literal["NORMAL", "CAUTION_CAP_REDUCE", "VETO_BLOCK"]


@dataclass(frozen=True)
class SentinelAssessment:
    city: str
    verdict: SentinelVerdict
    reason: str
    ts: float


class AiAnomalySentinel:
    """Background anomaly detector checking METAR vs NWP divergence & clear-sky warming risks."""

    def __init__(self, http_factory: HttpClientFactory, env: EnvSettings):
        self._http = http_factory
        self._env = env
        self._assessments: dict[str, SentinelAssessment] = {}

    def get_assessment(self, city: str) -> SentinelAssessment | None:
        return self._assessments.get(city)

    async def evaluate_station(
        self,
        *,
        station: StationSpec,
        truth: StationDailyTruth,
        forecast: list[HourlyForecastPoint],
        now_ts: float,
    ) -> SentinelAssessment:
        if not self._env.ai_sentinel_enabled:
            return SentinelAssessment(station.city, "NORMAL", "AI Sentinel disabled", now_ts)
        api_key = self._env.ai_api_key.get_secret_value().strip()
        if not api_key or truth.latest_reading is None:
            return SentinelAssessment(station.city, "NORMAL", "Skipped (no key or obs)", now_ts)

        latest = truth.latest_reading
        nearest_fc = min(forecast, key=lambda p: abs(p.ts - latest.obs_ts)) if forecast else None
        bias_c = (latest.temp_c - nearest_fc.temp_c) if nearest_fc else None

        prompt = (
            "You are a meteorological risk sentinel for airport temperature markets. "
            "Evaluate whether unmodeled warming (foehn/subsidence/sea-breeze retreat) or storm risk "
            "threatens temperature stability. Output strict JSON: "
            '{"verdict":"NORMAL|CAUTION_CAP_REDUCE|VETO_BLOCK","reason":"short reason"}.\n'
            f"Station: {station.city} ({station.icao}), lat={station.lat}, lon={station.lon}\n"
            f"Latest METAR: {latest.raw_metar} (temp_c={latest.temp_c})\n"
            f"Daily max lower/upper: {truth.max_lower_bound}/{truth.max_upper_bound} {station.unit}\n"
            f"Model bias (obs - NWP): {bias_c} C"
        )

        client = self._http.get("ai")
        base_url = self._env.ai_base_url.rstrip("/")
        try:
            resp = await client.post(
                f"{base_url}/chat/completions",
                headers={"Authorization": f"Bearer {api_key}"},
                json={
                    "model": self._env.ai_model,
                    "messages": [{"role": "user", "content": prompt}],
                    "temperature": 0.0,
                    "max_tokens": 120,
                },
                timeout=self._env.ai_timeout_seconds,
            )
            if resp.status_code != 200:
                return SentinelAssessment(station.city, "NORMAL", f"AI HTTP {resp.status_code}", now_ts)
            content = resp.json()["choices"][0]["message"]["content"]
            parsed = json.loads(content)
            verdict_raw = str(parsed.get("verdict") or "NORMAL").upper()
            verdict: SentinelVerdict = (
                verdict_raw
                if verdict_raw in ("NORMAL", "CAUTION_CAP_REDUCE", "VETO_BLOCK")
                else "NORMAL"
            )
            assessment = SentinelAssessment(
                city=station.city,
                verdict=verdict,
                reason=str(parsed.get("reason") or "")[:200],
                ts=now_ts,
            )
            self._assessments[station.city] = assessment
            return assessment
        except Exception as e:
            logger.debug(f"[AiSentinel] Evaluation error ({station.city}): {e}")
            return SentinelAssessment(station.city, "NORMAL", f"AI fallback: {e}", now_ts)
