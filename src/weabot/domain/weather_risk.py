"""Original Weatherbot peak/trough, precipitation timing, cold-front, and breach risk gates.

Zero I/O, deterministic domain logic supporting both High-Temp and Low-Temp markets.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime
from decimal import Decimal
from typing import Literal, Sequence
from zoneinfo import ZoneInfo

from ..config import PeakCheckMode, RuntimeSettings
from .models import MarketOutcomeSpec
from .oracle import HourlyForecastPoint, MarketCategory
from .partition import BucketBound
from .stations import StationSpec, resolve_station
from .units import TempUnit, c_to_f_exact

SEVERE_STORM_WMO_CODES: frozenset[int] = frozenset({95, 96, 97, 98, 99})
UNSTABLE_WMO_CODES: frozenset[int] = frozenset(
    {63, 65, 66, 67, 75, 80, 81, 82, 85, 86, 95, 96, 97, 98, 99}
)
RAIN_WMO_CODES: frozenset[int] = frozenset(
    {51, 53, 55, 56, 57, 61, 63, 65, 66, 67, 71, 73, 75, 77, 80, 81, 82, 85, 86, 95, 96, 97, 98, 99}
)

LOWER_OR_HIGHER_BUCKET_BREAKOUT_BID = Decimal("0.80")
NO_TIER_DEAD_MARGIN_C = Decimal("0.5")


def margin_c_to_unit(margin_c: Decimal, unit: TempUnit) -> Decimal:
    return margin_c if unit == "C" else (margin_c * Decimal("1.8"))


def temp_c_to_unit(temp_c: Decimal, unit: TempUnit) -> Decimal:
    return temp_c if unit == "C" else c_to_f_exact(temp_c)


_BOUND_EPS = Decimal("1e-9")


def bucket_continuous_bounds(bound: BucketBound) -> tuple[Decimal | None, Decimal | None]:
    """Map integer bucket bounds to half-open [lo, hi) intervals aligned with ROUND_HALF_UP.

    ROUND_HALF_UP rounds half-integers away from zero:
    - n > 0 covers [n - 0.5, n + 0.5)
    - n == 0 covers (-0.5, 0.5)
    - n < 0 covers (n - 0.5, n + 0.5]
    """
    half = Decimal("0.5")
    lo: Decimal | None = None
    if bound.lo_int is not None:
        lo = Decimal(bound.lo_int) - half
        if bound.lo_int <= 0:
            lo += _BOUND_EPS
    hi: Decimal | None = None
    if bound.hi_int is not None:
        hi = Decimal(bound.hi_int) + half
        if bound.hi_int < 0:
            hi += _BOUND_EPS
    return lo, hi


def resolve_effective_peak_time(
    hourly_temps: Sequence[tuple[int, Decimal]],
    tolerance_deg: Decimal = Decimal("0.4"),
) -> tuple[int | None, Decimal | None]:
    """Find daily peak hour with multi-peak deferral within tolerance_deg of daily max."""
    if not hourly_temps:
        return None, None
    max_temp = max(t for _, t in hourly_temps)
    threshold = max_temp - max(Decimal("0"), tolerance_deg)

    # Identify local maxima (or endpoints) within tolerance of global daily max
    candidate_hours: list[int] = []
    n = len(hourly_temps)
    for i, (hr, temp) in enumerate(hourly_temps):
        if temp < threshold:
            continue
        prev_t = hourly_temps[i - 1][1] if i > 0 else temp
        next_t = hourly_temps[i + 1][1] if i + 1 < n else temp
        if temp >= prev_t and temp >= next_t:
            candidate_hours.append(hr)

    if not candidate_hours:
        candidate_hours = [hr for hr, temp in hourly_temps if temp >= threshold]
    return max(candidate_hours), max_temp


def resolve_effective_trough_time(
    hourly_temps: Sequence[tuple[int, Decimal]],
    tolerance_deg: Decimal = Decimal("0.4"),
) -> tuple[int | None, Decimal | None]:
    """Mirror of peak detection for daily minimum temperature (negates temps)."""
    if not hourly_temps:
        return None, None
    negated = [(hr, -t) for hr, t in hourly_temps]
    trough_hr, neg_max = resolve_effective_peak_time(negated, tolerance_deg=tolerance_deg)
    return trough_hr, (-neg_max if neg_max is not None else None)


@dataclass(frozen=True)
class CityWeatherSummary:
    """Weather summary for a city/target_date derived from Open-Meteo hourly forecast."""

    city: str
    target_date: date
    unit: TempUnit
    local_hour: int
    local_minute: int
    local_float_hour: float
    current_temp_c: Decimal | None
    today_max_c: Decimal | None
    today_min_c: Decimal | None
    observed_max_c: Decimal | None
    observed_min_c: Decimal | None
    future_min_c: Decimal | None
    future_max_c: Decimal | None
    max_temp_hour: int | None
    min_temp_hour: int | None
    sunset_hour: int
    today_max_precip_prob: Decimal
    today_total_precip_mm: Decimal
    has_rain: bool
    has_unstable_weather: bool
    is_severe_storm: bool
    severe_storm_codes: tuple[int, ...]
    unstable_codes: tuple[int, ...]
    rain_hours: tuple[int, ...]
    weather_risk_level: Literal["SAFE", "CAUTION", "DANGER", "UNKNOWN"]
    is_stale: bool
    is_fallback: bool
    updated_ts: float
    day_points: tuple[HourlyForecastPoint, ...]
    local_date: date | None = None


def build_city_weather_summary(
    *,
    station: StationSpec,
    forecast: Sequence[HourlyForecastPoint],
    target_date: date,
    now_ts: float,
    peak_tolerance_deg: Decimal = Decimal("0.4"),
    trough_tolerance_deg: Decimal = Decimal("0.4"),
    prob_threshold: int = 50,
    sunset_hour: int = 18,
    updated_ts: float = 0.0,
    is_stale: bool = False,
    is_fallback: bool = False,
    tracked_observed_max_c: Decimal | None = None,
    tracked_observed_min_c: Decimal | None = None,
) -> CityWeatherSummary:
    tz = ZoneInfo(station.tz_name)
    local_dt = datetime.fromtimestamp(now_ts, tz=tz)
    local_hour = local_dt.hour
    local_minute = local_dt.minute
    local_float_hour = local_hour + local_minute / 60.0

    day_pts = [
        pt
        for pt in forecast
        if datetime.fromtimestamp(pt.ts, tz=tz).date() == target_date
    ]
    day_pts.sort(key=lambda p: p.ts)

    if not day_pts:
        return CityWeatherSummary(
            city=station.city,
            target_date=target_date,
            unit=station.unit,
            local_hour=local_hour,
            local_minute=local_minute,
            local_float_hour=local_float_hour,
            current_temp_c=None,
            today_max_c=None,
            today_min_c=None,
            observed_max_c=tracked_observed_max_c,
            observed_min_c=tracked_observed_min_c,
            future_min_c=None,
            future_max_c=None,
            max_temp_hour=None,
            min_temp_hour=None,
            sunset_hour=sunset_hour,
            today_max_precip_prob=Decimal("0"),
            today_total_precip_mm=Decimal("0"),
            has_rain=False,
            has_unstable_weather=False,
            is_severe_storm=False,
            severe_storm_codes=(),
            unstable_codes=(),
            rain_hours=(),
            weather_risk_level="UNKNOWN",
            is_stale=True,
            is_fallback=True,
            updated_ts=updated_ts,
            day_points=(),
            local_date=local_dt.date(),
        )

    hourly_pairs: list[tuple[int, Decimal]] = []
    past_temps: list[Decimal] = []
    future_temps: list[Decimal] = []
    rain_hours_set: set[int] = set()
    severe_codes_set: set[int] = set()
    unstable_codes_set: set[int] = set()
    max_prob = Decimal("0")
    total_precip = Decimal("0")

    nearest_pt = min(day_pts, key=lambda p: abs(p.ts - now_ts))
    current_temp_c = nearest_pt.temp_c

    for pt in day_pts:
        pt_dt = datetime.fromtimestamp(pt.ts, tz=tz)
        hr = pt_dt.hour
        hourly_pairs.append((hr, pt.temp_c))
        if pt.ts <= int(now_ts):
            past_temps.append(pt.temp_c)
        else:
            future_temps.append(pt.temp_c)

        if pt.precip_prob > max_prob:
            max_prob = pt.precip_prob
        total_precip += pt.precip_mm

        if pt.weather_code in SEVERE_STORM_WMO_CODES:
            severe_codes_set.add(pt.weather_code)
        if pt.weather_code in UNSTABLE_WMO_CODES:
            unstable_codes_set.add(pt.weather_code)
        if (
            pt.precip_mm > Decimal("0")
            or pt.weather_code in RAIN_WMO_CODES
            or pt.precip_prob >= Decimal(prob_threshold)
        ):
            rain_hours_set.add(hr)

    max_hr, today_max = resolve_effective_peak_time(hourly_pairs, tolerance_deg=peak_tolerance_deg)
    min_hr, today_min = resolve_effective_trough_time(
        hourly_pairs, tolerance_deg=trough_tolerance_deg
    )

    obs_max_candidates = list(past_temps)
    if (
        current_temp_c is not None
        and nearest_pt.ts <= int(now_ts)
        and local_dt.date() >= target_date
    ):
        obs_max_candidates.append(current_temp_c)
    if tracked_observed_max_c is not None:
        obs_max_candidates.append(tracked_observed_max_c)
    observed_max = max(obs_max_candidates) if obs_max_candidates else None

    obs_min_candidates = list(past_temps)
    if (
        current_temp_c is not None
        and nearest_pt.ts <= int(now_ts)
        and local_dt.date() >= target_date
    ):
        obs_min_candidates.append(current_temp_c)
    if tracked_observed_min_c is not None:
        obs_min_candidates.append(tracked_observed_min_c)
    observed_min = min(obs_min_candidates) if obs_min_candidates else None

    future_min = min(future_temps) if future_temps else None
    future_max = max(future_temps) if future_temps else None

    has_severe = bool(severe_codes_set)
    has_unstable = bool(unstable_codes_set)
    has_rain = total_precip > Decimal("0") or any(
        pt.weather_code in RAIN_WMO_CODES for pt in day_pts
    )

    if is_fallback or is_stale:
        risk_level: Literal["SAFE", "CAUTION", "DANGER", "UNKNOWN"] = "UNKNOWN"
    elif has_severe or has_unstable:
        risk_level = "DANGER"
    elif has_rain or max_prob >= Decimal(prob_threshold):
        risk_level = "CAUTION"
    else:
        risk_level = "SAFE"

    return CityWeatherSummary(
        city=station.city,
        target_date=target_date,
        unit=station.unit,
        local_hour=local_hour,
        local_minute=local_minute,
        local_float_hour=local_float_hour,
        current_temp_c=current_temp_c,
        today_max_c=today_max,
        today_min_c=today_min,
        observed_max_c=observed_max,
        observed_min_c=observed_min,
        future_min_c=future_min,
        future_max_c=future_max,
        max_temp_hour=max_hr,
        min_temp_hour=min_hr,
        sunset_hour=sunset_hour,
        today_max_precip_prob=max_prob,
        today_total_precip_mm=total_precip,
        has_rain=has_rain,
        has_unstable_weather=has_unstable,
        is_severe_storm=has_severe,
        severe_storm_codes=tuple(sorted(severe_codes_set)),
        unstable_codes=tuple(sorted(unstable_codes_set)),
        rain_hours=tuple(sorted(rain_hours_set)),
        weather_risk_level=risk_level,
        is_stale=is_stale,
        is_fallback=is_fallback,
        updated_ts=updated_ts,
        day_points=tuple(day_pts),
        local_date=local_dt.date(),
    )


def check_peak_condition(
    *,
    summary: CityWeatherSummary,
    local_date: date,
    mode: PeakCheckMode,
    peak_hour: int,
    is_lowest_temp_tier: bool = False,
    is_high_temp_period: bool = False,
) -> tuple[bool, str]:
    """Original Weatherbot 4-mode high-temp peak timing check with hard max_temp_hour redline."""
    if local_date < summary.target_date:
        return False, "尚未进入盘口目标日期"
    if local_date > summary.target_date:
        return True, "目标日期已结束"

    if mode == "time_or_weather" and is_lowest_temp_tier and is_high_temp_period:
        return True, "高温活跃时段排除档放行"

    # Core redline: unless time_only, local_hour must be strictly past forecast peak hour
    if mode != "time_only" and summary.max_temp_hour is not None:
        if summary.local_hour <= summary.max_temp_hour:
            return (
                False,
                f"未过预测达峰小时 ({summary.local_hour:02d}:xx <= {summary.max_temp_hour:02d}:00)",
            )

    time_ok = summary.local_hour >= peak_hour
    weather_ok = (
        summary.max_temp_hour is not None and summary.local_hour > summary.max_temp_hour
    )

    if mode == "time_only":
        return (time_ok, f"仅按时间窗口 ({summary.local_hour:02d}h >= {peak_hour:02d}h)" if time_ok else f"未到设定达峰时间 {peak_hour:02d}:00")
    if mode == "weather_only":
        return (weather_ok, "已过气象预测峰值" if weather_ok else "尚未过气象预测峰值")
    if mode == "time_and_weather":
        ok = time_ok and weather_ok
        return (ok, "时间与气象均已达峰" if ok else f"需同时满足时间(>={peak_hour:02d}h)与气象达峰")

    # Default: time_or_weather
    ok = time_ok or weather_ok
    return (ok, "已达峰(时间或气象满足)" if ok else f"未达峰(当前{summary.local_hour:02d}h，目标{peak_hour:02d}h)")


def check_trough_condition(
    *,
    summary: CityWeatherSummary,
    local_date: date,
    mode: PeakCheckMode,
    trough_hour: int,
) -> tuple[bool, str]:
    """Original Weatherbot 4-mode low-temp trough timing check with hard min_temp_hour redline."""
    if local_date < summary.target_date:
        return False, "尚未进入盘口目标日期"
    if local_date > summary.target_date:
        return True, "目标日期已结束"

    if mode != "time_only" and summary.min_temp_hour is not None:
        if summary.local_hour <= summary.min_temp_hour:
            return (
                False,
                f"未过预测达谷小时 ({summary.local_hour:02d}:xx <= {summary.min_temp_hour:02d}:00)",
            )

    time_ok = summary.local_hour >= trough_hour
    weather_ok = (
        summary.min_temp_hour is not None and summary.local_hour > summary.min_temp_hour
    )

    if mode == "time_only":
        return (time_ok, f"仅按时间窗口 ({summary.local_hour:02d}h >= {trough_hour:02d}h)" if time_ok else f"未到设定达谷时间 {trough_hour:02d}:00")
    if mode == "weather_only":
        return (weather_ok, "已过气象预测谷值" if weather_ok else "尚未过气象预测谷值")
    if mode == "time_and_weather":
        ok = time_ok and weather_ok
        return (ok, "时间与气象均已达谷" if ok else f"需同时满足时间(>={trough_hour:02d}h)与气象达谷")

    ok = time_ok or weather_ok
    return (ok, "已达谷(时间或气象满足)" if ok else f"未达谷(当前{summary.local_hour:02d}h，目标{trough_hour:02d}h)")


@dataclass(frozen=True)
class WeatherRiskGateResult:
    can_trade: bool
    should_limit: bool
    max_amount_usdc: Decimal | None
    scenario: str
    reason: str
    ai_exempted: bool = False
    ai_confirmed_meltdown: bool = False


def resolve_station_peak_hour(
    *,
    station: StationSpec | None,
    settings: RuntimeSettings,
    hard_min_peak_minute_override: int | None = None,
) -> int:
    """Resolve effective integer peak_hour for a station.

    Precedence:
    1. Per-city override (`city_overrides[station.city].peak_hour` or `hard_min_peak_minute // 60`)
    2. Explicit `hard_min_peak_minute_override // 60`
    3. Station built-in `station.hard_min_peak_minute // 60`
    4. Global fallback `settings.peak_default_hour` (for unregistered stations)
    """
    if station is not None:
        city_ov = settings.city_overrides.get(station.city)
        if city_ov is not None:
            if city_ov.peak_hour is not None:
                return city_ov.peak_hour
            if city_ov.hard_min_peak_minute is not None:
                return city_ov.hard_min_peak_minute // 60
    if hard_min_peak_minute_override is not None:
        return hard_min_peak_minute_override // 60
    if station is not None:
        return station.hard_min_peak_minute // 60
    return settings.peak_default_hour


def evaluate_weather_risk_gate(
    *,
    summary: CityWeatherSummary,
    category: MarketCategory,
    settings: RuntimeSettings,
    strategy_weather_risk_enabled: bool = True,
    is_no: bool = False,
    peak_hour_override: int | None = None,
    trough_hour_override: int | None = None,
    ai_decision: Literal["PASS", "MELTDOWN"] | None = None,
) -> WeatherRiskGateResult:
    """Single source of truth for High-Temp & Low-Temp static + timing weather risk gates."""
    if not strategy_weather_risk_enabled:
        return WeatherRiskGateResult(True, False, None, "EXEMPT_STRATEGY", "策略已豁免气象风控")

    if category == "highest":
        if not settings.weather_risk_enabled:
            return WeatherRiskGateResult(True, False, None, "DISABLED", "高温气象风控未开启")
        if is_no and not settings.weather_risk_restrict_no:
            return WeatherRiskGateResult(True, False, None, "EXEMPT_NO", "买 NO 豁免高温气象风控")
    else:
        if not settings.low_weather_risk_enabled:
            return WeatherRiskGateResult(True, False, None, "DISABLED", "低温气象风控未开启")
        if is_no and not settings.low_weather_risk_restrict_no:
            return WeatherRiskGateResult(True, False, None, "EXEMPT_NO", "买 NO 豁免低温气象风控")

    # Fail-closed on unknown / stale / fallback weather
    if (
        not summary.city
        or summary.city == "Unknown"
        or summary.weather_risk_level == "UNKNOWN"
        or summary.is_fallback
        or summary.is_stale
    ):
        return WeatherRiskGateResult(False, False, None, "FAULT_FAIL_CLOSED", "气象数据缺失或已过期(Fail-Closed)")

    if category == "highest":
        resolved_peak_hour = (
            peak_hour_override
            if peak_hour_override is not None
            else resolve_station_peak_hour(
                station=resolve_station(summary.city),
                settings=settings,
            )
        )
        return _eval_high_temp_weather_gate(
            summary=summary,
            settings=settings,
            peak_hour=resolved_peak_hour,
            ai_decision=ai_decision,
        )
    return _eval_low_temp_weather_gate(
        summary=summary,
        settings=settings,
        trough_hour=trough_hour_override if trough_hour_override is not None else settings.trough_default_hour,
    )


def _effective_local_hour(summary: CityWeatherSummary) -> float:
    """Resolve effective local hour across calendar date boundaries relative to target_date."""
    if summary.local_date is not None:
        if summary.local_date > summary.target_date:
            return 24.0
        if summary.local_date < summary.target_date:
            return -1.0
    return summary.local_float_hour


def _eval_high_temp_weather_gate(
    *,
    summary: CityWeatherSummary,
    settings: RuntimeSettings,
    peak_hour: int,
    ai_decision: Literal["PASS", "MELTDOWN"] | None,
) -> WeatherRiskGateResult:
    eff_local_hour = _effective_local_hour(summary)
    ai_exempted = False
    ai_meltdown = False
    effective_severe = summary.is_severe_storm

    if (summary.is_severe_storm or summary.has_unstable_weather) and ai_decision is not None:
        if ai_decision == "PASS":
            effective_severe = False
            ai_exempted = True
        else:
            effective_severe = True
            ai_meltdown = True

    if effective_severe and settings.weather_risk_trigger_unstable:
        return WeatherRiskGateResult(
            False,
            False,
            None,
            "SEVERE_STORM",
            "AI 确认强对流暴风雨熔断禁买" if ai_meltdown else f"强对流雷暴硬拦截 (WMO={summary.severe_storm_codes})",
            ai_exempted=False,
            ai_confirmed_meltdown=ai_meltdown,
        )

    has_rain_trigger = (
        settings.weather_risk_trigger_rain
        and (summary.has_rain or summary.today_total_precip_mm > Decimal("0"))
    )
    has_prob_trigger = summary.today_max_precip_prob >= Decimal(settings.weather_risk_prob_threshold)
    has_unstable_trigger = settings.weather_risk_trigger_unstable and summary.has_unstable_weather and not ai_exempted

    if not (has_rain_trigger or has_prob_trigger or has_unstable_trigger):
        return WeatherRiskGateResult(
            True, False, None, "CLEAR", "气象正常放行", ai_exempted=ai_exempted
        )

    # Timing risk mode (Scenario A / B)
    if settings.weather_timing_risk_enabled and summary.rain_hours:
        earliest_rain = min(summary.rain_hours)
        buffer_threshold = float(peak_hour) - float(settings.weather_timing_buffer_minutes) / 60.0
        if float(earliest_rain) < buffer_threshold:
            # Scenario A: rain before peak -> delay + limit_amount
            delay_peak = float(peak_hour) + float(settings.weather_timing_delay_minutes) / 60.0
            eff_peak = max(delay_peak, float(summary.max_temp_hour or peak_hour))
            if eff_local_hour < eff_peak:
                return WeatherRiskGateResult(
                    False,
                    True,
                    settings.weather_risk_max_amount,
                    "SCENARIO_A_WAIT",
                    f"场景A(峰前降雨 {earliest_rain:02d}:00): 延后至 {eff_peak:.1f}h 后限额放行",
                    ai_exempted=ai_exempted,
                )
            return WeatherRiskGateResult(
                True,
                True,
                settings.weather_risk_max_amount,
                "SCENARIO_A_LIMITED",
                f"场景A(峰前降雨已过延后窗口): 限额 {settings.weather_risk_max_amount} USDC",
                ai_exempted=ai_exempted,
            )
        # Scenario B: rain after peak -> wait until default peak hour then full allowance
        if eff_local_hour < float(peak_hour):
            return WeatherRiskGateResult(
                False,
                False,
                None,
                "SCENARIO_B_WAIT",
                f"场景B(峰后降雨 {earliest_rain:02d}:00): 等待至 {peak_hour:02d}:00 后全额放行",
                ai_exempted=ai_exempted,
            )
        return WeatherRiskGateResult(
            True,
            False,
            None,
            "SCENARIO_B_PASS",
            f"场景B(峰后降雨): 已过 {peak_hour:02d}:00 全额放行",
            ai_exempted=ai_exempted,
        )

    # Static weather risk mode
    if settings.weather_risk_action == "limit_amount":
        return WeatherRiskGateResult(
            True,
            True,
            settings.weather_risk_max_amount,
            "STATIC_LIMIT",
            f"静态气象限额放行 (上限 {settings.weather_risk_max_amount} USDC, 降水概率 {summary.today_max_precip_prob}%)",
            ai_exempted=ai_exempted,
        )
    return WeatherRiskGateResult(
        False,
        False,
        None,
        "STATIC_PROHIBIT",
        f"静态气象风控禁买 (降水概率 {summary.today_max_precip_prob}%, 降水 {summary.today_total_precip_mm}mm)",
        ai_exempted=ai_exempted,
    )


def _eval_low_temp_weather_gate(
    *,
    summary: CityWeatherSummary,
    settings: RuntimeSettings,
    trough_hour: int,
) -> WeatherRiskGateResult:
    eff_local_hour = _effective_local_hour(summary)
    if summary.is_severe_storm and settings.low_weather_risk_trigger_unstable:
        return WeatherRiskGateResult(
            False,
            False,
            None,
            "SEVERE_STORM",
            f"低温盘强对流雷暴硬拦截 (WMO={summary.severe_storm_codes})",
        )

    has_rain_trigger = (
        settings.low_weather_risk_trigger_rain
        and (summary.has_rain or summary.today_total_precip_mm > Decimal("0"))
    )
    has_prob_trigger = summary.today_max_precip_prob >= Decimal(
        settings.low_weather_risk_prob_threshold
    )
    has_unstable_trigger = settings.low_weather_risk_trigger_unstable and summary.has_unstable_weather

    if not (has_rain_trigger or has_prob_trigger or has_unstable_trigger):
        return WeatherRiskGateResult(True, False, None, "CLEAR", "低温盘气象正常放行")

    if settings.low_weather_timing_risk_enabled and summary.rain_hours:
        sunset_h = summary.sunset_hour
        if any(hr >= sunset_h for hr in summary.rain_hours):
            eff_sunset = float(sunset_h) + float(settings.low_weather_timing_sunset_delay_minutes) / 60.0
            if eff_local_hour < eff_sunset:
                return WeatherRiskGateResult(
                    False,
                    True,
                    settings.low_weather_risk_max_amount,
                    "SCENARIO_L_SUNSET_WAIT",
                    f"低温日落降雨场景: 延后至 {eff_sunset:.1f}h 后限额放行",
                )
            return WeatherRiskGateResult(
                True,
                True,
                settings.low_weather_risk_max_amount,
                "SCENARIO_L_SUNSET_LIMITED",
                f"低温日落降雨场景: 限额 {settings.low_weather_risk_max_amount} USDC",
            )
        if all(hr < trough_hour for hr in summary.rain_hours):
            if eff_local_hour < float(trough_hour):
                return WeatherRiskGateResult(
                    False,
                    False,
                    None,
                    "SCENARIO_L_MORNING_WAIT",
                    f"低温晨间降雨场景: 等待达谷 {trough_hour:02d}:00 后豁免放行",
                )
            return WeatherRiskGateResult(
                True,
                False,
                None,
                "SCENARIO_L_MORNING_EXEMPT",
                "低温晨间降雨已锁入日最低温，全额豁免放行",
            )
        if eff_local_hour < float(trough_hour):
            return WeatherRiskGateResult(
                False,
                True,
                settings.low_weather_risk_max_amount,
                "SCENARIO_L_DAYTIME_WAIT",
                f"低温白天降雨场景: 等待达谷 {trough_hour:02d}:00 后限额放行",
            )
        return WeatherRiskGateResult(
            True,
            True,
            settings.low_weather_risk_max_amount,
            "SCENARIO_L_DAYTIME_LIMITED",
            f"低温白天降雨场景: 限额 {settings.low_weather_risk_max_amount} USDC",
        )

    if settings.low_weather_risk_action == "limit_amount":
        return WeatherRiskGateResult(
            True,
            True,
            settings.low_weather_risk_max_amount,
            "STATIC_LIMIT",
            f"低温盘静态气象限额 (上限 {settings.low_weather_risk_max_amount} USDC)",
        )
    return WeatherRiskGateResult(
        False,
        False,
        None,
        "STATIC_PROHIBIT",
        f"低温盘静态气象风控禁买 (降水概率 {summary.today_max_precip_prob}%)",
    )


def evaluate_high_temp_yes_breach(
    *,
    target_market: MarketOutcomeSpec,
    all_markets: Sequence[MarketOutcomeSpec],
    best_bid_by_yes_token: dict[str, Decimal | None],
    summary: CityWeatherSummary,
    has_fresh_metar: bool = False,
    rival_breakout_bid: Decimal = LOWER_OR_HIGHER_BUCKET_BREAKOUT_BID,
) -> tuple[bool, str]:
    """Return (breached, reason) for High-Temp YES buy protection (original Weatherbot).

    When `has_fresh_metar` is True, skip Open-Meteo `observed_max_c`/`current_temp_c`
    comparison (trust authoritative METAR settlement state to avoid NWP false positives)
    and only execute the rival higher-bucket `best_bid >= rival_breakout_bid` check.
    """
    bound = target_market.bound
    _, hi = bucket_continuous_bounds(bound)
    # 1. Fallback when no fresh METAR: Open-Meteo observed/current temperature reached native rounding upper bound
    if not has_fresh_metar:
        temp_candidates = [
            x for x in (summary.observed_max_c, summary.current_temp_c) if x is not None
        ]
        if hi is not None and temp_candidates:
            cur_u = temp_c_to_unit(max(temp_candidates), summary.unit)
            if cur_u >= hi:
                return (
                    True,
                    f"实况温度 {cur_u:.1f}°{summary.unit} 已突破档位上界 {bound.hi_int}°{summary.unit}",
                )

    # 2. Any strictly higher temperature bucket in the same event has best_bid >= rival_breakout_bid
    for other in all_markets:
        if other.yes_token_id == target_market.yes_token_id:
            continue
        if other.bound.sort_key > bound.sort_key:
            obid = best_bid_by_yes_token.get(other.yes_token_id)
            if obid is not None and obid >= rival_breakout_bid:
                return (
                    True,
                    f"更高温度档 ({other.group_item_title}) 买一价 {obid:.3f} >= {rival_breakout_bid} 突破",
                )

    return False, ""


def evaluate_low_temp_yes_breach(
    *,
    target_market: MarketOutcomeSpec,
    all_markets: Sequence[MarketOutcomeSpec],
    best_bid_by_yes_token: dict[str, Decimal | None],
    summary: CityWeatherSummary,
    cold_front_guard: bool = True,
    cold_front_margin_c: Decimal = Decimal("0.5"),
    has_fresh_metar: bool = False,
    metar_min_lower_bound: int | None = None,
    metar_min_upper_bound: int | None = None,
    rival_breakout_bid: Decimal = LOWER_OR_HIGHER_BUCKET_BREAKOUT_BID,
) -> tuple[bool, str]:
    """Return (breached, reason) for Low-Temp YES buy protection (4 original triggers).

    When `has_fresh_metar` is True and METAR quantization bounds are supplied, triggers 1 & 2
    are evaluated against authoritative station truth and the Open-Meteo `observed_min_c`
    comparison is skipped — mirrors `evaluate_high_temp_yes_breach` so a fresh METAR is never
    overridden by an NWP false positive. Rival-bucket and cold-front triggers always run.
    """
    bound = target_market.bound
    lo, hi = bucket_continuous_bounds(bound)
    fut_min_u = (
        temp_c_to_unit(summary.future_min_c, summary.unit)
        if summary.future_min_c is not None
        else None
    )

    use_metar = has_fresh_metar and (
        metar_min_lower_bound is not None or metar_min_upper_bound is not None
    )

    if use_metar:
        # 1. Authoritative METAR daily-min quantization bounds (no NWP noise)
        if (
            metar_min_upper_bound is not None
            and bound.lo_int is not None
            and metar_min_upper_bound < bound.lo_int
        ):
            return (
                True,
                f"METAR 实测最低温 {metar_min_upper_bound}°{summary.unit} 已跌破档位下界 {bound.lo_int}°{summary.unit}",
            )
        # 2. Daily min has not yet come down into the bucket (timing block, not elimination)
        if (
            metar_min_lower_bound is not None
            and bound.hi_int is not None
            and metar_min_lower_bound > bound.hi_int
        ):
            return (
                True,
                f"METAR 实测最低温 {metar_min_lower_bound}°{summary.unit} 尚未触及档位上界 {bound.hi_int}°{summary.unit}",
            )
    else:
        # Fallback when no fresh METAR: Open-Meteo observed min (NWP, prone to false positives)
        obs_min_u = (
            temp_c_to_unit(summary.observed_min_c, summary.unit)
            if summary.observed_min_c is not None
            else None
        )
        if obs_min_u is not None:
            if lo is not None and obs_min_u < lo:
                return True, f"实测最低温 {obs_min_u:.1f}°{summary.unit} 已跌破档位下界 {lo:.1f}"
            if hi is not None and obs_min_u >= hi:
                return True, f"实测最低温 {obs_min_u:.1f}°{summary.unit} 尚未触及档位上界 {hi:.1f}"

    # 3. Any strictly lower temperature bucket has best_bid >= rival_breakout_bid
    for other in all_markets:
        if other.yes_token_id == target_market.yes_token_id:
            continue
        o_lo, o_hi = bucket_continuous_bounds(other.bound)
        if lo is not None and o_hi is not None and o_hi <= lo + Decimal("1e-9"):
            obid = best_bid_by_yes_token.get(other.yes_token_id)
            if obid is not None and obid >= rival_breakout_bid:
                return (
                    True,
                    f"更低温档 ({other.group_item_title}) 买一价 {obid:.3f} >= {rival_breakout_bid} 突破",
                )

    # 4. Cold-front / overnight re-dip guard
    if cold_front_guard and lo is not None and fut_min_u is not None:
        margin_u = margin_c_to_unit(cold_front_margin_c, summary.unit)
        if fut_min_u <= lo + margin_u:
            return (
                True,
                f"冷锋二次探底风险: 后续预测最低温 {fut_min_u:.1f}°{summary.unit} <= 下界+容差 {(lo + margin_u):.1f}",
            )

    return False, ""


def pick_elimination_tier(
    markets: Sequence[MarketOutcomeSpec],
    category: MarketCategory,
) -> MarketOutcomeSpec | None:
    """Pick the single elimination tier: lowest open bucket for highest, highest open bucket for lowest."""
    open_ladder = sorted(
        [m for m in markets if not m.closed and not m.resolved and m.accepting_orders],
        key=lambda m: m.bound.sort_key,
    )
    if len(open_ladder) < 2:
        return None
    cand = open_ladder[0] if category == "highest" else open_ladder[-1]
    if category == "highest" and cand.bound.hi_int is None:
        return None
    if category == "lowest" and cand.bound.lo_int is None:
        return None
    return cand


def evaluate_high_no_tier_dead(
    *,
    target_market: MarketOutcomeSpec,
    summary: CityWeatherSummary,
) -> bool | None:
    """Return True if high-temp lowest elimination bucket is physically dead (NO safe), False if alive, None if unknown."""
    if summary.is_stale or summary.is_fallback:
        return None
    _, hi = bucket_continuous_bounds(target_market.bound)
    if hi is None:
        return False
    if summary.observed_max_c is None:
        return None
    obs_max_u = temp_c_to_unit(summary.observed_max_c, summary.unit)
    margin_u = margin_c_to_unit(NO_TIER_DEAD_MARGIN_C, summary.unit)
    return obs_max_u >= hi + margin_u


def evaluate_low_no_tier_dead(
    *,
    target_market: MarketOutcomeSpec,
    summary: CityWeatherSummary,
) -> bool | None:
    """Return True if low-temp highest elimination bucket is physically dead (NO safe), False if alive, None if unknown."""
    if summary.is_stale or summary.is_fallback:
        return None
    lo, _ = bucket_continuous_bounds(target_market.bound)
    if lo is None:
        return False
    if summary.observed_min_c is None:
        return None
    obs_min_u = temp_c_to_unit(summary.observed_min_c, summary.unit)
    margin_u = margin_c_to_unit(NO_TIER_DEAD_MARGIN_C, summary.unit)
    return obs_min_u <= lo - margin_u
