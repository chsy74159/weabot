"""Unit & integration tests for persisted bot_running across restarts and needrestart guard."""

from __future__ import annotations

import asyncio
from pathlib import Path
from unittest.mock import AsyncMock

import httpx
import pytest
from eth_account import Account
from pydantic import SecretStr

from weabot.api.app import create_app
from weabot.config import EnvSettings, RuntimeConfigStore
from weabot.engine.coordinator import TradingCoordinator
from weabot.persistence.ledger import AsyncLedger, LedgerCorruptionError
from weabot.persistence.strategy_store import StrategyStore

ROOT_DIR = Path(__file__).resolve().parents[2]


def _make_env(tmp_path: Path, *, with_private_key: bool = True) -> EnvSettings:
    pk = Account.create().key.to_0x_hex() if with_private_key else ""
    return EnvSettings(
        _env_file=None,
        HOST="127.0.0.1",
        API_AUTH_TOKEN=SecretStr("tok_bot_persist_test_0123456789abcdef"),
        POLYMARKET_PRIVATE_KEY=SecretStr(pk),
        WEABOT_DATA_DIR=tmp_path / "data",
        WEABOT_LOG_DIR=tmp_path / "logs",
    )


def _stub_background_io(monkeypatch: pytest.MonkeyPatch, coord: TradingCoordinator) -> None:
    async def _idle() -> None:
        await asyncio.sleep(3600)

    monkeypatch.setattr(coord.clob_ws, "start", AsyncMock())
    monkeypatch.setattr(coord.clob_ws, "stop", AsyncMock())
    monkeypatch.setattr(coord, "_catalog_loop", _idle)
    monkeypatch.setattr(coord, "_weather_loop", _idle)
    monkeypatch.setattr(coord, "_strategy_loop", _idle)
    monkeypatch.setattr(coord, "_fast_rebound_loop", _idle)
    monkeypatch.setattr(coord, "_reconcile_loop", _idle)
    monkeypatch.setattr(coord, "_broadcast_loop", _idle)


def _make_coordinator(tmp_path: Path, env: EnvSettings) -> TradingCoordinator:
    data_dir = env.weabot_data_dir
    data_dir.mkdir(parents=True, exist_ok=True)
    return TradingCoordinator(
        env=env,
        runtime_store=RuntimeConfigStore(data_dir / "runtime_config.json"),
        strategy_store=StrategyStore(data_dir / "strategies.db"),
        ledger=AsyncLedger(db_path=data_dir / "live.db"),
    )


@pytest.mark.asyncio
async def test_bot_running_persists_across_clean_restart(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    env = _make_env(tmp_path, with_private_key=True)
    coord1 = _make_coordinator(tmp_path, env)
    _stub_background_io(monkeypatch, coord1)

    await coord1.startup()
    assert coord1.bot_running is False
    assert coord1.runtime_store.settings.bot_running is False

    ok, _ = coord1.start_bot()
    assert ok is True
    assert coord1.bot_running is True
    assert coord1.runtime_store.settings.bot_running is True

    # Graceful shutdown stops in-memory loop without clearing persisted running state
    await coord1.shutdown()
    assert coord1.bot_running is False
    assert RuntimeConfigStore(env.weabot_data_dir / "runtime_config.json").settings.bot_running is True

    # Fresh coordinator simulates process restart -> auto-resumes bot_running
    coord2 = _make_coordinator(tmp_path, env)
    _stub_background_io(monkeypatch, coord2)
    await coord2.startup()
    try:
        assert coord2.bot_running is True
        assert coord2.emergency_halted is False
    finally:
        await coord2.shutdown()


@pytest.mark.asyncio
async def test_stop_bot_persist_vs_transient_before_restart(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    env = _make_env(tmp_path, with_private_key=True)
    coord1 = _make_coordinator(tmp_path, env)
    _stub_background_io(monkeypatch, coord1)

    await coord1.startup()
    ok, _ = coord1.start_bot()
    assert ok is True

    # Transient stop (used before updater restart) preserves persisted bot_running=True
    coord1.stop_bot(persist=False)
    assert coord1.bot_running is False
    assert coord1.runtime_store.settings.bot_running is True
    await coord1.shutdown()

    coord2 = _make_coordinator(tmp_path, env)
    _stub_background_io(monkeypatch, coord2)
    await coord2.startup()
    assert coord2.bot_running is True

    # Explicit operator stop persists bot_running=False
    coord2.stop_bot()
    assert coord2.bot_running is False
    assert coord2.runtime_store.settings.bot_running is False
    await coord2.shutdown()

    coord3 = _make_coordinator(tmp_path, env)
    _stub_background_io(monkeypatch, coord3)
    await coord3.startup()
    try:
        assert coord3.bot_running is False
    finally:
        await coord3.shutdown()


@pytest.mark.asyncio
async def test_emergency_halt_clears_persisted_bot_running(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    env = _make_env(tmp_path, with_private_key=True)
    coord1 = _make_coordinator(tmp_path, env)
    _stub_background_io(monkeypatch, coord1)
    monkeypatch.setattr(coord1.oms, "cancel_all_orders", AsyncMock(return_value=0))

    await coord1.startup()
    ok, _ = coord1.start_bot()
    assert ok is True
    assert coord1.runtime_store.settings.bot_running is True

    await coord1.trigger_emergency_halt("test emergency")
    assert coord1.bot_running is False
    assert coord1.emergency_halted is True
    assert coord1.runtime_store.settings.bot_running is False
    await coord1.shutdown()

    # Restart after emergency halt MUST stay paused
    coord2 = _make_coordinator(tmp_path, env)
    _stub_background_io(monkeypatch, coord2)
    await coord2.startup()
    try:
        assert coord2.bot_running is False
    finally:
        await coord2.shutdown()


@pytest.mark.asyncio
async def test_ledger_corruption_and_readonly_never_auto_resume(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Pre-seed runtime_config.json with bot_running=True
    env_ro = _make_env(tmp_path / "ro", with_private_key=False)
    RuntimeConfigStore(env_ro.weabot_data_dir / "runtime_config.json").update({"bot_running": True})
    coord_ro = _make_coordinator(tmp_path / "ro", env_ro)
    _stub_background_io(monkeypatch, coord_ro)
    await coord_ro.startup()
    try:
        assert coord_ro.signer.is_ready is False
        assert coord_ro.bot_running is False
    finally:
        await coord_ro.shutdown()

    # Ledger corruption on startup must fail-closed and clear persisted bot_running
    env_bad = _make_env(tmp_path / "corrupt", with_private_key=True)
    store_bad = RuntimeConfigStore(env_bad.weabot_data_dir / "runtime_config.json")
    store_bad.update({"bot_running": True})
    coord_bad = _make_coordinator(tmp_path / "corrupt", env_bad)
    _stub_background_io(monkeypatch, coord_bad)
    monkeypatch.setattr(
        coord_bad.ledger,
        "init",
        AsyncMock(side_effect=LedgerCorruptionError("db corrupted")),
    )
    await coord_bad.startup()
    try:
        assert coord_bad.emergency_halted is True
        assert coord_bad.bot_running is False
        assert (
            RuntimeConfigStore(env_bad.weabot_data_dir / "runtime_config.json").settings.bot_running
            is False
        )
    finally:
        await coord_bad.shutdown()


@pytest.mark.asyncio
async def test_put_settings_does_not_overwrite_persisted_bot_running(tmp_path: Path) -> None:
    env = _make_env(tmp_path, with_private_key=True)
    app = create_app(env=env, start_coordinator=False)
    headers = {"Authorization": f"Bearer {env.api_auth_token.get_secret_value()}"}

    async with app.router.lifespan_context(app):
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
            r_start = await client.post("/api/bot/start", headers=headers)
            assert r_start.status_code == 200
            assert r_start.json()["bot_running"] is True

            # Updating unrelated settings must keep persisted bot_running=True
            r_put = await client.put(
                "/api/settings",
                json={"scan_interval_seconds": 6.0},
                headers=headers,
            )
            assert r_put.status_code == 200
            assert r_put.json()["runtime"]["bot_running"] is True

            # Even passing bot_running=False in PUT /api/settings is ignored by schema
            r_put2 = await client.put(
                "/api/settings",
                json={"scan_interval_seconds": 7.0, "bot_running": False},
                headers=headers,
            )
            assert r_put2.status_code == 200
            assert r_put2.json()["runtime"]["bot_running"] is True


def test_bootstrap_configures_needrestart_exclusion() -> None:
    bootstrap_text = (ROOT_DIR / "deploy" / "bootstrap.sh").read_text(encoding="utf-8")
    assert "/etc/needrestart/conf.d/99-weabot.conf" in bootstrap_text
    assert r"$nrconf{override_rc}{qr(^weabot\.service$)} = 0;" in bootstrap_text
