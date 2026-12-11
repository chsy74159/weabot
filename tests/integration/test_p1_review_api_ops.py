"""Regression tests for P1 review fixes #19, #20, and #21 (API, Auth, Config, Updater, Ops)."""

from __future__ import annotations

import logging
import subprocess
from pathlib import Path
from unittest.mock import MagicMock

import httpx
import pytest
from eth_account import Account
from fastapi.testclient import TestClient
from pydantic import SecretStr
from starlette.websockets import WebSocketDisconnect

from weabot import cli as cli_mod
from weabot import updater as updater_mod
from weabot.api.app import create_app
from weabot.config import EnvSettings, RuntimeConfigStore, RuntimeSettings
from weabot.updater import SystemUpdater

ROOT_DIR = Path(__file__).resolve().parents[2]


def _cp(returncode: int = 0, stdout: str = "", stderr: str = "") -> subprocess.CompletedProcess[str]:
    return subprocess.CompletedProcess(args=["git"], returncode=returncode, stdout=stdout, stderr=stderr)


def _make_env(
    tmp_path: Path,
    *,
    token: str = "tok_p1_review_secret_0123456789abcdef",
    proxy_url: str = "",
) -> EnvSettings:
    pk = Account.create().key.to_0x_hex()
    return EnvSettings(
        _env_file=None,
        HOST="127.0.0.1",
        API_AUTH_TOKEN=SecretStr(token),
        POLYMARKET_PRIVATE_KEY=SecretStr(pk),
        PROXY_ENABLED=bool(proxy_url),
        PROXY_URL=proxy_url,
        WEABOT_DATA_DIR=tmp_path / "data",
        WEABOT_LOG_DIR=tmp_path / "logs",
    )


# ---------------------------------------------------------------------------
# #19: GET /api/health auth rate-limiter & non-loopback short token warning
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_p1_19_health_enforces_rate_limiter_when_auth_headers_present(tmp_path: Path) -> None:
    env = _make_env(tmp_path, token="tok_health_secret_1234567890abcdef")
    app = create_app(env=env, start_coordinator=False)

    async with app.router.lifespan_context(app):
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
            attacker_ip = {"X-Real-IP": "198.51.100.77"}
            other_ip = {"X-Real-IP": "198.51.100.88"}

            # 10 invalid attempts via X-API-Token, then a valid attempt clears failure history
            for _ in range(10):
                r_fail = await client.get(
                    "/api/health",
                    headers={**other_ip, "X-API-Token": "wrong-tok"},
                )
                assert r_fail.status_code == 200
                assert set(r_fail.json().keys()) == {"status", "pid"}

            r_ok_reset = await client.get(
                "/api/health",
                headers={**other_ip, "X-API-Token": "tok_health_secret_1234567890abcdef"},
            )
            assert r_ok_reset.status_code == 200
            assert r_ok_reset.json()["signer_ready"] is True

            # 15 invalid attempts from attacker_ip on /api/health -> blocked on 16th with 429
            for _ in range(15):
                r_bad = await client.get(
                    "/api/health",
                    headers={**attacker_ip, "Authorization": "Bearer bad_tok"},
                )
                assert r_bad.status_code == 200
                assert set(r_bad.json().keys()) == {"status", "pid"}

            r_429 = await client.get(
                "/api/health",
                headers={
                    **attacker_ip,
                    "Authorization": "Bearer tok_health_secret_1234567890abcdef",
                },
            )
            assert r_429.status_code == 429
            assert int(r_429.headers["Retry-After"]) >= 1

            # Unauthenticated /api/health probe without auth headers remains unaffected
            r_probe = await client.get("/api/health", headers=attacker_ip)
            assert r_probe.status_code == 200
            assert set(r_probe.json().keys()) == {"status", "pid"}


def test_p1_19_cli_warns_on_short_token_when_non_loopback(
    tmp_path: Path, caplog: pytest.LogCaptureFixture, capsys: pytest.CaptureFixture[str]
) -> None:
    short_env = EnvSettings(
        _env_file=None,
        HOST="0.0.0.0",
        API_AUTH_TOKEN=SecretStr("short_token_123"),
        WEABOT_DATA_DIR=tmp_path / "data",
        WEABOT_LOG_DIR=tmp_path / "logs",
    )
    with caplog.at_level(logging.WARNING, logger="weabot.cli"):
        cli_mod.validate_startup_security(short_env)

    captured = capsys.readouterr()
    assert "shorter than 32" in captured.err
    assert any("shorter than 32" in rec.message for rec in caplog.records)

    # Strong token (>= 32 chars) emits no short-token warning
    caplog.clear()
    strong_env = EnvSettings(
        _env_file=None,
        HOST="0.0.0.0",
        API_AUTH_TOKEN=SecretStr("a" * 32),
        WEABOT_DATA_DIR=tmp_path / "data2",
        WEABOT_LOG_DIR=tmp_path / "logs2",
    )
    with caplog.at_level(logging.WARNING, logger="weabot.cli"):
        cli_mod.validate_startup_security(strong_env)
    assert not caplog.records


# ---------------------------------------------------------------------------
# #20: Proxy credential redaction & preservation on PUT /api/settings
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_p1_20_proxy_credential_redaction_and_no_overwrite(tmp_path: Path) -> None:
    rt = RuntimeSettings(proxy_url="http://alice:supersecret@127.0.0.1:7897")
    dumped = rt.safe_dump_json()
    assert dumped["proxy_url"] == "http://***@127.0.0.1:7897"
    assert "supersecret" not in str(dumped)

    env = _make_env(tmp_path)
    app = create_app(env=env, start_coordinator=False)
    headers = {"Authorization": f"Bearer {env.api_auth_token.get_secret_value()}"}

    async with app.router.lifespan_context(app):
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
            # 1. Save proxy with credentials
            r_set = await client.put(
                "/api/settings",
                json={
                    "proxy_enabled": True,
                    "proxy_url": "socks5h://bob:topsecret@127.0.0.1:1080",
                    "proxy_weather": False,
                },
                headers=headers,
            )
            assert r_set.status_code == 200
            body_set = r_set.json()
            assert body_set["runtime"]["proxy_url"] == "socks5h://***@127.0.0.1:1080"
            assert body_set["proxy"]["url"] == "socks5h://***@127.0.0.1:1080"
            assert "topsecret" not in r_set.text

            # 2. Resubmitting redacted ***@ URL while toggling proxy_weather preserves raw creds
            r_upd = await client.put(
                "/api/settings",
                json={
                    "proxy_enabled": True,
                    "proxy_url": "socks5h://***@127.0.0.1:1080",
                    "proxy_weather": True,
                },
                headers=headers,
            )
            assert r_upd.status_code == 200
            assert r_upd.json()["proxy"]["weather"] is True
            assert r_upd.json()["runtime"]["proxy_url"] == "socks5h://***@127.0.0.1:1080"

            # Verify raw credentials survived in RuntimeConfigStore & HttpClientFactory
            assert app.state.coordinator.http_factory.raw_proxy_url() == (
                "socks5h://bob:topsecret@127.0.0.1:1080"
            )
            reloaded = RuntimeConfigStore(tmp_path / "data" / "runtime_config.json")
            assert reloaded.settings.proxy_url == "socks5h://bob:topsecret@127.0.0.1:1080"

    settings_tsx = (ROOT_DIR / "web" / "src" / "pages" / "SettingsPage.tsx").read_text(
        encoding="utf-8"
    )
    assert "proxyUrlDirty" in settings_tsx


# ---------------------------------------------------------------------------
# #21: WS shutdown tracking, updater stash rollback, deploy/Docker/frontend checks
# ---------------------------------------------------------------------------


def test_p1_21_ws_tracking_and_closed_on_restart_and_shutdown(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    env = _make_env(tmp_path)
    app = create_app(env=env, start_coordinator=False)
    headers = {"Authorization": f"Bearer {env.api_auth_token.get_secret_value()}"}

    monkeypatch.setattr(app.state.updater, "schedule_restart", lambda delay=1.5: (True, "ok"))

    with TestClient(app) as client:
        ticket = client.post("/api/auth/ws-ticket", headers=headers).json()["ticket"]
        with client.websocket_connect(f"/ws?ticket={ticket}") as ws:
            snap = ws.receive_json()
            assert snap["type"] == "snapshot"
            assert len(app.state.active_ws_sockets) == 1

            # Triggering /api/system/restart proactively closes active /ws clients
            r_rst = client.post("/api/system/restart", json={"delay": 1.5}, headers=headers)
            assert r_rst.status_code == 200
            with pytest.raises(WebSocketDisconnect):
                ws.receive_text()

        assert len(app.state.active_ws_sockets) == 0


def test_p1_21_updater_preserves_stash_until_success_and_reapplies_on_rollback(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    (tmp_path / "src" / "weabot").mkdir(parents=True)
    upd = SystemUpdater(root_dir=tmp_path)

    stash_seq = iter(["", "new_stash_sha"])
    monkeypatch.setattr(
        upd,
        "get_version_info",
        lambda: {
            "success": True,
            "is_git": True,
            "branch": "master",
            "current_commit": "aaa1111",
            "current_commit_full": "aaa1111full",
            "has_local_changes": True,
        },
    )
    restart_mock = MagicMock()
    monkeypatch.setattr(upd, "schedule_restart", restart_mock)

    git_calls: list[list[str]] = []

    def fake_git(args: list[str], timeout: int = 30) -> subprocess.CompletedProcess[str]:
        git_calls.append(args)
        if args == ["rev-parse", "-q", "--verify", "refs/stash"]:
            return _cp(0, next(stash_seq, "new_stash_sha"))
        if args == ["rev-parse", "HEAD"]:
            return _cp(0, "bbb2222full\n")
        return _cp(0, "ok")

    monkeypatch.setattr(upd, "_run_git", fake_git)
    monkeypatch.setattr(
        updater_mod.subprocess,
        "run",
        lambda cmd, **kwargs: subprocess.CompletedProcess(
            args=cmd, returncode=1, stdout="", stderr="SyntaxError: bad"
        ),
    )

    res = upd.execute_update(restart=True, stash_local=True)
    assert res["success"] is False
    restart_mock.assert_not_called()

    # Step 3 used `stash apply` (not `pop`), never dropped, rolled back HEAD, and re-applied + dropped stash
    assert ["stash", "apply"] in git_calls
    assert ["stash", "pop"] not in git_calls
    reset_idx = git_calls.index(["reset", "--hard", "aaa1111full"])
    reapply_indices = [i for i, c in enumerate(git_calls) if c == ["stash", "apply"]]
    assert len(reapply_indices) == 2
    assert reapply_indices[1] > reset_idx
    assert git_calls.index(["stash", "drop"]) > reapply_indices[1]


def test_p1_21_deploy_docker_cli_and_modal_hardening() -> None:
    backup_service = (ROOT_DIR / "deploy" / "weabot-backup.service").read_text(encoding="utf-8")
    assert "ReadWritePaths=/opt/weabot/backups /opt/weabot/data" in backup_service

    backup_sh = (ROOT_DIR / "deploy" / "backup-sqlite.sh").read_text(encoding="utf-8")
    assert 'PRAGMA quick_check;' in backup_sh
    assert "grep -qx ok" in backup_sh

    compose_text = (ROOT_DIR / "docker-compose.yml").read_text(encoding="utf-8")
    assert "./data:/app/data" in compose_text
    assert "./logs:/app/logs" in compose_text
    assert "weabot_data:" not in compose_text
    assert "weabot_logs:" not in compose_text

    readme_text = (ROOT_DIR / "README.md").read_text(encoding="utf-8")
    assert "10001:10001" in readme_text

    dockerfile_text = (ROOT_DIR / "Dockerfile").read_text(encoding="utf-8")
    assert "chown -R 10001:10001 /app/data /app/logs" in dockerfile_text

    cli_text = (ROOT_DIR / "src" / "weabot" / "cli.py").read_text(encoding="utf-8")
    assert "timeout_graceful_shutdown=5" in cli_text

    bootstrap_text = (ROOT_DIR / "deploy" / "bootstrap.sh").read_text(encoding="utf-8")
    assert "umask 077" in bootstrap_text
    assert "install -m 600" in bootstrap_text
    assert "API_AUTH_TOKEN=${TOKEN}" not in bootstrap_text
    assert "setup_22.x | bash" not in bootstrap_text
    assert "WEABOT_DOMAIN" in bootstrap_text and "WEABOT_DIR" in bootstrap_text
    su_lines = [ln for ln in bootstrap_text.splitlines() if "su -" in ln and " -c " in ln]
    assert len(su_lines) == 3
    for ln in su_lines:
        assert '-- _ "${WEABOT_DIR}"' in ln, f"missing dummy $0 after -- in su call: {ln}"

    modal_text = (ROOT_DIR / "web" / "src" / "components" / "SystemUpdateModal.tsx").read_text(
        encoding="utf-8"
    )
    assert "consecutiveOk" not in modal_text
    assert "if (sawDrop || pidChanged)" in modal_text
    assert "err instanceof TypeError" in modal_text
