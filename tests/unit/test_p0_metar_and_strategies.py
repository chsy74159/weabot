"""Comprehensive P0 regression tests for METAR 6h parsing, FastReactionEngine, and sustain timers."""

from __future__ import annotations

from datetime import date, datetime
from decimal import Decimal
from zoneinfo import ZoneInfo

from weabot.config import RuntimeSettings
from weabot.domain.fees import FeeSchedule
from weabot.domain.models import MarketOutcomeSpec, WeatherEventSpec
from weabot.domain.oracle import HourlyForecastPoint, build_station_daily_truth
from weabot.domain.orderbook import OrderBookHub
from weabot.domain.partition import MarketBucketInput, validate_event_partition
from weabot.domain.stations import SettlementRuleVerifier, resolve_station
from weabot.domain.units import build_observation_reading, parse_metar_remarks
from weabot.domain.weather_risk import CityWeatherSummary, build_city_weather_summary
from weabot.strategies.duty_timer import DebounceSustainTimer, RollingDutyCycleTimer
from weabot.strategies.fast_reaction import FAST_REACTION_TEMPLATES, FastReactionEngine
from weabot.strategies.models import StrategyConfig
from weabot.strategies.tail_harvester import evaluate_tail_harvester


def _make_shanghai_event() -> tuple:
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
        event_id="ev_sh",
        slug="ev_sh",
        title="Highest temperature in Shanghai on August 10?",
        category="highest",
        city_hint="Shanghai",
        target_date=date(2026, 8, 10),
        resolution_source=st.resolution_url,
        description="",
        neg_risk=True,
        verification=ver,
        partition=part,
        markets=markets,
    )
    return st, ev


def _make_nyc_event() -> tuple:
    st = resolve_station("New York")
    assert st is not None
    ver = SettlementRuleVerifier.verify("New York", st.resolution_url)
    part = validate_event_partition(
        [
            MarketBucketInput("m1", "73°F or below", "73°F or below", "y73", "n73"),
            MarketBucketInput("m2", "74-75°F", "74-75°F", "y74_75", "n74_75"),
            MarketBucketInput("m3", "76°F or higher", "76°F or higher", "y76", "n76"),
        ],
        default_unit="F",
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
        event_id="ev_nyc",
        slug="ev_nyc",
        title="Highest temperature in New York on August 10?",
        category="highest",
        city_hint="New York",
        target_date=date(2026, 8, 10),
        resolution_source=st.resolution_url,
        description="",
        neg_risk=True,
        verification=ver,
        partition=part,
        markets=markets,
    )
    return st, ev


# ---------------------------------------------------------------------------
# P0-9: METAR 6h max/min remark parsing vs PK WND and non-temp tokens
# ---------------------------------------------------------------------------


def test_p0_9_pk_wnd_slash_never_matches_6h_temp() -> None:
    raw = "METAR KLGA 201851Z 24010KT 10SM FEW050 22/14 A3002 RMK AO2 PK WND 21035/1552 WSHFT 1530 SLP123 T02170139"
    rem = parse_metar_remarks(raw)
    assert rem.exact_temp_c == Decimal("21.7")
    assert rem.exact_dewpoint_c == Decimal("13.9")
    assert rem.six_hour_max_c is None
    assert rem.six_hour_min_c is None


def test_p0_9_pk_wnd_and_precip_24h_do_not_mask_real_6h_groups() -> None:
    raw = (
        "METAR KLGA 201851Z 24010KT 10SM FEW050 22/14 A3002 RMK AO2 "
        "PK WND 21035/1552 VIS 1000 PRESRR 60012 70024 402600105 T02170139 10250 20110"
    )
    rem = parse_metar_remarks(raw)
    assert rem.exact_temp_c == Decimal("21.7")
    assert rem.six_hour_max_c == Decimal("25.0")
    assert rem.six_hour_min_c == Decimal("11.0")


def test_p0_9_physical_sanity_discards_impossible_or_out_of_range_6h_tokens() -> None:
    # Out-of-range (>70°C / <-80°C)
    rem_range = parse_metar_remarks("METAR KLGA 201851Z 22/14 RMK AO2 10750 21850")
    assert rem_range.six_hour_max_c is None
    assert rem_range.six_hour_min_c is None

    # Physically impossible relative to T-group (max6 < exact_temp_c - 0.2, min6 > exact_temp_c + 0.2)
    rem_impossible = parse_metar_remarks(
        "METAR KLGA 201851Z 25/14 RMK AO2 T02500140 10200 20260"
    )
    assert rem_impossible.exact_temp_c == Decimal("25.0")
    assert rem_impossible.six_hour_max_c is None
    assert rem_impossible.six_hour_min_c is None

    # Small sensor tolerance (within 0.2°C) is preserved
    rem_tol = parse_metar_remarks(
        "METAR KLGA 201851Z 25/14 RMK AO2 T02500140 10248 20252"
    )
    assert rem_tol.six_hour_max_c == Decimal("24.8")
    assert rem_tol.six_hour_min_c == Decimal("25.2")


# ---------------------------------------------------------------------------
# P0-11a: FastReactionEngine BUY_NO executable pricing & template reachability
# ---------------------------------------------------------------------------


def test_p0_11a_buy_no_uses_executable_no_ask_instead_of_max_deadlock() -> None:
    st, ev = _make_shanghai_event()
    tz = ZoneInfo(st.tz_name)
    t0 = datetime(2026, 8, 10, 14, 0, tzinfo=tz).timestamp()

    hub = OrderBookHub()
    for m in ev.markets:
        hub.register_pair(m.yes_token_id, m.no_token_id)

    # YES best_bid = 0.25 -> implied_no = 0.75, but NO book has direct executable best_ask = 0.60!
    hub.get_or_create("y33").apply_snapshot(
        [(Decimal("0.25"), Decimal("50"))], [(Decimal("0.64"), Decimal("50"))], ts=t0
    )
    hub.get_or_create("n33").apply_snapshot(
        [(Decimal("0.35"), Decimal("50"))], [(Decimal("0.60"), Decimal("50"))], ts=t0
    )

    strat = StrategyConfig(
        name="BuyNoExec",
        strategy_type="flash_dislocation",
        market_category="highest",
        flash_target_side="BUY_NO",
        fast_trigger_price=Decimal("0.80"),
        flash_window_seconds=1.0,
        flash_drop_threshold=Decimal("0.50"),
        fast_no_max_price=Decimal("0.65"),
        order_amount_usdc=Decimal("5"),
    )
    engine = FastReactionEngine(book_hub=hub)
    intent = engine._build_buy_no_intent(
        strat=strat,
        event=ev,
        market=ev.markets[0],
        price_after=Decimal("0.25"),
        no_book_ask=Decimal("0.60"),
        drop=Decimal("0.55"),
        now_ts=t0,
    )
    assert intent is not None
    assert intent.limit_price == Decimal("0.60")

    # Fallback to (1 - price_after) when no_top.best_ask <= 0 / unavailable
    hub2 = OrderBookHub()
    hub2.register_pair("y33", "n33")
    engine2 = FastReactionEngine(book_hub=hub2)
    intent_fb = engine2._build_buy_no_intent(
        strat=StrategyConfig(**{**strat.model_dump(), "fast_no_max_price": Decimal("0.80")}),
        event=ev,
        market=ev.markets[0],
        price_after=Decimal("0.25"),
        no_book_ask=Decimal("0"),
        drop=Decimal("0.55"),
        now_ts=t0,
    )
    assert intent_fb is not None
    assert intent_fb.limit_price == Decimal("0.75")


def test_p0_11a_templates_standard_balanced_and_extreme_cliff_are_reachable() -> None:
    st, ev = _make_shanghai_event()
    tz = ZoneInfo(st.tz_name)
    t0 = datetime(2026, 8, 10, 14, 0, tzinfo=tz).timestamp()

    for key in ("standard_balanced", "extreme_cliff"):
        tpl = next(t for t in FAST_REACTION_TEMPLATES if t["key"] == key)
        strat = StrategyConfig(name=key, **tpl["config"])

        hub = OrderBookHub()
        for m in ev.markets:
            hub.register_pair(m.yes_token_id, m.no_token_id)

        start_bid = strat.fast_trigger_price
        crashed_bid = start_bid - strat.flash_drop_threshold
        hub.get_or_create("y33").apply_snapshot(
            [(start_bid, Decimal("50"))], [(start_bid + Decimal("0.01"), Decimal("50"))], ts=t0
        )

        engine = FastReactionEngine(book_hub=hub)
        engine.sync_context(
            events=[ev],
            summaries_by_event={},
            strategies=[strat],
            settings=RuntimeSettings(fast_reaction_enabled=True),
            now_ts=t0,
        )
        assert engine.on_ws_book_tick("y33", t0 + 0.1) == []

        hub.get_or_create("y33").apply_snapshot(
            [(crashed_bid, Decimal("50"))],
            [(crashed_bid + Decimal("0.02"), Decimal("50"))],
            ts=t0 + 0.5,
        )
        intents = engine.on_ws_book_tick("y33", t0 + 0.5)
        assert len(intents) == 1, f"Template {key} deadlocked on threshold crash!"
        assert intents[0].outcome == "NO"


# ---------------------------------------------------------------------------
# P0-11b: Golden Ticket Exemption, native-unit 0.5 F check & open-bottom
# ---------------------------------------------------------------------------


def _make_summary_for_test(
    *,
    city: str,
    unit: str,
    observed_max_c: Decimal,
    local_dt: datetime,
) -> CityWeatherSummary:
    return CityWeatherSummary(
        city=city,
        target_date=local_dt.date(),
        unit=unit,  # type: ignore[arg-type]
        local_hour=local_dt.hour,
        local_minute=local_dt.minute,
        local_float_hour=float(local_dt.hour) + float(local_dt.minute) / 60.0,
        current_temp_c=observed_max_c,
        today_max_c=observed_max_c,
        today_min_c=observed_max_c - Decimal("5"),
        observed_max_c=observed_max_c,
        observed_min_c=observed_max_c - Decimal("5"),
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
        updated_ts=local_dt.timestamp(),
        day_points=(),
    )


def test_p0_11b_golden_ticket_strictly_open_top_and_fresh_metar_truth_only() -> None:
    st, ev = _make_shanghai_event()
    tz = ZoneInfo(st.tz_name)
    # 17:00 local time (past default peak_hour=15) so non-exempt buckets MUST fail peak-time check
    t_late = datetime(2026, 8, 10, 17, 0, tzinfo=tz)
    now_ts = t_late.timestamp()

    strat = StrategyConfig(
        name="BuyYesGuard",
        strategy_type="flash_dislocation",
        flash_target_side="BUY_YES",
        fast_yes_min_price=Decimal("0.15"),
        fast_yes_max_price=Decimal("0.45"),
        safety_weather_check=True,
        safety_peak_time_check=True,
        safety_temp_gap=Decimal("1.0"),
    )
    hub = OrderBookHub()
    engine = FastReactionEngine(book_hub=hub)

    # NWP summary says observed_max_c = 35.0, but NO METAR truth -> NO Golden Ticket!
    summary_35 = _make_summary_for_test(
        city="Shanghai", unit="C", observed_max_c=Decimal("35.0"), local_dt=t_late
    )
    engine.sync_context(
        events=[ev],
        summaries_by_event={ev.event_id: summary_35},
        strategies=[strat],
        settings=RuntimeSettings(fast_reaction_enabled=True),
        now_ts=now_ts,
        truths_by_event={},
    )
    ok_no_truth, _ = engine._check_buy_yes_safeguards(
        strat=strat,
        event=ev,
        market=ev.markets[2],  # 35°C or higher (open-top)
        cur_price=Decimal("0.30"),
        summary=summary_35,
        now_ts=now_ts,
    )
    assert ok_no_truth is False

    # Stale METAR truth (2 hours old > 3600s for C) -> NO Golden Ticket!
    stale_reading = build_observation_reading(
        obs_ts=int(now_ts - 7200),
        reported_temp_c=Decimal("35"),
        settlement_unit="C",
        raw_metar="METAR ZSPD 100700Z 35/24",
    )
    stale_truth = build_station_daily_truth(
        st, [stale_reading], target_date=date(2026, 8, 10), now_ts=now_ts
    )
    engine.sync_context(
        events=[ev],
        summaries_by_event={ev.event_id: summary_35},
        strategies=[strat],
        settings=RuntimeSettings(fast_reaction_enabled=True),
        now_ts=now_ts,
        truths_by_event={ev.event_id: stale_truth},
    )
    ok_stale, _ = engine._check_buy_yes_safeguards(
        strat=strat,
        event=ev,
        market=ev.markets[2],
        cur_price=Decimal("0.30"),
        summary=summary_35,
        now_ts=now_ts,
    )
    assert ok_stale is False

    # Fresh METAR truth confirming 35°C:
    # - Open-top bucket (m3: 35°C or higher) -> LOCKED_WIN -> Golden Ticket GRANTED!
    # - Middle bucket (m2: 34°C) -> ELIMINATED & hi_int is not None -> NEVER Golden Ticket!
    fresh_reading = build_observation_reading(
        obs_ts=int(now_ts - 300),
        reported_temp_c=Decimal("35"),
        settlement_unit="C",
        raw_metar="METAR ZSPD 100855Z 35/24",
    )
    fresh_truth = build_station_daily_truth(
        st, [fresh_reading], target_date=date(2026, 8, 10), now_ts=now_ts
    )
    engine.sync_context(
        events=[ev],
        summaries_by_event={ev.event_id: summary_35},
        strategies=[strat],
        settings=RuntimeSettings(fast_reaction_enabled=True),
        now_ts=now_ts,
        truths_by_event={ev.event_id: fresh_truth},
    )
    ok_open_top, reason_top = engine._check_buy_yes_safeguards(
        strat=strat,
        event=ev,
        market=ev.markets[2],
        cur_price=Decimal("0.30"),
        summary=summary_35,
        now_ts=now_ts,
    )
    assert ok_open_top is True
    assert "金牌豁免" in reason_top

    # Even with 34°C truth, middle bucket (hi_int=34) MUST NOT receive Golden Ticket past peak!
    reading_34 = build_observation_reading(
        obs_ts=int(now_ts - 300),
        reported_temp_c=Decimal("34"),
        settlement_unit="C",
        raw_metar="METAR ZSPD 100855Z 34/24",
    )
    truth_34 = build_station_daily_truth(
        st, [reading_34], target_date=date(2026, 8, 10), now_ts=now_ts
    )
    summary_34 = _make_summary_for_test(
        city="Shanghai", unit="C", observed_max_c=Decimal("34.0"), local_dt=t_late
    )
    engine.sync_context(
        events=[ev],
        summaries_by_event={ev.event_id: summary_34},
        strategies=[strat],
        settings=RuntimeSettings(fast_reaction_enabled=True),
        now_ts=now_ts,
        truths_by_event={ev.event_id: truth_34},
    )
    ok_mid, _ = engine._check_buy_yes_safeguards(
        strat=strat,
        event=ev,
        market=ev.markets[1],  # 34°C middle bucket
        cur_price=Decimal("0.30"),
        summary=summary_34,
        now_ts=now_ts,
    )
    assert ok_mid is False


def test_p0_11b_fahrenheit_half_deg_upper_bound_and_open_bottom() -> None:
    st, ev = _make_nyc_event()
    tz = ZoneInfo(st.tz_name)
    t_early = datetime(2026, 8, 10, 13, 0, tzinfo=tz)  # before peak_hour=15
    now_ts = t_early.timestamp()

    strat = StrategyConfig(
        name="BuyYesF",
        strategy_type="flash_dislocation",
        flash_target_side="BUY_YES",
        fast_yes_min_price=Decimal("0.15"),
        fast_yes_max_price=Decimal("0.45"),
        safety_weather_check=True,
        safety_peak_time_check=True,
        safety_temp_gap=Decimal("1.0"),
    )
    engine = FastReactionEngine(book_hub=OrderBookHub())

    # 24.2°C = 75.56°F -> >= 75.5°F (rounds to 76°F), breaching 74-75°F upper bound!
    # Old code used margin_c_to_unit(0.5, "F") = 0.9°F (75.9°F) and falsely allowed 75.56°F!
    summary_breach_f = _make_summary_for_test(
        city="New York", unit="F", observed_max_c=Decimal("24.2"), local_dt=t_early
    )
    engine.sync_context(
        events=[ev],
        summaries_by_event={ev.event_id: summary_breach_f},
        strategies=[strat],
        settings=RuntimeSettings(fast_reaction_enabled=True),
        now_ts=now_ts,
    )
    ok_breach, _ = engine._check_buy_yes_safeguards(
        strat=strat,
        event=ev,
        market=ev.markets[1],  # 74-75°F
        cur_price=Decimal("0.30"),
        summary=summary_breach_f,
        now_ts=now_ts,
    )
    assert ok_breach is False

    # 24.1°C = 75.38°F < 75.5°F -> inside 74-75°F -> allowed
    summary_ok_f = _make_summary_for_test(
        city="New York", unit="F", observed_max_c=Decimal("24.1"), local_dt=t_early
    )
    ok_inside, _ = engine._check_buy_yes_safeguards(
        strat=strat,
        event=ev,
        market=ev.markets[1],
        cur_price=Decimal("0.30"),
        summary=summary_ok_f,
        now_ts=now_ts,
    )
    assert ok_inside is True

    # Open-bottom bucket (73°F or below): observed_max = 18.0°C (64.4°F) MUST NOT be blocked by lo_int=None!
    summary_cool = _make_summary_for_test(
        city="New York", unit="F", observed_max_c=Decimal("18.0"), local_dt=t_early
    )
    ok_open_bottom, _ = engine._check_buy_yes_safeguards(
        strat=strat,
        event=ev,
        market=ev.markets[0],  # 73°F or below
        cur_price=Decimal("0.30"),
        summary=summary_cool,
        now_ts=now_ts,
    )
    assert ok_open_bottom is True

    # Open-bottom bucket breached: 23.1°C = 73.58°F >= 73.5°F -> MUST be blocked!
    summary_hot_bottom = _make_summary_for_test(
        city="New York", unit="F", observed_max_c=Decimal("23.1"), local_dt=t_early
    )
    ok_breach_bottom, _ = engine._check_buy_yes_safeguards(
        strat=strat,
        event=ev,
        market=ev.markets[0],
        cur_price=Decimal("0.30"),
        summary=summary_hot_bottom,
        now_ts=now_ts,
    )
    assert ok_breach_bottom is False


# ---------------------------------------------------------------------------
# P0-11c: Sustain timer gap-reset & tail_harvester pre-filter active decay
# ---------------------------------------------------------------------------


def test_p0_11c_debounce_timer_resets_after_absence_gap_and_prunes_stale() -> None:
    timer = DebounceSustainTimer(grace_seconds=8.0)
    key = "s1:y33"
    snap1 = timer.record(key, now_ts=100.0, passed=True, sustain_seconds=60)
    assert snap1.status == "TIMING"

    # Absent for 100s (> 8s grace) -> reappears with passed=True -> MUST NOT jump to TRIGGERED!
    snap2 = timer.record(key, now_ts=200.0, passed=True, sustain_seconds=60)
    assert snap2.status == "TIMING"
    assert snap2.elapsed_seconds == 0.0

    # Stale pruning cleans _last_seen_ts and expired _cooldown_until
    timer.set_cooldown("s1:cd_expired", now_ts=200.0, seconds=10.0)
    timer.prune_stale(now_ts=4000.0, max_idle_seconds=3600.0)
    assert key not in timer._last_seen_ts
    assert "s1:cd_expired" not in timer._cooldown_until


def test_p0_11c_rolling_duty_timer_resets_after_gap_and_requires_two_samples() -> None:
    timer = RollingDutyCycleTimer()
    key = "s1:y33"
    snap1 = timer.record(
        key, now_ts=100.0, passed=True, sustain_seconds=90, required_ratio=Decimal("0.90")
    )
    assert snap1.status == "TIMING"

    # Absent for 95s (> max(15, 90*0.1)=15s) -> MUST reset and NOT trigger on single tick!
    snap2 = timer.record(
        key, now_ts=195.0, passed=True, sustain_seconds=90, required_ratio=Decimal("0.90")
    )
    assert snap2.status == "TIMING"
    assert snap2.elapsed_seconds == 0.0
    assert len(timer._samples[key]) == 1

    # Expired cooldowns and _last_seen_ts cleaned by prune_stale
    timer.set_cooldown("s1:cd", now_ts=200.0, seconds=10.0)
    timer.prune_stale(now_ts=4000.0, max_idle_seconds=3600.0)
    assert key not in timer._last_seen_ts
    assert "s1:cd" not in timer._cooldown_until


def test_p0_11c_tail_harvester_prefilter_actively_decays_timer() -> None:
    st, ev = _make_shanghai_event()
    tz = ZoneInfo(st.tz_name)
    t0 = datetime(2026, 8, 10, 16, 0, tzinfo=tz).timestamp()

    fc = [
        HourlyForecastPoint(
            ts=int(datetime(2026, 8, 10, 14, 0, tzinfo=tz).timestamp()),
            temp_c=Decimal("33.0"),
        )
    ]
    reading = build_observation_reading(
        obs_ts=int(t0 - 300),
        reported_temp_c=Decimal("33"),
        settlement_unit="C",
        raw_metar="METAR ZSPD 100755Z 33/24",
    )
    truth = build_station_daily_truth(st, [reading], target_date=date(2026, 8, 10), now_ts=t0)
    summary = build_city_weather_summary(
        station=st, forecast=fc, target_date=date(2026, 8, 10), now_ts=t0
    )

    strat = StrategyConfig(
        name="TailTaker",
        strategy_type="tail_market_taker",
        min_price=Decimal("0.96"),
        max_price=Decimal("0.99"),
        max_spread=Decimal("0.05"),
        sustain_seconds=30,
    )
    hub = OrderBookHub()
    for m in ev.markets:
        hub.register_pair(m.yes_token_id, m.no_token_id)

    # Tick 1 at t0: m1 qualifies (best_ask=0.97) -> timer starts TIMING
    hub.get_or_create("y33").apply_snapshot(
        [(Decimal("0.96"), Decimal("50"))], [(Decimal("0.97"), Decimal("50"))], ts=t0
    )
    timer = DebounceSustainTimer(grace_seconds=8.0)
    res1 = evaluate_tail_harvester(
        strategy=strat,
        event=ev,
        truth=truth,
        forecast=fc,
        book_hub=hub,
        timer=timer,
        now_ts=t0,
        weather_summary=summary,
    )
    m1_res = next(r for r in res1 if r.market_id == "m1")
    assert m1_res.timer.status == "TIMING"
    assert m1_res.intent is None

    # Price drops below pre-filter threshold (0.60 < 0.85 - 0.08 = 0.77) for > 8s
    hub.get_or_create("y33").apply_snapshot(
        [(Decimal("0.58"), Decimal("50"))], [(Decimal("0.60"), Decimal("50"))], ts=t0 + 5.0
    )
    assert (
        evaluate_tail_harvester(
            strategy=strat,
            event=ev,
            truth=truth,
            forecast=fc,
            book_hub=hub,
            timer=timer,
            now_ts=t0 + 5.0,
            weather_summary=summary,
        )
        == []
    )
    assert (
        evaluate_tail_harvester(
            strategy=strat,
            event=ev,
            truth=truth,
            forecast=fc,
            book_hub=hub,
            timer=timer,
            now_ts=t0 + 15.0,
            weather_summary=summary,
        )
        == []
    )
    # Timer actively decayed back to IDLE (start_ts cleared)
    assert f"{strat.id}:y33" not in timer._start_ts

    # Price returns to 0.97 at t0 + 35s -> MUST NOT jump straight to TRIGGERED!
    hub.get_or_create("y33").apply_snapshot(
        [(Decimal("0.96"), Decimal("50"))], [(Decimal("0.97"), Decimal("50"))], ts=t0 + 35.0
    )
    res_back = evaluate_tail_harvester(
        strategy=strat,
        event=ev,
        truth=truth,
        forecast=fc,
        book_hub=hub,
        timer=timer,
        now_ts=t0 + 35.0,
        weather_summary=summary,
    )
    m1_back = next(r for r in res_back if r.market_id == "m1")
    assert m1_back.timer.status == "TIMING"
    assert m1_back.timer.elapsed_seconds == 0.0
    assert m1_back.intent is None
