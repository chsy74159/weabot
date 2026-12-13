"""Unit tests for WS-driven FastReactionEngine (ladder handover, BUY_NO, BUY_YES 5-layer safeguards)."""

from datetime import date, datetime
from decimal import Decimal
from zoneinfo import ZoneInfo

import pytest

from weabot.config import RuntimeSettings
from weabot.domain.fees import FeeSchedule
from weabot.domain.models import MarketOutcomeSpec, WeatherEventSpec
from weabot.domain.oracle import HourlyForecastPoint, build_station_daily_truth
from weabot.domain.orderbook import OrderBookHub
from weabot.domain.partition import MarketBucketInput, validate_event_partition
from weabot.domain.stations import SettlementRuleVerifier, resolve_station
from weabot.domain.units import build_observation_reading
from weabot.domain.weather_risk import build_city_weather_summary
from weabot.strategies.fast_reaction import FAST_REACTION_TEMPLATES, FastReactionEngine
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
    engine = FastReactionEngine(book_hub=hub)
    engine.sync_context(
        events=[ev],
        summaries_by_event={ev.event_id: summary},
        strategies=[strat],
        settings=settings,
        now_ts=t0,
    )
    engine.on_ws_book_tick("y33", t0 + 0.1)
    # Flash dip to 0.35 -> schedules 0.05s clock-driven rebound confirm
    hub.get_or_create("y33").apply_snapshot(
        [(Decimal("0.35"), Decimal("50"))], [(Decimal("0.36"), Decimal("50"))], ts=t0 + 0.2
    )
    engine.on_ws_book_tick("y33", t0 + 0.2)
    # Price melts down below yes_min_price (0.10 < 0.20) during confirm window -> MUST abort!
    hub.get_or_create("y33").apply_snapshot(
        [(Decimal("0.10"), Decimal("50"))], [(Decimal("0.12"), Decimal("50"))], ts=t0 + 0.22
    )
    engine.on_ws_book_tick("y33", t0 + 0.22)

    emitted = engine.poll_due_rebounds(t0 + 0.3)
    assert emitted == []


def _make_high_pullback_strat(**overrides) -> StrategyConfig:
    tpl = next(t for t in FAST_REACTION_TEMPLATES if t["key"] == "high_pullback_rebound_yes")
    cfg = dict(tpl["config"])
    cfg.update(overrides)
    return StrategyConfig(name="HighPullbackYes", **cfg)


def _make_post_peak_weather(st, now_ts: float, *, max_c: Decimal = Decimal("34"), latest_c: Decimal = Decimal("33"), future_c: Decimal = Decimal("33.2")):
    tz = ZoneInfo(st.tz_name)
    r_prev = build_observation_reading(
        obs_ts=int(now_ts - 1800),
        reported_temp_c=max_c,
        settlement_unit="C",
        raw_metar=f"METAR ZSPD 100800Z {int(max_c)}/24",
    )
    r_latest = build_observation_reading(
        obs_ts=int(now_ts - 300),
        reported_temp_c=latest_c,
        settlement_unit="C",
        raw_metar=f"METAR ZSPD 100825Z {int(latest_c)}/24",
    )
    truth = build_station_daily_truth(
        st, [r_prev, r_latest], target_date=date(2026, 8, 10), now_ts=now_ts
    )
    fc = [
        HourlyForecastPoint(
            ts=int(datetime(2026, 8, 10, 14, 0, tzinfo=tz).timestamp()),
            temp_c=max_c,
        ),
        HourlyForecastPoint(
            ts=int(datetime(2026, 8, 10, 17, 0, tzinfo=tz).timestamp()),
            temp_c=future_c,
        ),
        HourlyForecastPoint(
            ts=int(datetime(2026, 8, 10, 18, 0, tzinfo=tz).timestamp()),
            temp_c=future_c - Decimal("0.5"),
        ),
    ]
    summary = build_city_weather_summary(
        station=st,
        forecast=fc,
        target_date=date(2026, 8, 10),
        now_ts=now_ts,
        tracked_observed_max_c=max_c,
    )
    return truth, summary


def test_high_pullback_leader_selection_non_release_at_099_and_three_stage_rebound() -> None:
    st, ev = _build_event()
    tz = ZoneInfo(st.tz_name)
    # 16:30 local time (past peak_hour=15), middle bucket 34C is the 0.95+ leader
    t0 = datetime(2026, 8, 10, 16, 30, tzinfo=tz).timestamp()
    truth, summary = _make_post_peak_weather(st, t0)

    hub = OrderBookHub()
    for m in ev.markets:
        hub.register_pair(m.yes_token_id, m.no_token_id)

    # Lower bucket y33 is still 0.08 (> 0.05!), leader bucket y34 is 0.96, rival y35 is 0.02
    hub.get_or_create("y33").apply_snapshot(
        [(Decimal("0.08"), Decimal("50"))], [(Decimal("0.09"), Decimal("50"))], ts=t0
    )
    hub.get_or_create("y34").apply_snapshot(
        [(Decimal("0.96"), Decimal("100"))], [(Decimal("0.97"), Decimal("100"))], ts=t0
    )
    hub.get_or_create("y35").apply_snapshot(
        [(Decimal("0.02"), Decimal("50"))], [(Decimal("0.03"), Decimal("50"))], ts=t0
    )

    strat = _make_high_pullback_strat()
    settings = RuntimeSettings(fast_reaction_enabled=True)
    engine = FastReactionEngine(book_hub=hub)
    subs = engine.sync_context(
        events=[ev],
        summaries_by_event={ev.event_id: summary},
        strategies=[strat],
        settings=settings,
        now_ts=t0,
        truths_by_event={ev.event_id: truth},
    )

    # Must pick 0.96 leader (y34), NOT get stuck on 0.08 residual bucket (y33), and subscribe rival y35!
    assert engine._targets["ev_sh"].active_market is not None
    assert engine._targets["ev_sh"].active_market.yes_token_id == "y34"
    assert engine._targets["ev_sh"].status == "MONITORING"
    assert {"y34", "n34", "y35", "n35"}.issubset(subs)

    # Prime 0.96 and then 0.99 -> MUST NOT release at 0.99 since fast_max_price_release = 1.00!
    assert engine.on_ws_book_tick("y34", t0 + 1.0) == []
    hub.get_or_create("y34").apply_snapshot(
        [(Decimal("0.99"), Decimal("100"))], [(Decimal("0.995"), Decimal("100"))], ts=t0 + 5.0
    )
    assert engine.on_ws_book_tick("y34", t0 + 5.0) == []
    assert engine._targets["ev_sh"].status == "MONITORING"

    # Pullback over 40s (minute-scale inside 120s window): 0.99 -> 0.86 (drop 0.13 >= 0.08) -> SEEKING_BOTTOM
    hub.get_or_create("y34").apply_snapshot(
        [(Decimal("0.86"), Decimal("50"))], [(Decimal("0.87"), Decimal("50"))], ts=t0 + 45.0
    )
    assert engine.on_ws_book_tick("y34", t0 + 45.0) == []
    assert len(engine._pending_rebounds) == 1
    obs = next(iter(engine._pending_rebounds.values()))
    assert obs["stage"] == "SEEKING_BOTTOM"
    assert obs["trough_ask"] == Decimal("0.87")
    assert engine.poll_due_rebounds(t0 + 48.0) == []  # Never buys before actual rebound!

    # Continues dipping to ask 0.83 -> updates trough_ask, still SEEKING_BOTTOM
    hub.get_or_create("y34").apply_snapshot(
        [(Decimal("0.82"), Decimal("50"))], [(Decimal("0.83"), Decimal("50"))], ts=t0 + 49.0
    )
    assert engine.on_ws_book_tick("y34", t0 + 49.0) == []
    assert obs["trough_ask"] == Decimal("0.83")
    assert obs["stage"] == "SEEKING_BOTTOM"

    # Weak bounce +0.02 (ask 0.85 < 0.83 + 0.03) -> still SEEKING_BOTTOM
    hub.get_or_create("y34").apply_snapshot(
        [(Decimal("0.84"), Decimal("50"))], [(Decimal("0.85"), Decimal("50"))], ts=t0 + 50.0
    )
    assert engine.on_ws_book_tick("y34", t0 + 50.0) == []
    assert obs["stage"] == "SEEKING_BOTTOM"

    # True bounce +0.04 (ask 0.87 >= 0.83 + 0.03) -> enters HOLD_CONFIRM for 2.0s
    hub.get_or_create("y34").apply_snapshot(
        [(Decimal("0.86"), Decimal("50"))], [(Decimal("0.87"), Decimal("50"))], ts=t0 + 51.0
    )
    assert engine.on_ws_book_tick("y34", t0 + 51.0) == []
    assert obs["stage"] == "HOLD_CONFIRM"
    assert engine.get_status_snapshot("CONNECTED")["targets"][0]["rebound_stage"] == "HOLD_CONFIRM"

    # False slip back to ask 0.85 before 2.0s hold completes -> resets back to SEEKING_BOTTOM!
    hub.get_or_create("y34").apply_snapshot(
        [(Decimal("0.84"), Decimal("50"))], [(Decimal("0.85"), Decimal("50"))], ts=t0 + 52.0
    )
    assert engine.on_ws_book_tick("y34", t0 + 52.0) == []
    assert obs["stage"] == "SEEKING_BOTTOM"
    assert engine.poll_due_rebounds(t0 + 53.5) == []

    # Solid bounce back to ask 0.87 and holds >= 2.0s -> emits BUY YES @ 0.87!
    hub.get_or_create("y34").apply_snapshot(
        [(Decimal("0.86"), Decimal("50"))], [(Decimal("0.87"), Decimal("50"))], ts=t0 + 54.0
    )
    assert engine.on_ws_book_tick("y34", t0 + 54.0) == []
    assert obs["stage"] == "HOLD_CONFIRM"
    assert engine.poll_due_rebounds(t0 + 55.5) == []

    emitted = engine.poll_due_rebounds(t0 + 56.1)
    assert len(emitted) == 1
    assert emitted[0].outcome == "YES"
    assert emitted[0].token_id == "y34"
    assert emitted[0].limit_price == Decimal("0.87")
    assert "谷底0.830" in emitted[0].reason
    assert emitted[0].metadata["rebound_trough_ask"] == "0.83"


def test_high_pullback_rival_breakout_cancels_rebound_immediately() -> None:
    st, ev = _build_event()
    tz = ZoneInfo(st.tz_name)
    t0 = datetime(2026, 8, 10, 16, 30, tzinfo=tz).timestamp()
    truth, summary = _make_post_peak_weather(st, t0)

    hub = OrderBookHub()
    for m in ev.markets:
        hub.register_pair(m.yes_token_id, m.no_token_id)
    hub.get_or_create("y34").apply_snapshot(
        [(Decimal("0.96"), Decimal("80"))], [(Decimal("0.97"), Decimal("80"))], ts=t0
    )
    hub.get_or_create("y35").apply_snapshot(
        [(Decimal("0.02"), Decimal("80"))], [(Decimal("0.03"), Decimal("80"))], ts=t0
    )

    strat = _make_high_pullback_strat()
    engine = FastReactionEngine(book_hub=hub)
    engine.sync_context(
        events=[ev],
        summaries_by_event={ev.event_id: summary},
        strategies=[strat],
        settings=RuntimeSettings(fast_reaction_enabled=True),
        now_ts=t0,
        truths_by_event={ev.event_id: truth},
    )
    engine.on_ws_book_tick("y34", t0 + 1.0)
    # Dip to 0.82 -> SEEKING_BOTTOM, then rebound to 0.86 -> HOLD_CONFIRM
    hub.get_or_create("y34").apply_snapshot(
        [(Decimal("0.82"), Decimal("80"))], [(Decimal("0.83"), Decimal("80"))], ts=t0 + 5.0
    )
    engine.on_ws_book_tick("y34", t0 + 5.0)
    hub.get_or_create("y34").apply_snapshot(
        [(Decimal("0.86"), Decimal("80"))], [(Decimal("0.87"), Decimal("80"))], ts=t0 + 6.0
    )
    engine.on_ws_book_tick("y34", t0 + 6.0)
    assert len(engine._pending_rebounds) == 1

    # Rival higher bucket y35 spikes to 0.30 via NO-side mirror ask (0.70 -> YES bid 0.30)!
    hub.get_or_create("n35").apply_snapshot(
        [(Decimal("0.68"), Decimal("50"))], [(Decimal("0.70"), Decimal("50"))], ts=t0 + 6.5
    )
    engine.on_ws_book_tick("n35", t0 + 6.5)
    assert len(engine._pending_rebounds) == 0
    assert engine.poll_due_rebounds(t0 + 10.0) == []

    # When y34 falls to 0.20 and y35 becomes the new 0.96 leader, sync_context immediately promotes y35!
    hub.get_or_create("y34").apply_snapshot(
        [(Decimal("0.20"), Decimal("50"))], [(Decimal("0.22"), Decimal("50"))], ts=t0 + 11.0
    )
    hub.get_or_create("y35").apply_snapshot(
        [(Decimal("0.96"), Decimal("80"))], [(Decimal("0.97"), Decimal("80"))], ts=t0 + 11.0
    )
    hub.get_or_create("n35").apply_snapshot(
        [(Decimal("0.03"), Decimal("80"))], [(Decimal("0.04"), Decimal("80"))], ts=t0 + 11.0
    )
    engine.sync_context(
        events=[ev],
        summaries_by_event={ev.event_id: summary},
        strategies=[strat],
        settings=RuntimeSettings(fast_reaction_enabled=True),
        now_ts=t0 + 11.0,
        truths_by_event={ev.event_id: truth},
    )
    assert engine._targets["ev_sh"].active_market is not None
    assert engine._targets["ev_sh"].active_market.yes_token_id == "y35"
    assert engine._targets["ev_sh"].status == "MONITORING"


def test_high_pullback_l2_microstructure_fresh_metar_and_rising_temp_guards() -> None:
    st, ev = _build_event()
    tz = ZoneInfo(st.tz_name)
    t0 = datetime(2026, 8, 10, 16, 30, tzinfo=tz).timestamp()
    truth, summary = _make_post_peak_weather(st, t0)
    strat = _make_high_pullback_strat()

    # 1. Wide spread (> 0.06) blocks emission at hold expiry
    hub = OrderBookHub()
    for m in ev.markets:
        hub.register_pair(m.yes_token_id, m.no_token_id)
    hub.get_or_create("y34").apply_snapshot(
        [(Decimal("0.96"), Decimal("80"))], [(Decimal("0.97"), Decimal("80"))], ts=t0
    )
    hub.get_or_create("y35").apply_snapshot(
        [(Decimal("0.02"), Decimal("80"))], [(Decimal("0.03"), Decimal("80"))], ts=t0
    )
    engine = FastReactionEngine(book_hub=hub)
    engine.sync_context(
        events=[ev],
        summaries_by_event={ev.event_id: summary},
        strategies=[strat],
        settings=RuntimeSettings(fast_reaction_enabled=True),
        now_ts=t0,
        truths_by_event={ev.event_id: truth},
    )
    engine.on_ws_book_tick("y34", t0 + 1.0)
    hub.get_or_create("y34").apply_snapshot(
        [(Decimal("0.80"), Decimal("80"))], [(Decimal("0.88"), Decimal("80"))], ts=t0 + 2.0
    )
    engine.on_ws_book_tick("y34", t0 + 2.0)
    hub.get_or_create("y34").apply_snapshot(
        [(Decimal("0.84"), Decimal("80"))], [(Decimal("0.92"), Decimal("80"))], ts=t0 + 3.0
    )
    engine.on_ws_book_tick("y34", t0 + 3.0)
    assert engine.poll_due_rebounds(t0 + 5.5) == []  # spread 0.08 > 0.06 blocked!

    # 2. Thin bid depth ($4.20 < $15) blocks emission at hold expiry
    hub2 = OrderBookHub()
    for m in ev.markets:
        hub2.register_pair(m.yes_token_id, m.no_token_id)
    hub2.get_or_create("y34").apply_snapshot(
        [(Decimal("0.96"), Decimal("80"))], [(Decimal("0.97"), Decimal("80"))], ts=t0
    )
    hub2.get_or_create("y35").apply_snapshot(
        [(Decimal("0.02"), Decimal("80"))], [(Decimal("0.03"), Decimal("80"))], ts=t0
    )
    engine2 = FastReactionEngine(book_hub=hub2)
    engine2.sync_context(
        events=[ev],
        summaries_by_event={ev.event_id: summary},
        strategies=[strat],
        settings=RuntimeSettings(fast_reaction_enabled=True),
        now_ts=t0,
        truths_by_event={ev.event_id: truth},
    )
    engine2.on_ws_book_tick("y34", t0 + 1.0)
    hub2.get_or_create("y34").apply_snapshot(
        [(Decimal("0.80"), Decimal("5"))], [(Decimal("0.81"), Decimal("80"))], ts=t0 + 2.0
    )
    engine2.on_ws_book_tick("y34", t0 + 2.0)
    hub2.get_or_create("y34").apply_snapshot(
        [(Decimal("0.84"), Decimal("5"))], [(Decimal("0.85"), Decimal("80"))], ts=t0 + 3.0
    )
    engine2.on_ws_book_tick("y34", t0 + 3.0)
    assert engine2.poll_due_rebounds(t0 + 5.5) == []  # bid depth 0.84*5 = $4.20 < $15 blocked!

    # 3. Missing METAR truth blocks when rebound_require_fresh_metar=True
    engine2.sync_context(
        events=[ev],
        summaries_by_event={ev.event_id: summary},
        strategies=[strat],
        settings=RuntimeSettings(fast_reaction_enabled=True),
        now_ts=t0,
        truths_by_event={},
    )
    ok_no_metar, reason_no_metar = engine2._check_buy_yes_safeguards(
        strat=strat,
        event=ev,
        market=ev.markets[1],
        cur_price=Decimal("0.86"),
        summary=summary,
        now_ts=t0,
    )
    assert ok_no_metar is False
    assert "METAR" in reason_no_metar

    # 4. Actively rising METAR temp approaching upper bound (aligned with PositionGuardian) blocks!
    r_prev = build_observation_reading(
        obs_ts=int(t0 - 1800),
        reported_temp_c=Decimal("33.5"),
        settlement_unit="C",
        raw_metar="METAR ZSPD 100800Z 34/24",
    )
    r_rise = build_observation_reading(
        obs_ts=int(t0 - 300),
        reported_temp_c=Decimal("34.0"),
        settlement_unit="C",
        raw_metar="METAR ZSPD 100825Z 34/24",
    )
    rising_truth = build_station_daily_truth(
        st, [r_prev, r_rise], target_date=date(2026, 8, 10), now_ts=t0
    )
    engine2.sync_context(
        events=[ev],
        summaries_by_event={ev.event_id: summary},
        strategies=[strat],
        settings=RuntimeSettings(fast_reaction_enabled=True, stop_loss_temp_buffer_c=Decimal("0.5")),
        now_ts=t0,
        truths_by_event={ev.event_id: rising_truth},
    )
    ok_rising, reason_rising = engine2._check_buy_yes_safeguards(
        strat=strat,
        event=ev,
        market=ev.markets[1],  # 34°C bucket, upper boundary 34.5°C, buffer 0.5°C -> 34.0°C rising blocked!
        cur_price=Decimal("0.86"),
        summary=summary,
        now_ts=t0,
    )
    assert ok_rising is False
    assert "升温" in reason_rising


def test_high_pullback_watch_timeout_expires_stale_dip() -> None:
    st, ev = _build_event()
    tz = ZoneInfo(st.tz_name)
    t0 = datetime(2026, 8, 10, 16, 30, tzinfo=tz).timestamp()
    truth, summary = _make_post_peak_weather(st, t0)

    hub = OrderBookHub()
    for m in ev.markets:
        hub.register_pair(m.yes_token_id, m.no_token_id)
    hub.get_or_create("y34").apply_snapshot(
        [(Decimal("0.96"), Decimal("80"))], [(Decimal("0.97"), Decimal("80"))], ts=t0
    )
    hub.get_or_create("y35").apply_snapshot(
        [(Decimal("0.02"), Decimal("80"))], [(Decimal("0.03"), Decimal("80"))], ts=t0
    )

    strat = _make_high_pullback_strat(rebound_watch_timeout_seconds=10.0)
    engine = FastReactionEngine(book_hub=hub)
    engine.sync_context(
        events=[ev],
        summaries_by_event={ev.event_id: summary},
        strategies=[strat],
        settings=RuntimeSettings(fast_reaction_enabled=True),
        now_ts=t0,
        truths_by_event={ev.event_id: truth},
    )
    engine.on_ws_book_tick("y34", t0 + 1.0)
    hub.get_or_create("y34").apply_snapshot(
        [(Decimal("0.82"), Decimal("80"))], [(Decimal("0.83"), Decimal("80"))], ts=t0 + 2.0
    )
    engine.on_ws_book_tick("y34", t0 + 2.0)
    assert len(engine._pending_rebounds) == 1

    # Never bounces within 10s -> poll expires watch cleanly
    assert engine.poll_due_rebounds(t0 + 12.5) == []
    assert len(engine._pending_rebounds) == 0


def test_high_pullback_ignores_bid_only_fake_drop_when_ask_unchanged() -> None:
    """Bid-side liquidity vacuum with steady best_ask must NOT trigger BUY_YES rebound watch."""
    st, ev = _build_event()
    tz = ZoneInfo(st.tz_name)
    t0 = datetime(2026, 8, 10, 16, 30, tzinfo=tz).timestamp()
    truth, summary = _make_post_peak_weather(st, t0)

    hub = OrderBookHub()
    for m in ev.markets:
        hub.register_pair(m.yes_token_id, m.no_token_id)
    hub.get_or_create("y34").apply_snapshot(
        [(Decimal("0.96"), Decimal("80"))], [(Decimal("0.97"), Decimal("80"))], ts=t0
    )
    hub.get_or_create("y35").apply_snapshot(
        [(Decimal("0.02"), Decimal("80"))], [(Decimal("0.03"), Decimal("80"))], ts=t0
    )

    strat = _make_high_pullback_strat()
    engine = FastReactionEngine(book_hub=hub)
    engine.sync_context(
        events=[ev],
        summaries_by_event={ev.event_id: summary},
        strategies=[strat],
        settings=RuntimeSettings(fast_reaction_enabled=True),
        now_ts=t0,
        truths_by_event={ev.event_id: truth},
    )
    engine.on_ws_book_tick("y34", t0 + 1.0)

    # Bid crashes from 0.96 -> 0.80 while ask stays steady at 0.97 -> NO trigger!
    hub.get_or_create("y34").apply_snapshot(
        [(Decimal("0.80"), Decimal("80"))], [(Decimal("0.97"), Decimal("80"))], ts=t0 + 2.0
    )
    assert engine.on_ws_book_tick("y34", t0 + 2.0) == []
    assert len(engine._pending_rebounds) == 0


def test_high_pullback_tracks_mirrored_no_token_ask_drop_and_logs_min_shares(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Mirrored NO-side bid ticks drive BUY_YES ask tracking, and undersized orders log a warning."""
    import logging

    st, ev = _build_event()
    tz = ZoneInfo(st.tz_name)
    t0 = datetime(2026, 8, 10, 16, 30, tzinfo=tz).timestamp()
    truth, summary = _make_post_peak_weather(st, t0)

    hub = OrderBookHub()
    for m in ev.markets:
        hub.register_pair(m.yes_token_id, m.no_token_id)
    hub.get_or_create("y34").apply_snapshot(
        [(Decimal("0.96"), Decimal("80"))], [(Decimal("0.97"), Decimal("80"))], ts=t0
    )
    hub.get_or_create("y35").apply_snapshot(
        [(Decimal("0.02"), Decimal("80"))], [(Decimal("0.03"), Decimal("80"))], ts=t0
    )

    strat_small = _make_high_pullback_strat(order_amount_usdc=Decimal("2"))
    engine = FastReactionEngine(book_hub=hub)
    engine.sync_context(
        events=[ev],
        summaries_by_event={ev.event_id: summary},
        strategies=[strat_small],
        settings=RuntimeSettings(fast_reaction_enabled=True),
        now_ts=t0,
        truths_by_event={ev.event_id: truth},
    )
    engine.on_ws_book_tick("y34", t0 + 1.0)

    # NO-token bid surges to 0.17 (mirrored YES ask = 0.83, drop 0.14 >= 0.08) -> triggers via n34 tick!
    hub.get_or_create("y34").apply_snapshot(
        [(Decimal("0.82"), Decimal("80"))], [(Decimal("0.97"), Decimal("80"))], ts=t0 + 2.0
    )
    hub.get_or_create("n34").apply_snapshot(
        [(Decimal("0.17"), Decimal("80"))], [(Decimal("0.18"), Decimal("80"))], ts=t0 + 2.0
    )
    engine.on_ws_book_tick("n34", t0 + 2.0)
    assert len(engine._pending_rebounds) == 1
    obs = next(iter(engine._pending_rebounds.values()))
    assert obs["trough_ask"] == Decimal("0.83")

    # NO-token bid eases back to 0.13 (mirrored YES ask = 0.87 >= 0.83 + 0.03) -> HOLD_CONFIRM
    hub.get_or_create("y34").apply_snapshot(
        [(Decimal("0.86"), Decimal("80"))], [(Decimal("0.97"), Decimal("80"))], ts=t0 + 3.0
    )
    hub.get_or_create("n34").apply_snapshot(
        [(Decimal("0.13"), Decimal("80"))], [(Decimal("0.14"), Decimal("80"))], ts=t0 + 3.0
    )
    engine.on_ws_book_tick("n34", t0 + 3.0)
    assert obs["stage"] == "HOLD_CONFIRM"

    with caplog.at_level(logging.WARNING, logger="FastReactionEngine"):
        emitted = engine.poll_due_rebounds(t0 + 5.5)
    assert emitted == []
    assert any("下单份额拦截" in rec.message for rec in caplog.records)
