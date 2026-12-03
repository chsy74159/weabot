"""Single-coordinator orchestration engine bridging adapters, strategies, RiskGate, and OMS."""

from __future__ import annotations

import asyncio
import logging
from dataclasses import replace
from decimal import Decimal
from typing import Any
from zoneinfo import ZoneInfo

from ..adapters.ai_sentinel import AiAnomalySentinel
from ..adapters.hko_weather import HkoCacheEntry, HkoWeatherAdapter
from ..adapters.http_factory import HttpClientFactory
from ..adapters.noaa_metar import NoaaMetarAdapter, StationMetarCacheEntry
from ..adapters.open_meteo import OpenMeteoAdapter
from ..adapters.polymarket_clob import OrderSigner, PolymarketClobAdapter
from ..adapters.polymarket_gamma import PolymarketGammaAdapter
from ..adapters.polymarket_ws import PolymarketWsAdapter
from ..config import EnvSettings, RuntimeConfigStore
from ..domain.clock import Clock, SystemClock
from ..domain.fees import FeeSchedule
from ..domain.models import MarketOutcomeSpec, OpenPositionView, WeatherEventSpec
from ..domain.oracle import (
    StationDailyTruth,
    build_station_daily_truth,
    evaluate_bucket_settlement_state,
    evaluate_peak_pass,
)
from ..domain.orderbook import OrderBookHub
from ..domain.orders import OrderIntent, quantize_price_to_tick
from ..domain.stations import (
    SettlementRuleVerifier,
    StationSpec,
    list_all_stations,
    register_dynamic_station,
    station_tradable_policy,
)
from ..domain.units import ObservationReading, TempUnit
from ..logging_utils import get_log_ring_buffer
from ..persistence.ledger import AsyncLedger, LedgerCorruptionError
from ..persistence.strategy_store import StrategyStore
from ..strategies.duty_timer import RollingDutyCycleTimer
from ..strategies.flash_dislocation import FlashDislocationEvaluator
from ..strategies.low_temp_eliminator import evaluate_low_temp_eliminator
from ..strategies.position_guardian import evaluate_position_guardian
from ..strategies.tail_harvester import CandidateEvaluation, evaluate_tail_harvester
from .oms import ExecutionOutcome, LiveClobGateway, OrderManagementSystem
from .risk_gate import PreTradeRiskGate

logger = logging.getLogger("TradingCoordinator")


class TradingCoordinator:
    """Owns lifecycle, background ingestion loops, strategy evaluation, and UI state snapshots."""

    def __init__(
        self,
        *,
        env: EnvSettings,
        runtime_store: RuntimeConfigStore,
        strategy_store: StrategyStore,
        ledger: AsyncLedger,
        clock: Clock | None = None,
    ):
        self.env = env
        self.runtime_store = runtime_store
        self.strategy_store = strategy_store
        self.ledger = ledger
        self.clock: Clock = clock or SystemClock()

        self.http_factory = HttpClientFactory(env, runtime_store=runtime_store)
        self.book_hub = OrderBookHub()
        self.metar = NoaaMetarAdapter(self.http_factory)
        self.hko = HkoWeatherAdapter(self.http_factory)
        self.open_meteo = OpenMeteoAdapter(
            self.http_factory,
            cache_ttl_seconds=runtime_store.settings.forecast_sync_seconds,
        )
        self.gamma = PolymarketGammaAdapter(self.http_factory)
        self.signer = OrderSigner(env)
        self.clob = PolymarketClobAdapter(self.http_factory, env, self.signer)
        self.ai_sentinel = AiAnomalySentinel(self.http_factory, env)
        self.clob_ws = PolymarketWsAdapter(
            self.book_hub,
            self.clock,
            on_reconnect=self._on_ws_reconnect,
        )

        self.duty_timer = RollingDutyCycleTimer()
        self.flash_eval = FlashDislocationEvaluator()
        self.risk_gate = PreTradeRiskGate()
        self.gateway = LiveClobGateway(signer=self.signer, clob=self.clob)
        self.oms = OrderManagementSystem(
            clock=self.clock,
            ledger=ledger,
            gateway=self.gateway,
        )

        self.bot_running: bool = False
        self.emergency_halted: bool = False
        self.emergency_reason: str = ""

        self._events: list[WeatherEventSpec] = []
        self._events_by_id: dict[str, WeatherEventSpec] = {}
        self._truths_by_event: dict[str, StationDailyTruth] = {}
        self._candidates: list[CandidateEvaluation] = []
        self._live_wallet_cash_usdc: Decimal | None = None
        self._live_pol_balance: Decimal = Decimal("0")
        self._needs_snapshot_sync: bool = False
        self._tasks: list[asyncio.Task[None]] = []
        self._started = False
        self._ws_listeners: set[asyncio.Queue[dict[str, Any]]] = set()

    def _on_ws_reconnect(self) -> None:
        self.flash_eval.reset()
        self._needs_snapshot_sync = True

    async def startup(self) -> None:
        if self._started:
            return
        await self.strategy_store.init()
        try:
            await self.ledger.init()
        except LedgerCorruptionError as e:
            self.emergency_halted = True
            self.emergency_reason = str(e)
            self.bot_running = False
            logger.critical(f"[Fail-Closed] {e}")

        self._started = True
        await self.clob_ws.start()
        self._tasks = [
            asyncio.create_task(self._catalog_loop()),
            asyncio.create_task(self._weather_loop()),
            asyncio.create_task(self._strategy_loop()),
            asyncio.create_task(self._reconcile_loop()),
            asyncio.create_task(self._broadcast_loop()),
        ]
        get_log_ring_buffer().add_event("INFO", "Weabot 2.0 Live Coordinator started")

    async def shutdown(self) -> None:
        self.bot_running = False
        for t in self._tasks:
            t.cancel()
        for t in self._tasks:
            try:
                await t
            except asyncio.CancelledError:
                pass
        self._tasks.clear()
        await self.clob_ws.stop()
        await self.http_factory.close_all()
        await self.ledger.close()
        await self.strategy_store.close()
        self._started = False

    def start_bot(self, *, clear_emergency_halt: bool = False) -> tuple[bool, str]:
        if not self.signer.is_ready:
            return (
                False,
                "POLYMARKET_PRIVATE_KEY is not configured in .env (console is read-only)",
            )
        if self.emergency_halted:
            if not clear_emergency_halt:
                return False, f"Emergency halt active: {self.emergency_reason}"
            self.emergency_halted = False
            self.emergency_reason = ""
            get_log_ring_buffer().add_event(
                "WARNING", "Operator cleared emergency halt and resumed bot", logger_name="Audit"
            )
        self.bot_running = True
        get_log_ring_buffer().add_event("INFO", "Live trading bot started")
        return True, "Bot started"

    def stop_bot(self) -> None:
        self.bot_running = False
        get_log_ring_buffer().add_event("INFO", "Trading bot paused")

    async def trigger_emergency_halt(self, reason: str = "Manual emergency halt") -> int:
        self.bot_running = False
        self.emergency_halted = True
        self.emergency_reason = reason
        cancelled = await self.oms.cancel_all_orders()
        get_log_ring_buffer().add_event(
            "ERROR", f"EMERGENCY HALT triggered ({reason}); cancelled {cancelled} orders", logger_name="Audit"
        )
        return cancelled

    def _get_station_readings(self, station: StationSpec) -> list[ObservationReading]:
        if station.source_type == "HKO":
            return self.hko.get_cached_readings()
        if station.icao:
            return self.metar.get_cached_readings(station.icao)
        return []

    def _get_station_cache_entry(
        self, station: StationSpec
    ) -> StationMetarCacheEntry | HkoCacheEntry | None:
        if station.source_type == "HKO":
            return self.hko.get_cache_entry()
        if station.icao:
            return self.metar.get_cache_entry(station.icao)
        return None

    async def _resolve_dynamic_station(self, ev: WeatherEventSpec) -> WeatherEventSpec:
        if ev.verification.station is not None or not ev.verification.extracted_icao:
            return ev
        icao = ev.verification.extracted_icao.upper()
        info = await self.metar.fetch_station_info(icao)
        if info is None:
            return ev
        try:
            lat = float(info["lat"])
            lon = float(info["lon"])
        except Exception:
            return ev
        try:
            elev = int(round(float(info.get("elev") or 0)))
        except Exception:
            elev = 0

        tz_name = await self.open_meteo.resolve_timezone(lat, lon) or "UTC"
        try:
            ZoneInfo(tz_name)
        except Exception:
            tz_name = "UTC"

        country = str(info.get("country") or "").upper()
        if ev.markets:
            unit: TempUnit = ev.markets[0].bound.unit
        else:
            unit = "F" if country == "US" or icao.startswith("K") else "C"

        src_type = (
            ev.verification.resolved_source_type
            if ev.verification.resolved_source_type in ("NOAA_METAR", "WUNDERGROUND")
            else "NOAA_METAR"
        )
        city_name = (ev.city_hint or str(info.get("site") or icao)).strip()
        site_name = str(info.get("site") or city_name).strip()
        sched = "US_ASOS" if (unit == "F" or icao.startswith("K")) else "GLOBAL_ICAO"
        spec = StationSpec(
            city=city_name,
            name_cn="",
            station_name=f"{site_name} ({icao})" if icao not in site_name else site_name,
            icao=icao,
            source_type=src_type,
            resolution_url=ev.resolution_source
            or f"https://www.weather.gov/wrh/timeseries?site={icao.lower()}",
            tz_name=tz_name,
            lat=lat,
            lon=lon,
            elevation_m=elev,
            unit=unit,
            schedule_type=sched,
        )
        register_dynamic_station(spec)
        new_ver = SettlementRuleVerifier.verify(
            ev.city_hint, ev.resolution_source, ev.description
        )
        logger.info(
            f"[Catalog] Dynamically registered station {spec.city} ({spec.icao}, {spec.tz_name}, {spec.unit})"
        )
        return replace(ev, verification=new_ver)

    async def sync_catalog_once(self) -> None:
        raw_events = await self.gamma.fetch_events()
        events: list[WeatherEventSpec] = []
        for ev in raw_events:
            if ev.verification.station is None and ev.verification.extracted_icao:
                ev = await self._resolve_dynamic_station(ev)
            events.append(ev)
        self._events = events
        self._events_by_id = {e.event_id: e for e in events}
        sub_tokens: set[str] = set()
        for ev in events:
            for m in ev.markets:
                self.book_hub.register_pair(m.yes_token_id, m.no_token_id)
                if ev.is_tradable and not m.closed and m.accepting_orders:
                    sub_tokens.add(m.yes_token_id)
                    sub_tokens.add(m.no_token_id)
        await self.clob_ws.set_subscriptions(sub_tokens)
        await self._hydrate_missing_orderbooks(sub_tokens)
        await self._settle_resolved_positions()

    async def _hydrate_missing_orderbooks(self, token_ids: set[str]) -> None:
        force_all = self._needs_snapshot_sync
        self._needs_snapshot_sync = False
        now_ts = self.clock.now_ts()
        targets = [
            tok
            for tok in token_ids
            if force_all or not self.book_hub.get_or_create(tok).has_snapshot
        ]
        # Fetch in bounded concurrency
        sem = asyncio.Semaphore(10)

        async def _pull(tok: str) -> None:
            async with sem:
                snap = await self.clob.get_orderbook(tok)
                if snap is not None:
                    self.book_hub.get_or_create(tok).apply_snapshot(snap[0], snap[1], now_ts)

        if targets:
            await asyncio.gather(*(_pull(t) for t in targets[:80]), return_exceptions=True)

    async def sync_weather_once(self, force: bool = False) -> None:
        now_ts = self.clock.now_ts()
        # Refresh all active event stations (or all registered stations if catalog empty)
        active_stations: dict[str, StationSpec] = {}
        for ev in self._events:
            st = ev.verification.station
            if st is not None:
                active_stations[st.city] = st
        if not active_stations:
            for st in list_all_stations():
                active_stations[st.city] = st

        stations = list(active_stations.values())
        icao_stations = [s for s in stations if s.icao]
        has_hko = any(s.source_type == "HKO" for s in stations)

        if icao_stations:
            await self.metar.refresh_stations(icao_stations, now_ts=now_ts, force=force)
        if has_hko:
            await self.hko.refresh(now_ts=now_ts, force=force)
        await self.open_meteo.refresh_stations(stations, now_ts=now_ts, force=force)

        if self.env.ai_sentinel_enabled:
            for st in stations:
                readings = self._get_station_readings(st)
                fc = self.open_meteo.get_cached(st.city)
                local_date = self.clock.now_utc().astimezone(ZoneInfo(st.tz_name)).date()
                truth = build_station_daily_truth(st, readings, target_date=local_date, now_ts=now_ts)
                await self.ai_sentinel.evaluate_station(
                    station=st, truth=truth, forecast=fc, now_ts=now_ts
                )

    async def run_strategy_cycle(self) -> list[ExecutionOutcome]:
        now_ts = self.clock.now_ts()
        settings = self.runtime_store.settings
        strategies = await self.strategy_store.list_all()

        if self.signer.is_ready:
            bal = await self.clob.get_onchain_balances()
            if bal.get("query_success"):
                self._live_wallet_cash_usdc = bal["usdc_total"]
                self._live_pol_balance = bal["pol"]
            else:
                self._live_wallet_cash_usdc = None
        else:
            self._live_wallet_cash_usdc = None

        fee_map: dict[str, FeeSchedule] = {}
        truths_by_event: dict[str, StationDailyTruth] = {}
        for ev in self._events:
            for m in ev.markets:
                fee_map[m.market_id] = m.fee_schedule
            if ev.verification.station is not None:
                st = ev.verification.station
                readings = self._get_station_readings(st)
                truths_by_event[ev.event_id] = build_station_daily_truth(
                    st, readings, target_date=ev.target_date, now_ts=now_ts
                )
        self._truths_by_event = truths_by_event

        # Evaluate all strategies & Guardian
        candidates: list[CandidateEvaluation] = []
        intents: list[tuple[OrderIntent, WeatherEventSpec, StationDailyTruth | None]] = []

        # 1. Position Guardian (Stop-loss & 0.998 reflow) runs first
        open_positions = await self.ledger.list_open_positions()
        guardian_intents = evaluate_position_guardian(
            positions=open_positions,
            events_by_id=self._events_by_id,
            truths_by_event=truths_by_event,
            book_hub=self.book_hub,
            settings=settings,
            now_ts=now_ts,
        )
        for gi in guardian_intents:
            ev = self._events_by_id.get(gi.event_id)
            if ev is not None:
                intents.append((gi, ev, truths_by_event.get(ev.event_id)))

        # 2. Entry Strategies (all verified tradable events)
        for ev in self._events:
            if not ev.is_tradable or ev.verification.station is None:
                continue
            st = ev.verification.station
            truth = truths_by_event[ev.event_id]
            fc = self.open_meteo.get_cached(st.city)
            city_ovr = settings.city_overrides.get(st.city)
            peak_ovr = city_ovr.hard_min_peak_minute if city_ovr else None
            trough_ovr = city_ovr.hard_min_trough_minute if city_ovr else None

            for strat in strategies:
                if not strat.enabled:
                    continue
                if strat.strategy_type in ("tail_market_taker", "tail_limit_maker"):
                    evals = evaluate_tail_harvester(
                        strategy=strat,
                        event=ev,
                        truth=truth,
                        forecast=fc,
                        book_hub=self.book_hub,
                        timer=self.duty_timer,
                        now_ts=now_ts,
                        hard_min_peak_minute_override=peak_ovr,
                        hard_min_trough_minute_override=trough_ovr,
                    )
                    candidates.extend(evals)
                    for c in evals:
                        if c.intent is not None:
                            intents.append((c.intent, ev, truth))
                elif strat.strategy_type == "low_temp_no":
                    evals = evaluate_low_temp_eliminator(
                        strategy=strat,
                        event=ev,
                        truth=truth,
                        forecast=fc,
                        book_hub=self.book_hub,
                        timer=self.duty_timer,
                        now_ts=now_ts,
                        hard_min_trough_minute_override=trough_ovr,
                    )
                    candidates.extend(evals)
                    for c in evals:
                        if c.intent is not None:
                            intents.append((c.intent, ev, truth))
                elif strat.strategy_type == "flash_dislocation":
                    f_intents = self.flash_eval.evaluate(
                        strategy=strat,
                        event=ev,
                        truth=truth,
                        forecast=fc,
                        book_hub=self.book_hub,
                        now_ts=now_ts,
                        hard_min_peak_minute_override=peak_ovr,
                    )
                    for fi in f_intents:
                        intents.append((fi, ev, truth))

        self._candidates = candidates
        self.duty_timer.prune_stale(now_ts)

        outcomes: list[ExecutionOutcome] = []
        for intent, ev, truth in intents:
            ai_assess = self.ai_sentinel.get_assessment(intent.city)
            risk = self.risk_gate.evaluate(
                intent=intent,
                event=ev,
                truth=truth,
                settings=settings,
                bot_running=self.bot_running,
                emergency_halted=self.emergency_halted,
                ai_assessment=ai_assess,
                is_manual=False,
            )
            if not risk.approved:
                continue
            outcome = await self.oms.submit_intent(
                intent=intent,
                risk=risk,
                allow_multi_same_side=settings.allow_multi_strategy_same_side,
                fee_schedule=fee_map.get(intent.market_id),
                wallet_cash_usdc=self._live_wallet_cash_usdc,
            )
            outcomes.append(outcome)
            if outcome.accepted:
                get_log_ring_buffer().add_event(
                    "INFO",
                    f"[LIVE] {intent.side} {intent.outcome} {intent.city} {intent.bucket_label}: {outcome.message}",
                    city=intent.city,
                )
        return outcomes

    async def manual_close_position(self, position_id: str) -> ExecutionOutcome:
        positions = await self.ledger.list_open_positions()
        pos: OpenPositionView | None = next((p for p in positions if p.position_id == position_id), None)
        if pos is None:
            return ExecutionOutcome(False, None, "REJECTED_RISK", "Open position not found")

        top = self.book_hub.top_of_book(pos.token_id)
        if top is None or top.best_bid is None:
            return ExecutionOutcome(False, None, "REJECTED_RISK", "No live bid liquidity to close position")

        now_ts = self.clock.now_ts()
        min_px = quantize_price_to_tick(max(pos.tick_size, top.best_bid * Decimal("0.90")), pos.tick_size)
        intent = OrderIntent(
            idempotency_key=f"manual_close:{pos.position_id}:{int(now_ts * 10)}",
            strategy_id="manual_close",
            strategy_type="manual_close",
            city=pos.city,
            station_local_date=pos.station_local_date,
            event_id=pos.event_id,
            condition_id=pos.condition_id,
            market_id=pos.market_id,
            market_question=pos.market_question,
            bucket_label=pos.bucket_label,
            token_id=pos.token_id,
            counter_token_id=pos.counter_token_id,
            outcome=pos.outcome,
            side="SELL",
            order_kind="MARKET_IOC",
            limit_price=min_px,
            amount_usdc=(pos.shares * top.best_bid).quantize(Decimal("0.01")),
            shares=pos.shares,
            tick_size=pos.tick_size,
            min_order_size=pos.min_order_size,
            neg_risk=pos.neg_risk,
            post_only=False,
            reason="Manual operator close",
            position_id=pos.position_id,
            created_ts=now_ts,
        )
        risk = self.risk_gate.evaluate(
            intent=intent,
            event=self._events_by_id.get(pos.event_id),
            truth=self._truths_by_event.get(pos.event_id),
            settings=self.runtime_store.settings,
            bot_running=self.bot_running,
            emergency_halted=self.emergency_halted,
            is_manual=True,
        )
        return await self.oms.submit_intent(
            intent=intent,
            risk=risk,
            allow_multi_same_side=False,
            wallet_cash_usdc=self._live_wallet_cash_usdc,
        )

    async def _settle_resolved_positions(self) -> None:
        now_ts = self.clock.now_ts()
        positions = await self.ledger.list_open_positions()
        for pos in positions:
            ev = self._events_by_id.get(pos.event_id)
            if ev is None:
                continue
            m: MarketOutcomeSpec | None = next(
                (mk for mk in ev.markets if mk.market_id == pos.market_id), None
            )
            if m and m.resolved and m.winning_outcome is not None:
                await self.ledger.settle_resolved_position(
                    position_id=pos.position_id,
                    winning_outcome=m.winning_outcome,
                    now_ts=now_ts,
                )

    async def _catalog_loop(self) -> None:
        while True:
            try:
                await self.sync_catalog_once()
            except asyncio.CancelledError:
                raise
            except Exception as e:
                logger.warning(f"[CatalogLoop] Error: {e}")
            await asyncio.sleep(self.runtime_store.settings.catalog_sync_seconds)

    async def _weather_loop(self) -> None:
        while True:
            try:
                await self.sync_weather_once()
            except asyncio.CancelledError:
                raise
            except Exception as e:
                logger.warning(f"[WeatherLoop] Error: {e}")
            await asyncio.sleep(60.0)

    async def _strategy_loop(self) -> None:
        while True:
            try:
                await self.run_strategy_cycle()
            except asyncio.CancelledError:
                raise
            except Exception as e:
                logger.warning(f"[StrategyLoop] Error: {e}")
            await asyncio.sleep(self.runtime_store.settings.scan_interval_seconds)

    async def _reconcile_loop(self) -> None:
        while True:
            try:
                await self.oms.reconcile_open_orders()
            except asyncio.CancelledError:
                raise
            except Exception as e:
                logger.warning(f"[ReconcileLoop] Error: {e}")
            await asyncio.sleep(3.0)

    async def _broadcast_loop(self) -> None:
        while True:
            try:
                if self._ws_listeners:
                    snap = await self.get_dashboard_snapshot()
                    msg = {"type": "snapshot", "data": snap}
                    for q in list(self._ws_listeners):
                        if q.full():
                            try:
                                q.get_nowait()
                            except asyncio.QueueEmpty:
                                pass
                        q.put_nowait(msg)
            except asyncio.CancelledError:
                raise
            except Exception:
                pass
            await asyncio.sleep(2.0)

    def subscribe_ws(self) -> asyncio.Queue[dict[str, Any]]:
        q: asyncio.Queue[dict[str, Any]] = asyncio.Queue(maxsize=10)
        self._ws_listeners.add(q)
        return q

    def unsubscribe_ws(self, q: asyncio.Queue[dict[str, Any]]) -> None:
        self._ws_listeners.discard(q)

    async def get_dashboard_snapshot(self) -> dict[str, Any]:
        acct = await self.ledger.get_account_summary()
        positions = await self.ledger.list_positions(limit=100)
        open_orders = await self.ledger.list_orders(
            states=("SIGNED_PENDING", "LIVE_OPEN", "LIVE_DELAYED", "RECONCILING", "PARTIALLY_FILLED"),
            limit=100,
        )
        fills = await self.ledger.list_fills(limit=50)
        strategies = await self.strategy_store.list_all()

        # Enrich open positions with live mark-to-market bid
        enriched_pos: list[dict[str, Any]] = []
        unrealized_total = Decimal("0")
        position_value = Decimal("0")
        for p in positions:
            item = dict(p)
            if p["status"] == "OPEN":
                top = self.book_hub.top_of_book(p["token_id"])
                mark = top.best_bid if (top and top.best_bid is not None) else Decimal(str(p["avg_entry_price"]))
                shares = Decimal(str(p["shares"]))
                cost = Decimal(str(p["cost_basis_usdc"]))
                mkt_val = shares * mark
                position_value += mkt_val
                unrealized_total += mkt_val - cost
                item["mark_price"] = str(mark)
                item["market_value_usdc"] = str(mkt_val.quantize(Decimal("0.01")))
                item["unrealized_pnl_usdc"] = str((mkt_val - cost).quantize(Decimal("0.01")))
            else:
                item["mark_price"] = p["avg_entry_price"]
                item["market_value_usdc"] = "0"
                item["unrealized_pnl_usdc"] = "0"
            enriched_pos.append(item)

        cash = (
            self._live_wallet_cash_usdc
            if self._live_wallet_cash_usdc is not None
            else Decimal(str(acct["cash_usdc"]))
        )
        reserved = Decimal(str(acct["reserved_usdc"]))
        available = max(Decimal("0"), cash - reserved)
        equity = cash + position_value

        tradable_count = sum(1 for e in self._events if e.is_tradable)
        observe_count = len(self._events) - tradable_count

        return {
            "ts": self.clock.now_ts(),
            "signer_ready": self.signer.is_ready,
            "wallet_address": self.signer.maker_address,
            "bot_running": self.bot_running,
            "emergency_halted": self.emergency_halted,
            "emergency_reason": self.emergency_reason,
            "clob_ws_status": self.clob_ws.status,
            "account": {
                "cash_usdc": str(cash.quantize(Decimal("0.01"))),
                "reserved_usdc": str(reserved.quantize(Decimal("0.01"))),
                "available_usdc": str(available.quantize(Decimal("0.01"))),
                "position_value_usdc": str(position_value.quantize(Decimal("0.01"))),
                "equity_usdc": str(equity.quantize(Decimal("0.01"))),
                "realized_pnl_usdc": str(Decimal(str(acct["realized_pnl_usdc"])).quantize(Decimal("0.01"))),
                "unrealized_pnl_usdc": str(unrealized_total.quantize(Decimal("0.01"))),
                "pol_balance": str(self._live_pol_balance.quantize(Decimal("0.0001"))),
                "live_balance_available": self._live_wallet_cash_usdc is not None,
            },
            "summary": {
                "total_events": len(self._events),
                "tradable_events": tradable_count,
                "observe_only_events": observe_count,
                "enabled_strategies": sum(1 for s in strategies if s.enabled),
            },
            "candidates": [
                {
                    "strategy_id": c.strategy_id,
                    "strategy_name": c.strategy_name,
                    "strategy_type": c.strategy_type,
                    "city": c.city,
                    "event_id": c.event_id,
                    "market_id": c.market_id,
                    "token_id": c.token_id,
                    "bucket_label": c.bucket_label,
                    "outcome": c.outcome,
                    "settlement_state": c.settlement_state,
                    "best_bid": str(c.best_bid) if c.best_bid is not None else None,
                    "best_ask": str(c.best_ask) if c.best_ask is not None else None,
                    "spread": str(c.spread) if c.spread is not None else None,
                    "ask_depth_usdc": str(c.ask_depth_usdc.quantize(Decimal("0.01"))),
                    "net_ev_per_usdc": str(c.net_ev_per_usdc.quantize(Decimal("0.0001"))) if c.net_ev_per_usdc is not None else None,
                    "peak_passed": c.peak_passed,
                    "peak_reasons": list(c.peak_reasons),
                    "timer": {
                        "key": c.timer.key,
                        "status": c.timer.status,
                        "elapsed_seconds": c.timer.elapsed_seconds,
                        "target_seconds": c.timer.target_seconds,
                        "duty_cycle": c.timer.duty_cycle,
                        "last_passed": c.timer.last_passed,
                    },
                }
                for c in self._candidates[:40]
            ],
            "positions": enriched_pos,
            "open_orders": open_orders,
            "recent_fills": fills,
            "logs": get_log_ring_buffer().recent(80),
        }

    def get_markets_view(self) -> list[dict[str, Any]]:
        now_ts = self.clock.now_ts()
        out: list[dict[str, Any]] = []
        for ev in self._events:
            st = ev.verification.station
            truth = self._truths_by_event.get(ev.event_id)
            if truth is None and st is not None:
                readings = self._get_station_readings(st)
                truth = build_station_daily_truth(st, readings, target_date=ev.target_date, now_ts=now_ts)

            buckets_view: list[dict[str, Any]] = []
            for m in ev.markets:
                y_top = self.book_hub.top_of_book(m.yes_token_id)
                n_top = self.book_hub.top_of_book(m.no_token_id)
                s_state = (
                    evaluate_bucket_settlement_state(m.bound, truth, ev.category)
                    if truth is not None
                    else "STILL_LIVE"
                )
                y_ask = y_top.best_ask if (y_top and y_top.best_ask is not None) else m.gamma_yes_price
                y_bid = y_top.best_bid if (y_top and y_top.best_bid is not None) else None
                net_ev = (
                    m.fee_schedule.net_ev_per_usdc(
                        win_prob=Decimal("0.992"), fill_price=y_ask, is_maker=False
                    )
                    if Decimal("0") < y_ask < Decimal("1")
                    else None
                )
                buckets_view.append(
                    {
                        "market_id": m.market_id,
                        "question": m.question,
                        "label": m.bound.label,
                        "kind": m.bound.kind,
                        "lo_int": m.bound.lo_int,
                        "hi_int": m.bound.hi_int,
                        "unit": m.bound.unit,
                        "yes_token_id": m.yes_token_id,
                        "no_token_id": m.no_token_id,
                        "tick_size": str(m.tick_size),
                        "min_order_size": str(m.min_order_size),
                        "fees_enabled": m.fee_schedule.fees_enabled,
                        "settlement_state": s_state,
                        "yes_best_bid": str(y_bid) if y_bid is not None else None,
                        "yes_best_ask": str(y_ask) if y_ask is not None else None,
                        "no_best_bid": str(n_top.best_bid) if (n_top and n_top.best_bid is not None) else None,
                        "no_best_ask": str(n_top.best_ask) if (n_top and n_top.best_ask is not None) else None,
                        "spread": str(y_top.spread) if (y_top and y_top.spread is not None) else None,
                        "ask_depth_usdc": str(y_top.ask_depth_usdc.quantize(Decimal("0.01"))) if y_top else "0",
                        "net_ev_per_usdc": str(net_ev.quantize(Decimal("0.0001"))) if net_ev is not None else None,
                        "closed": m.closed,
                    }
                )

            local_time_str = ""
            if st is not None:
                local_time_str = (
                    self.clock.now_utc().astimezone(ZoneInfo(st.tz_name)).strftime("%Y-%m-%d %H:%M")
                )

            out.append(
                {
                    "event_id": ev.event_id,
                    "slug": ev.slug,
                    "title": ev.title,
                    "category": ev.category,
                    "city": st.city if st else ev.city_hint,
                    "name_cn": st.name_cn if st else "",
                    "target_date": ev.target_date.isoformat(),
                    "local_time": local_time_str,
                    "tradability": ev.verification.tradability,
                    "is_tradable": ev.is_tradable,
                    "observe_only_reason": ev.observe_only_reason,
                    "icao": ev.verification.extracted_icao or (st.icao if st else ""),
                    "source_type": ev.verification.resolved_source_type,
                    "resolution_source": ev.resolution_source,
                    "partition_valid": ev.partition.is_valid,
                    "partition_reason": ev.partition.reason,
                    "truth": (
                        {
                            "obs_count": truth.obs_count,
                            "latest_temp_int": truth.latest_reading.settlement_temp_int if truth.latest_reading else None,
                            "latest_temp_c": str(truth.latest_reading.temp_c) if truth.latest_reading else None,
                            "precision_grade": truth.latest_reading.precision_grade if truth.latest_reading else None,
                            "max_lower_bound": truth.max_lower_bound,
                            "max_upper_bound": truth.max_upper_bound,
                            "min_lower_bound": truth.min_lower_bound,
                            "min_upper_bound": truth.min_upper_bound,
                            "is_fresh": truth.is_fresh,
                            "report_age_seconds": int(truth.report_age_seconds) if truth.report_age_seconds is not None else None,
                            "raw_metar": truth.latest_reading.raw_metar if truth.latest_reading else "",
                        }
                        if truth
                        else None
                    ),
                    "markets": buckets_view,
                }
            )
        return out

    def get_stations_view(self, city: str | None = None) -> list[dict[str, Any]]:
        now_ts = self.clock.now_ts()
        settings = self.runtime_store.settings
        stations = list_all_stations()
        if city:
            stations = [s for s in stations if s.city.lower() == city.lower()]

        out: list[dict[str, Any]] = []
        for st in stations:
            tz = ZoneInfo(st.tz_name)
            local_dt = self.clock.now_utc().astimezone(tz)
            readings = self._get_station_readings(st)
            truth = build_station_daily_truth(st, readings, target_date=local_dt.date(), now_ts=now_ts)
            fc = self.open_meteo.get_cached(st.city)
            entry = self._get_station_cache_entry(st)
            ovr = settings.city_overrides.get(st.city)
            policy = station_tradable_policy(st)

            # Dummy target bound for station-level peak readiness display
            sample_bound = None
            for ev in self._events:
                if ev.verification.station and ev.verification.station.city == st.city and ev.markets:
                    sample_bound = ev.markets[len(ev.markets) // 2].bound
                    break

            peak_preview: dict[str, Any] | None = None
            if sample_bound is not None and policy != "OBSERVE_ONLY":
                pk = evaluate_peak_pass(
                    station=st,
                    truth=truth,
                    forecast=fc,
                    now_ts=now_ts,
                    category="highest",
                    target_bound=sample_bound,
                    hard_min_peak_minute_override=ovr.hard_min_peak_minute if ovr else None,
                )
                peak_preview = {
                    "passed": pk.passed,
                    "reasons": list(pk.reasons),
                    "bias_c": str(pk.bias_c),
                    "severe_storm_blocked": pk.severe_storm_blocked,
                }

            day_fc = [
                {
                    "ts": p.ts,
                    "local_hour": self.clock.now_utc().fromtimestamp(p.ts, tz=tz).strftime("%H:%M"),
                    "temp_c": str(p.temp_c),
                    "precip_prob": str(p.precip_prob),
                    "weather_code": p.weather_code,
                    "shortwave_radiation": str(p.shortwave_radiation),
                }
                for p in fc
                if self.clock.now_utc().fromtimestamp(p.ts, tz=tz).date() == local_dt.date()
            ]
            ai = self.ai_sentinel.get_assessment(st.city)

            out.append(
                {
                    "city": st.city,
                    "name_cn": st.name_cn,
                    "station_name": st.station_name,
                    "icao": st.icao,
                    "source_type": st.source_type,
                    "tradable_policy": policy,
                    "resolution_url": st.resolution_url,
                    "tz_name": st.tz_name,
                    "local_time": local_dt.strftime("%Y-%m-%d %H:%M"),
                    "lat": st.lat,
                    "lon": st.lon,
                    "elevation_m": st.elevation_m,
                    "unit": st.unit,
                    "schedule_type": st.schedule_type,
                    "hard_min_peak_minute": ovr.hard_min_peak_minute if (ovr and ovr.hard_min_peak_minute is not None) else st.hard_min_peak_minute,
                    "enabled": ovr.enabled if ovr else True,
                    "daily_cap_usdc": str(ovr.daily_cap_usdc) if (ovr and ovr.daily_cap_usdc is not None) else str(settings.default_city_daily_cap_usdc),
                    "next_poll_in_seconds": max(0, int(entry.expires_ts - now_ts)) if entry else 0,
                    "last_error": entry.last_error if entry else "",
                    "truth": {
                        "obs_count": truth.obs_count,
                        "latest_temp_int": truth.latest_reading.settlement_temp_int if truth.latest_reading else None,
                        "latest_temp_c": str(truth.latest_reading.temp_c) if truth.latest_reading else None,
                        "precision_grade": truth.latest_reading.precision_grade if truth.latest_reading else None,
                        "max_lower_bound": truth.max_lower_bound,
                        "max_upper_bound": truth.max_upper_bound,
                        "min_lower_bound": truth.min_lower_bound,
                        "min_upper_bound": truth.min_upper_bound,
                        "is_fresh": truth.is_fresh,
                        "report_age_seconds": int(truth.report_age_seconds) if truth.report_age_seconds is not None else None,
                        "raw_metar": truth.latest_reading.raw_metar if truth.latest_reading else "",
                    },
                    "peak_preview": peak_preview,
                    "ai_sentinel": {
                        "verdict": ai.verdict,
                        "reason": ai.reason,
                    } if ai else None,
                    "hourly_forecast": day_fc,
                }
            )
        return out
