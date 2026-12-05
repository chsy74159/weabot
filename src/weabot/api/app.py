"""FastAPI application wiring REST API, WebSocket stream, and built Vite SPA."""

from __future__ import annotations

import asyncio
import os
import time
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any
from uuid import uuid4

from fastapi import Depends, FastAPI, HTTPException, Request, WebSocket, WebSocketDisconnect
from fastapi.middleware.cors import CORSMiddleware
from fastapi.middleware.gzip import GZipMiddleware
from fastapi.responses import FileResponse, PlainTextResponse
from fastapi.staticfiles import StaticFiles

from .. import __version__
from ..adapters.ai_sentinel import AI_PRESETS
from ..config import CityOverride, EnvSettings, RuntimeConfigStore, load_env_settings
from ..domain.clock import Clock
from ..engine.coordinator import TradingCoordinator
from ..logging_utils import close_file_handlers, setup_logging
from ..persistence.ledger import AsyncLedger, LedgerCorruptionError
from ..persistence.strategy_store import StrategyStore
from ..strategies.models import StrategyConfig, StrategyUpdate
from ..updater import SystemUpdater
from .auth import (
    IpAuthRateLimiter,
    WsTicketManager,
    enforce_http_auth,
    extract_client_ip,
    verify_token_value,
)
from .schemas import (
    AiTestRequest,
    AuthVerifyRequest,
    BotStartRequest,
    CityBulkToggleRequest,
    CityConfigUpdateRequest,
    CityToggleRequest,
    FastReactionToggleRequest,
    ManualBuyRequest,
    ProxyTestRequest,
    RuntimeSettingsUpdate,
    SystemRestartRequest,
    SystemUpdateRequest,
)


def resolve_web_dist_dir() -> Path:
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
    updater: SystemUpdater | None = None,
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
    auth_rate_limiter = IpAuthRateLimiter(max_attempts=15, window_seconds=60.0)
    eff_updater = updater or SystemUpdater(
        env=eff_env,
        http_factory=coordinator.http_factory,
        log_dir=eff_env.weabot_log_dir,
        on_before_restart=coordinator.stop_bot,
    )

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
    app.state.auth_rate_limiter = auth_rate_limiter
    app.state.updater = eff_updater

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
            "pid": os.getpid(),
            "signer_ready": coordinator.signer.is_ready,
            "bot_running": coordinator.bot_running,
            "emergency_halted": coordinator.emergency_halted,
        }

    @app.get("/api/auth/status")
    async def auth_status() -> dict[str, Any]:
        return {"auth_required": eff_env.auth_enabled}

    @app.post("/api/auth/verify")
    async def auth_verify(request: Request, body: AuthVerifyRequest) -> dict[str, Any]:
        if not eff_env.auth_enabled:
            return {"valid": True, "auth_required": False}
        client_ip = extract_client_ip(request)
        allowed, retry_after = auth_rate_limiter.check_and_record(client_ip)
        if not allowed:
            raise HTTPException(
                status_code=429,
                detail="认证请求过于频繁，请稍后重试",
                headers={"Retry-After": str(retry_after)},
            )
        if not verify_token_value(body.token.strip(), eff_env):
            raise HTTPException(status_code=401, detail="访问令牌无效")
        return {"valid": True, "auth_required": True}

    @app.post("/api/auth/ws-ticket", dependencies=[Depends(_auth_dep)])
    async def issue_ws_ticket() -> dict[str, Any]:
        ticket, exp = ws_tickets.issue()
        return {"ticket": ticket, "expires_at": exp}

    # --- Dashboard & Bot Control ---
    @app.get("/api/dashboard", dependencies=[Depends(_auth_dep)])
    async def get_dashboard(refresh: bool = False) -> dict[str, Any]:
        if refresh:
            await coordinator.refresh_account_balances()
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
        cancelled = await coordinator.trigger_emergency_halt("操作员手动触发紧急熔断")
        return {
            "ok": True,
            "emergency_halted": coordinator.emergency_halted,
            "cancelled_orders": cancelled,
            "remote_cancel_ok": coordinator.oms.last_cancel_all_remote_ok,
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
            raise HTTPException(status_code=404, detail=f"未找到城市 '{city}' 对应观测站")
        return {"station": items[0]}

    @app.post("/api/weather/stations/{city}/refresh", dependencies=[Depends(_auth_dep)])
    async def refresh_station(city: str) -> dict[str, Any]:
        from ..domain.stations import resolve_station

        st = resolve_station(city)
        if st is None:
            raise HTTPException(status_code=404, detail=f"未知城市 '{city}'")
        now_ts = coordinator.clock.now_ts()
        if st.source_type == "HKO":
            await coordinator.hko.refresh(now_ts=now_ts, force=True)
        elif st.icao:
            await coordinator.metar.refresh_stations([st], now_ts=now_ts, force=True)
        await coordinator.open_meteo.refresh_stations([st], now_ts=now_ts, force=True)
        items = coordinator.get_stations_view(city=st.city)
        return {"station": items[0]}

    # --- City Quick Controls & Per-City Config Modal ---
    @app.post("/api/cities/toggle", dependencies=[Depends(_auth_dep)])
    async def toggle_city(body: CityToggleRequest) -> dict[str, Any]:
        cur = runtime_store.settings
        overrides = dict(cur.city_overrides)
        existing = overrides.get(body.city) or CityOverride()
        overrides[body.city] = existing.model_copy(update={"enabled": body.enabled})
        updated = runtime_store.update({"city_overrides": overrides})
        return {"ok": True, "city": body.city, "enabled": body.enabled, "runtime": updated.safe_dump_json()}

    @app.post("/api/cities/bulk-toggle", dependencies=[Depends(_auth_dep)])
    async def bulk_toggle_cities(body: CityBulkToggleRequest) -> dict[str, Any]:
        from ..domain.stations import list_all_stations

        cur = runtime_store.settings
        overrides = dict(cur.city_overrides)
        target_cities = body.cities or [s.city for s in list_all_stations()]
        for c in target_cities:
            existing = overrides.get(c) or CityOverride()
            overrides[c] = existing.model_copy(update={"enabled": body.enabled})
        updated = runtime_store.update({"city_overrides": overrides})
        return {"ok": True, "count": len(target_cities), "enabled": body.enabled, "runtime": updated.safe_dump_json()}

    @app.put("/api/cities/{city}", dependencies=[Depends(_auth_dep)])
    async def update_city_config(city: str, body: CityConfigUpdateRequest) -> dict[str, Any]:
        cur = runtime_store.settings
        overrides = dict(cur.city_overrides)
        overrides[city] = CityOverride(
            enabled=body.enabled,
            daily_cap_usdc=body.daily_cap_usdc,
            peak_hour=body.peak_hour,
            trough_hour=body.trough_hour,
            hard_min_peak_minute=body.peak_hour * 60 if body.peak_hour is not None else None,
            hard_min_trough_minute=body.trough_hour * 60 if body.trough_hour is not None else None,
        )
        updated = runtime_store.update({"city_overrides": overrides})
        return {"ok": True, "city": city, "override": overrides[city].model_dump(mode="json"), "runtime": updated.safe_dump_json()}

    # --- Strategies CRUD + Clone ---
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
            raise HTTPException(status_code=404, detail="策略不存在")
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
            raise HTTPException(status_code=404, detail="策略不存在")
        return {"ok": True}

    @app.post("/api/strategies/{strategy_id}/toggle", dependencies=[Depends(_auth_dep)])
    async def toggle_strategy(strategy_id: str) -> dict[str, Any]:
        existing = await strategy_store.get(strategy_id)
        if existing is None:
            raise HTTPException(status_code=404, detail="策略不存在")
        updated = existing.model_copy(update={"enabled": not existing.enabled})
        saved = await strategy_store.upsert(updated)
        return {"strategy": saved.model_dump(mode="json")}

    @app.post("/api/strategies/{strategy_id}/clone", dependencies=[Depends(_auth_dep)])
    async def clone_strategy(strategy_id: str) -> dict[str, Any]:
        existing = await strategy_store.get(strategy_id)
        if existing is None:
            raise HTTPException(status_code=404, detail="策略不存在")
        cloned = existing.model_copy(
            update={
                "id": f"strat_{uuid4().hex[:10]}",
                "name": f"{existing.name[:68]} (副本)",
                "enabled": False,
            }
        )
        saved = await strategy_store.upsert(cloned)
        return {"strategy": saved.model_dump(mode="json")}

    # --- Fast Reaction ---
    @app.get("/api/fast-reaction/status", dependencies=[Depends(_auth_dep)])
    async def get_fast_reaction_status() -> dict[str, Any]:
        return coordinator.fast_engine.get_status_snapshot(coordinator.clob_ws.status)

    @app.post("/api/fast-reaction/toggle", dependencies=[Depends(_auth_dep)])
    async def toggle_fast_reaction(body: FastReactionToggleRequest) -> dict[str, Any]:
        updated = runtime_store.update({"fast_reaction_enabled": body.enabled})
        return {
            "ok": True,
            "enabled": updated.fast_reaction_enabled,
            "status": coordinator.fast_engine.get_status_snapshot(coordinator.clob_ws.status),
        }

    # --- Capital Reflow ---
    @app.get("/api/reflow/status", dependencies=[Depends(_auth_dep)])
    async def get_reflow_status() -> dict[str, Any]:
        return coordinator.reflow_engine.get_status(
            runtime_store.settings, coordinator.clock.now_ts()
        )

    @app.post("/api/reflow/run", dependencies=[Depends(_auth_dep)])
    async def run_reflow_now() -> dict[str, Any]:
        outcomes, summary = await coordinator.run_reflow(force=True)
        return {
            "ok": True,
            "executed": len(outcomes),
            "accepted": sum(1 for o in outcomes if o.accepted),
            "summary": summary,
            "status": coordinator.reflow_engine.get_status(
                runtime_store.settings, coordinator.clock.now_ts()
            ),
        }

    # --- Orders, Positions & Manual Buy ---
    @app.post("/api/trades/manual-buy", dependencies=[Depends(_auth_dep)])
    async def manual_buy(body: ManualBuyRequest) -> dict[str, Any]:
        outcome = await coordinator.manual_buy_bucket(
            event_id=body.event_id,
            market_id=body.market_id,
            outcome=body.outcome,
            amount_usdc=body.amount_usdc,
        )
        if not outcome.accepted:
            raise HTTPException(status_code=400, detail=outcome.message)
        return {
            "ok": True,
            "order_id": outcome.order_id,
            "state": outcome.state,
            "message": outcome.message,
        }

    @app.get("/api/orders", dependencies=[Depends(_auth_dep)])
    async def list_orders(limit: int = 150) -> dict[str, Any]:
        orders = await coordinator.ledger.list_orders(limit=min(limit, 500))
        return {"orders": orders}

    @app.post("/api/orders/{order_id}/cancel", dependencies=[Depends(_auth_dep)])
    async def cancel_order(order_id: str) -> dict[str, Any]:
        ok = await coordinator.oms.cancel_order(order_id=order_id)
        if not ok:
            raise HTTPException(status_code=404, detail="挂单不存在或撤单失败")
        return {"ok": True}

    @app.post("/api/orders/cancel-all", dependencies=[Depends(_auth_dep)])
    async def cancel_all_orders() -> dict[str, Any]:
        count = await coordinator.oms.cancel_all_orders(fee_map=coordinator._fee_map)
        if not coordinator.oms.last_cancel_all_remote_ok:
            raise HTTPException(
                status_code=502,
                detail="远端 CLOB 一键撤单失败，已保留本地挂单状态并交由对账循环逐笔核验",
            )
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

    # --- Settings, AI & System Diagnostics ---
    @app.get("/api/settings", dependencies=[Depends(_auth_dep)])
    async def get_settings() -> dict[str, Any]:
        ai_cfg = coordinator.ai_sentinel.effective_config()
        return {
            "runtime": runtime_store.settings.safe_dump_json(),
            "env": eff_env.env_diagnostics(),
            "proxy": coordinator.http_factory.effective_proxy_dict(),
            "ai": {
                "enabled": ai_cfg["enabled"],
                "base_url": ai_cfg["base_url"],
                "model": ai_cfg["model"],
                "timeout_seconds": ai_cfg["timeout_seconds"],
                "has_api_key": ai_cfg["has_api_key"],
                "presets": AI_PRESETS,
            },
        }

    @app.put("/api/settings", dependencies=[Depends(_auth_dep)])
    async def update_settings(body: RuntimeSettingsUpdate) -> dict[str, Any]:
        patch = body.model_dump(exclude_none=True, mode="python")
        reset_proxy = bool(patch.pop("reset_proxy_to_env", False))
        # Sync reflow_target_price / reflow_min_bid aliases
        if "reflow_target_price" in patch:
            patch["reflow_min_bid"] = patch["reflow_target_price"]
        elif "reflow_min_bid" in patch:
            patch["reflow_target_price"] = patch["reflow_min_bid"]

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
            await coordinator.clob_ws.reconnect()
        ai_cfg = coordinator.ai_sentinel.effective_config()
        return {
            "runtime": updated.safe_dump_json(),
            "env": eff_env.env_diagnostics(),
            "proxy": coordinator.http_factory.effective_proxy_dict(),
            "ai": {
                "enabled": ai_cfg["enabled"],
                "base_url": ai_cfg["base_url"],
                "model": ai_cfg["model"],
                "timeout_seconds": ai_cfg["timeout_seconds"],
                "has_api_key": ai_cfg["has_api_key"],
                "presets": AI_PRESETS,
            },
        }

    @app.post("/api/ai/test", dependencies=[Depends(_auth_dep)])
    async def test_ai(body: AiTestRequest) -> dict[str, Any]:
        return await coordinator.ai_sentinel.test_connection(
            base_url=body.base_url,
            api_key=body.api_key,
            model=body.model,
            timeout_seconds=body.timeout_seconds,
        )

    @app.post("/api/system/proxy-test", dependencies=[Depends(_auth_dep)])
    async def test_proxy(body: ProxyTestRequest) -> dict[str, Any]:
        target_map = {
            "gamma": ("polymarket", "https://gamma-api.polymarket.com/events?limit=1"),
            "clob": ("polymarket", "https://clob.polymarket.com/time"),
            "noaa": ("weather", "https://aviationweather.gov/api/data/metar?ids=KLGA&format=json"),
            "open_meteo": (
                "weather",
                "https://api.open-meteo.com/v1/forecast?latitude=40.7769&longitude=-73.8740&hourly=temperature_2m&forecast_days=1",
            ),
        }
        route, url = target_map[body.target]
        client = coordinator.http_factory.get(route)  # type: ignore[arg-type]
        t0 = time.perf_counter()
        try:
            resp = await client.get(url, timeout=8.0)
            latency_ms = round((time.perf_counter() - t0) * 1000, 1)
            return {
                "ok": resp.status_code == 200,
                "status_code": resp.status_code,
                "latency_ms": latency_ms,
                "target": body.target,
            }
        except Exception as e:
            latency_ms = round((time.perf_counter() - t0) * 1000, 1)
            cause = f" ({e.__cause__!r})" if getattr(e, "__cause__", None) else ""
            return {
                "ok": False,
                "latency_ms": latency_ms,
                "error": f"{type(e).__name__}: {e!r}{cause}",
                "target": body.target,
            }

    # --- System Version, One-Click Update & Graceful Restart ---
    @app.get("/api/system/version", dependencies=[Depends(_auth_dep)])
    async def get_system_version() -> dict[str, Any]:
        return await asyncio.to_thread(eff_updater.get_version_info)

    @app.post("/api/system/check-update", dependencies=[Depends(_auth_dep)])
    async def check_system_update() -> dict[str, Any]:
        return await asyncio.to_thread(eff_updater.check_for_updates)

    @app.post("/api/system/update", dependencies=[Depends(_auth_dep)])
    async def execute_system_update(body: SystemUpdateRequest | None = None) -> dict[str, Any]:
        req = body or SystemUpdateRequest()
        return await asyncio.to_thread(
            eff_updater.execute_update,
            restart=req.restart,
            install_deps=req.install_deps,
            build_frontend=req.build_frontend,
            force=req.force,
            stash_local=req.stash_local,
        )

    @app.post("/api/system/restart", dependencies=[Depends(_auth_dep)])
    async def restart_system_service(body: SystemRestartRequest | None = None) -> dict[str, Any]:
        req = body or SystemRestartRequest()
        eff_updater.schedule_restart(delay=req.delay)
        return {
            "success": True,
            "restarted": True,
            "message": f"服务平滑重启信号已下发，将在 {req.delay:.1f} 秒后生效...",
        }

    @app.get("/api/logs/export", dependencies=[Depends(_auth_dep)])
    async def export_logs() -> PlainTextResponse:
        text = await coordinator.export_logs_text()
        return PlainTextResponse(
            content=text,
            headers={"Content-Disposition": 'attachment; filename="weabot_logs.log"'},
        )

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
