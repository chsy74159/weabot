"""Regression tests for P1-16 hardening of PolymarketWsAdapter, NoaaMetarAdapter, and PolymarketGammaAdapter."""

from __future__ import annotations

import asyncio
import json
import logging
from datetime import datetime, timezone
from decimal import Decimal
from pathlib import Path
from typing import Any

import httpx
import pytest

import weabot.adapters.hko_weather as hko_mod
import weabot.adapters.noaa_metar as metar_mod
import weabot.adapters.polymarket_gamma as gamma_mod
import weabot.adapters.polymarket_ws as ws_mod
from weabot.adapters.hko_weather import HkoWeatherAdapter
from weabot.adapters.http_factory import HttpClientFactory
from weabot.adapters.noaa_metar import NoaaMetarAdapter, parse_awc_metar_items
from weabot.adapters.polymarket_gamma import (
    PolymarketGammaAdapter,
    _safe_decimal,
    parse_gamma_event,
    parse_target_date,
)
from weabot.adapters.polymarket_ws import PolymarketWsAdapter
from weabot.config import EnvSettings, RuntimeConfigStore
from weabot.domain.clock import VirtualClock
from weabot.domain.orderbook import OrderBookHub
from weabot.domain.stations import StationSpec


def _make_factory(tmp_path: Path) -> HttpClientFactory:
    env = EnvSettings(
        _env_file=None,
        WEABOT_DATA_DIR=tmp_path / "data",
        WEABOT_LOG_DIR=tmp_path / "logs",
        PROXY_ENABLED=False,
    )
    rt = RuntimeConfigStore(tmp_path / "data" / "runtime_config.json")
    return HttpClientFactory(env, runtime_store=rt)


def _make_station(icao: str = "KNYC", unit: str = "F", schedule_type: str = "US_ASOS") -> StationSpec:
    return StationSpec(
        city="New York",
        name_cn="纽约",
        station_name="Central Park",
        icao=icao,
        source_type="NOAA_METAR",
        resolution_url="https://www.wunderground.com/history/daily/us/ny/new-york-city/KLGA",
        tz_name="America/New_York",
        lat=40.7769,
        lon=-73.8740,
        elevation_m=6,
        unit=unit,  # type: ignore[arg-type]
        schedule_type=schedule_type,  # type: ignore[arg-type]
    )


# ---------------------------------------------------------------------------
# PolymarketWsAdapter tests
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_ws_initializes_channel_on_live_uninitialized_socket(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    hub = OrderBookHub()
    clock = VirtualClock(1_700_000_000.0)
    ws_adapter = PolymarketWsAdapter(hub, clock, app_ping_interval=10.0)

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

    await ws_adapter.start()
    await asyncio.wait_for(connected.wait(), timeout=2.0)
    await asyncio.sleep(0.02)

    assert ws_adapter._channel_initialized is False
    assert sent_raw == []

    # First subscription on an uninitialized live socket MUST send type="market"
    await ws_adapter.set_subscriptions(["t2", "t1"])
    assert ws_adapter._channel_initialized is True
    assert ws_adapter.subscribed_tokens == {"t1", "t2"}
    payload = json.loads(sent_raw[0])
    assert payload["type"] == "market"
    assert payload["assets_ids"] == ["t1", "t2"]

    # Subsequent update uses incremental subscribe/unsubscribe
    await ws_adapter.set_subscriptions(["t2", "t3"])
    ops = [json.loads(r) for r in sent_raw[1:]]
    assert any(p.get("operation") == "unsubscribe" and p.get("assets_ids") == ["t1"] for p in ops)
    assert any(p.get("operation") == "subscribe" and p.get("assets_ids") == ["t3"] for p in ops)

    await ws_adapter.stop()


@pytest.mark.asyncio
async def test_ws_send_failure_keeps_subscribed_uncommitted_and_forces_reconnect(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    hub = OrderBookHub()
    clock = VirtualClock(1_700_000_000.0)
    ws_adapter = PolymarketWsAdapter(hub, clock, app_ping_interval=10.0)

    conn_events: list[asyncio.Event] = []
    sent_by_conn: list[list[str]] = []
    fail_next_send = False

    class _FakeWs:
        def __init__(self, idx: int) -> None:
            self._idx = idx
            self._closed = asyncio.Event()

        async def send(self, raw: str) -> None:
            nonlocal fail_next_send
            if fail_next_send:
                fail_next_send = False
                raise RuntimeError("socket write broken")
            sent_by_conn[self._idx].append(raw)

        async def close(self) -> None:
            self._closed.set()

        def __aiter__(self) -> _FakeWs:
            return self

        async def __anext__(self) -> str:
            await self._closed.wait()
            raise StopAsyncIteration

    class _FakeCtx:
        async def __aenter__(self) -> _FakeWs:
            idx = len(sent_by_conn)
            sent_by_conn.append([])
            ws = _FakeWs(idx)
            if idx < len(conn_events):
                conn_events[idx].set()
            return ws

        async def __aexit__(self, *args: Any) -> bool:
            return False

    monkeypatch.setattr(ws_mod.websockets, "connect", lambda *a, **kw: _FakeCtx())

    ev1, ev2 = asyncio.Event(), asyncio.Event()
    conn_events.extend([ev1, ev2])
    await ws_adapter.set_subscriptions(["t1"])
    await ws_adapter.start()
    await asyncio.wait_for(ev1.wait(), timeout=2.0)
    await asyncio.sleep(0.02)
    assert ws_adapter._subscribed == {"t1"}

    fail_next_send = True
    with caplog.at_level(logging.WARNING, logger="PolymarketWsAdapter"):
        await ws_adapter.set_subscriptions(["t2"])

    # Forced reconnect happens immediately and re-subscribes to desired ["t2"]
    await asyncio.wait_for(ev2.wait(), timeout=2.0)
    await asyncio.sleep(0.02)
    assert ws_adapter._subscribed == {"t2"}
    assert ws_adapter._desired_subscribed == {"t2"}
    assert any("Subscription send failed" in rec.message for rec in caplog.records)
    first_reconn = json.loads(sent_by_conn[1][0])
    assert first_reconn["type"] == "market"
    assert first_reconn["assets_ids"] == ["t2"]

    await ws_adapter.stop()


@pytest.mark.asyncio
async def test_ws_clean_exit_exponential_backoff_and_fast_reconnect(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    hub = OrderBookHub()
    clock = VirtualClock(1_700_000_000.0)
    ws_adapter = PolymarketWsAdapter(hub, clock, app_ping_interval=10.0)

    sleep_calls: list[float] = []
    real_sleep = asyncio.sleep
    conn_count = 0

    async def _fake_sleep(delay: float) -> None:
        sleep_calls.append(delay)
        await real_sleep(0)

    class _ImmediateCloseWs:
        async def send(self, raw: str) -> None:
            pass

        async def close(self) -> None:
            pass

        def __aiter__(self) -> _ImmediateCloseWs:
            return self

        async def __anext__(self) -> str:
            raise StopAsyncIteration

    class _FakeCtx:
        async def __aenter__(self) -> _ImmediateCloseWs:
            nonlocal conn_count
            conn_count += 1
            if conn_count >= 8:
                ws_adapter._running = False
            return _ImmediateCloseWs()

        async def __aexit__(self, *args: Any) -> bool:
            return False

    monkeypatch.setattr(ws_mod.websockets, "connect", lambda *a, **kw: _FakeCtx())
    monkeypatch.setattr(ws_mod.asyncio, "sleep", _fake_sleep)

    await ws_adapter.start()
    assert ws_adapter._task is not None
    await asyncio.wait_for(ws_adapter._task, timeout=2.0)

    # Filter out any 10.0s ping sleeps if ping task briefly ran; check clean-exit backoff sequence
    backoff_sleeps = [d for d in sleep_calls if d != 10.0]
    assert backoff_sleeps[:7] == [1.0, 2.0, 4.0, 8.0, 16.0, 30.0, 30.0]


@pytest.mark.asyncio
async def test_ws_pong_updates_last_message_ts_and_stale_or_failed_ping_closes_ws(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    hub = OrderBookHub()
    clock = VirtualClock(1_700_000_000.0)
    ws_adapter = PolymarketWsAdapter(hub, clock, app_ping_interval=1.0)

    # PONG updates last_message_ts without incrementing message_count
    clock.advance(5.0)
    ws_adapter._handle_message("PONG")
    assert ws_adapter.message_count == 0
    assert ws_adapter.last_message_ts == 1_700_000_005.0

    # Test stale >45s closes ws
    closed_events: list[asyncio.Event] = []
    conn_events: list[asyncio.Event] = []
    fail_ping = False

    class _FakeWs:
        def __init__(self, closed_ev: asyncio.Event) -> None:
            self._closed = closed_ev

        async def send(self, raw: str) -> None:
            if raw == "PING" and fail_ping:
                raise RuntimeError("ping send error")

        async def close(self) -> None:
            self._closed.set()

        def __aiter__(self) -> _FakeWs:
            return self

        async def __anext__(self) -> str:
            await self._closed.wait()
            raise StopAsyncIteration

    class _FakeCtx:
        async def __aenter__(self) -> _FakeWs:
            ev = asyncio.Event()
            closed_events.append(ev)
            if conn_events:
                conn_events.pop(0).set()
            return _FakeWs(ev)

        async def __aexit__(self, *args: Any) -> bool:
            return False

    monkeypatch.setattr(ws_mod.websockets, "connect", lambda *a, **kw: _FakeCtx())

    c1 = asyncio.Event()
    conn_events.append(c1)
    await ws_adapter.set_subscriptions(["t1"])
    await ws_adapter.start()
    await asyncio.wait_for(c1.wait(), timeout=2.0)

    # Advance clock past 45s -> ping loop closes ws
    clock.advance(46.0)
    await asyncio.wait_for(closed_events[0].wait(), timeout=2.5)
    await ws_adapter.stop()

    # Test PING send failure closes ws
    closed_events.clear()
    c2 = asyncio.Event()
    conn_events.append(c2)
    fail_ping = True
    await ws_adapter.start()
    await asyncio.wait_for(c2.wait(), timeout=2.0)
    await asyncio.wait_for(closed_events[0].wait(), timeout=2.5)
    await ws_adapter.stop()


@pytest.mark.asyncio
async def test_ws_callbacks_exceptions_do_not_crash_loop(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    hub = OrderBookHub()
    clock = VirtualClock(1_700_000_000.0)
    ticks: list[str] = []

    def _bad_tick(asset_id: str) -> None:
        ticks.append(asset_id)
        raise RuntimeError("tick cb boom")

    def _bad_reconnect() -> None:
        raise RuntimeError("reconnect cb boom")

    ws_adapter = PolymarketWsAdapter(
        hub,
        clock,
        on_book_tick=_bad_tick,
        on_reconnect=_bad_reconnect,
        app_ping_interval=10.0,
    )

    with caplog.at_level(logging.WARNING, logger="PolymarketWsAdapter"):
        ws_adapter._handle_message(
            json.dumps(
                [
                    {
                        "event_type": "book",
                        "asset_id": "tok_a",
                        "bids": [["0.40", "10"]],
                        "asks": [["0.60", "10"]],
                    },
                    {
                        "event_type": "book",
                        "asset_id": "tok_b",
                        "bids": [["0.30", "5"]],
                        "asks": [["0.70", "5"]],
                    },
                ]
            )
        )

    assert ticks == ["tok_a", "tok_b"]
    assert hub.get("tok_a") is not None
    assert hub.get("tok_b") is not None
    assert any("on_book_tick callback error" in rec.message for rec in caplog.records)

    # Also test _on_reconnect exception does not prevent reconnect
    ev1, ev2 = asyncio.Event(), asyncio.Event()
    conn_events = [ev1, ev2]

    class _FakeWs:
        def __init__(self) -> None:
            self._closed = asyncio.Event()

        async def send(self, raw: str) -> None:
            pass

        async def close(self) -> None:
            self._closed.set()

        def __aiter__(self) -> _FakeWs:
            return self

        async def __anext__(self) -> str:
            await self._closed.wait()
            raise StopAsyncIteration

    class _FakeCtx:
        async def __aenter__(self) -> _FakeWs:
            if conn_events:
                conn_events.pop(0).set()
            return _FakeWs()

        async def __aexit__(self, *args: Any) -> bool:
            return False

    monkeypatch.setattr(ws_mod.websockets, "connect", lambda *a, **kw: _FakeCtx())
    await ws_adapter.start()
    await asyncio.wait_for(ev1.wait(), timeout=2.0)
    await asyncio.sleep(0.02)
    with caplog.at_level(logging.WARNING, logger="PolymarketWsAdapter"):
        await ws_adapter.reconnect()
        await asyncio.wait_for(ev2.wait(), timeout=2.0)
        await asyncio.sleep(0.02)

    assert ws_adapter.status == "CONNECTED"
    assert ws_adapter.reconnect_count >= 1
    assert any("on_reconnect callback error" in rec.message for rec in caplog.records)
    await ws_adapter.stop()


def test_ws_partial_one_sided_payload_does_not_wipe_opposite_side() -> None:
    hub = OrderBookHub()
    clock = VirtualClock(1_700_000_000.0)
    ws_adapter = PolymarketWsAdapter(hub, clock)

    # Initial book snapshot establishes both bids and asks
    ws_adapter._handle_message(
        json.dumps(
            {
                "event_type": "book",
                "asset_id": "tok_1",
                "bids": [{"price": "0.45", "size": "20"}],
                "asks": [{"price": "0.55", "size": "25"}],
            }
        )
    )
    book = hub.get("tok_1")
    assert book is not None
    assert Decimal("0.45") in book.bids
    assert Decimal("0.55") in book.asks

    # One-sided update without "book"/"market" event type must NOT wipe asks!
    ws_adapter._handle_message(
        json.dumps(
            {
                "event_type": "best_bid_ask",
                "asset_id": "tok_1",
                "bids": [{"price": "0.46", "size": "30"}],
            }
        )
    )
    assert Decimal("0.55") in book.asks
    assert Decimal("0.45") in book.bids

    # Payload containing BOTH "bids" and "asks" (even without event_type) applies snapshot
    ws_adapter._handle_message(
        json.dumps(
            {
                "asset_id": "tok_1",
                "bids": [{"price": "0.47", "size": "15"}],
                "asks": [{"price": "0.53", "size": "15"}],
            }
        )
    )
    assert list(book.bids.keys()) == [Decimal("0.47")]
    assert list(book.asks.keys()) == [Decimal("0.53")]


# ---------------------------------------------------------------------------
# NoaaMetarAdapter tests
# ---------------------------------------------------------------------------


def test_noaa_metar_malformed_item_does_not_abort_batch(
    caplog: pytest.LogCaptureFixture,
) -> None:
    st_a = _make_station("KNYC")
    st_b = _make_station("EGLC", unit="C", schedule_type="GLOBAL_ICAO")

    items: list[Any] = [
        {"icaoId": "KNYC", "obsTime": 1_700_000_000, "temp": "NaN", "rawOb": "KNYC BAD"},
        {"icaoId": "KNYC", "obsTime": "not-an-int", "temp": 20, "rawOb": "KNYC BAD2"},
        {"icaoId": "KNYC", "obsTime": 1_700_000_100, "temp": 22.0, "rawOb": "KNYC 0100Z RMK T02220100"},
        {"icaoId": "EGLC", "obsTime": 1_700_000_200, "temp": 18, "rawOb": "EGLC 0100Z"},
    ]
    with caplog.at_level(logging.WARNING, logger="NoaaMetarAdapter"):
        res_a = parse_awc_metar_items(items, st_a)
        res_b = parse_awc_metar_items(items, st_b)

    assert len(res_a) == 1
    assert res_a[0].obs_ts == 1_700_000_100
    assert len(res_b) == 1
    assert res_b[0].obs_ts == 1_700_000_200
    assert any("Skipping malformed observation" in rec.message for rec in caplog.records)


@pytest.mark.asyncio
async def test_noaa_metar_normalizes_icao_preserves_precision_and_never_wipes_cache(
    tmp_path: Path,
) -> None:
    hf = _make_factory(tmp_path)
    adapter = NoaaMetarAdapter(hf)

    t0 = 1_700_000_000
    t1 = t0 + 2 * 3600
    t2 = t0 + 49 * 3600

    awc_items: list[dict[str, Any]] = []
    nws_temp: float | None = 22.4

    class _FakeResp:
        def __init__(self, status_code: int, payload: Any) -> None:
            self.status_code = status_code
            self._payload = payload

        def json(self) -> Any:
            return self._payload

    class _FakeClient:
        is_closed = False

        async def get(self, url: str, **kwargs: Any) -> _FakeResp:
            if "aviationweather.gov" in url:
                return _FakeResp(200, awc_items)
            if "api.weather.gov" in url:
                if nws_temp is None:
                    return _FakeResp(503, {})
                ts_iso = datetime.fromtimestamp(t0, tz=timezone.utc).isoformat()
                return _FakeResp(
                    200,
                    {
                        "properties": {
                            "timestamp": ts_iso,
                            "temperature": {"value": nws_temp},
                            "rawMessage": "METAR KNYC",
                        }
                    },
                )
            return _FakeResp(404, {})

    hf._clients["weather"] = _FakeClient()  # type: ignore[assignment]
    # Deliberately pass lowercase ICAO to verify normalization
    st_lower = _make_station("knyc", unit="F", schedule_type="US_ASOS")

    # Poll 1: AWC returns quantized t0, NWS upgrades t0 to EXACT_T_GROUP_F
    awc_items = [{"icaoId": "KNYC", "obsTime": t0, "temp": 22, "rawOb": "KNYC 0100Z"}]
    nws_temp = 22.4
    res1 = await adapter.refresh_stations([st_lower], now_ts=float(t0 + 60), force=True)
    assert len(res1["knyc"]) == 1
    assert res1["knyc"][0].precision_grade == "EXACT_T_GROUP_F"
    assert adapter.get_cache_entry("KNYC") is not None
    assert adapter.get_cache_entry("knyc") is adapter.get_cache_entry("KNYC")
    assert "knyc" not in adapter._cache

    # Poll 2: AWC still returns quantized t0 + new t1; NWS fails -> t0 must NOT downgrade!
    awc_items = [
        {"icaoId": "KNYC", "obsTime": t0, "temp": 22, "rawOb": "KNYC 0100Z"},
        {"icaoId": "KNYC", "obsTime": t1, "temp": 23, "rawOb": "KNYC 0200Z"},
    ]
    nws_temp = None
    res2 = await adapter.refresh_stations([st_lower], now_ts=float(t1 + 60), force=True)
    by_ts2 = {r.obs_ts: r for r in res2["knyc"]}
    assert by_ts2[t0].precision_grade == "EXACT_T_GROUP_F"
    assert by_ts2[t1].precision_grade == "QUANTIZED_F"

    # Poll 3: AWC omits station (returns []) -> non-empty cache must NOT be wiped!
    awc_items = []
    res3 = await adapter.refresh_stations([st_lower], now_ts=float(t1 + 300), force=True)
    assert len(res3["knyc"]) == 2

    # Poll 4: 49h later with a new reading t2 -> t0 (>48h old) is pruned, t1 and t2 retained
    awc_items = [{"icaoId": "KNYC", "obsTime": t2, "temp": 20, "rawOb": "KNYC 0300Z"}]
    res4 = await adapter.refresh_stations([st_lower], now_ts=float(t2 + 60), force=True)
    assert [r.obs_ts for r in res4["knyc"]] == [t1, t2]


@pytest.mark.asyncio
async def test_noaa_metar_retries_502_and_timeout_and_logs_exception_type(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    hf = _make_factory(tmp_path)
    adapter = NoaaMetarAdapter(hf)

    sleep_delays: list[float] = []

    async def _fake_sleep(delay: float) -> None:
        sleep_delays.append(delay)

    monkeypatch.setattr(metar_mod.asyncio, "sleep", _fake_sleep)

    t0 = 1_700_000_000
    st = _make_station("EGLC", unit="C", schedule_type="GLOBAL_ICAO")

    class _FakeResp:
        def __init__(self, status_code: int, payload: Any = None) -> None:
            self.status_code = status_code
            self._payload = payload

        def json(self) -> Any:
            return self._payload

    outcomes: list[Any] = [
        _FakeResp(502),
        httpx.ReadTimeout(""),
        _FakeResp(200, [{"icaoId": "EGLC", "obsTime": t0, "temp": 18, "rawOb": "EGLC 0100Z"}]),
    ]

    class _FakeClient:
        is_closed = False

        async def get(self, url: str, **kwargs: Any) -> Any:
            nxt = outcomes.pop(0)
            if isinstance(nxt, Exception):
                raise nxt
            return nxt

    hf._clients["weather"] = _FakeClient()  # type: ignore[assignment]

    res = await adapter.refresh_stations([st], now_ts=float(t0 + 60), force=True)
    assert len(res["EGLC"]) == 1
    assert sleep_delays == [0.8, 1.8]

    # When all attempts fail with empty-str ReadTimeout, warning & last_error include exception type
    sleep_delays.clear()
    outcomes.extend([httpx.ReadTimeout(""), httpx.ReadTimeout(""), httpx.ReadTimeout("")])
    with caplog.at_level(logging.WARNING, logger="NoaaMetarAdapter"):
        res_fail = await adapter.refresh_stations([st], now_ts=float(t0 + 300), force=True)

    assert len(res_fail["EGLC"]) == 1  # previous cache preserved
    assert sleep_delays == [0.8, 1.8]
    entry = adapter.get_cache_entry("EGLC")
    assert entry is not None
    assert "ReadTimeout" in entry.last_error
    assert any("ReadTimeout" in rec.message for rec in caplog.records)


@pytest.mark.asyncio
async def test_noaa_metar_incremental_hours_204_and_batch_chunking(
    tmp_path: Path,
) -> None:
    hf = _make_factory(tmp_path)
    adapter = NoaaMetarAdapter(hf)

    t0 = 1_700_000_000
    calls: list[dict[str, str]] = []
    next_status = 200
    next_payload: list[dict[str, Any]] = []

    class _FakeResp:
        def __init__(self, status_code: int, payload: Any = None) -> None:
            self.status_code = status_code
            self._payload = payload

        def json(self) -> Any:
            return self._payload

    class _FakeClient:
        is_closed = False

        async def get(self, url: str, **kwargs: Any) -> _FakeResp:
            params = dict(kwargs.get("params") or {})
            calls.append(params)
            return _FakeResp(next_status, next_payload)

    hf._clients["weather"] = _FakeClient()  # type: ignore[assignment]

    # 16 stations -> sorted deterministically and chunked 15 + 1 with hours=24 on cold start
    stations = [
        _make_station(f"Z{i:03d}", unit="C", schedule_type="GLOBAL_ICAO") for i in range(16, 0, -1)
    ]
    next_payload = [
        {"icaoId": s.icao, "obsTime": t0, "temp": 20, "rawOb": f"{s.icao} 0100Z"}
        for s in stations
    ]
    await adapter.refresh_stations(stations, now_ts=float(t0 + 60), force=True)
    assert len(calls) == 2
    assert calls[0]["hours"] == "24"
    assert calls[1]["hours"] == "24"
    assert len(calls[0]["ids"].split(",")) == 15
    assert len(calls[1]["ids"].split(",")) == 1
    assert calls[0]["ids"].split(",") == sorted(calls[0]["ids"].split(","))

    # Warm refresh within 2.5h uses incremental hours=3 and handles HTTP 204 without wiping cache
    calls.clear()
    next_status = 204
    next_payload = []
    res_warm = await adapter.refresh_stations([stations[0]], now_ts=float(t0 + 1800), force=True)
    assert calls == [{"ids": stations[0].icao, "format": "json", "hours": "3"}]
    assert len(res_warm[stations[0].icao]) == 1

    # Stale cache (>2.5h old) falls back to hours=24
    calls.clear()
    next_status = 200
    next_payload = [{"icaoId": stations[0].icao, "obsTime": t0 + 10000, "temp": 21, "rawOb": "OK"}]
    await adapter.refresh_stations([stations[0]], now_ts=float(t0 + 10060), force=True)
    assert calls == [{"ids": stations[0].icao, "format": "json", "hours": "24"}]


@pytest.mark.asyncio
async def test_hko_adapter_retries_and_logs_exception_type(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    hf = _make_factory(tmp_path)
    adapter = HkoWeatherAdapter(hf)

    async def _fake_sleep(delay: float) -> None:
        return None

    monkeypatch.setattr(hko_mod.asyncio, "sleep", _fake_sleep)

    class _FailingClient:
        is_closed = False

        async def get(self, url: str, **kwargs: Any) -> Any:
            raise httpx.ReadTimeout("")

    hf._clients["weather"] = _FailingClient()  # type: ignore[assignment]
    with caplog.at_level(logging.WARNING, logger="HkoWeatherAdapter"):
        await adapter.refresh(now_ts=1_700_000_000.0, force=True)

    entry = adapter.get_cache_entry()
    assert entry is not None
    assert "ReadTimeout" in entry.last_error
    assert any("ReadTimeout" in rec.message for rec in caplog.records)


# ---------------------------------------------------------------------------
# PolymarketGammaAdapter tests
# ---------------------------------------------------------------------------


def _gamma_event_payload(
    *,
    slug: str = "highest-temperature-in-london-on-2026-07-10",
    markets: list[dict[str, Any]],
) -> dict[str, Any]:
    return {
        "id": "ev_1",
        "slug": slug,
        "title": "Highest temperature in London on July 10?",
        "resolutionSource": "https://www.wunderground.com/history/daily/gb/london/EGLC",
        "description": "London City Airport EGLC",
        "negRisk": True,
        "closed": False,
        "liquidity": "100",
        "volume": "200",
        "markets": markets,
    }


def _base_three_markets() -> list[dict[str, Any]]:
    return [
        {
            "id": "m1",
            "conditionId": "c1",
            "question": "20°C or below",
            "groupItemTitle": "20°C or below",
            "slug": "m1",
            "clobTokenIds": '["y1", "n1"]',
            "outcomes": '["Yes", "No"]',
            "outcomePrices": '["0.10", "0.90"]',
        },
        {
            "id": "m2",
            "conditionId": "c2",
            "question": "21°C",
            "groupItemTitle": "21°C",
            "slug": "m2",
            "clobTokenIds": '["y2", "n2"]',
            "outcomes": '["Yes", "No"]',
            "outcomePrices": '["0.80", "0.20"]',
        },
        {
            "id": "m3",
            "conditionId": "c3",
            "question": "22°C or higher",
            "groupItemTitle": "22°C or higher",
            "slug": "m3",
            "clobTokenIds": '["y3", "n3"]',
            "outcomes": '["Yes", "No"]',
            "outcomePrices": '["0.10", "0.90"]',
        },
    ]


def test_gamma_settlement_respects_uma_proposed_and_disputed() -> None:
    mkts = _base_three_markets()
    # Proposed even with closed=True & 1/0 prices -> must NOT resolve prematurely
    mkts[0]["closed"] = True
    mkts[0]["umaResolutionStatus"] = "proposed"
    mkts[0]["outcomePrices"] = '["1", "0"]'

    # Disputed even with closed=True & 0/1 prices -> must NOT resolve prematurely
    mkts[1]["closed"] = True
    mkts[1]["umaResolutionStatus"] = "disputed"
    mkts[1]["outcomePrices"] = '["0", "1"]'

    # Closed with empty umaResolutionStatus and >=0.99/<=0.01 -> resolves YES
    mkts[2]["closed"] = True
    mkts[2]["umaResolutionStatus"] = ""
    mkts[2]["outcomePrices"] = '["0.99", "0.01"]'

    ev = parse_gamma_event(_gamma_event_payload(markets=mkts))
    assert ev is not None
    by_id = {m.market_id: m for m in ev.markets}

    assert by_id["m1"].resolved is False
    assert by_id["m1"].winning_outcome is None

    assert by_id["m2"].resolved is False
    assert by_id["m2"].winning_outcome is None

    assert by_id["m3"].resolved is True
    assert by_id["m3"].winning_outcome == "YES"

    # Closed with non-final price (0.55 / 0.45) -> not resolved
    mkts[2]["outcomePrices"] = '["0.55", "0.45"]'
    # Explicitly resolved via UMA even when closed=False -> resolves NO
    mkts[1]["closed"] = False
    mkts[1]["umaResolutionStatus"] = "resolved"
    mkts[1]["outcomePrices"] = '["0", "1"]'

    ev2 = parse_gamma_event(_gamma_event_payload(markets=mkts))
    assert ev2 is not None
    by_id2 = {m.market_id: m for m in ev2.markets}
    assert by_id2["m2"].resolved is True
    assert by_id2["m2"].winning_outcome == "NO"
    assert by_id2["m3"].resolved is False
    assert by_id2["m3"].winning_outcome is None


def test_gamma_dynamic_outcomes_mapping_and_safe_decimal() -> None:
    assert _safe_decimal("") == Decimal("0")
    assert _safe_decimal("NaN") == Decimal("0")
    assert _safe_decimal(None, "0.01") == Decimal("0.01")
    assert _safe_decimal("Infinity", "5") == Decimal("5")
    assert _safe_decimal("0.25") == Decimal("0.25")

    mkts = _base_three_markets()
    # Reversed outcomes ["No", "Yes"]
    mkts[0]["outcomes"] = '["No", "Yes"]'
    mkts[0]["clobTokenIds"] = '["no_tok_0", "yes_tok_0"]'
    mkts[0]["outcomePrices"] = '["0.995", "0.005"]'
    mkts[0]["closed"] = True
    mkts[0]["umaResolutionStatus"] = "resolved"

    # Missing outcomes falls back to 0/1 and NaN/empty numbers use safe defaults
    del mkts[1]["outcomes"]
    mkts[1]["outcomePrices"] = '["NaN", ""]'
    mkts[1]["orderPriceMinTickSize"] = ""
    mkts[1]["orderMinSize"] = "NaN"

    raw = _gamma_event_payload(markets=mkts)
    raw["liquidity"] = "NaN"
    raw["volume"] = ""

    ev = parse_gamma_event(raw)
    assert ev is not None
    assert ev.liquidity == Decimal("0")
    assert ev.volume == Decimal("0")
    by_id = {m.market_id: m for m in ev.markets}

    assert by_id["m1"].yes_token_id == "yes_tok_0"
    assert by_id["m1"].no_token_id == "no_tok_0"
    assert by_id["m1"].gamma_yes_price == Decimal("0.005")
    assert by_id["m1"].gamma_no_price == Decimal("0.995")
    assert by_id["m1"].winning_outcome == "NO"

    assert by_id["m2"].gamma_yes_price == Decimal("0")
    assert by_id["m2"].gamma_no_price == Decimal("0")
    assert by_id["m2"].tick_size == Decimal("0.01")
    assert by_id["m2"].min_order_size == Decimal("5")


@pytest.mark.asyncio
async def test_gamma_batch_isolates_malformed_event_and_market(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    hf = _make_factory(tmp_path)
    adapter = PolymarketGammaAdapter(hf)

    bad_ev = {"slug": "bad-event", "title": "Highest temperature in London on July 10?"}
    good_mkts = _base_three_markets()
    class _ExplodingStr:
        def __str__(self) -> str:
            raise RuntimeError("bad token id")

    # Add an extra malformed market object alongside valid ones
    malformed_mkt: dict[str, Any] = {
        "id": "bad_m",
        "clobTokenIds": [_ExplodingStr(), "n_bad"],
    }
    good_ev = _gamma_event_payload(
        slug="highest-temperature-in-london-on-2026-07-11",
        markets=[malformed_mkt, *good_mkts],
    )

    orig_parse = parse_gamma_event

    def _spy_parse(raw: dict[str, Any]) -> Any:
        if raw.get("slug") == "bad-event":
            raise ValueError("corrupt event payload")
        return orig_parse(raw)

    monkeypatch.setattr(gamma_mod, "parse_gamma_event", _spy_parse)

    class _FakeResp:
        status_code = 200

        def json(self) -> list[dict[str, Any]]:
            return [bad_ev, good_ev]

    class _FakeClient:
        is_closed = False

        async def get(self, *args: Any, **kwargs: Any) -> _FakeResp:
            return _FakeResp()

    hf._clients["polymarket"] = _FakeClient()  # type: ignore[assignment]

    with caplog.at_level(logging.WARNING, logger="PolymarketGammaAdapter"):
        events = await adapter.fetch_events()

    assert len(events) == 1
    assert events[0].slug == "highest-temperature-in-london-on-2026-07-11"
    assert len(events[0].markets) == 3
    assert any("Skipping malformed event" in rec.message for rec in caplog.records)
    assert any("Skipping malformed market" in rec.message for rec in caplog.records)


def test_gamma_parse_target_date_uses_timezone_utc() -> None:
    today_utc = datetime.now(timezone.utc).date()
    assert parse_target_date({}, []) == today_utc
    gamma_src = Path(gamma_mod.__file__).read_text(encoding="utf-8")
    assert "utcnow" not in gamma_src


@pytest.mark.asyncio
async def test_ws_exception_resets_backoff_only_after_stable_connection(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    hub = OrderBookHub()
    clock = VirtualClock(1_700_000_000.0)
    ws_adapter = PolymarketWsAdapter(hub, clock, app_ping_interval=10.0)

    sleep_calls: list[float] = []
    real_sleep = asyncio.sleep
    mono_now = [100.0]

    loop = asyncio.get_running_loop()
    monkeypatch.setattr(loop, "time", lambda: mono_now[0])

    async def _fake_sleep(delay: float) -> None:
        sleep_calls.append(delay)
        await real_sleep(0)

    # Sequence of connection attempts:
    # 1. Connects, fails after 2s (<30s) -> sleep 1.0, next backoff 2.0
    # 2. Connects, fails after 5s (<30s) -> sleep 2.0, next backoff 4.0
    # 3. Connects, runs 45s (>=30s), then 1013 error -> resets backoff to 1.0! sleep 1.0, next backoff 2.0
    # 4. Fails during opening handshake after 40s (never connected!) -> does NOT reset; sleep 2.0, next 4.0
    # 5. Connects, fails after 1s -> sleep 4.0 and stop
    scenarios = [
        ("connected_err", 2.0),
        ("connected_err", 5.0),
        ("connected_err", 45.0),
        ("handshake_err", 40.0),
        ("connected_err", 1.0),
    ]
    attempt = 0

    class _ErrWs:
        def __init__(self, hold_sec: float) -> None:
            self._hold = hold_sec

        async def send(self, raw: str) -> None:
            pass

        async def close(self) -> None:
            pass

        def __aiter__(self) -> _ErrWs:
            return self

        async def __anext__(self) -> str:
            mono_now[0] += self._hold
            raise RuntimeError("1013 server delivery lag")

    class _FakeCtx:
        async def __aenter__(self) -> _ErrWs:
            nonlocal attempt
            mode, hold = scenarios[attempt]
            attempt += 1
            if attempt >= len(scenarios):
                ws_adapter._running = False
            if mode == "handshake_err":
                mono_now[0] += hold
                raise TimeoutError("timed out during opening handshake")
            return _ErrWs(hold)

        async def __aexit__(self, *args: Any) -> bool:
            return False

    monkeypatch.setattr(ws_mod.websockets, "connect", lambda *a, **kw: _FakeCtx())
    monkeypatch.setattr(ws_mod.asyncio, "sleep", _fake_sleep)

    await ws_adapter.start()
    assert ws_adapter._task is not None
    await asyncio.wait_for(ws_adapter._task, timeout=2.0)

    backoff_sleeps = [d for d in sleep_calls if d != 10.0]
    assert backoff_sleeps == [1.0, 2.0, 1.0, 2.0, 4.0]
