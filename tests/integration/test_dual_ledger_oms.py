"""Integration tests for pure live SQLite WAL ledger, ExecutionGateway OMS, delayed reconciliation, and atomic refunds."""

import asyncio
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest

from weabot.adapters.polymarket_clob import ClobSubmitResult, map_clob_status_to_order_state
from weabot.domain.clock import VirtualClock
from weabot.domain.orders import OrderIntent, compute_gtd_chain_expiration
from weabot.engine.oms import OrderManagementSystem
from weabot.engine.risk_gate import RiskDecision
from weabot.persistence.ledger import AsyncLedger, LedgerCorruptionError


class _MockLiveGateway:
    is_ready = True

    def __init__(self) -> None:
        self.submit_calls = 0
        self.remote_status = "delayed"

    def prepare_order(self, intent: OrderIntent, *, chain_expiration_ts: int):
        return (
            {
                "order": {"side": intent.side, "expiration": str(chain_expiration_ts)},
                "owner": "k",
                "orderType": "FAK",
                "postOnly": False,
            },
            f"0xhash_{intent.idempotency_key}",
        )

    async def submit_order(
        self, prepared: Any, order_hash: str, *, intent: OrderIntent, is_limit: bool  # noqa: ARG002
    ) -> ClobSubmitResult:
        self.submit_calls += 1
        return ClobSubmitResult(
            mapped_state="LIVE_DELAYED",
            clob_order_id="clob_delayed_1",
            order_hash=order_hash,
            filled_shares=Decimal("0"),
            avg_fill_price=Decimal("0"),
            error_msg="",
            raw_status="delayed",
        )

    async def get_order(self, clob_order_id: str) -> dict[str, Any] | None:
        if clob_order_id != "clob_delayed_1":
            return None
        if self.remote_status == "matched":
            return {"status": "matched", "size_matched": "5.10", "price": "0.98"}
        return {"status": self.remote_status}

    async def cancel_orders(self, clob_order_ids: list[str]) -> bool:  # noqa: ARG002
        return True

    async def cancel_all(self) -> bool:
        return True


def _make_intent(
    *,
    key: str,
    strat: str = "strat_a",
    tok: str = "yes_tok",
    counter: str = "no_tok",
    outcome: str = "YES",
    amount: Decimal = Decimal("5"),
    local_date: str = "2026-10-20",
    order_kind: str = "MARKET_IOC",
    timeout: int = 0,
) -> OrderIntent:
    return OrderIntent(
        idempotency_key=key,
        strategy_id=strat,
        strategy_type="tail_market_taker",
        city="London",
        station_local_date=local_date,
        event_id="ev1",
        condition_id="cond1",
        market_id="m1",
        market_question="18°C",
        bucket_label="18°C",
        token_id=tok,
        counter_token_id=counter,
        outcome=outcome,  # type: ignore[arg-type]
        side="BUY",
        order_kind=order_kind,  # type: ignore[arg-type]
        limit_price=Decimal("0.98"),
        amount_usdc=amount,
        shares=Decimal("5.10"),
        tick_size=Decimal("0.01"),
        min_order_size=Decimal("5"),
        neg_risk=True,
        post_only=order_kind.startswith("LIMIT"),
        local_timeout_seconds=timeout,
    )


def test_gtd_chain_expiration_buffer_and_delayed_mapping() -> None:
    now = 1_700_000_000.0
    exp = compute_gtd_chain_expiration(now, local_timeout_seconds=30)
    assert exp - int(now) >= 90  # Polymarket requires > now + 60s

    state, err = map_clob_status_to_order_state({"status": "delayed", "orderID": "o1"}, is_limit=False)
    assert state == "LIVE_DELAYED"
    assert err == ""


@pytest.mark.asyncio
async def test_delayed_order_blocks_rebuy_and_reconciles_to_filled(tmp_path: Path) -> None:
    live = AsyncLedger(db_path=tmp_path / "live.db")
    await live.init()
    try:
        clock = VirtualClock(1_700_000_000.0)
        gateway = _MockLiveGateway()
        oms = OrderManagementSystem(clock=clock, ledger=live, gateway=gateway)

        # 1. Live trade returns status="delayed" -> stored as LIVE_DELAYED (NOT failed!)
        l_intent = _make_intent(key="l1")
        l_risk = RiskDecision(True, "OK", l_intent, Decimal("30"), Decimal("15"))
        l_out = await oms.submit_intent(
            intent=l_intent,
            risk=l_risk,
            allow_multi_same_side=False,
            wallet_cash_usdc=Decimal("100"),
        )
        assert l_out.accepted and l_out.state == "LIVE_DELAYED"
        assert gateway.submit_calls == 1
        assert (await live.get_account_summary())["reserved_usdc"] == "5"

        # 2. Attempting re-buy after 60s MUST be rejected while LIVE_DELAYED is open!
        clock.advance(65)
        l_rebuy = _make_intent(key="l2")
        l_rebuy_risk = RiskDecision(True, "OK", l_rebuy, Decimal("30"), Decimal("15"))
        rebuy_out = await oms.submit_intent(
            intent=l_rebuy,
            risk=l_rebuy_risk,
            allow_multi_same_side=False,
            wallet_cash_usdc=Decimal("100"),
        )
        assert not rebuy_out.accepted
        assert gateway.submit_calls == 1

        # 3. Reconciler detects remote matched -> transitions LIVE_DELAYED -> FILLED & creates position
        gateway.remote_status = "matched"
        await oms.reconcile_open_orders()
        orders = await live.list_orders()
        assert orders[0]["state"] == "FILLED"
        assert len(await live.list_open_positions()) == 1
    finally:
        await live.close()


@pytest.mark.asyncio
async def test_global_opposing_exclusion_and_single_refund_cancel(tmp_path: Path) -> None:
    live = AsyncLedger(db_path=tmp_path / "live.db")
    await live.init()
    try:
        # Strategy A places resting limit BUY YES (5 USDC)
        i_yes = _make_intent(key="yes1", strat="strat_a", order_kind="LIMIT_GTD", timeout=30)
        res_yes = await live.reserve_and_create_intent(
            intent=i_yes,
            order_hash="h1",
            chain_expiration_ts=1700000095,
            local_deadline_ts=1700000030.0,
            city_daily_cap=Decimal("30"),
            target_cap=Decimal("15"),
            allow_multi_strategy_same_side=True,
            wallet_cash_usdc=Decimal("100"),
            now_ts=1700000000.0,
        )
        assert res_yes.accepted and res_yes.order_id is not None

        # Strategy B tries to BUY NO on same market even with allow_multi_strategy_same_side=True -> BLOCKED!
        i_no = _make_intent(key="no1", strat="strat_b", tok="no_tok", counter="yes_tok", outcome="NO")
        res_no = await live.reserve_and_create_intent(
            intent=i_no,
            order_hash="h2",
            chain_expiration_ts=0,
            local_deadline_ts=0.0,
            city_daily_cap=Decimal("30"),
            target_cap=Decimal("15"),
            allow_multi_strategy_same_side=True,
            wallet_cash_usdc=Decimal("100"),
            now_ts=1700000001.0,
        )
        assert not res_no.accepted
        assert "Opposing" in res_no.reason

        # Concurrent cancel attempts on yes1 must release 5 USDC reservation exactly ONCE
        r1, r2 = await asyncio.gather(
            live.cancel_order_atomic(order_id=res_yes.order_id, reason="c1"),
            live.cancel_order_atomic(order_id=res_yes.order_id, reason="c2"),
        )
        assert (r1, r2).count(True) == 1
        acct = await live.get_account_summary()
        assert Decimal(acct["reserved_usdc"]) == Decimal("0")
        assert await live.get_city_daily_spend("2026-10-20", "London") == Decimal("0")
    finally:
        await live.close()


@pytest.mark.asyncio
async def test_corrupted_live_ledger_quarantines_and_raises(tmp_path: Path) -> None:
    db_path = tmp_path / "live.db"
    db_path.write_bytes(b"not a valid sqlite database")
    live = AsyncLedger(db_path=db_path)
    with pytest.raises(LedgerCorruptionError):
        await live.init()
    backups = list(tmp_path.glob("live.corrupted_*.bak"))
    assert len(backups) == 1
    assert not db_path.exists()
