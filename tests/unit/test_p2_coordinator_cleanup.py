"""Regression tests for P2 coordinator refactor, DashboardViewBuilder, logging, and locks."""

from __future__ import annotations

import asyncio
import logging
import threading
from datetime import date, datetime, timezone
from decimal import Decimal
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import pytest
from eth_account import Account
from pydantic import SecretStr

from weabot.config import EnvSettings, RuntimeConfigStore, RuntimeSettings
from weabot.domain.clock import VirtualClock
from weabot.domain.fees import FeeSchedule
from weabot.domain.models import MarketOutcomeSpec, OpenPositionView, WeatherEventSpec
from weabot.domain.orderbook import OrderBookHub
from weabot.domain.partition import MarketBucketInput, validate_event_partition
from weabot.domain.stations import SettlementRuleVerifier, VerificationResult, resolve_station
from weabot.engine.coordinator import TradingCoordinator
from weabot.engine.dashboard_view import DashboardViewBuilder
from weabot.engine.oms import OrderManagementSystem
from weabot.engine.reflow import ReflowEngine
from weabot.logging_utils import get_log_ring_buffer
from weabot.persistence.ledger import AsyncLedger
from weabot.persistence.strategy_store import StrategyStore


def _make_coord(tmp_path: Path, now_ts: float) -> tuple[TradingCoordinator, AsyncLedger, StrategyStore]:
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
    coord = TradingCoordinator(
        env=env,
        runtime_store=rt,
        strategy_store=ss,
        ledger=ld,
        clock=VirtualClock(now_ts),
    )
    return coord, ld, ss


def _make_london_event(event_id: str = "ev_lon") -> WeatherEventSpec:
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
        target_date=date(2026, 7, 10),
        resolution_source=st.resolution_url,
        description="",
        neg_risk=True,
        verification=ver,
        partition=part,
        markets=markets,
    )


@pytest.mark.asyncio
async def test_dashboard_view_builder_uses_ledger_today_spend_and_delegates(tmp_path: Path) -> None:
    now_ts = datetime(2026, 7, 10, 14, 30, tzinfo=timezone.utc).timestamp()
    expected_midnight = datetime(2026, 7, 10, 0, 0, tzinfo=timezone.utc).timestamp()
    coord, ld, ss = _make_coord(tmp_path, now_ts)
    await ss.init()
    await ld.init()
    try:
        ev = _make_london_event()
        coord._events = [ev]
        coord._events_by_id = {ev.event_id: ev}
        coord.book_hub.get_or_create("y20").apply_snapshot(
            [(Decimal("0.88"), Decimal("20"))], [(Decimal("0.92"), Decimal("20"))], ts=now_ts
        )

        # Wrap ledger with a spy/provider implementing get_today_filled_spend_usdc
        seen_since: list[float] = []

        class _LedgerWithSpend:
            def __getattr__(self, name: str) -> Any:
                return getattr(ld, name)

            async def get_today_filled_spend_usdc(self, *, since_ts: float) -> Decimal:
                seen_since.append(since_ts)
                return Decimal("345.67")

        coord.ledger = _LedgerWithSpend()  # type: ignore[assignment]
        assert isinstance(coord._view_builder, DashboardViewBuilder)

        snap = await coord.get_dashboard_snapshot()
        assert seen_since == [expected_midnight]
        assert snap["summary"]["today_spend_usdc"] == "345.67"
        assert snap["summary"]["total_events"] == 1
        assert len(snap["markets"]) == 1
        assert snap["markets"][0]["event_id"] == "ev_lon"

        markets = coord.get_markets_view()
        assert len(markets) == 1
        assert len(markets[0]["markets"]) == 2

        stations = coord.get_stations_view(city="London")
        assert len(stations) == 1
        assert stations[0]["city"] == "London"

        get_log_ring_buffer().add_event("INFO", "p2_export_marker")
        exported = await coord.export_logs_text()
        assert "Weabot 2.0 日志与交易导出" in exported
        assert "p2_export_marker" in exported
    finally:
        await ld.close()
        await ss.close()


@pytest.mark.asyncio
async def test_dashboard_view_builder_falls_back_when_today_spend_missing(tmp_path: Path) -> None:
    now_ts = datetime(2026, 7, 10, 14, 30, tzinfo=timezone.utc).timestamp()
    coord, ld, ss = _make_coord(tmp_path, now_ts)
    await ss.init()
    try:
        class _LegacyMockLedger:
            is_initialized = True

            async def get_account_summary(self) -> dict[str, str]:
                return {
                    "cash_usdc": "100.00",
                    "reserved_usdc": "0.00",
                    "realized_pnl_usdc": "0.00",
                }

            async def list_positions(self, *, limit: int = 200) -> list[dict[str, Any]]:
                return []

            async def list_orders(
                self, *, states: tuple[str, ...] | None = None, limit: int = 200
            ) -> list[dict[str, Any]]:
                if states is not None:
                    return []
                return [
                    {
                        "order_id": "o1",
                        "created_ts": now_ts - 60,
                        "side": "BUY",
                        "state": "FILLED",
                        "amount_usdc": "12.50",
                        "reserved_usdc": "0",
                    },
                    {
                        "order_id": "o2",
                        "created_ts": now_ts - 90000,  # yesterday
                        "side": "BUY",
                        "state": "FILLED",
                        "amount_usdc": "99.00",
                        "reserved_usdc": "0",
                    },
                ]

            async def list_fills(self, *, limit: int = 200) -> list[dict[str, Any]]:
                return []

        coord.ledger = _LegacyMockLedger()  # type: ignore[assignment]
        snap = await coord.get_dashboard_snapshot()
        assert snap["summary"]["today_spend_usdc"] == "12.50"
        assert snap["summary"]["today_trades"] == 1
    finally:
        await ss.close()


@pytest.mark.asyncio
async def test_broadcast_loop_logs_unexpected_snapshot_errors(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    coord, _ld, _ss = _make_coord(tmp_path, 1000.0)
    q = coord.subscribe_ws()

    async def _boom() -> dict[str, Any]:
        raise RuntimeError("snapshot kaboom")

    coord.get_dashboard_snapshot = _boom  # type: ignore[method-assign]

    caplog.set_level(logging.WARNING, logger="TradingCoordinator")
    task = asyncio.create_task(coord._broadcast_loop())
    await asyncio.sleep(0.05)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    coord.unsubscribe_ws(q)

    assert any("snapshot kaboom" in rec.message for rec in caplog.records)


@pytest.mark.asyncio
async def test_hydrate_missing_orderbooks_retries_on_failure_and_clears_on_success(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    coord, _ld, _ss = _make_coord(tmp_path, 1000.0)
    coord._needs_snapshot_sync = True

    fail_second = True

    async def _fake_get_orderbook(tok: str) -> tuple[list[tuple[Decimal, Decimal]], list[tuple[Decimal, Decimal]]] | None:
        if tok == "tok_bad" and fail_second:
            raise ConnectionError("clob timeout")
        return [(Decimal("0.90"), Decimal("10"))], [(Decimal("0.92"), Decimal("10"))]

    coord.clob.get_orderbook = _fake_get_orderbook  # type: ignore[method-assign]

    caplog.set_level(logging.WARNING, logger="TradingCoordinator")
    await coord._hydrate_missing_orderbooks(["tok_ok", "tok_bad"])

    assert coord.book_hub.get_or_create("tok_ok").has_snapshot is True
    assert coord.book_hub.get_or_create("tok_bad").has_snapshot is False
    # Partial failure MUST keep _needs_snapshot_sync = True so next cycle retries
    assert coord._needs_snapshot_sync is True
    assert any("tok_bad" in rec.message for rec in caplog.records)

    # Next cycle succeeds -> clears _needs_snapshot_sync
    fail_second = False
    await coord._hydrate_missing_orderbooks(["tok_ok", "tok_bad"])
    assert coord.book_hub.get_or_create("tok_bad").has_snapshot is True
    assert coord._needs_snapshot_sync is False


@pytest.mark.asyncio
async def test_hydrate_proactively_refreshes_aging_books_and_cooldowns_failures(
    tmp_path: Path,
) -> None:
    coord, _ld, _ss = _make_coord(tmp_path, 1000.0)
    clock = coord.clock
    assert isinstance(clock, VirtualClock)

    coord.book_hub.register_pair("y_quiet", "n_quiet")
    coord.book_hub.register_pair("y_fresh", "n_fresh")

    # Apply initial snapshots at t=1000
    for tok in ("y_quiet", "n_quiet", "y_fresh", "n_fresh"):
        coord.book_hub.get_or_create(tok).apply_snapshot(
            [(Decimal("0.98"), Decimal("20"))],
            [(Decimal("0.99"), Decimal("20"))],
            1000.0,
        )

    fetched: list[str] = []
    fail_tokens: set[str] = set()

    async def _fake_get_orderbook(
        tok: str,
    ) -> tuple[list[tuple[Decimal, Decimal]], list[tuple[Decimal, Decimal]]] | None:
        fetched.append(tok)
        if tok in fail_tokens:
            return None
        return [(Decimal("0.98"), Decimal("20"))], [(Decimal("0.99"), Decimal("20"))]

    coord.clob.get_orderbook = _fake_get_orderbook  # type: ignore[method-assign]

    # At t=1050 (age=50s < 95s): nothing should be refreshed
    clock.advance(50.0)
    await coord._hydrate_missing_orderbooks(["y_quiet", "n_quiet", "y_fresh", "n_fresh"])
    assert fetched == []

    # Keep y_fresh/n_fresh active via WS tick at t=1090, while y_quiet/n_quiet remain silent
    coord.book_hub.get_or_create("y_fresh").apply_price_changes(
        [("BUY", Decimal("0.98"), Decimal("25"))], 1090.0
    )
    coord.book_hub.get_or_create("n_fresh").apply_price_changes(
        [("SELL", Decimal("0.02"), Decimal("25"))], 1090.0
    )

    # At t=1100 (quiet age=100s >= 95s, fresh age=10s < 95s): only quiet pair is proactively refreshed
    clock.advance(50.0)
    await coord._hydrate_missing_orderbooks(["y_quiet", "n_quiet", "y_fresh", "n_fresh"])
    assert set(fetched) == {"y_quiet", "n_quiet"}
    top_quiet = coord.book_hub.top_of_book("y_quiet")
    assert top_quiet is not None
    assert top_quiet.updated_ts == 1100.0

    # Advance another 100s (t=1200) and simulate failure on n_quiet -> cooldown prevents rapid retry
    fetched.clear()
    fail_tokens.add("n_quiet")
    clock.advance(100.0)
    await coord._hydrate_missing_orderbooks(["y_quiet", "n_quiet"])
    assert set(fetched) == {"y_quiet", "n_quiet"}
    # Proactive aging refresh failure must NOT flip _needs_snapshot_sync to True
    assert coord._needs_snapshot_sync is False

    # 10s later (< 25s cooldown): n_quiet must NOT be re-queried
    fetched.clear()
    clock.advance(10.0)
    await coord._hydrate_missing_orderbooks(["y_quiet", "n_quiet"])
    assert fetched == []

    # 20s later (total 30s >= 25s cooldown): n_quiet retries and recovers
    fail_tokens.clear()
    clock.advance(20.0)
    await coord._hydrate_missing_orderbooks(["y_quiet", "n_quiet"])
    assert fetched == ["n_quiet"]
    assert coord.book_hub.get_or_create("n_quiet").updated_ts == 1230.0


@pytest.mark.asyncio
async def test_resolve_dynamic_station_marks_observe_only_when_zoneinfo_fails(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    coord, _ld, _ss = _make_coord(tmp_path, 1000.0)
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
    ev = WeatherEventSpec(
        event_id="ev_dyn",
        slug="ev_dyn",
        title="Highest temperature in Testville?",
        category="highest",
        city_hint="TestvilleDynamic",
        target_date=date(2026, 7, 10),
        resolution_source="https://www.weather.gov/wrh/timeseries?site=kzzz",
        description="",
        neg_risk=True,
        verification=VerificationResult(
            tradability="OBSERVE_ONLY",
            station=None,
            resolved_source_type="NOAA_METAR",
            extracted_icao="KZZZ",
            reason="pending",
        ),
        partition=part,
        markets=markets,
    )

    async def _fake_station_info(icao: str) -> dict[str, Any]:
        return {"lat": 40.0, "lon": -74.0, "elev": 10, "country": "US", "site": "Testville"}

    coord.metar.fetch_station_info = _fake_station_info  # type: ignore[method-assign]

    # Case 1: Invalid ZoneInfo name
    async def _bad_tz(lat: float, lon: float) -> str | None:
        return "Invalid/Mars_City"

    coord.open_meteo.resolve_timezone = _bad_tz  # type: ignore[method-assign]
    caplog.set_level(logging.WARNING, logger="TradingCoordinator")
    out_bad = await coord._resolve_dynamic_station(ev)
    assert out_bad.verification.tradability == "OBSERVE_ONLY"
    assert out_bad.verification.station is None
    assert out_bad.is_tradable is False
    assert any("OBSERVE_ONLY" in rec.message for rec in caplog.records)

    # Case 2: None timezone lookup failure -> still OBSERVE_ONLY, never UTC fallback
    async def _none_tz(lat: float, lon: float) -> str | None:
        return None

    coord.open_meteo.resolve_timezone = _none_tz  # type: ignore[method-assign]
    out_none = await coord._resolve_dynamic_station(ev)
    assert out_none.verification.tradability == "OBSERVE_ONLY"
    assert out_none.verification.station is None
    assert out_none.is_tradable is False


@pytest.mark.asyncio
async def test_sync_catalog_once_prunes_stale_tokens_on_signer_and_flash_evaluator(
    tmp_path: Path,
) -> None:
    now_ts = datetime(2026, 7, 10, 10, 0, tzinfo=ZoneInfo("Europe/London")).timestamp()
    coord, ld, ss = _make_coord(tmp_path, now_ts)
    await ss.init()
    await ld.init()
    try:
        ev = _make_london_event()

        async def _fetch_events() -> list[WeatherEventSpec]:
            return [ev]

        async def _set_subs(tokens: list[str]) -> None:
            return None

        async def _noop_hydrate(tokens: list[str] | set[str]) -> None:
            return None

        coord.gamma.fetch_events = _fetch_events  # type: ignore[method-assign]
        coord.clob_ws.set_subscriptions = _set_subs  # type: ignore[method-assign]
        coord._hydrate_missing_orderbooks = _noop_hydrate  # type: ignore[method-assign]

        signer_pruned: list[set[str]] = []
        flash_pruned: list[set[str]] = []

        class _FlashStub:
            def prune_tokens(self, active_tokens: set[str]) -> int:
                flash_pruned.append(set(active_tokens))
                return 2

        coord.signer.prune_tokens = lambda active: (signer_pruned.append(set(active)) or 1)  # type: ignore[attr-defined]
        coord.flash_evaluator = _FlashStub()  # type: ignore[attr-defined]

        await coord.sync_catalog_once()

        expected = {"y20", "n20", "y21", "n21"}
        assert signer_pruned == [expected]
        assert flash_pruned == [expected]
    finally:
        await ld.close()
        await ss.close()


def test_oms_orphan_matching_logs_debug_on_bad_decimals(
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.DEBUG, logger="OMS")

    matched = OrderManagementSystem._match_orphan_order(
        {"order_id": "ord_1", "token_id": "tok1", "side": "BUY", "limit_price": "0.95"},
        [{"id": "r1", "asset_id": "tok1", "side": "BUY", "price": "not-a-decimal"}],
    )
    assert matched is None

    sh, px = OrderManagementSystem._match_orphan_trades(
        {"order_id": "ord_1", "order_hash": "0xabc", "limit_price": "0.95"},
        [
            {
                "taker_order_id": "0xabc",
                "size": "bad-size",
                "price": "0.95",
                "maker_orders": [
                    {"order_id": "0xabc", "matched_amount": "bad-maker", "price": "0.95"}
                ],
            }
        ],
    )
    assert sh == Decimal("0")
    assert px == Decimal("0")
    assert len(caplog.records) >= 3
    assert all(r.levelno == logging.DEBUG for r in caplog.records)


@pytest.mark.asyncio
async def test_reflow_logs_warning_on_refresh_failure_and_locks_counters(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    hub = OrderBookHub()
    reflow = ReflowEngine(book_hub=hub)
    assert hasattr(reflow, "_counter_lock")

    ev = _make_london_event()
    pos = OpenPositionView(
        position_id="pos_1",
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
        opened_ts=900.0,
    )

    async def _failing_refresh(tok: str) -> None:
        raise OSError("network unreachable")

    caplog.set_level(logging.WARNING, logger="ReflowEngine")
    settings = RuntimeSettings(reflow_enabled=True, reflow_target_price=Decimal("0.99"))
    intents, _summary = await reflow.check_and_build_intents(
        positions=[pos],
        events_by_id={ev.event_id: ev},
        settings=settings,
        wallet_cash_usdc=Decimal("1.00"),
        now_ts=1000.0,
        force=True,
        force_refresh_book=_failing_refresh,
    )
    assert intents == []
    assert any("force_refresh_book failed" in r.message for r in caplog.records)

    # Concurrent counter updates across threads remain exact
    errors: list[BaseException] = []

    def _worker() -> None:
        try:
            for _ in range(100):
                reflow.record_filled_reflow(
                    proceeds_usdc=Decimal("10.00"),
                    cost_basis_usdc=Decimal("9.50"),
                    now_ts=1000.0,
                )
                _ = reflow.get_status(settings, 1000.0)
        except BaseException as exc:  # pragma: no cover
            errors.append(exc)

    threads = [threading.Thread(target=_worker) for _ in range(4)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    assert errors == []
    status = reflow.get_status(settings, 1000.0)
    assert status["today_count"] == 400
    assert status["today_amount_usdc"] == "4000.00"
    assert status["today_pnl_usdc"] == "200.00"
