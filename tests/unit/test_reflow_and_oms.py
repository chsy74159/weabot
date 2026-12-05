"""Unit tests for DebounceSustainTimer, ReflowEngine, Maker penny-jump, high-temp NO, and OMS orphan recovery."""

from datetime import date, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import pytest

from weabot.adapters.polymarket_clob import ClobSubmitResult
from weabot.config import RuntimeSettings
from weabot.domain.clock import VirtualClock
from weabot.domain.fees import FeeSchedule
from weabot.domain.models import MarketOutcomeSpec, OpenPositionView, WeatherEventSpec
from weabot.domain.oracle import HourlyForecastPoint, build_station_daily_truth
from weabot.domain.orderbook import OrderBookHub
from weabot.domain.orders import OrderIntent
from weabot.domain.partition import MarketBucketInput, validate_event_partition
from weabot.domain.stations import SettlementRuleVerifier, resolve_station
from weabot.engine.oms import OrderManagementSystem
from weabot.engine.reflow import ReflowEngine
from weabot.engine.risk_gate import RiskDecision
from weabot.persistence.ledger import AsyncLedger
from weabot.strategies.duty_timer import DebounceSustainTimer
from weabot.strategies.low_temp_eliminator import evaluate_low_temp_eliminator
from weabot.strategies.models import StrategyConfig
from weabot.strategies.tail_harvester import compute_maker_limit_price


def test_debounce_sustain_timer_8s_grace_and_reset() -> None:
    t = DebounceSustainTimer(grace_seconds=8.0)
    k = "s1:tok1"
    # Start timing at t=100
    assert t.record(k, now_ts=100.0, passed=True, sustain_seconds=20).status == "TIMING"
    # Brief drop at t=105 (< 8s) -> still TIMING
    assert t.record(k, now_ts=105.0, passed=False, sustain_seconds=20).status == "TIMING"
    assert t.record(k, now_ts=111.0, passed=False, sustain_seconds=20).status == "TIMING"
    # Recovers at t=112 -> resumes without resetting start_ts=100
    assert t.record(k, now_ts=112.0, passed=True, sustain_seconds=20).status == "TIMING"
    # Triggers at t=120
    assert t.record(k, now_ts=120.0, passed=True, sustain_seconds=20).status == "TRIGGERED"

    # Drop >= 8s resets to IDLE
    t.clear(k)
    t.record(k, now_ts=200.0, passed=True, sustain_seconds=20)
    t.record(k, now_ts=205.0, passed=False, sustain_seconds=20)
    assert t.record(k, now_ts=213.5, passed=False, sustain_seconds=20).status == "IDLE"


def test_maker_penny_jump_and_strict_maker_one_tick_abort() -> None:
    hub = OrderBookHub()
    hub.register_pair("y", "n")
    part = validate_event_partition(
        [
            MarketBucketInput("m1", "20°C or below", "20°C or below", "y", "n"),
            MarketBucketInput("m2", "21°C or higher", "21°C or higher", "y2", "n2"),
        ],
        default_unit="C",
    )
    market = MarketOutcomeSpec(
        market_id="m1",
        condition_id="c1",
        question="20°C or below",
        group_item_title="20°C or below",
        slug="m1",
        yes_token_id="y",
        no_token_id="n",
        bound=part.buckets[0].bound,
        tick_size=Decimal("0.001"),
        min_order_size=Decimal("5"),
        fee_schedule=FeeSchedule(),
    )
    strat = StrategyConfig(
        name="Maker",
        strategy_type="tail_limit_maker",
        strict_maker=True,
        tick_step_mode="0.001",
        max_limit_price=Decimal("0.985"),
    )

    # Spread 0.005 (0.970 / 0.975) -> penny-jumps to 0.971
    hub.get_or_create("y").apply_snapshot(
        [(Decimal("0.970"), Decimal("20"))], [(Decimal("0.975"), Decimal("20"))], ts=100.0
    )
    px, err = compute_maker_limit_price(strat, market, hub.top_of_book("y"))  # type: ignore[arg-type]
    assert err == ""
    assert px == Decimal("0.971")

    # Spread 1 tick (0.970 / 0.971) with strict_maker=True -> aborts to avoid crossing book
    hub.get_or_create("y").apply_snapshot(
        [(Decimal("0.970"), Decimal("20"))], [(Decimal("0.971"), Decimal("20"))], ts=101.0
    )
    px2, err2 = compute_maker_limit_price(strat, market, hub.top_of_book("y"))  # type: ignore[arg-type]
    assert px2 is None
    assert "1 tick" in err2


def test_low_temp_no_supports_high_temp_lowest_bucket() -> None:
    st = resolve_station("London")
    assert st is not None
    tz = ZoneInfo(st.tz_name)
    day = date(2026, 7, 10)
    t_1700 = datetime(2026, 7, 10, 17, 0, tzinfo=tz).timestamp()

    ver = SettlementRuleVerifier.verify("London", st.resolution_url)
    part = validate_event_partition(
        [
            MarketBucketInput("m1", "20°C or below", "20°C or below", "y20", "n20"),
            MarketBucketInput("m2", "21°C or higher", "21°C or higher", "y21", "n21"),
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
            tick_size=Decimal("0.001"),
            min_order_size=Decimal("5"),
            fee_schedule=FeeSchedule(),
        )
        for b in part.buckets
    )
    ev = WeatherEventSpec(
        event_id="ev_hi",
        slug="ev_hi",
        title="Highest temperature in London on July 10?",
        category="highest",
        city_hint="London",
        target_date=day,
        resolution_source=st.resolution_url,
        description="",
        neg_risk=True,
        verification=ver,
        partition=part,
        markets=markets,
    )
    fc = [
        HourlyForecastPoint(ts=int(datetime(2026, 7, 10, 14, 0, tzinfo=tz).timestamp()), temp_c=Decimal("25")),
        HourlyForecastPoint(ts=int(datetime(2026, 7, 10, 17, 0, tzinfo=tz).timestamp()), temp_c=Decimal("23")),
    ]
    truth = build_station_daily_truth(st, [], target_date=day, now_ts=t_1700)
    hub = OrderBookHub()
    hub.register_pair("y20", "n20")
    hub.get_or_create("y20").apply_snapshot(
        [(Decimal("0.015"), Decimal("500"))], [(Decimal("0.020"), Decimal("500"))], ts=t_1700
    )

    strat = StrategyConfig(
        name="HighElimNO",
        strategy_type="low_temp_no",
        market_category="highest",
        min_price=Decimal("0.001"),
        max_price=Decimal("0.10"),
        max_spread=Decimal("0.02"),
        no_max_price=Decimal("0.99"),
        sustain_seconds=0,
    )
    assert strat.market_category == "highest"
    evals = evaluate_low_temp_eliminator(
        strategy=strat,
        event=ev,
        truth=truth,
        forecast=fc,
        book_hub=hub,
        timer=DebounceSustainTimer(),
        now_ts=t_1700,
    )
    assert len(evals) == 1
    assert evals[0].intent is not None
    assert evals[0].intent.outcome == "NO"
    assert evals[0].intent.token_id == "n20"


@pytest.mark.asyncio
async def test_reflow_engine_anti_deadlock_cooldown_and_manual_force() -> None:
    st = resolve_station("London")
    assert st is not None
    ver = SettlementRuleVerifier.verify("London", st.resolution_url)
    part = validate_event_partition(
        [
            MarketBucketInput("m1", "20°C or below", "20°C or below", "y20", "n20"),
            MarketBucketInput("m2", "21°C or higher", "21°C or higher", "y21", "n21"),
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
            tick_size=Decimal("0.001"),
            min_order_size=Decimal("5"),
            fee_schedule=FeeSchedule(),
        )
        for b in part.buckets
    )
    ev = WeatherEventSpec(
        event_id="ev_ref",
        slug="ev_ref",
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
    hub.register_pair("y20", "n20")
    hub.get_or_create("y20").apply_snapshot([(Decimal("0.999"), Decimal("50"))], [], ts=1000.0)
    pos = OpenPositionView(
        position_id="p1",
        city="London",
        station_local_date="2026-07-10",
        event_id="ev_ref",
        condition_id="c_m1",
        market_id="m1",
        market_question="20°C or below",
        bucket_label="20°C or below",
        token_id="y20",
        counter_token_id="n20",
        outcome="YES",
        shares=Decimal("10"),
        avg_entry_price=Decimal("0.97"),
        cost_basis_usdc=Decimal("9.70"),
        neg_risk=True,
        tick_size=Decimal("0.001"),
        min_order_size=Decimal("5"),
        strategy_id="s1",
        opened_ts=900.0,
    )

    cfg = RuntimeSettings(
        reflow_enabled=True,
        reflow_target_price=Decimal("0.999"),
        reflow_trigger_mode="low_balance",
        reflow_low_balance_threshold=Decimal("10.0"),
        reflow_cooldown_seconds=1800,
    )
    reflow = ReflowEngine(book_hub=hub)

    # Cash == 0.0 does NOT trigger low_balance (original guard)
    intents0, _ = await reflow.check_and_build_intents(
        positions=[pos], events_by_id={"ev_ref": ev}, settings=cfg, wallet_cash_usdc=Decimal("0"), now_ts=1000.0
    )
    assert intents0 == []

    # Cash == 5.0 (< 10.0) triggers reflow and stamps 1800s cooldown
    intents1, _ = await reflow.check_and_build_intents(
        positions=[pos], events_by_id={"ev_ref": ev}, settings=cfg, wallet_cash_usdc=Decimal("5"), now_ts=1000.0
    )
    assert len(intents1) == 1
    assert intents1[0].side == "SELL"

    # Immediate retry blocked by anti-deadlock cooldown
    intents2, _ = await reflow.check_and_build_intents(
        positions=[pos], events_by_id={"ev_ref": ev}, settings=cfg, wallet_cash_usdc=Decimal("5"), now_ts=1050.0
    )
    assert intents2 == []

    # Manual force=True bypasses cooldown
    intents3, _ = await reflow.check_and_build_intents(
        positions=[pos], events_by_id={"ev_ref": ev}, settings=cfg, wallet_cash_usdc=Decimal("5"), now_ts=1050.0, force=True
    )
    assert len(intents3) == 1


class _OrphanMockGateway:
    is_ready = True

    def __init__(self) -> None:
        self.remote_open: list[dict[str, Any]] = []

    def prepare_order(self, intent: OrderIntent, *, chain_expiration_ts: int):
        return intent, "0xorphan_hash"

    async def submit_order(self, prepared: Any, order_hash: str, *, intent: OrderIntent, is_limit: bool) -> ClobSubmitResult:
        return ClobSubmitResult(
            mapped_state="RECONCILING",
            clob_order_id=None,
            order_hash=order_hash,
            filled_shares=Decimal("0"),
            avg_fill_price=Decimal("0"),
            error_msg="HTTP 502",
            raw_status="server_error",
        )

    async def get_order(self, clob_order_id: str) -> dict[str, Any] | None:
        return None

    async def get_open_orders(self) -> list[dict[str, Any]] | None:
        return list(self.remote_open)

    async def cancel_orders(self, clob_order_ids: list[str]) -> bool:
        return True

    async def cancel_all(self) -> bool:
        return True


@pytest.mark.asyncio
async def test_oms_recovers_orphan_reconciling_order_and_releases_lock(tmp_path: Path) -> None:
    clock = VirtualClock(initial_ts=1000.0)
    ledger = AsyncLedger(db_path=tmp_path / "orphan.db")
    await ledger.init()
    try:
        gw = _OrphanMockGateway()
        oms = OrderManagementSystem(clock=clock, ledger=ledger, gateway=gw)
        intent = OrderIntent(
            idempotency_key="orphan_1",
            strategy_id="s1",
            strategy_type="tail_limit_maker",
            city="London",
            station_local_date="2026-07-10",
            event_id="ev1",
            condition_id="c1",
            market_id="m1",
            market_question="30C",
            bucket_label="30C",
            token_id="y30",
            counter_token_id="n30",
            outcome="YES",
            side="BUY",
            order_kind="LIMIT_GTD",
            limit_price=Decimal("0.97"),
            amount_usdc=Decimal("10"),
            shares=Decimal("10.30"),
            tick_size=Decimal("0.001"),
            min_order_size=Decimal("5"),
            neg_risk=True,
            post_only=True,
            local_timeout_seconds=60,
            created_ts=1000.0,
        )
        risk = RiskDecision(True, "OK", intent, Decimal("50"), Decimal("50"))
        out = await oms.submit_intent(
            intent=intent,
            risk=risk,
            allow_multi_same_side=False,
            wallet_cash_usdc=Decimal("100"),
        )
        assert out.state == "RECONCILING"
        acct_before = await ledger.get_account_summary()
        assert Decimal(acct_before["reserved_usdc"]) == Decimal("10")

        # Advance past 90s grace with empty remote open orders -> reconciler safely releases reserved USDC!
        clock.set_ts(1100.0)
        await oms.reconcile_open_orders()
        acct_after = await ledger.get_account_summary()
        assert Decimal(acct_after["reserved_usdc"]) == Decimal("0")
    finally:
        await ledger.close()
