"""Unit tests for strategy validation, FlashDislocation bounds, DutyTimer, and Guardian."""

from datetime import date, datetime
from decimal import Decimal
from zoneinfo import ZoneInfo

import pytest
from pydantic import ValidationError

from weabot.config import RuntimeSettings
from weabot.domain.fees import FeeSchedule
from weabot.domain.models import MarketOutcomeSpec, OpenPositionView, WeatherEventSpec
from weabot.domain.oracle import HourlyForecastPoint, build_station_daily_truth
from weabot.domain.orderbook import OrderBookHub
from weabot.domain.partition import MarketBucketInput, validate_event_partition
from weabot.domain.stations import SettlementRuleVerifier, resolve_station
from weabot.domain.units import build_observation_reading
from weabot.strategies.duty_timer import RollingDutyCycleTimer
from weabot.strategies.flash_dislocation import FlashDislocationEvaluator
from weabot.strategies.models import StrategyConfig
from weabot.strategies.position_guardian import evaluate_position_guardian


def test_strategy_config_rejects_invalid_type_and_price_order() -> None:
    with pytest.raises(ValidationError):
        StrategyConfig(name="Bad", strategy_type="unknown_maker")  # type: ignore[arg-type]

    with pytest.raises(ValidationError):
        StrategyConfig(
            name="BadRange",
            strategy_type="tail_market_taker",
            min_price=Decimal("0.98"),
            max_price=Decimal("0.95"),
        )


def test_rolling_duty_cycle_timer_tolerates_single_blink() -> None:
    timer = RollingDutyCycleTimer()
    key = "strat1:tok1"
    for sec in range(0, 100, 10):
        passed = sec != 50  # 1 brief failure out of 11 samples (~91%) -> test 90% ratio
        snap = timer.record(
            key,
            now_ts=1000.0 + sec,
            passed=passed,
            sustain_seconds=90,
            required_ratio=Decimal("0.90"),
        )
    assert snap.status == "TRIGGERED"


def test_flash_dislocation_never_buys_upper_breached_middle_bucket() -> None:
    st = resolve_station("Shanghai")
    assert st is not None
    tz = ZoneInfo(st.tz_name)
    t0 = datetime(2026, 8, 10, 15, 0, tzinfo=tz).timestamp()

    ver = SettlementRuleVerifier.verify("Shanghai", st.resolution_url)
    buckets = [
        MarketBucketInput("m1", "33°C or below", "33°C or below", "y33", "n33"),
        MarketBucketInput("m2", "34°C", "34°C", "y34", "n34"),
        MarketBucketInput("m3", "35°C or higher", "35°C or higher", "y35", "n35"),
    ]
    part = validate_event_partition(buckets, default_unit="C")
    markets = tuple(
        MarketOutcomeSpec(
            market_id=b.market_id,
            condition_id=f"cond_{b.market_id}",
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
        event_id="ev1",
        slug="ev1",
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

    reading = build_observation_reading(
        obs_ts=int(t0),
        reported_temp_c=Decimal("35"),
        settlement_unit="C",
        raw_metar="METAR ZSPD 100700Z 35/24",
    )
    truth = build_station_daily_truth(st, [reading], target_date=date(2026, 8, 10), now_ts=t0 + 10)
    fc = [HourlyForecastPoint(ts=int(t0), temp_c=Decimal("35"))]

    hub = OrderBookHub()
    hub.register_pair("y34", "n34")
    # 34°C YES crashes from 0.95 -> 0.50 because station actually hit 35°C!
    hub.get_or_create("y34").apply_snapshot(
        [(Decimal("0.48"), Decimal("20"))], [(Decimal("0.95"), Decimal("20"))], ts=t0
    )

    strat = StrategyConfig(
        name="Flash",
        strategy_type="flash_dislocation",
        min_price=Decimal("0.40"),
        max_price=Decimal("0.96"),
        max_spread=Decimal("0.10"),
        flash_drop_threshold=Decimal("0.15"),
        flash_target_side="BUY_YES",
    )
    evaluator = FlashDislocationEvaluator()
    assert evaluator.evaluate(
        strategy=strat, event=ev, truth=truth, forecast=fc, book_hub=hub, now_ts=t0
    ) == []

    hub.get_or_create("y34").apply_snapshot(
        [(Decimal("0.48"), Decimal("20"))], [(Decimal("0.50"), Decimal("20"))], ts=t0 + 1
    )
    intents = evaluator.evaluate(
        strategy=strat, event=ev, truth=truth, forecast=fc, book_hub=hub, now_ts=t0 + 1
    )
    assert intents == []  # MUST NOT buy crashed 34°C YES!


def test_position_guardian_triggers_stoploss_and_reflow() -> None:
    st = resolve_station("London")
    assert st is not None
    tz = ZoneInfo(st.tz_name)
    t0 = datetime(2026, 7, 10, 15, 0, tzinfo=tz).timestamp()
    ver = SettlementRuleVerifier.verify("London", st.resolution_url)
    buckets = [
        MarketBucketInput("m1", "29°C or below", "29°C or below", "y29", "n29"),
        MarketBucketInput("m2", "30°C", "30°C", "y30", "n30"),
        MarketBucketInput("m3", "31°C or higher", "31°C or higher", "y31", "n31"),
    ]
    part = validate_event_partition(buckets, default_unit="C")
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
            tick_size=Decimal("0.001"),
            min_order_size=Decimal("5"),
            fee_schedule=FeeSchedule(),
        )
        for b in part.buckets
    )
    ev = WeatherEventSpec(
        event_id="ev_lon",
        slug="ev_lon",
        title="Highest temperature in London on July 10?",
        category="highest",
        city_hint="London",
        target_date=date(2026, 7, 10),
        resolution_source=st.resolution_url,
        description="",
        neg_risk=True,
        verification=ver,
        partition=part,
        markets=markets,
    )

    hub = OrderBookHub()
    hub.register_pair("y30", "n30")
    # Mirrored best_bid for y30 = 0.998 from n30 ask 0.002 -> triggers reflow!
    hub.get_or_create("y30").apply_snapshot([], [(Decimal("0.999"), Decimal("10"))], ts=t0)
    hub.get_or_create("n30").apply_snapshot([], [(Decimal("0.002"), Decimal("50"))], ts=t0)

    pos = OpenPositionView(
        position_id="p1",
        city="London",
        station_local_date="2026-07-10",
        event_id="ev_lon",
        condition_id="c_m2",
        market_id="m2",
        market_question="30°C",
        bucket_label="30°C",
        token_id="y30",
        counter_token_id="n30",
        outcome="YES",
        shares=Decimal("10"),
        avg_entry_price=Decimal("0.97"),
        cost_basis_usdc=Decimal("9.70"),
        neg_risk=True,
        tick_size=Decimal("0.001"),
        min_order_size=Decimal("5"),
        strategy_id="s1",
        opened_ts=t0 - 100,
    )
    reading_ok = build_observation_reading(
        obs_ts=int(t0), reported_temp_c=Decimal("30"), settlement_unit="C", raw_metar="METAR EGLC 30/15"
    )
    truth_ok = build_station_daily_truth(st, [reading_ok], target_date=date(2026, 7, 10), now_ts=t0)
    # Verify original Weatherbot safe defaults: guardian & reflow are OFF by default
    default_cfg = RuntimeSettings()
    assert default_cfg.guardian_enabled is False
    assert default_cfg.reflow_enabled is False
    assert default_cfg.metar_hard_gate_enabled is False

    opt_in_cfg = RuntimeSettings(
        guardian_enabled=True,
        reflow_enabled=True,
        reflow_target_price=Decimal("0.998"),
    )
    reflow_intents = evaluate_position_guardian(
        positions=[pos],
        events_by_id={"ev_lon": ev},
        truths_by_event={"ev_lon": truth_ok},
        book_hub=hub,
        settings=opt_in_cfg,
        now_ts=t0,
    )
    assert len(reflow_intents) == 1
    assert "Reflow" in reflow_intents[0].reason

    # Now station jumps to 31°C -> y30 ELIMINATED -> emergency stop-loss!
    hub.get_or_create("y30").apply_snapshot([(Decimal("0.30"), Decimal("50"))], [], ts=t0 + 10)
    hub.get_or_create("n30").apply_snapshot([], [(Decimal("0.70"), Decimal("50"))], ts=t0 + 10)
    reading_31 = build_observation_reading(
        obs_ts=int(t0 + 10), reported_temp_c=Decimal("31"), settlement_unit="C", raw_metar="METAR EGLC 31/15"
    )
    truth_31 = build_station_daily_truth(st, [reading_31], target_date=date(2026, 7, 10), now_ts=t0 + 15)
    sl_intents = evaluate_position_guardian(
        positions=[pos],
        events_by_id={"ev_lon": ev},
        truths_by_event={"ev_lon": truth_31},
        book_hub=hub,
        settings=opt_in_cfg,
        now_ts=t0 + 15,
    )
    assert len(sl_intents) == 1
    assert "Stop-loss" in sl_intents[0].reason
