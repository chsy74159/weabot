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

    # Spread 1 tick (0.970 / 0.971) with strict_maker=True -> passively joins best_bid (0.970 < 0.971)
    hub.get_or_create("y").apply_snapshot(
        [(Decimal("0.970"), Decimal("20"))], [(Decimal("0.971"), Decimal("20"))], ts=101.0
    )
    px2, err2 = compute_maker_limit_price(strat, market, hub.top_of_book("y"))  # type: ignore[arg-type]
    assert err2 == ""
    assert px2 == Decimal("0.970")

    # Locked / crossed book (0.971 / 0.971) -> aborts safely to avoid crossing
    hub.get_or_create("y").apply_snapshot(
        [(Decimal("0.971"), Decimal("20"))], [(Decimal("0.971"), Decimal("20"))], ts=102.0
    )
    px3, err3 = compute_maker_limit_price(strat, market, hub.top_of_book("y"))  # type: ignore[arg-type]
    assert px3 is None
    assert "锁盘" in err3 or "倒挂" in err3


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
        require_fresh_metar=False,  # exercise the legacy NWP fallback path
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

    # Cash == None (fail-closed) does NOT trigger low_balance even with open positions
    intents_none, _ = await reflow.check_and_build_intents(
        positions=[pos], events_by_id={"ev_ref": ev}, settings=cfg, wallet_cash_usdc=None, now_ts=1000.0
    )
    assert intents_none == []

    # Cash == 0.0 with empty positions does NOT trigger low_balance (avoids empty/unfunded loop)
    intents_empty, _ = await reflow.check_and_build_intents(
        positions=[], events_by_id={"ev_ref": ev}, settings=cfg, wallet_cash_usdc=Decimal("0"), now_ts=1000.0
    )
    assert intents_empty == []

    # Cash == 0.0 with open positions DOES trigger low_balance
    intents0, _ = await reflow.check_and_build_intents(
        positions=[pos], events_by_id={"ev_ref": ev}, settings=cfg, wallet_cash_usdc=Decimal("0"), now_ts=1000.0
    )
    assert len(intents0) == 1
    assert intents0[0].side == "SELL"

    # Fresh engine: Cash == 5.0 (< 10.0) triggers reflow and stamps 1800s cooldown
    reflow = ReflowEngine(book_hub=hub)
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
        self.lookup_result: tuple[str, dict[str, Any] | None] = ("NOT_FOUND", None)
        self.remote_trades: list[dict[str, Any]] | None = []
        self.order_hash = "0xorphan_hash"
        self.cancel_all_ok = True

    def prepare_order(self, intent: OrderIntent, *, chain_expiration_ts: int):
        return intent, self.order_hash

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
        st, data = self.lookup_result
        return data if st == "FOUND" else None

    async def lookup_order(self, order_id_or_hash: str) -> tuple[str, dict[str, Any] | None]:
        return self.lookup_result

    async def get_open_orders(self) -> list[dict[str, Any]] | None:
        return list(self.remote_open)

    async def get_trades(self) -> list[dict[str, Any]] | None:
        return list(self.remote_trades) if self.remote_trades is not None else None

    async def cancel_orders(self, clob_order_ids: list[str]) -> bool:
        return True

    async def cancel_all(self) -> bool:
        return self.cancel_all_ok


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

        # Advance past 90s grace with triple-confirmed absence -> reconciler safely releases reserved USDC!
        clock.set_ts(1100.0)
        await oms.reconcile_open_orders()
        acct_after = await ledger.get_account_summary()
        assert Decimal(acct_after["reserved_usdc"]) == Decimal("0")
    finally:
        await ledger.close()


class _StatefulMockGateway:
    is_ready = True

    def __init__(self) -> None:
        self.remote_orders: dict[str, dict[str, Any]] = {}
        self.cancel_orders_ok = True
        self.cancel_all_ok = True
        self._seq = 0

    def prepare_order(self, intent: OrderIntent, *, chain_expiration_ts: int):
        self._seq += 1
        return intent, f"0xhash_{self._seq}"

    async def submit_order(
        self, prepared: Any, order_hash: str, *, intent: OrderIntent, is_limit: bool
    ) -> ClobSubmitResult:
        clob_id = f"clob_{self._seq}"
        self.remote_orders[clob_id] = {
            "id": clob_id,
            "status": "live",
            "size_matched": "0",
            "price": str(intent.limit_price),
        }
        return ClobSubmitResult(
            mapped_state="LIVE_OPEN",
            clob_order_id=clob_id,
            order_hash=order_hash,
            filled_shares=Decimal("0"),
            avg_fill_price=Decimal("0"),
            error_msg="",
            raw_status="live",
        )

    async def get_order(self, clob_order_id: str) -> dict[str, Any] | None:
        return self.remote_orders.get(clob_order_id)

    async def lookup_order(self, order_id_or_hash: str) -> tuple[str, dict[str, Any] | None]:
        data = self.remote_orders.get(order_id_or_hash)
        return ("FOUND", data) if data is not None else ("NOT_FOUND", None)

    async def get_open_orders(self) -> list[dict[str, Any]] | None:
        return [o for o in self.remote_orders.values() if o.get("status") == "live"]

    async def get_trades(self) -> list[dict[str, Any]] | None:
        return []

    async def cancel_orders(self, clob_order_ids: list[str]) -> bool:
        if not self.cancel_orders_ok:
            return False
        for cid in clob_order_ids:
            o = self.remote_orders.get(cid)
            if o is not None and o.get("status") in ("live", "delayed"):
                o["status"] = "canceled"
        return True

    async def cancel_all(self) -> bool:
        if not self.cancel_all_ok:
            return False
        for o in self.remote_orders.values():
            if o.get("status") in ("live", "delayed"):
                o["status"] = "canceled"
        return True


def _make_limit_intent(key: str, *, shares: Decimal = Decimal("100"), price: Decimal = Decimal("0.50"), token_id: str = "y_tok", counter_token_id: str = "n_tok") -> OrderIntent:
    return OrderIntent(
        idempotency_key=key,
        strategy_id="s1",
        strategy_type="tail_limit_maker",
        city="London",
        station_local_date="2026-07-10",
        event_id="ev1",
        condition_id="c1",
        market_id="m1",
        market_question="30C",
        bucket_label="30C",
        token_id=token_id,
        counter_token_id=counter_token_id,
        outcome="YES",
        side="BUY",
        order_kind="LIMIT_GTD",
        limit_price=price,
        amount_usdc=(shares * price).quantize(Decimal("0.01")),
        shares=shares,
        tick_size=Decimal("0.01"),
        min_order_size=Decimal("5"),
        neg_risk=True,
        post_only=False,
        local_timeout_seconds=60,
        created_ts=1000.0,
    )


@pytest.mark.asyncio
async def test_oms_partial_fill_cumulative_no_drop_no_fee_loop_no_double_fill(tmp_path: Path) -> None:
    clock = VirtualClock(initial_ts=1000.0)
    ledger = AsyncLedger(db_path=tmp_path / "fills.db")
    await ledger.init()
    try:
        gw = _StatefulMockGateway()
        oms = OrderManagementSystem(clock=clock, ledger=ledger, gateway=gw)
        fs = FeeSchedule(fees_enabled=True, rate=Decimal("0.01"), exponent=1)

        intent = _make_limit_intent("k_multi", shares=Decimal("100"), price=Decimal("0.50"))
        risk = RiskDecision(True, "OK", intent, Decimal("200"), Decimal("200"))
        out = await oms.submit_intent(
            intent=intent, risk=risk, allow_multi_same_side=False, fee_schedule=fs, wallet_cash_usdc=Decimal("500")
        )
        assert out.accepted and out.order_id is not None

        # 1. First partial fill: 40 shares
        gw.remote_orders["clob_1"]["size_matched"] = "40"
        await oms.reconcile_open_orders(fee_map={"m1": fs})
        ord_row = await ledger.get_order(out.order_id)
        assert ord_row is not None
        assert ord_row["state"] == "PARTIALLY_FILLED"
        assert Decimal(ord_row["shares_filled"]) == Decimal("40")
        fee_after_40 = Decimal(ord_row["fee_usdc"])
        assert fee_after_40 > Decimal("0")

        # 2. Second partial fill: cumulative 60 (+20) -> MUST NOT drop 20 shares!
        gw.remote_orders["clob_1"]["size_matched"] = "60"
        await oms.reconcile_open_orders(fee_map={"m1": fs})
        ord_row = await ledger.get_order(out.order_id)
        assert ord_row is not None
        assert Decimal(ord_row["shares_filled"]) == Decimal("60")
        fee_after_60 = Decimal(ord_row["fee_usdc"])
        assert fee_after_60 > fee_after_40

        # 3. Repeated poll at same cumulative 60 -> strictly idempotent, NO fee loop!
        await oms.reconcile_open_orders(fee_map={"m1": fs})
        await oms.reconcile_open_orders(fee_map={"m1": fs})
        ord_row = await ledger.get_order(out.order_id)
        assert ord_row is not None
        assert Decimal(ord_row["shares_filled"]) == Decimal("60")
        assert Decimal(ord_row["fee_usdc"]) == fee_after_60

        # 4. Partial fill reaches 100 while status still "live", then remote transitions to "filled" at 100
        #    -> MUST NOT double position to 200!
        gw.remote_orders["clob_1"]["size_matched"] = "100"
        await oms.reconcile_open_orders(fee_map={"m1": fs})
        gw.remote_orders["clob_1"]["status"] = "filled"
        await oms.reconcile_open_orders(fee_map={"m1": fs})

        ord_row = await ledger.get_order(out.order_id)
        assert ord_row is not None
        assert ord_row["state"] == "FILLED"
        assert Decimal(ord_row["shares_filled"]) == Decimal("100")
        positions = await ledger.list_open_positions()
        assert len(positions) == 1
        assert positions[0].shares == Decimal("100")
        fills = await ledger.list_fills()
        assert sum(Decimal(f["shares"]) for f in fills) == Decimal("100")
        acct = await ledger.get_account_summary()
        assert Decimal(acct["reserved_usdc"]) == Decimal("0")
    finally:
        await ledger.close()


@pytest.mark.asyncio
async def test_oms_cancel_order_and_cancel_all_respect_remote_failures_and_partial_fills(tmp_path: Path) -> None:
    clock = VirtualClock(initial_ts=1000.0)
    ledger = AsyncLedger(db_path=tmp_path / "cancel_guard.db")
    await ledger.init()
    try:
        gw = _StatefulMockGateway()
        oms = OrderManagementSystem(clock=clock, ledger=ledger, gateway=gw)

        intent1 = _make_limit_intent("k_c1", shares=Decimal("20"), price=Decimal("0.50"), token_id="y1", counter_token_id="n1")
        out1 = await oms.submit_intent(
            intent=intent1,
            risk=RiskDecision(True, "OK", intent1, Decimal("200"), Decimal("200")),
            allow_multi_same_side=False,
            wallet_cash_usdc=Decimal("500"),
        )
        assert out1.order_id is not None

        # Partial fill 8 shares while remote cancel_orders fails -> must stay PARTIALLY_FILLED and return False
        gw.remote_orders["clob_1"]["size_matched"] = "8"
        gw.cancel_orders_ok = False
        ok = await oms.cancel_order(order_id=out1.order_id)
        assert ok is False
        row1 = await ledger.get_order(out1.order_id)
        assert row1 is not None
        assert row1["state"] == "PARTIALLY_FILLED"
        assert Decimal(row1["shares_filled"]) == Decimal("8")

        # Remote cancel_all fails -> local state untouched, reserved_usdc preserved
        gw.cancel_all_ok = False
        cnt_fail = await oms.cancel_all_orders()
        assert cnt_fail == 0
        assert oms.last_cancel_all_remote_ok is False
        row1_after_fail = await ledger.get_order(out1.order_id)
        assert row1_after_fail is not None and row1_after_fail["state"] == "PARTIALLY_FILLED"

        # Add a second unfilled LIVE_OPEN order and an orphan RECONCILING order
        intent2 = _make_limit_intent("k_c2", shares=Decimal("10"), price=Decimal("0.50"), token_id="y2", counter_token_id="n2")
        out2 = await oms.submit_intent(
            intent=intent2,
            risk=RiskDecision(True, "OK", intent2, Decimal("200"), Decimal("200")),
            allow_multi_same_side=False,
            wallet_cash_usdc=Decimal("500"),
        )
        assert out2.order_id is not None

        orphan_intent = _make_limit_intent("k_orph", shares=Decimal("10"), price=Decimal("0.50"), token_id="y3", counter_token_id="n3")
        res_orph = await ledger.reserve_and_create_intent(
            intent=orphan_intent,
            order_hash="0xorph_cancel_all",
            chain_expiration_ts=0,
            local_deadline_ts=0.0,
            city_daily_cap=Decimal("200"),
            target_cap=Decimal("200"),
            allow_multi_strategy_same_side=False,
            wallet_cash_usdc=Decimal("500"),
            now_ts=1000.0,
        )
        assert res_orph.order_id is not None
        await ledger.mark_order_submitted(order_id=res_orph.order_id, new_state="RECONCILING", now_ts=1000.0)

        # Remote cancel_all succeeds while clob_1 picked up 2 more last-second shares (cum=10)
        gw.remote_orders["clob_1"]["size_matched"] = "10"
        gw.cancel_all_ok = True
        cnt_ok = await oms.cancel_all_orders()
        assert oms.last_cancel_all_remote_ok is True
        assert cnt_ok == 2

        # Order 1 finalized as FILLED with 10 shares (NOT CANCELLED!), Order 2 CANCELLED, Orphan preserved in RECONCILING
        r1 = await ledger.get_order(out1.order_id)
        r2 = await ledger.get_order(out2.order_id)
        r3 = await ledger.get_order(res_orph.order_id)
        assert r1 is not None and r1["state"] == "FILLED" and Decimal(r1["shares_filled"]) == Decimal("10")
        assert r2 is not None and r2["state"] == "CANCELLED"
        assert r3 is not None and r3["state"] == "RECONCILING"
    finally:
        await ledger.close()


@pytest.mark.asyncio
async def test_oms_orphan_recovers_instant_fill_via_lookup_and_trades_and_fail_closed(tmp_path: Path) -> None:
    clock = VirtualClock(initial_ts=1000.0)
    ledger = AsyncLedger(db_path=tmp_path / "orphan_triple.db")
    await ledger.init()
    try:
        # Case A: Instant-filled IOC recovered via lookup_order(order_hash) even before 90s
        gw_a = _OrphanMockGateway()
        gw_a.order_hash = "0xhash_ioc_lookup"
        gw_a.lookup_result = ("FOUND", {"id": "0xhash_ioc_lookup", "status": "matched", "size_matched": "10", "price": "0.50"})
        oms_a = OrderManagementSystem(clock=clock, ledger=ledger, gateway=gw_a)
        i_a = _make_limit_intent("k_ioc_a", shares=Decimal("10"), price=Decimal("0.50"), token_id="ya", counter_token_id="na")
        out_a = await oms_a.submit_intent(
            intent=i_a, risk=RiskDecision(True, "OK", i_a, Decimal("200"), Decimal("200")), allow_multi_same_side=False, wallet_cash_usdc=Decimal("500")
        )
        assert out_a.state == "RECONCILING" and out_a.order_id is not None
        clock.set_ts(1005.0)
        await oms_a.reconcile_open_orders()
        row_a = await ledger.get_order(out_a.order_id)
        assert row_a is not None and row_a["state"] == "FILLED" and Decimal(row_a["shares_filled"]) == Decimal("10")

        # Case B: Instant-filled IOC recovered via /data/trades when lookup_order returns NOT_FOUND
        gw_b = _OrphanMockGateway()
        gw_b.order_hash = "0xhash_ioc_trades"
        gw_b.lookup_result = ("NOT_FOUND", None)
        gw_b.remote_trades = [{"taker_order_id": "0xhash_ioc_trades", "size": "10", "price": "0.50"}]
        oms_b = OrderManagementSystem(clock=clock, ledger=ledger, gateway=gw_b)
        i_b = _make_limit_intent("k_ioc_b", shares=Decimal("10"), price=Decimal("0.50"), token_id="yb", counter_token_id="nb")
        out_b = await oms_b.submit_intent(
            intent=i_b, risk=RiskDecision(True, "OK", i_b, Decimal("200"), Decimal("200")), allow_multi_same_side=False, wallet_cash_usdc=Decimal("500")
        )
        assert out_b.order_id is not None
        clock.set_ts(1010.0)
        await oms_b.reconcile_open_orders()
        row_b = await ledger.get_order(out_b.order_id)
        assert row_b is not None and row_b["state"] == "FILLED" and Decimal(row_b["shares_filled"]) == Decimal("10")

        # Case C: Verification returns ERROR after 90s -> Fail-Closed (MUST NOT release reserved funds!)
        gw_c = _OrphanMockGateway()
        gw_c.order_hash = "0xhash_fail_closed"
        gw_c.lookup_result = ("ERROR", None)
        gw_c.remote_trades = None
        oms_c = OrderManagementSystem(clock=clock, ledger=ledger, gateway=gw_c)
        i_c = _make_limit_intent("k_fc", shares=Decimal("10"), price=Decimal("0.50"), token_id="yc", counter_token_id="nc")
        out_c = await oms_c.submit_intent(
            intent=i_c, risk=RiskDecision(True, "OK", i_c, Decimal("200"), Decimal("200")), allow_multi_same_side=False, wallet_cash_usdc=Decimal("500")
        )
        assert out_c.order_id is not None
        clock.set_ts(1200.0)
        await oms_c.reconcile_open_orders()
        row_c = await ledger.get_order(out_c.order_id)
        assert row_c is not None and row_c["state"] == "RECONCILING"
        assert Decimal(row_c["reserved_usdc"]) == Decimal("5.00")
    finally:
        await ledger.close()
