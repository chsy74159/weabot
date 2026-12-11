"""Integration tests for coordinator reprice top-up, live cash guard, GTD fallback, locks, and auth rate limit."""

from __future__ import annotations

import asyncio
from datetime import date, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import httpx
import pytest
from eth_account import Account
from pydantic import SecretStr

from weabot.adapters.polymarket_clob import ClobSubmitResult
from weabot.api.app import create_app
from weabot.config import EnvSettings, RuntimeConfigStore
from weabot.domain.clock import VirtualClock
from weabot.domain.fees import FeeSchedule
from weabot.domain.models import MarketOutcomeSpec, WeatherEventSpec
from weabot.domain.orders import OrderIntent
from weabot.domain.partition import MarketBucketInput, validate_event_partition
from weabot.domain.stations import SettlementRuleVerifier, resolve_station
from weabot.engine.coordinator import TradingCoordinator
from weabot.engine.oms import OrderManagementSystem
from weabot.engine.risk_gate import RiskDecision
from weabot.persistence.ledger import AsyncLedger
from weabot.persistence.strategy_store import StrategyStore
from weabot.strategies.models import StrategyConfig


def _make_event() -> WeatherEventSpec:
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
            tick_size=Decimal("0.01"),
            min_order_size=Decimal("5"),
            fee_schedule=FeeSchedule(),
        )
        for b in part.buckets
    )
    return WeatherEventSpec(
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


class _RepriceTestGateway:
    is_ready = True

    def __init__(self) -> None:
        self.remote_orders: dict[str, dict[str, Any]] = {}
        self.submitted_intents: list[OrderIntent] = []
        self.cancelled_ids: list[str] = []
        self._seq = 0
        self.fill_immediately = False

    def prepare_order(self, intent: OrderIntent, *, chain_expiration_ts: int):
        self._seq += 1
        return intent, f"0xrp_{self._seq}"

    async def submit_order(
        self, prepared: Any, order_hash: str, *, intent: OrderIntent, is_limit: bool
    ) -> ClobSubmitResult:
        self.submitted_intents.append(intent)
        clob_id = f"clob_rp_{self._seq}"
        if self.fill_immediately:
            return ClobSubmitResult(
                mapped_state="FILLED",
                clob_order_id=clob_id,
                order_hash=order_hash,
                filled_shares=intent.shares,
                avg_fill_price=intent.limit_price,
                error_msg="",
                raw_status="matched",
            )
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
        d = self.remote_orders.get(order_id_or_hash)
        return ("FOUND", d) if d is not None else ("NOT_FOUND", None)

    async def get_open_orders(self) -> list[dict[str, Any]] | None:
        return [o for o in self.remote_orders.values() if o.get("status") == "live"]

    async def get_trades(self) -> list[dict[str, Any]] | None:
        return []

    async def cancel_orders(self, clob_order_ids: list[str]) -> bool:
        self.cancelled_ids.extend(clob_order_ids)
        for cid in clob_order_ids:
            o = self.remote_orders.get(cid)
            if o is not None and o.get("status") in ("live", "delayed"):
                o["status"] = "canceled"
        return True

    async def cancel_all(self) -> bool:
        for o in self.remote_orders.values():
            if o.get("status") in ("live", "delayed"):
                o["status"] = "canceled"
        return True


async def _build_coordinator(tmp_path: Path, clock: VirtualClock) -> tuple[TradingCoordinator, _RepriceTestGateway]:
    pk = Account.create().key.to_0x_hex()
    env = EnvSettings(
        _env_file=None,
        HOST="127.0.0.1",
        POLYMARKET_PRIVATE_KEY=SecretStr(pk),
        WEABOT_DATA_DIR=tmp_path / "data",
        WEABOT_LOG_DIR=tmp_path / "logs",
    )
    runtime_store = RuntimeConfigStore(tmp_path / "data" / "runtime_config.json")
    strategy_store = StrategyStore(tmp_path / "data" / "strategies.db")
    ledger = AsyncLedger(db_path=tmp_path / "data" / "live.db")
    await strategy_store.init()
    await ledger.init()
    coord = TradingCoordinator(
        env=env,
        runtime_store=runtime_store,
        strategy_store=strategy_store,
        ledger=ledger,
        clock=clock,
    )
    gw = _RepriceTestGateway()
    coord.oms = OrderManagementSystem(clock=clock, ledger=ledger, gateway=gw)
    coord.bot_running = True
    return coord, gw


@pytest.mark.asyncio
async def test_reprice_rereads_partial_fill_and_tops_up_remaining_only(tmp_path: Path) -> None:
    t0 = datetime(2026, 7, 10, 18, 0, tzinfo=ZoneInfo("Europe/London")).timestamp()
    clock = VirtualClock(t0)
    coord, gw = await _build_coordinator(tmp_path, clock)
    try:
        ev = _make_event()
        coord._events = [ev]
        coord._events_by_id = {ev.event_id: ev}
        coord._live_wallet_cash_usdc = Decimal("100")

        strat = StrategyConfig(
            id="s_maker",
            name="MakerReprice",
            strategy_type="tail_limit_maker",
            market_category="highest",
            reprice_policy="cancel_and_reprice",
            min_price=Decimal("0.85"),
            min_spread=Decimal("0.01"),
            max_spread=Decimal("0.20"),
            limit_timeout_seconds=30,
            order_amount_usdc=Decimal("10"),
            strict_maker=True,
            weather_risk_enabled=False,
        )
        coord.book_hub.get_or_create("y20").apply_snapshot(
            [(Decimal("0.88"), Decimal("50")), (Decimal("0.86"), Decimal("50"))],
            [(Decimal("0.92"), Decimal("50"))],
            ts=t0,
        )

        # Place initial 20-share BUY LIMIT_GTD @ 0.89
        init_intent = OrderIntent(
            idempotency_key="init_reprice_1",
            strategy_id=strat.id,
            strategy_type="tail_limit_maker",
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
            side="BUY",
            order_kind="LIMIT_GTD",
            limit_price=Decimal("0.89"),
            amount_usdc=Decimal("17.80"),
            shares=Decimal("20"),
            tick_size=Decimal("0.01"),
            min_order_size=Decimal("5"),
            neg_risk=True,
            post_only=True,
            local_timeout_seconds=30,
            created_ts=t0,
        )
        out = await coord._submit_intent_and_sync_cash(
            intent=init_intent,
            risk=RiskDecision(True, "OK", init_intent, Decimal("100"), Decimal("50")),
            allow_multi_same_side=False,
        )
        assert out.accepted and out.order_id is not None

        # Simulate last-second partial fill of 8 shares right before deadline (remaining = 12 shares)
        gw.remote_orders["clob_rp_1"]["size_matched"] = "8"
        gw.remote_orders["clob_rp_1"]["price"] = "0.89"

        # Advance past local_deadline_ts and run _manage_open_limit_orders
        clock.set_ts(t0 + 35.0)
        await coord._manage_open_limit_orders(
            strategies_by_id={strat.id: strat},
            settings=coord.runtime_store.settings,
            now_ts=clock.now_ts(),
        )

        # Must submit reprice order for ONLY remaining 12 shares (NOT 20!) and NOT be blocked by OPEN partial position
        assert len(gw.submitted_intents) == 2
        reprice = gw.submitted_intents[1]
        assert reprice.shares == Decimal("12.00")
        assert reprice.metadata.get("reprice_parent_order_id") == out.order_id

        # Now simulate the reprice order getting FULLY filled (12/12) right before its deadline -> MUST NOT reprice again!
        gw.remote_orders["clob_rp_2"]["status"] = "matched"
        gw.remote_orders["clob_rp_2"]["size_matched"] = "12"
        clock.set_ts(t0 + 70.0)
        await coord._manage_open_limit_orders(
            strategies_by_id={strat.id: strat},
            settings=coord.runtime_store.settings,
            now_ts=clock.now_ts(),
        )
        assert len(gw.submitted_intents) == 2
        positions = await coord.ledger.list_open_positions()
        assert len(positions) == 1
        assert positions[0].shares == Decimal("20")
    finally:
        await coord.http_factory.close_all()
        await coord.ledger.close()
        await coord.strategy_store.close()


@pytest.mark.asyncio
async def test_live_cash_guard_deducts_filled_buy_and_handles_rpc_lag(tmp_path: Path) -> None:
    t0 = 2_000_000.0
    clock = VirtualClock(t0)
    coord, gw = await _build_coordinator(tmp_path, clock)
    gw.fill_immediately = True
    try:
        ev = _make_event()
        # Simulate RPC reporting $10.00
        async def _fake_balances():
            return {"query_success": True, "usdc_total": Decimal("10.00"), "pol": Decimal("1")}

        async def _fake_pos_val():
            return {"query_success": True, "position_value_usdc": Decimal("0")}

        coord.clob.get_onchain_balances = _fake_balances  # type: ignore[method-assign]
        coord.clob.get_remote_position_value = _fake_pos_val  # type: ignore[method-assign]
        await coord.refresh_account_balances()
        assert coord._live_wallet_cash_usdc == Decimal("10.00")

        # 1st BUY fills immediately for $6.00 (12 @ 0.50)
        i1 = OrderIntent(
            idempotency_key="cash_1",
            strategy_id="s1",
            strategy_type="tail_market_taker",
            city="London",
            station_local_date="2026-07-10",
            event_id=ev.event_id,
            condition_id="c_m1",
            market_id="m1",
            market_question="20C",
            bucket_label="20C",
            token_id="y20",
            counter_token_id="n20",
            outcome="YES",
            side="BUY",
            order_kind="MARKET_IOC",
            limit_price=Decimal("0.50"),
            amount_usdc=Decimal("6.00"),
            shares=Decimal("12"),
            tick_size=Decimal("0.01"),
            min_order_size=Decimal("5"),
            neg_risk=True,
            post_only=False,
            created_ts=t0,
        )
        out1 = await coord._submit_intent_and_sync_cash(
            intent=i1,
            risk=RiskDecision(True, "OK", i1, Decimal("100"), Decimal("50")),
            allow_multi_same_side=False,
        )
        assert out1.state == "FILLED"
        assert coord._live_wallet_cash_usdc == Decimal("4.00")

        # 2nd BUY in same cycle for $6.00 on another token MUST be rejected by insufficient unreserved live USDC!
        i2 = OrderIntent(
            idempotency_key="cash_2",
            strategy_id="s1",
            strategy_type="tail_market_taker",
            city="London",
            station_local_date="2026-07-10",
            event_id=ev.event_id,
            condition_id="c_m2",
            market_id="m2",
            market_question="21C",
            bucket_label="21C",
            token_id="y21",
            counter_token_id="n21",
            outcome="YES",
            side="BUY",
            order_kind="MARKET_IOC",
            limit_price=Decimal("0.50"),
            amount_usdc=Decimal("6.00"),
            shares=Decimal("12"),
            tick_size=Decimal("0.01"),
            min_order_size=Decimal("5"),
            neg_risk=True,
            post_only=False,
            created_ts=t0,
        )
        out2 = await coord._submit_intent_and_sync_cash(
            intent=i2,
            risk=RiskDecision(True, "OK", i2, Decimal("100"), Decimal("50")),
            allow_multi_same_side=False,
        )
        assert not out2.accepted
        assert "Insufficient unreserved live USDC" in out2.message

        # RPC refresh 3s later still lags at $10.00 -> local guard keeps $4.00!
        clock.set_ts(t0 + 3.0)
        await coord.refresh_account_balances()
        assert coord._live_wallet_cash_usdc == Decimal("4.00")

        # RPC confirms drop to $4.00 at t0 + 5s -> debits reconciled, remains $4.00 (not double-deducted!)
        async def _confirmed_balances():
            return {"query_success": True, "usdc_total": Decimal("4.00"), "pol": Decimal("1")}

        coord.clob.get_onchain_balances = _confirmed_balances  # type: ignore[method-assign]
        clock.set_ts(t0 + 5.0)
        await coord.refresh_account_balances()
        assert coord._live_wallet_cash_usdc == Decimal("4.00")
    finally:
        await coord.http_factory.close_all()
        await coord.ledger.close()
        await coord.strategy_store.close()


@pytest.mark.asyncio
async def test_gtd_fallback_timeout_cancels_deleted_strategy_order_and_cycle_lock_serializes(tmp_path: Path) -> None:
    t0 = 2_000_000.0
    clock = VirtualClock(t0)
    coord, gw = await _build_coordinator(tmp_path, clock)
    try:
        coord._live_wallet_cash_usdc = Decimal("100")
        ev = _make_event()
        i = OrderIntent(
            idempotency_key="gtd_orphan_strat",
            strategy_id="deleted_strat_id",
            strategy_type="tail_limit_maker",
            city="London",
            station_local_date="2026-07-10",
            event_id=ev.event_id,
            condition_id="c_m1",
            market_id="m1",
            market_question="20C",
            bucket_label="20C",
            token_id="y20",
            counter_token_id="n20",
            outcome="YES",
            side="BUY",
            order_kind="LIMIT_GTD",
            limit_price=Decimal("0.88"),
            amount_usdc=Decimal("8.80"),
            shares=Decimal("10"),
            tick_size=Decimal("0.01"),
            min_order_size=Decimal("5"),
            neg_risk=True,
            post_only=True,
            local_timeout_seconds=30,
            created_ts=t0,
        )
        out = await coord._submit_intent_and_sync_cash(
            intent=i,
            risk=RiskDecision(True, "OK", i, Decimal("100"), Decimal("50")),
            allow_multi_same_side=False,
        )
        assert out.accepted and out.order_id is not None

        # Strategy no longer exists in strategies_by_id -> past deadline MUST still cancel!
        clock.set_ts(t0 + 35.0)
        await coord._manage_open_limit_orders(
            strategies_by_id={},
            settings=coord.runtime_store.settings,
            now_ts=clock.now_ts(),
        )
        row = await coord.ledger.get_order(out.order_id)
        assert row is not None and row["state"] == "CANCELLED"

        # Verify run_strategy_cycle concurrency lock serializes overlapping calls
        active_calls = 0
        max_concurrent = 0

        async def _slow_cycle() -> list:
            nonlocal active_calls, max_concurrent
            active_calls += 1
            max_concurrent = max(max_concurrent, active_calls)
            await asyncio.sleep(0.05)
            active_calls -= 1
            return []

        coord._run_strategy_cycle_locked = _slow_cycle  # type: ignore[method-assign]
        await asyncio.gather(coord.run_strategy_cycle(), coord.run_strategy_cycle())
        assert max_concurrent == 1
    finally:
        await coord.http_factory.close_all()
        await coord.ledger.close()
        await coord.strategy_store.close()


@pytest.mark.asyncio
async def test_api_auth_verify_rate_limit_and_cancel_all_502(tmp_path: Path) -> None:
    pk = Account.create().key.to_0x_hex()
    env = EnvSettings(
        _env_file=None,
        HOST="127.0.0.1",
        API_AUTH_TOKEN=SecretStr("secret_tok"),
        POLYMARKET_PRIVATE_KEY=SecretStr(pk),
        WEABOT_DATA_DIR=tmp_path / "data",
        WEABOT_LOG_DIR=tmp_path / "logs",
    )
    app = create_app(env=env, start_coordinator=False)
    async with app.router.lifespan_context(app):
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
            # 15 wrong attempts -> 401; 16th attempt -> 429 rate limited!
            for _ in range(15):
                r = await client.post(
                    "/api/auth/verify",
                    json={"token": "bad"},
                    headers={"X-Real-IP": "203.0.113.10"},
                )
                assert r.status_code == 401
            r_limited = await client.post(
                "/api/auth/verify",
                json={"token": "secret_tok"},
                headers={"X-Real-IP": "203.0.113.10"},
            )
            assert r_limited.status_code == 429
            assert "Retry-After" in r_limited.headers

            # Distinct client IP via trusted loopback X-Real-IP is unaffected
            r_other_ip = await client.post(
                "/api/auth/verify",
                json={"token": "secret_tok"},
                headers={"X-Real-IP": "203.0.113.11"},
            )
            assert r_other_ip.status_code == 200

            # Remote cancel_all failure surfaces HTTP 502 instead of misleading 200 ok
            async def _fail_cancel_all() -> bool:
                return False

            app.state.coordinator.clob.cancel_all = _fail_cancel_all  # type: ignore[method-assign]
            r_cancel = await client.post(
                "/api/orders/cancel-all",
                headers={"Authorization": "Bearer secret_tok"},
            )
            assert r_cancel.status_code == 502
