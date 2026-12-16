"""Unit tests for original Weatherbot peak/trough, precipitation timing, cold-front, and breach gates."""

from datetime import date, datetime
from decimal import Decimal
from zoneinfo import ZoneInfo

from weabot.config import CityOverride, RuntimeSettings
from weabot.domain.fees import FeeSchedule
from weabot.domain.models import MarketOutcomeSpec
from weabot.domain.oracle import HourlyForecastPoint
from weabot.domain.partition import MarketBucketInput, validate_event_partition
from weabot.domain.stations import resolve_station
from weabot.domain.weather_risk import (
    build_city_weather_summary,
    check_peak_condition,
    check_trough_condition,
    evaluate_low_no_tier_dead,
    evaluate_low_temp_yes_breach,
    evaluate_weather_risk_gate,
    pick_elimination_tier,
    resolve_effective_peak_time,
    resolve_effective_trough_time,
    resolve_station_peak_hour,
)


def _hourly_points(station_tz: str, day: date, rows: list[tuple[int, str, int, str, int]]) -> list[HourlyForecastPoint]:
    tz = ZoneInfo(station_tz)
    return [
        HourlyForecastPoint(
            ts=int(datetime(day.year, day.month, day.day, hr, 0, tzinfo=tz).timestamp()),
            temp_c=Decimal(temp),
            precip_prob=Decimal(prob),
            precip_mm=Decimal(mm),
            weather_code=wmo,
        )
        for hr, temp, prob, mm, wmo in rows
    ]


def test_multi_peak_and_trough_deferral() -> None:
    # Two peaks within 0.4C: 13:00 (30.0) and 16:00 (29.7) -> defers to 16:00
    peak_hr, max_t = resolve_effective_peak_time(
        [(12, Decimal("29.0")), (13, Decimal("30.0")), (14, Decimal("29.2")), (16, Decimal("29.7")), (18, Decimal("27.0"))],
        tolerance_deg=Decimal("0.4"),
    )
    assert peak_hr == 16
    assert max_t == Decimal("30.0")

    # Trough mirrors peak: 04:00 (10.0) and 07:00 (10.3) -> defers to 07:00
    trough_hr, min_t = resolve_effective_trough_time(
        [(3, Decimal("11.0")), (4, Decimal("10.0")), (5, Decimal("10.8")), (7, Decimal("10.3")), (9, Decimal("13.0"))],
        tolerance_deg=Decimal("0.4"),
    )
    assert trough_hr == 7
    assert min_t == Decimal("10.0")


def test_four_peak_modes_and_hard_redline() -> None:
    st = resolve_station("London")
    assert st is not None
    day = date(2026, 7, 10)
    tz = ZoneInfo(st.tz_name)
    pts = _hourly_points(
        st.tz_name,
        day,
        [(12, "24.0", 0, "0", 0), (15, "27.0", 0, "0", 0), (17, "25.0", 0, "0", 0)],
    )
    # Local 15:30: still in forecast max hour (15:00) -> redline blocks weather/time_or_weather
    t_1530 = datetime(2026, 7, 10, 15, 30, tzinfo=tz).timestamp()
    sm_1530 = build_city_weather_summary(station=st, forecast=pts, target_date=day, now_ts=t_1530)
    ok_or, _ = check_peak_condition(summary=sm_1530, local_date=day, mode="time_or_weather", peak_hour=15)
    assert ok_or is False
    ok_time, _ = check_peak_condition(summary=sm_1530, local_date=day, mode="time_only", peak_hour=15)
    assert ok_time is True

    # Local 16:05: past forecast max hour (15:00) -> time_or_weather & weather_only pass
    t_1605 = datetime(2026, 7, 10, 16, 5, tzinfo=tz).timestamp()
    sm_1605 = build_city_weather_summary(station=st, forecast=pts, target_date=day, now_ts=t_1605)
    assert check_peak_condition(summary=sm_1605, local_date=day, mode="weather_only", peak_hour=18)[0] is True
    assert check_peak_condition(summary=sm_1605, local_date=day, mode="time_and_weather", peak_hour=18)[0] is False
    assert check_peak_condition(summary=sm_1605, local_date=day, mode="time_and_weather", peak_hour=16)[0] is True


def test_high_temp_timing_scenarios_and_ai_storm_exemption() -> None:
    st = resolve_station("London")
    assert st is not None
    day = date(2026, 7, 10)
    tz = ZoneInfo(st.tz_name)
    # Rain at 12:00 (Scenario A: before peak 16:00 - 60m = 15:00) + severe storm WMO 95
    pts = _hourly_points(
        st.tz_name,
        day,
        [(12, "23.0", 80, "3.2", 95), (15, "26.0", 10, "0", 1), (18, "24.0", 0, "0", 0)],
    )
    t_1730 = datetime(2026, 7, 10, 17, 30, tzinfo=tz).timestamp()
    sm = build_city_weather_summary(station=st, forecast=pts, target_date=day, now_ts=t_1730)

    cfg = RuntimeSettings(
        weather_risk_enabled=True,
        weather_timing_risk_enabled=True,
        weather_timing_delay_minutes=60,
        weather_timing_buffer_minutes=60,
        weather_risk_max_amount=Decimal("2.0"),
        peak_default_hour=16,
    )
    # Without AI PASS -> severe storm hard blocks
    res_block = evaluate_weather_risk_gate(summary=sm, category="highest", settings=cfg)
    assert res_block.can_trade is False
    assert res_block.scenario == "SEVERE_STORM"

    # With AI PASS -> exempts severe storm, falls through to Scenario A limited allowance (17:30 >= 16+1h)
    res_pass = evaluate_weather_risk_gate(summary=sm, category="highest", settings=cfg, ai_decision="PASS")
    assert res_pass.can_trade is True
    assert res_pass.should_limit is True
    assert res_pass.max_amount_usdc == Decimal("2.0")
    assert res_pass.ai_exempted is True


def test_low_temp_cold_front_and_elimination_tiers() -> None:
    st = resolve_station("London")
    assert st is not None
    day = date(2026, 7, 10)
    tz = ZoneInfo(st.tz_name)
    # Observed min 10.0C at 06:00, future re-dip to 9.8C at 23:00 -> cold front threatens 10C bucket [9.5, 10.5)
    pts = _hourly_points(
        st.tz_name,
        day,
        [(6, "10.0", 0, "0", 0), (10, "14.0", 0, "0", 0), (23, "9.8", 0, "0", 0)],
    )
    t_1030 = datetime(2026, 7, 10, 10, 30, tzinfo=tz).timestamp()
    sm = build_city_weather_summary(station=st, forecast=pts, target_date=day, now_ts=t_1030)

    part = validate_event_partition(
        [
            MarketBucketInput("m1", "9°C or below", "9°C or below", "y9", "n9"),
            MarketBucketInput("m2", "10°C", "10°C", "y10", "n10"),
            MarketBucketInput("m3", "11°C or higher", "11°C or higher", "y11", "n11"),
        ],
        default_unit="C",
    )
    markets = [
        MarketOutcomeSpec(
            market_id=b.market_id,
            condition_id=f"c_{b.market_id}",
            question=b.question,
            group_item_title=b.group_item_title,
            slug=b.market_id,
            yes_token_id=b.yes_token_id,
            no_token_id=b.no_token_id,
            bound=b.bound,
            tick_size=Decimal("0.01"),
            min_order_size=Decimal("5"),
            fee_schedule=FeeSchedule(),
        )
        for b in part.buckets
    ]

    # Elimination tier differs by category: highest -> lowest bucket (m1); lowest -> highest bucket (m3)
    assert pick_elimination_tier(markets, "highest") == markets[0]
    assert pick_elimination_tier(markets, "lowest") == markets[2]

    # Cold front guard catches 9.8 <= 9.5 + 0.5 (10.0) on m2 (10C)
    breached, reason = evaluate_low_temp_yes_breach(
        target_market=markets[1],
        all_markets=markets,
        best_bid_by_yes_token={"y9": Decimal("0.01"), "y10": Decimal("0.98"), "y11": Decimal("0.01")},
        summary=sm,
        cold_front_guard=True,
    )
    assert breached is True
    assert "冷锋" in reason

    # Highest bucket (m3: >=11C, lo=10.5) is dead because observed min 10.0 <= 10.5 - 0.5
    assert evaluate_low_no_tier_dead(target_market=markets[2], summary=sm) is True
    # Because 23:00 drops to 9.8C (min_temp_hour=23), 10:30 is blocked by hard trough redline in time_or_weather
    assert check_trough_condition(summary=sm, local_date=day, mode="time_or_weather", trough_hour=8)[0] is False
    # Whereas time_only ignores forecast trough hour and passes at 10:30 >= 08:00
    assert check_trough_condition(summary=sm, local_date=day, mode="time_only", trough_hour=8)[0] is True


def test_low_temp_yes_breach_prefers_fresh_metar_over_nwp() -> None:
    """Fresh METAR must override Open-Meteo false positives (mirrors high-temp Tier1/2 fix)."""
    st = resolve_station("London")
    assert st is not None
    day = date(2026, 7, 10)
    tz = ZoneInfo(st.tz_name)
    # NWP falsely claims a 9.0C overnight low (below the 10C bucket), future stays warm
    pts = _hourly_points(
        st.tz_name,
        day,
        [(6, "9.0", 0, "0", 0), (10, "14.0", 0, "0", 0), (23, "14.0", 0, "0", 0)],
    )
    t_1030 = datetime(2026, 7, 10, 10, 30, tzinfo=tz).timestamp()
    sm = build_city_weather_summary(station=st, forecast=pts, target_date=day, now_ts=t_1030)

    part = validate_event_partition(
        [
            MarketBucketInput("m1", "9°C or below", "9°C or below", "y9", "n9"),
            MarketBucketInput("m2", "10°C", "10°C", "y10", "n10"),
            MarketBucketInput("m3", "11°C or higher", "11°C or higher", "y11", "n11"),
        ],
        default_unit="C",
    )
    markets = [
        MarketOutcomeSpec(
            market_id=b.market_id,
            condition_id=f"c_{b.market_id}",
            question=b.question,
            group_item_title=b.group_item_title,
            slug=b.market_id,
            yes_token_id=b.yes_token_id,
            no_token_id=b.no_token_id,
            bound=b.bound,
            tick_size=Decimal("0.01"),
            min_order_size=Decimal("5"),
            fee_schedule=FeeSchedule(),
        )
        for b in part.buckets
    ]
    bids = {"y9": Decimal("0.01"), "y10": Decimal("0.98"), "y11": Decimal("0.01")}

    # 1. No fresh METAR -> NWP false positive still blocks (original behaviour preserved)
    b_nwp, reason_nwp = evaluate_low_temp_yes_breach(
        target_market=markets[1],
        all_markets=markets,
        best_bid_by_yes_token=bids,
        summary=sm,
        cold_front_guard=True,
    )
    assert b_nwp is True
    assert "已跌破档位下界" in reason_nwp

    # 2. Fresh METAR says the daily min sits inside the bucket -> NWP claim is ignored
    b_metar, _ = evaluate_low_temp_yes_breach(
        target_market=markets[1],
        all_markets=markets,
        best_bid_by_yes_token=bids,
        summary=sm,
        cold_front_guard=True,
        has_fresh_metar=True,
        metar_min_lower_bound=10,
        metar_min_upper_bound=10,
    )
    assert b_metar is False

    # 3. Fresh METAR proves the min already fell below the bucket -> authoritative block
    b_dead, reason_dead = evaluate_low_temp_yes_breach(
        target_market=markets[1],
        all_markets=markets,
        best_bid_by_yes_token=bids,
        summary=sm,
        cold_front_guard=True,
        has_fresh_metar=True,
        metar_min_lower_bound=9,
        metar_min_upper_bound=9,
    )
    assert b_dead is True
    assert "METAR" in reason_dead

    # 4. Fresh METAR says the min has not yet come down into the bucket -> timing block
    b_notyet, reason_notyet = evaluate_low_temp_yes_breach(
        target_market=markets[1],
        all_markets=markets,
        best_bid_by_yes_token=bids,
        summary=sm,
        cold_front_guard=True,
        has_fresh_metar=True,
        metar_min_lower_bound=11,
        metar_min_upper_bound=11,
    )
    assert b_notyet is True
    assert "尚未触及档位上界" in reason_notyet

    # 5. Cold-front guard must keep running even when METAR is authoritative
    pts_cold = _hourly_points(
        st.tz_name,
        day,
        [(6, "9.0", 0, "0", 0), (10, "14.0", 0, "0", 0), (23, "9.8", 0, "0", 0)],
    )
    sm_cold = build_city_weather_summary(
        station=st, forecast=pts_cold, target_date=day, now_ts=t_1030
    )
    b_cold, reason_cold = evaluate_low_temp_yes_breach(
        target_market=markets[1],
        all_markets=markets,
        best_bid_by_yes_token=bids,
        summary=sm_cold,
        cold_front_guard=True,
        has_fresh_metar=True,
        metar_min_lower_bound=10,
        metar_min_upper_bound=10,
    )
    assert b_cold is True
    assert "冷锋" in reason_cold


def test_resolve_station_peak_hour_uses_hard_min_peak_minute_by_default() -> None:
    shanghai = resolve_station("Shanghai")  # hard_min_peak_minute=930 -> 15
    london = resolve_station("London")  # hard_min_peak_minute=960 -> 16
    new_york = resolve_station("New York")  # hard_min_peak_minute=990 -> 16
    assert shanghai is not None and london is not None and new_york is not None

    cfg = RuntimeSettings(peak_default_hour=17)
    # 1. Registered stations use their built-in hard_min_peak_minute // 60 by default
    assert resolve_station_peak_hour(station=shanghai, settings=cfg) == 15
    assert resolve_station_peak_hour(station=london, settings=cfg) == 16
    assert resolve_station_peak_hour(station=new_york, settings=cfg) == 16
    # 2. Unregistered station (None) falls back to settings.peak_default_hour
    assert resolve_station_peak_hour(station=None, settings=cfg) == 17
    # 3. Explicit hard_min_peak_minute_override beats station default
    assert (
        resolve_station_peak_hour(
            station=shanghai, settings=cfg, hard_min_peak_minute_override=14 * 60 + 30
        )
        == 14
    )
    # 4. Per-city override beats everything else
    cfg_ovr = RuntimeSettings(
        peak_default_hour=17,
        city_overrides={"Shanghai": CityOverride(peak_hour=18)},
    )
    assert (
        resolve_station_peak_hour(
            station=shanghai, settings=cfg_ovr, hard_min_peak_minute_override=14 * 60
        )
        == 18
    )


def test_weather_risk_gate_uses_station_hard_min_peak_minute_for_scenario_ab() -> None:
    """Shanghai (15:00 default) vs London (16:00 default) with 60m buffer and rain at 14:00."""
    shanghai = resolve_station("Shanghai")
    london = resolve_station("London")
    assert shanghai is not None and london is not None
    day = date(2026, 7, 10)
    cfg = RuntimeSettings(
        weather_risk_enabled=True,
        weather_timing_risk_enabled=True,
        weather_timing_buffer_minutes=60,
        weather_timing_delay_minutes=60,
        peak_default_hour=16,
    )

    # Shanghai: default peak=15:00, buffer_threshold=14:00 -> rain at 14:00 is Scenario B.
    # At 15:15 local, Shanghai has passed 15:00 -> SCENARIO_B_PASS!
    sh_tz = ZoneInfo(shanghai.tz_name)
    sh_pts = _hourly_points(
        shanghai.tz_name,
        day,
        [(12, "30.0", 0, "0", 0), (14, "32.0", 80, "1.5", 61), (16, "29.0", 0, "0", 0)],
    )
    sm_sh = build_city_weather_summary(
        station=shanghai,
        forecast=sh_pts,
        target_date=day,
        now_ts=datetime(2026, 7, 10, 15, 15, tzinfo=sh_tz).timestamp(),
    )
    res_sh = evaluate_weather_risk_gate(summary=sm_sh, category="highest", settings=cfg)
    assert res_sh.can_trade is True
    assert res_sh.should_limit is False
    assert res_sh.scenario == "SCENARIO_B_PASS"

    # London: default peak=16:00, buffer_threshold=15:00 -> rain at 14:00 is Scenario A (14 < 15).
    # At 15:15 local, London is still waiting for 17:00 -> SCENARIO_A_WAIT!
    lon_tz = ZoneInfo(london.tz_name)
    lon_pts = _hourly_points(
        london.tz_name,
        day,
        [(12, "24.0", 0, "0", 0), (14, "26.0", 80, "1.5", 61), (16, "23.0", 0, "0", 0)],
    )
    sm_lon = build_city_weather_summary(
        station=london,
        forecast=lon_pts,
        target_date=day,
        now_ts=datetime(2026, 7, 10, 15, 15, tzinfo=lon_tz).timestamp(),
    )
    res_lon = evaluate_weather_risk_gate(summary=sm_lon, category="highest", settings=cfg)
    assert res_lon.can_trade is False
    assert res_lon.scenario == "SCENARIO_A_WAIT"
