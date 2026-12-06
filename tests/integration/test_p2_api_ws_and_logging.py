"""Integration tests for P2 API, WebSocket, validation, atomicity, and non-blocking logging fixes."""

from __future__ import annotations

import json
import logging
import time
from decimal import Decimal
from logging.handlers import QueueHandler
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import httpx
import pytest
from eth_account import Account
from fastapi.testclient import TestClient
from pydantic import SecretStr, ValidationError
from starlette.websockets import WebSocketDisconnect

from weabot.api.app import create_app
from weabot.api.auth import WsTicketManager, verify_token_value
from weabot.config import CityOverride, EnvSettings, RuntimeConfigStore
from weabot.domain.fees import FeeSchedule
from weabot.logging_utils import (
    LogRingBuffer,
    close_file_handlers,
    setup_logging,
)
from weabot.strategies.models import StrategyConfig
from weabot.updater import SystemUpdater


def _make_auth_env(tmp_path: Path, *, token: str = "tok_p2_secret") -> EnvSettings:
    pk = Account.create().key.to_0x_hex()
    return EnvSettings(
        _env_file=None,
        HOST="127.0.0.1",
        API_AUTH_TOKEN=SecretStr(token),
        POLYMARKET_PRIVATE_KEY=SecretStr(pk),
        API_ALLOWED_ORIGINS="https://console.example.com",
        WEABOT_DATA_DIR=tmp_path / "data",
        WEABOT_LOG_DIR=tmp_path / "logs",
    )


# ---------------------------------------------------------------------------
# 1 & 2: Non-ASCII Token + WsTicketManager monotonic TTL & 256 cap
# ---------------------------------------------------------------------------


def test_p2_non_ascii_token_returns_401_not_500_and_verify_helper(tmp_path: Path) -> None:
    env = _make_auth_env(tmp_path, token="ascii_secret_123")
    assert verify_token_value("café", env) is False
    assert verify_token_value("中文令牌🔑", env) is False
    assert verify_token_value("ascii_secret_123", env) is True

    app = create_app(env=env, start_coordinator=False)
    with TestClient(app) as client:
        # Raw latin-1 non-ASCII bytes in Authorization header must return 401, never 500
        r_hdr = client.get("/api/dashboard", headers=[(b"authorization", b"Bearer caf\xe9")])
        assert r_hdr.status_code == 401

        # Arbitrary UTF-8 non-ASCII in /api/auth/verify must return 401, never 500
        r_verify = client.post("/api/auth/verify", json={"token": "中文令牌🔑"})
        assert r_verify.status_code == 401


def test_p2_ws_ticket_manager_monotonic_ttl_and_256_cap(monkeypatch: pytest.MonkeyPatch) -> None:
    mono_now = 1000.0
    wall_now = 1_700_000_000.0
    monkeypatch.setattr(time, "monotonic", lambda: mono_now)
    monkeypatch.setattr(time, "time", lambda: wall_now)

    mgr = WsTicketManager(ttl_seconds=30.0)
    t1, exp1 = mgr.issue()
    assert exp1 == pytest.approx(wall_now + 30.0)

    # Wall clock jumps forward by 1000s, monotonic only advances by 10s -> still valid!
    wall_now += 1000.0
    mono_now += 10.0
    assert mgr.consume(t1) is True
    assert mgr.consume(t1) is False

    # Monotonic expiry (> 30s) invalidates ticket
    t2, _ = mgr.issue()
    mono_now += 31.0
    assert mgr.consume(t2) is False

    # Cap at 256 active tickets: issuing 300 keeps newest 256 and evicts oldest 44
    issued: list[str] = []
    for _ in range(300):
        mono_now += 0.001
        t, _ = mgr.issue()
        issued.append(t)

    assert len(mgr._tickets) == 256
    assert mgr.consume(issued[0]) is False
    assert mgr.consume(issued[43]) is False
    assert mgr.consume(issued[44]) is True
    assert mgr.consume(issued[-1]) is True


# ---------------------------------------------------------------------------
# 3 & 4: Negative limit 422, OpenAPI docs disabled, minimal /api/health
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_p2_orders_limit_docs_disabled_and_minimal_health(tmp_path: Path) -> None:
    env = _make_auth_env(tmp_path)
    app = create_app(env=env, start_coordinator=False)
    assert app.docs_url is None
    assert app.redoc_url is None
    assert app.openapi_url is None

    headers = {"Authorization": "Bearer tok_p2_secret"}
    async with app.router.lifespan_context(app):
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
            # Negative / zero / >500 limit returns 422
            for bad_limit in (-1, 0, 501):
                r_bad = await client.get(f"/api/orders?limit={bad_limit}", headers=headers)
                assert r_bad.status_code == 422

            r_ok = await client.get("/api/orders?limit=10", headers=headers)
            assert r_ok.status_code == 200

            # /docs and /openapi.json must not serve Swagger UI or OpenAPI schema
            r_docs = await client.get("/docs")
            assert "SwaggerUIBundle" not in r_docs.text
            r_openapi = await client.get("/openapi.json")
            assert '"openapi"' not in r_openapi.text
            assert '"paths"' not in r_openapi.text

            # Unauthenticated /api/health returns ONLY {"status": "ok", "pid": ...}
            r_health_unauth = await client.get("/api/health")
            assert r_health_unauth.status_code == 200
            data_unauth = r_health_unauth.json()
            assert set(data_unauth.keys()) == {"status", "pid"}
            assert data_unauth["status"] == "ok"
            assert isinstance(data_unauth["pid"], int)

            # Invalid token on /api/health also gets minimal payload
            r_health_bad = await client.get(
                "/api/health", headers={"Authorization": "Bearer wrong"}
            )
            assert set(r_health_bad.json().keys()) == {"status", "pid"}

            # Authenticated /api/health returns full diagnostics
            r_health_auth = await client.get("/api/health", headers=headers)
            assert r_health_auth.status_code == 200
            data_auth = r_health_auth.json()
            assert data_auth["signer_ready"] is True
            assert "bot_running" in data_auth
            assert "emergency_halted" in data_auth
            assert "version" in data_auth

    # When auth is disabled, OpenAPI docs are enabled and /api/health returns full payload
    env_noauth = EnvSettings(
        _env_file=None,
        HOST="127.0.0.1",
        WEABOT_DATA_DIR=tmp_path / "noauth_data",
        WEABOT_LOG_DIR=tmp_path / "noauth_logs",
    )
    app_noauth = create_app(env=env_noauth, start_coordinator=False)
    assert app_noauth.docs_url == "/docs"
    assert app_noauth.openapi_url == "/openapi.json"
    async with app_noauth.router.lifespan_context(app_noauth):
        transport = httpx.ASGITransport(app=app_noauth)
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
            r_oa = await client.get("/openapi.json")
            assert r_oa.status_code == 200
            assert "paths" in r_oa.json()
            r_h = await client.get("/api/health")
            assert "signer_ready" in r_h.json()


# ---------------------------------------------------------------------------
# 5: Validation, atomic strategy/city updates, .bak recovery, cancel fee, halt guard, updater lock
# ---------------------------------------------------------------------------


def test_p2_strategy_model_bounds() -> None:
    with pytest.raises(ValidationError):
        StrategyConfig(
            name="BadNoMax",
            strategy_type="low_temp_no",
            no_max_price=Decimal("1.0"),
        )
    with pytest.raises(ValidationError):
        StrategyConfig(
            name="BadFastNoMax",
            strategy_type="flash_dislocation",
            fast_no_max_price=Decimal("1.0"),
        )
    with pytest.raises(ValidationError):
        StrategyConfig(
            name="BadRelease",
            strategy_type="flash_dislocation",
            fast_trigger_price=Decimal("0.90"),
            fast_max_price_release=Decimal("0.90"),
        )


@pytest.mark.asyncio
async def test_p2_strategy_atomic_partial_update_422_cancel_fee_and_halt_guard(
    tmp_path: Path,
) -> None:
    env = _make_auth_env(tmp_path)
    app = create_app(env=env, start_coordinator=False)
    headers = {"Authorization": "Bearer tok_p2_secret"}

    async with app.router.lifespan_context(app):
        coord = app.state.coordinator
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
            # 1. Partial update on post_only and min_bid2_support must NOT be silently overwritten
            r_put = await client.put(
                "/api/strategies/strat_tail_maker_default",
                json={"post_only": False, "min_bid2_support": "0.77"},
                headers=headers,
            )
            assert r_put.status_code == 200
            strat_data = r_put.json()["strategy"]
            assert strat_data["post_only"] is False
            assert strat_data["strict_maker"] is False
            assert Decimal(strat_data["min_bid2_support"]) == Decimal("0.77")
            assert Decimal(strat_data["min_bid2_price"]) == Decimal("0.77")

            # 2. Cross-field ValidationError (min_price > max_price) raises HTTP 422, not 500
            r_bad_bounds = await client.put(
                "/api/strategies/strat_tail_maker_default",
                json={"min_price": "0.995"},
                headers=headers,
            )
            assert r_bad_bounds.status_code == 422

            # 3. Atomic toggle_by_id
            r_tog = await client.post(
                "/api/strategies/strat_tail_maker_default/toggle", headers=headers
            )
            assert r_tog.status_code == 200
            assert r_tog.json()["strategy"]["enabled"] is True

            # 4. Cancel order forwards fee_schedule from coordinator._fee_map
            expected_fs = FeeSchedule(fees_enabled=True, rate=Decimal("0.01"), exponent=1)
            coord._fee_map["mkt_123"] = expected_fs
            coord.ledger.get_order = AsyncMock(  # type: ignore[method-assign]
                return_value={"order_id": "ord_1", "market_id": "mkt_123"}
            )
            cancel_spy = AsyncMock(return_value=True)
            coord.oms.cancel_order = cancel_spy  # type: ignore[method-assign]

            r_cancel = await client.post("/api/orders/ord_1/cancel", headers=headers)
            assert r_cancel.status_code == 200
            cancel_spy.assert_awaited_once_with(order_id="ord_1", fee_schedule=expected_fs)

            # 5. refresh_station guards empty items -> HTTP 404
            coord.open_meteo.refresh_stations = AsyncMock(return_value={})  # type: ignore[method-assign]
            coord.metar.refresh_stations = AsyncMock(return_value={})  # type: ignore[method-assign]
            coord.get_stations_view = MagicMock(return_value=[])  # type: ignore[method-assign]
            r_ref = await client.post("/api/weather/stations/London/refresh", headers=headers)
            assert r_ref.status_code == 404

            # 6. POST /api/bot/start refuses clear_emergency_halt=True with 409 if ledger not initialized
            coord.emergency_halted = True
            coord.ledger._conn = None
            assert coord.ledger.is_initialized is False
            r_start = await client.post(
                "/api/bot/start",
                json={"clear_emergency_halt": True},
                headers=headers,
            )
            assert r_start.status_code == 409


@pytest.mark.asyncio
async def test_p2_runtime_config_bak_fallback_and_city_subhour_precision(tmp_path: Path) -> None:
    cfg_path = tmp_path / "data" / "runtime_config.json"
    store = RuntimeConfigStore(cfg_path)
    store.mutate_city_overrides(
        lambda ovr: ovr.__setitem__(
            "New York",
            CityOverride(enabled=True, peak_hour=16, hard_min_peak_minute=990),
        )
    )
    bak_path = cfg_path.with_name("runtime_config.json.bak")
    assert bak_path.exists()

    # Corrupt primary JSON -> RuntimeConfigStore falls back to .bak cleanly
    cfg_path.write_text("{corrupt json", encoding="utf-8")
    recovered = RuntimeConfigStore(cfg_path)
    assert recovered.settings.city_overrides["New York"].hard_min_peak_minute == 990

    # Via API: update_city_config with same peak_hour=16 preserves 990; changing to 17 resets to 1020
    env = _make_auth_env(tmp_path)
    app = create_app(env=env, start_coordinator=False)
    headers = {"Authorization": "Bearer tok_p2_secret"}
    async with app.router.lifespan_context(app):
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
            r_keep = await client.put(
                "/api/cities/New York",
                json={"enabled": True, "daily_cap_usdc": "60", "peak_hour": 16, "trough_hour": 6},
                headers=headers,
            )
            assert r_keep.status_code == 200
            assert r_keep.json()["override"]["hard_min_peak_minute"] == 990

            r_chg = await client.put(
                "/api/cities/New York",
                json={"enabled": True, "daily_cap_usdc": "60", "peak_hour": 17, "trough_hour": 6},
                headers=headers,
            )
            assert r_chg.status_code == 200
            assert r_chg.json()["override"]["hard_min_peak_minute"] == 1020


def test_p2_updater_check_for_updates_concurrent_lock_rejected(tmp_path: Path) -> None:
    upd = SystemUpdater(root_dir=tmp_path)
    assert upd._update_lock.acquire(blocking=False) is True
    try:
        res = upd.check_for_updates()
        assert res["success"] is False
        assert "更新任务正在执行中" in res["error"]
    finally:
        upd._update_lock.release()


# ---------------------------------------------------------------------------
# 6: Real /ws integration tests (auth, snapshot, ping/pong, origin, max clients, clean teardown)
# ---------------------------------------------------------------------------


def test_p2_real_websocket_auth_origin_ping_pong_and_cap(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    env = _make_auth_env(tmp_path)
    app = create_app(env=env, start_coordinator=False)
    headers = {"Authorization": "Bearer tok_p2_secret"}

    with TestClient(app) as client:
        # 1. Unauthorized WS reject (1008)
        with pytest.raises(WebSocketDisconnect) as exc_unauth:
            with client.websocket_connect("/ws?ticket=bad_ticket"):
                pass
        assert exc_unauth.value.code == 1008

        # 2. Forbidden Origin reject (1008)
        ticket_origin = client.post("/api/auth/ws-ticket", headers=headers).json()["ticket"]
        with pytest.raises(WebSocketDisconnect) as exc_origin:
            with client.websocket_connect(
                f"/ws?ticket={ticket_origin}",
                headers={"Origin": "https://evil.example.com"},
            ):
                pass
        assert exc_origin.value.code == 1008

        # 3. Valid ticket -> initial snapshot + ping -> pong + broadcast payload
        with client.websocket_connect(f"/ws?ticket={ticket_origin}") as ws:
            snap = ws.receive_json()
            assert snap["type"] == "snapshot"
            assert "signer_ready" in snap["data"]

            ws.send_text("ping")
            assert ws.receive_text() == "pong"

            # Push a payload into the subscribed queue and ensure serialized send_json delivers it
            for q in list(app.state.coordinator._ws_listeners):
                q.put_nowait({"type": "heartbeat", "ok": True})
            msg = ws.receive_json()
            assert msg == {"type": "heartbeat", "ok": True}

        # 4. Excess WS connections rejected with 1013
        monkeypatch.setattr(app.state, "max_ws_clients", 1)
        t_hold = client.post("/api/auth/ws-ticket", headers=headers).json()["ticket"]
        t_excess = client.post("/api/auth/ws-ticket", headers=headers).json()["ticket"]
        with client.websocket_connect(f"/ws?ticket={t_hold}") as ws1:
            assert ws1.receive_json()["type"] == "snapshot"
            with pytest.raises(WebSocketDisconnect) as exc_cap:
                with client.websocket_connect(f"/ws?ticket={t_excess}"):
                    pass
            assert exc_cap.value.code == 1013

        assert len(app.state.coordinator._ws_listeners) == 0


# ---------------------------------------------------------------------------
# 7: Non-blocking QueueHandler/QueueListener logging & LogRingBuffer
# ---------------------------------------------------------------------------


def test_p2_log_ring_buffer_recent_zero_exc_and_queue_logging(tmp_path: Path) -> None:
    buf = LogRingBuffer(maxlen=10)
    buf.add_event("INFO", "event_1")
    buf.add_event("INFO", "event_2")
    assert buf.recent(0) == []
    assert buf.recent(-3) == []
    assert len(buf.recent(1)) == 1

    log_dir = tmp_path / "logs"
    ring = setup_logging(log_dir)
    root = logging.getLogger()
    assert any(isinstance(h, QueueHandler) for h in root.handlers)

    test_logger = logging.getLogger("P2LogTest")
    try:
        raise RuntimeError("boom Bearer super_secret_token_abc")
    except RuntimeError:
        test_logger.error("failed ticket=ws_tkt_999", exc_info=True)

    recent_entries = ring.recent(5)
    matching = [e for e in recent_entries if e["logger"] == "P2LogTest"]
    assert len(matching) >= 1
    latest = matching[0]
    assert "ws_tkt_999" not in latest["message"]
    assert "ticket=***" in latest["message"]
    assert "exc" in latest
    assert "RuntimeError" in latest["exc"]
    assert "super_secret_token_abc" not in latest["exc"]
    assert "Bearer ***" in latest["exc"]

    # Stop listener and flush queued records to weabot.jsonl
    close_file_handlers()
    assert not any(isinstance(h, QueueHandler) for h in root.handlers)

    jsonl_path = log_dir / "weabot.jsonl"
    assert jsonl_path.exists()
    records = [json.loads(line) for line in jsonl_path.read_text(encoding="utf-8").splitlines() if line.strip()]
    p2_recs = [r for r in records if r["logger"] == "P2LogTest"]
    assert len(p2_recs) >= 1
    assert "ws_tkt_999" not in p2_recs[-1]["msg"]
    assert "super_secret_token_abc" not in p2_recs[-1]["exc"]
    assert "Bearer ***" in p2_recs[-1]["exc"]
