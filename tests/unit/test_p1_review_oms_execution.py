"""Regression tests for P1 review fixes #14 through #18 (FastReaction, OMS, Ledger, Coordinator, Reflow, Dynamic Tick)."""

from __future__ import annotations

import asyncio
import json
from datetime import date, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import httpx
import pytest
from eth_account import Account
from pydantic import SecretStr

from weabot.adapters.http_factory import HttpClientFactory
from weabot.adapters.polymarket_clob import ClobSubmitResult, OrderSigner, PolymarketClobAdapter
from weabot.adapters.polymarket_ws import PolymarketWsAdapter
from weabot.config import EnvSettings, RuntimeConfigStore, RuntimeSettings
from weabot.domain.clock import VirtualClock
from weabot.domain.fees import FeeSchedule
from weabot.domain.models import MarketOutcomeSpec, OpenPositionView, WeatherEventSpec
from weabot.domain.oracle import HourlyForecastPoint
from weabot.domain.orderbook import OrderBookHub
from weabot.domain.orders import OrderIntent
from weabot.domain.partition import MarketBucketInput, validate_event_partition
from weabot.domain.stations import SettlementRuleVerifier, resolve_station
from weabot.domain.weather_risk import build_city_weather_summary
from weabot.engine.coordinator import TradingCoordinator
from weabot.engine.oms import OrderManagementSystem, _fallback_order_price
from weabot.engine.risk_gate import RiskDecision
from weabot.persistence.ledger import AsyncLedger
from weabot.persistence.strategy_store import StrategyStore
from weabot.strategies.fast_reaction import FastReactionEngine
from weabot.strategies.models import StrategyConfig


def _make_shanghai_event(
    *,
    target_date: date = date(2026, 8, 10),
    tick_size: Decimal = Decimal("0.01"),
) -> tuple[Any, WeatherEventSpec]:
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
            tick_size=tick_size,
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
        target_date=target_date,
        resolution_source=st.resolution_url,
        description="",
        neg_risk=True,
        verification=ver,
        partition=part,
        markets=markets,
    )
    return st, ev


def _make_london_event(
    *,
    event_id: str = "ev_lon",
    tick_size: Decimal = Decimal("0.01"),
) -> WeatherEventSpec:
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
            tick_size=tick_size,
            min_order_size=Decimal("5"),
            fee_schedule=FeeSchedule(),
        )
        for b in part.buckets
    )
    return WeatherEventSpec(
        event_id=event_id,
        slug=event_id,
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


def _make_intent(
    *,
    key: str,
    side: str = "BUY",
    strategy_id: str = "strat_1",
    strategy_type: str = "tail_market_taker",
    token_id: str = "y20",
    counter_token_id: str = "n20",
    order_kind: str = "MARKET_IOC",
    price: Decimal = Decimal("0.50"),
    shares: Decimal = Decimal("10"),
    amount_usdc: Decimal | None = None,
    created_ts: float = 1000.0,
) -> OrderIntent:
    eff_amt = amount_usdc if amount_usdc is not None else (shares * price).quantize(Decimal("0.01"))
    return OrderIntent(
        idempotency_key=key,
        strategy_id=strategy_id,
        strategy_type=strategy_type,
        city="London",
        station_local_date="2026-07-10",
        event_id="ev_lon",
        condition_id="c_m1",
        market_id="m1",
        market_question="20°C or below",
        bucket_label="20°C or below",
        token_id=token_id,
        counter_token_id=counter_token_id,
        outcome="YES",
        side=side,  # type: ignore[arg-type]
        order_kind=order_kind,  # type: ignore[arg-type]
        limit_price=price,
        amount_usdc=eff_amt,
        shares=shares,
        tick_size=Decimal("0.01"),
        min_order_size=Decimal("5"),
        neg_risk=True,
        post_only=order_kind.startswith("LIMIT"),
        local_timeout_seconds=60 if order_kind.startswith("LIMIT") else 0,
        created_ts=created_ts,
    )


def _make_coord(tmp_path: Path, clock: VirtualClock) -> tuple[TradingCoordinator, RuntimeConfigStore, StrategyStore, AsyncLedger]:
    pk = Account.create().key.to_0x_hex()
    data_dir = tmp_path / "data"
    env = EnvSettings(
        _env_file=None,
        HOST="127.0.0.1",
        POLYMARKET_PRIVATE_KEY=SecretStr(pk),
        WEABOT_DATA_DIR=data_dir,
        WEABOT_LOG_DIR=tmp_path / "logs",
    )
    rt = RuntimeConfigStore(data_dir / "runtime_config.json")
    ss = StrategyStore(data_dir / "strategies.db")
    ld = AsyncLedger(db_path=data_dir / "live.db")
    coord = TradingCoordinator(env=env, runtime_store=rt, strategy_store=ss, ledger=ld, clock=clock)
    return coord, rt, ss, ld


# ---------------------------------------------------------------------------
# #14: FastReactionEngine pure state machine, RELEASED reset, & dual-side mutex
# ---------------------------------------------------------------------------


def test_p1_14_released_clears_detector_and_non_monitoring_blocks_ticks() -> None:
    st, ev = _make_shanghai_event()
    tz = ZoneInfo(st.tz_name)
    t0 = datetime(2026, 8, 10, 14, 0, tzinfo=tz).timestamp()

    hub = OrderBookHub()
    for m in ev.markets:
        hub.register_pair(m.yes_token_id, m.no_token_id)

    strat = StrategyConfig(
        name="FastBuyNo",
        strategy_type="flash_dislocation",
        market_category="highest",
        flash_target_side="BUY_NO",
        fast_trigger_price=Decimal("0.80"),
        fast_max_price_release=Decimal("0.98"),
        fast_timeout_release_seconds=30,
        flash_window_seconds=5.0,
        flash_drop_threshold=Decimal("0.20"),
        fast_no_max_price=Decimal("0.60"),
    )
    settings = RuntimeSettings(fast_reaction_enabled=True)
    engine = FastReactionEngine(book_hub=hub)

    # 1. IDLE target (< min_trigger): on_ws_book_tick MUST NOT record or trigger
    hub.get_or_create("y33").apply_snapshot([(Decimal("0.70"), Decimal("50"))], [(Decimal("0.72"), Decimal("50"))], ts=t0)
    engine.sync_context(events=[ev], summaries_by_event={}, strategies=[strat], settings=settings, now_ts=t0)
    assert engine._targets["ev_sh"].status == "IDLE"
    assert engine.on_ws_book_tick("y33", t0 + 0.1) == []
    assert "y33" not in engine._detector._windows

    # 2. MONITORING -> PRICE_LIMIT RELEASED clears _detector & blocks subsequent drop ticks
    hub.get_or_create("y33").apply_snapshot([(Decimal("0.85"), Decimal("50"))], [(Decimal("0.86"), Decimal("50"))], ts=t0 + 1.0)
    engine.sync_context(events=[ev], summaries_by_event={}, strategies=[strat], settings=settings, now_ts=t0 + 1.0)
    assert engine._targets["ev_sh"].status == "MONITORING"
    assert engine.on_ws_book_tick("y33", t0 + 1.1) == []
    assert len(engine._detector._windows["y33"]) == 1

    hub.get_or_create("y33").apply_snapshot([(Decimal("0.98"), Decimal("50"))], [(Decimal("0.99"), Decimal("50"))], ts=t0 + 1.2)
    assert engine.on_ws_book_tick("y33", t0 + 1.2) == []
    assert engine._targets["ev_sh"].status == "RELEASED"
    assert "y33" not in engine._detector._windows

    # Subsequent sharp drop while RELEASED MUST NOT record or emit
    hub.get_or_create("y33").apply_snapshot([(Decimal("0.55"), Decimal("50"))], [(Decimal("0.57"), Decimal("50"))], ts=t0 + 1.3)
    assert engine.on_ws_book_tick("y33", t0 + 1.3) == []
    assert "y33" not in engine._detector._windows

    # 3. TIMEOUT RELEASED in sync_context also clears _detector
    hub.get_or_create("y33").apply_snapshot([(Decimal("0.85"), Decimal("50"))], [(Decimal("0.86"), Decimal("50"))], ts=t0 + 2.0)
    engine.sync_context(events=[ev], summaries_by_event={}, strategies=[strat], settings=settings, now_ts=t0 + 2.0)
    assert engine.on_ws_book_tick("y33", t0 + 2.1) == []
    assert "y33" in engine._detector._windows

    hub.get_or_create("y33").apply_snapshot([(Decimal("0.65"), Decimal("50"))], [(Decimal("0.66"), Decimal("50"))], ts=t0 + 35.0)
    engine.sync_context(events=[ev], summaries_by_event={}, strategies=[strat], settings=settings, now_ts=t0 + 35.0)
    assert engine._targets["ev_sh"].status == "RELEASED"
    assert "TIMEOUT" in engine._targets["ev_sh"].status_reason
    assert "y33" not in engine._detector._windows


def test_p1_14_pure_clock_driven_rebound_without_event_loop_and_meltdown() -> None:
    st, ev = _make_shanghai_event()
    tz = ZoneInfo(st.tz_name)
    t0 = datetime(2026, 8, 10, 14, 0, tzinfo=tz).timestamp()

    fc = [
        HourlyForecastPoint(ts=int(datetime(2026, 8, 10, 14, 0, tzinfo=tz).timestamp()), temp_c=Decimal("33.0")),
        HourlyForecastPoint(ts=int(datetime(2026, 8, 10, 16, 0, tzinfo=tz).timestamp()), temp_c=Decimal("33.2")),
    ]
    summary = build_city_weather_summary(station=st, forecast=fc, target_date=date(2026, 8, 10), now_ts=t0)

    hub = OrderBookHub()
    for m in ev.markets:
        hub.register_pair(m.yes_token_id, m.no_token_id)
    hub.get_or_create("y33").apply_snapshot([(Decimal("0.85"), Decimal("50"))], [(Decimal("0.86"), Decimal("50"))], ts=t0)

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
        rebound_confirm_seconds=1.5,
        order_amount_usdc=Decimal("5"),
    )
    engine = FastReactionEngine(book_hub=hub)
    engine.sync_context(
        events=[ev],
        summaries_by_event={ev.event_id: summary},
        strategies=[strat_yes],
        settings=RuntimeSettings(fast_reaction_enabled=True),
        now_ts=t0,
    )
    assert engine.on_ws_book_tick("y33", t0 + 0.1) == []
    hub.get_or_create("y33").apply_snapshot([(Decimal("0.35"), Decimal("50"))], [(Decimal("0.36"), Decimal("50"))], ts=t0 + 0.2)
    # Without any running event loop, rebound is recorded (not dropped!) and creates no background tasks
    assert engine.on_ws_book_tick("y33", t0 + 0.2) == []
    assert len(engine._pending_rebounds) == 1
    assert not hasattr(engine, "_rebound_tasks")

    # Before confirm_at_ts (t0 + 1.7), poll returns empty
    assert engine.poll_due_rebounds(t0 + 1.0) == []
    assert len(engine._pending_rebounds) == 1

    # At/after confirm_at_ts, poll emits BUY_YES intent synchronously
    due = engine.poll_due_rebounds(t0 + 1.8)
    assert len(due) == 1
    assert due[0].outcome == "YES"
    assert due[0].side == "BUY"
    assert len(engine._pending_rebounds) == 0


def test_p1_14_per_token_mutex_blocks_conflicting_buy_yes_and_buy_no() -> None:
    st, ev = _make_shanghai_event()
    tz = ZoneInfo(st.tz_name)
    t0 = datetime(2026, 8, 10, 14, 0, tzinfo=tz).timestamp()

    fc = [
        HourlyForecastPoint(ts=int(datetime(2026, 8, 10, 14, 0, tzinfo=tz).timestamp()), temp_c=Decimal("33.0")),
        HourlyForecastPoint(ts=int(datetime(2026, 8, 10, 16, 0, tzinfo=tz).timestamp()), temp_c=Decimal("33.2")),
    ]
    summary = build_city_weather_summary(station=st, forecast=fc, target_date=date(2026, 8, 10), now_ts=t0)

    hub = OrderBookHub()
    for m in ev.markets:
        hub.register_pair(m.yes_token_id, m.no_token_id)
    hub.get_or_create("y33").apply_snapshot([(Decimal("0.85"), Decimal("50"))], [(Decimal("0.86"), Decimal("50"))], ts=t0)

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
        rebound_confirm_seconds=2.0,
        order_amount_usdc=Decimal("5"),
    )
    strat_no = StrategyConfig(
        name="FastBuyNo",
        strategy_type="flash_dislocation",
        market_category="highest",
        flash_target_side="BUY_NO",
        fast_trigger_price=Decimal("0.80"),
        flash_window_seconds=2.0,
        flash_drop_threshold=Decimal("0.40"),
        fast_no_max_price=Decimal("0.75"),
        order_amount_usdc=Decimal("5"),
    )

    # Case A: BUY_YES schedules rebound first -> BUY_NO MUST NOT emit on same tick or while pending
    engine = FastReactionEngine(book_hub=hub)
    engine.sync_context(
        events=[ev],
        summaries_by_event={ev.event_id: summary},
        strategies=[strat_yes, strat_no],
        settings=RuntimeSettings(fast_reaction_enabled=True),
        now_ts=t0,
    )
    engine.on_ws_book_tick("y33", t0 + 0.1)
    hub.get_or_create("y33").apply_snapshot([(Decimal("0.35"), Decimal("50"))], [(Decimal("0.36"), Decimal("50"))], ts=t0 + 0.2)
    intents = engine.on_ws_book_tick("y33", t0 + 0.2)
    assert intents == []
    assert len(engine._pending_rebounds) == 1
    assert engine.on_ws_book_tick("y33", t0 + 0.3) == []

    # Case B: BUY_NO emits first (inflight) -> BUY_YES MUST NOT schedule while BUY_NO is inflight
    engine2 = FastReactionEngine(book_hub=hub)
    hub.get_or_create("y33").apply_snapshot([(Decimal("0.85"), Decimal("50"))], [(Decimal("0.86"), Decimal("50"))], ts=t0 + 10.0)
    engine2.sync_context(
        events=[ev],
        summaries_by_event={ev.event_id: summary},
        strategies=[strat_no, strat_yes],
        settings=RuntimeSettings(fast_reaction_enabled=True),
        now_ts=t0 + 10.0,
    )
    engine2.on_ws_book_tick("y33", t0 + 10.1)
    hub.get_or_create("y33").apply_snapshot([(Decimal("0.35"), Decimal("50"))], [(Decimal("0.36"), Decimal("50"))], ts=t0 + 10.2)
    intents2 = engine2.on_ws_book_tick("y33", t0 + 10.2)
    assert len(intents2) == 1
    assert intents2[0].outcome == "NO"
    assert len(engine2._pending_rebounds) == 0


@pytest.mark.asyncio
async def test_p1_14_coordinator_drives_rebounds_and_shutdown_leaks_zero_tasks(tmp_path: Path) -> None:
    t0 = datetime(2026, 8, 10, 14, 0, tzinfo=ZoneInfo("Asia/Shanghai")).timestamp()
    clock = VirtualClock(t0)
    coord, _rt, ss, ld = _make_coord(tmp_path, clock)
    assert not hasattr(coord.fast_engine, "_on_intent_cb")

    st, ev = _make_shanghai_event()
    fc = [
        HourlyForecastPoint(ts=int(datetime(2026, 8, 10, 14, 0, tzinfo=ZoneInfo("Asia/Shanghai")).timestamp()), temp_c=Decimal("33.0")),
        HourlyForecastPoint(ts=int(datetime(2026, 8, 10, 16, 0, tzinfo=ZoneInfo("Asia/Shanghai")).timestamp()), temp_c=Decimal("33.2")),
    ]
    summary = build_city_weather_summary(station=st, forecast=fc, target_date=date(2026, 8, 10), now_ts=t0)
    for m in ev.markets:
        coord.book_hub.register_pair(m.yes_token_id, m.no_token_id)
    coord.book_hub.get_or_create("y33").apply_snapshot([(Decimal("0.85"), Decimal("50"))], [(Decimal("0.86"), Decimal("50"))], ts=t0)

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
        rebound_confirm_seconds=1.0,
        order_amount_usdc=Decimal("5"),
    )
    coord.fast_engine.sync_context(
        events=[ev],
        summaries_by_event={ev.event_id: summary},
        strategies=[strat_yes],
        settings=RuntimeSettings(fast_reaction_enabled=True),
        now_ts=t0,
    )
    dispatched: list[OrderIntent] = []
    done_ev = asyncio.Event()

    async def _fake_exec(intent: OrderIntent) -> None:
        dispatched.append(intent)
        done_ev.set()

    coord._execute_fast_intent = _fake_exec  # type: ignore[method-assign]

    coord._on_ws_book_tick("y33")
    clock.set_ts(t0 + 0.2)
    coord.book_hub.get_or_create("y33").apply_snapshot([(Decimal("0.35"), Decimal("50"))], [(Decimal("0.36"), Decimal("50"))], ts=t0 + 0.2)
    coord._on_ws_book_tick("y33")
    assert len(coord.fast_engine._pending_rebounds) == 1
    assert not hasattr(coord.fast_engine, "_rebound_tasks")

    # Advance VirtualClock past confirm window and trigger poll via WS tick
    clock.set_ts(t0 + 1.5)
    coord._on_ws_book_tick("y33")
    await asyncio.wait_for(done_ev.wait(), timeout=2.0)
    assert len(dispatched) == 1
    assert dispatched[0].outcome == "YES"

    await ss.init()
    await ld.init()
    coord.clob_ws.start = lambda: asyncio.sleep(0)  # type: ignore[method-assign]
    coord.clob_ws.stop = lambda: asyncio.sleep(0)  # type: ignore[method-assign]
    coord._started = True
    coord._tasks = [asyncio.create_task(coord._fast_rebound_loop())]
    await coord.shutdown()
    assert len(coord._tasks) == 0
    assert len(coord._bg_tasks) == 0
    assert len(coord.fast_engine._pending_rebounds) == 0


# ---------------------------------------------------------------------------
# #15 & #16: Emergency halt during in-flight submit, matched missing size, "0" trap
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_p1_15_emergency_halt_during_inflight_submit_triggers_cancel(tmp_path: Path) -> None:
    clock = VirtualClock(1000.0)
    ledger = AsyncLedger(db_path=tmp_path / "p1_15.db")
    await ledger.init()
    try:
        halted = False
        cancelled_ids: list[str] = []
        remote_orders: dict[str, dict[str, Any]] = {}

        class _InflightHaltGateway:
            is_ready = True

            def __init__(self) -> None:
                self.seq = 0
                self.next_state = "LIVE_OPEN"

            def prepare_order(self, intent: OrderIntent, *, chain_expiration_ts: int):
                self.seq += 1
                return intent, f"0xh_{self.seq}"

            async def submit_order(self, prepared: Any, order_hash: str, *, intent: OrderIntent, is_limit: bool) -> ClobSubmitResult:
                nonlocal halted
                # Emergency halt triggers while HTTP POST /order is in flight!
                halted = True
                cid = f"clob_{self.seq}"
                raw_st = "delayed" if self.next_state == "LIVE_DELAYED" else "live"
                remote_orders[cid] = {"id": cid, "status": raw_st, "size_matched": "0", "price": str(intent.limit_price)}
                return ClobSubmitResult(self.next_state, cid, order_hash, Decimal("0"), Decimal("0"), "", raw_st)  # type: ignore[arg-type]

            async def lookup_order(self, order_id_or_hash: str) -> tuple[str, dict[str, Any] | None]:
                d = remote_orders.get(order_id_or_hash)
                return ("FOUND", d) if d is not None else ("NOT_FOUND", None)

            async def get_order(self, clob_order_id: str) -> dict[str, Any] | None:
                return remote_orders.get(clob_order_id)

            async def get_open_orders(self):
                return []

            async def cancel_orders(self, clob_order_ids: list[str]) -> bool:
                cancelled_ids.extend(clob_order_ids)
                for cid in clob_order_ids:
                    if cid in remote_orders:
                        remote_orders[cid]["status"] = "canceled"
                return True

            async def cancel_all(self) -> bool:
                return True

        gw = _InflightHaltGateway()
        oms = OrderManagementSystem(
            clock=clock,
            ledger=ledger,
            gateway=gw,
            should_abort_submit=lambda _intent: halted,
        )

        for idx, st_name in enumerate(("LIVE_OPEN", "LIVE_DELAYED"), start=1):
            halted = False
            gw.next_state = st_name
            intent = _make_intent(
                key=f"halt_race_{idx}",
                token_id=f"yt_{idx}",
                counter_token_id=f"nt_{idx}",
                order_kind="LIMIT_GTD",
            )
            out = await oms.submit_intent(
                intent=intent,
                risk=RiskDecision(True, "OK", intent, Decimal("100"), Decimal("50")),
                allow_multi_same_side=False,
                wallet_cash_usdc=Decimal("100"),
            )
            assert not out.accepted
            assert out.state == "CANCELLED"
            assert f"clob_{idx}" in cancelled_ids
            assert out.order_id is not None
            row = await ledger.get_order(out.order_id)
            assert row is not None and row["state"] == "CANCELLED"
            assert Decimal(row["reserved_usdc"]) == Decimal("0")
    finally:
        await ledger.close()


@pytest.mark.asyncio
async def test_p1_16_matched_missing_fill_size_and_zero_string_price_trap(tmp_path: Path) -> None:
    # 1. _fallback_order_price never treats "0" as truthy
    assert _fallback_order_price({"avg_fill_price": "0", "limit_price": "0.75"}) == Decimal("0.75")
    assert _fallback_order_price({"avg_fill_price": "0.000", "limit_price": "0.75"}) == Decimal("0.75")
    assert _fallback_order_price({"avg_fill_price": "0.62", "limit_price": "0.75"}) == Decimal("0.62")

    clock = VirtualClock(1000.0)
    ledger = AsyncLedger(db_path=tmp_path / "p1_16.db")
    await ledger.init()
    try:
        class _MatchedVerifyGateway:
            is_ready = True

            def __init__(self) -> None:
                self.seq = 0
                self.lookup_map: dict[str, tuple[str, dict[str, Any] | None]] = {}

            def prepare_order(self, intent: OrderIntent, *, chain_expiration_ts: int):
                self.seq += 1
                return intent, f"0xh_{self.seq}"

            async def submit_order(self, prepared: Any, order_hash: str, *, intent: OrderIntent, is_limit: bool) -> ClobSubmitResult:
                return ClobSubmitResult(
                    mapped_state="FILLED",
                    clob_order_id=f"clob_m_{self.seq}",
                    order_hash=order_hash,
                    filled_shares=Decimal("0"),
                    avg_fill_price=Decimal("0"),
                    error_msg="",
                    raw_status="matched",
                )

            async def lookup_order(self, order_id_or_hash: str) -> tuple[str, dict[str, Any] | None]:
                return self.lookup_map.get(order_id_or_hash, ("NOT_FOUND", None))

            async def get_order(self, clob_order_id: str) -> dict[str, Any] | None:
                st, d = await self.lookup_order(clob_order_id)
                return d if st == "FOUND" else None

            async def get_open_orders(self):
                return []

            async def cancel_orders(self, clob_order_ids: list[str]) -> bool:
                return True

            async def cancel_all(self) -> bool:
                return True

        gw = _MatchedVerifyGateway()
        oms = OrderManagementSystem(clock=clock, ledger=ledger, gateway=gw)

        # Case A: matched with missing size/price and lookup NOT_FOUND -> stays RECONCILING (no false full fill!)
        i1 = _make_intent(key="m_unverified", token_id="y_a", counter_token_id="n_a", shares=Decimal("10"), price=Decimal("0.50"))
        out1 = await oms.submit_intent(
            intent=i1,
            risk=RiskDecision(True, "OK", i1, Decimal("100"), Decimal("50")),
            allow_multi_same_side=False,
            wallet_cash_usdc=Decimal("100"),
        )
        assert out1.state == "RECONCILING"
        assert out1.order_id is not None
        r1 = await ledger.get_order(out1.order_id)
        assert r1 is not None and r1["state"] == "RECONCILING"
        assert r1["clob_order_id"] == "clob_m_1"
        assert Decimal(r1["shares_filled"]) == Decimal("0")

        # Case B: matched with missing size/price -> lookup returns actual partial/verified fill (6 @ 0.48)
        gw.lookup_map["clob_m_2"] = (
            "FOUND",
            {"id": "clob_m_2", "status": "matched", "size_matched": "6", "price": "0.48"},
        )
        i2 = _make_intent(key="m_verified", token_id="y_b", counter_token_id="n_b", shares=Decimal("10"), price=Decimal("0.50"))
        out2 = await oms.submit_intent(
            intent=i2,
            risk=RiskDecision(True, "OK", i2, Decimal("100"), Decimal("50")),
            allow_multi_same_side=False,
            wallet_cash_usdc=Decimal("100"),
        )
        assert out2.state == "FILLED" and out2.order_id is not None
        r2 = await ledger.get_order(out2.order_id)
        assert r2 is not None and Decimal(r2["shares_filled"]) == Decimal("6")
        assert Decimal(r2["avg_fill_price"]) == Decimal("0.48")

        # Case C: cancel_all_orders when DB avg_fill_price="0" and remote matched has price="0" -> uses limit_price="0.50"
        gw.lookup_map["clob_m_1"] = (
            "FOUND",
            {"id": "clob_m_1", "status": "matched", "size_matched": "0", "price": "0"},
        )
        await oms.cancel_all_orders()
        r1_after = await ledger.get_order(out1.order_id)
        assert r1_after is not None and r1_after["state"] == "FILLED"
        assert Decimal(r1_after["avg_fill_price"]) == Decimal("0.50")
    finally:
        await ledger.close()


# ---------------------------------------------------------------------------
# #17: Orphan matching order & in-memory cash TOCTOU / fresh now_ts
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_p1_17_orphan_matching_priority_tight_fuzzy_and_fresh_now_ts(tmp_path: Path) -> None:
    clock = VirtualClock(1000.0)
    ledger = AsyncLedger(db_path=tmp_path / "p1_17a.db")
    await ledger.init()
    try:
        # 1. Tightened _match_orphan_order unit checks
        ord_row = {
            "order_id": "ord_1",
            "order_hash": "0xhash_exact",
            "token_id": "tok1",
            "side": "BUY",
            "limit_price": "0.50",
            "shares_requested": "10",
        }
        # Wrong original_size -> rejected
        assert (
            OrderManagementSystem._match_orphan_order(
                ord_row,
                [{"id": "r_diff", "asset_id": "tok1", "side": "BUY", "price": "0.50", "original_size": "20"}],
            )
            is None
        )
        # Sibling open/inflight order on same (token_id, side) -> rejected
        assert (
            OrderManagementSystem._match_orphan_order(
                ord_row,
                [{"id": "r_ok", "asset_id": "tok1", "side": "BUY", "price": "0.50", "original_size": "10"}],
                active_orders=[ord_row, {"order_id": "ord_2", "token_id": "tok1", "side": "BUY"}],
            )
            is None
        )
        # Unique match with matching original_size and no sibling -> accepted
        matched = OrderManagementSystem._match_orphan_order(
            ord_row,
            [{"id": "r_ok", "asset_id": "tok1", "side": "BUY", "price": "0.50", "original_size": "10.00"}],
            active_orders=[ord_row],
        )
        assert matched is not None and matched["id"] == "r_ok"

        # 2. Deterministic _lookup_order(order_hash) runs BEFORE fuzzy open-order fallback
        #    AND fresh self._clock.now_ts() is passed to apply_fill / on_buy_fill after HTTP
        debits: list[tuple[Decimal, float]] = []

        class _OrphanPriorityGateway:
            is_ready = True

            def prepare_order(self, intent: OrderIntent, *, chain_expiration_ts: int):
                return intent, "0xexact_hash"

            async def submit_order(self, prepared: Any, order_hash: str, *, intent: OrderIntent, is_limit: bool) -> ClobSubmitResult:
                clock.advance(25.0)  # HTTP took 25s
                return ClobSubmitResult("FILLED", "clob_fast", order_hash, intent.shares, intent.limit_price, "", "matched")

            async def lookup_order(self, order_id_or_hash: str) -> tuple[str, dict[str, Any] | None]:
                clock.advance(10.0)
                if order_id_or_hash == "0xexact_hash_2":
                    return "FOUND", {"id": "clob_exact_2", "status": "matched", "size_matched": "10", "price": "0.50"}
                return "NOT_FOUND", None

            async def get_order(self, clob_order_id: str) -> dict[str, Any] | None:
                return None

            async def get_open_orders(self) -> list[dict[str, Any]] | None:
                # Contains a fuzzy-matching distractor that MUST NOT shadow exact order_hash lookup!
                return [{"id": "clob_wrong_fuzzy", "asset_id": "y_b", "side": "BUY", "price": "0.50", "original_size": "10"}]

            async def get_trades(self) -> list[dict[str, Any]] | None:
                return []

            async def cancel_orders(self, clob_order_ids: list[str]) -> bool:
                return True

            async def cancel_all(self) -> bool:
                return True

        gw = _OrphanPriorityGateway()
        oms = OrderManagementSystem(
            clock=clock,
            ledger=ledger,
            gateway=gw,
            on_buy_fill=lambda amt, ts: debits.append((amt, ts)),
        )
        i1 = _make_intent(key="fresh_ts_1", token_id="y_a", counter_token_id="n_a", shares=Decimal("10"), price=Decimal("0.50"))
        await oms.submit_intent(
            intent=i1,
            risk=RiskDecision(True, "OK", i1, Decimal("100"), Decimal("50")),
            allow_multi_same_side=False,
            wallet_cash_usdc=Decimal("100"),
        )
        # Clock started at 1000.0, advanced +25s inside submit_order -> debit timestamp MUST be 1025.0!
        assert debits == [(Decimal("5.00"), 1025.0)]

        # Create an orphan RECONCILING order with order_hash="0xexact_hash_2"
        i2 = _make_intent(key="orph_prio", token_id="y_b", counter_token_id="n_b", shares=Decimal("10"), price=Decimal("0.50"))
        res2 = await ledger.reserve_and_create_intent(
            intent=i2,
            order_hash="0xexact_hash_2",
            chain_expiration_ts=0,
            local_deadline_ts=0.0,
            city_daily_cap=Decimal("100"),
            target_cap=Decimal("50"),
            allow_multi_strategy_same_side=False,
            wallet_cash_usdc=Decimal("100"),
            now_ts=clock.now_ts(),
        )
        assert res2.order_id is not None
        await ledger.mark_order_submitted(order_id=res2.order_id, new_state="RECONCILING", now_ts=clock.now_ts())
        await oms.reconcile_open_orders()

        r2 = await ledger.get_order(res2.order_id)
        assert r2 is not None and r2["state"] == "FILLED"
        assert r2["clob_order_id"] == "clob_exact_2"
        assert debits[-1] == (Decimal("5.00"), 1035.0)
    finally:
        await ledger.close()


@pytest.mark.asyncio
async def test_p1_17_cash_toctou_eliminated_between_fill_release_and_concurrent_submit(tmp_path: Path) -> None:
    t0 = 2_000_000.0
    clock = VirtualClock(t0)
    coord, _rt, ss, ld = _make_coord(tmp_path, clock)
    await ss.init()
    await ld.init()
    try:
        coord._live_wallet_cash_usdc = Decimal("10.00")

        class _RaceGateway:
            is_ready = True

            def __init__(self) -> None:
                self.seq = 0
                self.remote: dict[str, dict[str, Any]] = {}

            def prepare_order(self, intent: OrderIntent, *, chain_expiration_ts: int):
                self.seq += 1
                return intent, f"0xr_{self.seq}"

            async def submit_order(self, prepared: Any, order_hash: str, *, intent: OrderIntent, is_limit: bool) -> ClobSubmitResult:
                cid = f"clob_{self.seq}"
                self.remote[cid] = {"id": cid, "status": "live", "size_matched": "0", "price": str(intent.limit_price)}
                return ClobSubmitResult("LIVE_OPEN", cid, order_hash, Decimal("0"), Decimal("0"), "", "live")

            async def get_order(self, clob_order_id: str) -> dict[str, Any] | None:
                return self.remote.get(clob_order_id)

            async def get_open_orders(self):
                return []

            async def cancel_orders(self, clob_order_ids: list[str]) -> bool:
                return True

            async def cancel_all(self) -> bool:
                return True

        gw = _RaceGateway()
        coord.oms = OrderManagementSystem(
            clock=clock,
            ledger=ld,
            gateway=gw,
            on_buy_fill=coord._record_filled_buy_debit,
            wallet_cash_reader=lambda: coord._live_wallet_cash_usdc,
        )

        # Order A reserves $6.00 out of $10.00
        i_a = _make_intent(key="race_a", token_id="y_a", counter_token_id="n_a", shares=Decimal("12"), price=Decimal("0.50"))
        out_a = await coord._submit_intent_and_sync_cash(
            intent=i_a,
            risk=RiskDecision(True, "OK", i_a, Decimal("100"), Decimal("50")),
            allow_multi_same_side=False,
        )
        assert out_a.state == "LIVE_OPEN"

        # Now Order A fills remotely ($6.00) while Order B ($6.00) concurrently tries to submit
        gw.remote["clob_1"]["status"] = "matched"
        gw.remote["clob_1"]["size_matched"] = "12"
        i_b = _make_intent(key="race_b", token_id="y_b", counter_token_id="n_b", shares=Decimal("12"), price=Decimal("0.50"))

        _, out_b = await asyncio.gather(
            coord.oms.reconcile_open_orders(),
            coord._submit_intent_and_sync_cash(
                intent=i_b,
                risk=RiskDecision(True, "OK", i_b, Decimal("100"), Decimal("50")),
                allow_multi_same_side=False,
            ),
        )
        assert not out_b.accepted
        assert "Insufficient unreserved live USDC" in out_b.message
        assert coord._live_wallet_cash_usdc == Decimal("4.00")
    finally:
        await coord.http_factory.close_all()
        await ld.close()
        await ss.close()


# ---------------------------------------------------------------------------
# #18: Dynamic tick_size_change (WS + REST /book -> OrderBookHub -> Reflow & Coordinator)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_p1_18_dynamic_tick_size_ws_rest_reflow_and_coordinator(tmp_path: Path) -> None:
    t0 = datetime(2026, 7, 10, 18, 0, tzinfo=ZoneInfo("Europe/London")).timestamp()
    clock = VirtualClock(t0)
    coord, _rt, ss, ld = _make_coord(tmp_path, clock)
    await ss.init()
    await ld.init()
    try:
        # 1. WS tick_size_change updates OrderBookHub
        ws = PolymarketWsAdapter(coord.book_hub, clock)
        ws._handle_message(
            json.dumps(
                {
                    "event_type": "tick_size_change",
                    "asset_id": "y20",
                    "old_tick_size": "0.01",
                    "new_tick_size": "0.001",
                }
            )
        )
        assert coord.book_hub.get_tick_size("y20") == Decimal("0.001")

        # 2. REST /book tick_size updates OrderBookHub during _hydrate_missing_orderbooks
        pk = Account.create().key.to_0x_hex()
        env = EnvSettings(_env_file=None, POLYMARKET_PRIVATE_KEY=SecretStr(pk))
        hf = HttpClientFactory(env)
        hf._clients["polymarket"] = httpx.AsyncClient(
            transport=httpx.MockTransport(
                lambda _req: httpx.Response(
                    200,
                    json={
                        "tick_size": "0.005",
                        "bids": [{"price": "0.95", "size": "10"}],
                        "asks": [{"price": "0.97", "size": "10"}],
                    },
                )
            )
        )
        try:
            coord.clob = PolymarketClobAdapter(hf, env, OrderSigner(env))
            await coord._hydrate_missing_orderbooks(["y21"])
            assert coord.book_hub.get_tick_size("y21") == Decimal("0.005")
        finally:
            await hf.close_all()

        # 3. ReflowEngine prefers live tick_size (0.001) over static Gamma market.tick_size (0.01)
        ev = _make_london_event(tick_size=Decimal("0.01"))
        coord._events = [ev]
        coord._events_by_id = {ev.event_id: ev}
        coord._live_wallet_cash_usdc = Decimal("100")
        coord.book_hub.get_or_create("y20").apply_snapshot([(Decimal("0.996"), Decimal("50"))], [(Decimal("0.998"), Decimal("50"))], ts=t0)

        pos = OpenPositionView(
            position_id="pos_tick",
            city="London",
            station_local_date="2026-07-10",
            event_id=ev.event_id,
            condition_id="c_m1",
            market_id="m1",
            market_question="20°C or below",
            bucket_label="20°C or below",
            token_id="y20",
            counter_token_id="n20",
            outcome="YES",
            shares=Decimal("10"),
            avg_entry_price=Decimal("0.90"),
            cost_basis_usdc=Decimal("9.00"),
            neg_risk=True,
            tick_size=Decimal("0.01"),
            min_order_size=Decimal("5"),
            strategy_id="s1",
            opened_ts=t0 - 100,
        )
        cfg = RuntimeSettings(
            reflow_enabled=True,
            reflow_target_price=Decimal("0.995"),
            reflow_trigger_mode="low_balance",
            reflow_low_balance_threshold=Decimal("10"),
        )
        intents, _ = await coord.reflow_engine.check_and_build_intents(
            positions=[pos],
            events_by_id=coord._events_by_id,
            settings=cfg,
            wallet_cash_usdc=Decimal("0"),
            now_ts=t0,
        )
        assert len(intents) == 1
        assert intents[0].tick_size == Decimal("0.001")
        assert intents[0].limit_price == Decimal("0.995")

        # 4. Coordinator manual_buy_bucket & manual_close_position prefer live tick_size (0.001)
        captured: list[OrderIntent] = []

        class _CaptureGateway:
            is_ready = True

            def prepare_order(self, intent: OrderIntent, *, chain_expiration_ts: int):
                return intent, "0xtick"

            async def submit_order(self, prepared: Any, order_hash: str, *, intent: OrderIntent, is_limit: bool):
                captured.append(intent)
                return ClobSubmitResult("FILLED", "clob_t", order_hash, intent.shares, intent.limit_price, "", "matched")

            async def get_order(self, clob_order_id: str):
                return None

            async def get_open_orders(self):
                return []

            async def cancel_orders(self, clob_order_ids: list[str]):
                return True

            async def cancel_all(self):
                return True

        coord.oms = OrderManagementSystem(clock=clock, ledger=ld, gateway=_CaptureGateway())  # type: ignore[arg-type]
        buy_out = await coord.manual_buy_bucket(event_id=ev.event_id, market_id="m1", outcome="YES", amount_usdc=Decimal("5"))
        assert buy_out.accepted
        assert captured[0].tick_size == Decimal("0.001")

        # Seed position with stale 0.01 tick and close -> uses live 0.001 tick (0.996 * 0.90 = 0.8964 -> 0.896)
        await ld.seed_open_position_for_test(pos)
        close_out = await coord.manual_close_position("pos_tick")
        assert close_out.accepted
        assert captured[1].tick_size == Decimal("0.001")
        assert captured[1].limit_price == Decimal("0.896")
    finally:
        await coord.http_factory.close_all()
        await ld.close()
        await ss.close()


@pytest.mark.asyncio
async def test_oms_reconcile_remote_order_honors_explicit_now_ts(tmp_path: Path) -> None:
    clock = VirtualClock(1_780_000_000.0)
    ld = AsyncLedger(db_path=tmp_path / "live.db")
    await ld.init()
    try:
        class _DummyGw:
            is_ready = True

            def prepare_order(self, intent: OrderIntent, *, chain_expiration_ts: int):
                return intent, "0xhash_ts"

            async def submit_order(self, prepared: Any, order_hash: str, *, intent: OrderIntent, is_limit: bool):
                return ClobSubmitResult("LIVE_OPEN", "clob_ts_1", order_hash, Decimal("0"), intent.limit_price, "", "live")

        oms = OrderManagementSystem(clock=clock, ledger=ld, gateway=_DummyGw())  # type: ignore[arg-type]
        intent = _make_intent(
            key="reconcile_ts_test",
            order_kind="LIMIT_GTD",
            created_ts=clock.now_ts(),
        )
        out = await oms.submit_intent(
            intent=intent,
            risk=RiskDecision(True, "OK", intent, Decimal("100"), Decimal("50")),
            allow_multi_same_side=False,
            wallet_cash_usdc=Decimal("100"),
        )
        assert out.accepted and out.order_id is not None
        ord_row = await ld.get_order(out.order_id)
        assert ord_row is not None

        explicit_ts = 1_780_005_555.0
        await oms._reconcile_remote_order(
            ord_row=ord_row,
            remote={"status": "canceled", "size_matched": "0", "price": "0.50"},
            clob_id="clob_ts_1",
            fs=FeeSchedule(),
            is_maker=True,
            now_ts=explicit_ts,
        )
        updated = await ld.get_order(out.order_id)
        assert updated is not None
        assert updated["state"] == "CANCELLED"
        assert float(updated["updated_ts"]) == explicit_ts
    finally:
        await ld.close()


@pytest.mark.asyncio
async def test_guardian_refreshes_stale_books_and_alerts_on_failure(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    import logging

    clock = VirtualClock(1_780_000_500.0)
    coord, _rt, ss, ld = _make_coord(tmp_path, clock)
    await ld.init()
    await ss.init()
    try:
        ev = _make_london_event()
        coord._events_by_id = {ev.event_id: ev}
        coord.book_hub.register_pair("y20", "n20")
        coord.book_hub.register_pair("y21", "n21")

        # Mark y20 fresh but counter n20 stale (>120s) -> merged top.updated_ts is stale!
        coord.book_hub.get_or_create("y20").apply_snapshot(
            [(Decimal("0.30"), Decimal("50"))], [(Decimal("0.32"), Decimal("50"))], ts=clock.now_ts() - 5
        )
        coord.book_hub.get_or_create("n20").apply_snapshot(
            [(Decimal("0.68"), Decimal("50"))], [(Decimal("0.70"), Decimal("50"))], ts=clock.now_ts() - 200
        )

        pos = OpenPositionView(
            position_id="pos_guard_1",
            city="London",
            station_local_date="2026-08-10",
            event_id=ev.event_id,
            condition_id="c_m1",
            market_id="m1",
            market_question="20°C or below",
            bucket_label="20°C or below",
            token_id="y20",
            counter_token_id="n20",
            outcome="YES",
            shares=Decimal("10"),
            avg_entry_price=Decimal("0.90"),
            cost_basis_usdc=Decimal("9.00"),
            neg_risk=True,
            tick_size=Decimal("0.01"),
            min_order_size=Decimal("5"),
            strategy_id="s1",
            opened_ts=clock.now_ts() - 300,
        )

        refreshed: list[str] = []

        async def _fake_get_orderbook(tok: str) -> Any:
            refreshed.append(tok)
            if tok == "y20":
                return ([(Decimal("0.30"), Decimal("50"))], [(Decimal("0.32"), Decimal("50"))])
            if tok == "n20":
                return ([(Decimal("0.68"), Decimal("50"))], [(Decimal("0.70"), Decimal("50"))])
            return None

        coord.clob.get_orderbook = _fake_get_orderbook  # type: ignore[method-assign]
        await coord._refresh_stale_guardian_books(
            positions=[pos], events_by_id=coord._events_by_id, now_ts=clock.now_ts()
        )
        assert "y20" in refreshed and "n20" in refreshed
        top = coord.book_hub.top_of_book("y20")
        assert top is not None
        assert (clock.now_ts() - top.updated_ts) <= 1.0

        # Now advance clock > 120s and fail REST refresh -> must emit throttled warning
        clock.advance(200.0)

        async def _failing_get_orderbook(tok: str) -> Any:
            return None

        coord.clob.get_orderbook = _failing_get_orderbook  # type: ignore[method-assign]
        with caplog.at_level(logging.WARNING, logger="TradingCoordinator"):
            await coord._refresh_stale_guardian_books(
                positions=[pos], events_by_id=coord._events_by_id, now_ts=clock.now_ts()
            )
        assert any("持仓守卫告警" in rec.message for rec in caplog.records)
    finally:
        await coord.http_factory.close_all()
        await ld.close()
        await ss.close()


@pytest.mark.asyncio
async def test_guardian_proactively_refreshes_book_10s_before_expiry(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """Books aged >110s (10s lead before 120s expiry) must be refreshed before crossing 120s."""
    import logging

    clock = VirtualClock(1_786_380_000.0)
    coord, _rt, ss, ld = _make_coord(tmp_path, clock)
    await ld.init()
    await ss.init()
    try:
        ev = _make_london_event()
        coord._events_by_id = {ev.event_id: ev}
        coord.book_hub.register_pair("y20", "n20")
        coord.book_hub.register_pair("y21", "n21")

        # Position book is 115s old (under 120s, but past the 110s proactive refresh threshold);
        # rival book is 125s old. Simulate 6s REST latency so an unrefreshed book would cross 120s.
        coord.book_hub.get_or_create("y20").apply_snapshot(
            [(Decimal("0.98"), Decimal("50"))], [(Decimal("0.99"), Decimal("50"))], ts=clock.now_ts() - 115
        )
        coord.book_hub.get_or_create("n20").apply_snapshot(
            [(Decimal("0.01"), Decimal("50"))], [(Decimal("0.02"), Decimal("50"))], ts=clock.now_ts() - 115
        )
        coord.book_hub.get_or_create("y21").apply_snapshot(
            [(Decimal("0.01"), Decimal("50"))], [(Decimal("0.02"), Decimal("50"))], ts=clock.now_ts() - 125
        )
        coord.book_hub.get_or_create("n21").apply_snapshot(
            [(Decimal("0.98"), Decimal("50"))], [(Decimal("0.99"), Decimal("50"))], ts=clock.now_ts() - 125
        )

        pos = OpenPositionView(
            position_id="pos_guard_proactive",
            city="London",
            station_local_date="2026-08-10",
            event_id=ev.event_id,
            condition_id="c_m1",
            market_id="m1",
            market_question="20°C or below",
            bucket_label="20°C or below",
            token_id="y20",
            counter_token_id="n20",
            outcome="YES",
            shares=Decimal("10"),
            avg_entry_price=Decimal("0.98"),
            cost_basis_usdc=Decimal("9.80"),
            neg_risk=True,
            tick_size=Decimal("0.01"),
            min_order_size=Decimal("5"),
            strategy_id="s1",
            opened_ts=clock.now_ts() - 300,
        )

        refreshed: list[str] = []

        async def _slow_get_orderbook(tok: str) -> Any:
            refreshed.append(tok)
            clock.advance(1.5)
            if tok in ("y20", "n21"):
                return ([(Decimal("0.98"), Decimal("50"))], [(Decimal("0.99"), Decimal("50"))])
            if tok in ("n20", "y21"):
                return ([(Decimal("0.01"), Decimal("50"))], [(Decimal("0.02"), Decimal("50"))])
            return None

        coord.clob.get_orderbook = _slow_get_orderbook  # type: ignore[method-assign]
        with caplog.at_level(logging.WARNING, logger="TradingCoordinator"):
            await coord._refresh_stale_guardian_books(
                positions=[pos], events_by_id=coord._events_by_id, now_ts=clock.now_ts()
            )

        assert {"y20", "n20", "y21", "n21"}.issubset(set(refreshed))
        assert not any("持仓守卫告警" in rec.message for rec in caplog.records)
        top = coord.book_hub.top_of_book("y20")
        assert top is not None
        assert (clock.now_ts() - top.updated_ts) <= 10.0
    finally:
        await coord.http_factory.close_all()
        await ld.close()
        await ss.close()
