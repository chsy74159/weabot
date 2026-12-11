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
            # 1. Health & SPA root accessible without token (minimal payload when unauthenticated)
            r_health = await client.get("/api/health")
            assert r_health.status_code == 200
            assert r_health.json()["status"] == "ok"
            assert isinstance(r_health.json()["pid"], int)
            assert "signer_ready" not in r_health.json()

            r_root = await client.get("/")
            assert r_root.status_code == 200
            assert "Weabot SPA" in r_root.text

            # 2. Protected endpoint rejects missing/wrong token
            assert (await client.get("/api/dashboard")).status_code == 401
            assert (
                await client.get("/api/dashboard", headers={"Authorization": "Bearer wrong"})
            ).status_code == 401

            auth_headers = {"Authorization": "Bearer tok_12345"}
            r_health_auth = await client.get("/api/health", headers=auth_headers)
            assert r_health_auth.status_code == 200
            assert r_health_auth.json()["signer_ready"] is True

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

            # 8. New Weatherbot-parity endpoints: reflow, fast-reaction, clone, cities, AI masking, logs export
            r_ref = await client.get("/api/reflow/status", headers=auth_headers)
            assert r_ref.status_code == 200
            assert r_ref.json()["enabled"] is False

            r_ref_run = await client.post("/api/reflow/run", headers=auth_headers)
            assert r_ref_run.status_code == 200
            assert r_ref_run.json()["ok"] is True

            r_fast = await client.get("/api/fast-reaction/status", headers=auth_headers)
            assert r_fast.status_code == 200
            assert len(r_fast.json()["templates"]) == 5

            r_fast_tog = await client.post(
                "/api/fast-reaction/toggle", json={"enabled": True}, headers=auth_headers
            )
            assert r_fast_tog.status_code == 200
            assert r_fast_tog.json()["enabled"] is True

            r_strats = await client.get("/api/strategies", headers=auth_headers)
            first_id = r_strats.json()["strategies"][0]["id"]
            r_clone = await client.post(f"/api/strategies/{first_id}/clone", headers=auth_headers)
            assert r_clone.status_code == 200
            assert r_clone.json()["strategy"]["id"] != first_id
            assert r_clone.json()["strategy"]["enabled"] is False

            r_city = await client.put(
                "/api/cities/London",
                json={"enabled": True, "daily_cap_usdc": "80", "peak_hour": 17, "trough_hour": 7},
                headers=auth_headers,
            )
            assert r_city.status_code == 200
            assert r_city.json()["override"]["peak_hour"] == 17

            r_ai_upd = await client.put(
                "/api/settings",
                json={"ai_weather_eval_enabled": True, "ai_api_key": "sk-secret-test-key-9999"},
                headers=auth_headers,
            )
            assert r_ai_upd.status_code == 200
            assert "sk-secret-test-key-9999" not in r_ai_upd.text
            assert r_ai_upd.json()["ai"]["has_api_key"] is True

            r_logs = await client.get("/api/logs/export", headers=auth_headers)
            assert r_logs.status_code == 200
            assert "Weabot 2.0" in r_logs.text


class _StubUpdater:
    def __init__(self) -> None:
        self.scheduled_delays: list[float] = []
        self.update_calls: list[dict[str, object]] = []

    def get_version_info(self) -> dict[str, object]:
        return {
            "success": True,
            "is_git": True,
            "app_version": "2.0.0",
            "branch": "master",
            "current_commit": "abc1234",
            "current_commit_full": "abc1234000",
            "commit_author": "Tester",
            "commit_message": "stub commit",
            "commit_date": "2026-12-05",
            "remote_url": "https://example.com/weabot.git",
            "has_local_changes": False,
            "tracked_changes": [],
            "untracked_files": [],
            "is_updating": False,
            "pid": 9999,
            "restart_mode": "standalone",
        }

    def check_for_updates(self) -> dict[str, object]:
        return {
            **self.get_version_info(),
            "remote_commit": "def5678",
            "has_update": True,
            "commits_behind": 1,
            "changelog": [
                {
                    "hash": "def5678",
                    "author": "Tester",
                    "message": "feat: update",
                    "date": "2026-12-05",
                }
            ],
        }

    def execute_update(self, **kwargs: object) -> dict[str, object]:
        self.update_calls.append(dict(kwargs))
        return {
            "success": True,
            "updated": True,
            "restarted": bool(kwargs.get("restart", True)),
            "previous_commit": "abc1234",
            "new_commit": "def5678",
            "logs": ["[03:00:00] ok"],
            "message": "updated",
        }

    def schedule_restart(self, delay: float = 1.5) -> None:
        self.scheduled_delays.append(delay)


@pytest.mark.asyncio
async def test_system_update_endpoints_auth_and_validation(tmp_path: Path) -> None:
    stub = _StubUpdater()
    env = EnvSettings(
        _env_file=None,
        HOST="127.0.0.1",
        API_AUTH_TOKEN=SecretStr("tok_upd_999"),
        WEABOT_DATA_DIR=tmp_path / "data",
        WEABOT_LOG_DIR=tmp_path / "logs",
    )
    app = create_app(env=env, start_coordinator=False, updater=stub)  # type: ignore[arg-type]

    async with app.router.lifespan_context(app):
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
            r_health = await client.get("/api/health")
            assert r_health.status_code == 200
            assert isinstance(r_health.json()["pid"], int)

            # Reject unauthenticated requests on all 4 system endpoints
            assert (await client.get("/api/system/version")).status_code == 401
            assert (await client.post("/api/system/check-update")).status_code == 401
            assert (await client.post("/api/system/update", json={})).status_code == 401
            assert (await client.post("/api/system/restart", json={})).status_code == 401

            headers = {"Authorization": "Bearer tok_upd_999"}

            r_ver = await client.get("/api/system/version", headers=headers)
            assert r_ver.status_code == 200
            assert r_ver.json()["current_commit"] == "abc1234"

            r_chk = await client.post("/api/system/check-update", headers=headers)
            assert r_chk.status_code == 200
            assert r_chk.json()["has_update"] is True
            assert r_chk.json()["commits_behind"] == 1

            r_upd = await client.post(
                "/api/system/update",
                json={"restart": False, "install_deps": True, "build_frontend": False, "force": False, "stash_local": True},
                headers=headers,
            )
            assert r_upd.status_code == 200
            assert r_upd.json()["new_commit"] == "def5678"
            assert stub.update_calls == [
                {
                    "restart": False,
                    "install_deps": True,
                    "build_frontend": False,
                    "force": False,
                    "stash_local": True,
                }
            ]

            # Invalid restart delay rejected with 422
            r_bad_rst = await client.post("/api/system/restart", json={"delay": 0.1}, headers=headers)
            assert r_bad_rst.status_code == 422

            r_rst = await client.post("/api/system/restart", json={"delay": 1.5}, headers=headers)
            assert r_rst.status_code == 200
            assert r_rst.json()["restarted"] is True
            assert stub.scheduled_delays == [1.5]
