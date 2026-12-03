"""FastAPI application wiring REST API, WebSocket stream, and built Vite SPA."""

from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

from fastapi import Depends, FastAPI, HTTPException, Request, WebSocket, WebSocketDisconnect
from fastapi.middleware.cors import CORSMiddleware
from fastapi.middleware.gzip import GZipMiddleware
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles

from .. import __version__
from ..config import EnvSettings, RuntimeConfigStore, load_env_settings
from ..domain.clock import Clock
from ..engine.coordinator import TradingCoordinator
from ..logging_utils import close_file_handlers, setup_logging
from ..persistence.ledger import AsyncLedger, LedgerCorruptionError
from ..persistence.strategy_store import StrategyStore
from ..strategies.models import StrategyConfig, StrategyUpdate
from .auth import WsTicketManager, enforce_http_auth, verify_token_value
from .schemas import (
    AuthVerifyRequest,
    BotStartRequest,
    ProxyTestRequest,
    RuntimeSettingsUpdate,
)


def resolve_web_dist_dir() -> Path:
    # Support editable source checkout (repo/web/dist) or packaged path
    candidates = [
        Path.cwd() / "web" / "dist",
        Path(__file__).resolve().parents[3] / "web" / "dist",
    ]
    for c in candidates:
        if c.exists():
            return c
    return candidates[0]


def create_app(
    env: EnvSettings | None = None,
    *,
    start_coordinator: bool = True,
    clock: Clock | None = None,
    web_dist_dir: Path | None = None,
) -> FastAPI:
    eff_env = env or load_env_settings()
    setup_logging(eff_env.weabot_log_dir)

    data_dir = eff_env.weabot_data_dir
    data_dir.mkdir(parents=True, exist_ok=True)
    runtime_store = RuntimeConfigStore(data_dir / "runtime_config.json")

    strategy_store = StrategyStore(data_dir / "strategies.db")
    live_ledger = AsyncLedger(db_path=data_dir / "live.db")

    coordinator = TradingCoordinator(
        env=eff_env,
        runtime_store=runtime_store,
        strategy_store=strategy_store,
        ledger=live_ledger,
        clock=clock,
    )
    ws_tickets = WsTicketManager(ttl_seconds=30.0)

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        if start_coordinator:
            await coordinator.startup()
        else:
            await strategy_store.init()
            try:
                await live_ledger.init()
            except LedgerCorruptionError as e:
                coordinator.emergency_halted = True
                coordinator.emergency_reason = str(e)
                coordinator.bot_running = False
        try:
            yield
        finally:
            if start_coordinator:
                await coordinator.shutdown()
            else:
                await coordinator.http_factory.close_all()
                await live_ledger.close()
                await strategy_store.close()
            close_file_handlers()

    app = FastAPI(title="Weabot 2.0", version=__version__, lifespan=lifespan)
    app.state.coordinator = coordinator
    app.state.env = eff_env
    app.state.ws_tickets = ws_tickets

    origins = list(
        dict.fromkeys(
            [
                "http://127.0.0.1:5173",
                "http://localhost:5173",
                f"http://127.0.0.1:{eff_env.port}",
                f"http://localhost:{eff_env.port}",
                *eff_env.allowed_origins,
            ]
        )
    )
    app.add_middleware(
        CORSMiddleware,
        allow_origins=origins,
        allow_credentials=True,
        allow_methods=["*"],
        allow_headers=["*"],
    )
    app.add_middleware(GZipMiddleware, minimum_size=1024)

    async def _auth_dep(request: Request) -> None:
        enforce_http_auth(request, eff_env)

    # --- Health & Auth ---
    @app.get("/api/health")
    async def health() -> dict[str, Any]:
        return {
            "status": "ok",
            "version": __version__,
            "signer_ready": coordinator.signer.is_ready,
            "emergency_halted": coordinator.emergency_halted,
        }

    @app.get("/api/auth/status")
    async def auth_status() -> dict[str, Any]:
        return {"auth_required": eff_env.auth_enabled}

    @app.post("/api/auth/verify")
    async def auth_verify(body: AuthVerifyRequest) -> dict[str, Any]:
        if not eff_env.auth_enabled:
            return {"valid": True, "auth_required": False}
        if not verify_token_value(body.token.strip(), eff_env):
            raise HTTPException(status_code=401, detail="Invalid token")
        return {"valid": True, "auth_required": True}

    @app.post("/api/auth/ws-ticket", dependencies=[Depends(_auth_dep)])
    async def issue_ws_ticket() -> dict[str, Any]:
        ticket, exp = ws_tickets.issue()
        return {"ticket": ticket, "expires_at": exp}

    # --- Dashboard & Bot Control ---
    @app.get("/api/dashboard", dependencies=[Depends(_auth_dep)])
    async def get_dashboard() -> dict[str, Any]:
        return await coordinator.get_dashboard_snapshot()

    @app.post("/api/bot/start", dependencies=[Depends(_auth_dep)])
    async def start_bot(body: BotStartRequest | None = None) -> dict[str, Any]:
        clear_halt = bool(body.clear_emergency_halt) if body else False
        ok, msg = coordinator.start_bot(clear_emergency_halt=clear_halt)
        if not ok:
            status_code = 400 if not coordinator.signer.is_ready else 409
            raise HTTPException(status_code=status_code, detail=msg)
        return {
            "ok": True,
            "message": msg,
            "bot_running": coordinator.bot_running,
            "emergency_halted": coordinator.emergency_halted,
        }

    @app.post("/api/bot/stop", dependencies=[Depends(_auth_dep)])
    async def stop_bot() -> dict[str, Any]:
        coordinator.stop_bot()
        return {"ok": True, "bot_running": coordinator.bot_running}

    @app.post("/api/bot/emergency-halt", dependencies=[Depends(_auth_dep)])
    async def emergency_halt() -> dict[str, Any]:
        cancelled = await coordinator.trigger_emergency_halt("Operator triggered emergency halt")
        return {
            "ok": True,
            "emergency_halted": coordinator.emergency_halted,
            "cancelled_orders": cancelled,
        }

    @app.post("/api/bot/scan-now", dependencies=[Depends(_auth_dep)])
    async def scan_now() -> dict[str, Any]:
        await coordinator.sync_catalog_once()
        await coordinator.sync_weather_once(force=False)
        outcomes = await coordinator.run_strategy_cycle()
        return {"ok": True, "executed": len(outcomes)}

    # --- Markets & Weather Oracle ---
    @app.get("/api/markets", dependencies=[Depends(_auth_dep)])
    async def list_markets() -> dict[str, Any]:
        return {"events": coordinator.get_markets_view()}

    @app.get("/api/weather/stations", dependencies=[Depends(_auth_dep)])
    async def list_stations() -> dict[str, Any]:
        return {"stations": coordinator.get_stations_view()}

    @app.get("/api/weather/stations/{city}", dependencies=[Depends(_auth_dep)])
    async def get_station(city: str) -> dict[str, Any]:
        items = coordinator.get_stations_view(city=city)
        if not items:
            raise HTTPException(status_code=404, detail=f"Station for city '{city}' not found")
        return {"station": items[0]}

    @app.post("/api/weather/stations/{city}/refresh", dependencies=[Depends(_auth_dep)])
    async def refresh_station(city: str) -> dict[str, Any]:
        from ..domain.stations import resolve_station

        st = resolve_station(city)
        if st is None:
            raise HTTPException(status_code=404, detail=f"Unknown city '{city}'")
        now_ts = coordinator.clock.now_ts()
        if st.source_type == "HKO":
            await coordinator.hko.refresh(now_ts=now_ts, force=True)
        elif st.icao:
            await coordinator.metar.refresh_stations([st], now_ts=now_ts, force=True)
        await coordinator.open_meteo.refresh_stations([st], now_ts=now_ts, force=True)
        items = coordinator.get_stations_view(city=st.city)
        return {"station": items[0]}

    # --- Strategies CRUD ---
    @app.get("/api/strategies", dependencies=[Depends(_auth_dep)])
    async def list_strategies() -> dict[str, Any]:
        items = await strategy_store.list_all()
        return {"strategies": [s.model_dump(mode="json") for s in items]}

    @app.post("/api/strategies", dependencies=[Depends(_auth_dep)])
    async def create_strategy(body: StrategyConfig) -> dict[str, Any]:
        saved = await strategy_store.upsert(body)
        return {"strategy": saved.model_dump(mode="json")}

    @app.put("/api/strategies/{strategy_id}", dependencies=[Depends(_auth_dep)])
    async def update_strategy(strategy_id: str, body: StrategyUpdate) -> dict[str, Any]:
        existing = await strategy_store.get(strategy_id)
        if existing is None:
            raise HTTPException(status_code=404, detail="Strategy not found")
        merged = existing.model_dump(mode="python")
        merged.update(body.model_dump(exclude_none=True, mode="python"))
        merged["id"] = strategy_id
        validated = StrategyConfig.model_validate(merged)
        saved = await strategy_store.upsert(validated)
        return {"strategy": saved.model_dump(mode="json")}

    @app.delete("/api/strategies/{strategy_id}", dependencies=[Depends(_auth_dep)])
    async def delete_strategy(strategy_id: str) -> dict[str, Any]:
        deleted = await strategy_store.delete(strategy_id)
        if not deleted:
            raise HTTPException(status_code=404, detail="Strategy not found")
        return {"ok": True}

    @app.post("/api/strategies/{strategy_id}/toggle", dependencies=[Depends(_auth_dep)])
    async def toggle_strategy(strategy_id: str) -> dict[str, Any]:
        existing = await strategy_store.get(strategy_id)
        if existing is None:
            raise HTTPException(status_code=404, detail="Strategy not found")
        updated = existing.model_copy(update={"enabled": not existing.enabled})
        saved = await strategy_store.upsert(updated)
        return {"strategy": saved.model_dump(mode="json")}

    # --- Orders & Positions ---
    @app.get("/api/orders", dependencies=[Depends(_auth_dep)])
    async def list_orders(limit: int = 100) -> dict[str, Any]:
        orders = await coordinator.ledger.list_orders(limit=min(limit, 500))
        return {"orders": orders}

    @app.post("/api/orders/{order_id}/cancel", dependencies=[Depends(_auth_dep)])
    async def cancel_order(order_id: str) -> dict[str, Any]:
        ok = await coordinator.oms.cancel_order(order_id=order_id)
        if not ok:
            raise HTTPException(status_code=404, detail="Order not open or cancellation failed")
        return {"ok": True}

    @app.post("/api/orders/cancel-all", dependencies=[Depends(_auth_dep)])
    async def cancel_all_orders() -> dict[str, Any]:
        count = await coordinator.oms.cancel_all_orders()
        return {"ok": True, "cancelled": count}

    @app.get("/api/positions", dependencies=[Depends(_auth_dep)])
    async def list_positions() -> dict[str, Any]:
        positions = await coordinator.ledger.list_positions(limit=200)
        fills = await coordinator.ledger.list_fills(limit=200)
        return {"positions": positions, "fills": fills}

    @app.post("/api/positions/{position_id}/close", dependencies=[Depends(_auth_dep)])
    async def close_position(position_id: str) -> dict[str, Any]:
        outcome = await coordinator.manual_close_position(position_id)
        if not outcome.accepted:
            raise HTTPException(status_code=400, detail=outcome.message)
        return {"ok": True, "order_id": outcome.order_id, "message": outcome.message}

    # --- Settings & System Diagnostics ---
    @app.get("/api/settings", dependencies=[Depends(_auth_dep)])
    async def get_settings() -> dict[str, Any]:
        return {
            "runtime": runtime_store.settings.model_dump(mode="json"),
            "env": eff_env.env_diagnostics(),
            "proxy": coordinator.http_factory.effective_proxy_dict(),
        }

    @app.put("/api/settings", dependencies=[Depends(_auth_dep)])
    async def update_settings(body: RuntimeSettingsUpdate) -> dict[str, Any]:
        patch = body.model_dump(exclude_none=True, mode="python")
        reset_proxy = bool(patch.pop("reset_proxy_to_env", False))
        proxy_fields = (
            "proxy_enabled",
            "proxy_url",
            "proxy_polymarket",
            "proxy_weather",
            "proxy_ai",
        )
        proxy_changed = reset_proxy or any(k in patch for k in proxy_fields)
        if reset_proxy:
            for k in proxy_fields:
                patch[k] = None
        updated = runtime_store.update(patch)
        if proxy_changed:
            await coordinator.http_factory.reset()
        return {
            "runtime": updated.model_dump(mode="json"),
            "env": eff_env.env_diagnostics(),
            "proxy": coordinator.http_factory.effective_proxy_dict(),
        }

    @app.post("/api/system/proxy-test", dependencies=[Depends(_auth_dep)])
    async def test_proxy(body: ProxyTestRequest) -> dict[str, Any]:
        target_map = {
            "gamma": ("polymarket", "https://gamma-api.polymarket.com/events?limit=1"),
            "clob": ("polymarket", "https://clob.polymarket.com/time"),
            "noaa": ("weather", "https://aviationweather.gov/api/data/metar?ids=KLGA&format=json"),
            "open_meteo": ("weather", "https://api.open-meteo.com/v1/forecast?latitude=40.7769&longitude=-73.8740&hourly=temperature_2m&forecast_days=1"),
        }
        route, url = target_map[body.target]
        client = coordinator.http_factory.get(route)  # type: ignore[arg-type]
        try:
            resp = await client.get(url, timeout=8.0)
            return {"ok": resp.status_code == 200, "status_code": resp.status_code, "target": body.target}
        except Exception as e:
            cause = f" ({e.__cause__!r})" if getattr(e, "__cause__", None) else ""
            return {"ok": False, "error": f"{type(e).__name__}: {e!r}{cause}", "target": body.target}

    # --- WebSocket Stream ---
    @app.websocket("/ws")
    async def ws_endpoint(websocket: WebSocket) -> None:
        if eff_env.auth_enabled:
            ticket = websocket.query_params.get("ticket")
            if not ws_tickets.consume(ticket):
                await websocket.close(code=1008, reason="unauthorized")
                return

        await websocket.accept()
        queue = coordinator.subscribe_ws()
        try:
            snap = await coordinator.get_dashboard_snapshot()
            await websocket.send_json({"type": "snapshot", "data": snap})

            async def _reader() -> None:
                while True:
                    msg = await websocket.receive_text()
                    if msg == "ping":
                        await websocket.send_text("pong")

            reader_task = asyncio.create_task(_reader())
            try:
                while True:
                    wait_q = asyncio.create_task(queue.get())
                    done, _ = await asyncio.wait(
                        {reader_task, wait_q}, return_when=asyncio.FIRST_COMPLETED
                    )
                    if reader_task in done:
                        wait_q.cancel()
                        break
                    payload = wait_q.result()
                    await websocket.send_json(payload)
            finally:
                reader_task.cancel()
        except WebSocketDisconnect:
            pass
        finally:
            coordinator.unsubscribe_ws(queue)

    # --- Built Frontend SPA Static Serving ---
    dist_dir = web_dist_dir or resolve_web_dist_dir()
    assets_dir = dist_dir / "assets"
    if assets_dir.exists():
        app.mount("/assets", StaticFiles(directory=str(assets_dir)), name="assets")

    @app.api_route(
        "/api/{full_path:path}",
        methods=["GET", "POST", "PUT", "DELETE", "PATCH"],
    )
    async def api_not_found(full_path: str):
        raise HTTPException(status_code=404, detail=f"Unknown API endpoint: /api/{full_path}")

    @app.get("/{full_path:path}")
    async def spa_fallback(full_path: str):
        if full_path.startswith("api/") or full_path == "ws":
            raise HTTPException(status_code=404, detail="Not found")
        index_html = dist_dir / "index.html"
        if index_html.exists():
            return FileResponse(
                str(index_html),
                headers={"Cache-Control": "no-cache, no-store, must-revalidate"},
            )
        return {
            "service": "weabot",
            "version": __version__,
            "message": "Frontend not built yet. Run npm run build in web/.",
        }

    return app
