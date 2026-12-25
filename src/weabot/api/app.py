"""FastAPI application wiring REST API, WebSocket stream, and built Vite SPA."""

from __future__ import annotations

import asyncio
import json
import os
import time
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any
from uuid import uuid4

import anyio
from fastapi import Depends, FastAPI, HTTPException, Query, Request, WebSocket, WebSocketDisconnect
from fastapi.middleware.cors import CORSMiddleware
from fastapi.middleware.gzip import GZipMiddleware
from fastapi.responses import FileResponse, JSONResponse, PlainTextResponse
from fastapi.staticfiles import StaticFiles
from pydantic import ValidationError

from .. import __version__
from ..adapters.ai_sentinel import AI_PRESETS
from ..config import (
    CityOverride,
    EnvSettings,
    RuntimeConfigStore,
    load_env_settings,
    redact_url_credentials,
)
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
    extract_bearer_token,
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

_STATE_CHANGING_METHODS = frozenset({"POST", "PUT", "DELETE", "PATCH"})


def _is_origin_allowed(
    origin: str,
    host_header: str | None,
    allowed_origins_set: set[str],
) -> bool:
    norm_origin = origin.strip().rstrip("/").lower()
    if not norm_origin or norm_origin == "null":
        return False
    if norm_origin in allowed_origins_set:
        return True
    if host_header:
        norm_host = host_header.strip().lower()
        if norm_host and norm_origin in {f"http://{norm_host}", f"https://{norm_host}"}:
            return True
    return False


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
    active_ws_sockets: set[WebSocket] = set()
    event_loop_ref: list[asyncio.AbstractEventLoop | None] = [None]

    shutdown_done = [False]

    async def _close_active_websockets(reason: str = "server_shutdown") -> None:
        sockets = list(active_ws_sockets)
        for ws in sockets:
            try:
                await ws.close(code=1001, reason=reason)
            except Exception:
                pass
            active_ws_sockets.discard(ws)

    async def _graceful_shutdown_resources(ws_reason: str = "server_shutdown") -> None:
        await _close_active_websockets(reason=ws_reason)
        if shutdown_done[0]:
            return
        shutdown_done[0] = True
        if start_coordinator:
            await coordinator.shutdown()
        else:
            await coordinator.http_factory.close_all()
            await live_ledger.close()
            await strategy_store.close()

    def _on_before_restart() -> bool:
        coordinator.stop_bot(persist=False)
        loop = event_loop_ref[0]
        srv = getattr(app.state, "uvicorn_server", None)
        if loop is not None and loop.is_running():
            try:
                fut = asyncio.run_coroutine_threadsafe(
                    _graceful_shutdown_resources(ws_reason="server_restart"), loop
                )
                fut.result(timeout=6.0)
            except Exception:
                pass
        if srv is not None:
            srv.should_exit = True
            return True
        return False

    eff_updater = updater or SystemUpdater(
        env=eff_env,
        http_factory=coordinator.http_factory,
        log_dir=eff_env.weabot_log_dir,
        on_before_restart=_on_before_restart,
    )

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        event_loop_ref[0] = asyncio.get_running_loop()
        shutdown_done[0] = False
        if start_coordinator:
            await coordinator.startup()
        else:
            await strategy_store.init()
            try:
                await live_ledger.init()
            except LedgerCorruptionError as e:
                coordinator.emergency_halted = True
                coordinator.emergency_reason = str(e)
                coordinator.stop_bot(persist=True)
        try:
            yield
        finally:
            await _graceful_shutdown_resources(ws_reason="server_shutdown")
            close_file_handlers()

    app = FastAPI(
        title="Weabot 2.0",
        version=__version__,
        lifespan=lifespan,
        docs_url=None if eff_env.auth_enabled else "/docs",
        redoc_url=None if eff_env.auth_enabled else "/redoc",
        openapi_url=None if eff_env.auth_enabled else "/openapi.json",
    )
    app.state.coordinator = coordinator
    app.state.env = eff_env
    app.state.ws_tickets = ws_tickets
    app.state.auth_rate_limiter = auth_rate_limiter
    app.state.updater = eff_updater
    app.state.max_ws_clients = 20
    app.state.active_ws_sockets = active_ws_sockets
    app.state.close_active_websockets = _close_active_websockets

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
    allowed_origins_set = {o.strip().rstrip("/").lower() for o in origins if o.strip()}

    @app.middleware("http")
    async def csrf_origin_guard(request: Request, call_next):
        if request.method.upper() in _STATE_CHANGING_METHODS:
            origin = request.headers.get("origin")
            if origin is not None and not _is_origin_allowed(
                origin, request.headers.get("host"), allowed_origins_set
            ):
                return JSONResponse(
                    status_code=403,
                    content={"detail": "Cross-origin state-changing request blocked"},
                )
            if not eff_env.auth_enabled:
                sec_fetch_site = (request.headers.get("sec-fetch-site") or "").strip().lower()
                if sec_fetch_site == "cross-site":
                    return JSONResponse(
                        status_code=403,
                        content={"detail": "Cross-origin state-changing request blocked"},
                    )
        return await call_next(request)

    app.add_middleware(
        CORSMiddleware,
        allow_origins=origins,
        allow_credentials=False,
        allow_methods=["GET", "POST", "PUT", "DELETE", "PATCH", "OPTIONS"],
        allow_headers=["Authorization", "X-API-Token", "Content-Type", "X-Requested-With"],
    )
    app.add_middleware(GZipMiddleware, minimum_size=1024)

    async def _auth_dep(request: Request) -> None:
        enforce_http_auth(
            request,
            eff_env,
            rate_limiter=auth_rate_limiter,
            trusted_proxy_cidrs=eff_env.trusted_proxy_cidrs_list,
        )

    # --- Health & Auth ---
    @app.get("/api/health")
    async def health(request: Request) -> dict[str, Any]:
        if eff_env.auth_enabled:
            has_auth_header = (
                "authorization" in request.headers or "x-api-token" in request.headers
            )
            if not has_auth_header:
                return {"status": "ok", "pid": os.getpid()}
            client_ip = extract_client_ip(
                request, trusted_proxy_cidrs=eff_env.trusted_proxy_cidrs_list
            )
            blocked, retry_after = auth_rate_limiter.is_blocked(client_ip)
            if blocked:
                raise HTTPException(
                    status_code=429,
                    detail="认证请求过于频繁，请稍后重试",
                    headers={"Retry-After": str(retry_after)},
                )
            token = extract_bearer_token(request)
            if not verify_token_value(token, eff_env):
                auth_rate_limiter.record_failure(client_ip)
                return {"status": "ok", "pid": os.getpid()}
            auth_rate_limiter.record_success(client_ip)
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
        client_ip = extract_client_ip(request, trusted_proxy_cidrs=eff_env.trusted_proxy_cidrs_list)
        blocked, retry_after = auth_rate_limiter.is_blocked(client_ip)
        if blocked:
            raise HTTPException(
                status_code=429,
                detail="认证请求过于频繁，请稍后重试",
                headers={"Retry-After": str(retry_after)},
            )
        if not verify_token_value(body.token.strip(), eff_env):
            auth_rate_limiter.record_failure(client_ip)
            raise HTTPException(status_code=401, detail="访问令牌无效")
        auth_rate_limiter.record_success(client_ip)
        return {"valid": True, "auth_required": True}

    @app.post("/api/auth/ws-ticket", dependencies=[Depends(_auth_dep)])
    async def issue_ws_ticket() -> dict[str, Any]:
        ticket, exp = ws_tickets.issue()
        return {"ticket": ticket, "expires_at": exp}

    # --- Dashboard & Bot Control ---
    @app.get("/api/dashboard", dependencies=[Depends(_auth_dep)])
    async def get_dashboard(refresh: bool = False) -> dict[str, Any]:
        if refresh:
            await coordinator.refresh_account_balances(force_allowance=True)
        return await coordinator.get_dashboard_snapshot()

    @app.post("/api/bot/start", dependencies=[Depends(_auth_dep)])
    async def start_bot(body: BotStartRequest | None = None) -> dict[str, Any]:
        clear_halt = bool(body.clear_emergency_halt) if body else False
        if clear_halt and not coordinator.ledger.is_initialized:
            raise HTTPException(
                status_code=409,
                detail="账本数据库尚未初始化或存在损坏，无法解除紧急熔断",
            )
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
        if not items:
            raise HTTPException(status_code=404, detail=f"未找到城市 '{st.city}' 对应观测站")
        return {"station": items[0]}

    # --- City Quick Controls & Per-City Config Modal ---
    @app.post("/api/cities/toggle", dependencies=[Depends(_auth_dep)])
    async def toggle_city(body: CityToggleRequest) -> dict[str, Any]:
        def _mut(overrides: dict[str, CityOverride]) -> None:
            existing = overrides.get(body.city) or CityOverride()
            overrides[body.city] = existing.model_copy(update={"enabled": body.enabled})

        updated = runtime_store.mutate_city_overrides(_mut)
        return {
            "ok": True,
            "city": body.city,
            "enabled": body.enabled,
            "runtime": updated.safe_dump_json(),
        }

    @app.post("/api/cities/bulk-toggle", dependencies=[Depends(_auth_dep)])
    async def bulk_toggle_cities(body: CityBulkToggleRequest) -> dict[str, Any]:
        from ..domain.stations import list_all_stations

        target_cities = body.cities or [s.city for s in list_all_stations()]

        def _mut(overrides: dict[str, CityOverride]) -> None:
            for c in target_cities:
                existing = overrides.get(c) or CityOverride()
                overrides[c] = existing.model_copy(update={"enabled": body.enabled})

        updated = runtime_store.mutate_city_overrides(_mut)
        return {
            "ok": True,
            "count": len(target_cities),
            "enabled": body.enabled,
            "runtime": updated.safe_dump_json(),
        }

    @app.put("/api/cities/{city}", dependencies=[Depends(_auth_dep)])
    async def update_city_config(city: str, body: CityConfigUpdateRequest) -> dict[str, Any]:
        def _mut(overrides: dict[str, CityOverride]) -> None:
            existing = overrides.get(city)
            if body.peak_hour is None:
                peak_min = None
            elif (
                existing is not None
                and existing.hard_min_peak_minute is not None
                and (existing.hard_min_peak_minute // 60) == body.peak_hour
            ):
                peak_min = existing.hard_min_peak_minute
            else:
                peak_min = body.peak_hour * 60

            if body.trough_hour is None:
                trough_min = None
            elif (
                existing is not None
                and existing.hard_min_trough_minute is not None
                and (existing.hard_min_trough_minute // 60) == body.trough_hour
            ):
                trough_min = existing.hard_min_trough_minute
            else:
                trough_min = body.trough_hour * 60

            overrides[city] = CityOverride(
                enabled=body.enabled,
                daily_cap_usdc=body.daily_cap_usdc,
                peak_hour=body.peak_hour,
                trough_hour=body.trough_hour,
                hard_min_peak_minute=peak_min,
                hard_min_trough_minute=trough_min,
                foehn_sector_start_deg=body.foehn_sector_start_deg,
                foehn_sector_end_deg=body.foehn_sector_end_deg,
                is_coastal_override=body.is_coastal_override,
            )

        updated = runtime_store.mutate_city_overrides(_mut)
        return {
            "ok": True,
            "city": city,
            "override": updated.city_overrides[city].model_dump(mode="json"),
            "runtime": updated.safe_dump_json(),
        }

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
        patch = body.model_dump(exclude_none=True, mode="python")
        if "strict_maker" in patch and "post_only" not in patch:
            patch["post_only"] = patch["strict_maker"]
        elif "post_only" in patch and "strict_maker" not in patch:
            patch["strict_maker"] = patch["post_only"]
        if "min_bid2_price" in patch and "min_bid2_support" not in patch:
            patch["min_bid2_support"] = patch["min_bid2_price"]
        elif "min_bid2_support" in patch and "min_bid2_price" not in patch:
            patch["min_bid2_price"] = patch["min_bid2_support"]

        def _apply_patch(existing: StrategyConfig) -> StrategyConfig:
            merged = existing.model_dump(mode="python")
            merged.update(patch)
            merged["id"] = strategy_id
            return StrategyConfig.model_validate(merged)

        try:
            saved = await strategy_store.update_by_id(strategy_id, _apply_patch)
        except ValidationError as exc:
            raise HTTPException(status_code=422, detail=json.loads(exc.json())) from exc
        if saved is None:
            raise HTTPException(status_code=404, detail="策略不存在")
        return {"strategy": saved.model_dump(mode="json")}

    @app.delete("/api/strategies/{strategy_id}", dependencies=[Depends(_auth_dep)])
    async def delete_strategy(strategy_id: str) -> dict[str, Any]:
        deleted = await strategy_store.delete(strategy_id)
        if not deleted:
            raise HTTPException(status_code=404, detail="策略不存在")
        return {"ok": True}

    @app.post("/api/strategies/{strategy_id}/toggle", dependencies=[Depends(_auth_dep)])
    async def toggle_strategy(strategy_id: str) -> dict[str, Any]:
        saved = await strategy_store.toggle_by_id(strategy_id)
        if saved is None:
            raise HTTPException(status_code=404, detail="策略不存在")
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
    async def list_orders(limit: int = Query(default=150, ge=1, le=500)) -> dict[str, Any]:
        orders = await coordinator.list_enriched_orders(limit=limit)
        return {"orders": orders}

    @app.post("/api/orders/{order_id}/cancel", dependencies=[Depends(_auth_dep)])
    async def cancel_order(order_id: str) -> dict[str, Any]:
        ord_row = await coordinator.ledger.get_order(order_id)
        fee_schedule = coordinator._fee_map.get(ord_row["market_id"]) if ord_row else None
        ok = await coordinator.oms.cancel_order(order_id=order_id, fee_schedule=fee_schedule)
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
        positions, fills = await coordinator.list_enriched_positions_and_fills(limit=200)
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
        if "proxy_url" in patch and not reset_proxy:
            submitted_proxy = str(patch["proxy_url"]).strip()
            if "***@" in submitted_proxy:
                current_rt = runtime_store.settings
                stored_raw = current_rt.proxy_url
                if stored_raw is not None and submitted_proxy == redact_url_credentials(stored_raw):
                    patch.pop("proxy_url", None)
                elif stored_raw is None:
                    env_raw = eff_env.proxy_url.strip()
                    if env_raw and submitted_proxy == redact_url_credentials(env_raw):
                        patch.pop("proxy_url", None)

        proxy_changed = reset_proxy or any(k in patch for k in proxy_fields)
        if reset_proxy:
            for k in proxy_fields:
                patch[k] = None

        if "ai_base_url" in patch:
            current_rt = runtime_store.settings
            env_ai_base = eff_env.ai_base_url.strip()
            current_eff_base = (
                (current_rt.ai_base_url or "").strip() or env_ai_base
            ).rstrip("/")
            new_eff_base = ((patch["ai_base_url"] or "").strip() or env_ai_base).rstrip("/")
            if new_eff_base != current_eff_base and not (patch.get("ai_api_key") or "").strip():
                patch["ai_api_key"] = ""

        updated = runtime_store.update(patch)
        coordinator.open_meteo.set_cache_ttl(updated.forecast_sync_seconds)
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
                "error": redact_url_credentials(f"{type(e).__name__}: {e!r}{cause}"),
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
        result = await asyncio.to_thread(
            eff_updater.execute_update,
            restart=req.restart,
            install_deps=req.install_deps,
            build_frontend=req.build_frontend,
            force=req.force,
            stash_local=req.stash_local,
        )
        if result.get("restarted"):
            await _close_active_websockets(reason="server_restart")
        return result

    @app.post("/api/system/restart", dependencies=[Depends(_auth_dep)])
    async def restart_system_service(body: SystemRestartRequest | None = None) -> dict[str, Any]:
        req = body or SystemRestartRequest()
        res = eff_updater.schedule_restart(delay=req.delay)
        if isinstance(res, tuple):
            ok, msg = res
            if not ok:
                raise HTTPException(status_code=409, detail=msg)
        await _close_active_websockets(reason="server_restart")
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
        origin = websocket.headers.get("origin")
        if origin is not None and not _is_origin_allowed(
            origin, websocket.headers.get("host"), allowed_origins_set
        ):
            await websocket.close(code=1008, reason="forbidden_origin")
            return

        if eff_env.auth_enabled:
            ticket = websocket.query_params.get("ticket")
            if not ws_tickets.consume(ticket):
                await websocket.close(code=1008, reason="unauthorized")
                return

        if len(active_ws_sockets) >= app.state.max_ws_clients:
            await websocket.close(code=1013, reason="too_many_connections")
            return
        active_ws_sockets.add(websocket)

        queue: asyncio.Queue[dict[str, Any]] | None = None
        try:
            await websocket.accept()
            queue = coordinator.subscribe_ws()
            send_lock = asyncio.Lock()
            snap = await coordinator.get_dashboard_snapshot()
            async with send_lock:
                await websocket.send_json({"type": "snapshot", "data": snap})

            async def _reader() -> None:
                while True:
                    msg = await websocket.receive_text()
                    if msg == "ping":
                        async with send_lock:
                            await websocket.send_text("pong")

            reader_task = asyncio.create_task(_reader())
            wait_q: asyncio.Task[dict[str, Any]] | None = None
            try:
                while True:
                    wait_q = asyncio.create_task(queue.get())
                    done, _ = await asyncio.wait(
                        {reader_task, wait_q}, return_when=asyncio.FIRST_COMPLETED
                    )
                    if reader_task in done:
                        wait_q.cancel()
                        with anyio.CancelScope(shield=True):
                            await asyncio.gather(wait_q, return_exceptions=True)
                        wait_q = None
                        break
                    payload = wait_q.result()
                    wait_q = None
                    async with send_lock:
                        await websocket.send_json(payload)
            finally:
                with anyio.CancelScope(shield=True):
                    if wait_q is not None:
                        if not wait_q.done():
                            wait_q.cancel()
                        await asyncio.gather(wait_q, return_exceptions=True)
                    reader_task.cancel()
                    await asyncio.gather(reader_task, return_exceptions=True)
        except WebSocketDisconnect:
            pass
        finally:
            if queue is not None:
                coordinator.unsubscribe_ws(queue)
            active_ws_sockets.discard(websocket)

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
