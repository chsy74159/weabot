"""Regression tests for P1 security and operations hardening (P1-1 through P1-8)."""

from __future__ import annotations

import importlib.util
import io
import logging
import signal
import socket
import subprocess
import sys
from pathlib import Path
from types import ModuleType, SimpleNamespace
from unittest.mock import MagicMock

import httpx
import pytest
from fastapi.middleware.cors import CORSMiddleware
from fastapi.testclient import TestClient
from pydantic import SecretStr, ValidationError
from starlette.websockets import WebSocketDisconnect

from weabot import cli as cli_mod
from weabot import config as config_mod
from weabot import updater as updater_mod
from weabot.adapters.http_factory import HttpClientFactory
from weabot.api.app import create_app
from weabot.api.auth import IpAuthRateLimiter
from weabot.config import (
    EnvSettings,
    RuntimeConfigStore,
    RuntimeSettings,
    redact_url_credentials,
)
from weabot.logging_utils import SecretRedactionFilter, setup_logging
from weabot.updater import SystemUpdater, _validate_branch_name

ROOT_DIR = Path(__file__).resolve().parents[2]


def _cp(returncode: int = 0, stdout: str = "", stderr: str = "") -> subprocess.CompletedProcess[str]:
    return subprocess.CompletedProcess(args=["git"], returncode=returncode, stdout=stdout, stderr=stderr)


# ---------------------------------------------------------------------------
# P1-1: Global auth failure rate-limiting + bounded IP table
# ---------------------------------------------------------------------------


def test_p1_1_rate_limiter_bounded_ip_table_and_failure_tracking() -> None:
    limiter = IpAuthRateLimiter(max_attempts=3, window_seconds=60.0, max_keys=10_000)
    assert limiter.is_blocked("10.0.0.1", now_ts=100.0) == (False, 0)

    # 2 failures -> not yet blocked
    assert limiter.record_failure("10.0.0.1", now_ts=100.0) == (False, 0)
    assert limiter.record_failure("10.0.0.1", now_ts=101.0) == (False, 0)
    assert limiter.is_blocked("10.0.0.1", now_ts=102.0) == (False, 0)

    # 3rd failure -> blocked with Retry-After > 0
    blocked, retry_after = limiter.record_failure("10.0.0.1", now_ts=103.0)
    assert blocked is True
    assert retry_after >= 1
    assert limiter.is_blocked("10.0.0.1", now_ts=104.0)[0] is True

    # Window expires -> unblocked
    assert limiter.is_blocked("10.0.0.1", now_ts=161.0) == (False, 0)

    # Hard cap of 10,000 keys evicts oldest entries
    for i in range(10_050):
        limiter.record_failure(f"192.0.2.{i}", now_ts=200.0 + i * 0.001)
    assert len(limiter._hits) <= 10_000
    assert "192.0.2.0" not in limiter._hits
    assert "192.0.2.10049" in limiter._hits


@pytest.mark.asyncio
async def test_p1_1_http_auth_never_throttles_valid_traffic_and_blocks_brute_force(
    tmp_path: Path,
) -> None:
    env = EnvSettings(
        _env_file=None,
        HOST="127.0.0.1",
        API_AUTH_TOKEN=SecretStr("tok_valid_p1"),
        WEABOT_DATA_DIR=tmp_path / "data",
        WEABOT_LOG_DIR=tmp_path / "logs",
    )
    app = create_app(env=env, start_coordinator=False)
    valid_headers = {"Authorization": "Bearer tok_valid_p1"}
    bad_headers = {"Authorization": "Bearer wrong_tok", "X-Real-IP": "198.51.100.44"}

    async with app.router.lifespan_context(app):
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
            # 30 valid requests never trigger 429
            for _ in range(30):
                r = await client.get("/api/dashboard", headers=valid_headers)
                assert r.status_code == 200

            # 15 bad requests from attacker IP get 401
            for _ in range(15):
                r_bad = await client.get("/api/dashboard", headers=bad_headers)
                assert r_bad.status_code == 401

            # 16th request from same IP (even with valid token!) gets 429 with Retry-After
            r_429 = await client.get(
                "/api/dashboard",
                headers={"Authorization": "Bearer tok_valid_p1", "X-Real-IP": "198.51.100.44"},
            )
            assert r_429.status_code == 429
            assert int(r_429.headers["Retry-After"]) >= 1

            # Other IPs remain unaffected
            r_other = await client.get(
                "/api/dashboard",
                headers={"Authorization": "Bearer tok_valid_p1", "X-Real-IP": "198.51.100.45"},
            )
            assert r_other.status_code == 200


# ---------------------------------------------------------------------------
# P1-2: WS Origin check, CSRF protection, safe CORS
# ---------------------------------------------------------------------------


def test_p1_2_allowed_origins_rejects_wildcard_and_safe_cors(tmp_path: Path) -> None:
    with pytest.raises(ValidationError, match="wildcard"):
        EnvSettings(_env_file=None, API_ALLOWED_ORIGINS="*")
    with pytest.raises(ValidationError, match="wildcard"):
        EnvSettings(_env_file=None, API_ALLOWED_ORIGINS="https://app.example.com, *")

    env = EnvSettings(
        _env_file=None,
        HOST="127.0.0.1",
        API_ALLOWED_ORIGINS="https://bot.example.com",
        WEABOT_DATA_DIR=tmp_path / "data",
        WEABOT_LOG_DIR=tmp_path / "logs",
    )
    app = create_app(env=env, start_coordinator=False)
    cors_mw = next(m for m in app.user_middleware if m.cls is CORSMiddleware)
    assert cors_mw.kwargs["allow_credentials"] is False
    assert cors_mw.kwargs["allow_methods"] == ["GET", "POST", "PUT", "DELETE", "PATCH", "OPTIONS"]
    assert cors_mw.kwargs["allow_headers"] == [
        "Authorization",
        "X-API-Token",
        "Content-Type",
        "X-Requested-With",
    ]


def test_p1_2_ws_origin_and_http_csrf_guard(tmp_path: Path) -> None:
    env_auth = EnvSettings(
        _env_file=None,
        HOST="127.0.0.1",
        API_AUTH_TOKEN=SecretStr("tok_ws_csrf"),
        API_ALLOWED_ORIGINS="https://console.example.com",
        WEABOT_DATA_DIR=tmp_path / "data_auth",
        WEABOT_LOG_DIR=tmp_path / "logs_auth",
    )
    app_auth = create_app(env=env_auth, start_coordinator=False)
    headers_auth = {"Authorization": "Bearer tok_ws_csrf"}

    with TestClient(app_auth) as client:
        # 1. Cross-origin POST blocked with 403
        r_evil = client.post(
            "/api/bot/stop",
            headers={**headers_auth, "Origin": "https://evil.attacker.com"},
        )
        assert r_evil.status_code == 403
        assert "Cross-origin state-changing request blocked" in r_evil.json()["detail"]

        # 2. Same-host Origin (reverse proxy Host header) allowed
        r_same_host = client.post(
            "/api/bot/stop",
            headers={
                **headers_auth,
                "Host": "proxy.example.com",
                "Origin": "https://proxy.example.com",
            },
        )
        assert r_same_host.status_code == 200

        # 3. Configured allowed Origin allowed
        r_allowed = client.post(
            "/api/bot/stop",
            headers={**headers_auth, "Origin": "https://console.example.com"},
        )
        assert r_allowed.status_code == 200

        # 4. WS rejects bad Origin BEFORE consuming ticket
        ticket = client.post("/api/auth/ws-ticket", headers=headers_auth).json()["ticket"]
        with pytest.raises(WebSocketDisconnect) as ws_exc:
            with client.websocket_connect(
                f"/ws?ticket={ticket}",
                headers={"Origin": "https://evil.attacker.com"},
            ):
                pass
        assert ws_exc.value.code == 1008

        # Ticket was NOT burned by the rejected Origin handshake -> works with absent Origin
        with client.websocket_connect(f"/ws?ticket={ticket}") as ws:
            snap = ws.receive_json()
            assert snap["type"] == "snapshot"

        # WS allows same-host Origin matching Host header
        ticket2 = client.post("/api/auth/ws-ticket", headers=headers_auth).json()["ticket"]
        with client.websocket_connect(
            f"/ws?ticket={ticket2}",
            headers={"Host": "proxy.example.com", "Origin": "https://proxy.example.com"},
        ) as ws2:
            assert ws2.receive_json()["type"] == "snapshot"

    # Unauthenticated local mode: Sec-Fetch-Site: cross-site blocks state-changing requests
    env_noauth = EnvSettings(
        _env_file=None,
        HOST="127.0.0.1",
        WEABOT_DATA_DIR=tmp_path / "data_noauth",
        WEABOT_LOG_DIR=tmp_path / "logs_noauth",
    )
    app_noauth = create_app(env=env_noauth, start_coordinator=False)
    with TestClient(app_noauth) as client_noauth:
        r_sec_fetch = client_noauth.post(
            "/api/bot/stop",
            headers={"Sec-Fetch-Site": "cross-site"},
        )
        assert r_sec_fetch.status_code == 403
        # Normal TestClient/curl without Origin/Sec-Fetch-Site works
        assert client_noauth.post("/api/bot/stop").status_code == 200


# ---------------------------------------------------------------------------
# P1-3: updater.py supply-chain, branch validation, pip/npm hardening, rollback
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "bad_branch",
    ["", "--upload-pack=evil", "-b", "a..b", "a b", "a\nb", "a~1", "a^2", "a:b", "a?b", "a*b", "a[0]", "a\\b"],
)
def test_p1_3_validate_branch_name_rejects_unsafe_inputs(bad_branch: str) -> None:
    with pytest.raises(ValueError):
        _validate_branch_name(bad_branch)


def test_p1_3_git_safe_directory_proxy_env_and_branch_guard(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    env = EnvSettings(
        _env_file=None,
        PROXY_ENABLED=True,
        PROXY_URL="http://u:secret@127.0.0.1:7897",
        WEABOT_DATA_DIR=tmp_path / "data",
        WEABOT_LOG_DIR=tmp_path / "logs",
    )
    hf = HttpClientFactory(env)
    upd = SystemUpdater(root_dir=tmp_path, env=env, http_factory=hf)
    monkeypatch.setattr(updater_mod, "find_git_cmd", lambda: "/usr/bin/git")

    captured: list[tuple[list[str], dict[str, str]]] = []

    def fake_subproc(cmd: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        captured.append((cmd, dict(kwargs["env"])))  # type: ignore[arg-type]
        return _cp(0, "")

    monkeypatch.setattr(updater_mod.subprocess, "run", fake_subproc)
    upd._run_git(["status"])
    cmd, git_env = captured[0]
    assert f"safe.directory={tmp_path.resolve()}" in cmd
    assert "safe.directory=*" not in cmd
    assert not any("http.proxy=" in c for c in cmd)
    assert git_env["http_proxy"] == "http://u:secret@127.0.0.1:7897"
    assert git_env["https_proxy"] == "http://u:secret@127.0.0.1:7897"

    # Invalid branch blocked before git fetch/pull
    monkeypatch.setattr(
        upd,
        "get_version_info",
        lambda: {"is_git": True, "branch": "--upload-pack=evil", "current_commit": "abc"},
    )
    chk_res = upd.check_for_updates()
    assert chk_res["success"] is False
    upd_res = upd.execute_update(restart=False)
    assert upd_res["success"] is False


def test_p1_3_fetch_error_flattens_ver_info_and_pip_npm_rollback(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    (tmp_path / "src" / "weabot").mkdir(parents=True)
    (tmp_path / "pyproject.toml").write_text("[project]\nname='weabot'\n", encoding="utf-8")
    (tmp_path / "web").mkdir(parents=True)
    (tmp_path / "web" / "package.json").write_text("{}", encoding="utf-8")
    (tmp_path / "web" / "package-lock.json").write_text("{}", encoding="utf-8")

    upd = SystemUpdater(root_dir=tmp_path)
    base_ver = {
        "success": True,
        "is_git": True,
        "branch": "master",
        "current_commit": "aaa1111",
        "current_commit_full": "aaa1111full",
        "remote_url": "https://github.com/example/weabot.git",
        "has_local_changes": False,
    }
    monkeypatch.setattr(upd, "get_version_info", lambda: dict(base_ver))
    monkeypatch.setattr(upd, "_run_git", lambda args, timeout=30: _cp(1, "", "fetch failed"))

    err_res = upd.check_for_updates()
    assert err_res["success"] is False
    assert err_res["current_commit"] == "aaa1111"
    assert err_res["branch"] == "master"
    assert err_res["version_info"]["current_commit"] == "aaa1111"

    # _install_python_deps: no --break-system-packages by default, returns error on failure
    monkeypatch.setattr(updater_mod.sys, "prefix", "/usr")
    monkeypatch.setattr(updater_mod.sys, "base_prefix", "/usr")
    monkeypatch.delenv("WEABOT_ALLOW_BREAK_SYSTEM_PACKAGES", raising=False)
    pip_cmds: list[list[str]] = []

    def fake_pip_fail(cmd: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        pip_cmds.append(cmd)
        return subprocess.CompletedProcess(args=cmd, returncode=1, stdout="", stderr="pip err")

    monkeypatch.setattr(updater_mod.subprocess, "run", fake_pip_fail)
    pip_err = upd._install_python_deps(
        prev_commit_full="aaa1111full",
        new_commit_full="bbb2222full",
        force=True,
        log_step=lambda _: None,
    )
    assert pip_err is not None and "pip err" in pip_err
    assert "--break-system-packages" not in pip_cmds[0]

    # With WEABOT_ALLOW_BREAK_SYSTEM_PACKAGES=true it is included
    monkeypatch.setenv("WEABOT_ALLOW_BREAK_SYSTEM_PACKAGES", "true")
    upd._install_python_deps(
        prev_commit_full="aaa1111full",
        new_commit_full="bbb2222full",
        force=True,
        log_step=lambda _: None,
    )
    assert "--break-system-packages" in pip_cmds[1]

    # _build_frontend_bundle prefers npm ci when package-lock.json exists
    monkeypatch.setattr(updater_mod, "find_npm_cmd", lambda: "/usr/bin/npm")
    npm_cmds: list[list[str]] = []

    def fake_npm_ok(cmd: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        npm_cmds.append(cmd)
        return subprocess.CompletedProcess(args=cmd, returncode=0, stdout="", stderr="")

    monkeypatch.setattr(updater_mod.subprocess, "run", fake_npm_ok)
    assert (
        upd._build_frontend_bundle(
            prev_commit_full="aaa1111full",
            new_commit_full="bbb2222full",
            force=True,
            log_step=lambda _: None,
        )
        is None
    )
    assert ["/usr/bin/npm", "ci"] in npm_cmds

    # execute_update rolls back when pip fails after HEAD moved
    git_calls: list[list[str]] = []

    def fake_git_moved(args: list[str], timeout: int = 30) -> subprocess.CompletedProcess[str]:
        git_calls.append(args)
        if args == ["rev-parse", "HEAD"]:
            return _cp(0, "bbb2222full\n")
        if args[:2] == ["diff", "--name-only"]:
            return _cp(0, "pyproject.toml\n")
        return _cp(0, "ok")

    monkeypatch.setattr(upd, "_run_git", fake_git_moved)
    monkeypatch.setattr(updater_mod.subprocess, "run", fake_pip_fail)
    rb_res = upd.execute_update(restart=False, install_deps=True, build_frontend=False)
    assert rb_res["success"] is False
    assert ["reset", "--hard", "aaa1111full"] in git_calls


# ---------------------------------------------------------------------------
# P1-4: Graceful restart & update/restart lock
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_p1_4_restart_lock_and_posix_sigterm(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    env = EnvSettings(
        _env_file=None,
        HOST="127.0.0.1",
        RESTART_MODE="exit",
        API_AUTH_TOKEN=SecretStr("tok_rst"),
        WEABOT_DATA_DIR=tmp_path / "data",
        WEABOT_LOG_DIR=tmp_path / "logs",
    )
    upd = SystemUpdater(root_dir=tmp_path, env=env, log_dir=tmp_path / "logs")
    monkeypatch.setattr(updater_mod.threading, "Thread", lambda **kw: MagicMock())

    # Locked during update -> external restart rejected with 409
    assert upd._update_lock.acquire(blocking=False) is True
    try:
        app = create_app(env=env, start_coordinator=False, updater=upd)
        async with app.router.lifespan_context(app):
            transport = httpx.ASGITransport(app=app)
            async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
                r_409 = await client.post(
                    "/api/system/restart",
                    json={"delay": 1.5},
                    headers={"Authorization": "Bearer tok_rst"},
                )
                assert r_409.status_code == 409
    finally:
        upd._update_lock.release()

    # First external schedule succeeds, duplicate returns 409
    ok1, _ = upd.schedule_restart(delay=1.5)
    assert ok1 is True
    ok2, msg2 = upd.schedule_restart(delay=1.5)
    assert ok2 is False
    assert "请勿重复操作" in msg2

    # POSIX exit mode sends SIGTERM, starts 15s fallback timer, closes handlers AFTER final log
    events: list[str] = []
    monkeypatch.setattr(updater_mod.sys, "platform", "linux")
    monkeypatch.setattr(updater_mod, "close_file_handlers", lambda: events.append("close_handlers"))
    monkeypatch.setattr(
        updater_mod.logger,
        "info",
        lambda msg, *a, **kw: events.append(f"log:{msg}"),
    )
    timer_mock = MagicMock()
    monkeypatch.setattr(updater_mod.threading, "Timer", lambda sec, fn: events.append(f"timer:{sec}") or timer_mock)
    monkeypatch.setattr(
        updater_mod.os,
        "kill",
        lambda pid, sig: events.append(f"kill:{sig}"),
    )

    upd._perform_restart()
    assert "close_handlers" in events
    last_log_idx = max(i for i, e in enumerate(events) if e.startswith("log:"))
    assert events.index("close_handlers") > last_log_idx
    assert "timer:15.0" in events
    assert f"kill:{signal.SIGTERM}" in events
    timer_mock.start.assert_called_once()


# ---------------------------------------------------------------------------
# P1-5: cli.py ensure_port_available() safe port check
# ---------------------------------------------------------------------------


def test_p1_5_ensure_port_available_probes_ipv4_ipv6_and_protects_unrelated_procs(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # 1. Both IPv4 and IPv6 probed when free
    probed: list[tuple[int, str, int]] = []

    class _FakeSock:
        def __init__(self, family: int, _type: int) -> None:
            self.family = family

        def __enter__(self) -> _FakeSock:
            return self

        def __exit__(self, *args: object) -> None:
            return None

        def settimeout(self, _t: float) -> None:
            pass

        def connect_ex(self, addr: tuple[str, int]) -> int:
            probed.append((self.family, addr[0], addr[1]))
            return 1

    monkeypatch.setattr(cli_mod.socket, "socket", _FakeSock)
    cli_mod.ensure_port_available(8001)
    assert (socket.AF_INET, "127.0.0.1", 8001) in probed
    assert (socket.AF_INET6, "::1", 8001) in probed

    # 2. Unrelated process fails fast without terminating
    monkeypatch.setattr(cli_mod, "_is_port_in_use", lambda port: True)
    monkeypatch.setattr(
        cli_mod, "_find_listening_processes", lambda port, my_pid: [(4321, "nginx: master process")]
    )
    term_mock = MagicMock()
    monkeypatch.setattr(cli_mod, "_terminate_pid_gracefully", term_mock)
    with pytest.raises(SystemExit, match="unrelated process"):
        cli_mod.ensure_port_available(8001)
    term_mock.assert_not_called()

    # 3. Verified Weabot process is gracefully terminated
    calls = iter([True, False])
    monkeypatch.setattr(cli_mod, "_is_port_in_use", lambda port: next(calls))
    monkeypatch.setattr(
        cli_mod,
        "_find_listening_processes",
        lambda port, my_pid: [(9876, "python -m weabot.cli")],
    )
    monkeypatch.setattr(cli_mod, "_terminate_pid_gracefully", term_mock)
    cli_mod.ensure_port_available(8001)
    term_mock.assert_called_once_with(9876, 8001)


# ---------------------------------------------------------------------------
# P1-6: Secret redaction across proxy, git remote, config perms, and logs
# ---------------------------------------------------------------------------


def test_p1_6_secret_redaction_and_config_perms(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    assert (
        redact_url_credentials("http://alice:s3cr3t@proxy.local:8080/path")
        == "http://***@proxy.local:8080/path"
    )
    assert redact_url_credentials("http://127.0.0.1:7897") == "http://127.0.0.1:7897"

    env = EnvSettings(
        _env_file=None,
        PROXY_ENABLED=True,
        PROXY_URL="socks5h://bob:topsecret@127.0.0.1:1080",
        WEABOT_DATA_DIR=tmp_path / "data",
        WEABOT_LOG_DIR=tmp_path / "logs",
    )
    hf = HttpClientFactory(env)
    assert hf.effective_proxy_dict()["url"] == "socks5h://***@127.0.0.1:1080"
    assert hf.proxy_for("polymarket") == (True, "socks5h://bob:topsecret@127.0.0.1:1080")
    assert hf.raw_proxy_url() == "socks5h://bob:topsecret@127.0.0.1:1080"

    # SystemUpdater.get_version_info redacts remote_url
    upd = SystemUpdater(root_dir=tmp_path, env=env)
    monkeypatch.setattr(updater_mod, "find_git_cmd", lambda: "/usr/bin/git")

    def fake_git_info(args: list[str], timeout: int = 30) -> subprocess.CompletedProcess[str]:
        if args == ["rev-parse", "--is-inside-work-tree"]:
            return _cp(0, "true\n")
        if args == ["remote", "get-url", "origin"]:
            return _cp(0, "https://x-token:ghp_secret123@github.com/org/weabot.git\n")
        return _cp(0, "main\n")

    monkeypatch.setattr(upd, "_run_git", fake_git_info)
    v_info = upd.get_version_info()
    assert v_info["remote_url"] == "https://***@github.com/org/weabot.git"
    assert "ghp_secret123" not in v_info["remote_url"]

    # RuntimeConfigStore._persist_locked sets 0o600 on POSIX
    chmod_calls: list[tuple[Path, int]] = []
    monkeypatch.setattr(config_mod.os, "name", "posix")
    monkeypatch.setattr(config_mod.os, "chmod", lambda p, m: chmod_calls.append((Path(p), m)))
    RuntimeConfigStore(tmp_path / "data" / "runtime_config.json", RuntimeSettings())
    assert any(m == 0o600 for _, m in chmod_calls)

    # SecretRedactionFilter attached to root handlers and uvicorn.access
    ring = setup_logging(tmp_path / "logs")
    priv_key = "0x" + ("ab" * 32)
    logging.getLogger("TestP1").info(
        f"ticket=secret_tkt Bearer tok_secret_999 {priv_key} https://u:pw@host:8443"
    )
    recent_msg = ring.recent(limit=1)[0]["message"]
    assert "secret_tkt" not in recent_msg
    assert "tok_secret_999" not in recent_msg
    assert priv_key not in recent_msg
    assert "u:pw@" not in recent_msg
    assert "ticket=***" in recent_msg
    assert "Bearer ***" in recent_msg
    assert "0x***" in recent_msg
    assert "https://***@host:8443" in recent_msg

    # Verify uvicorn.access filter scrubs %s format args
    uv_logger = logging.getLogger("uvicorn.access")
    assert any(isinstance(f, SecretRedactionFilter) for f in uv_logger.filters)
    buf = io.StringIO()
    h = logging.StreamHandler(buf)
    uv_logger.addHandler(h)
    try:
        uv_logger.info('%s - "%s %s HTTP/1.1" %d', "127.0.0.1", "GET", "/ws?ticket=leak_ws_tkt", 101)
    finally:
        uv_logger.removeHandler(h)
    assert "leak_ws_tkt" not in buf.getvalue()
    assert "ticket=***" in buf.getvalue()


@pytest.mark.asyncio
async def test_p1_6_proxy_test_redacts_error_credentials(tmp_path: Path) -> None:
    env = EnvSettings(
        _env_file=None,
        HOST="127.0.0.1",
        API_AUTH_TOKEN=SecretStr("tok_proxy_test"),
        WEABOT_DATA_DIR=tmp_path / "data",
        WEABOT_LOG_DIR=tmp_path / "logs",
    )
    app = create_app(env=env, start_coordinator=False)
    fake_client = MagicMock()

    async def boom(*args: object, **kwargs: object) -> object:
        raise httpx.ProxyError("tunnel failed via http://proxyuser:proxypass@127.0.0.1:7897")

    fake_client.get = boom
    app.state.coordinator.http_factory.get = lambda route: fake_client  # type: ignore[method-assign]

    async with app.router.lifespan_context(app):
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
            r = await client.post(
                "/api/system/proxy-test",
                json={"target": "gamma"},
                headers={"Authorization": "Bearer tok_proxy_test"},
            )
            assert r.status_code == 200
            data = r.json()
            assert data["ok"] is False
            assert "proxypass" not in data["error"]
            assert "http://***@127.0.0.1:7897" in data["error"]


# ---------------------------------------------------------------------------
# P1-8: .dockerignore, .gitignore, scripts/vps_run.py
# ---------------------------------------------------------------------------


def test_p1_8_dockerignore_gitignore_and_vps_run(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    dockerignore = (ROOT_DIR / ".dockerignore").read_text(encoding="utf-8")
    for pattern in (
        ".git",
        ".env",
        ".env.*",
        "data/",
        "logs/",
        "backups/",
        ".venv/",
        "venv/",
        "web/node_modules/",
        "web/dist/",
        "__pycache__/",
        "*.py[cod]",
        "tests/",
        ".pytest_cache/",
        ".ruff_cache/",
        ".workbuddy/",
    ):
        assert pattern in dockerignore

    gitignore = (ROOT_DIR / ".gitignore").read_text(encoding="utf-8")
    for pattern in ("data/*.bak", "data/*.tmp", "data/runtime_config.json.tmp"):
        assert pattern in gitignore

    fake_raw = MagicMock()
    monkeypatch.setattr(socket, "create_connection", lambda addr, timeout=20: fake_raw)

    fake_channel = MagicMock()
    fake_channel.recv_exit_status.return_value = 7
    fake_stdout = SimpleNamespace(read=lambda: b"ok\n", channel=fake_channel)
    fake_stderr = SimpleNamespace(read=lambda: b"")

    fake_client = MagicMock()
    fake_client.exec_command.return_value = (None, fake_stdout, fake_stderr)

    class _FakeRejectPolicy:
        pass

    fake_paramiko = ModuleType("paramiko")
    fake_paramiko.SSHClient = lambda: fake_client  # type: ignore[attr-defined]
    fake_paramiko.RejectPolicy = _FakeRejectPolicy  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "paramiko", fake_paramiko)

    spec = importlib.util.spec_from_file_location("vps_run_mod", ROOT_DIR / "scripts" / "vps_run.py")
    assert spec is not None and spec.loader is not None
    vps_mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(vps_mod)

    monkeypatch.setenv("VPS_HOST", "203.0.113.10")
    monkeypatch.setenv("VPS_KEY_FILE", "/tmp/id_ed25519")
    monkeypatch.delenv("VPS_PASS", raising=False)
    monkeypatch.delenv("VPS_PROXY", raising=False)
    monkeypatch.setattr(sys, "argv", ["vps_run.py", "uname -a"])

    rc = vps_mod.main()
    assert rc == 7
    fake_client.load_system_host_keys.assert_called_once()
    policy_arg = fake_client.set_missing_host_key_policy.call_args[0][0]
    assert isinstance(policy_arg, _FakeRejectPolicy)
    connect_kwargs = fake_client.connect.call_args.kwargs
    assert connect_kwargs["key_filename"] == "/tmp/id_ed25519"
    assert "password" not in connect_kwargs
    fake_client.close.assert_called_once()
    fake_raw.close.assert_called_once()
