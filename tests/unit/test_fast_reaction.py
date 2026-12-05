"""Unit tests for WS-driven FastReactionEngine (ladder handover, BUY_NO, BUY_YES 5-layer safeguards)."""

from datetime import date, datetime
from decimal import Decimal
from zoneinfo import ZoneInfo

import pytest

from weabot.config import RuntimeSettings
from weabot.domain.fees import FeeSchedule
from weabot.domain.models import MarketOutcomeSpec, WeatherEventSpec
from weabot.domain.oracle import HourlyForecastPoint
from weabot.domain.orderbook import OrderBookHub
from weabot.domain.partition import MarketBucketInput, validate_event_partition
from weabot.domain.stations import SettlementRuleVerifier, resolve_station
from weabot.domain.weather_risk import build_city_weather_summary
from weabot.strategies.fast_reaction import FastReactionEngine
from weabot.strategies.models import StrategyConfig


def _build_event():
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


def test_fast_reaction_buy_no_ws_trigger_and_ladder_handover() -> None:
    st, ev = _build_event()
    tz = ZoneInfo(st.tz_name)
    t0 = datetime(2026, 8, 10, 14, 0, tzinfo=tz).timestamp()

    hub = OrderBookHub()
    for m in ev.markets:
        hub.register_pair(m.yes_token_id, m.no_token_id)

    # Lowest bucket (m1: 33C) trades at 0.85 -> monitored
    hub.get_or_create("y33").apply_snapshot(
        [(Decimal("0.85"), Decimal("50"))], [(Decimal("0.86"), Decimal("50"))], ts=t0
    )
    hub.get_or_create("y34").apply_snapshot(
        [(Decimal("0.12"), Decimal("50"))], [(Decimal("0.14"), Decimal("50"))], ts=t0
    )

    strat = StrategyConfig(
        name="FastBuyNo",
        strategy_type="flash_dislocation",
        market_category="highest",
        flash_target_side="BUY_NO",
        fast_trigger_price=Decimal("0.80"),
        flash_window_seconds=1.0,
        flash_drop_threshold=Decimal("0.20"),
        fast_no_max_price=Decimal("0.40"),
        order_amount_usdc=Decimal("5"),
    )
    settings = RuntimeSettings(fast_reaction_enabled=True)
    engine = FastReactionEngine(book_hub=hub)
    subs = engine.sync_context(
        events=[ev],
        summaries_by_event={},
        strategies=[strat],
        settings=settings,
        now_ts=t0,
    )
    assert "y33" in subs

    # Tick 1 at 0.85 -> primes sliding window
    assert engine.on_ws_book_tick("y33", t0 + 0.1) == []
    # Tick 2 at 0.62 within 0.5s -> drop 0.23 >= 0.20, implied NO ask = 0.38 <= 0.40 -> triggers BUY_NO!
    hub.get_or_create("y33").apply_snapshot(
        [(Decimal("0.62"), Decimal("50"))], [(Decimal("0.64"), Decimal("50"))], ts=t0 + 0.5
    )
    intents = engine.on_ws_book_tick("y33", t0 + 0.5)
    assert len(intents) == 1
    assert intents[0].outcome == "NO"
    assert intents[0].side == "BUY"
    assert intents[0].token_id == "n33"

    # Before OMS confirms acceptance, ladder stays on current bucket & in-flight guard blocks duplicates
    snap_pending = engine.get_status_snapshot("CONNECTED")
    assert snap_pending["targets"][0]["bucket_label"] == "33°C or below"
    assert engine.on_ws_book_tick("y33", t0 + 0.55) == []

    # After OMS accepts, ladder hands over to next bucket (m2: 34°C)
    engine.complete_trigger(intents[0], accepted=True, now_ts=t0 + 0.6)
    snap = engine.get_status_snapshot("CONNECTED")
    assert snap["targets"][0]["bucket_label"] == "34°C"


def test_fast_reaction_multi_strategy_window_isolation_and_rejected_retry() -> None:
    st, ev = _build_event()
    tz = ZoneInfo(st.tz_name)
    t0 = datetime(2026, 8, 10, 14, 0, tzinfo=tz).timestamp()

    hub = OrderBookHub()
    for m in ev.markets:
        hub.register_pair(m.yes_token_id, m.no_token_id)
    hub.get_or_create("y33").apply_snapshot(
        [(Decimal("0.85"), Decimal("50"))], [(Decimal("0.86"), Decimal("50"))], ts=t0
    )

    # Strategy A has short 1.0s window (high threshold); Strategy B has long 8.0s window (lower threshold)
    strat_short = StrategyConfig(
        name="ShortWin",
        strategy_type="flash_dislocation",
        market_category="highest",
        flash_target_side="BUY_NO",
        fast_trigger_price=Decimal("0.80"),
        flash_window_seconds=1.0,
        flash_drop_threshold=Decimal("0.50"),
        fast_no_max_price=Decimal("0.45"),
        order_amount_usdc=Decimal("5"),
    )
    strat_long = StrategyConfig(
        name="LongWin",
        strategy_type="flash_dislocation",
        market_category="highest",
        flash_target_side="BUY_NO",
        fast_trigger_price=Decimal("0.80"),
        flash_window_seconds=8.0,
        flash_drop_threshold=Decimal("0.20"),
        fast_no_max_price=Decimal("0.45"),
        order_amount_usdc=Decimal("5"),
    )
    engine = FastReactionEngine(book_hub=hub)
    engine.sync_context(
        events=[ev],
        summaries_by_event={},
        strategies=[strat_short, strat_long],
        settings=RuntimeSettings(fast_reaction_enabled=True),
        now_ts=t0,
    )

    # Tick at t0 (0.85) -> recorded ONCE (not twice!)
    assert engine.on_ws_book_tick("y33", t0) == []
    assert len(engine._detector._windows["y33"]) == 1

    # Tick at t0 + 6.5s drops to 0.62 -> outside short 5s prune horizon, INSIDE long 8s window!
    hub.get_or_create("y33").apply_snapshot(
        [(Decimal("0.62"), Decimal("50"))], [(Decimal("0.64"), Decimal("50"))], ts=t0 + 6.5
    )
    intents = engine.on_ws_book_tick("y33", t0 + 6.5)
    assert len(intents) == 1
    assert intents[0].strategy_id == strat_long.id
    assert len(engine._detector._windows["y33"]) == 2

    # Simulate RiskGate/paused rejection -> MUST NOT handover or permanently burn trigger!
    engine.complete_trigger(intents[0], accepted=False, now_ts=t0 + 6.6, reject_cooldown_seconds=5.0)
    assert engine.get_status_snapshot("CONNECTED")["targets"][0]["bucket_label"] == "33°C or below"
    # Cooldown prevents immediate spam
    assert engine.on_ws_book_tick("y33", t0 + 7.0) == []

    # After cooldown expires, re-prime high price & drop -> can trigger again!
    hub.get_or_create("y33").apply_snapshot(
        [(Decimal("0.84"), Decimal("50"))], [(Decimal("0.85"), Decimal("50"))], ts=t0 + 12.0
    )
    assert engine.on_ws_book_tick("y33", t0 + 12.0) == []
    hub.get_or_create("y33").apply_snapshot(
        [(Decimal("0.61"), Decimal("50"))], [(Decimal("0.63"), Decimal("50"))], ts=t0 + 12.5
    )
    intents_retry = engine.on_ws_book_tick("y33", t0 + 12.5)
    assert len(intents_retry) == 1


@pytest.mark.asyncio
async def test_fast_reaction_buy_yes_rebound_confirm_cancels_on_meltdown() -> None:
    st, ev = _build_event()
    tz = ZoneInfo(st.tz_name)
    t0 = datetime(2026, 8, 10, 14, 0, tzinfo=tz).timestamp()

    fc = [
        HourlyForecastPoint(
            ts=int(datetime(2026, 8, 10, 14, 0, tzinfo=tz).timestamp()),
            temp_c=Decimal("33.0"),
        ),
        HourlyForecastPoint(
            ts=int(datetime(2026, 8, 10, 16, 0, tzinfo=tz).timestamp()),
            temp_c=Decimal("33.2"),
        ),
    ]
    summary = build_city_weather_summary(
        station=st, forecast=fc, target_date=date(2026, 8, 10), now_ts=t0
    )

    hub = OrderBookHub()
    for m in ev.markets:
        hub.register_pair(m.yes_token_id, m.no_token_id)
    hub.get_or_create("y33").apply_snapshot(
        [(Decimal("0.85"), Decimal("50"))], [(Decimal("0.86"), Decimal("50"))], ts=t0
    )

    strat = StrategyConfig(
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
        order_amount_usdc=Decimal("5"),
    )
    settings = RuntimeSettings(fast_reaction_enabled=True)
    emitted: list = []

    async def _cb(intent):
        emitted.append(intent)

    engine = FastReactionEngine(book_hub=hub)
    engine.set_intent_callback(_cb)
    engine.sync_context(
        events=[ev],
        summaries_by_event={ev.event_id: summary},
        strategies=[strat],
        settings=settings,
        now_ts=t0,
    )
    engine.on_ws_book_tick("y33", t0 + 0.1)
    # Flash dip to 0.35 -> schedules 0.05s rebound confirm
    hub.get_or_create("y33").apply_snapshot(
        [(Decimal("0.35"), Decimal("50"))], [(Decimal("0.36"), Decimal("50"))], ts=t0 + 0.2
    )
    engine.on_ws_book_tick("y33", t0 + 0.2)
    # Price melts down below yes_min_price (0.10 < 0.20) during confirm window -> MUST abort!
    hub.get_or_create("y33").apply_snapshot(
        [(Decimal("0.10"), Decimal("50"))], [(Decimal("0.12"), Decimal("50"))], ts=t0 + 0.22
    )
    engine.on_ws_book_tick("y33", t0 + 0.22)

    import asyncio

    await asyncio.sleep(0.1)
    assert emitted == []
