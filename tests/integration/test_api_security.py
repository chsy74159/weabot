"""Integration tests for VPS startup auth guard, Bearer + WS-ticket auth, signer check, halt recovery, and SPA."""

from pathlib import Path

import httpx
import pytest
from eth_account import Account
from pydantic import SecretStr

from weabot.api.app import create_app
from weabot.cli import validate_startup_security
from weabot.config import EnvSettings


def test_startup_security_guard_blocks_remote_without_token(tmp_path: Path) -> None:
    env = EnvSettings(
        _env_file=None,
        HOST="0.0.0.0",
        API_AUTH_TOKEN=SecretStr(""),
        ALLOW_INSECURE_REMOTE=False,
        WEABOT_DATA_DIR=tmp_path / "data",
        WEABOT_LOG_DIR=tmp_path / "logs",
    )
    with pytest.raises(SystemExit):
        validate_startup_security(env)

    env_with_token = EnvSettings(
        _env_file=None,
        HOST="0.0.0.0",
        API_AUTH_TOKEN=SecretStr("super-secret-token"),
        WEABOT_DATA_DIR=tmp_path / "data",
        WEABOT_LOG_DIR=tmp_path / "logs",
    )
    validate_startup_security(env_with_token)


@pytest.mark.asyncio
async def test_api_blocks_start_without_private_key(tmp_path: Path) -> None:
    env = EnvSettings(
        _env_file=None,
        HOST="127.0.0.1",
        WEABOT_DATA_DIR=tmp_path / "data",
        WEABOT_LOG_DIR=tmp_path / "logs",
    )
    app = create_app(env=env, start_coordinator=False)
    async with app.router.lifespan_context(app):
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
            r_dash = await client.get("/api/dashboard")
            assert r_dash.status_code == 200
            assert r_dash.json()["signer_ready"] is False

            r_start = await client.post("/api/bot/start", json={"clear_emergency_halt": False})
            assert r_start.status_code == 400
            assert "POLYMARKET_PRIVATE_KEY" in r_start.json()["detail"]

            # Removed Paper-mode endpoints return 404
            assert (await client.post("/api/bot/mode", json={"mode": "PAPER"})).status_code == 404
            assert (await client.post("/api/ledger/paper/reset")).status_code == 404


@pytest.mark.asyncio
async def test_api_auth_emergency_halt_recovery_and_spa(tmp_path: Path) -> None:
    dist_dir = tmp_path / "dist"
    dist_dir.mkdir(parents=True)
    (dist_dir / "index.html").write_text("<html><body>Weabot SPA</body></html>", encoding="utf-8")

    ephemeral_pk = Account.create().key.to_0x_hex()
    env = EnvSettings(
        _env_file=None,
        HOST="127.0.0.1",
        API_AUTH_TOKEN=SecretStr("tok_12345"),
        POLYMARKET_PRIVATE_KEY=SecretStr(ephemeral_pk),
        WEABOT_DATA_DIR=tmp_path / "data",
        WEABOT_LOG_DIR=tmp_path / "logs",
    )
    app = create_app(env=env, start_coordinator=False, web_dist_dir=dist_dir)

    async with app.router.lifespan_context(app):
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
            # 1. Health & SPA root accessible without token
            r_health = await client.get("/api/health")
            assert r_health.status_code == 200
            assert r_health.json()["status"] == "ok"
            assert r_health.json()["signer_ready"] is True

            r_root = await client.get("/")
            assert r_root.status_code == 200
            assert "Weabot SPA" in r_root.text

            # 2. Protected endpoint rejects missing/wrong token
            assert (await client.get("/api/dashboard")).status_code == 401
            assert (
                await client.get("/api/dashboard", headers={"Authorization": "Bearer wrong"})
            ).status_code == 401

            auth_headers = {"Authorization": "Bearer tok_12345"}
            r_dash = await client.get("/api/dashboard", headers=auth_headers)
            assert r_dash.status_code == 200
            assert r_dash.json()["signer_ready"] is True
            assert "mode" not in r_dash.json()

            # 3. Single-use WS ticket issuance & consumption
            r_ticket = await client.post("/api/auth/ws-ticket", headers=auth_headers)
            assert r_ticket.status_code == 200
            ticket = r_ticket.json()["ticket"]
            assert app.state.ws_tickets.consume(ticket) is True
            assert app.state.ws_tickets.consume(ticket) is False

            # 4. Emergency halt -> plain start returns 409 -> clear_emergency_halt=True recovers!
            r_halt = await client.post("/api/bot/emergency-halt", headers=auth_headers)
            assert r_halt.status_code == 200
            assert r_halt.json()["emergency_halted"] is True

            r_start_blocked = await client.post(
                "/api/bot/start", json={"clear_emergency_halt": False}, headers=auth_headers
            )
            assert r_start_blocked.status_code == 409

            r_start_clear = await client.post(
                "/api/bot/start", json={"clear_emergency_halt": True}, headers=auth_headers
            )
            assert r_start_clear.status_code == 200
            assert r_start_clear.json()["emergency_halted"] is False
            assert r_start_clear.json()["bot_running"] is True

            # 5. Strategy route rejects unknown strategy_type with 422
            r_bad_strat = await client.post(
                "/api/strategies",
                json={"name": "Invalid", "strategy_type": "maker_typo"},
                headers=auth_headers,
            )
            assert r_bad_strat.status_code == 422

            # 6. Env secrets are never returned by /api/settings
            r_set = await client.get("/api/settings", headers=auth_headers)
            assert r_set.status_code == 200
            assert "tok_12345" not in r_set.text
            assert ephemeral_pk not in r_set.text
            assert r_set.json()["proxy"]["source"] == "env"
            assert not (tmp_path / "data" / "paper.db").exists()

            # 7. Hot-reloadable runtime proxy override + scheme validation + reset to .env
            r_bad_proxy = await client.put(
                "/api/settings",
                json={"proxy_url": "file:///etc/passwd"},
                headers=auth_headers,
            )
            assert r_bad_proxy.status_code == 422

            old_client = app.state.coordinator.http_factory.get("polymarket")
            r_upd_proxy = await client.put(
                "/api/settings",
                json={
                    "proxy_enabled": True,
                    "proxy_url": "http://127.0.0.1:7897",
                    "proxy_polymarket": True,
                    "proxy_weather": False,
                    "proxy_ai": True,
                },
                headers=auth_headers,
            )
            assert r_upd_proxy.status_code == 200
            proxy_data = r_upd_proxy.json()["proxy"]
            assert proxy_data == {
                "enabled": True,
                "url": "http://127.0.0.1:7897",
                "polymarket": True,
                "weather": False,
                "ai": True,
                "source": "runtime",
            }
            assert old_client.is_closed is True
            assert app.state.coordinator.http_factory.proxy_for("polymarket") == (
                True,
                "http://127.0.0.1:7897",
            )
            assert app.state.coordinator.http_factory.proxy_for("weather") == (True, None)

            r_reset_proxy = await client.put(
                "/api/settings",
                json={"reset_proxy_to_env": True},
                headers=auth_headers,
            )
            assert r_reset_proxy.status_code == 200
            assert r_reset_proxy.json()["proxy"]["source"] == "env"
