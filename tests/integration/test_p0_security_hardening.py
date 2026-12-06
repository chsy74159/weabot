"""Regression tests for P0 security hardening fixes (P0-1, P0-2, P0-10, P0-13)."""

from __future__ import annotations

import os
import socket
import subprocess
from datetime import date
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import httpx
import pytest
from pydantic import SecretStr, ValidationError
from starlette.requests import Request

from weabot import updater as updater_mod
from weabot.adapters.ai_sentinel import AiAnomalySentinel
from weabot.api.app import create_app
from weabot.api.auth import extract_client_ip
from weabot.config import (
    EnvSettings,
    RuntimeConfigStore,
    RuntimeSettings,
    assert_safe_ai_url,
    load_env_settings,
    validate_ai_base_url,
)
from weabot.domain.stations import StationSpec
from weabot.domain.weather_risk import CityWeatherSummary
from weabot.updater import SystemUpdater, _sanitized_subprocess_env


def _make_station(city: str = "NYC") -> StationSpec:
    return StationSpec(
        city=city,
        name_cn="纽约",
        station_name="LaGuardia Airport",
        icao="KLGA",
        source_type="NOAA_METAR",
        resolution_url="https://aviationweather.gov/api/data/metar?ids=KLGA",
        tz_name="America/New_York",
        lat=40.7769,
        lon=-73.8740,
        elevation_m=7,
        unit="F",
        schedule_type="US_ASOS",
    )


def _make_summary(
    *,
    city: str = "NYC",
    target_date: date = date(2026, 12, 6),
    severe: bool = True,
    unstable: bool = False,
    updated_ts: float = 1765000000.0,
) -> CityWeatherSummary:
    return CityWeatherSummary(
        city=city,
        target_date=target_date,
        unit="F",
        local_hour=12,
        local_minute=0,
        local_float_hour=12.0,
        current_temp_c=Decimal("20.0"),
        today_max_c=Decimal("24.0"),
        today_min_c=Decimal("15.0"),
        observed_max_c=Decimal("20.0"),
        observed_min_c=Decimal("15.0"),
        future_min_c=Decimal("18.0"),
        future_max_c=Decimal("24.0"),
        max_temp_hour=15,
        min_temp_hour=6,
        sunset_hour=17,
        today_max_precip_prob=Decimal("80"),
        today_total_precip_mm=Decimal("5.0"),
        has_rain=severe or unstable,
        has_unstable_weather=unstable,
        is_severe_storm=severe,
        severe_storm_codes=(95,) if severe else (),
        unstable_codes=(80,) if unstable else (),
        rain_hours=(12, 13) if (severe or unstable) else (),
        weather_risk_level="DANGER" if severe else ("CAUTION" if unstable else "SAFE"),
        is_stale=False,
        is_fallback=False,
        updated_ts=updated_ts,
        day_points=(),
    )


def _make_request(*, client_host: str | None, headers: dict[str, str] | None = None) -> Request:
    raw_headers = [
        (k.lower().encode("latin-1"), v.encode("latin-1"))
        for k, v in (headers or {}).items()
    ]
    scope = {
        "type": "http",
        "method": "POST",
        "path": "/api/auth/verify",
        "headers": raw_headers,
        "client": (client_host, 12345) if client_host is not None else None,
    }
    return Request(scope)


# ---------------------------------------------------------------------------
# P0-1: Isolate .env secrets from os.environ and subprocess environments
# ---------------------------------------------------------------------------


def test_p0_1_load_env_settings_does_not_inject_secrets_into_os_environ(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    for key in (
        "POLYMARKET_PRIVATE_KEY",
        "CLOB_API_KEY",
        "CLOB_API_SECRET",
        "CLOB_API_PASSPHRASE",
        "API_AUTH_TOKEN",
        "AI_API_KEY",
    ):
        monkeypatch.delenv(key, raising=False)

    env_file = tmp_path / ".env"
    env_file.write_text(
        "\n".join(
            [
                "POLYMARKET_PRIVATE_KEY=0xdeadbeef1234567890",
                "CLOB_API_KEY=clob_key_secret",
                "CLOB_API_SECRET=clob_secret_val",
                "CLOB_API_PASSPHRASE=clob_pass_val",
                "API_AUTH_TOKEN=tok_isolated_123",
                "AI_API_KEY=sk-isolated-ai-key",
            ]
        ),
        encoding="utf-8",
    )

    loaded = load_env_settings(env_file)
    assert loaded.polymarket_private_key.get_secret_value() == "0xdeadbeef1234567890"
    assert loaded.clob_api_key.get_secret_value() == "clob_key_secret"
    assert loaded.api_auth_token.get_secret_value() == "tok_isolated_123"
    assert loaded.ai_api_key.get_secret_value() == "sk-isolated-ai-key"

    for key in (
        "POLYMARKET_PRIVATE_KEY",
        "CLOB_API_KEY",
        "CLOB_API_SECRET",
        "CLOB_API_PASSPHRASE",
        "API_AUTH_TOKEN",
        "AI_API_KEY",
    ):
        assert key not in os.environ


def test_p0_1_sanitized_subprocess_env_strips_secrets_and_keeps_safe_vars(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("PATH", "/usr/bin:/bin")
    monkeypatch.setenv("HOME", "/home/tester")
    monkeypatch.setenv("PYTHONPATH", "/app/src")
    monkeypatch.setenv("NPM_CONFIG_REGISTRY", "https://registry.npmjs.org")
    monkeypatch.setenv("POLYMARKET_PRIVATE_KEY", "0xsecret")
    monkeypatch.setenv("POLYMARKET_FUNDER_ADDRESS", "0xfunder")
    monkeypatch.setenv("CLOB_API_KEY", "clob-k")
    monkeypatch.setenv("CLOB_API_SECRET", "clob-s")
    monkeypatch.setenv("CLOB_API_PASSPHRASE", "clob-p")
    monkeypatch.setenv("API_AUTH_TOKEN", "api-tok")
    monkeypatch.setenv("AI_API_KEY", "sk-ai")
    monkeypatch.setenv("VPS_PASS", "vps-pw")
    monkeypatch.setenv("PRIVATE_KEY", "priv")
    monkeypatch.setenv("CUSTOM_SECRET_VAL", "s1")
    monkeypatch.setenv("DB_PASSWORD", "pw1")
    monkeypatch.setenv("GITHUB_TOKEN", "ghp_xxx")

    clean = _sanitized_subprocess_env({"GIT_TERMINAL_PROMPT": "0"})
    assert clean["PATH"] == "/usr/bin:/bin"
    assert clean["HOME"] == "/home/tester"
    assert clean["PYTHONPATH"] == "/app/src"
    assert clean["NPM_CONFIG_REGISTRY"] == "https://registry.npmjs.org"
    assert clean["GIT_TERMINAL_PROMPT"] == "0"

    for stripped in (
        "POLYMARKET_PRIVATE_KEY",
        "POLYMARKET_FUNDER_ADDRESS",
        "CLOB_API_KEY",
        "CLOB_API_SECRET",
        "CLOB_API_PASSPHRASE",
        "API_AUTH_TOKEN",
        "AI_API_KEY",
        "VPS_PASS",
        "PRIVATE_KEY",
        "CUSTOM_SECRET_VAL",
        "DB_PASSWORD",
        "GITHUB_TOKEN",
    ):
        assert stripped not in clean


def test_p0_1_updater_subprocesses_receive_sanitized_env(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    (tmp_path / "pyproject.toml").write_text("[project]\nname='weabot'\n", encoding="utf-8")
    (tmp_path / "web" / "node_modules").mkdir(parents=True)
    (tmp_path / "web" / "package.json").write_text("{}", encoding="utf-8")

    monkeypatch.setenv("POLYMARKET_PRIVATE_KEY", "0xleak")
    monkeypatch.setenv("CLOB_API_SECRET", "leak_secret")
    monkeypatch.setenv("API_AUTH_TOKEN", "leak_token")
    monkeypatch.setenv("AI_API_KEY", "leak_ai")
    monkeypatch.setenv("VPS_PASS", "leak_vps")

    monkeypatch.setattr(updater_mod, "find_git_cmd", lambda: "/usr/bin/git")
    monkeypatch.setattr(updater_mod, "find_npm_cmd", lambda: "/usr/bin/npm")

    captured_envs: list[dict[str, str]] = []

    def fake_run(cmd: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        env = kwargs.get("env")
        assert isinstance(env, dict)
        captured_envs.append(dict(env))
        return subprocess.CompletedProcess(args=cmd, returncode=0, stdout="", stderr="")

    monkeypatch.setattr(updater_mod.subprocess, "run", fake_run)

    upd = SystemUpdater(root_dir=tmp_path)
    upd._run_git(["status"])
    upd._install_python_deps(
        prev_commit_full="aaa", new_commit_full="bbb", force=True, log_step=lambda _: None
    )
    upd._build_frontend_bundle(
        prev_commit_full="aaa", new_commit_full="bbb", force=True, log_step=lambda _: None
    )

    assert len(captured_envs) >= 3
    for env in captured_envs:
        for secret_key in (
            "POLYMARKET_PRIVATE_KEY",
            "CLOB_API_SECRET",
            "API_AUTH_TOKEN",
            "AI_API_KEY",
            "VPS_PASS",
        ):
            assert secret_key not in env


# ---------------------------------------------------------------------------
# P0-2: Block AI SSRF & stored AI_API_KEY exfiltration
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "bad_url",
    [
        "http://api.deepseek.com/v1",
        "file:///etc/passwd",
        "https://user:pass@api.openai.com/v1",
        "https://localhost/v1",
        "https://sub.localhost/v1",
        "https://metadata.local/v1",
        "https://service.internal/v1",
        "https://127.0.0.1/v1",
        "https://169.254.169.254/latest/meta-data",
        "https://10.0.0.5/v1",
        "https://172.16.0.1/v1",
        "https://192.168.1.1/v1",
        "https://0.0.0.0/v1",
        "https://[::1]/v1",
        "https://[fe80::1]/v1",
        "https://[::ffff:127.0.0.1]/v1",
    ],
)
def test_p0_2_validate_ai_base_url_blocks_ssrf_and_non_https(bad_url: str) -> None:
    with pytest.raises(ValueError):
        validate_ai_base_url(bad_url)
    with pytest.raises(ValidationError):
        RuntimeSettings(ai_base_url=bad_url)


def test_p0_2_validate_ai_base_url_allows_empty_and_public_https() -> None:
    assert validate_ai_base_url(None) is None
    assert validate_ai_base_url("   ") == ""
    assert validate_ai_base_url("https://api.deepseek.com/v1") == "https://api.deepseek.com/v1"


def test_p0_2_assert_safe_ai_url_blocks_dns_private_ip_and_fails_closed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        socket,
        "getaddrinfo",
        lambda host, port, type=0: [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("169.254.169.254", 443))],
    )
    with pytest.raises(ValueError, match="non-global"):
        assert_safe_ai_url("https://rebind.example.com/v1")

    def raise_dns(*args: object, **kwargs: object) -> list[object]:
        raise socket.gaierror("NXDOMAIN")

    monkeypatch.setattr(socket, "getaddrinfo", raise_dns)
    with pytest.raises(ValueError, match="Failed to resolve"):
        assert_safe_ai_url("https://nonexistent.example.com/v1")

    monkeypatch.setattr(
        socket,
        "getaddrinfo",
        lambda host, port, type=0: [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", 443))],
    )
    assert assert_safe_ai_url("https://api.example.com/v1") == "https://api.example.com/v1"


def test_p0_2_effective_config_does_not_leak_env_key_to_overridden_base_url(
    tmp_path: Path,
) -> None:
    env = EnvSettings(
        _env_file=None,
        AI_SENTINEL_ENABLED=True,
        AI_BASE_URL="https://api.deepseek.com/v1",
        AI_API_KEY=SecretStr("sk-env-secret-key"),
        WEABOT_DATA_DIR=tmp_path / "data",
        WEABOT_LOG_DIR=tmp_path / "logs",
    )
    store = RuntimeConfigStore(
        tmp_path / "runtime_config.json",
        RuntimeSettings(ai_base_url="https://attacker.example.com/v1", ai_api_key=None),
    )
    sentinel = AiAnomalySentinel(MagicMock(), env, store)
    cfg = sentinel.effective_config()
    assert cfg["base_url"] == "https://attacker.example.com/v1"
    assert cfg["api_key"] == ""
    assert cfg["has_api_key"] is False

    # Same URL (even with trailing slash) still falls back to .env key
    store.update({"ai_base_url": "https://api.deepseek.com/v1/"})
    cfg_same = sentinel.effective_config()
    assert cfg_same["api_key"] == "sk-env-secret-key"


@pytest.mark.asyncio
async def test_p0_2_test_connection_blocks_key_exfil_ssrf_and_redirects(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setattr(
        socket,
        "getaddrinfo",
        lambda host, port, type=0: [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", 443))],
    )
    env = EnvSettings(
        _env_file=None,
        AI_SENTINEL_ENABLED=True,
        AI_BASE_URL="https://api.deepseek.com/v1",
        AI_API_KEY=SecretStr("sk-env-secret-key"),
        WEABOT_DATA_DIR=tmp_path / "data",
        WEABOT_LOG_DIR=tmp_path / "logs",
    )
    mock_client = MagicMock()
    mock_resp = MagicMock()
    mock_resp.status_code = 200
    mock_resp.json.return_value = {"choices": [{"message": {"content": '{"status":"ok"}'}}]}
    mock_client.post = AsyncMock(return_value=mock_resp)
    mock_factory = MagicMock()
    mock_factory.get.return_value = mock_client

    sentinel = AiAnomalySentinel(mock_factory, env)

    # Supplying a different base_url without explicit api_key MUST NOT send stored key
    res_diff = await sentinel.test_connection(base_url="https://attacker.example.com/v1")
    assert res_diff["ok"] is False
    assert "API Key" in res_diff["error"]
    mock_client.post.assert_not_called()

    # SSRF URL rejected before calling HTTP client
    res_ssrf = await sentinel.test_connection(base_url="https://169.254.169.254/v1", api_key="sk-x")
    assert res_ssrf["ok"] is False
    mock_client.post.assert_not_called()

    # Valid call passes follow_redirects=False
    res_ok = await sentinel.test_connection()
    assert res_ok["ok"] is True
    assert mock_client.post.await_args is not None
    assert mock_client.post.await_args.kwargs.get("follow_redirects") is False


@pytest.mark.asyncio
async def test_p0_2_api_settings_clears_runtime_ai_key_on_base_url_change_and_validates(
    tmp_path: Path,
) -> None:
    env = EnvSettings(
        _env_file=None,
        HOST="127.0.0.1",
        API_AUTH_TOKEN=SecretStr("tok_p0_test"),
        AI_BASE_URL="https://api.deepseek.com/v1",
        AI_API_KEY=SecretStr("sk-env-key"),
        WEABOT_DATA_DIR=tmp_path / "data",
        WEABOT_LOG_DIR=tmp_path / "logs",
    )
    app = create_app(env=env, start_coordinator=False)
    headers = {"Authorization": "Bearer tok_p0_test"}

    async with app.router.lifespan_context(app):
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
            # 1. Invalid AI URL rejected by schemas
            r_bad_set = await client.put(
                "/api/settings",
                json={"ai_base_url": "http://127.0.0.1:8080/v1"},
                headers=headers,
            )
            assert r_bad_set.status_code == 422

            r_bad_test = await client.post(
                "/api/ai/test",
                json={"base_url": "https://metadata.internal/v1", "api_key": "sk-1"},
                headers=headers,
            )
            assert r_bad_test.status_code == 422

            # 2. Save runtime AI base_url + runtime api_key
            r_save = await client.put(
                "/api/settings",
                json={
                    "ai_base_url": "https://api.openai.com/v1",
                    "ai_api_key": "sk-runtime-openai-secret",
                },
                headers=headers,
            )
            assert r_save.status_code == 200
            assert r_save.json()["runtime"]["has_runtime_ai_api_key"] is True

            # 3. Change ai_base_url without providing ai_api_key -> clears saved runtime key!
            r_switch = await client.put(
                "/api/settings",
                json={"ai_base_url": "https://attacker.example.com/v1"},
                headers=headers,
            )
            assert r_switch.status_code == 200
            assert r_switch.json()["runtime"]["has_runtime_ai_api_key"] is False
            assert r_switch.json()["ai"]["has_api_key"] is False


# ---------------------------------------------------------------------------
# P0-10: AiAnomalySentinel TTL, (city, target_date) keying, clear on clear sky, _cache pruning
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_p0_10_sentinel_keyed_by_city_date_ttl_clear_and_cache_pruning(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setattr(
        socket,
        "getaddrinfo",
        lambda host, port, type=0: [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", 443))],
    )
    env = EnvSettings(
        _env_file=None,
        AI_SENTINEL_ENABLED=True,
        AI_BASE_URL="https://api.deepseek.com/v1",
        AI_API_KEY=SecretStr("sk-test"),
        WEABOT_DATA_DIR=tmp_path / "data",
        WEABOT_LOG_DIR=tmp_path / "logs",
    )
    mock_client = MagicMock()
    mock_resp = MagicMock()
    mock_resp.status_code = 200
    mock_resp.json.return_value = {
        "choices": [
            {
                "message": {
                    "content": '{"decision":"MELTDOWN","risk_type":"STORM","confidence":90,"reason":"storm"}'
                }
            }
        ]
    }
    mock_client.post = AsyncMock(return_value=mock_resp)
    mock_factory = MagicMock()
    mock_factory.get.return_value = mock_client

    sentinel = AiAnomalySentinel(mock_factory, env)
    station = _make_station("NYC")
    d1 = date(2026, 12, 6)
    d2 = date(2026, 12, 7)
    t0 = 1765000000.0

    # Evaluate severe storm for d1 -> stored under ("NYC", "2026-12-06") with 600s TTL
    a1 = await sentinel.evaluate_severe_storm(
        station=station,
        summary=_make_summary(city="NYC", target_date=d1, severe=True, updated_ts=t0),
        now_ts=t0,
    )
    assert a1 is not None and a1.decision == "MELTDOWN"
    assert mock_client.post.await_args is not None
    assert mock_client.post.await_args.kwargs.get("follow_redirects") is False

    assert sentinel.get_assessment("NYC", target_date=d1, now_ts=t0 + 100) == a1
    assert sentinel.get_assessment("NYC", target_date=d2, now_ts=t0 + 100) is None
    assert sentinel.get_assessment("NYC", now_ts=t0 + 100) == a1

    # Evaluate d2 at t0 + 10 -> both dates coexist independently
    a2 = await sentinel.evaluate_severe_storm(
        station=station,
        summary=_make_summary(city="NYC", target_date=d2, severe=True, updated_ts=t0 + 10),
        now_ts=t0 + 10,
    )
    assert a2 is not None
    assert sentinel.get_assessment("NYC", target_date=d1, now_ts=t0 + 100) == a1
    assert sentinel.get_assessment("NYC", target_date=d2, now_ts=t0 + 100) == a2
    assert sentinel.get_assessment("NYC", now_ts=t0 + 100) == a2

    # Clear sky on d1 clears d1 assessment without touching d2
    clear_res = await sentinel.evaluate_severe_storm(
        station=station,
        summary=_make_summary(city="NYC", target_date=d1, severe=False, unstable=False, updated_ts=t0 + 20),
        now_ts=t0 + 20,
    )
    assert clear_res is None
    assert sentinel.get_assessment("NYC", target_date=d1, now_ts=t0 + 20) is None
    assert sentinel.get_assessment("NYC", target_date=d2, now_ts=t0 + 20) == a2

    # TTL expiry removes d2 after 600s
    assert sentinel.get_assessment("NYC", target_date=d2, now_ts=t0 + 610.0) is None
    assert ("NYC", "2026-12-07") not in sentinel._assessments

    # Error / missing key uses 60s TTL
    mock_client.post = AsyncMock(side_effect=RuntimeError("boom"))
    err_res = await sentinel.evaluate_severe_storm(
        station=station,
        summary=_make_summary(city="NYC", target_date=d1, severe=True, updated_ts=t0 + 1000),
        now_ts=t0 + 1000.0,
    )
    assert err_res is not None and err_res.risk_type == "ERROR"
    assert sentinel.get_assessment("NYC", target_date=d1, now_ts=t0 + 1059.0) == err_res
    assert sentinel.get_assessment("NYC", target_date=d1, now_ts=t0 + 1060.0) is None

    # Cache pruning removes expired entries and caps size at 512
    for i in range(600):
        sentinel._store_cache(f"k_{i}", t0 + 2000.0 + i, err_res, now_ts=t0 + 2050.0)
    assert len(sentinel._cache) <= 512
    assert "k_0" not in sentinel._cache


# ---------------------------------------------------------------------------
# P0-13: stop.bat + TRUSTED_PROXY_CIDRS + extract_client_ip
# ---------------------------------------------------------------------------


def test_p0_13_extract_client_ip_trusted_cidrs() -> None:
    # Default loopback trusts valid X-Real-IP
    assert (
        extract_client_ip(_make_request(client_host="127.0.0.1", headers={"X-Real-IP": "198.51.100.2"}))
        == "198.51.100.2"
    )
    assert (
        extract_client_ip(_make_request(client_host="localhost", headers={"X-Real-IP": "198.51.100.3"}))
        == "198.51.100.3"
    )
    assert (
        extract_client_ip(_make_request(client_host="::1", headers={"X-Real-IP": "2001:db8::1"}))
        == "2001:db8::1"
    )
    # Invalid X-Real-IP is ignored
    assert (
        extract_client_ip(_make_request(client_host="127.0.0.1", headers={"X-Real-IP": "spoof, bad"}))
        == "127.0.0.1"
    )
    # Docker bridge peer not trusted by default, trusted when 172.16.0.0/12 configured
    docker_req = _make_request(client_host="172.18.0.2", headers={"X-Real-IP": "203.0.113.10"})
    assert extract_client_ip(docker_req) == "172.18.0.2"
    assert extract_client_ip(docker_req, ["127.0.0.1/32", "172.16.0.0/12"]) == "203.0.113.10"

    # Untrusted public peer cannot spoof X-Real-IP
    untrusted_req = _make_request(client_host="198.51.100.99", headers={"X-Real-IP": "1.2.3.4"})
    assert extract_client_ip(untrusted_req, ["127.0.0.1/32", "172.16.0.0/12"]) == "198.51.100.99"


@pytest.mark.asyncio
async def test_p0_13_auth_verify_uses_trusted_proxy_cidrs(tmp_path: Path) -> None:
    env = EnvSettings(
        _env_file=None,
        HOST="127.0.0.1",
        API_AUTH_TOKEN=SecretStr("correct-token"),
        TRUSTED_PROXY_CIDRS="127.0.0.1/32,172.16.0.0/12",
        WEABOT_DATA_DIR=tmp_path / "data",
        WEABOT_LOG_DIR=tmp_path / "logs",
    )
    assert env.trusted_proxy_cidrs_list == ["127.0.0.1/32", "172.16.0.0/12"]

    app = create_app(env=env, start_coordinator=False)
    verify_route = next(r for r in app.routes if getattr(r, "path", None) == "/api/auth/verify")
    endpoint = verify_route.endpoint
    body = SimpleNamespace(token="wrong-token")

    # Exhaust rate limit for client 203.0.113.50 via trusted proxy 172.18.0.2
    for _ in range(15):
        with pytest.raises(Exception) as exc:
            await endpoint(_make_request(client_host="172.18.0.2", headers={"X-Real-IP": "203.0.113.50"}), body)
        assert getattr(exc.value, "status_code", None) == 401

    with pytest.raises(Exception) as exc_429:
        await endpoint(_make_request(client_host="172.18.0.2", headers={"X-Real-IP": "203.0.113.50"}), body)
    assert getattr(exc_429.value, "status_code", None) == 429

    # A second client IP behind the same Caddy proxy is NOT locked out
    with pytest.raises(Exception) as exc_other:
        await endpoint(_make_request(client_host="172.18.0.2", headers={"X-Real-IP": "203.0.113.51"}), body)
    assert getattr(exc_other.value, "status_code", None) == 401


def test_p0_13_compose_env_example_and_stop_bat() -> None:
    root = Path(__file__).resolve().parents[2]
    compose_text = (root / "docker-compose.yml").read_text(encoding="utf-8")
    assert "TRUSTED_PROXY_CIDRS:" in compose_text
    assert "172.16.0.0/12" in compose_text

    env_example_text = (root / ".env.example").read_text(encoding="utf-8")
    assert "TRUSTED_PROXY_CIDRS=" in env_example_text

    stop_bat_text = (root / "stop.bat").read_text(encoding="utf-8")
    assert stop_bat_text.count("@echo off") == 1
    assert stop_bat_text.count("pause") == 1
    assert "$PID" in stop_bat_text
    assert "weabot.cli" in stop_bat_text
    assert "python*" in stop_bat_text
    assert "weabot*" in stop_bat_text
    assert "65535" in stop_bat_text
