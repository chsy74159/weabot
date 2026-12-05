"""On-demand severe-storm AI advisor (original Weatherbot PASS/MELTDOWN + 600s cache)."""

from __future__ import annotations

import asyncio
import json
import logging
import re
import time
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Literal
from zoneinfo import ZoneInfo

from ..config import EnvSettings, RuntimeConfigStore
from ..domain.oracle import HourlyForecastPoint, StationDailyTruth
from ..domain.stations import StationSpec
from ..domain.weather_risk import CityWeatherSummary
from .http_factory import HttpClientFactory

logger = logging.getLogger("AiSentinel")

SentinelVerdict = Literal["NORMAL", "CAUTION_CAP_REDUCE", "VETO_BLOCK"]
StormDecision = Literal["PASS", "MELTDOWN"]

AI_PRESETS: dict[str, dict[str, str]] = {
    "deepseek": {
        "label": "DeepSeek",
        "base_url": "https://api.deepseek.com/v1",
        "model": "deepseek-chat",
    },
    "gemini": {
        "label": "Google Gemini",
        "base_url": "https://generativelanguage.googleapis.com/v1beta/openai",
        "model": "gemini-2.5-flash",
    },
    "openai": {
        "label": "OpenAI",
        "base_url": "https://api.openai.com/v1",
        "model": "gpt-4o-mini",
    },
}


@dataclass(frozen=True)
class SentinelAssessment:
    city: str
    verdict: SentinelVerdict
    reason: str
    ts: float
    decision: StormDecision = "PASS"
    confidence: int = 0
    risk_type: str = ""
    cached: bool = False


def _extract_json_block(text: str) -> dict[str, Any]:
    cleaned = text.strip()
    m = re.search(r"\{.*\}", cleaned, re.DOTALL)
    if m:
        cleaned = m.group(0)
    return json.loads(cleaned)


class AiAnomalySentinel:
    """Original Weatherbot on-demand storm/unstable-weather AI evaluator with 600s cache."""

    def __init__(
        self,
        http_factory: HttpClientFactory,
        env: EnvSettings,
        runtime_store: RuntimeConfigStore | None = None,
    ):
        self._http = http_factory
        self._env = env
        self._runtime = runtime_store
        self._sem = asyncio.Semaphore(3)
        self._assessments: dict[str, SentinelAssessment] = {}
        # cache_key -> (expires_at, SentinelAssessment)
        self._cache: dict[str, tuple[float, SentinelAssessment]] = {}

    def effective_config(self) -> dict[str, Any]:
        rt = self._runtime.settings if self._runtime is not None else None
        enabled = (
            rt.ai_weather_eval_enabled
            if (rt is not None and rt.ai_weather_eval_enabled is not None)
            else self._env.ai_sentinel_enabled
        )
        base_url = (
            rt.ai_base_url.strip()
            if (rt is not None and rt.ai_base_url and rt.ai_base_url.strip())
            else self._env.ai_base_url.strip()
        )
        model = (
            rt.ai_model.strip()
            if (rt is not None and rt.ai_model and rt.ai_model.strip())
            else self._env.ai_model.strip()
        )
        timeout_s = (
            float(rt.ai_timeout_seconds)
            if (rt is not None and rt.ai_timeout_seconds is not None)
            else float(self._env.ai_timeout_seconds)
        )
        api_key = (
            rt.ai_api_key.strip()
            if (rt is not None and rt.ai_api_key and rt.ai_api_key.strip())
            else self._env.ai_api_key.get_secret_value().strip()
        )
        return {
            "enabled": bool(enabled),
            "base_url": base_url or "https://api.deepseek.com/v1",
            "model": model or "deepseek-chat",
            "timeout_seconds": timeout_s,
            "api_key": api_key,
            "has_api_key": bool(api_key),
        }

    def get_assessment(self, city: str) -> SentinelAssessment | None:
        return self._assessments.get(city)

    async def evaluate_severe_storm(
        self,
        *,
        station: StationSpec,
        summary: CityWeatherSummary,
        now_ts: float,
    ) -> SentinelAssessment | None:
        """Evaluate storm/unstable high-temp weather on-demand (600s positive / 60s negative cache).

        Fail-safe: timeouts/errors/missing keys return MELTDOWN (blocks severe storm entry).
        """
        cfg = self.effective_config()
        if not cfg["enabled"]:
            return None
        if not (summary.is_severe_storm or summary.has_unstable_weather):
            return None

        tz = ZoneInfo(station.tz_name)
        local_hour_key = datetime.fromtimestamp(now_ts, tz=tz).strftime("%Y-%m-%d_%H")
        cache_key = f"{station.city}_{local_hour_key}_{int(summary.updated_ts)}"
        cached = self._cache.get(cache_key)
        if cached and cached[0] > now_ts:
            return cached[1]

        api_key = cfg["api_key"]
        if not api_key:
            res = SentinelAssessment(
                city=station.city,
                verdict="VETO_BLOCK",
                decision="MELTDOWN",
                reason="AI 已启用但未配置 API Key，按保守策略熔断",
                ts=now_ts,
                confidence=0,
                risk_type="NO_API_KEY",
            )
            self._cache[cache_key] = (now_ts + 60.0, res)
            self._assessments[station.city] = res
            return res

        next_12 = [
            f"{datetime.fromtimestamp(p.ts, tz=tz).strftime('%H:%M')}={p.temp_c}°C(rain={p.precip_mm}mm,prob={p.precip_prob}%,wmo={p.weather_code})"
            for p in summary.day_points
            if p.ts >= int(now_ts) - 3600
        ][:12]

        prompt = (
            "你是 Polymarket 每日最高气温预测市场的气象风控专家。"
            "当前城市出现雷暴或不稳定天气预警，请判断未来几小时是否存在异常升温/强对流干扰导致最高温盘口翻车风险。\n"
            '严格仅输出 JSON: {"decision":"PASS"|"MELTDOWN","risk_type":"简短分类","confidence":0-100,"reason":"简短中文理由"}\n'
            f"城市: {station.city} ({station.name_cn}, {station.icao})\n"
            f"当前实况: {summary.current_temp_c}°C, 预测最高: {summary.today_max_c}°C (达峰 {summary.max_temp_hour}:00)\n"
            f"雷暴WMO代码: {summary.severe_storm_codes}, 不稳定WMO代码: {summary.unstable_codes}\n"
            f"未来逐小时序列: {', '.join(next_12)}"
        )

        client = self._http.get("ai")
        base_url = str(cfg["base_url"]).rstrip("/")
        async with self._sem:
            try:
                resp = await client.post(
                    f"{base_url}/chat/completions",
                    headers={"Authorization": f"Bearer {api_key}"},
                    json={
                        "model": cfg["model"],
                        "messages": [{"role": "user", "content": prompt}],
                        "temperature": 0.1,
                        "max_tokens": 300,
                    },
                    timeout=float(cfg["timeout_seconds"]),
                )
                if resp.status_code != 200:
                    raise RuntimeError(f"AI HTTP {resp.status_code}")
                content = resp.json()["choices"][0]["message"]["content"]
                parsed = _extract_json_block(content)
                dec_raw = str(parsed.get("decision") or "MELTDOWN").upper()
                decision: StormDecision = "PASS" if dec_raw == "PASS" else "MELTDOWN"
                verdict: SentinelVerdict = "NORMAL" if decision == "PASS" else "VETO_BLOCK"
                res = SentinelAssessment(
                    city=station.city,
                    verdict=verdict,
                    decision=decision,
                    confidence=int(parsed.get("confidence") or 0),
                    risk_type=str(parsed.get("risk_type") or "")[:60],
                    reason=str(parsed.get("reason") or "")[:200],
                    ts=now_ts,
                )
                self._cache[cache_key] = (now_ts + 600.0, res)
                self._assessments[station.city] = res
                return res
            except Exception as e:
                logger.warning(f"[AiAdvisor] Evaluation failed ({station.city}): {e}")
                res = SentinelAssessment(
                    city=station.city,
                    verdict="VETO_BLOCK",
                    decision="MELTDOWN",
                    reason=f"AI 评估异常({type(e).__name__})，按保守策略熔断",
                    ts=now_ts,
                    confidence=0,
                    risk_type="ERROR",
                )
                self._cache[cache_key] = (now_ts + 60.0, res)
                self._assessments[station.city] = res
                return res

    async def test_connection(
        self,
        *,
        base_url: str | None = None,
        api_key: str | None = None,
        model: str | None = None,
        timeout_seconds: float | None = None,
    ) -> dict[str, Any]:
        """Interactive AI connectivity check for Settings UI."""
        cfg = self.effective_config()
        eff_url = (base_url or cfg["base_url"]).rstrip("/")
        eff_key = (api_key or "").strip() or cfg["api_key"]
        eff_model = (model or cfg["model"]).strip()
        eff_timeout = float(timeout_seconds if timeout_seconds is not None else cfg["timeout_seconds"])

        if not eff_key:
            return {"ok": False, "error": "未配置 AI API Key", "latency_ms": 0}

        client = self._http.get("ai")
        t0 = time.perf_counter()
        try:
            resp = await client.post(
                f"{eff_url}/chat/completions",
                headers={"Authorization": f"Bearer {eff_key}"},
                json={
                    "model": eff_model,
                    "messages": [{"role": "user", "content": 'Reply strictly with JSON: {"status":"ok"}'}],
                    "temperature": 0.0,
                    "max_tokens": 30,
                },
                timeout=eff_timeout,
            )
            latency_ms = round((time.perf_counter() - t0) * 1000, 1)
            if resp.status_code != 200:
                return {
                    "ok": False,
                    "status_code": resp.status_code,
                    "latency_ms": latency_ms,
                    "error": f"HTTP {resp.status_code}: {resp.text[:200]}",
                }
            reply = str(resp.json()["choices"][0]["message"]["content"]).strip()[:160]
            return {
                "ok": True,
                "status_code": resp.status_code,
                "latency_ms": latency_ms,
                "model": eff_model,
                "preview": reply,
            }
        except Exception as e:
            latency_ms = round((time.perf_counter() - t0) * 1000, 1)
            return {
                "ok": False,
                "latency_ms": latency_ms,
                "error": f"{type(e).__name__}: {e}",
            }

    # Backward-compatible signature for any legacy caller/test
    async def evaluate_station(
        self,
        *,
        station: StationSpec,
        truth: StationDailyTruth,
        forecast: list[HourlyForecastPoint],
        now_ts: float,
    ) -> SentinelAssessment:
        cfg = self.effective_config()
        if not cfg["enabled"]:
            return SentinelAssessment(station.city, "NORMAL", "AI 风控未启用", now_ts)
        return self._assessments.get(
            station.city,
            SentinelAssessment(station.city, "NORMAL", "无暴风雨预警，跳过 AI 评估", now_ts),
        )
