"""Unit tests for PolymarketWsAdapter proxy routing/reconnect and OpenMeteoAdapter error logging."""

from __future__ import annotations

import asyncio
import json
import logging
from pathlib import Path
from typing import Any

import httpx
import pytest

import weabot.adapters.polymarket_ws as ws_mod
from weabot.adapters.http_factory import HttpClientFactory
from weabot.adapters.open_meteo import OpenMeteoAdapter
from weabot.adapters.polymarket_ws import PolymarketWsAdapter
from weabot.api.app import create_app
from weabot.config import EnvSettings, RuntimeConfigStore
from weabot.domain.clock import VirtualClock
from weabot.domain.orderbook import OrderBookHub
from weabot.domain.stations import StationSpec


def _make_factory(
    tmp_path: Path,
    *,
    proxy_enabled: bool,
    proxy_url: str = "http://127.0.0.1:7897",
    proxy_polymarket: bool = True,
) -> tuple[HttpClientFactory, RuntimeConfigStore]:
    env = EnvSettings(
        _env_file=None,
        WEABOT_DATA_DIR=tmp_path / "data",
        WEABOT_LOG_DIR=tmp_path / "logs",
        PROXY_ENABLED=proxy_enabled,
        PROXY_URL=proxy_url,
        PROXY_POLYMARKET=proxy_polymarket,
    )
    rt = RuntimeConfigStore(tmp_path / "data" / "runtime_config.json")
    return HttpClientFactory(env, runtime_store=rt), rt


def test_ws_resolve_proxy_modes(tmp_path: Path) -> None:
    hub = OrderBookHub()
    clock = VirtualClock(1_700_000_000.0)

    ws_no_factory = PolymarketWsAdapter(hub, clock)
    assert ws_no_factory._resolve_proxy() is True

    hf_on, _ = _make_factory(tmp_path / "a", proxy_enabled=True, proxy_polymarket=True)
    assert PolymarketWsAdapter(hub, clock, http_factory=hf_on)._resolve_proxy() == "http://127.0.0.1:7897"

    hf_bypass, _ = _make_factory(tmp_path / "b", proxy_enabled=True, proxy_polymarket=False)
    assert PolymarketWsAdapter(hub, clock, http_factory=hf_bypass)._resolve_proxy() is None

    hf_off, _ = _make_factory(tmp_path / "c", proxy_enabled=False, proxy_polymarket=True)
    assert PolymarketWsAdapter(hub, clock, http_factory=hf_off)._resolve_proxy() is True


@pytest.mark.asyncio
async def test_ws_connect_uses_proxy_and_reconnect_reloads_updated_proxy(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    hub = OrderBookHub()
    clock = VirtualClock(1_700_000_000.0)
    hf, rt = _make_factory(tmp_path, proxy_enabled=True, proxy_url="http://127.0.0.1:7897")
    ws_adapter = PolymarketWsAdapter(hub, clock, http_factory=hf)

    # No-op when not started
    await ws_adapter.reconnect()
    assert ws_adapter.status == "DISCONNECTED"

    await ws_adapter.set_subscriptions({"tok_1", "tok_2"})

    seen_proxies: list[Any] = []
    sent_payloads: list[dict[str, Any]] = []
    connected_events: list[asyncio.Event] = []

    class _FakeWs:
        def __init__(self) -> None:
            self._closed = asyncio.Event()

        async def send(self, raw: str) -> None:
            sent_payloads.append(json.loads(raw))

        async def close(self) -> None:
            self._closed.set()

        def __aiter__(self) -> _FakeWs:
            return self

        async def __anext__(self) -> str:
            await self._closed.wait()
            raise StopAsyncIteration

    class _FakeConnectCtx:
        def __init__(self, proxy: Any) -> None:
            self._proxy = proxy
            self._ws = _FakeWs()

        async def __aenter__(self) -> _FakeWs:
            seen_proxies.append(self._proxy)
            if connected_events:
                connected_events[-1].set()
            return self._ws

        async def __aexit__(self, exc_type: Any, exc: Any, tb: Any) -> bool:
            return False

    def _fake_connect(uri: str, **kwargs: Any) -> _FakeConnectCtx:  # noqa: ARG001
        return _FakeConnectCtx(kwargs.get("proxy"))

    monkeypatch.setattr(ws_mod.websockets, "connect", _fake_connect)

    ev1 = asyncio.Event()
    connected_events.append(ev1)
    await ws_adapter.start()
    await asyncio.wait_for(ev1.wait(), timeout=2.0)

    assert seen_proxies == ["http://127.0.0.1:7897"]
    assert len(sent_payloads) == 1
    assert set(sent_payloads[0]["assets_ids"]) == {"tok_1", "tok_2"}

    # Update proxy and trigger hot-reload reconnect
    rt.update({"proxy_url": "http://127.0.0.1:8899"})
    ev2 = asyncio.Event()
    connected_events.append(ev2)
    await ws_adapter.reconnect()
    await asyncio.wait_for(ev2.wait(), timeout=2.0)

    assert seen_proxies == ["http://127.0.0.1:7897", "http://127.0.0.1:8899"]
    assert len(sent_payloads) == 2
    assert set(sent_payloads[1]["assets_ids"]) == {"tok_1", "tok_2"}

    await ws_adapter.stop()
    await hf.close_all()


@pytest.mark.asyncio
async def test_open_meteo_logs_exception_type_on_empty_read_timeout(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    hf, _ = _make_factory(tmp_path, proxy_enabled=False)
    adapter = OpenMeteoAdapter(hf)

    class _FailingClient:
        is_closed = False

        async def get(self, *args: Any, **kwargs: Any) -> Any:
            raise httpx.ReadTimeout("")

    hf._clients["weather"] = _FailingClient()  # type: ignore[assignment]
    station = StationSpec(
        city="London",
        name_cn="伦敦",
        station_name="London City Airport (EGLC)",
        icao="EGLC",
        source_type="NOAA_METAR",
        resolution_url="https://aviationweather.gov/api/data/metar?ids=EGLC",
        tz_name="Europe/London",
        lat=51.5053,
        lon=0.0553,
        elevation_m=6,
        unit="C",
        schedule_type="GLOBAL_ICAO",
    )

    with caplog.at_level(logging.WARNING, logger="OpenMeteoAdapter"):
        res = await adapter.refresh_stations([station], now_ts=1_700_000_000.0, force=True)

    assert res == {"London": []}
    assert any("ReadTimeout" in rec.message for rec in caplog.records)


@pytest.mark.asyncio
async def test_put_settings_triggers_ws_reconnect_on_proxy_change(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    env = EnvSettings(
        _env_file=None,
        HOST="127.0.0.1",
        WEABOT_DATA_DIR=tmp_path / "data",
        WEABOT_LOG_DIR=tmp_path / "logs",
    )
    app = create_app(env=env, start_coordinator=False)
    reconnect_calls = 0

    async def _spy_reconnect() -> None:
        nonlocal reconnect_calls
        reconnect_calls += 1

    monkeypatch.setattr(app.state.coordinator.clob_ws, "reconnect", _spy_reconnect)

    async with app.router.lifespan_context(app):
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
            r_no_proxy = await client.put("/api/settings", json={"scan_interval_seconds": 6.0})
            assert r_no_proxy.status_code == 200
            assert reconnect_calls == 0

            r_proxy = await client.put(
                "/api/settings",
                json={"proxy_enabled": True, "proxy_url": "http://127.0.0.1:7897"},
            )
            assert r_proxy.status_code == 200
            assert reconnect_calls == 1


@pytest.mark.asyncio
async def test_ws_incremental_subscribe_unsubscribe_cap_and_app_ping(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    hub = OrderBookHub()
    clock = VirtualClock(1_700_000_000.0)
    ws_adapter = PolymarketWsAdapter(hub, clock, max_tokens=3, app_ping_interval=1.0)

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

    # Cap at 3 preserving priority order
    await ws_adapter.set_subscriptions(["t1", "t2", "t3", "t4", "t5"])
    assert ws_adapter.subscribed_count == 3
    assert ws_adapter.subscribed_tokens == {"t1", "t2", "t3"}

    await ws_adapter.start()
    await asyncio.wait_for(connected.wait(), timeout=2.0)
    await asyncio.sleep(0.05)

    # Initial frame uses type=market
    first = json.loads(sent_raw[0])
    assert first["type"] == "market"
    assert set(first["assets_ids"]) == {"t1", "t2", "t3"}

    # Incremental delta uses operation=unsubscribe and operation=subscribe
    await ws_adapter.set_subscriptions(["t2", "t3", "t9"])
    ops = [json.loads(r) for r in sent_raw[1:] if r != "PING"]
    assert any(p.get("operation") == "unsubscribe" and p.get("assets_ids") == ["t1"] for p in ops)
    assert any(p.get("operation") == "subscribe" and p.get("assets_ids") == ["t9"] for p in ops)

    # PONG text frames are cleanly ignored without incrementing message_count
    ws_adapter._handle_message("PONG")
    assert ws_adapter.message_count == 0

    # Wait for app-level text PING heartbeat
    await asyncio.sleep(1.15)
    assert "PING" in sent_raw

    await ws_adapter.stop()


@pytest.mark.asyncio
async def test_coordinator_priority_ws_skips_future_and_cold_buckets(tmp_path: Path) -> None:
    from datetime import date, datetime
    from decimal import Decimal
    from zoneinfo import ZoneInfo

    from weabot.config import RuntimeSettings
    from weabot.domain.fees import FeeSchedule
    from weabot.domain.models import MarketOutcomeSpec, OpenPositionView, WeatherEventSpec
    from weabot.domain.partition import MarketBucketInput, validate_event_partition
    from weabot.domain.stations import SettlementRuleVerifier, resolve_station
    from weabot.strategies.models import StrategyConfig

    env = EnvSettings(
        _env_file=None,
        WEABOT_DATA_DIR=tmp_path / "data",
        WEABOT_LOG_DIR=tmp_path / "logs",
    )
    app = create_app(env=env, start_coordinator=False)
    async with app.router.lifespan_context(app):
        coord = app.state.coordinator
        st = resolve_station("London")
        assert st is not None
        ver = SettlementRuleVerifier.verify("London", st.resolution_url)
        tz = ZoneInfo(st.tz_name)
        now_ts = datetime(2026, 7, 10, 15, 0, tzinfo=tz).timestamp()

        def _make_ev(ev_id: str, target_d: date, prices: tuple[str, str, str]) -> WeatherEventSpec:
            part = validate_event_partition(
                [
                    MarketBucketInput(f"{ev_id}_1", "20°C or below", "20°C or below", f"y1_{ev_id}", f"n1_{ev_id}"),
                    MarketBucketInput(f"{ev_id}_2", "21°C", "21°C", f"y2_{ev_id}", f"n2_{ev_id}"),
                    MarketBucketInput(f"{ev_id}_3", "22°C or higher", "22°C or higher", f"y3_{ev_id}", f"n3_{ev_id}"),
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
                    gamma_yes_price=Decimal(prices[idx]),
                )
                for idx, b in enumerate(part.buckets)
            )
            return WeatherEventSpec(
                event_id=ev_id,
                slug=ev_id,
                title=f"Highest temperature in London on {target_d}?",
                category="highest",
                city_hint="London",
                target_date=target_d,
                resolution_source=st.resolution_url,
                description="",
                neg_risk=True,
                verification=ver,
                partition=part,
                markets=mkts,
            )

        ev_today = _make_ev("today", date(2026, 7, 10), ("0.02", "0.96", "0.02"))
        ev_tomorrow = _make_ev("tmrw", date(2026, 7, 11), ("0.01", "0.98", "0.01"))
        coord._events = [ev_today, ev_tomorrow]

        pos = OpenPositionView(
            position_id="p_pos",
            city="London",
            station_local_date="2026-07-10",
            event_id="today",
            condition_id="c_today_1",
            market_id="today_1",
            market_question="20°C or below",
            bucket_label="20°C or below",
            token_id="y1_today",
            counter_token_id="n1_today",
            outcome="YES",
            shares=Decimal("10"),
            avg_entry_price=Decimal("0.97"),
            cost_basis_usdc=Decimal("9.70"),
            neg_risk=True,
            tick_size=Decimal("0.01"),
            min_order_size=Decimal("5"),
            strategy_id="s1",
            opened_ts=now_ts - 10,
        )
        strat = StrategyConfig(
            name="Tail",
            strategy_type="tail_market_taker",
            enabled=True,
            market_category="highest",
            min_price=Decimal("0.97"),
            max_price=Decimal("0.99"),
        )
        tokens = coord._compute_priority_ws_tokens(
            open_positions=[pos],
            open_orders=[],
            strategies=[strat],
            settings=RuntimeSettings(),
            now_ts=now_ts,
        )
        # Tier 1 open position comes first, Tier 3 today's 0.96 bucket included, cold 0.02 & tomorrow skipped!
        assert tokens[0:2] == ["y1_today", "n1_today"]
        assert "y2_today" in tokens and "n2_today" in tokens
        assert "y3_today" not in tokens
        assert all("tmrw" not in t for t in tokens)
