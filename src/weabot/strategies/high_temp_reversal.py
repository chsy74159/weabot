"""High-Temp Reversal Hunter strategy (Type A upward breakout) and dedicated exit evaluator."""

from __future__ import annotations

from dataclasses import dataclass, replace
from datetime import datetime
from decimal import Decimal
from typing import Literal, Sequence
from zoneinfo import ZoneInfo

from ..config import CityOverride, RuntimeSettings
from ..domain.models import MarketOutcomeSpec, OpenPositionView, WeatherEventSpec
from ..domain.oracle import (
    HourlyForecastPoint,
    StationDailyTruth,
    evaluate_bucket_settlement_state,
)
from ..domain.orderbook import BinaryTopOfBook, OrderBookHub
from ..domain.orders import OrderIntent, quantize_price_to_tick
from ..domain.stations import StationSpec, is_wind_in_sectors
from ..domain.units import ObservationReading, f_to_c_exact
from ..domain.weather_risk import (
    SEVERE_STORM_WMO_CODES,
    UNSTABLE_WMO_CODES,
    CityWeatherSummary,
    bucket_continuous_bounds,
    build_city_weather_summary,
    resolve_station_peak_hour,
    temp_c_to_unit,
)
from .duty_timer import DebounceSustainTimer, RollingDutyCycleTimer
from .models import StrategyConfig
from .tail_harvester import CandidateEvaluation, compute_order_sizing

_ONE = Decimal("1")
_ZERO = Decimal("0")


@dataclass(frozen=True)
class ReversalScoreBreakdown:
    """Detailed S1-S8 scoring result for diagnostics and win-probability mapping."""

    s1_warm_bias: int
    s2_thermal_slope: int
    s3_foehn_dry: int
    s4_rain_rebound: int
    s5_boundary: int
    s6_seabreeze_delay: int
    s7_cloud_clearing: int
    s8_book_momentum: int
    total_score: int
    effective_peak_hour: float
    bias_c: Decimal | None
    slope_c_per_h: Decimal | None
    active_signals: tuple[str, ...]


def _interpolate_forecast_temp_c(
    day_points: Sequence[HourlyForecastPoint],
    target_ts: int,
) -> Decimal | None:
    if not day_points:
        return None
    pts = sorted(day_points, key=lambda p: p.ts)
    if target_ts <= pts[0].ts:
        return pts[0].temp_c
    if target_ts >= pts[-1].ts:
        return pts[-1].temp_c
    for idx in range(len(pts) - 1):
        p0, p1 = pts[idx], pts[idx + 1]
        if p0.ts <= target_ts <= p1.ts:
            span = p1.ts - p0.ts
            if span <= 0:
                return p0.temp_c
            ratio = Decimal(target_ts - p0.ts) / Decimal(span)
            return p0.temp_c + (p1.temp_c - p0.temp_c) * ratio
    return min(pts, key=lambda p: abs(p.ts - target_ts)).temp_c


def _nearest_forecast_point(
    day_points: Sequence[HourlyForecastPoint],
    target_ts: int,
) -> HourlyForecastPoint | None:
    if not day_points:
        return None
    return min(day_points, key=lambda p: abs(p.ts - target_ts))


def _resolve_effective_wind(
    latest: ObservationReading | None,
    nearest_fc: HourlyForecastPoint | None,
) -> tuple[int | None, Decimal | None, Decimal | None]:
    """Resolve (wind_dir_deg, wind_speed_kmh, wind_gust_kmh).

    When METAR explicitly reports a wind group (including calm 00000KT or variable VRB where
    wind_dir_deg is None while wind_speed_kmh is present), trust METAR and NEVER substitute
    Open-Meteo forecast wind direction. Only fall back to forecast wind when the station
    observation has no wind data at all (e.g., HKO text readings).
    """
    if latest is not None and (
        latest.wind_dir_deg is not None
        or latest.wind_speed_kmh is not None
        or latest.wind_gust_kmh is not None
    ):
        return latest.wind_dir_deg, latest.wind_speed_kmh, latest.wind_gust_kmh
    if nearest_fc is not None:
        return nearest_fc.wind_direction_deg, nearest_fc.wind_speed_kmh, None
    return None, None, None


def _early_baseline_median(values: Sequence[Decimal]) -> Decimal:
    """Robust baseline using median of up to the first 3 historical bids (ignores transient 1-tick pulls)."""
    window = sorted(values[:3])
    return window[len(window) // 2]


def _resolve_climate_overrides(
    station: StationSpec,
    city_ov: CityOverride | None,
) -> tuple[tuple[tuple[int, int], ...], bool]:
    if (
        city_ov is not None
        and city_ov.foehn_sector_start_deg is not None
        and city_ov.foehn_sector_end_deg is not None
    ):
        foehn_sectors: tuple[tuple[int, int], ...] = (
            (city_ov.foehn_sector_start_deg, city_ov.foehn_sector_end_deg),
        )
    else:
        foehn_sectors = station.foehn_wind_sectors
    is_coastal = (
        city_ov.is_coastal_override
        if (city_ov is not None and city_ov.is_coastal_override is not None)
        else station.is_coastal
    )
    return foehn_sectors, is_coastal


def _compute_observed_extremes(
    station: StationSpec,
    truth: StationDailyTruth,
) -> tuple[Decimal | None, Decimal | None, Decimal | None]:
    """Return (obs_max_u, obs_max_c, latest_c) combining day_readings and settlement bounds."""
    if not truth.day_readings and truth.latest_reading is None:
        return None, None, None
    readings = truth.day_readings or ((truth.latest_reading,) if truth.latest_reading else ())
    latest_c = truth.latest_reading.temp_c if truth.latest_reading else readings[-1].temp_c
    max_reading_c = max(r.temp_c for r in readings)
    obs_max_u = temp_c_to_unit(max_reading_c, station.unit)
    if truth.max_lower_bound is not None:
        continuous_lb_u = Decimal(truth.max_lower_bound) - Decimal("0.5")
        if continuous_lb_u > obs_max_u:
            obs_max_u = continuous_lb_u
    obs_max_c = obs_max_u if station.unit == "C" else f_to_c_exact(obs_max_u)
    return obs_max_u, obs_max_c, latest_c


def _compute_thermal_slope(
    readings: Sequence[ObservationReading],
) -> Decimal | None:
    """Compute recent heating rate (°C/h) using a reading 30–135 minutes prior to latest."""
    if len(readings) < 2:
        return None
    latest = readings[-1]
    candidates = [
        r
        for r in readings[:-1]
        if 1800 <= (latest.obs_ts - r.obs_ts) <= 8100
    ]
    if not candidates:
        return None
    # Prefer gap closest to 60 minutes
    ref = min(candidates, key=lambda r: abs((latest.obs_ts - r.obs_ts) - 3600))
    dt_hours = Decimal(latest.obs_ts - ref.obs_ts) / Decimal("3600")
    if dt_hours <= _ZERO:
        return None
    return (latest.temp_c - ref.temp_c) / dt_hours


def _compute_dewpoint_delta(readings: Sequence[ObservationReading]) -> Decimal | None:
    """Return latest minus prior dewpoint (°C) over a 30–150 minute window."""
    if len(readings) < 2:
        return None
    latest = readings[-1]
    if latest.dewpoint_c is None:
        return None
    candidates = [
        r
        for r in readings[:-1]
        if r.dewpoint_c is not None and 1800 <= (latest.obs_ts - r.obs_ts) <= 9000
    ]
    if not candidates:
        return None
    ref = min(candidates, key=lambda r: abs((latest.obs_ts - r.obs_ts) - 3600))
    assert ref.dewpoint_c is not None
    return latest.dewpoint_c - ref.dewpoint_c


def _compute_nwp_bias(
    readings: Sequence[ObservationReading],
    day_points: Sequence[HourlyForecastPoint],
    now_ts: float,
) -> Decimal | None:
    if not readings or not day_points:
        return None
    recent = [r for r in readings if (now_ts - r.obs_ts) <= 12600.0][-3:]
    if not recent:
        recent = list(readings[-2:])
    diffs: list[Decimal] = []
    for r in recent:
        fc_t = _interpolate_forecast_temp_c(day_points, r.obs_ts)
        if fc_t is not None:
            diffs.append(r.temp_c - fc_t)
    if not diffs:
        return None
    return sum(diffs, _ZERO) / Decimal(len(diffs))


def _resolve_effective_peak_hour(
    *,
    station: StationSpec,
    truth: StationDailyTruth,
    summary: CityWeatherSummary,
    peak_hour_cfg: int,
    city_ov: CityOverride | None,
    now_ts: float,
) -> tuple[float, int, int]:
    """Compute effective peak hour along with S4 rain-rebound and S6 sea-breeze delay scores."""
    base_peak = (
        float(summary.max_temp_hour)
        if summary.max_temp_hour is not None
        else float(peak_hour_cfg)
    )
    eff_peak = base_peak
    readings = truth.day_readings or ((truth.latest_reading,) if truth.latest_reading else ())
    slope = _compute_thermal_slope(readings)
    sunset_cap = max(base_peak, float(summary.sunset_hour) - 0.5)

    # S4: Pre-peak rain followed by dry solar rebound in next 1-3h
    s4 = 0
    if summary.rain_hours and any(
        6 <= hr <= min(int(base_peak), summary.local_hour) for hr in summary.rain_hours
    ):
        fut_pts = [
            pt
            for pt in summary.day_points
            if now_ts < pt.ts <= now_ts + 3 * 3600
        ]
        dry_sun_rads = [
            pt.shortwave_radiation
            for pt in fut_pts
            if pt.precip_mm <= _ZERO and pt.precip_prob < Decimal("35")
        ]
        max_rad = max(dry_sun_rads, default=_ZERO)
        if max_rad >= Decimal("600"):
            s4 = 15
        elif max_rad >= Decimal("450"):
            s4 = 12
        if s4 > 0 and slope is not None and slope >= Decimal("0.2"):
            s4 = min(20, s4 + 5)
        if s4 >= 12:
            eff_peak = min(sunset_cap, max(eff_peak, base_peak + 1.5))

    # S6: Coastal sea-breeze delay / persistent offshore wind
    s6 = 0
    _, is_coastal = _resolve_climate_overrides(station, city_ov)
    latest = truth.latest_reading
    if is_coastal and latest is not None:
        nearest_fc = _nearest_forecast_point(summary.day_points, int(now_ts))
        wind_dir, _, _ = _resolve_effective_wind(latest, nearest_fc)
        sb_hour = float(
            station.typical_seabreeze_hour
            if station.typical_seabreeze_hour is not None
            else max(12, int(base_peak) - 2)
        )
        if (
            summary.local_float_hour >= sb_hour - 0.5
            and wind_dir is not None
            and station.onshore_wind_sectors
            and not is_wind_in_sectors(wind_dir, station.onshore_wind_sectors)
            and (slope is None or slope >= _ZERO)
        ):
            fc_onshore = any(
                is_wind_in_sectors(pt.wind_direction_deg, station.onshore_wind_sectors)
                for pt in summary.day_points
                if now_ts - 1800 <= pt.ts <= now_ts + 3600
            )
            if fc_onshore or summary.local_float_hour >= sb_hour:
                s6 = 12
                eff_peak = min(sunset_cap, max(eff_peak, base_peak + 1.0))

    return eff_peak, s4, s6


def compute_reversal_score(
    *,
    station: StationSpec,
    truth: StationDailyTruth,
    summary: CityWeatherSummary,
    consensus_market: MarketOutcomeSpec,
    next_market: MarketOutcomeSpec,
    book_hub: OrderBookHub,
    peak_hour_cfg: int,
    city_ov: CityOverride | None,
    now_ts: float,
) -> ReversalScoreBreakdown:
    """Compute S1-S8 weighted reversal score and effective delayed peak hour."""
    readings = truth.day_readings or ((truth.latest_reading,) if truth.latest_reading else ())
    latest = truth.latest_reading
    slope = _compute_thermal_slope(readings)
    bias_c = _compute_nwp_bias(readings, summary.day_points, now_ts)
    eff_peak, s4, s6 = _resolve_effective_peak_hour(
        station=station,
        truth=truth,
        summary=summary,
        peak_hour_cfg=peak_hour_cfg,
        city_ov=city_ov,
        now_ts=now_ts,
    )

    signals: list[str] = []

    # S1: NWP cold bias (max 25)
    s1 = 0
    if bias_c is not None:
        if bias_c >= Decimal("1.2"):
            s1 = 25
        elif bias_c >= Decimal("0.8"):
            s1 = 18
        elif bias_c >= Decimal("0.5"):
            s1 = 10
    if s1 > 0 and bias_c is not None:
        signals.append(f"S1实况偏暖+{bias_c:.1f}C({s1})")

    # S2: Pre-peak thermal slope (max 15)
    s2 = 0
    if slope is not None and (eff_peak - summary.local_float_hour) >= 0.75:
        if slope >= Decimal("1.0"):
            s2 = 15
        elif slope >= Decimal("0.5"):
            s2 = 10
        elif (
            slope >= Decimal("0.3")
            and latest is not None
            and truth.max_upper_bound is not None
            and latest.max_possible_settlement >= truth.max_upper_bound
        ):
            s2 = 6
    if s2 > 0 and slope is not None:
        signals.append(f"S2升温斜率{slope:.1f}C/h({s2})")

    # S3: Foehn / adiabatic dry subsidence (max 25)
    s3 = 0
    foehn_sectors, _ = _resolve_climate_overrides(station, city_ov)
    nearest_fc = _nearest_forecast_point(summary.day_points, int(now_ts))
    wind_dir, wind_spd, wind_gust = _resolve_effective_wind(latest, nearest_fc)
    dew_c = (
        latest.dewpoint_c
        if (latest is not None and latest.dewpoint_c is not None)
        else (nearest_fc.dewpoint_c if nearest_fc is not None else None)
    )

    has_foehn_flow = (wind_spd is not None and wind_spd >= Decimal("12")) or (
        wind_gust is not None and wind_gust >= Decimal("20")
    )
    in_foehn = is_wind_in_sectors(wind_dir, foehn_sectors) and has_foehn_flow
    strong_wind = (wind_spd is not None and wind_spd >= Decimal("18")) or (
        wind_gust is not None and wind_gust >= Decimal("28")
    )
    dew_delta = _compute_dewpoint_delta(readings)
    rh_drop = False
    if dew_delta is None:
        rh_pts_past = [
            pt.relative_humidity_pct
            for pt in summary.day_points
            if pt.relative_humidity_pct is not None and now_ts - 7200 <= pt.ts <= now_ts
        ]
        rh_pts_fut = [
            pt.relative_humidity_pct
            for pt in summary.day_points
            if pt.relative_humidity_pct is not None and now_ts < pt.ts <= now_ts + 7200
        ]
        if rh_pts_past and rh_pts_fut:
            min_fut_rh = min(rh_pts_fut)
            rh_drop = min_fut_rh <= Decimal("35") and (max(rh_pts_past) - min_fut_rh) >= Decimal("15")
    high_spread_warming = (
        latest is not None
        and dew_c is not None
        and (latest.temp_c - dew_c) >= Decimal("15")
        and (slope is not None and slope > _ZERO)
    )
    dry_plunge = (dew_delta is not None and dew_delta <= Decimal("-2.0")) or high_spread_warming or rh_drop

    if in_foehn:
        s3 = 10 + (10 if dry_plunge else 0) + (5 if strong_wind else 0)
    elif dry_plunge and strong_wind and (slope is None or slope >= Decimal("0.5")):
        s3 = 15
    if s3 > 0:
        signals.append(f"S3焚风干燥下沉({s3})")

    if s4 > 0:
        signals.append(f"S4雨后辐射反弹({s4})")

    # S5: Quantization / bucket upper-bound proximity (max 15)
    s5 = 0
    obs_max_u, _, _ = _compute_observed_extremes(station, truth)
    _, b_hi_u = bucket_continuous_bounds(consensus_market.bound)
    b_state = evaluate_bucket_settlement_state(consensus_market.bound, truth, "highest")
    if b_state == "QUANTIZATION_AMBIGUOUS":
        s5 = 15
    elif obs_max_u is not None and b_hi_u is not None:
        gap_u = max(_ZERO, b_hi_u - obs_max_u)
        if gap_u <= Decimal("0.25"):
            s5 = 15
        elif gap_u < Decimal("0.50"):
            s5 = 10
    if s5 > 0:
        signals.append(f"S5上界逼近({s5})")

    if s6 > 0:
        signals.append(f"S6海风延迟({s6})")

    # S7: Cloud clearing / solar jump (max 10)
    s7 = 0
    past_pts = [pt for pt in summary.day_points if now_ts - 7200 <= pt.ts <= now_ts]
    fut_pts_2h = [pt for pt in summary.day_points if now_ts < pt.ts <= now_ts + 7200]
    if past_pts and fut_pts_2h:
        past_clouds = [pt.cloud_cover_pct for pt in past_pts if pt.cloud_cover_pct is not None]
        fut_clouds = [pt.cloud_cover_pct for pt in fut_pts_2h if pt.cloud_cover_pct is not None]
        past_min_rad = min(pt.shortwave_radiation for pt in past_pts)
        fut_max_rad = max(pt.shortwave_radiation for pt in fut_pts_2h)
        cloud_cleared = (
            bool(past_clouds and fut_clouds)
            and max(past_clouds) >= Decimal("65")
            and (max(past_clouds) - min(fut_clouds)) >= Decimal("25")
        )
        solar_jump = fut_max_rad >= Decimal("450") and (fut_max_rad - past_min_rad) >= Decimal("150")
        if cloud_cleared and solar_jump:
            s7 = 10
            signals.append(f"S7云散辐照跃升({s7})")

    # S8: Orderbook 15m smart-money momentum (max 10)
    s8 = 0
    next_hist = book_hub.get_price_history(
        next_market.yes_token_id, since_ts=now_ts - 900.0, until_ts=now_ts
    )
    next_bids = [s.best_bid for s in next_hist if s.best_bid is not None]
    if len(next_bids) >= 2:
        base_next = _early_baseline_median(next_bids[:-1])
        cur_next = next_bids[-1]
        if (
            base_next > _ZERO
            and (cur_next - base_next) >= Decimal("0.02")
            and (cur_next - base_next) / base_next >= Decimal("0.50")
        ):
            s8 = 10
    if s8 == 0:
        b_hist = book_hub.get_price_history(
            consensus_market.yes_token_id, since_ts=now_ts - 900.0, until_ts=now_ts
        )
        b_bids = [s.best_bid for s in b_hist if s.best_bid is not None]
        if len(b_bids) >= 2:
            base_b = _early_baseline_median(b_bids[:-1])
            if (base_b - b_bids[-1]) >= Decimal("0.04"):
                s8 = 10
    if s8 > 0:
        signals.append(f"S8盘口异动({s8})")

    total = s1 + s2 + s3 + s4 + s5 + s6 + s7 + s8
    return ReversalScoreBreakdown(
        s1_warm_bias=s1,
        s2_thermal_slope=s2,
        s3_foehn_dry=s3,
        s4_rain_rebound=s4,
        s5_boundary=s5,
        s6_seabreeze_delay=s6,
        s7_cloud_clearing=s7,
        s8_book_momentum=s8,
        total_score=total,
        effective_peak_hour=eff_peak,
        bias_c=bias_c,
        slope_c_per_h=slope,
        active_signals=tuple(signals),
    )


def score_to_win_prob(score: int) -> Decimal:
    """Conservative piecewise-linear score -> breakout win probability mapping."""
    if score <= 0:
        return Decimal("0.050")
    if score < 45:
        p = (Decimal(score) * Decimal("0.22")) / Decimal("45")
        return max(Decimal("0.050"), p.quantize(Decimal("0.001")))
    if score < 60:
        p = Decimal("0.22") + (Decimal(score - 45) * Decimal("0.13")) / Decimal("15")
        return p.quantize(Decimal("0.001"))
    if score < 75:
        p = Decimal("0.35") + (Decimal(score - 60) * Decimal("0.15")) / Decimal("15")
        return p.quantize(Decimal("0.001"))
    if score < 90:
        p = Decimal("0.50") + (Decimal(score - 75) * Decimal("0.15")) / Decimal("15")
        return p.quantize(Decimal("0.001"))
    p = Decimal("0.65") + Decimal(score - 90) * Decimal("0.005")
    return min(Decimal("0.720"), p.quantize(Decimal("0.001")))


def _select_consensus_pair(
    *,
    open_ladder: Sequence[MarketOutcomeSpec],
    book_hub: OrderBookHub,
    strategy: StrategyConfig,
) -> tuple[MarketOutcomeSpec, MarketOutcomeSpec, BinaryTopOfBook] | None:
    """Pick the highest-bid non-top consensus bucket B (with adjacent B+1)."""
    best_pair: tuple[Decimal, MarketOutcomeSpec, MarketOutcomeSpec, BinaryTopOfBook] | None = None
    floor = strategy.reversal_consensus_min_bid - Decimal("0.05")
    for idx in range(len(open_ladder) - 1):
        b_mkt = open_ladder[idx]
        if b_mkt.bound.hi_int is None:
            continue
        b_top = book_hub.top_of_book(b_mkt.yes_token_id)
        if b_top is None or b_top.best_bid is None:
            continue
        if floor <= b_top.best_bid <= Decimal("0.99"):
            if best_pair is None or b_top.best_bid > best_pair[0]:
                best_pair = (b_top.best_bid, b_mkt, open_ladder[idx + 1], b_top)
    if best_pair is None:
        return None
    return best_pair[1], best_pair[2], best_pair[3]


def evaluate_high_temp_reversal(
    *,
    strategy: StrategyConfig,
    event: WeatherEventSpec,
    truth: StationDailyTruth,
    forecast: Sequence[HourlyForecastPoint],
    book_hub: OrderBookHub,
    timer: DebounceSustainTimer | RollingDutyCycleTimer,
    now_ts: float,
    settings: RuntimeSettings | None = None,
    weather_summary: CityWeatherSummary | None = None,
    ai_decision: Literal["PASS", "MELTDOWN"] | None = None,
    hard_min_peak_minute_override: int | None = None,
    active_event_ids: set[str] | None = None,
    blocked_token_ids: set[str] | None = None,
) -> list[CandidateEvaluation]:
    """Evaluate Type-A upward breakout reversal opportunities for highest-temp events."""
    if strategy.strategy_type != "high_temp_reversal":
        return []
    if not strategy.enabled or not event.is_tradable or event.verification.station is None:
        return []
    if event.category != "highest" or strategy.market_category == "lowest":
        return []

    station = event.verification.station
    eff_settings = settings or RuntimeSettings()
    city_ov = eff_settings.city_overrides.get(station.city)
    if (city_ov is not None and not city_ov.enabled) or (station.city in strategy.disabled_cities):
        return []

    open_ladder = sorted(
        [m for m in event.markets if not m.closed and not m.resolved and m.accepting_orders],
        key=lambda m: m.bound.sort_key,
    )
    if len(open_ladder) < 2:
        return []

    # Refresh tick_size overrides from live book hub
    open_ladder = [
        replace(m, tick_size=lt)
        if (lt := (book_hub.get_tick_size(m.yes_token_id) or book_hub.get_tick_size(m.no_token_id)))
        is not None
        and lt > _ZERO
        and lt != m.tick_size
        else m
        for m in open_ladder
    ]

    picked = _select_consensus_pair(open_ladder=open_ladder, book_hub=book_hub, strategy=strategy)
    if picked is None:
        return []
    b_mkt, next_mkt, b_yes_top = picked

    tz = ZoneInfo(station.tz_name)
    local_dt = datetime.fromtimestamp(now_ts, tz=tz)
    summary = weather_summary or build_city_weather_summary(
        station=station,
        forecast=forecast,
        target_date=event.target_date,
        now_ts=now_ts,
        peak_tolerance_deg=eff_settings.peak_tolerance_deg,
        trough_tolerance_deg=eff_settings.trough_tolerance_deg,
        prob_threshold=eff_settings.weather_risk_prob_threshold,
    )
    peak_hour_cfg = resolve_station_peak_hour(
        station=station,
        settings=eff_settings,
        hard_min_peak_minute_override=hard_min_peak_minute_override,
    )

    is_buy_no = strategy.reversal_target_mode == "buy_consensus_no"
    target_mkt = b_mkt if is_buy_no else next_mkt
    target_outcome: Literal["YES", "NO"] = "NO" if is_buy_no else "YES"
    target_token_id = b_mkt.no_token_id if is_buy_no else next_mkt.yes_token_id
    counter_token_id = b_mkt.yes_token_id if is_buy_no else next_mkt.no_token_id

    b_no_top = book_hub.top_of_book(b_mkt.no_token_id)
    next_yes_top = book_hub.top_of_book(next_mkt.yes_token_id)

    reasons: list[str] = []

    # Resolve target quote, depth, spread, and exit liquidity
    if is_buy_no:
        raw_ask = (
            b_no_top.best_ask
            if (b_no_top is not None and b_no_top.best_ask is not None)
            else (_ONE - b_yes_top.best_bid)
        )
        entry_ask = quantize_price_to_tick(raw_ask, target_mkt.tick_size)
        mirror_depth = (b_yes_top.best_bid_size * (_ONE - b_yes_top.best_bid)).quantize(Decimal("0.01"))
        eff_ask_depth = max(b_no_top.ask_depth_usdc if b_no_top is not None else _ZERO, mirror_depth)
        spread = (
            b_no_top.spread
            if (b_no_top is not None and b_no_top.spread is not None)
            else (b_yes_top.spread if b_yes_top.spread is not None else _ZERO)
        )
        has_exit_bid = (b_no_top is not None and b_no_top.best_bid is not None) or (
            b_yes_top.best_ask is not None and b_yes_top.best_ask < _ONE
        )
        mirror_bid_depth = (
            (b_yes_top.best_ask_size * (_ONE - b_yes_top.best_ask)).quantize(Decimal("0.01"))
            if (b_yes_top.best_ask is not None and b_yes_top.best_ask < _ONE)
            else _ZERO
        )
        eff_bid_depth = max(
            b_no_top.bid_depth_usdc if b_no_top is not None else _ZERO,
            mirror_bid_depth,
        )
        exit_bid_ok = has_exit_bid and (
            strategy.min_bid_depth_usdc <= _ZERO or eff_bid_depth >= strategy.min_bid_depth_usdc
        )
        ref_updated_ts = (
            b_no_top.updated_ts
            if (b_no_top is not None and b_no_top.updated_ts > 0)
            else b_yes_top.updated_ts
        )
        disp_bid = (
            b_no_top.best_bid
            if (b_no_top is not None and b_no_top.best_bid is not None)
            else ((_ONE - b_yes_top.best_ask) if b_yes_top.best_ask is not None else None)
        )
    else:
        if next_yes_top is None or next_yes_top.best_ask is None or next_yes_top.spread is None:
            return []
        entry_ask = quantize_price_to_tick(next_yes_top.best_ask, target_mkt.tick_size)
        eff_ask_depth = next_yes_top.ask_depth_usdc
        spread = next_yes_top.spread
        eff_bid_depth = next_yes_top.bid_depth_usdc
        exit_bid_ok = next_yes_top.best_bid is not None and (
            strategy.min_bid_depth_usdc <= _ZERO
            or eff_bid_depth >= strategy.min_bid_depth_usdc
        )
        ref_updated_ts = next_yes_top.updated_ts
        disp_bid = next_yes_top.best_bid

    # Compute S1-S8 score
    breakdown = compute_reversal_score(
        station=station,
        truth=truth,
        summary=summary,
        consensus_market=b_mkt,
        next_market=next_mkt,
        book_hub=book_hub,
        peak_hour_cfg=peak_hour_cfg,
        city_ov=city_ov,
        now_ts=now_ts,
    )

    # P4: Data freshness & settlement state
    b_state = evaluate_bucket_settlement_state(b_mkt.bound, truth, "highest")
    next_state = evaluate_bucket_settlement_state(next_mkt.bound, truth, "highest")
    cond_book_fresh = not (ref_updated_ts > 0 and (now_ts - ref_updated_ts) > 120.0)
    cond_data_fresh = (
        truth.is_fresh
        and truth.obs_count > 0
        and not summary.is_stale
        and not summary.is_fallback
        and cond_book_fresh
    )
    if not cond_data_fresh:
        reasons.append("METAR/预报或盘口数据未就绪或已过期")

    cond_state_ok = b_state != "LOCKED_WIN" and (is_buy_no or next_state != "ELIMINATED")
    if not cond_state_ok:
        reasons.append(f"结算状态不可博弈反转 (B={b_state}, B+1={next_state})")

    # P1: Consensus range, target price, spread, liquidity, Type-A positioning
    cond_consensus = (
        strategy.reversal_consensus_min_bid <= b_yes_top.best_bid <= strategy.reversal_consensus_max_bid
    )
    if not cond_consensus:
        reasons.append(
            f"共识档 {b_mkt.bound.label} 买一 {b_yes_top.best_bid:.3f} 超出 [{strategy.reversal_consensus_min_bid}, {strategy.reversal_consensus_max_bid}]"
        )

    obs_max_u, obs_max_c, latest_obs_c = _compute_observed_extremes(station, truth)
    b_lo_u, b_hi_u = bucket_continuous_bounds(b_mkt.bound)
    cond_type_a = (
        obs_max_u is not None
        and (b_lo_u is None or obs_max_u >= b_lo_u - Decimal("0.6"))
    )
    if not cond_type_a:
        reasons.append("实测最高温尚未接近共识档下界(非A型向上冲击)")

    cond_price = strategy.reversal_min_entry_price <= entry_ask <= strategy.reversal_max_entry_price
    if not cond_price:
        reasons.append(
            f"入场卖一 {entry_ask:.3f} 超出 [{strategy.reversal_min_entry_price}, {strategy.reversal_max_entry_price}]"
        )

    cond_spread = strategy.min_spread <= spread <= strategy.max_spread
    if not cond_spread:
        reasons.append(f"点差 {spread:.4f} 超出 [{strategy.min_spread}, {strategy.max_spread}]")

    cond_liquidity = eff_ask_depth >= strategy.min_ask_depth_usdc and exit_bid_ok
    if eff_ask_depth < strategy.min_ask_depth_usdc:
        reasons.append(f"卖盘深度 ${eff_ask_depth:.1f} < ${strategy.min_ask_depth_usdc}")
    elif not exit_bid_ok:
        reasons.append(
            f"缺少买盘退出支撑 (买盘深度 ${eff_bid_depth:.1f} < ${strategy.min_bid_depth_usdc})"
        )

    # P2: Time window before effective peak + buffer (bypassed when fresh METAR already eliminated B for NO snipe)
    confirmed_no_snipe = is_buy_no and b_state == "ELIMINATED" and truth.is_fresh
    peak_cutoff = breakdown.effective_peak_hour + float(strategy.reversal_peak_buffer_hours)
    if confirmed_no_snipe:
        cond_time = local_dt.date() >= event.target_date
    else:
        cond_time = (
            local_dt.date() == event.target_date
            and summary.local_float_hour >= 10.0
            and summary.local_float_hour < peak_cutoff
        )
    if not cond_time:
        reasons.append(
            f"不在有效峰值前时间窗 (当前{summary.local_float_hour:.1f}h, 截止{peak_cutoff:.1f}h)"
        )

    # P3: Remaining break gap vs bias-adjusted projected peak upside (no double-counting realized bias)
    cond_gap = False
    if confirmed_no_snipe:
        cond_gap = True
    elif obs_max_c is not None and latest_obs_c is not None and b_hi_u is not None:
        hi_thresh_c = b_hi_u if station.unit == "C" else f_to_c_exact(b_hi_u)
        gap_c = max(_ZERO, hi_thresh_c - obs_max_c)
        if summary.future_max_c is not None:
            fc_ceil_c = summary.future_max_c
        elif summary.today_max_c is not None:
            fc_ceil_c = summary.today_max_c
        else:
            fc_ceil_c = obs_max_c
        bonus_c = (
            (Decimal("0.8") if breakdown.s3_foehn_dry >= 15 else _ZERO)
            + (Decimal("0.7") if breakdown.s4_rain_rebound >= 12 else _ZERO)
        )
        projected_peak_c = fc_ceil_c + max(_ZERO, breakdown.bias_c or _ZERO) + bonus_c
        upside_c = max(_ZERO, projected_peak_c - obs_max_c)
        cond_gap = gap_c <= strategy.reversal_hard_max_gap_c and gap_c <= max(
            Decimal("0.35"), upside_c
        )
        if not cond_gap:
            reasons.append(
                f"突破空间不足 (缺口{gap_c:.2f}°C, 上限{strategy.reversal_hard_max_gap_c}°C/潜力{upside_c:.2f}°C)"
            )
    else:
        reasons.append("缺少共识档连续上界或实况温度")

    # Vetoes
    readings = truth.day_readings or ((truth.latest_reading,) if truth.latest_reading else ())
    consec_cooling = (
        len(readings) >= 3
        and readings[-1].temp_c < readings[-2].temp_c < readings[-3].temp_c
    )
    drawdown_cooling = (
        obs_max_c is not None
        and latest_obs_c is not None
        and (obs_max_c - latest_obs_c) >= Decimal("0.8")
    )
    veto_post_peak_cool = (
        not confirmed_no_snipe
        and summary.local_float_hour >= breakdown.effective_peak_hour
        and (consec_cooling or drawdown_cooling)
    )
    if veto_post_peak_cool:
        reasons.append("一票否决: 已过有效峰值且实测连续降温/明显回落")

    near_fc = [pt for pt in summary.day_points if (now_ts - 1800) <= pt.ts <= (now_ts + 7200)]
    has_severe_storm = ai_decision == "MELTDOWN" or any(
        pt.weather_code in SEVERE_STORM_WMO_CODES for pt in near_fc
    )
    has_active_unstable = (
        strategy.weather_risk_enabled
        and breakdown.s4_rain_rebound < 12
        and any(
            pt.weather_code in UNSTABLE_WMO_CODES
            for pt in summary.day_points
            if now_ts <= pt.ts <= (now_ts + 5400)
        )
    )
    veto_storm = not confirmed_no_snipe and (has_severe_storm or has_active_unstable)
    if veto_storm:
        reasons.append("一票否决: 强对流雷暴或峰前持续不稳定降水压制")

    veto_dup = (active_event_ids is not None and event.event_id in active_event_ids) or (
        blocked_token_ids is not None and target_token_id in blocked_token_ids
    )
    if veto_dup:
        if blocked_token_ids is not None and target_token_id in blocked_token_ids:
            reasons.append("一票否决: 对手方向或同标的已有持仓/在途买单")
        else:
            reasons.append("一票否决: 同事件已有反转持仓或活跃买单")

    # Score & Post-Fee Net EV gate
    cond_score = confirmed_no_snipe or (breakdown.total_score >= strategy.reversal_min_score)
    if not cond_score:
        reasons.append(
            f"反转总分 {breakdown.total_score} < 阈值 {strategy.reversal_min_score}"
        )

    win_prob = (
        Decimal("0.990")
        if confirmed_no_snipe
        else score_to_win_prob(breakdown.total_score)
    )
    submit_price = quantize_price_to_tick(
        min(
            strategy.reversal_max_entry_price,
            quantize_price_to_tick(entry_ask + eff_settings.max_slippage, target_mkt.tick_size),
            Decimal("0.50"),
        ),
        target_mkt.tick_size,
    )
    net_ev = target_mkt.fee_schedule.net_ev_per_usdc(
        win_prob=win_prob,
        fill_price=submit_price,
        is_maker=False,
    )
    cond_ev = (
        True
        if strategy.min_net_ev_per_usdc <= _ZERO
        else (net_ev >= strategy.min_net_ev_per_usdc)
    )
    if not cond_ev:
        reasons.append(
            f"费后净 EV {net_ev:.4f} < {strategy.min_net_ev_per_usdc} (胜率={win_prob:.1%})"
        )

    order_amount, shares = compute_order_sizing(strategy, submit_price)
    cond_min_shares = shares >= target_mkt.min_order_size and order_amount >= _ONE
    if not cond_min_shares:
        reasons.append(f"下单份额 {shares} < 最小要求 {target_mkt.min_order_size}")

    cond_passed = (
        cond_data_fresh
        and cond_state_ok
        and cond_consensus
        and cond_type_a
        and cond_price
        and cond_spread
        and cond_liquidity
        and cond_time
        and cond_gap
        and not veto_post_peak_cool
        and not veto_storm
        and not veto_dup
        and cond_score
        and cond_ev
        and cond_min_shares
    )

    t_snap = timer.record(
        f"{strategy.id}:{target_token_id}",
        now_ts=now_ts,
        passed=cond_passed,
        sustain_seconds=strategy.sustain_seconds,
        required_ratio=strategy.duty_cycle_ratio,
    )

    sig_text = "+".join(breakdown.active_signals) if breakdown.active_signals else "无活跃加分信号"
    intent: OrderIntent | None = None
    if t_snap.status == "TRIGGERED":
        if strategy.observe_only:
            reasons.append(f"观察模式开启(仅记录信号不实盘下单) [{sig_text}, 总分={breakdown.total_score}]")
        else:
            order_kind = "MARKET_FOK" if strategy.taker_order_type == "FOK" else "MARKET_IOC"
            slot = int(now_ts // max(60, strategy.sustain_seconds or 60))
            intent = OrderIntent(
                idempotency_key=f"{strategy.id}:{target_token_id}:BUY:{slot}",
                strategy_id=strategy.id,
                strategy_type=strategy.strategy_type,
                strategy_name=strategy.name,
                city=station.city,
                station_local_date=event.target_date.isoformat(),
                event_id=event.event_id,
                condition_id=target_mkt.condition_id,
                market_id=target_mkt.market_id,
                market_question=target_mkt.question,
                bucket_label=target_mkt.bound.label,
                token_id=target_token_id,
                counter_token_id=counter_token_id,
                outcome=target_outcome,
                side="BUY",
                order_kind=order_kind,
                limit_price=submit_price,
                amount_usdc=order_amount,
                shares=shares,
                tick_size=target_mkt.tick_size,
                min_order_size=target_mkt.min_order_size,
                neg_risk=event.neg_risk,
                post_only=False,
                reason=(
                    f"{strategy.name} (总分={breakdown.total_score}, p={win_prob:.0%}, "
                    f"EV={net_ev:.2f}, {sig_text})"
                ),
                created_ts=now_ts,
            )

    display_reasons = (
        tuple(reasons)
        if reasons
        else (f"反转信号满足 (总分={breakdown.total_score}, p={win_prob:.0%}, {sig_text})",)
    )
    s_state_target = b_state if is_buy_no else next_state

    return [
        CandidateEvaluation(
            strategy_id=strategy.id,
            strategy_name=strategy.name,
            strategy_type=strategy.strategy_type,
            city=station.city,
            event_id=event.event_id,
            market_id=target_mkt.market_id,
            token_id=target_token_id,
            bucket_label=target_mkt.bound.label,
            outcome=target_outcome,
            tradability=event.verification.tradability,
            settlement_state=s_state_target,
            best_bid=disp_bid,
            best_ask=entry_ask,
            spread=spread,
            ask_depth_usdc=eff_ask_depth,
            net_ev_per_usdc=net_ev,
            peak_passed=cond_time and cond_score and not veto_post_peak_cool and not veto_storm,
            peak_reasons=display_reasons,
            timer=t_snap,
            intent=intent,
            conditions={
                "city": True,
                "peak": cond_time,
                "price": cond_price and cond_consensus,
                "spread": cond_spread,
                "liquidity": cond_liquidity,
                "weather_risk": not veto_storm,
                "temp_ok": cond_type_a and cond_gap and cond_state_ok and not veto_post_peak_cool,
                "score": cond_score,
            },
        )
    ]


def evaluate_reversal_exits(
    *,
    positions: Sequence[OpenPositionView],
    strategies_by_id: dict[str, StrategyConfig],
    events_by_id: dict[str, WeatherEventSpec],
    truths_by_event: dict[str, StationDailyTruth],
    summaries_by_event: dict[str, CityWeatherSummary],
    book_hub: OrderBookHub,
    settings: RuntimeSettings,
    now_ts: float,
) -> list[OrderIntent]:
    """Dedicated take-profit and post-peak time-stop exit evaluator for reversal positions."""
    intents: list[OrderIntent] = []
    for pos in positions:
        strat = strategies_by_id.get(pos.strategy_id)
        if strat is None or strat.strategy_type != "high_temp_reversal" or not strat.reversal_auto_exit_enabled:
            continue
        event = events_by_id.get(pos.event_id)
        if event is None or event.verification.station is None:
            continue
        market = next((m for m in event.markets if m.market_id == pos.market_id), None)
        if market is None or market.resolved or market.closed or not market.accepting_orders:
            continue
        if pos.shares < max(market.min_order_size, Decimal("0.01")):
            continue

        top = book_hub.top_of_book(pos.token_id)
        if top is None or top.best_bid is None:
            continue
        if top.updated_ts > 0 and (now_ts - top.updated_ts) > 120.0:
            continue

        live_tick = book_hub.get_tick_size(pos.token_id) or book_hub.get_tick_size(
            pos.counter_token_id
        )
        eff_tick = (
            live_tick if (live_tick is not None and live_tick > _ZERO) else market.tick_size
        )

        truth = truths_by_event.get(pos.event_id)
        is_locked_win = False
        is_invalidated = False
        if truth is not None and truth.obs_count > 0:
            s_state = evaluate_bucket_settlement_state(market.bound, truth, event.category)
            if truth.is_fresh and (
                (pos.outcome == "NO" and s_state == "ELIMINATED")
                or (pos.outcome == "YES" and s_state == "LOCKED_WIN")
            ):
                is_locked_win = True
            elif (pos.outcome == "NO" and s_state == "LOCKED_WIN") or (
                pos.outcome == "YES" and s_state == "ELIMINATED"
            ):
                is_invalidated = True

        exit_reason: str | None = None
        exit_kind = "EXIT"
        tp_target: Decimal | None = None

        if is_invalidated:
            exit_reason = "反转止损: 结算状态已数学证伪"
            exit_kind = "REV_INV"
        elif not is_locked_win and pos.avg_entry_price > _ZERO:
            tp_target = min(
                Decimal("0.88"),
                pos.avg_entry_price * strat.reversal_take_profit_multiple,
            )
            tp_depth_ok = (
                strat.min_bid_depth_usdc <= _ZERO
                or top.bid_depth_usdc >= strat.min_bid_depth_usdc
            )
            if top.best_bid >= tp_target and tp_depth_ok:
                exit_reason = (
                    f"反转止盈: 买一 {top.best_bid:.3f} 达入场价 {pos.avg_entry_price:.3f} 的 "
                    f"{strat.reversal_take_profit_multiple}x 目标"
                )
                exit_kind = "REV_TP"

        if (
            exit_reason is None
            and not is_locked_win
            and top.best_bid >= max(eff_tick, Decimal("0.02"))
        ):
            station = event.verification.station
            tz = ZoneInfo(station.tz_name)
            local_dt = datetime.fromtimestamp(now_ts, tz=tz)
            summary = summaries_by_event.get(pos.event_id)
            city_ov = settings.city_overrides.get(station.city)
            peak_hour_cfg = resolve_station_peak_hour(
                station=station,
                settings=settings,
            )
            if summary is not None and truth is not None:
                eff_peak, _, _ = _resolve_effective_peak_hour(
                    station=station,
                    truth=truth,
                    summary=summary,
                    peak_hour_cfg=peak_hour_cfg,
                    city_ov=city_ov,
                    now_ts=now_ts,
                )
            elif summary is not None and summary.max_temp_hour is not None:
                eff_peak = float(summary.max_temp_hour)
            else:
                eff_peak = float(peak_hour_cfg)

            cooled = False
            if truth is not None:
                _, obs_max_c, latest_c = _compute_observed_extremes(station, truth)
                if obs_max_c is not None and latest_c is not None:
                    cooled = (obs_max_c - latest_c) >= Decimal("0.5")

            local_float_hour = local_dt.hour + local_dt.minute / 60.0
            stop_hour = eff_peak + float(strat.reversal_time_stop_hours)
            if local_dt.date() > event.target_date or (
                local_dt.date() == event.target_date
                and local_float_hour >= stop_hour
                and (cooled or local_float_hour >= stop_hour + 1.0)
            ):
                exit_reason = (
                    f"反转过峰回收: 已过有效峰值 {eff_peak:.1f}h+{strat.reversal_time_stop_hours}h "
                    f"且未击穿，卖出残值 {top.best_bid:.3f}"
                )
                exit_kind = "REV_TIME"

        if exit_reason is None:
            continue

        if exit_kind == "REV_TP" and tp_target is not None:
            raw_min_sell = min(
                top.best_bid,
                max(eff_tick, tp_target, top.best_bid * Decimal("0.97")),
            )
            min_sell_p = quantize_price_to_tick(raw_min_sell, eff_tick)
        else:
            min_sell_p = quantize_price_to_tick(
                max(eff_tick, top.best_bid * Decimal("0.92")),
                eff_tick,
            )
        slot = int(now_ts // 15)
        intents.append(
            OrderIntent(
                idempotency_key=f"rev_exit:{pos.position_id}:{exit_kind}:{slot}",
                strategy_id=pos.strategy_id,
                strategy_type=strat.strategy_type,
                strategy_name=strat.name,
                city=pos.city,
                station_local_date=pos.station_local_date,
                event_id=pos.event_id,
                condition_id=pos.condition_id,
                market_id=pos.market_id,
                market_question=pos.market_question,
                bucket_label=pos.bucket_label,
                token_id=pos.token_id,
                counter_token_id=pos.counter_token_id,
                outcome=pos.outcome,
                side="SELL",
                order_kind="MARKET_IOC",
                limit_price=min_sell_p,
                amount_usdc=(pos.shares * top.best_bid).quantize(Decimal("0.01")),
                shares=pos.shares,
                tick_size=eff_tick,
                min_order_size=market.min_order_size,
                neg_risk=event.neg_risk,
                post_only=False,
                reason=exit_reason,
                position_id=pos.position_id,
                created_ts=now_ts,
            )
        )

    return intents
