"""Regression tests for dust-position SELL loops and zero makerAmount protection."""

from __future__ import annotations

from datetime import date, datetime
from decimal import Decimal
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest

from weabot.adapters.polymarket_clob import _compute_order_base_amounts
from weabot.config import RuntimeSettings
from weabot.domain.fees import FeeSchedule
from weabot.domain.models import MarketOutcomeSpec, OpenPositionView, WeatherEventSpec
from weabot.domain.oracle import build_station_daily_truth
from weabot.domain.orderbook import OrderBookHub
from weabot.domain.orders import OrderIntent
from weabot.domain.partition import MarketBucketInput, validate_event_partition
from weabot.domain.stations import SettlementRuleVerifier, resolve_station
from weabot.domain.units import build_observation_reading
from weabot.engine.reflow import ReflowEngine
from weabot.engine.risk_gate import PreTradeRiskGate
from weabot.persistence.ledger import AsyncLedger
from weabot.strategies.position_guardian import evaluate_position_guardian


def _make_event_and_pos(shares: Decimal) -> tuple[WeatherEventSpec, OpenPositionView, OrderBookHub]:
    st = resolve_station("San Francisco")
    assert st is not None
    day = date(2026, 12, 4)
    ver = SettlementRuleVerifier.verify("San Francisco", st.resolution_url)
    part = validate_event_partition(
        [
            MarketBucketInput("m1", "58-59°F", "58-59°F", "y1", "n1"),
            MarketBucketInput("m2", "60°F or higher", "60°F or higher", "y2", "n2"),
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
            tick_size=Decimal("0.001"),
            min_order_size=Decimal("5"),
            fee_schedule=FeeSchedule(),
        )
        for b in part.buckets
    )
    ev = WeatherEventSpec(
        event_id="ev_sf",
        slug="ev_sf",
        title="Highest temperature in San Francisco on December 4?",
        category="highest",
        city_hint="San Francisco",
        target_date=day,
        resolution_source=st.resolution_url,
        description="",
        neg_risk=True,
        verification=ver,
        partition=part,
        markets=markets,
    )
    pos = OpenPositionView(
        position_id="pos_dust",
        city="San Francisco",
        station_local_date="2026-12-04",
        event_id=ev.event_id,
        condition_id="c_m1",
        market_id="m1",
        market_question="58-59°F",
        bucket_label="58-59°F",
        token_id="y1",
        counter_token_id="n1",
        outcome="YES",
        shares=shares,
        avg_entry_price=Decimal("0.98"),
        cost_basis_usdc=(shares * Decimal("0.98")).quantize(Decimal("0.0001")),
        neg_risk=True,
        tick_size=Decimal("0.001"),
        min_order_size=Decimal("5"),
        strategy_id="tail_harvester",
        opened_ts=1700000000.0,
    )
    hub = OrderBookHub()
    hub.register_pair("y1", "n1")
    hub.get_or_create("y1").apply_snapshot(
        [(Decimal("0.998"), Decimal("100"))],
        [(Decimal("0.999"), Decimal("100"))],
        ts=1700000100.0,
    )
    return ev, pos, hub


def test_guardian_skips_dust_and_undersized_positions() -> None:
    st = resolve_station("San Francisco")
    assert st is not None
    tz = ZoneInfo(st.tz_name)
    now_ts = datetime(2026, 12, 4, 15, 0, tzinfo=tz).timestamp()
    # 62°F -> 16.7°C eliminates 58-59°F YES bucket
    reading = build_observation_reading(
        obs_ts=int(now_ts - 60),
        reported_temp_c=Decimal("16.7"),
        settlement_unit="F",
        raw_metar="METAR KSFO 17/10 RMK T01670100",
    )
    truth = build_station_daily_truth(st, [reading], target_date=date(2026, 12, 4), now_ts=now_ts)
    settings = RuntimeSettings(guardian_enabled=True, reflow_enabled=True)

    for tiny in (Decimal("0.000666"), Decimal("0.0018"), Decimal("4.99")):
        ev, pos, hub = _make_event_and_pos(tiny)
        intents = evaluate_position_guardian(
            positions=[pos],
            events_by_id={ev.event_id: ev},
            truths_by_event={ev.event_id: truth},
            book_hub=hub,
            settings=settings,
            now_ts=now_ts,
        )
        assert intents == []


@pytest.mark.asyncio
async def test_reflow_skips_dust_and_undersized_positions() -> None:
    settings = RuntimeSettings(reflow_enabled=True, reflow_target_price=Decimal("0.998"))
    for tiny in (Decimal("0.0018"), Decimal("4.5")):
        ev, pos, hub = _make_event_and_pos(tiny)
        engine = ReflowEngine(book_hub=hub)
        intents, _ = await engine.check_and_build_intents(
            positions=[pos],
            events_by_id={ev.event_id: ev},
            settings=settings,
            wallet_cash_usdc=Decimal("1"),
            now_ts=1700000200.0,
            force=True,
        )
        assert intents == []


def test_risk_gate_and_clob_block_zero_maker_sell() -> None:
    gate = PreTradeRiskGate()
    settings = RuntimeSettings()
    intent = OrderIntent(
        idempotency_key="guardian:dust:1",
        strategy_id="position_guardian",
        strategy_type="stoploss",
        city="San Francisco",
        station_local_date="2026-12-04",
        event_id="ev_sf",
        condition_id="c_m1",
        market_id="m1",
        market_question="58-59°F",
        bucket_label="58-59°F",
        token_id="123456",
        counter_token_id="123457",
        outcome="YES",
        side="SELL",
        order_kind="MARKET_IOC",
        limit_price=Decimal("0.919"),
        amount_usdc=Decimal("0.00"),
        shares=Decimal("0.0018"),
        tick_size=Decimal("0.001"),
        min_order_size=Decimal("5"),
        neg_risk=True,
        post_only=False,
        reason="stoploss",
        position_id="pos_dust",
        created_ts=1700000200.0,
    )
    decision = gate.evaluate(
        intent=intent,
        event=None,
        truth=None,
        settings=settings,
        bot_running=True,
        emergency_halted=False,
    )
    assert not decision.approved
    assert "粉尘残仓" in decision.reason

    with pytest.raises(ValueError, match="makerAmount"):
        _compute_order_base_amounts(intent)


@pytest.mark.asyncio
async def test_ledger_closes_existing_dust_positions(tmp_path: Path) -> None:
    ledger = AsyncLedger(db_path=tmp_path / "live.db")
    await ledger.init()
    try:
        _, dust_pos, _ = _make_event_and_pos(Decimal("0.0018"))
        _, healthy_pos, _ = _make_event_and_pos(Decimal("5.05"))
        healthy_pos = OpenPositionView(**{**healthy_pos.__dict__, "position_id": "pos_ok", "token_id": "y2"})
        await ledger.seed_open_position_for_test(dust_pos)
        await ledger.seed_open_position_for_test(healthy_pos)

        closed = await ledger.close_dust_positions(now_ts=1700000500.0)
        assert closed == 1

        remaining = await ledger.list_open_positions()
        assert len(remaining) == 1
        assert remaining[0].position_id == "pos_ok"
    finally:
        await ledger.close()
