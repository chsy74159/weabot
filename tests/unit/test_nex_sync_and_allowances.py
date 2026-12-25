"""Unit tests for NEX orderbook epoch/seq sync and ExchangeV3/pUSD allowance health checks."""

from __future__ import annotations

import asyncio
import json
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest

import weabot.adapters.polymarket_ws as ws_mod
from weabot.adapters.polymarket_clob import (
    EXCHANGE_V3_ADDR,
    MAX_UINT256,
    POSITION_MANAGER_V2_ADDR,
    OrderSigner,
    PolymarketClobAdapter,
)
from weabot.adapters.polymarket_ws import PolymarketWsAdapter
from weabot.config import EnvSettings, RuntimeConfigStore
from weabot.domain.clock import VirtualClock
from weabot.domain.orderbook import OrderBookHub
from weabot.engine.coordinator import TradingCoordinator
from weabot.persistence.ledger import AsyncLedger
from weabot.persistence.strategy_store import StrategyStore


def test_l2_orderbook_epoch_seq_continuity_gap_epoch_change_and_rest_race() -> None:
    hub = OrderBookHub()
    book = hub.get_or_create("tok_v2")

    # 1. Sequenced delta before any snapshot must NOT create partial ghost levels
    status_no_snap = book.apply_price_changes(
        [("BUY", Decimal("0.91"), Decimal("10"))],
        ts=100.0,
        epoch="ep-1",
        seq=5,
        server_ts_ms=1000,
    )
    assert status_no_snap == "NO_SNAPSHOT"
    assert not book.has_snapshot
    assert book.needs_resync is True
    assert book.bids == {}

    # 2. Authoritative WS book snapshot initializes (epoch, seq)
    applied = book.apply_snapshot(
        bids=[(Decimal("0.90"), Decimal("20"))],
        asks=[(Decimal("0.95"), Decimal("30"))],
        ts=101.0,
        epoch="ep-1",
        seq=10,
        server_ts_ms=2000,
    )
    assert applied is True
    assert book.has_snapshot is True
    assert book.needs_resync is False
    assert book.epoch == "ep-1"
    assert book.seq == 10

    # 3. Consecutive seq=11 applies cleanly
    assert (
        book.apply_price_changes(
            [("BUY", Decimal("0.92"), Decimal("15"))],
            ts=102.0,
            epoch="ep-1",
            seq=11,
            server_ts_ms=2100,
        )
        == "APPLIED"
    )
    assert book.seq == 11
    assert book.bids[Decimal("0.92")] == Decimal("15")

    # 4. Duplicate/stale seq <= 11 is dropped without mutating book
    assert (
        book.apply_price_changes(
            [("BUY", Decimal("0.92"), Decimal("0"))],
            ts=103.0,
            epoch="ep-1",
            seq=11,
            server_ts_ms=2100,
        )
        == "STALE"
    )
    assert book.bids[Decimal("0.92")] == Decimal("15")

    # 5. Stale REST snapshot (older server_ts_ms) must NOT overwrite live WS book
    stale_rest = book.apply_snapshot(
        bids=[(Decimal("0.50"), Decimal("5"))],
        asks=[(Decimal("0.99"), Decimal("5"))],
        ts=104.0,
        server_ts_ms=1500,
    )
    assert stale_rest is False
    assert book.bids[Decimal("0.92")] == Decimal("15")
    assert book.epoch == "ep-1"
    assert book.seq == 11

    # 6. Proactive REST refresh with identical levels refreshes updated_ts and preserves (epoch, seq)
    identical_rest = book.apply_snapshot(
        bids=[(Decimal("0.90"), Decimal("20")), (Decimal("0.92"), Decimal("15"))],
        asks=[(Decimal("0.95"), Decimal("30"))],
        ts=200.0,
        server_ts_ms=3000,
    )
    assert identical_rest is True
    assert book.updated_ts == 200.0
    assert book.epoch == "ep-1"
    assert book.seq == 11

    # Next seq=12 still applies cleanly after identical REST refresh
    assert (
        book.apply_price_changes(
            [("SELL", Decimal("0.94"), Decimal("25"))],
            ts=201.0,
            epoch="ep-1",
            seq=12,
            server_ts_ms=3100,
        )
        == "APPLIED"
    )
    assert book.seq == 12

    # 7. Sequence gap (12 -> 15) invalidates book (fail-closed)
    assert (
        book.apply_price_changes(
            [("BUY", Decimal("0.93"), Decimal("10"))],
            ts=202.0,
            epoch="ep-1",
            seq=15,
            server_ts_ms=3200,
        )
        == "GAP"
    )
    assert book.has_snapshot is False
    assert book.needs_resync is True
    assert book.bids == {} and book.asks == {}
    assert book.epoch is None and book.seq is None

    # 8. Recovery via fresh snapshot, then epoch change on delta triggers EPOCH_CHANGED
    assert (
        book.apply_snapshot(
            bids=[(Decimal("0.91"), Decimal("10"))],
            asks=[(Decimal("0.96"), Decimal("10"))],
            ts=203.0,
            epoch="ep-1",
            seq=20,
            server_ts_ms=3300,
        )
        is True
    )
    # Older same-epoch snapshot is rejected
    assert (
        book.apply_snapshot(
            bids=[(Decimal("0.10"), Decimal("1"))],
            asks=[(Decimal("0.99"), Decimal("1"))],
            ts=204.0,
            epoch="ep-1",
            seq=19,
            server_ts_ms=3250,
        )
        is False
    )
    assert book.seq == 20

    # Publisher epoch switch without a book snapshot -> invalidate & request resync
    assert (
        book.apply_price_changes(
            [("BUY", Decimal("0.91"), Decimal("50"))],
            ts=205.0,
            epoch="ep-2",
            seq=1,
            server_ts_ms=3400,
        )
        == "EPOCH_CHANGED"
    )
    assert book.has_snapshot is False
    assert book.needs_resync is True


@pytest.mark.asyncio
async def test_ws_adapter_nex_epoch_seq_handles_empty_hash_gap_and_resubscribe(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    hub = OrderBookHub()
    clock = VirtualClock(1_700_000_000.0)
    ticks: list[str] = []
    resyncs: list[tuple[str, str]] = []
    sent_raw: list[str] = []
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

    ws = PolymarketWsAdapter(
        hub,
        clock,
        on_book_tick=lambda tok: ticks.append(tok),
        on_book_resync=lambda tok, reason: resyncs.append((tok, reason)),
        resync_cooldown_seconds=5.0,
    )
    await ws.set_subscriptions(["tok_yes", "tok_no"])
    await ws.start()
    await asyncio.wait_for(connected.wait(), timeout=2.0)
    await asyncio.sleep(0.05)

    # Initial NEX book snapshot with empty hash + epoch/seq
    ws._handle_message(
        json.dumps(
            {
                "event_type": "book",
                "asset_id": "tok_yes",
                "epoch": "ep-aaa",
                "seq": 100,
                "timestamp": "1797924026818",
                "hash": "",
                "bids": [{"price": "0.90", "size": "20"}],
                "asks": [{"price": "0.95", "size": "15"}],
            }
        )
    )
    assert ticks == ["tok_yes"]

    # Multi-level price_change sharing the same seq=101 applies atomically
    ws._handle_message(
        json.dumps(
            {
                "event_type": "price_change",
                "timestamp": "1797924027058",
                "price_changes": [
                    {
                        "asset_id": "tok_yes",
                        "price": "0.91",
                        "size": "10",
                        "side": "BUY",
                        "hash": "",
                        "epoch": "ep-aaa",
                        "seq": 101,
                    },
                    {
                        "asset_id": "tok_yes",
                        "price": "0.94",
                        "size": "12",
                        "side": "SELL",
                        "hash": "",
                        "epoch": "ep-aaa",
                        "seq": 101,
                    },
                ],
            }
        )
    )
    book = hub.get("tok_yes")
    assert book is not None
    assert book.seq == 101
    assert book.bids[Decimal("0.91")] == Decimal("10")
    assert book.asks[Decimal("0.94")] == Decimal("12")
    assert len(ticks) == 2

    # Duplicate seq=101 is dropped as stale without firing tick
    ws._handle_message(
        json.dumps(
            {
                "event_type": "price_change",
                "timestamp": "1797924027058",
                "price_changes": [
                    {
                        "asset_id": "tok_yes",
                        "price": "0.91",
                        "size": "0",
                        "side": "BUY",
                        "hash": "",
                        "epoch": "ep-aaa",
                        "seq": 101,
                    }
                ],
            }
        )
    )
    assert ws.stale_drop_count == 1
    assert len(ticks) == 2
    assert book.bids[Decimal("0.91")] == Decimal("10")

    # Sequence gap (101 -> 104) invalidates book, calls on_book_resync, and bounces WS subscription
    ws._handle_message(
        json.dumps(
            {
                "event_type": "price_change",
                "timestamp": "1797924028000",
                "price_changes": [
                    {
                        "asset_id": "tok_yes",
                        "price": "0.92",
                        "size": "8",
                        "side": "BUY",
                        "hash": "",
                        "epoch": "ep-aaa",
                        "seq": 104,
                    }
                ],
            }
        )
    )
    await asyncio.sleep(0.05)

    assert ws.seq_gap_count == 1
    assert book.has_snapshot is False
    assert book.needs_resync is True
    assert resyncs == [("tok_yes", "GAP")]
    ops = [json.loads(r) for r in sent_raw[1:] if r != "PING"]
    assert any(p.get("operation") == "unsubscribe" and p.get("assets_ids") == ["tok_yes"] for p in ops)
    assert any(p.get("operation") == "subscribe" and p.get("assets_ids") == ["tok_yes"] for p in ops)

    await ws.stop()


class _FakeResp:
    def __init__(self, status_code: int, payload: Any):
        self.status_code = status_code
        self._payload = payload

    def json(self) -> Any:
        return self._payload


class _FakeRpcClient:
    def __init__(self, post_responses: dict[str, _FakeResp]):
        self._post_responses = post_responses

    async def post(self, url: str, json: Any = None, timeout: float = 6.0) -> _FakeResp:
        return self._post_responses[url]


class _FakeHttpFactory:
    def __init__(self, client: _FakeRpcClient):
        self._client = client

    def get(self, route: str) -> _FakeRpcClient:
        return self._client


@pytest.mark.asyncio
async def test_v2_allowance_health_healthy_and_unhealthy_cases() -> None:
    env = EnvSettings(
        _env_file=None,
        POLYGON_RPC_URLS="https://bad-rpc.local,https://good-rpc.local",
        POLYMARKET_FUNDER_ADDRESS="0xD7cB207CAE6C92993C9A5bC1F5c652EAaf9b3DE0",
    )
    signer = OrderSigner(env)

    max_hex = hex(MAX_UINT256)
    true_hex = "0x" + "0" * 63 + "1"
    false_hex = "0x" + "0" * 64

    # 1. Healthy: pUSD MAX + PositionManager setApprovalForAll=True
    healthy_client = _FakeRpcClient(
        {
            "https://bad-rpc.local": _FakeResp(500, {}),
            "https://good-rpc.local": _FakeResp(
                200,
                [
                    {"jsonrpc": "2.0", "id": 1, "result": max_hex},
                    {"jsonrpc": "2.0", "id": 2, "result": true_hex},
                    {"jsonrpc": "2.0", "id": 3, "result": max_hex},
                    {"jsonrpc": "2.0", "id": 4, "result": max_hex},
                ],
            ),
        }
    )
    adapter = PolymarketClobAdapter(_FakeHttpFactory(healthy_client), env, signer)  # type: ignore[arg-type]
    res_ok = await adapter.get_v2_allowance_health()
    assert res_ok["query_success"] is True
    assert res_ok["healthy"] is True
    assert res_ok["pusd_allowance_v3_is_max"] is True
    assert res_ok["pusd_allowance_v3_display"] == "MAX"
    assert res_ok["v2_position_approved_v3"] is True
    assert res_ok["exchange_v3"] == EXCHANGE_V3_ADDR
    assert res_ok["position_manager_v2"] == POSITION_MANAGER_V2_ADDR
    assert res_ok["issues"] == []

    # 2. Unhealthy: limited pUSD allowance (500.00) + missing PositionManager sell approval
    unhealthy_client = _FakeRpcClient(
        {
            "https://bad-rpc.local": _FakeResp(500, {}),
            "https://good-rpc.local": _FakeResp(
                200,
                [
                    {"jsonrpc": "2.0", "id": 1, "result": hex(500_000_000)},
                    {"jsonrpc": "2.0", "id": 2, "result": false_hex},
                    {"jsonrpc": "2.0", "id": 3, "result": max_hex},
                    {"jsonrpc": "2.0", "id": 4, "result": max_hex},
                ],
            ),
        }
    )
    adapter_bad = PolymarketClobAdapter(_FakeHttpFactory(unhealthy_client), env, signer)  # type: ignore[arg-type]
    res_bad = await adapter_bad.get_v2_allowance_health()
    assert res_bad["query_success"] is True
    assert res_bad["healthy"] is False
    assert res_bad["pusd_allowance_v3_is_max"] is False
    assert res_bad["pusd_allowance_v3_display"] == "500.00"
    assert res_bad["v2_position_approved_v3"] is False
    assert len(res_bad["issues"]) == 2
    assert any("12/29" in msg for msg in res_bad["issues"])
    assert any("setApprovalForAll" in msg for msg in res_bad["issues"])


@pytest.mark.asyncio
async def test_coordinator_exposes_allowance_health_and_clears_fast_history_on_resync(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    env = EnvSettings(
        _env_file=None,
        WEABOT_DATA_DIR=tmp_path / "data",
        WEABOT_LOG_DIR=tmp_path / "logs",
        POLYMARKET_PRIVATE_KEY="0x" + "11" * 32,
        POLYMARKET_FUNDER_ADDRESS="0xD7cB207CAE6C92993C9A5bC1F5c652EAaf9b3DE0",
    )
    rt = RuntimeConfigStore(tmp_path / "data" / "runtime_config.json")
    ss = StrategyStore(tmp_path / "data" / "strategies.db")
    ledger = AsyncLedger(db_path=tmp_path / "data" / "live.db")
    clock = VirtualClock(1_700_000_000.0)
    await ss.init()
    await ledger.init()

    coord = TradingCoordinator(
        env=env,
        runtime_store=rt,
        strategy_store=ss,
        ledger=ledger,
        clock=clock,
    )
    try:
        async def _fake_allowance() -> dict[str, Any]:
            return {
                "query_success": True,
                "healthy": False,
                "wallet_address": coord.signer.maker_address,
                "exchange_v3": EXCHANGE_V3_ADDR,
                "position_manager_v2": POSITION_MANAGER_V2_ADDR,
                "pusd_allowance_v3_is_max": False,
                "pusd_allowance_v3_display": "100.00",
                "v2_position_approved_v3": True,
                "pusd_allowance_ctf_is_max": True,
                "pusd_allowance_negrisk_is_max": True,
                "issues": ["pUSD 对 ExchangeV3 当前授权额度为 100.00（非最大额度 uint256.max），12/29 后买单将被拒单"],
            }

        monkeypatch.setattr(coord.clob, "get_v2_allowance_health", _fake_allowance)
        await coord.refresh_allowance_health(force=True)
        snap = await coord.get_dashboard_snapshot()
        assert snap["allowance_health"] is not None
        assert snap["allowance_health"]["healthy"] is False
        assert snap["clob_ws_seq_gaps"] == 0
        assert snap["clob_ws_epoch_changes"] == 0

        # Seed fast_engine history and verify _on_ws_book_resync clears it & refreshes book
        coord.fast_engine._detector.record("tok_x", price=Decimal("0.95"), now_ts=1_700_000_000.0)
        assert coord.fast_engine._detector.get_window_max("tok_x", 1_700_000_001.0, 10.0) == Decimal("0.95")

        refreshed: list[str] = []

        async def _fake_get_book(tok: str) -> tuple[list[tuple[Decimal, Decimal]], list[tuple[Decimal, Decimal]]]:
            refreshed.append(tok)
            return ([(Decimal("0.90"), Decimal("10"))], [(Decimal("0.95"), Decimal("10"))])

        monkeypatch.setattr(coord.clob, "get_orderbook", _fake_get_book)
        coord._on_ws_book_resync("tok_x", "GAP")
        await asyncio.sleep(0.05)

        assert coord.fast_engine._detector.get_window_max("tok_x", 1_700_000_001.0, 10.0) is None
        assert refreshed == ["tok_x"]
        assert coord.book_hub.get("tok_x") is not None
        assert coord.book_hub.get("tok_x").has_snapshot is True  # type: ignore[union-attr]
    finally:
        await coord.shutdown()


@pytest.mark.asyncio
async def test_gamma_all_endpoints_fail_retains_cached_events_and_tokens(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from datetime import date

    from weabot.adapters.polymarket_gamma import PolymarketGammaAdapter
    from weabot.domain.fees import FeeSchedule
    from weabot.domain.models import MarketOutcomeSpec, WeatherEventSpec
    from weabot.domain.partition import MarketBucketInput, validate_event_partition
    from weabot.domain.stations import SettlementRuleVerifier, resolve_station

    class _Always503Client:
        async def get(self, url: str, timeout: float = 12.0) -> _FakeResp:
            return _FakeResp(503, {"error": "maintenance"})

    gamma = PolymarketGammaAdapter(_FakeHttpFactory(_Always503Client()))  # type: ignore[arg-type]
    empty = await gamma.fetch_events()
    assert empty == []
    assert gamma.last_fetch_ok is False
    assert gamma.last_fetch_succeeded_endpoints == 0

    env = EnvSettings(
        _env_file=None,
        WEABOT_DATA_DIR=tmp_path / "data",
        WEABOT_LOG_DIR=tmp_path / "logs",
    )
    rt = RuntimeConfigStore(tmp_path / "data" / "runtime_config.json")
    ss = StrategyStore(tmp_path / "data" / "strategies.db")
    ledger = AsyncLedger(db_path=tmp_path / "data" / "live.db")
    await ss.init()
    await ledger.init()

    coord = TradingCoordinator(
        env=env,
        runtime_store=rt,
        strategy_store=ss,
        ledger=ledger,
        clock=VirtualClock(1_700_000_000.0),
    )
    try:
        st = resolve_station("London")
        assert st is not None
        ver = SettlementRuleVerifier.verify("London", st.resolution_url)
        part = validate_event_partition(
            [
                MarketBucketInput("m1", "10°C or below", "10°C or below", "1001", "1002"),
                MarketBucketInput("m2", "11°C or higher", "11°C or higher", "1003", "1004"),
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
                protocol_version="v2",
            )
            for b in part.buckets
        )
        ev = WeatherEventSpec(
            event_id="ev_keep",
            slug="ev_keep",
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
            protocol_version="v2",
        )
        coord._events = [ev]
        coord._events_by_id = {ev.event_id: ev}
        coord.signer.register_token_exchange_version("1001", 3)
        coord.book_hub.get_or_create("1001").apply_snapshot(
            [(Decimal("0.90"), Decimal("10"))], [(Decimal("0.95"), Decimal("10"))], 1_700_000_000.0
        )

        # Simulate Gamma outage during NEX maintenance
        coord.gamma = gamma
        await coord.sync_catalog_once()

        # Existing events, signer version cache, and orderbook must be preserved intact!
        assert [e.event_id for e in coord._events] == ["ev_keep"]
        assert "ev_keep" in coord._events_by_id
        assert coord.signer._token_exchange_version.get("1001") == 3
        assert coord.book_hub.get("1001") is not None
        assert coord.book_hub.get("1001").has_snapshot is True  # type: ignore[union-attr]
    finally:
        await coord.shutdown()


@pytest.mark.asyncio
async def test_nex_maintenance_window_blocks_auto_buy_and_cancels_resting_maker_orders(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from datetime import datetime, timezone

    from weabot.config import RuntimeSettings
    from weabot.domain.orders import OrderIntent
    from weabot.engine.risk_gate import PreTradeRiskGate, evaluate_nex_maintenance_window
    from weabot.strategies.models import StrategyConfig

    s_off = RuntimeSettings(nex_maintenance_guard_enabled=False)
    ts_1505 = datetime(2026, 12, 22, 15, 5, tzinfo=timezone.utc).timestamp()
    assert evaluate_nex_maintenance_window(ts_1505, s_off) == (False, "")

    s_on = RuntimeSettings(
        nex_maintenance_guard_enabled=True,
        nex_maintenance_utc_hour=15,
        nex_maintenance_utc_minute=0,
        nex_maintenance_pre_cancel_minutes=5,
        nex_maintenance_duration_minutes=60,
    )
    assert evaluate_nex_maintenance_window(
        datetime(2026, 12, 22, 14, 54, tzinfo=timezone.utc).timestamp(), s_on
    )[0] is False
    assert evaluate_nex_maintenance_window(
        datetime(2026, 12, 22, 14, 55, tzinfo=timezone.utc).timestamp(), s_on
    )[0] is True
    assert evaluate_nex_maintenance_window(ts_1505, s_on)[0] is True
    assert evaluate_nex_maintenance_window(
        datetime(2026, 12, 22, 16, 0, tzinfo=timezone.utc).timestamp(), s_on
    )[0] is False

    # Midnight UTC wrap-around (23:55 - 00:30 UTC)
    s_wrap = RuntimeSettings(
        nex_maintenance_guard_enabled=True,
        nex_maintenance_utc_hour=0,
        nex_maintenance_utc_minute=0,
        nex_maintenance_pre_cancel_minutes=5,
        nex_maintenance_duration_minutes=30,
    )
    assert evaluate_nex_maintenance_window(
        datetime(2026, 12, 22, 23, 57, tzinfo=timezone.utc).timestamp(), s_wrap
    )[0] is True
    assert evaluate_nex_maintenance_window(
        datetime(2026, 12, 23, 0, 15, tzinfo=timezone.utc).timestamp(), s_wrap
    )[0] is True
    assert evaluate_nex_maintenance_window(
        datetime(2026, 12, 23, 0, 31, tzinfo=timezone.utc).timestamp(), s_wrap
    )[0] is False

    # RiskGate blocks auto BUY during maintenance, allows SELL and manual BUY
    gate = PreTradeRiskGate()
    base_intent = OrderIntent(
        idempotency_key="maint_1",
        strategy_id="s1",
        strategy_type="tail_market_taker",
        city="London",
        station_local_date="2026-12-22",
        event_id="e1",
        condition_id="c1",
        market_id="m1",
        market_question="q",
        bucket_label="10C",
        token_id="t1",
        counter_token_id="t2",
        outcome="YES",
        side="BUY",
        order_kind="MARKET_IOC",
        limit_price=Decimal("0.98"),
        amount_usdc=Decimal("5.00"),
        shares=Decimal("5.10"),
        tick_size=Decimal("0.01"),
        min_order_size=Decimal("5"),
        neg_risk=True,
        post_only=False,
        created_ts=ts_1505,
    )
    dec_auto_buy = gate.evaluate(
        intent=base_intent,
        event=None,
        truth=None,
        settings=s_on,
        bot_running=True,
        emergency_halted=False,
        is_manual=False,
    )
    assert dec_auto_buy.approved is False
    assert "NEX 每日维护窗口" in dec_auto_buy.reason

    sell_intent = OrderIntent(**{**base_intent.__dict__, "side": "SELL"})
    dec_sell = gate.evaluate(
        intent=sell_intent,
        event=None,
        truth=None,
        settings=s_on,
        bot_running=True,
        emergency_halted=False,
        is_manual=False,
    )
    assert dec_sell.approved is True

    # Resting tail_limit_maker BUY order is cancelled automatically at 14:55 UTC
    env = EnvSettings(
        _env_file=None,
        WEABOT_DATA_DIR=tmp_path / "data",
        WEABOT_LOG_DIR=tmp_path / "logs",
    )
    rt = RuntimeConfigStore(tmp_path / "data" / "runtime_config.json", initial=s_on)
    ss = StrategyStore(tmp_path / "data" / "strategies.db")
    ledger = AsyncLedger(db_path=tmp_path / "data" / "live.db")
    await ss.init()
    await ledger.init()
    ts_1456 = datetime(2026, 12, 22, 14, 56, tzinfo=timezone.utc).timestamp()
    coord = TradingCoordinator(
        env=env,
        runtime_store=rt,
        strategy_store=ss,
        ledger=ledger,
        clock=VirtualClock(ts_1456),
    )
    coord.bot_running = True
    try:
        maker_intent = OrderIntent(
            **{
                **base_intent.__dict__,
                "idempotency_key": "maker_maint_1",
                "strategy_id": "strat_maker",
                "strategy_type": "tail_limit_maker",
                "order_kind": "LIMIT_GTD",
                "post_only": True,
                "local_timeout_seconds": 600,
                "created_ts": ts_1456 - 60,
            }
        )
        res = await ledger.reserve_and_create_intent(
            intent=maker_intent,
            order_hash="0xmaker1",
            chain_expiration_ts=int(ts_1456 + 600),
            local_deadline_ts=ts_1456 + 500,
            city_daily_cap=Decimal("50"),
            target_cap=Decimal("50"),
            allow_multi_strategy_same_side=False,
            wallet_cash_usdc=Decimal("100"),
            now_ts=ts_1456 - 60,
        )
        assert res.accepted and res.order_id is not None
        await ledger.mark_order_submitted(
            order_id=res.order_id,
            new_state="LIVE_OPEN",
            clob_order_id="clob_m1",
            now_ts=ts_1456 - 59,
        )

        cancelled_ids: list[str] = []

        async def _fake_cancel(*, order_id: str, reason: str = "", fee_schedule: Any = None) -> bool:
            cancelled_ids.append(order_id)
            return True

        monkeypatch.setattr(coord.oms, "cancel_order", _fake_cancel)
        strat = StrategyConfig(id="strat_maker", name="Maker", strategy_type="tail_limit_maker", enabled=True)
        await coord._manage_open_limit_orders(
            strategies_by_id={"strat_maker": strat},
            settings=s_on,
            now_ts=ts_1456,
        )
        assert cancelled_ids == [res.order_id]
    finally:
        await coord.shutdown()


@pytest.mark.asyncio
async def test_ledger_persists_protocol_version_across_restart_and_v2_enforces_pusd_balance(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import sqlite3

    from weabot.domain.orders import OrderIntent
    from weabot.engine.risk_gate import RiskDecision

    db_path = tmp_path / "data" / "live.db"
    db_path.parent.mkdir(parents=True, exist_ok=True)

    # Simulate legacy v1 SQLite DB lacking protocol_version columns to verify migration v2
    raw_conn = sqlite3.connect(db_path)
    raw_conn.executescript(
        """
        CREATE TABLE schema_migrations (version INTEGER PRIMARY KEY, applied_ts REAL NOT NULL);
        INSERT INTO schema_migrations VALUES (1, 1.0);
        CREATE TABLE account_state (id INTEGER PRIMARY KEY CHECK (id = 1), cash_usdc TEXT NOT NULL, reserved_usdc TEXT NOT NULL, realized_pnl_usdc TEXT NOT NULL, updated_ts REAL NOT NULL);
        INSERT INTO account_state VALUES (1, '0', '0', '0', 1.0);
        CREATE TABLE orders (
            order_id TEXT PRIMARY KEY, idempotency_key TEXT NOT NULL UNIQUE, clob_order_id TEXT,
            order_hash TEXT NOT NULL, strategy_id TEXT NOT NULL, strategy_type TEXT NOT NULL,
            city TEXT NOT NULL, station_local_date TEXT NOT NULL, event_id TEXT NOT NULL,
            condition_id TEXT NOT NULL, market_id TEXT NOT NULL, market_question TEXT NOT NULL,
            bucket_label TEXT NOT NULL, token_id TEXT NOT NULL, counter_token_id TEXT NOT NULL,
            outcome TEXT NOT NULL, side TEXT NOT NULL, order_kind TEXT NOT NULL,
            limit_price TEXT NOT NULL, amount_usdc TEXT NOT NULL, reserved_usdc TEXT NOT NULL,
            shares_requested TEXT NOT NULL, shares_filled TEXT NOT NULL, avg_fill_price TEXT NOT NULL,
            fee_usdc TEXT NOT NULL, state TEXT NOT NULL, neg_risk INTEGER NOT NULL,
            post_only INTEGER NOT NULL, chain_expiration_ts INTEGER NOT NULL, local_deadline_ts REAL NOT NULL,
            position_id TEXT, reason TEXT NOT NULL, error_msg TEXT NOT NULL, tick_size TEXT NOT NULL,
            min_order_size TEXT NOT NULL, metadata_json TEXT NOT NULL, created_ts REAL NOT NULL, updated_ts REAL NOT NULL
        );
        CREATE TABLE fills (
            fill_id TEXT PRIMARY KEY, order_id TEXT NOT NULL, token_id TEXT NOT NULL, side TEXT NOT NULL,
            shares TEXT NOT NULL, price TEXT NOT NULL, usdc_amount TEXT NOT NULL, fee_usdc TEXT NOT NULL, ts REAL NOT NULL
        );
        CREATE TABLE positions (
            position_id TEXT PRIMARY KEY, city TEXT NOT NULL, station_local_date TEXT NOT NULL,
            event_id TEXT NOT NULL, condition_id TEXT NOT NULL, market_id TEXT NOT NULL,
            market_question TEXT NOT NULL, bucket_label TEXT NOT NULL, token_id TEXT NOT NULL,
            counter_token_id TEXT NOT NULL, outcome TEXT NOT NULL, shares TEXT NOT NULL,
            avg_entry_price TEXT NOT NULL, cost_basis_usdc TEXT NOT NULL, realized_pnl_usdc TEXT NOT NULL,
            status TEXT NOT NULL, neg_risk INTEGER NOT NULL, tick_size TEXT NOT NULL,
            min_order_size TEXT NOT NULL, strategy_id TEXT NOT NULL, opened_ts REAL NOT NULL, closed_ts REAL
        );
        CREATE TABLE daily_city_spend (
            station_local_date TEXT NOT NULL, city TEXT NOT NULL, spent_usdc TEXT NOT NULL,
            PRIMARY KEY (station_local_date, city)
        );
        """
    )
    raw_conn.commit()
    raw_conn.close()

    ledger = AsyncLedger(db_path=db_path)
    await ledger.init()

    # Use non-sequential token IDs (diff != 1) to prove persisted protocol_version beats heuristic!
    v2_intent = OrderIntent(
        idempotency_key="v2_persist_1",
        strategy_id="s1",
        strategy_type="tail_market_taker",
        city="London",
        station_local_date="2026-12-22",
        event_id="ev_v2",
        condition_id="c1",
        market_id="m1",
        market_question="q",
        bucket_label="10C",
        token_id="9000010",
        counter_token_id="9000099",
        outcome="YES",
        side="BUY",
        order_kind="MARKET_IOC",
        limit_price=Decimal("0.98"),
        amount_usdc=Decimal("5.00"),
        shares=Decimal("5.10"),
        tick_size=Decimal("0.01"),
        min_order_size=Decimal("5"),
        neg_risk=True,
        post_only=False,
        created_ts=1_700_000_000.0,
        metadata={"protocol_version": "v2", "exchange_version": "3"},
    )
    res = await ledger.reserve_and_create_intent(
        intent=v2_intent,
        order_hash="0xv2order",
        chain_expiration_ts=0,
        local_deadline_ts=0.0,
        city_daily_cap=Decimal("50"),
        target_cap=Decimal("50"),
        allow_multi_strategy_same_side=False,
        wallet_cash_usdc=Decimal("100"),
        now_ts=1_700_000_000.0,
    )
    assert res.accepted and res.order_id is not None
    await ledger.apply_fill(
        order_id=res.order_id,
        cumulative_filled_shares=Decimal("5.10"),
        fill_price=Decimal("0.98"),
        is_final=True,
        now_ts=1_700_000_001.0,
    )
    positions = await ledger.list_open_positions()
    assert len(positions) == 1
    assert positions[0].protocol_version == "v2"
    await ledger.close()

    # Restart coordinator against migrated DB: startup registers exchange_version=3 before Gamma sync
    env = EnvSettings(
        _env_file=None,
        WEABOT_DATA_DIR=tmp_path / "data",
        WEABOT_LOG_DIR=tmp_path / "logs",
        POLYMARKET_PRIVATE_KEY="0x" + "11" * 32,
        POLYMARKET_FUNDER_ADDRESS="0xD7cB207CAE6C92993C9A5bC1F5c652EAaf9b3DE0",
    )
    rt = RuntimeConfigStore(tmp_path / "data" / "runtime_config.json")
    ss = StrategyStore(tmp_path / "data" / "strategies.db")
    ledger2 = AsyncLedger(db_path=db_path)
    coord = TradingCoordinator(
        env=env,
        runtime_store=rt,
        strategy_store=ss,
        ledger=ledger2,
        clock=VirtualClock(1_700_000_100.0),
    )
    try:
        await ss.init()
        await ledger2.init()
        open_pos = await ledger2.list_open_positions()
        coord._register_persisted_protocol_versions(open_pos, [])
        sell_v2 = OrderIntent(
            **{
                **v2_intent.__dict__,
                "idempotency_key": "v2_sell_restart",
                "side": "SELL",
                "metadata": {},
            }
        )
        # Non-sequential token IDs still resolve to ExchangeV3 (3) via persisted protocol_version!
        assert coord.signer._resolve_exchange_version(sell_v2) == 3

        # Now verify strict pUSD balance enforcement on V2 BUY vs V1 BUY:
        # Wallet has $2 pUSD + $100 USDC.e (usdc_collateral=$102)
        async def _fake_bal() -> dict[str, Any]:
            return {
                "query_success": True,
                "pusd": Decimal("2.00"),
                "usdc_e": Decimal("100.00"),
                "usdc_native": Decimal("0"),
                "usdc_collateral": Decimal("102.00"),
                "usdc_total": Decimal("102.00"),
                "pol": Decimal("0.1"),
            }

        async def _fake_pos_val() -> dict[str, Any]:
            return {"query_success": True, "position_value_usdc": Decimal("0")}

        async def _fake_allow() -> dict[str, Any]:
            return {"query_success": True, "healthy": True, "issues": []}

        monkeypatch.setattr(coord.clob, "get_onchain_balances", _fake_bal)
        monkeypatch.setattr(coord.clob, "get_remote_position_value", _fake_pos_val)
        monkeypatch.setattr(coord.clob, "get_v2_allowance_health", _fake_allow)
        await coord.refresh_account_balances()
        assert coord._live_wallet_cash_usdc == Decimal("102.00")
        assert coord._live_wallet_pusd_usdc == Decimal("2.00")

        v2_buy = OrderIntent(
            **{
                **v2_intent.__dict__,
                "idempotency_key": "v2_buy_needs_5_pusd",
                "token_id": "8000010",
                "counter_token_id": "8000011",
                "metadata": {"protocol_version": "v2"},
            }
        )
        risk_ok = RiskDecision(True, "APPROVED", v2_buy, Decimal("50"), Decimal("50"))
        outcome_v2 = await coord._submit_intent_and_sync_cash(
            intent=v2_buy,
            risk=risk_ok,
            allow_multi_same_side=False,
        )
        assert outcome_v2.accepted is False
        assert outcome_v2.state == "REJECTED_RISK"
        assert "2.00" in outcome_v2.message or "Insufficient" in outcome_v2.message or "余额" in outcome_v2.message
    finally:
        await coord.shutdown()


@pytest.mark.asyncio
async def test_review_fixes_no_snapshot_grace_rest_race_allowance_blip_and_log_placement(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    import logging

    # 1. Early NO_SNAPSHOT within grace window must NOT bounce WS subscribe; after grace it does
    hub = OrderBookHub()
    clock = VirtualClock(1_700_000_000.0)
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
    ws = PolymarketWsAdapter(
        hub,
        clock,
        on_book_resync=lambda tok, reason: resyncs.append((tok, reason)),
        resync_cooldown_seconds=3.0,
        no_snapshot_grace_seconds=3.0,
    )
    await ws.set_subscriptions(["tok_fresh"])
    await ws.start()
    await asyncio.wait_for(connected.wait(), timeout=2.0)
    await asyncio.sleep(0.05)

    # 1s after subscribe -> early delta dropped fail-closed without bouncing subscription
    clock.advance(1.0)
    ws._handle_message(
        json.dumps(
            {
                "event_type": "price_change",
                "timestamp": "1797924027000",
                "price_changes": [
                    {
                        "asset_id": "tok_fresh",
                        "price": "0.91",
                        "size": "10",
                        "side": "BUY",
                        "epoch": "ep-1",
                        "seq": 50,
                    }
                ],
            }
        )
    )
    await asyncio.sleep(0.05)
    assert resyncs == []
    assert len(sent_raw) == 1  # only initial type=market frame
    assert hub.get("tok_fresh") is not None
    assert hub.get("tok_fresh").bids == {}  # type: ignore[union-attr]

    # After 3s grace (at +4s) -> NO_SNAPSHOT triggers resync
    clock.advance(3.0)
    ws._handle_message(
        json.dumps(
            {
                "event_type": "price_change",
                "timestamp": "1797924030000",
                "price_changes": [
                    {
                        "asset_id": "tok_fresh",
                        "price": "0.91",
                        "size": "10",
                        "side": "BUY",
                        "epoch": "ep-1",
                        "seq": 51,
                    }
                ],
            }
        )
    )
    await asyncio.sleep(0.05)
    assert resyncs == [("tok_fresh", "NO_SNAPSHOT")]
    await ws.stop()

    # 2. In-flight REST hydration must NOT clobber live WS (epoch, seq) book;
    #    RPC blip must NOT wipe confirmed unhealthy allowance alert;
    #    FastReaction log placement verified
    env = EnvSettings(
        _env_file=None,
        WEABOT_DATA_DIR=tmp_path / "data",
        WEABOT_LOG_DIR=tmp_path / "logs",
        POLYMARKET_PRIVATE_KEY="0x" + "11" * 32,
        POLYMARKET_FUNDER_ADDRESS="0xD7cB207CAE6C92993C9A5bC1F5c652EAaf9b3DE0",
    )
    rt = RuntimeConfigStore(tmp_path / "data" / "runtime_config.json")
    ss = StrategyStore(tmp_path / "data" / "strategies.db")
    ledger = AsyncLedger(db_path=tmp_path / "data" / "live.db")
    c_clock = VirtualClock(1_700_000_000.0)
    await ss.init()
    await ledger.init()
    coord = TradingCoordinator(
        env=env,
        runtime_store=rt,
        strategy_store=ss,
        ledger=ledger,
        clock=c_clock,
    )
    try:
        # 2a. Slow REST hydration arrives AFTER WS already populated (epoch, seq)
        async def _slow_rest(tok: str) -> tuple[list[tuple[Decimal, Decimal]], list[tuple[Decimal, Decimal]]]:
            # Simulate WS authoritative book arriving while REST HTTP request is in flight
            coord.book_hub.get_or_create(tok).apply_snapshot(
                [(Decimal("0.92"), Decimal("20"))],
                [(Decimal("0.94"), Decimal("20"))],
                c_clock.now_ts(),
                epoch="ep-live",
                seq=500,
                server_ts_ms=5000,
            )
            return ([(Decimal("0.50"), Decimal("5"))], [(Decimal("0.99"), Decimal("5"))])

        monkeypatch.setattr(coord.clob, "get_orderbook", _slow_rest)
        await coord._hydrate_missing_orderbooks(["tok_race"])
        bk = coord.book_hub.get("tok_race")
        assert bk is not None
        assert bk.epoch == "ep-live"
        assert bk.seq == 500
        assert Decimal("0.92") in bk.bids
        assert Decimal("0.50") not in bk.bids

        # 2b. Transient RPC failure preserves previously confirmed unhealthy allowance state
        calls = iter(
            [
                {
                    "query_success": True,
                    "healthy": False,
                    "wallet_address": coord.signer.maker_address,
                    "exchange_v3": EXCHANGE_V3_ADDR,
                    "position_manager_v2": POSITION_MANAGER_V2_ADDR,
                    "pusd_allowance_v3_is_max": False,
                    "pusd_allowance_v3_display": "50.00",
                    "v2_position_approved_v3": True,
                    "pusd_allowance_ctf_is_max": True,
                    "pusd_allowance_negrisk_is_max": True,
                    "issues": ["pUSD 非最大额度"],
                },
                {
                    "query_success": False,
                    "healthy": False,
                    "issues": ["RPC 不可用"],
                },
            ]
        )

        async def _seq_allow() -> dict[str, Any]:
            return next(calls)

        monkeypatch.setattr(coord.clob, "get_v2_allowance_health", _seq_allow)
        await coord.refresh_allowance_health(force=True)
        assert coord._allowance_health is not None
        assert coord._allowance_health["query_success"] is True
        assert coord._allowance_health["healthy"] is False

        c_clock.advance(70.0)
        await coord.refresh_allowance_health(force=False)
        # Active unhealthy banner must stay intact across transient RPC blip
        assert coord._allowance_health["query_success"] is True
        assert coord._allowance_health["healthy"] is False
        assert coord._last_allowance_query_ok is False

        # 2c. FastReactionEngine log placement
        with caplog.at_level(logging.INFO, logger="FastReactionEngine"):
            caplog.clear()
            coord.fast_engine.clear_token_history("tok_race")
            assert not any("WS 重连" in r.message for r in caplog.records)
            coord.fast_engine.reset_on_ws_reconnect()
            assert any("WS 重连" in r.message for r in caplog.records)
    finally:
        await coord.shutdown()


@pytest.mark.asyncio
async def test_v1_v2_collateral_isolation_reflow_and_backfill(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from datetime import date

    from weabot.config import RuntimeSettings
    from weabot.domain.fees import FeeSchedule
    from weabot.domain.models import MarketOutcomeSpec, WeatherEventSpec
    from weabot.domain.orders import OrderIntent
    from weabot.domain.partition import MarketBucketInput, validate_event_partition
    from weabot.domain.stations import SettlementRuleVerifier, resolve_station
    from weabot.engine.risk_gate import RiskDecision

    env = EnvSettings(
        _env_file=None,
        WEABOT_DATA_DIR=tmp_path / "data",
        WEABOT_LOG_DIR=tmp_path / "logs",
        POLYMARKET_PRIVATE_KEY="0x" + "11" * 32,
        POLYMARKET_FUNDER_ADDRESS="0xD7cB207CAE6C92993C9A5bC1F5c652EAaf9b3DE0",
    )
    rt = RuntimeConfigStore(
        tmp_path / "data" / "runtime_config.json",
        initial=RuntimeSettings(
            reflow_enabled=True,
            reflow_trigger_mode="low_balance",
            reflow_low_balance_threshold=Decimal("20"),
            reflow_target_price=Decimal("0.99"),
        ),
    )
    ss = StrategyStore(tmp_path / "data" / "strategies.db")
    ledger = AsyncLedger(db_path=tmp_path / "data" / "live.db")
    clock = VirtualClock(1_700_000_000.0)
    await ss.init()
    await ledger.init()

    coord = TradingCoordinator(
        env=env,
        runtime_store=rt,
        strategy_store=ss,
        ledger=ledger,
        clock=clock,
    )
    try:
        # Wallet has $100 USDC.e + $10 pUSD = $110 total collateral
        async def _bal_1() -> dict[str, Any]:
            return {
                "query_success": True,
                "pusd": Decimal("10.00"),
                "usdc_e": Decimal("100.00"),
                "usdc_native": Decimal("0"),
                "usdc_collateral": Decimal("110.00"),
                "usdc_total": Decimal("110.00"),
                "pol": Decimal("0.5"),
            }

        async def _pos_val() -> dict[str, Any]:
            return {"query_success": True, "position_value_usdc": Decimal("0")}

        async def _allow_ok() -> dict[str, Any]:
            return {"query_success": True, "healthy": True, "issues": []}

        monkeypatch.setattr(coord.clob, "get_onchain_balances", _bal_1)
        monkeypatch.setattr(coord.clob, "get_remote_position_value", _pos_val)
        monkeypatch.setattr(coord.clob, "get_v2_allowance_health", _allow_ok)
        await coord.refresh_account_balances()
        assert coord._live_wallet_cash_usdc == Decimal("110.00")
        assert coord._live_wallet_pusd_usdc == Decimal("10.00")

        # 1. V1 BUY fill must deduct total cash_usdc WITHOUT falsely locking pUSD!
        coord._record_filled_buy_debit(Decimal("25.00"), clock.now_ts(), protocol_version="v1")
        assert coord._live_wallet_cash_usdc == Decimal("85.00")
        assert coord._live_wallet_pusd_usdc == Decimal("10.00")
        assert coord._recent_filled_pusd_buy_debits == []

        # Subsequent RPC poll confirms USDC.e dropped to $75 -> total=$85, pUSD stays $10
        async def _bal_2() -> dict[str, Any]:
            return {
                "query_success": True,
                "pusd": Decimal("10.00"),
                "usdc_e": Decimal("75.00"),
                "usdc_native": Decimal("0"),
                "usdc_collateral": Decimal("85.00"),
                "usdc_total": Decimal("85.00"),
                "pol": Decimal("0.5"),
            }

        monkeypatch.setattr(coord.clob, "get_onchain_balances", _bal_2)
        await coord.refresh_account_balances()
        assert coord._live_wallet_cash_usdc == Decimal("85.00")
        assert coord._live_wallet_pusd_usdc == Decimal("10.00")

        # 2. V1 resting LIMIT_GTD BUY reserving $15 must NOT block a $5 V2 BUY (pUSD=$10),
        #    and account_state.cash_usdc stays total collateral ($110) — not overwritten to $10!
        async def _bal_reset() -> dict[str, Any]:
            return {
                "query_success": True,
                "pusd": Decimal("10.00"),
                "usdc_e": Decimal("100.00"),
                "usdc_native": Decimal("0"),
                "usdc_collateral": Decimal("110.00"),
                "usdc_total": Decimal("110.00"),
                "pol": Decimal("0.5"),
            }

        monkeypatch.setattr(coord.clob, "get_onchain_balances", _bal_reset)
        await coord.refresh_account_balances()

        v1_open = OrderIntent(
            idempotency_key="v1_rest_15",
            strategy_id="s_v1",
            strategy_type="tail_limit_maker",
            city="London",
            station_local_date="2026-12-22",
            event_id="ev_v1",
            condition_id="c_v1",
            market_id="m_v1",
            market_question="q",
            bucket_label="10C",
            token_id="1000010",
            counter_token_id="1000099",
            outcome="YES",
            side="BUY",
            order_kind="LIMIT_GTD",
            limit_price=Decimal("0.90"),
            amount_usdc=Decimal("15.00"),
            shares=Decimal("16.66"),
            tick_size=Decimal("0.01"),
            min_order_size=Decimal("5"),
            neg_risk=True,
            post_only=True,
            created_ts=clock.now_ts(),
            metadata={"protocol_version": "v1", "exchange_version": "2"},
        )
        r_v1 = await ledger.reserve_and_create_intent(
            intent=v1_open,
            order_hash="0xv1rest",
            chain_expiration_ts=int(clock.now_ts() + 600),
            local_deadline_ts=clock.now_ts() + 500,
            city_daily_cap=Decimal("100"),
            target_cap=Decimal("100"),
            allow_multi_strategy_same_side=False,
            wallet_cash_usdc=coord._live_wallet_cash_usdc,
            now_ts=clock.now_ts(),
        )
        assert r_v1.accepted and r_v1.order_id is not None
        await ledger.mark_order_submitted(
            order_id=r_v1.order_id, new_state="LIVE_OPEN", clob_order_id="clob_v1", now_ts=clock.now_ts()
        )

        v2_ok = OrderIntent(
            **{
                **v1_open.__dict__,
                "idempotency_key": "v2_buy_5",
                "event_id": "ev_v2",
                "market_id": "m_v2",
                "token_id": "2000010",
                "counter_token_id": "2000011",
                "amount_usdc": Decimal("5.00"),
                "shares": Decimal("5.55"),
                "metadata": {"protocol_version": "v2", "exchange_version": "3"},
            }
        )
        r_v2_1 = await ledger.reserve_and_create_intent(
            intent=v2_ok,
            order_hash="0xv2_1",
            chain_expiration_ts=int(clock.now_ts() + 600),
            local_deadline_ts=clock.now_ts() + 500,
            city_daily_cap=Decimal("100"),
            target_cap=Decimal("100"),
            allow_multi_strategy_same_side=False,
            wallet_cash_usdc=coord._live_wallet_cash_usdc,
            wallet_pusd_usdc=coord._live_wallet_pusd_usdc,
            now_ts=clock.now_ts(),
        )
        assert r_v2_1.accepted and r_v2_1.order_id is not None
        acct = await ledger.get_account_summary()
        assert Decimal(acct["cash_usdc"]) == Decimal("110.00")

        # Second V2 BUY for $6 MUST be rejected (pUSD $10 - V2 reserved $5 = $5 < $6)
        v2_over = OrderIntent(
            **{
                **v2_ok.__dict__,
                "idempotency_key": "v2_buy_6_over",
                "token_id": "3000010",
                "counter_token_id": "3000011",
                "amount_usdc": Decimal("6.00"),
                "shares": Decimal("6.66"),
            }
        )
        out_over = await coord._submit_intent_and_sync_cash(
            intent=v2_over,
            risk=RiskDecision(True, "APPROVED", v2_over, Decimal("100"), Decimal("100")),
            allow_multi_same_side=False,
        )
        assert out_over.accepted is False
        assert "pUSD" in out_over.message

        # Dashboard reports available_pusd_usdc = 10 - 5 = 5.00
        snap = await coord.get_dashboard_snapshot()
        assert snap["account"]["available_pusd_usdc"] == "5.00"

        # 3. Low-balance reflow triggers when pUSD=$2 < $20 on V2 market despite USDC.e=$100
        st = resolve_station("London")
        assert st is not None
        ver = SettlementRuleVerifier.verify("London", st.resolution_url)
        part = validate_event_partition(
            [
                MarketBucketInput("m_reflow", "10°C or below", "10°C or below", "4001", "4002"),
                MarketBucketInput("m_other", "11°C or higher", "11°C or higher", "4003", "4004"),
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
                protocol_version="v2",
            )
            for b in part.buckets
        )
        ev_v2 = WeatherEventSpec(
            event_id="ev_reflow_v2",
            slug="ev_reflow_v2",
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
            protocol_version="v2",
        )
        coord._events = [ev_v2]
        coord._events_by_id = {ev_v2.event_id: ev_v2}
        coord._live_wallet_cash_usdc = Decimal("102.00")
        coord._live_wallet_pusd_usdc = Decimal("2.00")
        coord.book_hub.register_pair("4001", "4002")
        coord.book_hub.get_or_create("4001").apply_snapshot(
            [(Decimal("0.995"), Decimal("20"))], [(Decimal("0.999"), Decimal("20"))], clock.now_ts()
        )
        # Seed a legacy position with empty protocol_version and verify backfill_protocol_versions
        from weabot.domain.models import OpenPositionView

        await ledger.seed_open_position_for_test(
            OpenPositionView(
                position_id="pos_legacy",
                city="London",
                station_local_date="2026-12-22",
                event_id="ev_reflow_v2",
                condition_id="c_m_reflow",
                market_id="m_reflow",
                market_question="q",
                bucket_label="10°C or below",
                token_id="4001",
                counter_token_id="4002",
                outcome="YES",
                shares=Decimal("10"),
                avg_entry_price=Decimal("0.95"),
                cost_basis_usdc=Decimal("9.50"),
                neg_risk=True,
                tick_size=Decimal("0.01"),
                min_order_size=Decimal("5"),
                strategy_id="s1",
                opened_ts=clock.now_ts(),
                protocol_version="",
            )
        )
        updated = await ledger.backfill_protocol_versions({"m_reflow": "v2"})
        assert updated == 1
        pos_after = await ledger.list_open_positions()
        assert pos_after[0].protocol_version == "v2"

        seen_reflow_cash: list[Decimal | None] = []
        orig_check = coord.reflow_engine.check_and_build_intents

        async def _spy_reflow(**kwargs: Any) -> Any:
            seen_reflow_cash.append(kwargs.get("wallet_cash_usdc"))
            return await orig_check(**kwargs)

        monkeypatch.setattr(coord.reflow_engine, "check_and_build_intents", _spy_reflow)
        await coord.run_reflow(force=False)
        assert seen_reflow_cash == [Decimal("2.00")]
    finally:
        await coord.shutdown()


@pytest.mark.asyncio
async def test_orderbook_no_blind_anchor_cross_epoch_guard_and_half_dirty_pair(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    hub = OrderBookHub()
    hub.register_pair("y_tok", "n_tok")
    y_book = hub.get_or_create("y_tok")
    n_book = hub.get_or_create("n_tok")

    # 1. Unsequenced REST snapshot followed by sequenced WS delta must fail closed (NO_SNAPSHOT)
    #    instead of blindly anchoring seq=105, so a later WS book snapshot (seq=104) applies cleanly.
    assert y_book.apply_snapshot(
        bids=[(Decimal("0.80"), Decimal("10"))],
        asks=[(Decimal("0.85"), Decimal("10"))],
        ts=100.0,
    )
    assert (
        y_book.apply_price_changes(
            [("BUY", Decimal("0.81"), Decimal("5"))],
            ts=101.0,
            epoch="ep-1",
            seq=105,
            server_ts_ms=5000,
        )
        == "NO_SNAPSHOT"
    )
    assert y_book.has_snapshot is False
    assert y_book.needs_resync is True
    assert (
        y_book.apply_snapshot(
            bids=[(Decimal("0.82"), Decimal("12"))],
            asks=[(Decimal("0.84"), Decimal("12"))],
            ts=102.0,
            epoch="ep-1",
            seq=104,
            server_ts_ms=4900,
        )
        is True
    )
    assert y_book.seq == 104

    # 2. Cross-epoch stale snapshot (older server_ts_ms) is rejected
    assert (
        y_book.apply_snapshot(
            bids=[(Decimal("0.83"), Decimal("12"))],
            asks=[(Decimal("0.84"), Decimal("12"))],
            ts=103.0,
            epoch="ep-2",
            seq=1,
            server_ts_ms=6000,
        )
        is True
    )
    assert (
        y_book.apply_snapshot(
            bids=[(Decimal("0.10"), Decimal("1"))],
            asks=[(Decimal("0.99"), Decimal("1"))],
            ts=104.0,
            epoch="ep-1",
            seq=999,
            server_ts_ms=5500,
        )
        is False
    )
    assert y_book.epoch == "ep-2"
    assert y_book.seq == 1

    # 3. Half-dirty binary pair fails closed in top_of_book / effective_bids / effective_asks
    assert n_book.apply_snapshot(
        bids=[(Decimal("0.16"), Decimal("10"))],
        asks=[(Decimal("0.18"), Decimal("10"))],
        ts=104.0,
        epoch="ep-2",
        seq=1,
        server_ts_ms=6000,
    )
    assert hub.top_of_book("y_tok") is not None
    y_book.invalidate(needs_resync=True)
    assert hub.top_of_book("y_tok") is None
    assert hub.top_of_book("n_tok") is None
    assert hub.effective_bids("n_tok") == []
    assert hub.effective_asks("n_tok") == []
    assert (
        y_book.apply_snapshot(
            bids=[(Decimal("0.83"), Decimal("12"))],
            asks=[(Decimal("0.84"), Decimal("12"))],
            ts=105.0,
            epoch="ep-2",
            seq=2,
            server_ts_ms=6100,
        )
        is True
    )
    assert hub.top_of_book("n_tok") is not None

    # 4. _force_refresh_single_book must NOT clobber a fresh live WS (epoch, seq) book
    env = EnvSettings(
        _env_file=None,
        WEABOT_DATA_DIR=tmp_path / "data",
        WEABOT_LOG_DIR=tmp_path / "logs",
    )
    rt = RuntimeConfigStore(tmp_path / "data" / "runtime_config.json")
    ss = StrategyStore(tmp_path / "data" / "strategies.db")
    ledger = AsyncLedger(db_path=tmp_path / "data" / "live.db")
    c_clock = VirtualClock(1_700_000_000.0)
    await ss.init()
    await ledger.init()
    coord = TradingCoordinator(
        env=env,
        runtime_store=rt,
        strategy_store=ss,
        ledger=ledger,
        clock=c_clock,
    )
    try:
        async def _slow_force_rest(tok: str) -> tuple[list[tuple[Decimal, Decimal]], list[tuple[Decimal, Decimal]]]:
            coord.book_hub.get_or_create(tok).apply_snapshot(
                [(Decimal("0.91"), Decimal("30"))],
                [(Decimal("0.93"), Decimal("30"))],
                c_clock.now_ts(),
                epoch="ep-force",
                seq=77,
                server_ts_ms=7000,
            )
            return ([(Decimal("0.40"), Decimal("5"))], [(Decimal("0.99"), Decimal("5"))])

        monkeypatch.setattr(coord.clob, "get_orderbook", _slow_force_rest)
        await coord._force_refresh_single_book("tok_force")
        bk = coord.book_hub.get("tok_force")
        assert bk is not None
        assert bk.epoch == "ep-force"
        assert bk.seq == 77
        assert Decimal("0.91") in bk.bids
        assert Decimal("0.40") not in bk.bids
    finally:
        await coord.shutdown()


@pytest.mark.asyncio
async def test_gamma_partial_outage_resubscribe_grace_and_allowance_rpc_failure_log(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from datetime import date

    from weabot.adapters.polymarket_gamma import PolymarketGammaAdapter
    from weabot.domain.fees import FeeSchedule
    from weabot.domain.models import MarketOutcomeSpec, WeatherEventSpec
    from weabot.domain.partition import MarketBucketInput, validate_event_partition
    from weabot.domain.stations import SettlementRuleVerifier, resolve_station
    from weabot.logging_utils import get_log_ring_buffer

    # 1. Gamma partial failure (3x 503 + 1x 200 []) sets last_fetch_ok=True, last_fetch_all_ok=False
    class _PartialClient:
        def __init__(self) -> None:
            self.calls = 0

        async def get(self, url: str, timeout: float = 12.0) -> _FakeResp:
            self.calls += 1
            if "weather" in url:
                return _FakeResp(200, [])
            return _FakeResp(503, {"error": "maintenance"})

    gamma = PolymarketGammaAdapter(_FakeHttpFactory(_PartialClient()))  # type: ignore[arg-type]
    assert await gamma.fetch_events() == []
    assert gamma.last_fetch_ok is True
    assert gamma.last_fetch_all_ok is False
    assert gamma.last_fetch_succeeded_endpoints == 1
    assert gamma.last_fetch_total_endpoints == 4

    # 2. _resubscribe_token refreshes _subscribed_at_ts so slow snapshot doesn't re-bounce inside grace window
    hub = OrderBookHub()
    ws_clock = VirtualClock(1_700_000_000.0)
    sent: list[str] = []

    class _FakeWs:
        async def send(self, raw: str) -> None:
            sent.append(raw)

        async def close(self) -> None:
            return None

    ws = PolymarketWsAdapter(
        hub,
        ws_clock,
        resync_cooldown_seconds=3.0,
        no_snapshot_grace_seconds=3.0,
    )
    ws._ws = _FakeWs()
    ws._channel_initialized = True
    ws._subscribed = {"tok_g"}
    ws._subscribed_at_ts = {"tok_g": 1_700_000_000.0}
    ws_clock.advance(5.0)
    await ws._resubscribe_token("tok_g")
    assert ws._subscribed_at_ts["tok_g"] == 1_700_000_005.0
    assert len(sent) == 2

    # 3. Coordinator retains cached events during partial Gamma failure & logs initial RPC allowance failure
    env = EnvSettings(
        _env_file=None,
        WEABOT_DATA_DIR=tmp_path / "data",
        WEABOT_LOG_DIR=tmp_path / "logs",
        POLYMARKET_PRIVATE_KEY="0x" + "11" * 32,
        POLYMARKET_FUNDER_ADDRESS="0xD7cB207CAE6C92993C9A5bC1F5c652EAaf9b3DE0",
    )
    rt = RuntimeConfigStore(tmp_path / "data" / "runtime_config.json")
    ss = StrategyStore(tmp_path / "data" / "strategies.db")
    ledger = AsyncLedger(db_path=tmp_path / "data" / "live.db")
    c_clock = VirtualClock(1_700_000_000.0)
    await ss.init()
    await ledger.init()
    coord = TradingCoordinator(
        env=env,
        runtime_store=rt,
        strategy_store=ss,
        ledger=ledger,
        clock=c_clock,
    )
    try:
        st = resolve_station("London")
        assert st is not None
        ver = SettlementRuleVerifier.verify("London", st.resolution_url)
        part = validate_event_partition(
            [
                MarketBucketInput("m_p1", "10°C or below", "10°C or below", "5001", "5002"),
                MarketBucketInput("m_p2", "11°C or higher", "11°C or higher", "5003", "5004"),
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
                protocol_version="v2",
            )
            for b in part.buckets
        )
        ev_keep = WeatherEventSpec(
            event_id="ev_partial_keep",
            slug="ev_partial_keep",
            title="Highest temperature in London on 2023-11-14?",
            category="highest",
            city_hint="London",
            target_date=date(2023, 11, 14),
            resolution_source=st.resolution_url,
            description="",
            neg_risk=True,
            verification=ver,
            partition=part,
            markets=mkts,
            protocol_version="v2",
        )
        coord._events = [ev_keep]
        coord._events_by_id = {ev_keep.event_id: ev_keep}
        coord.gamma = gamma
        await coord.sync_catalog_once()
        assert [e.event_id for e in coord._events] == ["ev_partial_keep"]

        # Cold-start allowance check returning query_success=False must log warning & expose state
        async def _rpc_fail() -> dict[str, Any]:
            return {
                "query_success": False,
                "healthy": False,
                "issues": ["链上授权状态查询失败 (Polygon RPC 不可用)"],
            }

        monkeypatch.setattr(coord.clob, "get_v2_allowance_health", _rpc_fail)
        await coord.refresh_allowance_health(force=True)
        snap = await coord.get_dashboard_snapshot()
        assert snap["allowance_health"] is not None
        assert snap["allowance_health"]["query_success"] is False
        assert any("V2授权体检" in item["message"] for item in get_log_ring_buffer().recent(20))
    finally:
        await coord.shutdown()


@pytest.mark.asyncio
async def test_p3_settings_roundtrip_limit_buy_delayed_cancel_seed_and_allowance_partial_rpc(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from datetime import datetime, timezone

    import httpx

    from weabot.api.app import create_app
    from weabot.config import RuntimeSettings
    from weabot.domain.models import OpenPositionView
    from weabot.domain.orders import OrderIntent

    # 1. get_v2_allowance_health succeeds even if optional legacy V2 checks (id=3/4) fail
    rpc_env = EnvSettings(
        _env_file=None,
        POLYGON_RPC_URLS="https://partial-rpc.local",
        POLYMARKET_FUNDER_ADDRESS="0xD7cB207CAE6C92993C9A5bC1F5c652EAaf9b3DE0",
    )
    max_hex = hex(MAX_UINT256)
    true_hex = "0x" + "0" * 63 + "1"
    partial_client = _FakeRpcClient(
        {
            "https://partial-rpc.local": _FakeResp(
                200,
                [
                    {"jsonrpc": "2.0", "id": 1, "result": max_hex},
                    {"jsonrpc": "2.0", "id": 2, "result": true_hex},
                    {"jsonrpc": "2.0", "id": 3, "error": {"code": -32000, "message": "legacy err"}},
                    {"jsonrpc": "2.0", "id": 4, "error": {"code": -32000, "message": "legacy err"}},
                ],
            )
        }
    )
    adapter = PolymarketClobAdapter(_FakeHttpFactory(partial_client), rpc_env, OrderSigner(rpc_env))  # type: ignore[arg-type]
    allow_res = await adapter.get_v2_allowance_health()
    assert allow_res["query_success"] is True
    assert allow_res["healthy"] is True
    assert allow_res["pusd_allowance_ctf_is_max"] is False
    assert allow_res["pusd_allowance_negrisk_is_max"] is False

    # 2. seed_open_position_for_test preserves explicit protocol_version
    env = EnvSettings(
        _env_file=None,
        WEABOT_DATA_DIR=tmp_path / "data",
        WEABOT_LOG_DIR=tmp_path / "logs",
    )
    rt = RuntimeConfigStore(
        tmp_path / "data" / "runtime_config.json",
        initial=RuntimeSettings(
            nex_maintenance_guard_enabled=True,
            nex_maintenance_utc_hour=15,
            nex_maintenance_utc_minute=0,
            nex_maintenance_pre_cancel_minutes=5,
            nex_maintenance_duration_minutes=60,
        ),
    )
    ss = StrategyStore(tmp_path / "data" / "strategies.db")
    ledger = AsyncLedger(db_path=tmp_path / "data" / "live.db")
    ts_1456 = datetime(2026, 12, 22, 14, 56, tzinfo=timezone.utc).timestamp()
    clock = VirtualClock(ts_1456)
    await ss.init()
    await ledger.init()

    coord = TradingCoordinator(
        env=env,
        runtime_store=rt,
        strategy_store=ss,
        ledger=ledger,
        clock=clock,
    )
    coord.bot_running = True
    try:
        await ledger.seed_open_position_for_test(
            OpenPositionView(
                position_id="pos_seed_v2",
                city="London",
                station_local_date="2026-12-22",
                event_id="e_seed",
                condition_id="c_seed",
                market_id="m_seed",
                market_question="q",
                bucket_label="10C",
                token_id="6001",
                counter_token_id="6002",
                outcome="YES",
                shares=Decimal("10"),
                avg_entry_price=Decimal("0.95"),
                cost_basis_usdc=Decimal("9.50"),
                neg_risk=True,
                tick_size=Decimal("0.01"),
                min_order_size=Decimal("5"),
                strategy_id="s1",
                opened_ts=ts_1456,
                protocol_version="v2",
            )
        )
        seeded = await ledger.list_open_positions()
        assert len(seeded) == 1
        assert seeded[0].protocol_version == "v2"

        # 3. _manage_open_limit_orders cancels non-maker LIMIT_GTD BUY & LIVE_DELAYED BUY with clob_order_id,
        #    while skipping LIVE_DELAYED BUY without clob_order_id
        def _mk_buy(key: str, strat_type: str, tok: str) -> OrderIntent:
            return OrderIntent(
                idempotency_key=key,
                strategy_id="s_non_maker",
                strategy_type=strat_type,
                city="London",
                station_local_date="2026-12-22",
                event_id="e1",
                condition_id="c1",
                market_id="m1",
                market_question="q",
                bucket_label="10C",
                token_id=tok,
                counter_token_id=f"{tok}_no",
                outcome="YES",
                side="BUY",
                order_kind="LIMIT_GTD",
                limit_price=Decimal("0.92"),
                amount_usdc=Decimal("5.00"),
                shares=Decimal("5.43"),
                tick_size=Decimal("0.01"),
                min_order_size=Decimal("5"),
                neg_risk=True,
                post_only=True,
                local_timeout_seconds=600,
                created_ts=ts_1456 - 60,
            )

        r_non_maker = await ledger.reserve_and_create_intent(
            intent=_mk_buy("k_nm", "manual_limit", "7001"),
            order_hash="0xnm",
            chain_expiration_ts=int(ts_1456 + 600),
            local_deadline_ts=ts_1456 + 500,
            city_daily_cap=Decimal("100"),
            target_cap=Decimal("100"),
            allow_multi_strategy_same_side=False,
            wallet_cash_usdc=Decimal("100"),
            now_ts=ts_1456 - 60,
        )
        r_del_with_id = await ledger.reserve_and_create_intent(
            intent=_mk_buy("k_del_id", "tail_limit_maker", "7002"),
            order_hash="0xdel1",
            chain_expiration_ts=int(ts_1456 + 600),
            local_deadline_ts=ts_1456 + 500,
            city_daily_cap=Decimal("100"),
            target_cap=Decimal("100"),
            allow_multi_strategy_same_side=False,
            wallet_cash_usdc=Decimal("100"),
            now_ts=ts_1456 - 60,
        )
        r_del_no_id = await ledger.reserve_and_create_intent(
            intent=_mk_buy("k_del_no_id", "tail_limit_maker", "7003"),
            order_hash="0xdel2",
            chain_expiration_ts=int(ts_1456 + 600),
            local_deadline_ts=ts_1456 + 500,
            city_daily_cap=Decimal("100"),
            target_cap=Decimal("100"),
            allow_multi_strategy_same_side=False,
            wallet_cash_usdc=Decimal("100"),
            now_ts=ts_1456 - 60,
        )
        assert r_non_maker.order_id and r_del_with_id.order_id and r_del_no_id.order_id
        await ledger.mark_order_submitted(
            order_id=r_non_maker.order_id, new_state="LIVE_OPEN", clob_order_id="clob_nm", now_ts=ts_1456 - 59
        )
        await ledger.mark_order_submitted(
            order_id=r_del_with_id.order_id,
            new_state="LIVE_DELAYED",
            clob_order_id="clob_del1",
            now_ts=ts_1456 - 59,
        )
        await ledger.mark_order_submitted(
            order_id=r_del_no_id.order_id,
            new_state="LIVE_DELAYED",
            clob_order_id=None,
            now_ts=ts_1456 - 59,
        )

        cancelled_ids: list[str] = []

        async def _fake_cancel(*, order_id: str, reason: str = "", fee_schedule: Any = None) -> bool:
            cancelled_ids.append(order_id)
            return True

        monkeypatch.setattr(coord.oms, "cancel_order", _fake_cancel)
        await coord._manage_open_limit_orders(
            strategies_by_id={},
            settings=rt.settings,
            now_ts=ts_1456,
        )
        assert set(cancelled_ids) == {r_non_maker.order_id, r_del_with_id.order_id}
        assert r_del_no_id.order_id not in cancelled_ids
    finally:
        await coord.shutdown()

    # 4. PUT /api/settings round-trips all 5 nex_maintenance_* fields cleanly
    app = create_app(env=env, start_coordinator=False, clock=clock)
    async with app.router.lifespan_context(app):
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
            resp = await client.put(
                "/api/settings",
                json={
                    "nex_maintenance_guard_enabled": True,
                    "nex_maintenance_utc_hour": 14,
                    "nex_maintenance_utc_minute": 30,
                    "nex_maintenance_pre_cancel_minutes": 10,
                    "nex_maintenance_duration_minutes": 45,
                },
            )
            assert resp.status_code == 200
            rt_json = resp.json()["runtime"]
            assert rt_json["nex_maintenance_guard_enabled"] is True
            assert rt_json["nex_maintenance_utc_hour"] == 14
            assert rt_json["nex_maintenance_utc_minute"] == 30
            assert rt_json["nex_maintenance_pre_cancel_minutes"] == 10
            assert rt_json["nex_maintenance_duration_minutes"] == 45

            dash_resp = await client.get("/api/dashboard")
            assert dash_resp.status_code == 200
            assert dash_resp.json()["nex_maintenance_active"] is True
