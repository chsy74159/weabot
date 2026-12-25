"""Comprehensive P1 regression tests for domain fixes (fees, oracle, weather_risk, stations) and strategies."""

from __future__ import annotations

from datetime import date, datetime
from decimal import Decimal
from zoneinfo import ZoneInfo

import pytest
from pydantic import ValidationError

from weabot.config import CityOverride, RuntimeSettings
from weabot.domain.fees import FeeSchedule
from weabot.domain.models import MarketOutcomeSpec, WeatherEventSpec
from weabot.domain.oracle import (
    HourlyForecastPoint,
    build_station_daily_truth,
    evaluate_peak_pass,
)
from weabot.domain.orderbook import OrderBookHub
from weabot.domain.partition import MarketBucketInput, validate_event_partition
from weabot.domain.stations import SettlementRuleVerifier, _extract_wu_icao, resolve_station
from weabot.domain.units import build_observation_reading
from weabot.domain.weather_risk import (
    CityWeatherSummary,
    build_city_weather_summary,
    check_peak_condition,
    evaluate_high_temp_yes_breach,
    evaluate_weather_risk_gate,
)
from weabot.strategies.duty_timer import DebounceSustainTimer
from weabot.strategies.fast_reaction import FastReactionEngine
from weabot.strategies.low_temp_eliminator import evaluate_low_temp_eliminator
from weabot.strategies.models import StrategyConfig
from weabot.strategies.tail_harvester import (
    compute_maker_limit_price,
    evaluate_tail_harvester,
)


def _make_shanghai_event(
    *,
    target_date: date = date(2026, 8, 10),
    tick_size: Decimal = Decimal("0.01"),
    min_order_size: Decimal = Decimal("5"),
    fee_schedule: FeeSchedule | None = None,
) -> tuple:
    st = resolve_station("Shanghai")
    assert st is not None
    ver = SettlementRuleVerifier.verify("Shanghai", st.resolution_url)
    part = validate_event_partition(
        [
            MarketBucketInput("m1", "33°C or below", "33°C or below", "y33", "n33"),
            MarketBucketInput("m2", "34°C", "34°C", "y34", "n34"),
            MarketBucketInput("m3", "35°C or higher", "35°C or higher", "y35", "n35"),
        ],
        default_unit="C",
    )
    fs = fee_schedule or FeeSchedule()
    markets = tuple(
        MarketOutcomeSpec(
            market_id=b.market_id,
            condition_id=f"c_{b.market_id}",
            question=b.question,
            group_item_title=b.group_item_title,
            slug=b.market_id,
            yes_token_id=b.yes_token_id,
            no_token_id=b.no_token_id,
            bound=b.bound,
            tick_size=tick_size,
            min_order_size=min_order_size,
            fee_schedule=fs,
        )
        for b in part.buckets
    )
    ev = WeatherEventSpec(
        event_id="ev_sh",
        slug="ev_sh",
        title="Highest temperature in Shanghai?",
        category="highest",
        city_hint="Shanghai",
        target_date=target_date,
        resolution_source=st.resolution_url,
        description="",
        neg_risk=True,
        verification=ver,
        partition=part,
        markets=markets,
    )
    return st, ev


def _make_london_lowest_event(target_date: date = date(2026, 8, 10)) -> tuple:
    st = resolve_station("London")
    assert st is not None
    ver = SettlementRuleVerifier.verify("London", st.resolution_url)
    part = validate_event_partition(
        [
            MarketBucketInput("m1", "9°C or below", "9°C or below", "y9", "n9"),
            MarketBucketInput("m2", "10°C", "10°C", "y10", "n10"),
            MarketBucketInput("m3", "11°C or higher", "11°C or higher", "y11", "n11"),
        ],
        default_unit="C",
    )
    markets = tuple(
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
    )
    ev = WeatherEventSpec(
        event_id="ev_lon_low",
        slug="ev_lon_low",
        title="Lowest temperature in London?",
        category="lowest",
        city_hint="London",
        target_date=target_date,
        resolution_source=st.resolution_url,
        description="",
        neg_risk=True,
        verification=ver,
        partition=part,
        markets=markets,
    )
    return st, ev


# ---------------------------------------------------------------------------
# P1-18a: FeeSchedule.from_gamma_market exponent=0
# ---------------------------------------------------------------------------


def test_p1_18a_fee_schedule_preserves_zero_exponent() -> None:
    sched = FeeSchedule.from_gamma_market(
        {
            "feesEnabled": True,
            "feeType": "flat",
            "feeSchedule": {"rate": "0.02", "exponent": 0, "takerOnly": True},
        }
    )
    assert sched.fees_enabled is True
    assert sched.exponent == 0
    # When exponent == 0, (p*(1-p))**0 == 1 -> flat fee = rate
    assert sched.fee_per_share(Decimal("0.50"), is_maker=False) == Decimal("0.02")

    sched_str = FeeSchedule.from_gamma_market(
        {
            "feesEnabled": True,
            "feeType": "flat",
            "feeSchedule": {"rate": "0.03", "exponent": "0", "takerOnly": True},
        }
    )
    assert sched_str.exponent == 0

    sched_missing = FeeSchedule.from_gamma_market(
        {"feesEnabled": True, "feeSchedule": {"rate": "0.05", "exponent": None}}
    )
    assert sched_missing.exponent == 1


# ---------------------------------------------------------------------------
# P1-17a: Oracle DST spring-forward, post-midnight freshness, lowest post-date
# ---------------------------------------------------------------------------


def test_p1_17a_dst_spring_forward_excludes_overnight_6h_remark() -> None:
    nyc = resolve_station("New York")
    assert nyc is not None
    tz = ZoneInfo(nyc.tz_name)
    # 2026-03-08 is US DST spring-forward (02:00 EST -> 03:00 EDT).
    # 06:00 EDT is only 5 real hours after midnight 00:00 EST, so its 6h remark starts at 23:00 on 03-07!
    dt_0600_edt = datetime(2026, 3, 8, 6, 0, tzinfo=tz)
    dt_0700_edt = datetime(2026, 3, 8, 7, 0, tzinfo=tz)

    r_0600 = build_observation_reading(
        obs_ts=int(dt_0600_edt.timestamp()),
        reported_temp_c=Decimal("10"),
        settlement_unit="F",
        raw_metar="METAR KLGA 081000Z 10/05 RMK T01000050 10200 20080",
    )
    truth_0600 = build_station_daily_truth(
        nyc,
        [r_0600],
        target_date=date(2026, 3, 8),
        now_ts=dt_0600_edt.timestamp() + 60,
    )
    assert truth_0600.obs_count == 1
    # 10.0C = 50F; must NOT include 6h max 20.0C = 68F because 06:00 EDT - 6h = 23:00 EST prev day
    assert truth_0600.max_lower_bound == 50

    r_0700 = build_observation_reading(
        obs_ts=int(dt_0700_edt.timestamp()),
        reported_temp_c=Decimal("10"),
        settlement_unit="F",
        raw_metar="METAR KLGA 081100Z 10/05 RMK T01000050 10180 20090",
    )
    truth_0700 = build_station_daily_truth(
        nyc,
        [r_0600, r_0700],
        target_date=date(2026, 3, 8),
        now_ts=dt_0700_edt.timestamp() + 60,
    )
    # Even when 07:00 EDT - 6h = 00:00 EST sits fully inside 03-08, METAR 6h max/min remarks
    # (10180 -> 64F, 20090 -> 48F) are not qualifying settlement values and must be excluded.
    assert truth_0700.max_lower_bound == 50
    assert truth_0700.min_upper_bound == 50


def test_p1_17a_post_midnight_freshness_and_lowest_post_date_bypass() -> None:
    st, ev = _make_london_lowest_event(target_date=date(2026, 8, 10))
    tz = ZoneInfo(st.tz_name)
    r_2300 = build_observation_reading(
        obs_ts=int(datetime(2026, 8, 10, 23, 0, tzinfo=tz).timestamp()),
        reported_temp_c=Decimal("11"),
        settlement_unit="C",
        raw_metar="METAR EGLC 102200Z 11/08 RMK T01100080",
    )
    r_2355 = build_observation_reading(
        obs_ts=int(datetime(2026, 8, 10, 23, 55, tzinfo=tz).timestamp()),
        reported_temp_c=Decimal("10"),
        settlement_unit="C",
        raw_metar="METAR EGLC 102255Z 10/08 RMK T01000080",
    )
    # Next-day reading at 01:25 keeps station freshness alive at 01:30
    r_next = build_observation_reading(
        obs_ts=int(datetime(2026, 8, 11, 1, 25, tzinfo=tz).timestamp()),
        reported_temp_c=Decimal("8"),
        settlement_unit="C",
        raw_metar="METAR EGLC 110025Z 08/06 RMK T00800060",
    )
    now_ts = datetime(2026, 8, 11, 1, 30, tzinfo=tz).timestamp()
    truth = build_station_daily_truth(
        st,
        [r_2300, r_2355, r_next],
        target_date=date(2026, 8, 10),
        now_ts=now_ts,
    )
    assert truth.obs_count == 2
    assert truth.latest_reading is not None
    assert truth.latest_reading.obs_ts == r_2355.obs_ts
    assert truth.min_upper_bound == 10  # next day's 8C does NOT leak into Aug 10 truth!
    assert truth.report_age_seconds == 300.0
    assert truth.is_fresh is True

    # Post-date bypass in evaluate_peak_pass for category=="lowest"
    # Even though 23:55 (10C) < 23:00 (11C) and drawdown == 0, Aug 10 has ended so gate passes.
    pk = evaluate_peak_pass(
        station=st,
        truth=truth,
        forecast=[],
        now_ts=now_ts,
        category="lowest",
        target_bound=ev.markets[1].bound,  # 10C
    )
    assert pk.passed is True


# ---------------------------------------------------------------------------
# P1-17b: weather_risk local_date, future forecast exclusion, observed_max breach, gate rollover
# ---------------------------------------------------------------------------


def test_p1_17b_summary_excludes_future_points_and_populates_local_date() -> None:
    st = resolve_station("London")
    assert st is not None
    tz = ZoneInfo(st.tz_name)
    day = date(2026, 8, 10)
    pts = [
        HourlyForecastPoint(ts=int(datetime(2026, 8, 10, 10, 0, tzinfo=tz).timestamp()), temp_c=Decimal("20.0")),
        HourlyForecastPoint(ts=int(datetime(2026, 8, 10, 11, 0, tzinfo=tz).timestamp()), temp_c=Decimal("35.0")),
    ]
    # 10:40 is closer to 11:00 (future) than 10:00 (past), yet future 35.0 must NOT enter observed_max_c!
    now_ts = datetime(2026, 8, 10, 10, 40, tzinfo=tz).timestamp()
    sm = build_city_weather_summary(station=st, forecast=pts, target_date=day, now_ts=now_ts)
    assert sm.local_date == day
    assert sm.observed_max_c == Decimal("20.0")
    assert sm.observed_min_c == Decimal("20.0")
    assert sm.future_max_c == Decimal("35.0")


def test_p1_17b_high_temp_yes_breach_checks_observed_max_and_gate_cross_midnight() -> None:
    st, ev = _make_shanghai_event(target_date=date(2026, 8, 10))
    tz = ZoneInfo(st.tz_name)

    # Current temp cooled to 28C, but observed_max_c already hit 34.6C -> breaches 34C bucket (34 + 0.5)!
    sm_breach = CityWeatherSummary(
        city="Shanghai",
        target_date=date(2026, 8, 10),
        unit="C",
        local_hour=17,
        local_minute=0,
        local_float_hour=17.0,
        current_temp_c=Decimal("28.0"),
        today_max_c=Decimal("34.6"),
        today_min_c=Decimal("25.0"),
        observed_max_c=Decimal("34.6"),
        observed_min_c=Decimal("25.0"),
        future_min_c=None,
        future_max_c=None,
        max_temp_hour=14,
        min_temp_hour=6,
        sunset_hour=18,
        today_max_precip_prob=Decimal("0"),
        today_total_precip_mm=Decimal("0"),
        has_rain=False,
        has_unstable_weather=False,
        is_severe_storm=False,
        severe_storm_codes=(),
        unstable_codes=(),
        rain_hours=(),
        weather_risk_level="SAFE",
        is_stale=False,
        is_fallback=False,
        updated_ts=0.0,
        day_points=(),
        local_date=date(2026, 8, 10),
    )
    breached, _ = evaluate_high_temp_yes_breach(
        target_market=ev.markets[1],  # 34°C
        all_markets=ev.markets,
        best_bid_by_yes_token={},
        summary=sm_breach,
    )
    assert breached is True

    # Cross-midnight weather risk gate:
    # Rain at 18:00 (Scenario B after peak=16:00). At 00:15 on Aug 11 (post-date), eff_local_hour=24 -> PASS!
    # At 23:15 on Aug 9 (pre-date), eff_local_hour=-1 -> WAIT!
    pts_rain = [
        HourlyForecastPoint(
            ts=int(datetime(2026, 8, 10, 14, 0, tzinfo=tz).timestamp()),
            temp_c=Decimal("33.0"),
        ),
        HourlyForecastPoint(
            ts=int(datetime(2026, 8, 10, 18, 0, tzinfo=tz).timestamp()),
            temp_c=Decimal("30.0"),
            precip_prob=Decimal("80"),
            precip_mm=Decimal("2.0"),
            weather_code=61,
        ),
    ]
    cfg = RuntimeSettings(
        weather_risk_enabled=True,
        weather_timing_risk_enabled=True,
        peak_default_hour=16,
    )
    sm_post = build_city_weather_summary(
        station=st,
        forecast=pts_rain,
        target_date=date(2026, 8, 10),
        now_ts=datetime(2026, 8, 11, 0, 15, tzinfo=tz).timestamp(),
    )
    res_post = evaluate_weather_risk_gate(summary=sm_post, category="highest", settings=cfg)
    assert res_post.can_trade is True
    assert res_post.scenario == "SCENARIO_B_PASS"

    sm_pre = build_city_weather_summary(
        station=st,
        forecast=pts_rain,
        target_date=date(2026, 8, 10),
        now_ts=datetime(2026, 8, 9, 23, 15, tzinfo=tz).timestamp(),
    )
    res_pre = evaluate_weather_risk_gate(summary=sm_pre, category="highest", settings=cfg)
    assert res_pre.can_trade is False
    assert res_pre.scenario == "SCENARIO_B_WAIT"


# ---------------------------------------------------------------------------
# P1-17c: Station verifier WU description inspection & path structure tightening
# ---------------------------------------------------------------------------


def test_p1_17c_station_verifier_wu_desc_mismatch_and_city_name_immunity() -> None:
    # Non-empty src_url without ICAO must NOT bypass WU mismatch in description
    mismatch = SettlementRuleVerifier.verify(
        "Taipei",
        "https://www.wunderground.com",
        description="Resolves via https://www.wunderground.com/history/daily/tw/taipei/RCTP",
    )
    assert mismatch.tradability == "OBSERVE_ONLY"
    assert mismatch.extracted_icao == "RCTP"
    assert "mismatch" in mismatch.reason.lower()

    # Non-WU src_url + mismatched WU url in description also caught
    mismatch2 = SettlementRuleVerifier.verify(
        "Taipei",
        "https://polymarket.com",
        description="See https://www.wunderground.com/history/daily/tw/taipei/RCTP",
    )
    assert mismatch2.tradability == "OBSERVE_ONLY"
    assert "mismatch" in mismatch2.reason.lower()

    # 4-letter city names in WU paths must NEVER be misparsed as ICAO codes
    assert _extract_wu_icao("https://www.wunderground.com/history/daily/it/rome") is None
    assert _extract_wu_icao("https://www.wunderground.com/daily/us/tx/waco") is None
    assert _extract_wu_icao("https://www.wunderground.com/history/daily/us/tx/waco/date/2026-10-20") is None

    # Valid ICAO paths still extract cleanly
    assert _extract_wu_icao("https://www.wunderground.com/history/daily/tw/taipei/RCSS") == "RCSS"
    assert _extract_wu_icao("https://www.wunderground.com/history/daily/us/tx/waco/KACT") == "KACT"
    assert _extract_wu_icao("https://www.wunderground.com/history/daily/it/rome/LIRA/date/2026-10-20") == "LIRA"


# ---------------------------------------------------------------------------
# P1-18b + P1-10: tail_harvester maker/taker checks, slippage sizing, stale book
# ---------------------------------------------------------------------------


def test_p1_18b_maker_clamps_max_limit_respects_tick_and_enforces_bid_guards() -> None:
    st, ev = _make_shanghai_event(tick_size=Decimal("0.01"))
    tz = ZoneInfo(st.tz_name)
    t0 = datetime(2026, 8, 10, 17, 0, tzinfo=tz).timestamp()
    fc = [HourlyForecastPoint(ts=int(datetime(2026, 8, 10, 14, 0, tzinfo=tz).timestamp()), temp_c=Decimal("33.0"))]
    reading = build_observation_reading(
        obs_ts=int(t0 - 120),
        reported_temp_c=Decimal("33"),
        settlement_unit="C",
        raw_metar="METAR ZSPD 100855Z 33/24",
    )
    truth = build_station_daily_truth(st, [reading], target_date=date(2026, 8, 10), now_ts=t0)
    summary = build_city_weather_summary(station=st, forecast=fc, target_date=date(2026, 8, 10), now_ts=t0)

    # 1. compute_maker_limit_price clamps even when strict_maker=False & respects market.tick_size
    hub = OrderBookHub()
    for m in ev.markets:
        hub.register_pair(m.yes_token_id, m.no_token_id)
    hub.get_or_create("y33").apply_snapshot(
        [(Decimal("0.98"), Decimal("20")), (Decimal("0.90"), Decimal("20"))],
        [(Decimal("0.99"), Decimal("20"))],
        ts=t0,
    )
    strat_nonstrict = StrategyConfig(
        name="MakerClamp",
        strategy_type="tail_limit_maker",
        strict_maker=False,
        tick_step_mode="0.001",  # finer than market.tick_size=0.01 -> must clamp tick >= 0.01
        max_limit_price=Decimal("0.985"),
    )
    px, err = compute_maker_limit_price(strat_nonstrict, ev.markets[0], hub.top_of_book("y33"))  # type: ignore[arg-type]
    assert err == ""
    assert px == Decimal("0.98")

    # 2. Enforce min_bid2_price, min_bid2_depth_usdc, min_bid_depth_usdc, and min_price floor
    strat_maker = StrategyConfig(
        name="MakerGuards",
        strategy_type="tail_limit_maker",
        min_price=Decimal("0.95"),
        max_price=Decimal("0.99"),
        max_limit_price=Decimal("0.985"),
        min_bid_price_enabled=False,
        min_bid_depth_usdc=Decimal("10"),
        min_bid2_price_enabled=True,
        min_bid2_price=Decimal("0.85"),
        min_bid2_depth_usdc=Decimal("10"),
        sustain_seconds=0,
        max_spread=Decimal("0.05"),
    )

    # Weak bid2 price (0.80 < 0.85) -> rejected
    hub.get_or_create("y33").apply_snapshot(
        [(Decimal("0.96"), Decimal("20")), (Decimal("0.80"), Decimal("20"))],
        [(Decimal("0.98"), Decimal("20"))],
        ts=t0,
    )
    res_bid2 = evaluate_tail_harvester(
        strategy=strat_maker, event=ev, truth=truth, forecast=fc, book_hub=hub,
        timer=DebounceSustainTimer(), now_ts=t0, weather_summary=summary,
    )
    assert res_bid2[0].intent is None

    # Weak bid2 depth ($4.25 < $10) -> rejected
    hub.get_or_create("y33").apply_snapshot(
        [(Decimal("0.96"), Decimal("20")), (Decimal("0.85"), Decimal("5"))],
        [(Decimal("0.98"), Decimal("20"))],
        ts=t0,
    )
    res_bid2_depth = evaluate_tail_harvester(
        strategy=strat_maker, event=ev, truth=truth, forecast=fc, book_hub=hub,
        timer=DebounceSustainTimer(), now_ts=t0, weather_summary=summary,
    )
    assert res_bid2_depth[0].intent is None

    # Weak bid1 depth ($4.80 < $10) -> rejected
    hub.get_or_create("y33").apply_snapshot(
        [(Decimal("0.96"), Decimal("5")), (Decimal("0.85"), Decimal("20"))],
        [(Decimal("0.98"), Decimal("20"))],
        ts=t0,
    )
    res_bid1_depth = evaluate_tail_harvester(
        strategy=strat_maker, event=ev, truth=truth, forecast=fc, book_hub=hub,
        timer=DebounceSustainTimer(), now_ts=t0, weather_summary=summary,
    )
    assert res_bid1_depth[0].intent is None

    # Bid below min_price (0.88 < 0.95) even with min_bid_price_enabled=False -> rejected
    hub.get_or_create("y33").apply_snapshot(
        [(Decimal("0.88"), Decimal("20")), (Decimal("0.86"), Decimal("20"))],
        [(Decimal("0.90"), Decimal("20"))],
        ts=t0,
    )
    res_floor = evaluate_tail_harvester(
        strategy=strat_maker, event=ev, truth=truth, forecast=fc, book_hub=hub,
        timer=DebounceSustainTimer(), now_ts=t0, weather_summary=summary,
    )
    assert res_floor[0].intent is None

    # Valid healthy book -> enters!
    hub.get_or_create("y33").apply_snapshot(
        [(Decimal("0.96"), Decimal("20")), (Decimal("0.90"), Decimal("20"))],
        [(Decimal("0.98"), Decimal("20"))],
        ts=t0,
    )
    res_ok = evaluate_tail_harvester(
        strategy=strat_maker, event=ev, truth=truth, forecast=fc, book_hub=hub,
        timer=DebounceSustainTimer(), now_ts=t0, weather_summary=summary,
    )
    assert res_ok[0].intent is not None


def test_p1_18b_taker_uses_ask_depth_caps_slippage_sizes_at_submit_and_rejects_stale() -> None:
    st, ev = _make_shanghai_event(tick_size=Decimal("0.01"), min_order_size=Decimal("5"))
    tz = ZoneInfo(st.tz_name)
    t0 = datetime(2026, 8, 10, 17, 0, tzinfo=tz).timestamp()
    fc = [HourlyForecastPoint(ts=int(datetime(2026, 8, 10, 14, 0, tzinfo=tz).timestamp()), temp_c=Decimal("33.0"))]
    reading = build_observation_reading(
        obs_ts=int(t0 - 120),
        reported_temp_c=Decimal("33"),
        settlement_unit="C",
        raw_metar="METAR ZSPD 100855Z 33/24",
    )
    truth = build_station_daily_truth(st, [reading], target_date=date(2026, 8, 10), now_ts=t0)
    summary = build_city_weather_summary(station=st, forecast=fc, target_date=date(2026, 8, 10), now_ts=t0)

    hub = OrderBookHub()
    for m in ev.markets:
        hub.register_pair(m.yes_token_id, m.no_token_id)

    # Huge bid depth ($97) but tiny ask depth ($1.96 < $5) -> MUST NOT trigger taker BUY!
    hub.get_or_create("y33").apply_snapshot(
        [(Decimal("0.97"), Decimal("100"))],
        [(Decimal("0.98"), Decimal("2"))],
        ts=t0,
    )
    strat = StrategyConfig(
        name="Taker",
        strategy_type="tail_market_taker",
        min_price=Decimal("0.96"),
        max_price=Decimal("0.99"),
        min_ask_depth_usdc=Decimal("5"),
        order_amount_usdc=Decimal("5"),
        sustain_seconds=0,
    )
    res_thin_ask = evaluate_tail_harvester(
        strategy=strat, event=ev, truth=truth, forecast=fc, book_hub=hub,
        timer=DebounceSustainTimer(), now_ts=t0, weather_summary=summary,
    )
    assert res_thin_ask[0].intent is None

    # Sizing at submit_price (4.92 / 0.98 = 5.02 >= 5, but 4.92 / 0.99 = 4.96 < 5 -> rejected!)
    hub.get_or_create("y33").apply_snapshot(
        [(Decimal("0.97"), Decimal("20"))],
        [(Decimal("0.98"), Decimal("20"))],
        ts=t0,
    )
    strat_tight = StrategyConfig(
        name="TakerTight",
        strategy_type="tail_market_taker",
        min_price=Decimal("0.96"),
        max_price=Decimal("0.99"),
        min_ask_depth_usdc=Decimal("5"),
        order_amount_usdc=Decimal("4.92"),
        sustain_seconds=0,
    )
    res_undersized = evaluate_tail_harvester(
        strategy=strat_tight, event=ev, truth=truth, forecast=fc, book_hub=hub,
        timer=DebounceSustainTimer(), now_ts=t0, weather_summary=summary,
        settings=RuntimeSettings(max_slippage=Decimal("0.01")),
    )
    assert res_undersized[0].intent is None

    # Submit price capped at strategy.max_price (0.985 + 0.01 -> capped to 0.99, NOT 0.995)
    st_001, ev_001 = _make_shanghai_event(tick_size=Decimal("0.001"), min_order_size=Decimal("5"))
    hub_001 = OrderBookHub()
    for m in ev_001.markets:
        hub_001.register_pair(m.yes_token_id, m.no_token_id)
    hub_001.get_or_create("y33").apply_snapshot(
        [(Decimal("0.980"), Decimal("20"))],
        [(Decimal("0.985"), Decimal("20"))],
        ts=t0,
    )
    res_cap = evaluate_tail_harvester(
        strategy=strat, event=ev_001, truth=truth, forecast=fc, book_hub=hub_001,
        timer=DebounceSustainTimer(), now_ts=t0, weather_summary=summary,
        settings=RuntimeSettings(max_slippage=Decimal("0.01")),
    )
    assert res_cap[0].intent is not None
    assert res_cap[0].intent.limit_price == Decimal("0.990")

    # Stale orderbook (> 120s old) -> rejected
    res_stale = evaluate_tail_harvester(
        strategy=strat, event=ev_001, truth=truth, forecast=fc, book_hub=hub_001,
        timer=DebounceSustainTimer(), now_ts=t0 + 121.0, weather_summary=summary,
    )
    assert res_stale[0].intent is None


# ---------------------------------------------------------------------------
# P1-18c + P1-10: low_temp_eliminator fixes
# ---------------------------------------------------------------------------


def test_p1_18c_low_temp_eliminator_guards_depth_default_price_peak_and_stale() -> None:
    st, ev = _make_shanghai_event()
    tz = ZoneInfo(st.tz_name)
    # 13:00 is BEFORE max_temp_hour (15:00), yet inside 11..22 high_temp_period with temp already above 33.5+0.5=34.0C
    t_1300 = datetime(2026, 8, 10, 13, 0, tzinfo=tz).timestamp()
    fc = [
        HourlyForecastPoint(ts=int(datetime(2026, 8, 10, 13, 0, tzinfo=tz).timestamp()), temp_c=Decimal("34.2")),
        HourlyForecastPoint(ts=int(datetime(2026, 8, 10, 15, 0, tzinfo=tz).timestamp()), temp_c=Decimal("36.0")),
    ]
    truth_empty = build_station_daily_truth(st, [], target_date=date(2026, 8, 10), now_ts=t_1300)
    summary_1300 = build_city_weather_summary(station=st, forecast=fc, target_date=date(2026, 8, 10), now_ts=t_1300)

    # 1. check_peak_condition allows is_lowest_temp_tier and is_high_temp_period even when local_hour <= max_temp_hour
    ok_tier, _ = check_peak_condition(
        summary=summary_1300,
        local_date=date(2026, 8, 10),
        mode="time_or_weather",
        peak_hour=16,
        is_lowest_temp_tier=True,
        is_high_temp_period=True,
    )
    assert ok_tier is True

    # 2. The old accidental-default trap ([0.97, 0.99] on a low_temp_no) is now rejected at construction,
    #    so it can never reach the evaluator and silently buy a losing NO @ 0.02 when YES=0.98.
    hub = OrderBookHub()
    hub.register_pair("y33", "n33")
    hub.get_or_create("y33").apply_snapshot(
        [(Decimal("0.98"), Decimal("10"))],
        [(Decimal("0.99"), Decimal("10"))],
        ts=t_1300,
    )
    with pytest.raises(ValidationError):
        StrategyConfig(
            name="AccidentalDefault",
            strategy_type="low_temp_no",
            market_category="highest",
            sustain_seconds=0,
        )
    with pytest.raises(ValidationError):
        StrategyConfig(
            name="AccidentalNoMax",
            strategy_type="low_temp_no",
            market_category="highest",
            min_price=Decimal("0.001"),
            max_price=Decimal("0.10"),
            no_max_price=Decimal("0.40"),
        )

    # 3. Legitimate low_temp_no with shallow USDC depth ($1.98 < $5 despite 2 shares or 10 shares @ 0.99 YES)
    # Specifically: YES bid=0.01 (1 share -> NO depth=$0.99), even if yes_top.best_bid_size=10 at YES=0.98 ($0.20)
    hub.get_or_create("y33").apply_snapshot(
        [(Decimal("0.01"), Decimal("2"))],
        [(Decimal("0.02"), Decimal("50"))],
        ts=t_1300,
    )
    legit_strat = StrategyConfig(
        name="LegitLowNo",
        strategy_type="low_temp_no",
        market_category="highest",
        min_price=Decimal("0.001"),
        max_price=Decimal("0.10"),
        no_max_price=Decimal("0.99"),
        min_ask_depth_usdc=Decimal("5"),
        order_amount_usdc=Decimal("5"),
        sustain_seconds=0,
        require_fresh_metar=False,  # keep the depth/stale assertions meaningful
    )
    # Timing window now decides entry (no ELIMINATED precondition); time_only @13:00 keeps the
    # depth/stale assertions below meaningful without waiting for Shanghai's 15:00 station peak hour.
    timing_ok = RuntimeSettings(
        peak_check_mode="time_only",
        city_overrides={"Shanghai": CityOverride(peak_hour=13)},
    )

    res_shallow = evaluate_low_temp_eliminator(
        strategy=legit_strat, event=ev, truth=truth_empty, forecast=fc,
        book_hub=hub, timer=DebounceSustainTimer(), now_ts=t_1300, weather_summary=summary_1300,
        settings=timing_ok,
    )
    assert res_shallow[0].intent is None
    assert res_shallow[0].conditions["liquidity"] is False

    # 4. With sufficient NO depth -> triggers BUY NO!
    hub.get_or_create("y33").apply_snapshot(
        [(Decimal("0.02"), Decimal("100"))],
        [(Decimal("0.03"), Decimal("100"))],
        ts=t_1300,
    )
    res_ok = evaluate_low_temp_eliminator(
        strategy=legit_strat, event=ev, truth=truth_empty, forecast=fc,
        book_hub=hub, timer=DebounceSustainTimer(), now_ts=t_1300, weather_summary=summary_1300,
        settings=timing_ok,
    )
    assert res_ok[0].intent is not None
    assert res_ok[0].intent.outcome == "NO"

    # 5. Stale orderbook (> 120s) -> rejected
    res_stale = evaluate_low_temp_eliminator(
        strategy=legit_strat, event=ev, truth=truth_empty, forecast=fc,
        book_hub=hub, timer=DebounceSustainTimer(), now_ts=t_1300 + 121.0, weather_summary=summary_1300,
        settings=timing_ok,
    )
    assert res_stale[0].intent is None

    # 6. An ELIMINATED bucket no longer bypasses the trough timing window: at 02:00 AM the
    #    forecast trough hour is still ahead, so entry waits even though the bucket is dead.
    st_low, ev_low = _make_london_lowest_event(target_date=date(2026, 8, 10))
    tz_low = ZoneInfo(st_low.tz_name)
    t_0200 = datetime(2026, 8, 10, 2, 0, tzinfo=tz_low).timestamp()
    r_cold = build_observation_reading(
        obs_ts=int(t_0200 - 60),
        reported_temp_c=Decimal("10"),  # eliminates 11C or higher!
        settlement_unit="C",
        raw_metar="METAR EGLC 100100Z 10/08 RMK T01000080",
    )
    truth_elim = build_station_daily_truth(st_low, [r_cold], target_date=date(2026, 8, 10), now_ts=t_0200)
    fc_low = [HourlyForecastPoint(ts=int(t_0200), temp_c=Decimal("10"))]
    hub_low = OrderBookHub()
    hub_low.register_pair("y11", "n11")
    hub_low.get_or_create("y11").apply_snapshot(
        [(Decimal("0.02"), Decimal("100"))],
        [(Decimal("0.03"), Decimal("100"))],
        ts=t_0200,
    )
    strat_low = StrategyConfig(
        name="ElimLow",
        strategy_type="low_temp_no",
        market_category="lowest",
        min_price=Decimal("0.001"),
        max_price=Decimal("0.10"),
        no_max_price=Decimal("0.99"),
        sustain_seconds=0,
    )
    res_elim = evaluate_low_temp_eliminator(
        strategy=strat_low, event=ev_low, truth=truth_elim, forecast=fc_low,
        book_hub=hub_low, timer=DebounceSustainTimer(), now_ts=t_0200,
    )
    assert res_elim[0].settlement_state == "ELIMINATED"
    assert res_elim[0].conditions["peak"] is False
    assert res_elim[0].intent is None


# ---------------------------------------------------------------------------
# P1-18d: FastReactionEngine fixes
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_p1_18d_fast_reaction_reconnect_future_date_shares_category_and_rebound_reverify() -> None:
    st, ev_today = _make_shanghai_event(target_date=date(2026, 8, 10))
    _, ev_tomorrow = _make_shanghai_event(target_date=date(2026, 8, 11))
    ev_tomorrow = WeatherEventSpec(**{**ev_tomorrow.__dict__, "event_id": "ev_sh_tmrw"})
    tz = ZoneInfo(st.tz_name)
    t0 = datetime(2026, 8, 10, 14, 0, tzinfo=tz).timestamp()

    hub = OrderBookHub()
    for m in ev_today.markets:
        hub.register_pair(m.yes_token_id, m.no_token_id)
    hub.get_or_create("y33").apply_snapshot(
        [(Decimal("0.85"), Decimal("50"))], [(Decimal("0.86"), Decimal("50"))], ts=t0
    )

    strat_shares = StrategyConfig(
        name="FastShares",
        strategy_type="flash_dislocation",
        market_category="highest",
        flash_target_side="BUY_NO",
        order_size_mode="shares",
        order_shares=Decimal("12"),
        fast_trigger_price=Decimal("0.80"),
        flash_window_seconds=1.0,
        flash_drop_threshold=Decimal("0.20"),
        fast_no_max_price=Decimal("0.40"),
    )
    strat_wrong_cat = StrategyConfig(
        name="FastLowestOnly",
        strategy_type="flash_dislocation",
        market_category="lowest",
        flash_target_side="BUY_NO",
        fast_trigger_price=Decimal("0.80"),
        flash_window_seconds=1.0,
        flash_drop_threshold=Decimal("0.10"),
        fast_no_max_price=Decimal("0.40"),
    )
    engine = FastReactionEngine(book_hub=hub)
    engine.sync_context(
        events=[ev_today, ev_tomorrow],
        summaries_by_event={},
        strategies=[strat_wrong_cat, strat_shares],
        settings=RuntimeSettings(fast_reaction_enabled=True),
        now_ts=t0,
    )
    # Future date event MUST be skipped
    assert "ev_sh_tmrw" not in engine._targets
    assert "ev_sh" in engine._targets

    assert engine.on_ws_book_tick("y33", t0 + 0.1) == []
    hub.get_or_create("y33").apply_snapshot(
        [(Decimal("0.62"), Decimal("50"))], [(Decimal("0.64"), Decimal("50"))], ts=t0 + 0.5
    )
    intents = engine.on_ws_book_tick("y33", t0 + 0.5)
    assert len(intents) == 1
    assert intents[0].strategy_id == strat_shares.id
    # order_size_mode == "shares" honored: 12 shares @ 0.38 = 4.56 USDC
    assert intents[0].shares == Decimal("12.00")
    assert intents[0].amount_usdc == Decimal("4.56")

    # reset_on_ws_reconnect MUST preserve _inflight_keys!
    inflight_before = set(engine._inflight_keys)
    assert len(inflight_before) == 1
    engine.reset_on_ws_reconnect()
    assert engine._inflight_keys == inflight_before
    engine.complete_trigger(intents[0], accepted=False, now_ts=t0 + 1.0)

    # Rebound task tracking & re-verification before emitting when disabled mid-wait
    fc = [
        HourlyForecastPoint(ts=int(datetime(2026, 8, 10, 14, 0, tzinfo=tz).timestamp()), temp_c=Decimal("33.0")),
        HourlyForecastPoint(ts=int(datetime(2026, 8, 10, 16, 0, tzinfo=tz).timestamp()), temp_c=Decimal("33.2")),
    ]
    summary = build_city_weather_summary(station=st, forecast=fc, target_date=date(2026, 8, 10), now_ts=t0)

    hub2 = OrderBookHub()
    for m in ev_today.markets:
        hub2.register_pair(m.yes_token_id, m.no_token_id)
    hub2.get_or_create("y33").apply_snapshot(
        [(Decimal("0.85"), Decimal("50"))], [(Decimal("0.86"), Decimal("50"))], ts=t0
    )
    strat_yes = StrategyConfig(
        name="FastBuyYes",
        strategy_type="flash_dislocation",
        market_category="highest",
        flash_target_side="BUY_YES",
        fast_trigger_price=Decimal("0.80"),
        flash_window_seconds=2.0,
        flash_drop_threshold=Decimal("0.40"),
        fast_yes_min_price=Decimal("0.20"),
        fast_yes_max_price=Decimal("0.45"),
        rebound_confirm_seconds=0.05,
        order_size_mode="shares",
        order_shares=Decimal("20"),
    )
    engine2 = FastReactionEngine(book_hub=hub2)
    engine2.sync_context(
        events=[ev_today],
        summaries_by_event={ev_today.event_id: summary},
        strategies=[strat_yes],
        settings=RuntimeSettings(fast_reaction_enabled=True),
        now_ts=t0,
    )
    engine2.on_ws_book_tick("y33", t0 + 0.1)
    hub2.get_or_create("y33").apply_snapshot(
        [(Decimal("0.35"), Decimal("50"))], [(Decimal("0.36"), Decimal("50"))], ts=t0 + 0.2
    )
    engine2.on_ws_book_tick("y33", t0 + 0.2)
    assert len(engine2._pending_rebounds) == 1

    # Disable fast_reaction during rebound confirm -> clears pending rebounds and must NOT emit!
    engine2.sync_context(
        events=[ev_today],
        summaries_by_event={ev_today.event_id: summary},
        strategies=[strat_yes],
        settings=RuntimeSettings(fast_reaction_enabled=False),
        now_ts=t0 + 0.21,
    )
    assert engine2.poll_due_rebounds(t0 + 0.3) == []
    assert len(engine2._pending_rebounds) == 0

    # Also verify rebound aborts if target.active_market changes during wait, and succeeds with shares mode when unchanged
    hub3 = OrderBookHub()
    for m in ev_today.markets:
        hub3.register_pair(m.yes_token_id, m.no_token_id)
    hub3.get_or_create("y33").apply_snapshot(
        [(Decimal("0.85"), Decimal("50"))], [(Decimal("0.86"), Decimal("50"))], ts=t0
    )
    engine3 = FastReactionEngine(book_hub=hub3)
    engine3.sync_context(
        events=[ev_today],
        summaries_by_event={ev_today.event_id: summary},
        strategies=[strat_yes],
        settings=RuntimeSettings(fast_reaction_enabled=True),
        now_ts=t0,
    )
    engine3.on_ws_book_tick("y33", t0 + 0.1)
    hub3.get_or_create("y33").apply_snapshot(
        [(Decimal("0.35"), Decimal("50"))], [(Decimal("0.36"), Decimal("50"))], ts=t0 + 0.2
    )
    engine3.on_ws_book_tick("y33", t0 + 0.2)
    emitted3 = engine3.poll_due_rebounds(t0 + 0.3)
    assert len(emitted3) == 1
    assert emitted3[0].shares == Decimal("20.00")
    assert emitted3[0].amount_usdc == Decimal("7.20")

    # Ladder handover mid-wait -> aborts without emitting
    hub4 = OrderBookHub()
    for m in ev_today.markets:
        hub4.register_pair(m.yes_token_id, m.no_token_id)
    hub4.get_or_create("y33").apply_snapshot(
        [(Decimal("0.85"), Decimal("50"))], [(Decimal("0.86"), Decimal("50"))], ts=t0
    )
    engine4 = FastReactionEngine(book_hub=hub4)
    engine4.sync_context(
        events=[ev_today],
        summaries_by_event={ev_today.event_id: summary},
        strategies=[strat_yes],
        settings=RuntimeSettings(fast_reaction_enabled=True),
        now_ts=t0,
    )
    engine4.on_ws_book_tick("y33", t0 + 0.1)
    hub4.get_or_create("y33").apply_snapshot(
        [(Decimal("0.35"), Decimal("50"))], [(Decimal("0.36"), Decimal("50"))], ts=t0 + 0.2
    )
    engine4.on_ws_book_tick("y33", t0 + 0.2)
    engine4._targets["ev_sh"].active_index = 1
    assert engine4.poll_due_rebounds(t0 + 0.3) == []
