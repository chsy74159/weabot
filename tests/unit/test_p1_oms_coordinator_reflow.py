"""Regression tests for P1-9 through P1-15 (CLOB, Ledger, OMS, Reflow, Coordinator)."""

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

from weabot.adapters.http_factory import HttpClientFactory
from weabot.adapters.polymarket_clob import (
    ClobSubmitResult,
    OrderSigner,
    PolymarketClobAdapter,
    _compute_order_base_amounts,
)
from weabot.config import EnvSettings, RuntimeConfigStore, RuntimeSettings
from weabot.domain.clock import VirtualClock
from weabot.domain.fees import FeeSchedule
from weabot.domain.models import MarketOutcomeSpec, OpenPositionView, WeatherEventSpec
from weabot.domain.orderbook import OrderBookHub
from weabot.domain.orders import OrderIntent
from weabot.domain.partition import MarketBucketInput, validate_event_partition
from weabot.domain.stations import SettlementRuleVerifier, resolve_station
from weabot.engine.coordinator import TradingCoordinator
from weabot.engine.oms import LiveClobGateway, OrderManagementSystem
from weabot.engine.reflow import ReflowEngine
from weabot.engine.risk_gate import RiskDecision
from weabot.logging_utils import get_log_ring_buffer
from weabot.persistence.ledger import AsyncLedger
from weabot.persistence.strategy_store import StrategyStore


def _make_intent(
    *,
    key: str = "k1",
    side: str = "BUY",
    order_kind: str = "MARKET_IOC",
    price: Decimal = Decimal("0.997"),
    amount_usdc: Decimal = Decimal("5.00"),
    shares: Decimal = Decimal("5.01"),
    tick_size: Decimal = Decimal("0.001"),
    strategy_type: str = "tail_market_taker",
    position_id: str | None = None,
    token_id: str = "y20",
    counter_token_id: str = "n20",
) -> OrderIntent:
    return OrderIntent(
        idempotency_key=key,
        strategy_id="strat_1",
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
        amount_usdc=amount_usdc,
        shares=shares,
        tick_size=tick_size,
        min_order_size=Decimal("5"),
        neg_risk=True,
        post_only=False,
        local_timeout_seconds=60,
        position_id=position_id,
        created_ts=1000.0,
    )


def _make_london_event(
    event_id: str = "ev_lon",
    target_day: date = date(2026, 7, 10),
    *,
    tick_size: Decimal = Decimal("0.001"),
    min_order_size: Decimal = Decimal("5"),
    fee_rate: Decimal = Decimal("0.02"),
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
    fs = FeeSchedule(fees_enabled=(fee_rate > 0), rate=fee_rate, exponent=1)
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
            min_order_size=min_order_size,
            fee_schedule=fs,
        )
        for b in part.buckets
    )
    return WeatherEventSpec(
        event_id=event_id,
        slug=event_id,
        title="Highest temperature in London on July 10?",
        category="highest",
        city_hint="London",
        target_date=target_day,
        resolution_source=st.resolution_url,
        description="",
        neg_risk=True,
        verification=ver,
        partition=part,
        markets=markets,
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
# P1-9: ensure_api_creds lock, 400/404-only fallback, pre-POST FAILED_FINAL
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_p1_9_ensure_api_creds_lock_and_safe_fallback(tmp_path: Path) -> None:
    pk = Account.create().key.to_0x_hex()
    env = EnvSettings(_env_file=None, POLYMARKET_PRIVATE_KEY=SecretStr(pk))

    # 1. Concurrent ensure_api_creds() calls serialize behind _creds_lock (only 1 GET)
    hf1 = HttpClientFactory(env)
    calls: list[tuple[str, str]] = []

    async def _slow_derive(request: httpx.Request) -> httpx.Response:
        calls.append((request.method, request.url.path))
        await asyncio.sleep(0.02)
        return httpx.Response(200, json={"apiKey": "k1", "secret": "s1", "passphrase": "p1"})

    hf1._clients["polymarket"] = httpx.AsyncClient(transport=httpx.MockTransport(_slow_derive))
    try:
        clob1 = PolymarketClobAdapter(hf1, env, OrderSigner(env))
        c1, c2, c3 = await asyncio.gather(
            clob1.ensure_api_creds(), clob1.ensure_api_creds(), clob1.ensure_api_creds()
        )
        assert c1 == c2 == c3
        assert calls == [("GET", "/auth/derive-api-key")]
    finally:
        await hf1.close_all()

    # 2. HTTP 429 or 500 on GET must NOT fall back to POST /auth/api-key
    for err_status in (429, 502):
        hf2 = HttpClientFactory(env)
        seen: list[tuple[str, str]] = []

        def _err_handler(
            request: httpx.Request,
            status: int = err_status,
            log_list: list[tuple[str, str]] = seen,
        ) -> httpx.Response:
            log_list.append((request.method, request.url.path))
            return httpx.Response(status, json={"error": "rate_limit"})

        hf2._clients["polymarket"] = httpx.AsyncClient(transport=httpx.MockTransport(_err_handler))
        try:
            clob2 = PolymarketClobAdapter(hf2, env, OrderSigner(env))
            with pytest.raises(RuntimeError, match=f"HTTP {err_status}"):
                await clob2.ensure_api_creds()
            assert seen == [("GET", "/auth/derive-api-key")]
        finally:
            await hf2.close_all()

    # 3. HTTP 404 on GET DOES fall back to POST /auth/api-key
    hf3 = HttpClientFactory(env)
    seen3: list[tuple[str, str]] = []

    def _fallback_handler(request: httpx.Request) -> httpx.Response:
        seen3.append((request.method, request.url.path))
        if request.method == "GET":
            return httpx.Response(404, json={"error": "not found"})
        return httpx.Response(200, json={"apiKey": "k_new", "secret": "s_new", "passphrase": "p_new"})

    hf3._clients["polymarket"] = httpx.AsyncClient(transport=httpx.MockTransport(_fallback_handler))
    try:
        clob3 = PolymarketClobAdapter(hf3, env, OrderSigner(env))
        creds = await clob3.ensure_api_creds()
        assert creds.api_key == "k_new"
        assert seen3 == [("GET", "/auth/derive-api-key"), ("POST", "/auth/api-key")]
    finally:
        await hf3.close_all()

    # 4. Pre-POST error in post_signed_order() returns FAILED_FINAL so OMS releases WAL reservation
    hf4 = HttpClientFactory(env)
    hf4._clients["polymarket"] = httpx.AsyncClient(
        transport=httpx.MockTransport(lambda req: httpx.Response(429, json={"error": "rate_limit"}))
    )
    ledger = AsyncLedger(db_path=tmp_path / "p1_9.db")
    await ledger.init()
    try:
        signer = OrderSigner(env)
        clob4 = PolymarketClobAdapter(hf4, env, signer)
        gw = LiveClobGateway(signer=signer, clob=clob4)
        oms = OrderManagementSystem(clock=VirtualClock(1000.0), ledger=ledger, gateway=gw)
        intent = _make_intent(
            key="k_prepost",
            amount_usdc=Decimal("5.00"),
            shares=Decimal("5.01"),
            token_id="1001",
            counter_token_id="1003",
        )
        out = await oms.submit_intent(
            intent=intent,
            risk=RiskDecision(True, "OK", intent, Decimal("50"), Decimal("50")),
            allow_multi_same_side=False,
            wallet_cash_usdc=Decimal("100"),
        )
        assert not out.accepted
        assert out.state == "FAILED_FINAL"
        assert "Pre-POST auth/signing error" in out.message
        assert out.order_id is not None
        row = await ledger.get_order(out.order_id)
        assert row is not None and row["state"] == "FAILED_FINAL"
        acct = await ledger.get_account_summary()
        assert Decimal(acct["reserved_usdc"]) == Decimal("0")
    finally:
        await ledger.close()
        await hf4.close_all()


# ---------------------------------------------------------------------------
# P1-10: Tick snapping (0.005/0.0025), clamp for market & limit, usdc_collateral
# ---------------------------------------------------------------------------


def test_p1_10_tick_snapping_and_clamp_for_market_and_limit() -> None:
    # Market BUY at 0.997 with tick=0.005 -> snaps DOWN to 0.995 (exact multiple of 0.005)
    m_buy = _make_intent(
        side="BUY",
        order_kind="MARKET_IOC",
        price=Decimal("0.997"),
        amount_usdc=Decimal("10.00"),
        shares=Decimal("10"),
        tick_size=Decimal("0.005"),
    )
    side_i, maker_m, taker_m = _compute_order_base_amounts(m_buy)
    assert side_i == 0
    assert maker_m == 10_000_000
    # 10.00 / 0.995 = 10.0502512... -> floored to 5 decimals = 10.05025 -> 10_050_250
    assert taker_m == 10_050_250

    # Market BUY at 1.000 with tick=0.005 -> clamped to 0.995
    m_buy_hi = _make_intent(
        side="BUY",
        order_kind="MARKET_IOC",
        price=Decimal("1.000"),
        amount_usdc=Decimal("10.00"),
        shares=Decimal("10"),
        tick_size=Decimal("0.005"),
    )
    assert _compute_order_base_amounts(m_buy_hi) == (0, 10_000_000, 10_050_250)

    # Limit BUY at 0.999 with tick=0.005 -> rounds UP to 1.000 then clamped to 1 - 0.005 = 0.995
    l_buy_hi = _make_intent(
        side="BUY",
        order_kind="LIMIT_GTD",
        price=Decimal("0.999"),
        amount_usdc=Decimal("9.95"),
        shares=Decimal("10"),
        tick_size=Decimal("0.005"),
    )
    assert _compute_order_base_amounts(l_buy_hi) == (0, 9_950_000, 10_000_000)

    # Limit BUY at 0.001 with tick=0.005 -> clamped up to min_p = 0.005
    l_buy_lo = _make_intent(
        side="BUY",
        order_kind="LIMIT_GTD",
        price=Decimal("0.001"),
        amount_usdc=Decimal("0.05"),
        shares=Decimal("10"),
        tick_size=Decimal("0.005"),
    )
    assert _compute_order_base_amounts(l_buy_lo) == (0, 50_000, 10_000_000)

    # Limit SELL at 0.004 with tick=0.0025 -> snaps HALF_UP to 2 * 0.0025 = 0.005
    l_sell = _make_intent(
        side="SELL",
        order_kind="LIMIT_GTD",
        price=Decimal("0.004"),
        amount_usdc=Decimal("0.05"),
        shares=Decimal("10"),
        tick_size=Decimal("0.0025"),
    )
    assert _compute_order_base_amounts(l_sell) == (1, 10_000_000, 50_000)


@pytest.mark.asyncio
async def test_p1_10_usdc_collateral_excludes_native_usdc_from_rpc_cash(tmp_path: Path) -> None:
    env = EnvSettings(
        _env_file=None,
        POLYGON_RPC_URLS="https://rpc.local",
        POLYMARKET_FUNDER_ADDRESS="0xD7cB207CAE6C92993C9A5bC1F5c652EAaf9b3DE0",
    )
    hf = HttpClientFactory(env)
    # 10 pUSD + 5 USDC.e + 100 native USDC -> usdc_collateral=15, usdc_total=115
    hf._clients["polymarket"] = httpx.AsyncClient(
        transport=httpx.MockTransport(
            lambda req: httpx.Response(
                200,
                json=[
                    {"jsonrpc": "2.0", "id": 1, "result": hex(10_000_000)},
                    {"jsonrpc": "2.0", "id": 2, "result": hex(5_000_000)},
                    {"jsonrpc": "2.0", "id": 3, "result": hex(100_000_000)},
                    {"jsonrpc": "2.0", "id": 4, "result": hex(10**18)},
                ],
            )
        )
    )
    try:
        clob = PolymarketClobAdapter(hf, env, OrderSigner(env))
        bal = await clob.get_onchain_balances()
        assert bal["query_success"] is True
        assert bal["usdc_collateral"] == Decimal("15")
        assert bal["usdc_total"] == Decimal("115")
    finally:
        await hf.close_all()

    clock = VirtualClock(1000.0)
    coord, _rt, ss, ld = _make_coord(tmp_path, clock)
    await ss.init()
    await ld.init()
    try:
        async def _fake_bal():
            return {
                "query_success": True,
                "usdc_collateral": Decimal("15.00"),
                "usdc_total": Decimal("115.00"),
                "pol": Decimal("1"),
            }

        async def _fake_pos():
            return {"query_success": True, "position_value_usdc": Decimal("0")}

        coord.clob.get_onchain_balances = _fake_bal  # type: ignore[method-assign]
        coord.clob.get_remote_position_value = _fake_pos  # type: ignore[method-assign]
        await coord.refresh_account_balances()
        assert coord._live_wallet_cash_usdc == Decimal("15.00")
    finally:
        await coord.http_factory.close_all()
        await ld.close()
        await ss.close()


# ---------------------------------------------------------------------------
# P1-11: Retain unresolved yesterday events with OPEN positions / active orders
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_p1_11_sync_catalog_retains_protected_yesterday_events_past_noon(tmp_path: Path) -> None:
    # Local London time = 2026-07-11 14:00 (past noon on day+1)
    t_noon_plus = datetime(2026, 7, 11, 14, 0, tzinfo=ZoneInfo("Europe/London")).timestamp()
    clock = VirtualClock(t_noon_plus)
    coord, _rt, ss, ld = _make_coord(tmp_path, clock)
    await ss.init()
    await ld.init()
    try:
        ev_pos = _make_london_event("ev_yest_pos", date(2026, 7, 10), fee_rate=Decimal("0.02"))
        ev_ord = _make_london_event("ev_yest_ord", date(2026, 7, 10), fee_rate=Decimal("0.03"))
        ev_unprot = _make_london_event("ev_yest_unprot", date(2026, 7, 10), fee_rate=Decimal("0.01"))
        ev_today = _make_london_event("ev_today", date(2026, 7, 11), fee_rate=Decimal("0.01"))

        # Seed OPEN position on ev_yest_pos (present in raw feed, past noon)
        await ld.seed_open_position_for_test(
            OpenPositionView(
                position_id="pos_yest",
                city="London",
                station_local_date="2026-07-10",
                event_id="ev_yest_pos",
                condition_id="c_m1",
                market_id="m1_pos",
                market_question="20C",
                bucket_label="20C",
                token_id="y20",
                counter_token_id="n20",
                outcome="YES",
                shares=Decimal("10"),
                avg_entry_price=Decimal("0.90"),
                cost_basis_usdc=Decimal("9.00"),
                neg_risk=True,
                tick_size=Decimal("0.001"),
                min_order_size=Decimal("5"),
                strategy_id="s1",
                opened_ts=t_noon_plus - 50000,
            )
        )
        # Seed active LIVE_OPEN order on ev_yest_ord (absent from active Gamma feed!)
        ord_intent = OrderIntent(
            idempotency_key="ord_yest_k",
            strategy_id="s1",
            strategy_type="tail_limit_maker",
            city="London",
            station_local_date="2026-07-10",
            event_id="ev_yest_ord",
            condition_id="c_m2",
            market_id="m2_ord",
            market_question="21C",
            bucket_label="21C",
            token_id="y21",
            counter_token_id="n21",
            outcome="YES",
            side="BUY",
            order_kind="LIMIT_GTD",
            limit_price=Decimal("0.90"),
            amount_usdc=Decimal("9.00"),
            shares=Decimal("10"),
            tick_size=Decimal("0.001"),
            min_order_size=Decimal("5"),
            neg_risk=True,
            post_only=True,
            created_ts=t_noon_plus - 1000,
        )
        res = await ld.reserve_and_create_intent(
            intent=ord_intent,
            order_hash="0xyest_ord",
            chain_expiration_ts=0,
            local_deadline_ts=0.0,
            city_daily_cap=Decimal("100"),
            target_cap=Decimal("100"),
            allow_multi_strategy_same_side=False,
            wallet_cash_usdc=Decimal("100"),
            now_ts=t_noon_plus - 1000,
        )
        assert res.accepted and res.order_id is not None
        await ld.mark_order_submitted(
            order_id=res.order_id, new_state="LIVE_OPEN", clob_order_id="clob_yest", now_ts=t_noon_plus
        )

        # Give ev_yest_pos distinct market_id "m1_pos" and ev_yest_ord distinct "m2_ord"
        ev_pos_custom = WeatherEventSpec(
            **{
                **ev_pos.__dict__,
                "markets": (
                    MarketOutcomeSpec(**{**ev_pos.markets[0].__dict__, "market_id": "m1_pos"}),
                    ev_pos.markets[1],
                ),
            }
        )
        ev_ord_custom = WeatherEventSpec(
            **{
                **ev_ord.__dict__,
                "markets": (
                    ev_ord.markets[0],
                    MarketOutcomeSpec(**{**ev_ord.markets[1].__dict__, "market_id": "m2_ord"}),
                ),
            }
        )

        fetched_by_id: list[str] = []

        async def _fake_fetch_events():
            return [ev_pos_custom, ev_unprot, ev_today]

        async def _fake_fetch_by_id(ev_id: str):
            fetched_by_id.append(ev_id)
            if ev_id == "ev_yest_ord":
                return ev_ord_custom
            return None

        async def _noop(*a: Any, **kw: Any):
            return None

        coord.gamma.fetch_events = _fake_fetch_events  # type: ignore[method-assign]
        coord.gamma.fetch_event_by_id = _fake_fetch_by_id  # type: ignore[method-assign]
        coord.clob_ws.set_subscriptions = _noop  # type: ignore[method-assign]
        coord._hydrate_missing_orderbooks = _noop  # type: ignore[method-assign]

        await coord.sync_catalog_once()

        # Unprotected yesterday event pruned; protected ones retained!
        assert "ev_yest_unprot" not in coord._events_by_id
        assert "ev_yest_pos" in coord._events_by_id
        assert "ev_yest_ord" in coord._events_by_id
        assert "ev_today" in coord._events_by_id
        assert fetched_by_id == ["ev_yest_ord"]
        assert "m1_pos" in coord._fee_map
        assert "m2_ord" in coord._fee_map

        # Subsequent run_strategy_cycle() must preserve fee_map & truths_by_event for retained protected events
        coord.clob.get_onchain_balances = lambda: asyncio.sleep(0, result={"query_success": False})  # type: ignore[method-assign]
        coord.clob.get_remote_position_value = lambda: asyncio.sleep(0, result={"query_success": False})  # type: ignore[method-assign]
        await coord.run_strategy_cycle()
        assert "m1_pos" in coord._fee_map
        assert "m2_ord" in coord._fee_map
        assert "ev_yest_ord" in coord._truths_by_event
    finally:
        await coord.http_factory.close_all()
        await ld.close()
        await ss.close()


# ---------------------------------------------------------------------------
# P1-12: AsyncLedger.is_initialized & Degraded mode on LedgerCorruptionError
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_p1_12_ledger_corruption_enters_degraded_mode_with_valid_snapshot(tmp_path: Path) -> None:
    clock = VirtualClock(1000.0)
    coord, _rt, ss, ld = _make_coord(tmp_path, clock)
    assert ld.is_initialized is False

    # Corrupt live.db before startup()
    ld.db_path.parent.mkdir(parents=True, exist_ok=True)
    ld.db_path.write_bytes(b"corrupted sqlite bytes")

    ws_started = False

    async def _spy_ws_start() -> None:
        nonlocal ws_started
        ws_started = True

    coord.clob_ws.start = _spy_ws_start  # type: ignore[method-assign]

    await coord.startup()
    try:
        assert ld.is_initialized is False
        assert coord.emergency_halted is True
        assert coord.bot_running is False
        assert "integrity check" in coord.emergency_reason
        assert ws_started is False
        # Only _broadcast_loop should be started (1 task)
        assert len(coord._tasks) == 1

        snap = await coord.get_dashboard_snapshot()
        assert snap["bot_running"] is False
        assert snap["emergency_halted"] is True
        assert snap["emergency_reason"] == coord.emergency_reason
        assert snap["account"]["cash_usdc"] == "0.00"
        assert snap["positions"] == []
        assert snap["open_orders"] == []
        assert snap["recent_orders"] == []
        assert snap["recent_fills"] == []
        assert "summary" in snap and "reflow" in snap and "fast_reaction" in snap
    finally:
        await coord.shutdown()
        await ss.close()


# ---------------------------------------------------------------------------
# P1-13: OMS inflight tracking, per-order locks, abort guard, WS bg tasks
# ---------------------------------------------------------------------------


class _ConcurrentRaceGateway:
    is_ready = True

    def __init__(self) -> None:
        self._seq = 0
        self.submit_started = asyncio.Event()
        self.submit_release = asyncio.Event()
        self.submit_calls = 0
        self.raise_on_submit = False
        self.cancel_calls = 0
        self.get_order_calls = 0
        self.remote_orders: dict[str, dict[str, Any]] = {}

    def prepare_order(self, intent: OrderIntent, *, chain_expiration_ts: int):
        self._seq += 1
        return intent, f"0xrace_{self._seq}"

    async def submit_order(
        self, prepared: Any, order_hash: str, *, intent: OrderIntent, is_limit: bool
    ) -> ClobSubmitResult:
        self.submit_calls += 1
        self.submit_started.set()
        await self.submit_release.wait()
        if self.raise_on_submit:
            raise RuntimeError("boom during submit")
        clob_id = f"clob_r_{self._seq}"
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
        self.get_order_calls += 1
        await asyncio.sleep(0.02)
        return self.remote_orders.get(clob_order_id)

    async def lookup_order(self, order_id_or_hash: str) -> tuple[str, dict[str, Any] | None]:
        data = self.remote_orders.get(order_id_or_hash)
        return ("FOUND", data) if data is not None else ("NOT_FOUND", None)

    async def get_open_orders(self) -> list[dict[str, Any]] | None:
        return [o for o in self.remote_orders.values() if o.get("status") == "live"]

    async def get_trades(self) -> list[dict[str, Any]] | None:
        return []

    async def cancel_orders(self, clob_order_ids: list[str]) -> bool:
        self.cancel_calls += 1
        await asyncio.sleep(0.02)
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


@pytest.mark.asyncio
async def test_p1_13_oms_inflight_skip_per_order_lock_and_abort_guard(tmp_path: Path) -> None:
    clock = VirtualClock(1000.0)
    ledger = AsyncLedger(db_path=tmp_path / "p1_13.db")
    await ledger.init()
    try:
        gw = _ConcurrentRaceGateway()
        halted = False
        oms = OrderManagementSystem(
            clock=clock,
            ledger=ledger,
            gateway=gw,
            should_abort_submit=lambda intent: halted and not (intent.side == "SELL" and intent.strategy_type == "manual_close"),
        )

        # 1. In-flight submit is skipped by reconcile_open_orders() even if age >= 15s
        i1 = _make_intent(key="k_inflight", order_kind="LIMIT_GTD", price=Decimal("0.50"), shares=Decimal("10"), amount_usdc=Decimal("5.00"))
        submit_task = asyncio.create_task(
            oms.submit_intent(
                intent=i1,
                risk=RiskDecision(True, "OK", i1, Decimal("100"), Decimal("100")),
                allow_multi_same_side=False,
                wallet_cash_usdc=Decimal("100"),
            )
        )
        await gw.submit_started.wait()
        assert len(oms._inflight_submits) == 1
        clock.set_ts(1200.0)  # way past 15s & 90s orphan threshold!
        await oms.reconcile_open_orders()
        assert gw.get_order_calls == 0  # skipped while in-flight!

        gw.submit_release.set()
        out1 = await submit_task
        assert out1.accepted and out1.order_id is not None
        assert oms._inflight_submits == set()

        # 2. Concurrent cancel_order() + reconcile_open_orders() serialize via per-order lock & clean up terminal lock
        gw.remote_orders["clob_r_1"]["status"] = "matched"
        gw.remote_orders["clob_r_1"]["size_matched"] = "10"
        c_res, _ = await asyncio.gather(
            oms.cancel_order(order_id=out1.order_id),
            oms.reconcile_open_orders(),
        )
        row1 = await ledger.get_order(out1.order_id)
        assert row1 is not None and row1["state"] == "FILLED"
        assert Decimal(row1["shares_filled"]) == Decimal("10")
        assert out1.order_id not in oms._order_locks  # cleaned up after terminal!
        assert c_res in (True, False)

        # 3. should_abort_submit aborts before gateway.submit_order when emergency halt is active
        halted = True
        calls_before = gw.submit_calls
        i2 = _make_intent(
            key="k_abort",
            order_kind="MARKET_IOC",
            price=Decimal("0.50"),
            shares=Decimal("10"),
            amount_usdc=Decimal("5.00"),
            token_id="y21",
            counter_token_id="n21",
        )
        out2 = await oms.submit_intent(
            intent=i2,
            risk=RiskDecision(True, "OK", i2, Decimal("100"), Decimal("100")),
            allow_multi_same_side=False,
            wallet_cash_usdc=Decimal("100"),
        )
        assert gw.submit_calls == calls_before
        assert out2.state == "CANCELLED"
        acct = await ledger.get_account_summary()
        assert Decimal(acct["reserved_usdc"]) == Decimal("0")

        # 4. In-flight submit cleanup on gateway exception
        halted = False
        gw.raise_on_submit = True
        i3 = _make_intent(
            key="k_exc",
            order_kind="MARKET_IOC",
            price=Decimal("0.50"),
            shares=Decimal("10"),
            amount_usdc=Decimal("5.00"),
            token_id="y22",
            counter_token_id="n22",
        )
        with pytest.raises(RuntimeError, match="boom during submit"):
            await oms.submit_intent(
                intent=i3,
                risk=RiskDecision(True, "OK", i3, Decimal("100"), Decimal("100")),
                allow_multi_same_side=False,
                wallet_cash_usdc=Decimal("100"),
            )
        assert oms._inflight_submits == set()
    finally:
        await ledger.close()


@pytest.mark.asyncio
async def test_p1_13_coordinator_bg_tasks_tracked_logged_and_awaited_on_shutdown(tmp_path: Path) -> None:
    clock = VirtualClock(1000.0)
    coord, _rt, ss, ld = _make_coord(tmp_path, clock)
    await ss.init()
    await ld.init()
    try:
        # 1. Background task exception is captured in log ring buffer and discarded from _bg_tasks
        async def _boom() -> None:
            raise ValueError("ws_bg_boom")

        t_err = coord._spawn_bg_task(_boom(), name="test_boom")
        await asyncio.gather(t_err, return_exceptions=True)
        await asyncio.sleep(0)
        assert t_err not in coord._bg_tasks
        recent = get_log_ring_buffer().recent(50)
        assert any("ws_bg_boom" in e["message"] for e in recent)

        # 2. _on_ws_reconnect and _on_ws_book_tick track tasks in _bg_tasks and shutdown() cancels & awaits them
        coord._priority_tokens = ["tok1"]
        started = asyncio.Event()
        cancelled = False

        async def _hang_hydrate(_toks: Any) -> None:
            nonlocal cancelled
            started.set()
            try:
                await asyncio.sleep(60.0)
            except asyncio.CancelledError:
                cancelled = True
                raise

        coord._hydrate_missing_orderbooks = _hang_hydrate  # type: ignore[method-assign]
        coord._on_ws_reconnect()
        await started.wait()
        assert len(coord._bg_tasks) == 1

        # Also test _on_ws_book_tick spawns tracked task
        tick_intent = _make_intent(key="ws_tick_1")
        coord.fast_engine.on_ws_book_tick = lambda _tok, _ts: [tick_intent]  # type: ignore[method-assign]
        tick_started = asyncio.Event()

        async def _hang_exec(_intent: Any) -> None:
            tick_started.set()
            await asyncio.sleep(60.0)

        coord._execute_fast_intent = _hang_exec  # type: ignore[method-assign]
        coord._on_ws_book_tick("tok1")
        await tick_started.wait()
        assert len(coord._bg_tasks) == 2

        await coord.shutdown()
        assert cancelled is True
        assert len(coord._bg_tasks) == 0

        # 3. Coordinator _should_abort_submit blocks automated orders on halt, allows manual_close SELL
        coord.emergency_halted = True
        assert coord._should_abort_submit(_make_intent(side="BUY", strategy_type="tail_market_taker")) is True
        assert coord._should_abort_submit(_make_intent(side="SELL", strategy_type="reflow")) is True
        assert coord._should_abort_submit(_make_intent(side="SELL", strategy_type="manual_close")) is False
    finally:
        await coord.http_factory.close_all()
        await ld.close()
        await ss.close()


# ---------------------------------------------------------------------------
# P1-14: manual_close_position() uses live market tick_size & min_order_size
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_p1_14_manual_close_uses_live_market_tick_and_min_order_size(tmp_path: Path) -> None:
    clock = VirtualClock(1000.0)
    coord, _rt, ss, ld = _make_coord(tmp_path, clock)
    await ss.init()
    await ld.init()
    try:
        # Seed position with stale tick_size=0.01, min_order_size=10
        await ld.seed_open_position_for_test(
            OpenPositionView(
                position_id="pos_mc",
                city="London",
                station_local_date="2026-07-10",
                event_id="ev_lon",
                condition_id="c_m1",
                market_id="m1",
                market_question="20C",
                bucket_label="20C",
                token_id="y20",
                counter_token_id="n20",
                outcome="YES",
                shares=Decimal("6"),
                avg_entry_price=Decimal("0.95"),
                cost_basis_usdc=Decimal("5.70"),
                neg_risk=True,
                tick_size=Decimal("0.01"),
                min_order_size=Decimal("10"),
                strategy_id="s1",
                opened_ts=900.0,
            )
        )
        # Live market has tick_size=0.001, min_order_size=5
        ev = _make_london_event("ev_lon", date(2026, 7, 10), tick_size=Decimal("0.001"), min_order_size=Decimal("5"))
        coord._events = [ev]
        coord._events_by_id = {ev.event_id: ev}
        coord.book_hub.get_or_create("y20").apply_snapshot([(Decimal("0.95"), Decimal("50"))], [], ts=1000.0)

        captured: list[OrderIntent] = []

        class _CaptureGateway:
            is_ready = True

            def prepare_order(self, intent: OrderIntent, *, chain_expiration_ts: int):
                return intent, "0xmc"

            async def submit_order(self, prepared: Any, order_hash: str, *, intent: OrderIntent, is_limit: bool):
                captured.append(intent)
                return ClobSubmitResult("FILLED", "clob_mc", order_hash, intent.shares, Decimal("0.95"), "", "matched")

            async def get_order(self, clob_order_id: str):
                return None

            async def get_open_orders(self):
                return []

            async def cancel_orders(self, clob_order_ids: list[str]):
                return True

            async def cancel_all(self):
                return True

        coord.oms = OrderManagementSystem(clock=clock, ledger=ld, gateway=_CaptureGateway())  # type: ignore[arg-type]
        out = await coord.manual_close_position("pos_mc")
        assert out.accepted and out.state == "FILLED"
        assert len(captured) == 1
        assert captured[0].tick_size == Decimal("0.001")
        assert captured[0].min_order_size == Decimal("5")
        # 0.95 * 0.90 = 0.855 quantized to live tick 0.001 (not stale 0.01!)
        assert captured[0].limit_price == Decimal("0.855")
    finally:
        await coord.http_factory.close_all()
        await ld.close()
        await ss.close()


# ---------------------------------------------------------------------------
# P1-15: Reflow $0 trigger, ROUND_UP floor, accurate partial-fill telemetry
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_p1_15_reflow_round_up_floor_skips_one_and_records_partial_fill_telemetry(tmp_path: Path) -> None:
    # 1. ROUND_UP floor: target_px=0.995 with tick=0.01 -> min_sell_p=1.00 >= 1 -> skipped!
    ev_coarse = _make_london_event("ev_coarse", date(2026, 7, 10), tick_size=Decimal("0.01"))
    hub = OrderBookHub()
    hub.register_pair("y20", "n20")
    hub.get_or_create("y20").apply_snapshot([(Decimal("0.999"), Decimal("50"))], [], ts=1000.0)
    pos_coarse = OpenPositionView(
        position_id="p_coarse",
        city="London",
        station_local_date="2026-07-10",
        event_id="ev_coarse",
        condition_id="c_m1",
        market_id="m1",
        market_question="20C",
        bucket_label="20C",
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
        opened_ts=900.0,
    )
    cfg_coarse = RuntimeSettings(
        reflow_enabled=True,
        reflow_target_price=Decimal("0.995"),
        reflow_trigger_mode="low_balance",
        reflow_low_balance_threshold=Decimal("10"),
    )
    reflow = ReflowEngine(book_hub=hub)
    intents_skip, _ = await reflow.check_and_build_intents(
        positions=[pos_coarse],
        events_by_id={"ev_coarse": ev_coarse},
        settings=cfg_coarse,
        wallet_cash_usdc=Decimal("0"),
        now_ts=1000.0,
    )
    assert intents_skip == []

    # 2. target_px=0.985 with tick=0.01 -> ROUND_UP floor = 0.99
    cfg_up = RuntimeSettings(
        reflow_enabled=True,
        reflow_target_price=Decimal("0.985"),
        reflow_trigger_mode="low_balance",
        reflow_low_balance_threshold=Decimal("10"),
    )
    intents_up, _ = await reflow.check_and_build_intents(
        positions=[pos_coarse],
        events_by_id={"ev_coarse": ev_coarse},
        settings=cfg_up,
        wallet_cash_usdc=Decimal("0"),
        now_ts=5000.0,
    )
    assert len(intents_up) == 1
    assert intents_up[0].limit_price == Decimal("0.99")

    # 3. Coordinator run_reflow() records actual net proceeds & proportional cost basis on partial fill
    clock = VirtualClock(6000.0)
    coord, rt, ss, ld = _make_coord(tmp_path, clock)
    await ss.init()
    await ld.init()
    try:
        rt.update(
            {
                "reflow_enabled": True,
                "reflow_target_price": "0.995",
                "reflow_trigger_mode": "low_balance",
                "reflow_low_balance_threshold": "10",
            }
        )
        ev = _make_london_event("ev_lon", date(2026, 7, 10), tick_size=Decimal("0.001"), fee_rate=Decimal("0.02"))
        coord._events = [ev]
        coord._events_by_id = {ev.event_id: ev}
        coord._fee_map = {m.market_id: m.fee_schedule for m in ev.markets}
        coord._live_wallet_cash_usdc = Decimal("0")
        coord.book_hub.get_or_create("y20").apply_snapshot([(Decimal("0.998"), Decimal("50"))], [], ts=6000.0)

        await ld.seed_open_position_for_test(
            OpenPositionView(
                position_id="p_part",
                city="London",
                station_local_date="2026-07-10",
                event_id="ev_lon",
                condition_id="c_m1",
                market_id="m1",
                market_question="20C",
                bucket_label="20C",
                token_id="y20",
                counter_token_id="n20",
                outcome="YES",
                shares=Decimal("10"),
                avg_entry_price=Decimal("0.90"),
                cost_basis_usdc=Decimal("9.00"),
                neg_risk=True,
                tick_size=Decimal("0.001"),
                min_order_size=Decimal("5"),
                strategy_id="s1",
                opened_ts=900.0,
            )
        )

        class _PartialFillGateway:
            is_ready = True

            def prepare_order(self, intent: OrderIntent, *, chain_expiration_ts: int):
                return intent, "0xrf"

            async def submit_order(self, prepared: Any, order_hash: str, *, intent: OrderIntent, is_limit: bool):
                # Partial fill: only 4 out of 10 shares filled @ 0.998!
                return ClobSubmitResult("FILLED", "clob_rf", order_hash, Decimal("4"), Decimal("0.998"), "", "matched")

            async def get_order(self, clob_order_id: str):
                return None

            async def get_open_orders(self):
                return []

            async def cancel_orders(self, clob_order_ids: list[str]):
                return True

            async def cancel_all(self):
                return True

        coord.oms = OrderManagementSystem(clock=clock, ledger=ld, gateway=_PartialFillGateway())  # type: ignore[arg-type]
        outcomes, _ = await coord.run_reflow(force=False)
        assert len(outcomes) == 1
        assert outcomes[0].state == "FILLED" and outcomes[0].order_id is not None

        ord_row = await ld.get_order(outcomes[0].order_id)
        assert ord_row is not None
        actual_fee = Decimal(str(ord_row["fee_usdc"]))
        expected_proceeds = Decimal("4") * Decimal("0.998") - actual_fee
        expected_cost_slice = Decimal("9.00") * (Decimal("4") / Decimal("10"))
        expected_pnl = expected_proceeds - expected_cost_slice

        assert coord.reflow_engine._today_count == 1
        assert coord.reflow_engine._today_amount_usdc == expected_proceeds
        assert coord.reflow_engine._today_pnl_usdc == expected_pnl
    finally:
        await coord.http_factory.close_all()
        await ld.close()
        await ss.close()
