"""Regression tests for NEX WS/REST sync, paired pair refresh, V2 pUSD reader race, legacy protocol_version, maintenance cancel throttle, and hex address guard."""

from __future__ import annotations

import asyncio
import json
from datetime import date, datetime, timezone
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest

import weabot.adapters.polymarket_ws as ws_mod
from weabot.adapters.polymarket_clob import (
    ClobSubmitResult,
    OrderSigner,
    PolymarketClobAdapter,
)
from weabot.adapters.polymarket_ws import PolymarketWsAdapter
from weabot.config import EnvSettings, RuntimeConfigStore, RuntimeSettings
from weabot.domain.clock import VirtualClock
from weabot.domain.fees import FeeSchedule
from weabot.domain.models import MarketOutcomeSpec, WeatherEventSpec
from weabot.domain.orders import OrderIntent
from weabot.domain.partition import MarketBucketInput, validate_event_partition
from weabot.domain.stations import SettlementRuleVerifier, resolve_station
from weabot.engine.coordinator import TradingCoordinator
from weabot.engine.oms import ExecutionOutcome, OrderManagementSystem
from weabot.engine.risk_gate import RiskDecision
from weabot.persistence.ledger import AsyncLedger
from weabot.persistence.strategy_store import StrategyStore
from weabot.strategies.models import StrategyConfig


def _make_event_and_market(
    *,
    event_id: str = "ev_rev_1",
    market_id: str = "m_rev_1",
    yes_tok: str = "600010",
    no_tok: str = "600011",
    protocol_version: str = "v2",
) -> tuple[WeatherEventSpec, MarketOutcomeSpec]:
    st = resolve_station("London")
    assert st is not None
    ver = SettlementRuleVerifier.verify("London", st.resolution_url)
    part = validate_event_partition(
        [
            MarketBucketInput(market_id, "10°C or below", "10°C or below", yes_tok, no_tok),
            MarketBucketInput(
                f"{market_id}_b", "11°C or higher", "11°C or higher", "600012", "600013"
            ),
        ],
        default_unit="C",
    )
    mkts = tuple(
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
            protocol_version=protocol_version,
        )
        for b in part.buckets
    )
    ev = WeatherEventSpec(
        event_id=event_id,
        slug=event_id,
        title="Highest temperature in London on 2026-12-22?",
        category="highest",
        city_hint="London",
        target_date=date(2026, 12, 22),
        resolution_source=st.resolution_url,
        description="",
        neg_risk=True,
        verification=ver,
        partition=part,
        markets=mkts,
        protocol_version=protocol_version,
    )
    return ev, mkts[0]


async def _make_coordinator(
    tmp_path: Path,
    *,
    clock: VirtualClock | None = None,
    runtime_settings: RuntimeSettings | None = None,
    with_signer: bool = True,
) -> TradingCoordinator:
    env_kwargs: dict[str, Any] = {
        "_env_file": None,
        "WEABOT_DATA_DIR": tmp_path / "data",
        "WEABOT_LOG_DIR": tmp_path / "logs",
    }
    if with_signer:
        env_kwargs["POLYMARKET_PRIVATE_KEY"] = "0x" + "11" * 32
        env_kwargs["POLYMARKET_FUNDER_ADDRESS"] = "0xD7cB207CAE6C92993C9A5bC1F5c652EAaf9b3DE0"
    env = EnvSettings(**env_kwargs)
    rt = RuntimeConfigStore(tmp_path / "data" / "runtime_config.json", initial=runtime_settings)
    ss = StrategyStore(tmp_path / "data" / "strategies.db")
    ledger = AsyncLedger(db_path=tmp_path / "data" / "live.db")
    await ss.init()
    await ledger.init()
    return TradingCoordinator(
        env=env,
        runtime_store=rt,
        strategy_store=ss,
        ledger=ledger,
        clock=clock or VirtualClock(1_700_000_000.0),
    )


class _FakeGateway:
    def __init__(self, *, fill_price: Decimal = Decimal("0.90")) -> None:
        self._fill_price = fill_price
        self.submit_calls = 0

    @property
    def is_ready(self) -> bool:
        return True

    def prepare_order(self, intent: OrderIntent, *, chain_expiration_ts: int) -> tuple[Any, str]:
        return {"prepared": True}, f"0xhash_{intent.idempotency_key}"

    async def submit_order(
        self,
        prepared: Any,
        order_hash: str,
        *,
        intent: OrderIntent,
        is_limit: bool,
    ) -> ClobSubmitResult:
        self.submit_calls += 1
        return ClobSubmitResult(
            mapped_state="FILLED",
            clob_order_id=f"clob_{intent.idempotency_key}",
            order_hash=order_hash,
            filled_shares=intent.shares,
            avg_fill_price=self._fill_price,
            error_msg="",
            raw_status="matched",
        )

    async def get_order(self, clob_order_id: str) -> dict[str, Any] | None:
        return None

    async def get_open_orders(self) -> list[dict[str, Any]] | None:
        return []

    async def cancel_orders(self, clob_order_ids: list[str]) -> bool:
        return True

    async def cancel_all(self) -> bool:
        return True


def _make_intent(
    *,
    key: str,
    token_id: str = "600010",
    counter_token_id: str = "600011",
    side: str = "BUY",
    order_kind: str = "MARKET_IOC",
    limit_price: Decimal = Decimal("0.90"),
    amount_usdc: Decimal = Decimal("5.00"),
    shares: Decimal = Decimal("5.55"),
    strategy_id: str = "s1",
    strategy_type: str = "tail_market_taker",
    event_id: str = "ev_rev_1",
    market_id: str = "m_rev_1",
    created_ts: float = 1_700_000_000.0,
    metadata: dict[str, str] | None = None,
    post_only: bool = False,
    local_timeout_seconds: int = 0,
) -> OrderIntent:
    return OrderIntent(
        idempotency_key=key,
        strategy_id=strategy_id,
        strategy_type=strategy_type,
        city="London",
        station_local_date="2026-12-22",
        event_id=event_id,
        condition_id=f"c_{market_id}",
        market_id=market_id,
        market_question="q",
        bucket_label="10°C or below",
        token_id=token_id,
        counter_token_id=counter_token_id,
        outcome="YES",
        side=side,  # type: ignore[arg-type]
        order_kind=order_kind,  # type: ignore[arg-type]
        limit_price=limit_price,
        amount_usdc=amount_usdc,
        shares=shares,
        tick_size=Decimal("0.01"),
        min_order_size=Decimal("5"),
        neg_risk=True,
        post_only=post_only,
        local_timeout_seconds=local_timeout_seconds,
        created_ts=created_ts,
        metadata={} if metadata is None else dict(metadata),
    )


@pytest.mark.asyncio
async def test_finding1_half_dirty_pair_refresh_heals_close_buy_and_reflow(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    clock = VirtualClock(1_700_000_000.0)
    settings = RuntimeSettings(reflow_enabled=True, reflow_target_price=Decimal("0.99"))
    coord = await _make_coordinator(tmp_path, clock=clock, runtime_settings=settings)
    try:
        ev, mkt = _make_event_and_market(yes_tok="600010", no_tok="600011")
        coord._events = [ev]
        coord._events_by_id = {ev.event_id: ev}
        coord.bot_running = True
        coord._live_wallet_cash_usdc = Decimal("100.00")
        coord._live_wallet_pusd_usdc = Decimal("100.00")
        coord._pusd_balance_tracked = True
        coord.book_hub.register_pair(mkt.yes_token_id, mkt.no_token_id)

        # Open a YES position for manual_close_position and run_reflow(force=True)
        buy_intent = _make_intent(
            key="seed_pos_1",
            token_id=mkt.yes_token_id,
            counter_token_id=mkt.no_token_id,
            limit_price=Decimal("0.90"),
            amount_usdc=Decimal("5.40"),
            shares=Decimal("6.00"),
            metadata={"protocol_version": "v2", "exchange_version": "3"},
        )
        r = await coord.ledger.reserve_and_create_intent(
            intent=buy_intent,
            order_hash="0xseed1",
            chain_expiration_ts=0,
            local_deadline_ts=0.0,
            city_daily_cap=Decimal("100"),
            target_cap=Decimal("100"),
            allow_multi_strategy_same_side=True,
            wallet_cash_usdc=Decimal("100"),
            now_ts=clock.now_ts(),
        )
        assert r.accepted and r.order_id is not None
        await coord.ledger.apply_fill(
            order_id=r.order_id,
            cumulative_filled_shares=Decimal("6.00"),
            fill_price=Decimal("0.90"),
            is_final=True,
            now_ts=clock.now_ts(),
        )
        positions = await coord.ledger.list_open_positions()
        assert len(positions) == 1
        pos = positions[0]

        rest_calls: list[str] = []

        async def _fake_get_book(
            tok: str,
        ) -> tuple[list[tuple[Decimal, Decimal]], list[tuple[Decimal, Decimal]]]:
            rest_calls.append(tok)
            if tok == mkt.yes_token_id:
                return ([(Decimal("0.99"), Decimal("20"))], [(Decimal("0.995"), Decimal("20"))])
            return ([(Decimal("0.005"), Decimal("20"))], [(Decimal("0.01"), Decimal("20"))])

        monkeypatch.setattr(coord.clob, "get_orderbook", _fake_get_book)

        submit_calls: list[OrderIntent] = []

        async def _fake_submit_intent(**kwargs: Any) -> ExecutionOutcome:
            risk = kwargs["risk"]
            intent = risk.adjusted_intent or kwargs["intent"]
            submit_calls.append(intent)
            return ExecutionOutcome(True, "ord_fake", "FILLED", "filled")

        monkeypatch.setattr(coord.oms, "submit_intent", _fake_submit_intent)

        def _make_half_dirty() -> None:
            coord.book_hub.get_or_create(mkt.yes_token_id).apply_snapshot(
                [(Decimal("0.99"), Decimal("10"))],
                [(Decimal("0.995"), Decimal("10"))],
                clock.now_ts(),
                epoch="ep-1",
                seq=5,
                server_ts_ms=1000,
            )
            n_bk = coord.book_hub.get_or_create(mkt.no_token_id)
            n_bk.apply_snapshot(
                [(Decimal("0.005"), Decimal("10"))],
                [(Decimal("0.01"), Decimal("10"))],
                clock.now_ts(),
                epoch="ep-1",
                seq=5,
                server_ts_ms=1000,
            )
            n_bk.invalidate(needs_resync=True)
            assert coord.book_hub.top_of_book(mkt.yes_token_id) is None

        # 1. manual_close_position heals both sides
        rest_calls.clear()
        _make_half_dirty()
        out_close = await coord.manual_close_position(pos.position_id)
        assert out_close.accepted is True
        assert set(rest_calls) == {mkt.yes_token_id, mkt.no_token_id}
        assert coord.book_hub.top_of_book(mkt.yes_token_id) is not None

        # 2. manual_buy_bucket heals both sides
        rest_calls.clear()
        _make_half_dirty()
        out_buy = await coord.manual_buy_bucket(
            event_id=ev.event_id,
            market_id=mkt.market_id,
            outcome="YES",
            amount_usdc=Decimal("5.00"),
        )
        assert out_buy.accepted is True
        assert set(rest_calls) == {mkt.yes_token_id, mkt.no_token_id}
        assert coord.book_hub.top_of_book(mkt.yes_token_id) is not None

        # 3. run_reflow(force=True) heals both sides and emits sell intent
        rest_calls.clear()
        _make_half_dirty()
        reflow_outcomes, _ = await coord.run_reflow(force=True)
        assert len(reflow_outcomes) == 1
        assert reflow_outcomes[0].accepted is True
        assert set(rest_calls) == {mkt.yes_token_id, mkt.no_token_id}
        assert coord.book_hub.top_of_book(mkt.yes_token_id) is not None

        # 4. Healthy counter token is not redundantly refetched
        rest_calls.clear()
        await coord._force_refresh_single_book(mkt.yes_token_id)
        assert rest_calls == [mkt.yes_token_id]
    finally:
        await coord.shutdown()


@pytest.mark.asyncio
async def test_finding2_reconnect_stale_epoch_rest_vs_inflight_ws_and_deferred_resyncs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Part A: Pre-disconnect epoch does NOT block REST hydrate; true in-flight WS snapshot STILL wins
    clock = VirtualClock(102.0)
    coord = await _make_coordinator(tmp_path, clock=clock, with_signer=False)
    try:
        old_book = coord.book_hub.get_or_create("tok_rec")
        old_book.apply_snapshot(
            [(Decimal("0.60"), Decimal("10"))],
            [(Decimal("0.65"), Decimal("10"))],
            ts=90.0,
            epoch="ep-old",
            seq=10,
            server_ts_ms=1000,
        )
        ws_book = coord.book_hub.get_or_create("tok_ws")
        ws_book.apply_snapshot(
            [(Decimal("0.55"), Decimal("10"))],
            [(Decimal("0.58"), Decimal("10"))],
            ts=90.0,
            epoch="ep-old",
            seq=10,
            server_ts_ms=1000,
        )

        async def _fake_get_book(
            tok: str,
        ) -> tuple[list[tuple[Decimal, Decimal]], list[tuple[Decimal, Decimal]]]:
            if tok == "tok_rec":
                return ([(Decimal("0.77"), Decimal("25"))], [(Decimal("0.88"), Decimal("25"))])
            # Simulate a live WS snapshot arriving while REST request is in flight
            clock.advance(1.0)
            coord.book_hub.get_or_create(tok).apply_snapshot(
                [(Decimal("0.91"), Decimal("30"))],
                [(Decimal("0.93"), Decimal("30"))],
                ts=clock.now_ts(),
                epoch="ep-new",
                seq=1,
                server_ts_ms=5000,
            )
            return ([(Decimal("0.40"), Decimal("5"))], [(Decimal("0.99"), Decimal("5"))])

        monkeypatch.setattr(coord.clob, "get_orderbook", _fake_get_book)
        coord._on_ws_reconnect()
        await coord._hydrate_missing_orderbooks(["tok_rec", "tok_ws"])

        assert old_book.bids == {Decimal("0.77"): Decimal("25")}
        assert old_book.asks == {Decimal("0.88"): Decimal("25")}

        assert ws_book.epoch == "ep-new"
        assert ws_book.seq == 1
        assert Decimal("0.91") in ws_book.bids
        assert Decimal("0.40") not in ws_book.bids

        # Part B: Rapid double GAP immediately invokes on_book_resync (clearing fast history)
        # and executes deferred resubscribe after cooldown expires.
        sent_raw: list[str] = []
        resyncs: list[tuple[str, str]] = []
        connected = asyncio.Event()

        class _FakeWs:
            def __init__(self) -> None:
                self._closed = asyncio.Event()

            async def send(self, raw: str) -> None:
                sent_raw.append(raw)

            async def close(self) -> None:
                self._closed.set()

            def __aiter__(self) -> _FakeWs:
                return self

            async def __anext__(self) -> str:
                await self._closed.wait()
                raise StopAsyncIteration

        class _FakeCtx:
            async def __aenter__(self) -> _FakeWs:
                connected.set()
                return _FakeWs()

            async def __aexit__(self, *args: Any) -> bool:
                return False

        monkeypatch.setattr(ws_mod.websockets, "connect", lambda *a, **kw: _FakeCtx())

        def _count_resub(tok: str) -> int:
            return sum(
                1
                for raw in sent_raw
                if raw != "PING"
                and (msg := json.loads(raw)).get("operation") == "subscribe"
                and msg.get("assets_ids") == [tok]
            )

        def _on_resync(tok: str, reason: str) -> None:
            resyncs.append((tok, reason))
            coord.fast_engine.clear_token_history(tok)

        ws = PolymarketWsAdapter(
            coord.book_hub,
            clock,
            on_book_resync=_on_resync,
            resync_cooldown_seconds=0.25,
            no_snapshot_grace_seconds=1.2,
        )
        await ws.set_subscriptions(["tok_gap", "tok_early"])
        await ws.start()
        await asyncio.wait_for(connected.wait(), timeout=2.0)
        await asyncio.sleep(0.05)

        # Initial snapshot and first GAP
        ws._handle_message(
            json.dumps(
                {
                    "event_type": "book",
                    "asset_id": "tok_gap",
                    "epoch": "ep-g1",
                    "seq": 10,
                    "timestamp": "1797924026000",
                    "bids": [{"price": "0.90", "size": "10"}],
                    "asks": [{"price": "0.95", "size": "10"}],
                }
            )
        )
        ws._handle_message(
            json.dumps(
                {
                    "event_type": "price_change",
                    "timestamp": "1797924027000",
                    "price_changes": [
                        {
                            "asset_id": "tok_gap",
                            "price": "0.91",
                            "size": "10",
                            "side": "BUY",
                            "epoch": "ep-g1",
                            "seq": 13,
                        }
                    ],
                }
            )
        )
        await asyncio.sleep(0.05)
        assert resyncs == [("tok_gap", "GAP")]
        assert _count_resub("tok_gap") == 1

        # Re-seed snapshot + fast history, then trigger second GAP within cooldown
        ws._handle_message(
            json.dumps(
                {
                    "event_type": "book",
                    "asset_id": "tok_gap",
                    "epoch": "ep-g1",
                    "seq": 20,
                    "timestamp": "1797924028000",
                    "bids": [{"price": "0.92", "size": "10"}],
                    "asks": [{"price": "0.96", "size": "10"}],
                }
            )
        )
        coord.fast_engine._detector.record("tok_gap", price=Decimal("0.96"), now_ts=clock.now_ts())
        assert (
            coord.fast_engine._detector.get_window_max("tok_gap", clock.now_ts() + 1.0, 10.0)
            == Decimal("0.96")
        )

        clock.advance(0.05)
        ws._handle_message(
            json.dumps(
                {
                    "event_type": "price_change",
                    "timestamp": "1797924029000",
                    "price_changes": [
                        {
                            "asset_id": "tok_gap",
                            "price": "0.93",
                            "size": "10",
                            "side": "BUY",
                            "epoch": "ep-g1",
                            "seq": 25,
                        }
                    ],
                }
            )
        )
        # Immediate callback clears sliding history; resubscribe deferred until cooldown ends
        assert resyncs == [("tok_gap", "GAP"), ("tok_gap", "GAP")]
        assert (
            coord.fast_engine._detector.get_window_max("tok_gap", clock.now_ts() + 1.0, 10.0)
            is None
        )
        assert _count_resub("tok_gap") == 1

        # Part C: Early NO_SNAPSHOT within grace window stays silent at +1s and fires after grace
        ws._subscribed_at_ts["tok_early"] = clock.now_ts()
        clock.advance(1.0)
        ws._handle_message(
            json.dumps(
                {
                    "event_type": "price_change",
                    "timestamp": "1797924030000",
                    "price_changes": [
                        {
                            "asset_id": "tok_early",
                            "price": "0.85",
                            "size": "10",
                            "side": "BUY",
                            "epoch": "ep-e1",
                            "seq": 5,
                        }
                    ],
                }
            )
        )
        await asyncio.sleep(0.05)
        assert ("tok_early", "NO_SNAPSHOT") not in resyncs
        assert _count_resub("tok_early") == 0

        # Wait past both deferred cooldown (0.20s) and remaining grace (0.20s)
        await asyncio.sleep(0.35)
        assert _count_resub("tok_gap") == 2
        assert ("tok_early", "NO_SNAPSHOT") in resyncs
        assert _count_resub("tok_early") == 1

        await ws.stop()
    finally:
        await coord.shutdown()


@pytest.mark.asyncio
async def test_finding3_cold_start_pusd_reader_race_and_oms_constructor_reader(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    clock = VirtualClock(1_700_000_000.0)

    # 1. OMS constructed with wallet_pusd_reader only (not passed to submit_intent)
    ledger = AsyncLedger(db_path=tmp_path / "oms_only" / "live.db")
    await ledger.init()
    gateway = _FakeGateway()
    oms = OrderManagementSystem(
        clock=clock,
        ledger=ledger,
        gateway=gateway,
        wallet_cash_reader=lambda: Decimal("100.00"),
        wallet_pusd_reader=lambda: Decimal("1.00"),
    )
    v2_buy = _make_intent(
        key="v2_ctor_reader",
        metadata={"protocol_version": "v2", "exchange_version": "3"},
    )
    risk_ok = RiskDecision(True, "APPROVED", v2_buy, Decimal("50"), Decimal("50"))
    out_ctor = await oms.submit_intent(
        intent=v2_buy,
        risk=risk_ok,
        allow_multi_same_side=False,
    )
    assert out_ctor.accepted is False
    assert out_ctor.state == "REJECTED_RISK"
    assert "pUSD" in out_ctor.message
    assert gateway.submit_calls == 0
    await ledger.close()

    # 2. Cold-start concurrent refresh_account_balances(USDC.e=100, pUSD=0) after submit starts with None
    coord = await _make_coordinator(tmp_path / "coord_race", clock=clock)
    try:
        ev, _ = _make_event_and_market()
        coord._events = [ev]
        coord._events_by_id = {ev.event_id: ev}
        coord._live_wallet_cash_usdc = None
        coord._live_wallet_pusd_usdc = None
        coord._pusd_balance_tracked = False
        fake_gw = _FakeGateway()
        coord.oms._gateway = fake_gw

        async def _fake_bal() -> dict[str, Any]:
            return {
                "query_success": True,
                "pusd": Decimal("0"),
                "usdc_e": Decimal("100.00"),
                "usdc_native": Decimal("0"),
                "usdc_collateral": Decimal("100.00"),
                "usdc_total": Decimal("100.00"),
                "pol": Decimal("0.5"),
            }

        async def _fake_pos_val() -> dict[str, Any]:
            return {"query_success": True, "position_value_usdc": Decimal("0")}

        async def _fake_allow() -> dict[str, Any]:
            return {"query_success": True, "healthy": True, "issues": []}

        monkeypatch.setattr(coord.clob, "get_onchain_balances", _fake_bal)
        monkeypatch.setattr(coord.clob, "get_remote_position_value", _fake_pos_val)
        monkeypatch.setattr(coord.clob, "get_v2_allowance_health", _fake_allow)

        orig_submit = coord.oms.submit_intent

        async def _racing_submit(**kwargs: Any) -> ExecutionOutcome:
            await coord.refresh_account_balances()
            return await orig_submit(**kwargs)

        monkeypatch.setattr(coord.oms, "submit_intent", _racing_submit)

        race_intent = _make_intent(
            key="v2_cold_race",
            metadata={"protocol_version": "v2", "exchange_version": "3"},
        )
        race_risk = RiskDecision(True, "APPROVED", race_intent, Decimal("50"), Decimal("50"))
        out_race = await coord._submit_intent_and_sync_cash(
            intent=race_intent,
            risk=race_risk,
            allow_multi_same_side=False,
            event=ev,
        )
        assert coord._pusd_balance_tracked is True
        assert coord._live_wallet_cash_usdc == Decimal("100.00")
        assert coord._live_wallet_pusd_usdc == Decimal("0")
        assert out_race.accepted is False
        assert out_race.state == "REJECTED_RISK"
        assert "pUSD" in out_race.message
        assert fake_gw.submit_calls == 0
    finally:
        await coord.shutdown()


@pytest.mark.asyncio
async def test_finding4_legacy_empty_protocol_version_alignment(tmp_path: Path) -> None:
    clock = VirtualClock(1_700_000_000.0)
    coord = await _make_coordinator(tmp_path, clock=clock)
    try:
        fake_gw = _FakeGateway(fill_price=Decimal("0.90"))
        coord.oms._gateway = fake_gw

        # 1. Legacy un-backfilled V2 open BUY order (protocol_version="", sequential token IDs)
        legacy_v2_open = _make_intent(
            key="legacy_v2_open",
            token_id="500010",
            counter_token_id="500011",
            order_kind="LIMIT_GTC",
            amount_usdc=Decimal("8.00"),
            shares=Decimal("8.88"),
            metadata={},
        )
        res_v2 = await coord.ledger.reserve_and_create_intent(
            intent=legacy_v2_open,
            order_hash="0xlegv2",
            chain_expiration_ts=0,
            local_deadline_ts=0.0,
            city_daily_cap=Decimal("100"),
            target_cap=Decimal("100"),
            allow_multi_strategy_same_side=True,
            wallet_cash_usdc=Decimal("100"),
            now_ts=clock.now_ts(),
        )
        assert res_v2.accepted and res_v2.order_id is not None
        await coord.ledger.mark_order_submitted(
            order_id=res_v2.order_id,
            new_state="LIVE_OPEN",
            clob_order_id="clob_legv2",
            now_ts=clock.now_ts(),
        )
        row_v2 = await coord.ledger.get_order(res_v2.order_id)
        assert row_v2 is not None
        assert row_v2["protocol_version"] == ""

        # With $10 pUSD and $8 reserved by legacy empty-pv V2 order, only $2 remains
        coord._live_wallet_cash_usdc = Decimal("100.00")
        coord._live_wallet_pusd_usdc = Decimal("10.00")
        coord._pusd_balance_tracked = True

        new_v2 = _make_intent(
            key="new_v2_needs_5",
            token_id="500020",
            counter_token_id="500021",
            amount_usdc=Decimal("5.00"),
            shares=Decimal("5.55"),
            metadata={"protocol_version": "v2", "exchange_version": "3"},
        )
        res_blocked = await coord.ledger.reserve_and_create_intent(
            intent=new_v2,
            order_hash="0xnewv2",
            chain_expiration_ts=0,
            local_deadline_ts=0.0,
            city_daily_cap=Decimal("100"),
            target_cap=Decimal("100"),
            allow_multi_strategy_same_side=True,
            wallet_cash_usdc=Decimal("100.00"),
            wallet_pusd_usdc=Decimal("10.00"),
            now_ts=clock.now_ts(),
        )
        assert res_blocked.accepted is False
        assert "pUSD" in res_blocked.reason

        snap = await coord.get_dashboard_snapshot()
        assert snap["account"]["available_pusd_usdc"] == "2.00"

        # 2. Legacy un-backfilled V1 BUY order (protocol_version="", non-sequential token IDs)
        coord._live_wallet_cash_usdc = Decimal("100.00")
        coord._live_wallet_pusd_usdc = Decimal("20.00")
        coord._recent_filled_pusd_buy_debits.clear()

        legacy_v1_buy = _make_intent(
            key="legacy_v1_fill",
            token_id="123456",
            counter_token_id="789012",
            amount_usdc=Decimal("4.50"),
            shares=Decimal("5.00"),
            limit_price=Decimal("0.90"),
            metadata={},
        )
        risk_v1 = RiskDecision(True, "APPROVED", legacy_v1_buy, Decimal("100"), Decimal("100"))
        out_v1 = await coord.oms.submit_intent(
            intent=legacy_v1_buy,
            risk=risk_v1,
            allow_multi_same_side=True,
            wallet_cash_usdc=Decimal("100.00"),
        )
        assert out_v1.accepted is True
        assert out_v1.state == "FILLED"
        assert out_v1.order_id is not None
        row_v1 = await coord.ledger.get_order(out_v1.order_id)
        assert row_v1 is not None
        assert row_v1["protocol_version"] == ""
        assert coord._live_wallet_pusd_usdc == Decimal("20.00")
        assert coord._recent_filled_pusd_buy_debits == []
        assert coord._live_wallet_cash_usdc < Decimal("100.00")
    finally:
        await coord.shutdown()


@pytest.mark.asyncio
async def test_finding5_maintenance_cancel_cooldown_and_invalid_hex_address_guard(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    s_on = RuntimeSettings(
        nex_maintenance_guard_enabled=True,
        nex_maintenance_utc_hour=15,
        nex_maintenance_utc_minute=0,
        nex_maintenance_pre_cancel_minutes=5,
        nex_maintenance_duration_minutes=60,
    )
    ts_1456 = datetime(2026, 12, 22, 14, 56, tzinfo=timezone.utc).timestamp()
    clock = VirtualClock(ts_1456)
    coord = await _make_coordinator(tmp_path, clock=clock, runtime_settings=s_on)
    try:
        coord.bot_running = True
        maker_intent = _make_intent(
            key="maker_throttle_1",
            strategy_id="strat_maker",
            strategy_type="tail_limit_maker",
            order_kind="LIMIT_GTD",
            post_only=True,
            local_timeout_seconds=600,
            created_ts=ts_1456 - 60,
        )
        res = await coord.ledger.reserve_and_create_intent(
            intent=maker_intent,
            order_hash="0xmaint1",
            chain_expiration_ts=int(ts_1456 + 600),
            local_deadline_ts=ts_1456 + 500,
            city_daily_cap=Decimal("50"),
            target_cap=Decimal("50"),
            allow_multi_strategy_same_side=False,
            wallet_cash_usdc=Decimal("100"),
            now_ts=ts_1456 - 60,
        )
        assert res.accepted and res.order_id is not None
        await coord.ledger.mark_order_submitted(
            order_id=res.order_id,
            new_state="LIVE_OPEN",
            clob_order_id="clob_maint_1",
            now_ts=ts_1456 - 59,
        )

        cancel_calls: list[str] = []
        cancel_result = {"ok": False}

        async def _fake_cancel(*, order_id: str, reason: str = "", fee_schedule: Any = None) -> bool:
            cancel_calls.append(order_id)
            return cancel_result["ok"]

        monkeypatch.setattr(coord.oms, "cancel_order", _fake_cancel)
        strat = StrategyConfig(
            id="strat_maker", name="Maker", strategy_type="tail_limit_maker", enabled=True
        )
        coord._maint_cancel_retry_after["ghost_order_id"] = ts_1456 + 999.0

        # First failure records 20s retry cooldown and prunes stale ghost entry
        await coord._manage_open_limit_orders(
            strategies_by_id={"strat_maker": strat}, settings=s_on, now_ts=ts_1456
        )
        assert cancel_calls == [res.order_id]
        assert "ghost_order_id" not in coord._maint_cancel_retry_after
        assert coord._maint_cancel_retry_after[res.order_id] == ts_1456 + 20.0

        # Calls within 20s are throttled
        await coord._manage_open_limit_orders(
            strategies_by_id={"strat_maker": strat}, settings=s_on, now_ts=ts_1456 + 5.0
        )
        await coord._manage_open_limit_orders(
            strategies_by_id={"strat_maker": strat}, settings=s_on, now_ts=ts_1456 + 19.9
        )
        assert len(cancel_calls) == 1

        # At >= 20s, retry proceeds; once it succeeds, cooldown entry is cleared
        cancel_result["ok"] = True
        await coord._manage_open_limit_orders(
            strategies_by_id={"strat_maker": strat}, settings=s_on, now_ts=ts_1456 + 20.0
        )
        assert len(cancel_calls) == 2
        assert res.order_id not in coord._maint_cancel_retry_after
    finally:
        await coord.shutdown()

    # Invalid hex address guard returns query_success=False with zero RPC calls
    class _CountingRpcClient:
        def __init__(self) -> None:
            self.calls = 0

        async def post(self, url: str, json: Any = None, timeout: float = 6.0) -> Any:
            self.calls += 1
            raise AssertionError("RPC must not be called for invalid hex address")

    class _CountingHttpFactory:
        def __init__(self, client: _CountingRpcClient) -> None:
            self._client = client

        def get(self, route: str) -> _CountingRpcClient:
            return self._client

    rpc = _CountingRpcClient()
    env = EnvSettings(
        _env_file=None,
        POLYGON_RPC_URLS="https://rpc.local",
        POLYMARKET_FUNDER_ADDRESS="0xD7cB207CAE6C92993C9A5bC1F5c652EAaf9b3DE0",
    )
    adapter = PolymarketClobAdapter(_CountingHttpFactory(rpc), env, OrderSigner(env))  # type: ignore[arg-type]
    res_bad = await adapter.get_v2_allowance_health("0x" + "Z" * 40)
    assert res_bad["query_success"] is False
    assert res_bad["healthy"] is False
    assert rpc.calls == 0
