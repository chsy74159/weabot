"""Station daily truth aggregation, bucket settlement state, and physical peak/trough gates."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime
from decimal import Decimal
from typing import Literal, Sequence
from zoneinfo import ZoneInfo

from .partition import BucketBound
from .stations import StationSpec
from .units import ObservationReading, TempUnit, c_to_f_exact

MarketCategory = Literal["highest", "lowest"]
BucketSettlementState = Literal[
    "LOCKED_WIN",
    "ELIMINATED",
    "QUANTIZATION_AMBIGUOUS",
    "STILL_LIVE",
]


@dataclass(frozen=True)
class HourlyForecastPoint:
    """Single hourly forecast slice at exact station coordinates."""

    ts: int
    temp_c: Decimal
    precip_prob: Decimal = Decimal("0")
    precip_mm: Decimal = Decimal("0")
    weather_code: int = 0
    wind_speed_kmh: Decimal = Decimal("0")
    shortwave_radiation: Decimal = Decimal("0")
    wind_direction_deg: int | None = None
    dewpoint_c: Decimal | None = None
    relative_humidity_pct: Decimal | None = None
    cloud_cover_pct: Decimal | None = None


@dataclass(frozen=True)
class StationDailyTruth:
    """Authoritative station observation summary strictly bounded to target local calendar date."""

    city: str
    icao: str
    target_date: date
    unit: TempUnit
    obs_count: int
    latest_reading: ObservationReading | None
    previous_reading: ObservationReading | None
    max_lower_bound: int | None
    max_upper_bound: int | None
    min_lower_bound: int | None
    min_upper_bound: int | None
    max_observed_ts: int | None
    min_observed_ts: int | None
    report_age_seconds: float | None
    day_readings: tuple[ObservationReading, ...] = ()

    @property
    def is_fresh(self) -> bool:
        if self.report_age_seconds is None:
            return False
        limit = 5400.0 if self.unit == "F" else 3600.0
        return self.report_age_seconds <= limit


@dataclass(frozen=True)
class PeakGateDecision:
    """Result of physical meteorological peak/trough safety verification."""

    passed: bool
    reasons: tuple[str, ...]
    drawdown_from_extreme: Decimal
    bias_c: Decimal
    adjusted_remaining_extreme_unit: Decimal | None
    severe_storm_blocked: bool


def build_station_daily_truth(
    station: StationSpec,
    readings: Sequence[ObservationReading],
    *,
    target_date: date,
    now_ts: float,
) -> StationDailyTruth:
    """Aggregate readings strictly inside [00:00:00, 23:59:59] of target_date in station TZ."""
    tz = ZoneInfo(station.tz_name)
    day_readings: list[ObservationReading] = []

    for r in readings:
        dt_local = datetime.fromtimestamp(r.obs_ts, tz=tz)
        if dt_local.date() == target_date:
            day_readings.append(r)

    day_readings.sort(key=lambda r: r.obs_ts)

    overall_latest_ts = max((r.obs_ts for r in readings), default=None)
    overall_age = (
        max(0.0, float(now_ts) - float(overall_latest_ts))
        if overall_latest_ts is not None
        else None
    )

    if not day_readings:
        return StationDailyTruth(
            city=station.city,
            icao=station.icao,
            target_date=target_date,
            unit=station.unit,
            obs_count=0,
            latest_reading=None,
            previous_reading=None,
            max_lower_bound=None,
            max_upper_bound=None,
            min_lower_bound=None,
            min_upper_bound=None,
            max_observed_ts=None,
            min_observed_ts=None,
            report_age_seconds=overall_age,
            day_readings=(),
        )

    latest = day_readings[-1]
    previous = day_readings[-2] if len(day_readings) >= 2 else None

    max_lo_candidates: list[int] = [r.min_possible_settlement for r in day_readings]
    max_hi_candidates: list[int] = [r.max_possible_settlement for r in day_readings]
    min_lo_candidates: list[int] = [r.min_possible_settlement for r in day_readings]
    min_hi_candidates: list[int] = [r.max_possible_settlement for r in day_readings]

    # Include 6-hour max/min remarks ONLY if the entire 6-hour window sits inside target_date.
    day_start_dt = datetime(
        target_date.year, target_date.month, target_date.day, 0, 0, 0, tzinfo=tz
    )
    day_start_ts = int(day_start_dt.timestamp())
    for r in day_readings:
        if r.daily_max_settlement is not None:
            max_lo_candidates.append(r.daily_max_settlement)
            max_hi_candidates.append(r.daily_max_settlement)
        if r.daily_min_settlement is not None:
            min_lo_candidates.append(r.daily_min_settlement)
            min_hi_candidates.append(r.daily_min_settlement)
        if r.obs_ts - 6 * 3600 >= day_start_ts:
            if r.six_hour_max_settlement is not None:
                max_lo_candidates.append(r.six_hour_max_settlement)
                max_hi_candidates.append(r.six_hour_max_settlement)
            if r.six_hour_min_settlement is not None:
                min_lo_candidates.append(r.six_hour_min_settlement)
                min_hi_candidates.append(r.six_hour_min_settlement)

    max_lo = max(max_lo_candidates)
    max_hi = max(max_hi_candidates)
    min_lo = min(min_lo_candidates)
    min_hi = min(min_hi_candidates)

    max_obs_ts = max(
        (r.obs_ts for r in day_readings if r.max_possible_settlement == max_hi),
        default=latest.obs_ts,
    )
    min_obs_ts = max(
        (r.obs_ts for r in day_readings if r.min_possible_settlement == min_lo),
        default=latest.obs_ts,
    )

    return StationDailyTruth(
        city=station.city,
        icao=station.icao,
        target_date=target_date,
        unit=station.unit,
        obs_count=len(day_readings),
        latest_reading=latest,
        previous_reading=previous,
        max_lower_bound=max_lo,
        max_upper_bound=max_hi,
        min_lower_bound=min_lo,
        min_upper_bound=min_hi,
        max_observed_ts=max_obs_ts,
        min_observed_ts=min_obs_ts,
        report_age_seconds=overall_age,
        day_readings=tuple(day_readings),
    )


def evaluate_bucket_settlement_state(
    bound: BucketBound,
    truth: StationDailyTruth,
    category: MarketCategory,
) -> BucketSettlementState:
    """Determine mathematical irrevocability (LOCKED_WIN / ELIMINATED) from observed daily truth."""
    if truth.obs_count == 0:
        return "STILL_LIVE"

    if category == "highest":
        assert truth.max_lower_bound is not None and truth.max_upper_bound is not None
        if bound.hi_int is not None:
            if truth.max_lower_bound > bound.hi_int:
                return "ELIMINATED"
            if truth.max_upper_bound > bound.hi_int:
                return "QUANTIZATION_AMBIGUOUS"
        else:
            # Open-top ABOVE bucket: once daily max >= lo_int, it is mathematically locked!
            if bound.lo_int is not None and truth.max_lower_bound >= bound.lo_int:
                return "LOCKED_WIN"
        return "STILL_LIVE"

    # category == "lowest"
    assert truth.min_lower_bound is not None and truth.min_upper_bound is not None
    if bound.lo_int is not None:
        if truth.min_upper_bound < bound.lo_int:
            return "ELIMINATED"
        if truth.min_lower_bound < bound.lo_int:
            return "QUANTIZATION_AMBIGUOUS"
    else:
        # Open-bottom BELOW bucket: once daily min <= hi_int, it is mathematically locked!
        if bound.hi_int is not None and truth.min_upper_bound <= bound.hi_int:
            return "LOCKED_WIN"
    return "STILL_LIVE"


def _to_station_unit(temp_c: Decimal, unit: TempUnit) -> Decimal:
    return temp_c if unit == "C" else c_to_f_exact(temp_c)


def evaluate_peak_pass(
    *,
    station: StationSpec,
    truth: StationDailyTruth,
    forecast: Sequence[HourlyForecastPoint],
    now_ts: float,
    category: MarketCategory,
    target_bound: BucketBound,
    hard_min_peak_minute_override: int | None = None,
    hard_min_trough_minute_override: int | None = None,
) -> PeakGateDecision:
    """Verify time floor, METAR freshness, thermal drawdown, forecast ceiling, and storm risk."""
    reasons: list[str] = []
    tz = ZoneInfo(station.tz_name)
    local_dt = datetime.fromtimestamp(now_ts, tz=tz)
    local_minute = local_dt.hour * 60 + local_dt.minute

    state = evaluate_bucket_settlement_state(target_bound, truth, category)
    if state == "ELIMINATED":
        return PeakGateDecision(
            passed=False,
            reasons=("Bucket mathematically ELIMINATED by station observation",),
            drawdown_from_extreme=Decimal("0"),
            bias_c=Decimal("0"),
            adjusted_remaining_extreme_unit=None,
            severe_storm_blocked=False,
        )
    if state == "QUANTIZATION_AMBIGUOUS":
        return PeakGateDecision(
            passed=False,
            reasons=("METAR lacks T-group; quantization range crosses bucket upper/lower bound",),
            drawdown_from_extreme=Decimal("0"),
            bias_c=Decimal("0"),
            adjusted_remaining_extreme_unit=None,
            severe_storm_blocked=False,
        )

    # Compute current model bias & remaining forecast points for target_date
    day_forecast = [
        pt
        for pt in forecast
        if datetime.fromtimestamp(pt.ts, tz=tz).date() == truth.target_date
    ]
    day_forecast.sort(key=lambda pt: pt.ts)

    severe_storm = any(
        pt.ts >= int(now_ts) - 3600 and pt.weather_code >= 95 for pt in day_forecast
    )
    if severe_storm:
        reasons.append("Severe convective storm (WMO >= 95) in active forecast window")

    bias_c = Decimal("0")
    if truth.latest_reading is not None and day_forecast:
        nearest = min(day_forecast, key=lambda pt: abs(pt.ts - truth.latest_reading.obs_ts))
        if abs(nearest.ts - truth.latest_reading.obs_ts) <= 5400:
            bias_c = truth.latest_reading.temp_c - nearest.temp_c

    remaining_pts = [pt for pt in day_forecast if pt.ts >= int(now_ts)]
    adj_extreme_unit: Decimal | None = None
    if remaining_pts:
        # Apply positive-only safety bias for highest markets, negative-only for lowest
        if category == "highest":
            safety_bias = max(Decimal("0"), bias_c)
            max_rem_c = max(pt.temp_c for pt in remaining_pts) + safety_bias
            adj_extreme_unit = _to_station_unit(max_rem_c, station.unit)
        else:
            safety_bias = min(Decimal("0"), bias_c)
            min_rem_c = min(pt.temp_c for pt in remaining_pts) + safety_bias
            adj_extreme_unit = _to_station_unit(min_rem_c, station.unit)

    # Mathematically locked open-ended bucket bypasses time/drawdown wait (if fresh)
    if state == "LOCKED_WIN":
        if not truth.is_fresh:
            reasons.append("METAR observation stale")
            return PeakGateDecision(
                passed=False,
                reasons=tuple(reasons),
                drawdown_from_extreme=Decimal("0"),
                bias_c=bias_c,
                adjusted_remaining_extreme_unit=adj_extreme_unit,
                severe_storm_blocked=severe_storm,
            )
        return PeakGateDecision(
            passed=True,
            reasons=("Bucket LOCKED_WIN by verified station observation",),
            drawdown_from_extreme=Decimal("0"),
            bias_c=bias_c,
            adjusted_remaining_extreme_unit=adj_extreme_unit,
            severe_storm_blocked=severe_storm,
        )

    if truth.obs_count == 0 or truth.latest_reading is None:
        return PeakGateDecision(
            passed=False,
            reasons=("No station METAR observations for target local date",),
            drawdown_from_extreme=Decimal("0"),
            bias_c=bias_c,
            adjusted_remaining_extreme_unit=adj_extreme_unit,
            severe_storm_blocked=severe_storm,
        )

    if not truth.is_fresh:
        reasons.append(
            f"METAR stale ({int(truth.report_age_seconds or 0)}s old)"
        )

    if local_dt.date() < truth.target_date:
        reasons.append("Target date has not begun in station local timezone")

    if category == "highest":
        min_minute = (
            hard_min_peak_minute_override
            if hard_min_peak_minute_override is not None
            else station.hard_min_peak_minute
        )
        if local_dt.date() == truth.target_date and local_minute < min_minute:
            hh, mm = divmod(min_minute, 60)
            reasons.append(f"Before station hard_min_peak_time ({hh:02d}:{mm:02d} local)")

        assert truth.max_lower_bound is not None
        drawdown = Decimal(truth.max_lower_bound - truth.latest_reading.settlement_temp_int)
        required_drawdown = Decimal("2") if station.unit == "F" else Decimal("1")

        # Require cooling unless it's late evening (past min_minute + 120m) and stable/cooling
        late_evening = local_dt.date() > truth.target_date or local_minute >= min_minute + 120
        is_warming = (
            truth.previous_reading is not None
            and truth.latest_reading.temp_c > truth.previous_reading.temp_c
        )
        if is_warming:
            reasons.append("Station temperature is currently rising vs previous METAR")
        elif drawdown < required_drawdown and not late_evening:
            reasons.append(
                f"Insufficient drawdown from daily peak ({drawdown}{station.unit} < {required_drawdown}{station.unit})"
            )

        # Rebound safeguard within 60 minutes after hard_min_peak_time if peak touched upper bound
        if (
            target_bound.hi_int is not None
            and truth.max_lower_bound == target_bound.hi_int
            and local_dt.date() == truth.target_date
            and local_minute < min_minute + 60
        ):
            deep_drop = Decimal("3") if station.unit == "F" else Decimal("2")
            if drawdown < deep_drop:
                reasons.append(
                    f"Rebound safeguard: daily max hit bucket ceiling {target_bound.hi_int}{station.unit}; "
                    f"need >={deep_drop}{station.unit} cooling in early post-peak window"
                )

        if adj_extreme_unit is not None and target_bound.hi_int is not None:
            safety_limit = Decimal(target_bound.hi_int) + (
                Decimal("0.4") if station.unit == "F" else Decimal("0.2")
            )
            if adj_extreme_unit >= safety_limit:
                reasons.append(
                    f"Bias-adjusted forecast ({adj_extreme_unit:.1f}{station.unit}) threatens upper bound {target_bound.hi_int}"
                )

    else:
        min_minute = (
            hard_min_trough_minute_override
            if hard_min_trough_minute_override is not None
            else station.hard_min_trough_minute
        )
        if local_dt.date() == truth.target_date and local_minute < min_minute:
            hh, mm = divmod(min_minute, 60)
            reasons.append(f"Before station hard_min_trough_time ({hh:02d}:{mm:02d} local)")

        assert truth.min_upper_bound is not None
        drawdown = Decimal(truth.latest_reading.settlement_temp_int - truth.min_upper_bound)
        required_drawdown = Decimal("2") if station.unit == "F" else Decimal("1")
        post_date = local_dt.date() > truth.target_date
        is_cooling = (
            truth.previous_reading is not None
            and truth.latest_reading.temp_c < truth.previous_reading.temp_c
        )
        if not post_date:
            if is_cooling:
                reasons.append("Station temperature is currently falling vs previous METAR")
            elif drawdown < required_drawdown:
                reasons.append(
                    f"Insufficient rebound from daily trough ({drawdown}{station.unit} < {required_drawdown}{station.unit})"
                )

        if adj_extreme_unit is not None and target_bound.lo_int is not None:
            safety_limit = Decimal(target_bound.lo_int) - (
                Decimal("0.4") if station.unit == "F" else Decimal("0.2")
            )
            if adj_extreme_unit <= safety_limit:
                reasons.append(
                    f"Bias-adjusted forecast ({adj_extreme_unit:.1f}{station.unit}) threatens lower bound {target_bound.lo_int}"
                )

    passed = len(reasons) == 0
    return PeakGateDecision(
        passed=passed,
        reasons=tuple(reasons) if reasons else ("All physical peak/trough gates passed",),
        drawdown_from_extreme=drawdown,
        bias_c=bias_c,
        adjusted_remaining_extreme_unit=adj_extreme_unit,
        severe_storm_blocked=severe_storm,
    )
