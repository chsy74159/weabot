"""Tests for strategy_name snapshotting and enrichment across orders, positions, and fills."""

from __future__ import annotations

import json
from decimal import Decimal
from pathlib import Path

import httpx
import pytest

from weabot.api.app import create_app
from weabot.config import EnvSettings, RuntimeConfigStore
from weabot.domain.clock import VirtualClock
from weabot.domain.orders import OrderIntent
from weabot.engine.coordinator import TradingCoordinator
from weabot.persistence.ledger import AsyncLedger
from weabot.persistence.strategy_store import StrategyStore
from weabot.strategies.models import StrategyConfig


def _make_intent(
    *,
    key: str,
    strategy_id: str,
    strategy_type: str = "tail_market_taker",
    strategy_name: str = "",
    token_id: str = "tok_yes",
    counter_token_id: str = "tok_no",
    side: str = "BUY",
    position_id: str | None = None,
) -> OrderIntent:
    return OrderIntent(
        idempotency_key=key,
        strategy_id=strategy_id,
        strategy_type=strategy_type,
        strategy_name=strategy_name,
        city="NYC",
        station_local_date="2026-07-10",
        event_id="ev_1",
        condition_id="cond_1",
        market_id="mkt_1",
        market_question="NYC high temp?",
        bucket_label="85°F",
        token_id=token_id,
        counter_token_id=counter_token_id,
        outcome="YES",
        side=side,  # type: ignore[arg-type]
        order_kind="MARKET_IOC",
        limit_price=Decimal("0.98"),
        amount_usdc=Decimal("9.80"),
        shares=Decimal("10"),
        tick_size=Decimal("0.001"),
        min_order_size=Decimal("5"),
        neg_risk=False,
        post_only=False,
        reason="test order",
        position_id=position_id,
        created_ts=1700000000.0,
    )


@pytest.mark.asyncio
async def test_order_strategy_name_snapshot_and_fallback_enrichment(tmp_path: Path) -> None:
    env = EnvSettings(
        weabot_data_dir=tmp_path / "data",
        weabot_log_dir=tmp_path / "logs",
        weabot_api_token="",
    )
    runtime_store = RuntimeConfigStore(tmp_path / "data" / "runtime_config.json")
    strategy_store = StrategyStore(tmp_path / "data" / "strategies.db")
    ledger = AsyncLedger(db_path=tmp_path / "data" / "live.db")
    clock = VirtualClock(initial_ts=1700000100.0)

    await strategy_store.init()
    await ledger.init()
    try:
        # Create two custom strategy instances
        strat_live = StrategyConfig(
            id="strat_custom_live",
            name="纽约高温稳健吃单 #1",
            strategy_type="tail_market_taker",
        )
        strat_deleted = StrategyConfig(
            id="strat_custom_deleted",
            name="已删除的测试策略 A",
            strategy_type="tail_market_taker",
        )
        await strategy_store.upsert(strat_live)
        await strategy_store.upsert(strat_deleted)

        # 1) New order with strategy_name snapshot (survives later strategy deletion)
        res1 = await ledger.reserve_and_create_intent(
            intent=_make_intent(
                key="k_snap",
                strategy_id=strat_deleted.id,
                strategy_name=strat_deleted.name,
                token_id="tok_1",
                counter_token_id="tok_1_no",
            ),
            order_hash="h1",
            chain_expiration_ts=0,
            local_deadline_ts=0.0,
            city_daily_cap=Decimal("500"),
            target_cap=Decimal("500"),
            allow_multi_strategy_same_side=True,
            wallet_cash_usdc=Decimal("500"),
            now_ts=1700000010.0,
        )
        assert res1.accepted and res1.order_id is not None

        # Verify metadata_json persisted strategy_name
        raw_ord1 = await ledger.get_order(res1.order_id)
        assert raw_ord1 is not None
        assert json.loads(raw_ord1["metadata_json"])["strategy_name"] == "已删除的测试策略 A"

        # Fill it to create a position + fill record
        await ledger.apply_fill(
            order_id=res1.order_id,
            cumulative_filled_shares=Decimal("10"),
            fill_price=Decimal("0.98"),
            is_final=True,
            now_ts=1700000011.0,
        )

        # Delete strat_deleted from StrategyStore to ensure snapshot still resolves
        await strategy_store.delete(strat_deleted.id)

        # 2) Legacy order without strategy_name snapshot -> falls back to strategy_store
        res2 = await ledger.reserve_and_create_intent(
            intent=_make_intent(
                key="k_legacy",
                strategy_id=strat_live.id,
                strategy_name="",
                token_id="tok_2",
                counter_token_id="tok_2_no",
            ),
            order_hash="h2",
            chain_expiration_ts=0,
            local_deadline_ts=0.0,
            city_daily_cap=Decimal("500"),
            target_cap=Decimal("500"),
            allow_multi_strategy_same_side=True,
            wallet_cash_usdc=Decimal("500"),
            now_ts=1700000020.0,
        )
        assert res2.accepted and res2.order_id is not None

        # 3) Built-in manual_buy order without snapshot -> falls back to Chinese label
        res3 = await ledger.reserve_and_create_intent(
            intent=_make_intent(
                key="k_manual",
                strategy_id="manual_buy",
                strategy_type="manual_buy",
                strategy_name="",
                token_id="tok_3",
                counter_token_id="tok_3_no",
            ),
            order_hash="h3",
            chain_expiration_ts=0,
            local_deadline_ts=0.0,
            city_daily_cap=Decimal("500"),
            target_cap=Decimal("500"),
            allow_multi_strategy_same_side=True,
            wallet_cash_usdc=Decimal("500"),
            now_ts=1700000030.0,
        )
        assert res3.accepted and res3.order_id is not None

        coord = TradingCoordinator(
            env=env,
            runtime_store=runtime_store,
            strategy_store=strategy_store,
            ledger=ledger,
            clock=clock,
        )
        snap = await coord.get_dashboard_snapshot()

        by_id = {o["order_id"]: o for o in snap["recent_orders"]}
        assert by_id[res1.order_id]["strategy_name"] == "已删除的测试策略 A"
        assert by_id[res2.order_id]["strategy_name"] == "纽约高温稳健吃单 #1"
        assert by_id[res3.order_id]["strategy_name"] == "手动买入"

        open_by_id = {o["order_id"]: o for o in snap["open_orders"]}
        assert open_by_id[res2.order_id]["strategy_name"] == "纽约高温稳健吃单 #1"
        assert open_by_id[res3.order_id]["strategy_name"] == "手动买入"

        assert len(snap["positions"]) == 1
        assert snap["positions"][0]["strategy_name"] == "已删除的测试策略 A"

        assert len(snap["recent_fills"]) == 1
        assert snap["recent_fills"][0]["strategy_name"] == "已删除的测试策略 A"
        assert "order_metadata_json" not in snap["recent_fills"][0]
    finally:
        await ledger.close()
        await strategy_store.close()


@pytest.mark.asyncio
async def test_api_orders_and_positions_include_strategy_name(tmp_path: Path) -> None:
    env = EnvSettings(
        weabot_data_dir=tmp_path / "data",
        weabot_log_dir=tmp_path / "logs",
        weabot_api_token="tok_strat_test",
    )
    app = create_app(env=env, start_coordinator=False)
    headers = {"Authorization": "Bearer tok_strat_test"}

    async with app.router.lifespan_context(app):
        coord: TradingCoordinator = app.state.coordinator
        strat = StrategyConfig(
            id="strat_api_1",
            name="首尔低温排除策略",
            strategy_type="low_temp_no",
            min_price=Decimal("0.001"),
            max_price=Decimal("0.10"),
        )
        await coord.strategy_store.upsert(strat)
        res = await coord.ledger.reserve_and_create_intent(
            intent=_make_intent(
                key="k_api_1",
                strategy_id=strat.id,
                strategy_type=strat.strategy_type,
                strategy_name=strat.name,
            ),
            order_hash="h_api_1",
            chain_expiration_ts=0,
            local_deadline_ts=0.0,
            city_daily_cap=Decimal("500"),
            target_cap=Decimal("500"),
            allow_multi_strategy_same_side=True,
            wallet_cash_usdc=Decimal("500"),
            now_ts=1700000050.0,
        )
        assert res.accepted and res.order_id is not None
        await coord.ledger.apply_fill(
            order_id=res.order_id,
            cumulative_filled_shares=Decimal("10"),
            fill_price=Decimal("0.98"),
            is_final=True,
            now_ts=1700000051.0,
        )

        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
            r_orders = await client.get("/api/orders?limit=10", headers=headers)
            assert r_orders.status_code == 200
            orders = r_orders.json()["orders"]
            assert len(orders) == 1
            assert orders[0]["strategy_name"] == "首尔低温排除策略"

            r_pos = await client.get("/api/positions", headers=headers)
            assert r_pos.status_code == 200
            body = r_pos.json()
            assert body["positions"][0]["strategy_name"] == "首尔低温排除策略"
            assert body["fills"][0]["strategy_name"] == "首尔低温排除策略"
