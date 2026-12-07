"""Regression tests for P0-3 through P0-8/P0-10/P0-11 OMS, Ledger, CLOB, and Coordinator hardening."""

from __future__ import annotations

import asyncio
import logging
import sqlite3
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
from weabot.config import EnvSettings, RuntimeConfigStore
from weabot.domain.clock import VirtualClock
from weabot.domain.fees import FeeSchedule
from weabot.domain.models import MarketOutcomeSpec, OpenPositionView, WeatherEventSpec
from weabot.domain.orders import OrderIntent, assert_valid_transition
from weabot.domain.partition import MarketBucketInput, validate_event_partition
from weabot.domain.stations import SettlementRuleVerifier, resolve_station
from weabot.engine.coordinator import TradingCoordinator
from weabot.engine.oms import OrderManagementSystem
from weabot.engine.risk_gate import RiskDecision
from weabot.logging_utils import get_log_ring_buffer
from weabot.persistence.ledger import AsyncLedger
from weabot.persistence.strategy_store import StrategyStore


def _make_intent(
    *,
    key: str,
    side: str = "BUY",
    strategy_id: str = "strat_a",
    token_id: str = "yes_tok",
    counter_token_id: str = "no_tok",
    outcome: str = "YES",
    order_kind: str = "LIMIT_GTD",
    price: Decimal = Decimal("0.50"),
    shares: Decimal = Decimal("10"),
    amount_usdc: Decimal | None = None,
    position_id: str | None = None,
    created_ts: float = 1000.0,
) -> OrderIntent:
    eff_amt = amount_usdc if amount_usdc is not None else (shares * price).quantize(Decimal("0.01"))
    return OrderIntent(
        idempotency_key=key,
        strategy_id=strategy_id,
        strategy_type="tail_limit_maker",
        city="London",
        station_local_date="2026-07-10",
        event_id="ev_lon",
        condition_id="cond_1",
        market_id="m1",
        market_question="20°C or below",
        bucket_label="20°C or below",
        token_id=token_id,
        counter_token_id=counter_token_id,
        outcome=outcome,  # type: ignore[arg-type]
        side=side,  # type: ignore[arg-type]
        order_kind=order_kind,  # type: ignore[arg-type]
        limit_price=price,
        amount_usdc=eff_amt,
        shares=shares,
        tick_size=Decimal("0.01"),
        min_order_size=Decimal("5"),
        neg_risk=True,
        post_only=False,
        local_timeout_seconds=60,
        position_id=position_id,
        created_ts=created_ts,
    )


def _make_london_event(event_id: str = "ev_lon", target_day: date = date(2026, 7, 10)) -> WeatherEventSpec:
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


class _HardeningGateway:
    is_ready = True

    def __init__(self) -> None:
        self._seq = 0
        self.submit_state = "LIVE_OPEN"
        self.remote_orders: dict[str, dict[str, Any]] = {}
        self.lookup_sequence: dict[str, list[tuple[str, dict[str, Any] | None]]] = {}
        self.error_clob_ids: set[str] = set()
        self.raise_on_get_order: set[str] = set()
        self.cancel_orders_ok = True
        self.cancel_all_ok = True

    def prepare_order(self, intent: OrderIntent, *, chain_expiration_ts: int):
        self._seq += 1
        return intent, f"0xhash_{self._seq}"

    async def submit_order(
        self, prepared: Any, order_hash: str, *, intent: OrderIntent, is_limit: bool
    ) -> ClobSubmitResult:
        clob_id = f"clob_{self._seq}"
        if self.submit_state == "FILLED":
            return ClobSubmitResult(
                mapped_state="FILLED",
                clob_order_id=clob_id,
                order_hash=order_hash,
                filled_shares=intent.shares,
                avg_fill_price=intent.limit_price,
                error_msg="",
                raw_status="matched",
            )
        if self.submit_state == "LIVE_DELAYED":
            self.remote_orders[clob_id] = {"id": clob_id, "status": "delayed", "size_matched": "0", "price": str(intent.limit_price)}
            return ClobSubmitResult(
                mapped_state="LIVE_DELAYED",
                clob_order_id=clob_id,
                order_hash=order_hash,
                filled_shares=Decimal("0"),
                avg_fill_price=Decimal("0"),
                error_msg="",
                raw_status="delayed",
            )
        if self.submit_state == "RECONCILING":
            return ClobSubmitResult(
                mapped_state="RECONCILING",
                clob_order_id=None,
                order_hash=order_hash,
                filled_shares=Decimal("0"),
                avg_fill_price=Decimal("0"),
                error_msg="timeout",
                raw_status="network_uncertain",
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
        if clob_order_id in self.raise_on_get_order:
            raise RuntimeError(f"boom on {clob_order_id}")
        if clob_order_id in self.error_clob_ids:
            return None
        return self.remote_orders.get(clob_order_id)

    async def lookup_order(self, order_id_or_hash: str) -> tuple[str, dict[str, Any] | None]:
        seq = self.lookup_sequence.get(order_id_or_hash)
        if seq:
            return seq.pop(0)
        if order_id_or_hash in self.error_clob_ids:
            return "ERROR", None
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


@pytest.mark.asyncio
async def test_p0_3_live_delayed_transitions_and_reconcile_loop_isolation(tmp_path: Path) -> None:
    assert_valid_transition("LIVE_DELAYED", "LIVE_OPEN")
    assert_valid_transition("LIVE_DELAYED", "CANCEL_PENDING")

    clock = VirtualClock(1000.0)
    ledger = AsyncLedger(db_path=tmp_path / "p0_3.db")
    await ledger.init()
    try:
        gw = _HardeningGateway()
        oms = OrderManagementSystem(clock=clock, ledger=ledger, gateway=gw)

        # Order 1: LIVE_DELAYED -> will later reconcile to LIVE_OPEN
        gw.submit_state = "LIVE_DELAYED"
        i1 = _make_intent(key="k_delay", token_id="y1", counter_token_id="n1")
        o1 = await oms.submit_intent(
            intent=i1,
            risk=RiskDecision(True, "OK", i1, Decimal("100"), Decimal("100")),
            allow_multi_same_side=False,
            wallet_cash_usdc=Decimal("100"),
        )
        assert o1.state == "LIVE_DELAYED" and o1.order_id is not None

        # Order 2: LIVE_OPEN -> will throw inside get_order during reconcile
        gw.submit_state = "LIVE_OPEN"
        i2 = _make_intent(key="k_bad", token_id="y2", counter_token_id="n2")
        o2 = await oms.submit_intent(
            intent=i2,
            risk=RiskDecision(True, "OK", i2, Decimal("100"), Decimal("100")),
            allow_multi_same_side=False,
            wallet_cash_usdc=Decimal("100"),
        )
        assert o2.state == "LIVE_OPEN" and o2.order_id is not None

        # Order 3: LIVE_OPEN -> will reconcile to FILLED
        i3 = _make_intent(key="k_good", token_id="y3", counter_token_id="n3")
        o3 = await oms.submit_intent(
            intent=i3,
            risk=RiskDecision(True, "OK", i3, Decimal("100"), Decimal("100")),
            allow_multi_same_side=False,
            wallet_cash_usdc=Decimal("100"),
        )
        assert o3.state == "LIVE_OPEN" and o3.order_id is not None

        gw.remote_orders["clob_1"]["status"] = "live"
        gw.raise_on_get_order.add("clob_2")
        gw.remote_orders["clob_3"]["status"] = "matched"
        gw.remote_orders["clob_3"]["size_matched"] = "10"

        buf_before = len(get_log_ring_buffer().recent(200))
        await oms.reconcile_open_orders()

        r1 = await ledger.get_order(o1.order_id)
        r3 = await ledger.get_order(o3.order_id)
        assert r1 is not None and r1["state"] == "LIVE_OPEN"
        assert r3 is not None and r3["state"] == "FILLED"
        recent = get_log_ring_buffer().recent(200)
        assert len(recent) > buf_before
        assert any(o2.order_id in e["message"] for e in recent)
    finally:
        await ledger.close()


@pytest.mark.asyncio
async def test_p0_4_oms_on_buy_fill_and_coordinator_concurrent_rpc_race(tmp_path: Path) -> None:
    # 1. Unit check: OMS invokes on_buy_fill on async/partial BUY fills, not SELL or 0-delta polls
    clock = VirtualClock(2000.0)
    ledger = AsyncLedger(db_path=tmp_path / "oms_cb.db")
    await ledger.init()
    try:
        debits: list[tuple[Decimal, float]] = []
        gw = _HardeningGateway()
        oms = OrderManagementSystem(
            clock=clock,
            ledger=ledger,
            gateway=gw,
            on_buy_fill=lambda amt, ts: debits.append((amt, ts)),
        )
        fs = FeeSchedule(fees_enabled=True, rate=Decimal("0.02"), exponent=1)
        i_buy = _make_intent(key="buy_part", shares=Decimal("10"), price=Decimal("0.50"))
        out = await oms.submit_intent(
            intent=i_buy,
            risk=RiskDecision(True, "OK", i_buy, Decimal("100"), Decimal("100")),
            allow_multi_same_side=False,
            fee_schedule=fs,
            wallet_cash_usdc=Decimal("100"),
        )
        assert out.order_id is not None
        assert debits == []

        # Partial fill of 4 shares -> deducts 4 * 0.50 + fee
        gw.remote_orders["clob_1"]["size_matched"] = "4"
        await oms.reconcile_open_orders(fee_map={"m1": fs})
        assert len(debits) == 1
        expected_4 = Decimal("2.00") + fs.total_fee_usdc(Decimal("4"), Decimal("0.50"), is_maker=False)
        assert debits[0][0] == expected_4

        # Idempotent poll at 4 shares -> no new debit
        await oms.reconcile_open_orders(fee_map={"m1": fs})
        assert len(debits) == 1

        # Remaining 6 shares fill -> deducts incremental 6 shares + fee
        gw.remote_orders["clob_1"]["size_matched"] = "10"
        gw.remote_orders["clob_1"]["status"] = "matched"
        await oms.reconcile_open_orders(fee_map={"m1": fs})
        assert len(debits) == 2
        expected_6 = Decimal("3.00") + fs.total_fee_usdc(Decimal("6"), Decimal("0.50"), is_maker=False)
        assert debits[1][0] == expected_6

        # SELL fill -> must NOT trigger on_buy_fill
        i_sell = _make_intent(key="sell_1", side="SELL", shares=Decimal("5"), price=Decimal("0.60"), order_kind="MARKET_IOC")
        gw.submit_state = "FILLED"
        await oms.submit_intent(
            intent=i_sell,
            risk=RiskDecision(True, "OK", i_sell, Decimal("100"), Decimal("100")),
            allow_multi_same_side=False,
            fee_schedule=fs,
            wallet_cash_usdc=Decimal("100"),
        )
        assert len(debits) == 2
    finally:
        await ledger.close()

    # 2. Coordinator RPC lag + in-flight debit preservation + transient failure fail-closed + no double debit
    t0 = 3_000_000.0
    clock2 = VirtualClock(t0)
    pk = Account.create().key.to_0x_hex()
    env = EnvSettings(
        _env_file=None,
        HOST="127.0.0.1",
        POLYMARKET_PRIVATE_KEY=SecretStr(pk),
        WEABOT_DATA_DIR=tmp_path / "coord_data",
        WEABOT_LOG_DIR=tmp_path / "coord_logs",
    )
    rt = RuntimeConfigStore(tmp_path / "coord_data" / "runtime_config.json")
    ss = StrategyStore(tmp_path / "coord_data" / "strategies.db")
    ld = AsyncLedger(db_path=tmp_path / "coord_data" / "live.db")
    await ss.init()
    await ld.init()
    coord = TradingCoordinator(env=env, runtime_store=rt, strategy_store=ss, ledger=ld, clock=clock2)
    gw2 = _HardeningGateway()
    coord.oms = OrderManagementSystem(
        clock=clock2,
        ledger=ld,
        gateway=gw2,
        on_buy_fill=coord._record_filled_buy_debit,
    )
    try:
        rpc_cash = Decimal("20.00")
        rpc_ok = True
        rpc_started = asyncio.Event()
        rpc_release = asyncio.Event()
        slow_mode = False

        async def _balances():
            nonlocal rpc_cash, rpc_ok
            if slow_mode:
                rpc_started.set()
                await rpc_release.wait()
            if not rpc_ok:
                return {"query_success": False, "usdc_total": Decimal("0"), "pol": Decimal("0")}
            return {"query_success": True, "usdc_total": rpc_cash, "pol": Decimal("1")}

        async def _pos_val():
            return {"query_success": True, "position_value_usdc": Decimal("0")}

        coord.clob.get_onchain_balances = _balances  # type: ignore[method-assign]
        coord.clob.get_remote_position_value = _pos_val  # type: ignore[method-assign]
        await coord.refresh_account_balances()
        assert coord._live_wallet_cash_usdc == Decimal("20.00")

        # Immediate BUY fill for $6.00 -> recorded ONCE (not doubled!)
        gw2.submit_state = "FILLED"
        ib1 = _make_intent(key="cb1", shares=Decimal("12"), price=Decimal("0.50"), order_kind="MARKET_IOC", created_ts=t0)
        out1 = await coord._submit_intent_and_sync_cash(
            intent=ib1,
            risk=RiskDecision(True, "OK", ib1, Decimal("100"), Decimal("100")),
            allow_multi_same_side=False,
        )
        assert out1.state == "FILLED"
        assert coord._live_wallet_cash_usdc == Decimal("14.00")
        assert len(coord._recent_filled_buy_debits) == 1

        # Transient RPC failure -> fail-closed None, but debits & last_rpc preserved!
        clock2.set_ts(t0 + 15.0)  # >12s, <35s TTL
        rpc_ok = False
        await coord.refresh_account_balances()
        assert coord._live_wallet_cash_usdc is None
        assert coord._last_rpc_wallet_cash_usdc == Decimal("20.00")
        assert len(coord._recent_filled_buy_debits) == 1

        # RPC recovers still lagging at $20.00 -> pending $6 debit STILL deducted (<35s TTL)
        rpc_ok = True
        await coord.refresh_account_balances()
        assert coord._live_wallet_cash_usdc == Decimal("14.00")

        # Now test in-flight BUY fill while RPC is querying confirmation of the earlier $6 drop
        slow_mode = True
        rpc_cash = Decimal("14.00")  # confirms the $6 fill from t0
        clock2.set_ts(t0 + 20.0)
        refresh_task = asyncio.create_task(coord.refresh_account_balances())
        await rpc_started.wait()

        # While RPC is in-flight, advance clock and book a new $4 async partial BUY fill
        clock2.set_ts(t0 + 21.0)
        gw2.submit_state = "LIVE_OPEN"
        ib2 = _make_intent(
            key="cb2",
            token_id="y21",
            counter_token_id="n21",
            shares=Decimal("8"),
            price=Decimal("0.50"),
            created_ts=t0 + 21.0,
        )
        out2 = await coord._submit_intent_and_sync_cash(
            intent=ib2,
            risk=RiskDecision(True, "OK", ib2, Decimal("100"), Decimal("100")),
            allow_multi_same_side=False,
        )
        assert out2.state == "LIVE_OPEN"
        gw2.remote_orders["clob_2"]["size_matched"] = "8"
        gw2.remote_orders["clob_2"]["status"] = "matched"
        await coord.oms.reconcile_open_orders()
        assert coord._live_wallet_cash_usdc == Decimal("10.00")

        # Release in-flight RPC (returning $14.00): must reconcile the $6 (ts <= rpc_start_ts)
        # and preserve the $4 in-flight debit (ts > rpc_start_ts) -> $10.00!
        rpc_release.set()
        await refresh_task
        assert coord._live_wallet_cash_usdc == Decimal("10.00")
        assert len(coord._recent_filled_buy_debits) == 1
        assert coord._recent_filled_buy_debits[0][1] == Decimal("4.00")
    finally:
        await coord.http_factory.close_all()
        await ld.close()
        await ss.close()


@pytest.mark.asyncio
async def test_p0_5_clob_not_canceled_and_oms_cancel_toctou_safety(tmp_path: Path) -> None:
    # 1. CLOB adapter cancel_orders checks not_canceled dict/list case-insensitively
    pk = Account.create().key.to_0x_hex()
    env = EnvSettings(
        _env_file=None,
        POLYMARKET_PRIVATE_KEY=SecretStr(pk),
        CLOB_API_KEY=SecretStr("k"),
        CLOB_API_SECRET=SecretStr("AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA="),
        CLOB_API_PASSPHRASE=SecretStr("p"),
    )
    hf = HttpClientFactory(env)
    signer = OrderSigner(env)
    clob = PolymarketClobAdapter(hf, env, signer)

    resp_payload: dict[str, Any] = {"canceled": [], "not_canceled": {"0xAbC": "matched"}}

    def _handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json=resp_payload)

    hf._clients["polymarket"] = httpx.AsyncClient(transport=httpx.MockTransport(_handler))
    try:
        assert await clob.cancel_orders(["0xabc"]) is False

        resp_payload = {"canceled": ["0xabc"], "not_canceled": ["0xABC"]}
        assert await clob.cancel_orders(["0xabc"]) is False

        resp_payload = {"canceled": ["0xabc"], "not_canceled": {}}
        assert await clob.cancel_orders(["0xabc"]) is True
    finally:
        await hf.close_all()

    # 2. OMS cancel_order: orphan guard, post-cancel TOCTOU fill capture, and ERROR -> RECONCILING
    clock = VirtualClock(1000.0)
    ledger = AsyncLedger(db_path=tmp_path / "p0_5.db")
    await ledger.init()
    try:
        debits: list[Decimal] = []
        gw = _HardeningGateway()
        oms = OrderManagementSystem(
            clock=clock,
            ledger=ledger,
            gateway=gw,
            on_buy_fill=lambda amt, _ts: debits.append(amt),
        )

        # Case A: Orphan RECONCILING without clob_id -> refuse blind cancel
        gw.submit_state = "RECONCILING"
        i_orph = _make_intent(key="orph_c", token_id="y_o", counter_token_id="n_o")
        out_orph = await oms.submit_intent(
            intent=i_orph,
            risk=RiskDecision(True, "OK", i_orph, Decimal("100"), Decimal("100")),
            allow_multi_same_side=False,
            wallet_cash_usdc=Decimal("100"),
        )
        assert out_orph.order_id is not None
        assert await oms.cancel_order(order_id=out_orph.order_id) is False
        r_orph = await ledger.get_order(out_orph.order_id)
        assert r_orph is not None and r_orph["state"] == "RECONCILING"

        # Case B: TOCTOU fill between pre-lookup (0 matched) and post-cancel lookup (5 matched)
        gw.submit_state = "LIVE_OPEN"
        i_toctou = _make_intent(key="toctou", token_id="y_t", counter_token_id="n_t", shares=Decimal("10"), price=Decimal("0.50"))
        out_t = await oms.submit_intent(
            intent=i_toctou,
            risk=RiskDecision(True, "OK", i_toctou, Decimal("100"), Decimal("100")),
            allow_multi_same_side=False,
            wallet_cash_usdc=Decimal("100"),
        )
        assert out_t.order_id is not None
        gw.lookup_sequence["clob_2"] = [
            ("FOUND", {"id": "clob_2", "status": "live", "size_matched": "0", "price": "0.50"}),
            ("FOUND", {"id": "clob_2", "status": "canceled", "size_matched": "5", "price": "0.50"}),
        ]
        ok_t = await oms.cancel_order(order_id=out_t.order_id)
        assert ok_t is True
        r_t = await ledger.get_order(out_t.order_id)
        assert r_t is not None and r_t["state"] == "FILLED"
        assert Decimal(r_t["shares_filled"]) == Decimal("5")
        assert debits == [Decimal("2.50")]

        # Case C: post-cancel lookup returns ERROR -> transition to RECONCILING, return False
        i_err = _make_intent(key="post_err", token_id="y_e", counter_token_id="n_e")
        out_e = await oms.submit_intent(
            intent=i_err,
            risk=RiskDecision(True, "OK", i_err, Decimal("100"), Decimal("100")),
            allow_multi_same_side=False,
            wallet_cash_usdc=Decimal("100"),
        )
        assert out_e.order_id is not None
        gw.lookup_sequence["clob_3"] = [
            ("FOUND", {"id": "clob_3", "status": "live", "size_matched": "0", "price": "0.50"}),
            ("ERROR", None),
        ]
        assert await oms.cancel_order(order_id=out_e.order_id) is False
        r_e = await ledger.get_order(out_e.order_id)
        assert r_e is not None and r_e["state"] == "RECONCILING"

        # Case D: cancel_all_orders with lookup ERROR -> stays in RECONCILING (never blind CANCELLED!)
        i_all = _make_intent(key="all_err", token_id="y_a", counter_token_id="n_a")
        out_a = await oms.submit_intent(
            intent=i_all,
            risk=RiskDecision(True, "OK", i_all, Decimal("100"), Decimal("100")),
            allow_multi_same_side=False,
            wallet_cash_usdc=Decimal("100"),
        )
        assert out_a.order_id is not None
        gw.error_clob_ids.add("clob_4")
        await oms.cancel_all_orders()
        r_a = await ledger.get_order(out_a.order_id)
        assert r_a is not None and r_a["state"] == "RECONCILING"
    finally:
        await ledger.close()


@pytest.mark.asyncio
async def test_p0_6_sqlite_wal_read_write_connection_separation(tmp_path: Path) -> None:
    ledger = AsyncLedger(db_path=tmp_path / "sep.db")
    store = StrategyStore(tmp_path / "strat.db")
    await ledger.init()
    await store.init()
    try:
        assert ledger._read_conn is not None and ledger._read_conn is not ledger._conn
        assert store._read_conn is not None and store._read_conn is not store._conn

        # Verify query_only=ON on both read connections
        with pytest.raises(sqlite3.OperationalError):
            await ledger._read_conn.execute("UPDATE account_state SET cash_usdc = '999' WHERE id = 1")
        with pytest.raises(sqlite3.OperationalError):
            await store._read_conn.execute("DELETE FROM strategies")

        # Exercise all 7 read-only ledger methods + StrategyStore reads concurrently with writes
        i1 = _make_intent(key="rw_1", order_kind="MARKET_IOC")
        res = await ledger.reserve_and_create_intent(
            intent=i1,
            order_hash="0xrw",
            chain_expiration_ts=0,
            local_deadline_ts=0.0,
            city_daily_cap=Decimal("100"),
            target_cap=Decimal("100"),
            allow_multi_strategy_same_side=False,
            wallet_cash_usdc=Decimal("100"),
            now_ts=1000.0,
        )
        assert res.accepted and res.order_id is not None
        await ledger.apply_fill(
            order_id=res.order_id,
            cumulative_filled_shares=Decimal("10"),
            fill_price=Decimal("0.50"),
            is_final=True,
            now_ts=1001.0,
        )

        acct, spend, orders, ord_one, open_pos, all_pos, fills = await asyncio.gather(
            ledger.get_account_summary(),
            ledger.get_city_daily_spend("2026-07-10", "London"),
            ledger.list_orders(),
            ledger.get_order(res.order_id),
            ledger.list_open_positions(),
            ledger.list_positions(),
            ledger.list_fills(),
        )
        assert Decimal(acct["reserved_usdc"]) == Decimal("0")
        assert spend == Decimal("5.00")
        assert len(orders) == 1 and ord_one is not None
        assert len(open_pos) == 1 and len(all_pos) == 1 and len(fills) == 1

        strats = await store.list_all()
        assert len(strats) >= 1
        assert await store.get(strats[0].id) is not None
    finally:
        await ledger.close()
        await store.close()
        assert ledger._read_conn is None and ledger._conn is None
        assert store._read_conn is None and store._conn is None


@pytest.mark.asyncio
async def test_p0_7_multi_strategy_sell_oversell_guard_and_spillover(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    ledger = AsyncLedger(db_path=tmp_path / "p0_7.db")
    await ledger.init()
    try:
        pos1 = OpenPositionView(
            position_id="pos_s1",
            city="London",
            station_local_date="2026-07-10",
            event_id="ev_lon",
            condition_id="c1",
            market_id="m1",
            market_question="20C",
            bucket_label="20C",
            token_id="tok_shared",
            counter_token_id="tok_no",
            outcome="YES",
            shares=Decimal("10"),
            avg_entry_price=Decimal("0.80"),
            cost_basis_usdc=Decimal("8.00"),
            neg_risk=True,
            tick_size=Decimal("0.01"),
            min_order_size=Decimal("5"),
            strategy_id="strat_a",
            opened_ts=100.0,
        )
        pos2 = OpenPositionView(
            position_id="pos_s2",
            city="London",
            station_local_date="2026-07-10",
            event_id="ev_lon",
            condition_id="c1",
            market_id="m1",
            market_question="20C",
            bucket_label="20C",
            token_id="tok_shared",
            counter_token_id="tok_no",
            outcome="YES",
            shares=Decimal("10"),
            avg_entry_price=Decimal("0.80"),
            cost_basis_usdc=Decimal("8.00"),
            neg_risk=True,
            tick_size=Decimal("0.01"),
            min_order_size=Decimal("5"),
            strategy_id="strat_b",
            opened_ts=200.0,
        )
        await ledger.seed_open_position_for_test(pos1)
        await ledger.seed_open_position_for_test(pos2)

        # Open SELL of 10 shares targeting pos_s1
        s1 = _make_intent(
            key="sell_p1",
            side="SELL",
            token_id="tok_shared",
            counter_token_id="tok_no",
            shares=Decimal("10"),
            price=Decimal("0.90"),
            position_id="pos_s1",
        )
        r1 = await ledger.reserve_and_create_intent(
            intent=s1,
            order_hash="0xs1",
            chain_expiration_ts=0,
            local_deadline_ts=0.0,
            city_daily_cap=Decimal("100"),
            target_cap=Decimal("100"),
            allow_multi_strategy_same_side=True,
            now_ts=300.0,
        )
        assert r1.accepted and r1.order_id is not None

        # Duplicate SELL targeting pos_s1 MUST be rejected (even though pos_s2 has 10 shares!)
        s1_dup = _make_intent(
            key="sell_p1_dup",
            side="SELL",
            token_id="tok_shared",
            counter_token_id="tok_no",
            shares=Decimal("10"),
            price=Decimal("0.90"),
            position_id="pos_s1",
        )
        r1_dup = await ledger.reserve_and_create_intent(
            intent=s1_dup,
            order_hash="0xs1_dup",
            chain_expiration_ts=0,
            local_deadline_ts=0.0,
            city_daily_cap=Decimal("100"),
            target_cap=Decimal("100"),
            allow_multi_strategy_same_side=True,
            now_ts=301.0,
        )
        assert not r1_dup.accepted
        assert "pos_s1" in r1_dup.reason

        # SELL targeting pos_s2 IS accepted
        s2 = _make_intent(
            key="sell_p2",
            side="SELL",
            token_id="tok_shared",
            counter_token_id="tok_no",
            shares=Decimal("10"),
            price=Decimal("0.90"),
            position_id="pos_s2",
        )
        r2 = await ledger.reserve_and_create_intent(
            intent=s2,
            order_hash="0xs2",
            chain_expiration_ts=0,
            local_deadline_ts=0.0,
            city_daily_cap=Decimal("100"),
            target_cap=Decimal("100"),
            allow_multi_strategy_same_side=True,
            now_ts=302.0,
        )
        assert r2.accepted and r2.order_id is not None

        # Spillover check: create a 12-share fill on an order hinting pos_s1 -> closes pos_s1 (10) and reduces pos_s2 by 2
        await ledger.cancel_order_atomic(order_id=r2.order_id, reason="free s2", now_ts=303.0)
        with caplog.at_level(logging.WARNING):
            await ledger.apply_fill(
                order_id=r1.order_id,
                cumulative_filled_shares=Decimal("12"),
                fill_price=Decimal("0.90"),
                is_final=True,
                now_ts=304.0,
            )
        open_after = await ledger.list_open_positions()
        assert len(open_after) == 1
        assert open_after[0].position_id == "pos_s2"
        assert open_after[0].shares == Decimal("8")
        assert any("spilling over FIFO" in rec.message for rec in caplog.records)
    finally:
        await ledger.close()


@pytest.mark.asyncio
async def test_p0_8_10_11_coordinator_events_snapshot_and_sentinel_fast_wiring(tmp_path: Path) -> None:
    t0 = datetime(2026, 7, 10, 18, 0, tzinfo=ZoneInfo("Europe/London")).timestamp()
    clock = VirtualClock(t0)
    pk = Account.create().key.to_0x_hex()
    env = EnvSettings(
        _env_file=None,
        HOST="127.0.0.1",
        POLYMARKET_PRIVATE_KEY=SecretStr(pk),
        WEABOT_DATA_DIR=tmp_path / "c_data",
        WEABOT_LOG_DIR=tmp_path / "c_logs",
    )
    rt = RuntimeConfigStore(tmp_path / "c_data" / "runtime_config.json")
    ss = StrategyStore(tmp_path / "c_data" / "strategies.db")
    ld = AsyncLedger(db_path=tmp_path / "c_data" / "live.db")
    await ss.init()
    await ld.init()
    coord = TradingCoordinator(env=env, runtime_store=rt, strategy_store=ss, ledger=ld, clock=clock)
    try:
        ev1 = _make_london_event("ev_1", date(2026, 7, 10))
        ev2 = _make_london_event("ev_2", date(2026, 7, 11))
        coord._events = [ev1]
        coord._events_by_id = {ev1.event_id: ev1}

        # Mutate self._events and self._events_by_id mid-cycle during refresh_account_balances()
        async def _mutating_balances():
            coord._events = [ev2]
            coord._events_by_id = {ev2.event_id: ev2}
            return {"query_success": True, "usdc_total": Decimal("50"), "pol": Decimal("1")}

        async def _pos_val():
            return {"query_success": True, "position_value_usdc": Decimal("0")}

        coord.clob.get_onchain_balances = _mutating_balances  # type: ignore[method-assign]
        coord.clob.get_remote_position_value = _pos_val  # type: ignore[method-assign]

        # Spy on fast_engine.sync_context and ai_sentinel get_assessment / clear_assessment
        sync_calls: list[dict[str, Any]] = []
        orig_sync = coord.fast_engine.sync_context

        def _spy_sync(**kwargs: Any):
            sync_calls.append(kwargs)
            # Strip truths_by_event only if underlying fast_engine hasn't accepted it yet
            if "truths_by_event" not in orig_sync.__code__.co_varnames:  # type: ignore[attr-defined]
                kwargs = {k: v for k, v in kwargs.items() if k != "truths_by_event"}
            return orig_sync(**kwargs)

        coord.fast_engine.sync_context = _spy_sync  # type: ignore[method-assign]

        get_calls: list[tuple[str, Any, Any]] = []
        clear_calls: list[tuple[str, Any]] = []

        def _fake_get_assessment(city: str, *, target_date: Any = None, now_ts: float | None = None):
            get_calls.append((city, target_date, now_ts))
            return None

        def _fake_clear_assessment(city: str, *, target_date: Any = None) -> None:
            clear_calls.append((city, target_date))

        coord.ai_sentinel.get_assessment = _fake_get_assessment  # type: ignore[method-assign]
        coord.ai_sentinel.clear_assessment = _fake_clear_assessment  # type: ignore[attr-defined]
        coord.ai_sentinel.effective_config = lambda: {"enabled": True}  # type: ignore[method-assign]

        # Cycle completes cleanly on ev1 snapshot without KeyError from mid-cycle mutation to ev2!
        await coord.run_strategy_cycle()
        assert len(sync_calls) == 1
        assert [e.event_id for e in sync_calls[0]["events"]] == ["ev_1"]
        assert any(c == ("London", date(2026, 7, 10), t0) for c in get_calls)

        # sync_weather_once clears stale assessment when weather is neither severe storm nor unstable
        coord.metar.refresh_stations = lambda *a, **kw: asyncio.sleep(0)  # type: ignore[method-assign]
        coord.open_meteo.refresh_stations = lambda *a, **kw: asyncio.sleep(0)  # type: ignore[method-assign]
        await coord.sync_weather_once()
        assert ("London", date(2026, 7, 11)) in clear_calls
    finally:
        await coord.http_factory.close_all()
        await ld.close()
        await ss.close()


@pytest.mark.asyncio
async def test_p0_cancel_all_parses_not_canceled_and_oms_blocks_non_terminal_remote_status(
    tmp_path: Path,
) -> None:
    # 1. PolymarketClobAdapter.cancel_all() parses not_canceled and malformed JSON fail-closed
    pk = Account.create().key.to_0x_hex()
    env = EnvSettings(
        _env_file=None,
        POLYMARKET_PRIVATE_KEY=SecretStr(pk),
        CLOB_API_KEY=SecretStr("k"),
        CLOB_API_SECRET=SecretStr("AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA="),
        CLOB_API_PASSPHRASE=SecretStr("p"),
    )
    hf = HttpClientFactory(env)
    signer = OrderSigner(env)
    clob = PolymarketClobAdapter(hf, env, signer)

    next_response = httpx.Response(200, json={"canceled": [], "not_canceled": {"0xabc": "live"}})

    def _handler(request: httpx.Request) -> httpx.Response:
        assert request.method == "DELETE"
        return next_response

    hf._clients["polymarket"] = httpx.AsyncClient(transport=httpx.MockTransport(_handler))
    try:
        assert await clob.cancel_all() is False

        next_response = httpx.Response(200, json={"canceled": ["0x1"], "not_canceled": ["0x2"]})
        assert await clob.cancel_all() is False

        next_response = httpx.Response(200, content=b"{invalid json")
        assert await clob.cancel_all() is False

        next_response = httpx.Response(200, json={"canceled": ["0x1"], "not_canceled": {}})
        assert await clob.cancel_all() is True

        next_response = httpx.Response(200, content=b"")
        assert await clob.cancel_all() is True
    finally:
        await hf.close_all()

    # 2. OMS.cancel_order() blocks finalization when post-cancel lookup returns non-terminal status
    clock = VirtualClock(1000.0)
    ledger = AsyncLedger(db_path=tmp_path / "p0_cancel_guard.db")
    await ledger.init()
    try:
        debits: list[Decimal] = []
        gw = _HardeningGateway()
        oms = OrderManagementSystem(
            clock=clock,
            ledger=ledger,
            gateway=gw,
            on_buy_fill=lambda amt, _ts: debits.append(amt),
        )

        # Case A: remote stays "live" with incremental partial fill (4 shares @ 0.50)
        i_live = _make_intent(
            key="cancel_still_live",
            token_id="y_l",
            counter_token_id="n_l",
            shares=Decimal("10"),
            price=Decimal("0.50"),
        )
        out_live = await oms.submit_intent(
            intent=i_live,
            risk=RiskDecision(True, "OK", i_live, Decimal("100"), Decimal("100")),
            allow_multi_same_side=False,
            wallet_cash_usdc=Decimal("100"),
        )
        assert out_live.order_id is not None
        gw.lookup_sequence["clob_1"] = [
            ("FOUND", {"id": "clob_1", "status": "live", "size_matched": "0", "price": "0.50"}),
            ("FOUND", {"id": "clob_1", "status": "live", "size_matched": "4", "price": "0.50"}),
        ]
        assert await oms.cancel_order(order_id=out_live.order_id) is False
        r_live = await ledger.get_order(out_live.order_id)
        assert r_live is not None and r_live["state"] == "PARTIALLY_FILLED"
        assert Decimal(r_live["shares_filled"]) == Decimal("4")
        assert Decimal(r_live["reserved_usdc"]) > Decimal("0")
        assert debits == [Decimal("2.00")]

        # Once remote later settles to "canceled", reconciliation finalizes cleanly
        gw.remote_orders["clob_1"] = {"id": "clob_1", "status": "canceled", "size_matched": "4", "price": "0.50"}
        await oms.reconcile_open_orders()
        r_live_done = await ledger.get_order(out_live.order_id)
        assert r_live_done is not None and r_live_done["state"] == "FILLED"
        assert Decimal(r_live_done["reserved_usdc"]) == Decimal("0")

        # Case B: remote returns "delayed" or empty status with 0 matched -> stays active, reserved_usdc intact
        for idx, bad_status in enumerate(("delayed", ""), start=1):
            i_act = _make_intent(
                key=f"cancel_nonterm_{idx}",
                token_id=f"y_nt_{idx}",
                counter_token_id=f"n_nt_{idx}",
                shares=Decimal("10"),
                price=Decimal("0.50"),
            )
            out_act = await oms.submit_intent(
                intent=i_act,
                risk=RiskDecision(True, "OK", i_act, Decimal("100"), Decimal("100")),
                allow_multi_same_side=False,
                wallet_cash_usdc=Decimal("100"),
            )
            assert out_act.order_id is not None
            cid = f"clob_{idx + 1}"
            gw.lookup_sequence[cid] = [
                ("FOUND", {"id": cid, "status": "live", "size_matched": "0", "price": "0.50"}),
                ("FOUND", {"id": cid, "status": bad_status, "size_matched": "0", "price": "0.50"}),
            ]
            assert await oms.cancel_order(order_id=out_act.order_id) is False
            r_act = await ledger.get_order(out_act.order_id)
            assert r_act is not None and r_act["state"] == "LIVE_OPEN"
            assert Decimal(r_act["reserved_usdc"]) == Decimal("5.00")
            # Mark canceled so next subtest has a clean open-order slate
            gw.remote_orders[cid] = {"id": cid, "status": "canceled", "size_matched": "0", "price": "0.50"}
        await oms.reconcile_open_orders()

        # 3. OMS.cancel_all_orders() handles mixed remote post-cancel statuses safely
        i_a = _make_intent(key="all_a", token_id="y_a1", counter_token_id="n_a1", shares=Decimal("10"), price=Decimal("0.50"))
        i_b = _make_intent(key="all_b", token_id="y_b1", counter_token_id="n_b1", shares=Decimal("10"), price=Decimal("0.50"))
        i_c = _make_intent(key="all_c", token_id="y_c1", counter_token_id="n_c1", shares=Decimal("10"), price=Decimal("0.50"))
        out_a = await oms.submit_intent(
            intent=i_a, risk=RiskDecision(True, "OK", i_a, Decimal("100"), Decimal("100")),
            allow_multi_same_side=False, wallet_cash_usdc=Decimal("100"),
        )
        out_b = await oms.submit_intent(
            intent=i_b, risk=RiskDecision(True, "OK", i_b, Decimal("100"), Decimal("100")),
            allow_multi_same_side=False, wallet_cash_usdc=Decimal("100"),
        )
        out_c = await oms.submit_intent(
            intent=i_c, risk=RiskDecision(True, "OK", i_c, Decimal("100"), Decimal("100")),
            allow_multi_same_side=False, wallet_cash_usdc=Decimal("100"),
        )
        assert out_a.order_id and out_b.order_id and out_c.order_id

        # Simulate cancel_all returning True while remote lookup sees:
        # clob_4 -> still "live" with partial fill 4
        # clob_5 -> "canceled" with 0 matched
        # clob_6 -> "matched" with 0 size_matched (must finalize as FILLED for full 10 shares, not CANCELLED)
        gw.lookup_sequence["clob_4"] = [("FOUND", {"id": "clob_4", "status": "live", "size_matched": "4", "price": "0.50"})]
        gw.lookup_sequence["clob_5"] = [("FOUND", {"id": "clob_5", "status": "canceled", "size_matched": "0", "price": "0.50"})]
        gw.lookup_sequence["clob_6"] = [("FOUND", {"id": "clob_6", "status": "matched", "size_matched": "0", "price": "0.50"})]

        cancelled_count = await oms.cancel_all_orders()
        assert cancelled_count == 2
        assert oms.last_cancel_all_remote_ok is False

        row_a = await ledger.get_order(out_a.order_id)
        row_b = await ledger.get_order(out_b.order_id)
        row_c = await ledger.get_order(out_c.order_id)
        assert row_a is not None and row_a["state"] == "PARTIALLY_FILLED"
        assert Decimal(row_a["shares_filled"]) == Decimal("4")
        assert Decimal(row_a["reserved_usdc"]) > Decimal("0")
        assert row_b is not None and row_b["state"] == "CANCELLED"
        assert Decimal(row_b["reserved_usdc"]) == Decimal("0")
        assert row_c is not None and row_c["state"] == "FILLED"
        assert Decimal(row_c["shares_filled"]) == Decimal("10")
        assert Decimal(row_c["reserved_usdc"]) == Decimal("0")
    finally:
        await ledger.close()
