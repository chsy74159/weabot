"""Single-coordinator orchestration engine bridging adapters, strategies, RiskGate, Reflow, and OMS."""

from __future__ import annotations

import asyncio
import logging
from dataclasses import replace
from datetime import datetime, timezone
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
from ..config import EnvSettings, RuntimeConfigStore, RuntimeSettings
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
from ..domain.orders import OrderIntent, quantize_price_to_tick, quantize_shares
from ..domain.stations import (
    SettlementRuleVerifier,
    StationSpec,
    list_all_stations,
    register_dynamic_station,
    station_tradable_policy,
)
from ..domain.units import ObservationReading, TempUnit
from ..domain.weather_risk import (
    CityWeatherSummary,
    build_city_weather_summary,
    check_peak_condition,
    check_trough_condition,
    evaluate_weather_risk_gate,
    pick_elimination_tier,
)
from ..logging_utils import get_log_ring_buffer
from ..persistence.ledger import AsyncLedger, LedgerCorruptionError
from ..persistence.strategy_store import StrategyStore
from ..strategies.duty_timer import DebounceSustainTimer, RollingDutyCycleTimer
from ..strategies.fast_reaction import FastReactionEngine
from ..strategies.low_temp_eliminator import evaluate_low_temp_eliminator
from ..strategies.models import StrategyConfig
from ..strategies.position_guardian import evaluate_position_guardian
from ..strategies.tail_harvester import (
    CandidateEvaluation,
    compute_maker_limit_price,
    evaluate_tail_harvester,
)
from .oms import ExecutionOutcome, LiveClobGateway, OrderManagementSystem
from .reflow import ReflowEngine
from .risk_gate import PreTradeRiskGate

logger = logging.getLogger("TradingCoordinator")
_ZERO = Decimal("0")


class TradingCoordinator:
    """Owns lifecycle, background ingestion loops, strategy evaluation, WS fast reaction, reflow, and UI snapshots."""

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
        self.ai_sentinel = AiAnomalySentinel(self.http_factory, env, runtime_store=runtime_store)
        self.clob_ws = PolymarketWsAdapter(
            self.book_hub,
            self.clock,
            http_factory=self.http_factory,
            on_book_tick=self._on_ws_book_tick,
            on_reconnect=self._on_ws_reconnect,
        )

        self.debounce_timer = DebounceSustainTimer(grace_seconds=8.0)
        self.duty_timer = RollingDutyCycleTimer()
        self.fast_engine = FastReactionEngine(book_hub=self.book_hub)
        self.fast_engine.set_intent_callback(self._execute_fast_intent)
        self.reflow_engine = ReflowEngine(book_hub=self.book_hub)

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
        self._summaries_by_event: dict[str, CityWeatherSummary] = {}
        self._candidates: list[CandidateEvaluation] = []
        self._fee_map: dict[str, FeeSchedule] = {}
        self._live_wallet_cash_usdc: Decimal | None = None
        self._last_rpc_wallet_cash_usdc: Decimal | None = None
        self._recent_filled_buy_debits: list[tuple[float, Decimal]] = []
        self._live_pol_balance: Decimal = _ZERO
        self._live_remote_position_value_usdc: Decimal | None = None
        self._needs_snapshot_sync: bool = False
        self._priority_tokens: list[str] = []
        self._tasks: list[asyncio.Task[None]] = []
        self._started = False
        self._ws_listeners: set[asyncio.Queue[dict[str, Any]]] = set()
        self._risk_log_last_ts: dict[tuple[str, str, str], float] = {}
        self._cycle_lock = asyncio.Lock()
        self._reflow_lock = asyncio.Lock()

    def _log_throttled_warning(
        self,
        key: tuple[str, str, str],
        now_ts: float,
        message: str,
        *,
        city: str = "",
        interval_sec: float = 60.0,
    ) -> None:
        last = self._risk_log_last_ts.get(key)
        if last is not None and (now_ts - last) < interval_sec:
            return
        self._risk_log_last_ts[key] = now_ts
        if len(self._risk_log_last_ts) > 256:
            cutoff = now_ts - max(interval_sec * 2, 120.0)
            self._risk_log_last_ts = {
                k: ts for k, ts in self._risk_log_last_ts.items() if ts >= cutoff
            }
        get_log_ring_buffer().add_event("WARNING", message, city=city)

    def _active_timer(self, settings: RuntimeSettings) -> DebounceSustainTimer | RollingDutyCycleTimer:
        return self.duty_timer if settings.sustain_timer_mode == "duty_cycle" else self.debounce_timer

    def _on_ws_reconnect(self) -> None:
        self.fast_engine.reset_on_ws_reconnect()
        self._needs_snapshot_sync = True
        if self._priority_tokens:
            try:
                loop = asyncio.get_running_loop()
                loop.create_task(self._hydrate_missing_orderbooks(self._priority_tokens))
            except RuntimeError:
                pass

    def _on_ws_book_tick(self, token_id: str) -> None:
        """Real-time millisecond callback from PolymarketWsAdapter."""
        now_ts = self.clock.now_ts()
        intents = self.fast_engine.on_ws_book_tick(token_id, now_ts)
        if not intents:
            return
        try:
            loop = asyncio.get_running_loop()
            for intent in intents:
                loop.create_task(self._execute_fast_intent(intent))
        except RuntimeError:
            pass

    async def _submit_intent_and_sync_cash(
        self,
        *,
        intent: OrderIntent,
        risk: Any,
        allow_multi_same_side: bool,
        allow_existing_position_topup: bool = False,
        fee_schedule: FeeSchedule | None = None,
    ) -> ExecutionOutcome:
        """Submit order via OMS and immediately deduct FILLED BUY spend from in-memory cash guard."""
        outcome = await self.oms.submit_intent(
            intent=intent,
            risk=risk,
            allow_multi_same_side=allow_multi_same_side,
            allow_existing_position_topup=allow_existing_position_topup,
            fee_schedule=fee_schedule,
            wallet_cash_usdc=self._live_wallet_cash_usdc,
        )
        if (
            intent.side == "BUY"
            and outcome.state == "FILLED"
            and self._live_wallet_cash_usdc is not None
        ):
            spent = risk.adjusted_intent.amount_usdc if risk.adjusted_intent is not None else intent.amount_usdc
            if outcome.order_id:
                ord_row = await self.ledger.get_order(outcome.order_id)
                if ord_row is not None:
                    actual_gross = Decimal(str(ord_row["shares_filled"])) * Decimal(
                        str(ord_row["avg_fill_price"])
                    )
                    actual_fee = Decimal(str(ord_row["fee_usdc"]))
                    if actual_gross + actual_fee > _ZERO:
                        spent = actual_gross + actual_fee
            if spent > _ZERO:
                self._live_wallet_cash_usdc = max(_ZERO, self._live_wallet_cash_usdc - spent)
                self._recent_filled_buy_debits.append((self.clock.now_ts(), spent))
        return outcome

    async def _execute_fast_intent(self, intent: OrderIntent) -> None:
        accepted = False
        try:
            settings = self.runtime_store.settings
            ev = self._events_by_id.get(intent.event_id)
            truth = self._truths_by_event.get(intent.event_id)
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
                get_log_ring_buffer().add_event(
                    "WARNING",
                    f"[迅捷下单] 风控拦截 {intent.city} {intent.bucket_label}: {risk.reason}",
                    city=intent.city,
                )
                return
            outcome = await self._submit_intent_and_sync_cash(
                intent=intent,
                risk=risk,
                allow_multi_same_side=settings.allow_multi_strategy_same_side,
                fee_schedule=self._fee_map.get(intent.market_id),
            )
            accepted = outcome.accepted
            lvl = "INFO" if outcome.accepted else "WARNING"
            get_log_ring_buffer().add_event(
                lvl,
                f"[迅捷下单] {intent.side} {intent.outcome} {intent.city} {intent.bucket_label}: {outcome.message}",
                city=intent.city,
            )
        finally:
            self.fast_engine.complete_trigger(
                intent,
                accepted=accepted,
                now_ts=self.clock.now_ts(),
            )

    async def startup(self) -> None:
        if self._started:
            return
        await self.strategy_store.init()
        try:
            await self.ledger.init()
            closed_dust = await self.ledger.close_dust_positions(now_ts=self.clock.now_ts())
            if closed_dust > 0:
                logger.info(f"[Startup] 自动归档 {closed_dust} 笔不可卖出粉尘残仓 (<0.01 shares)")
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
        mode_note = "纯实盘就绪" if self.signer.is_ready else "只读观摩模式 (未配置私钥)"
        get_log_ring_buffer().add_event("INFO", f"Weabot 2.0 引擎已启动 — {mode_note}")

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
                "未在 .env 中配置 POLYMARKET_PRIVATE_KEY（当前为只读观摩模式，无法启动实盘交易）",
            )
        if self.emergency_halted:
            if not clear_emergency_halt:
                return False, f"紧急熔断已激活: {self.emergency_reason}"
            self.emergency_halted = False
            self.emergency_reason = ""
            get_log_ring_buffer().add_event(
                "WARNING", "操作员已解除紧急熔断并恢复交易", logger_name="Audit"
            )
        self.bot_running = True
        get_log_ring_buffer().add_event("INFO", "实盘自动交易策略已启动")
        return True, "策略已启动"

    def stop_bot(self) -> None:
        self.bot_running = False
        get_log_ring_buffer().add_event("INFO", "实盘自动交易策略已暂停")

    async def trigger_emergency_halt(self, reason: str = "操作员手动触发紧急熔断") -> int:
        self.bot_running = False
        self.emergency_halted = True
        self.emergency_reason = reason
        cancelled = await self.oms.cancel_all_orders(fee_map=self._fee_map)
        remote_note = (
            f"已撤销 {cancelled} 笔活跃挂单"
            if self.oms.last_cancel_all_remote_ok
            else "远端 CLOB 一键撤单失败，已保留本地挂单状态交由对账循环逐笔核验"
        )
        get_log_ring_buffer().add_event(
            "ERROR",
            f"[紧急熔断] {reason}；{remote_note}",
            logger_name="Audit",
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

    def _build_event_weather_summary(
        self, ev: WeatherEventSpec, settings: RuntimeSettings, now_ts: float
    ) -> CityWeatherSummary | None:
        st = ev.verification.station
        if st is None:
            return None
        fc = self.open_meteo.get_cached(st.city)
        updated_ts, is_stale, is_fallback = self.open_meteo.get_cache_meta(st.city, now_ts)
        sunset_h = self.open_meteo.get_sunset_hour(st.city, ev.target_date)
        tr_min, tr_max = self.open_meteo.get_tracked_extremes(st.city, ev.target_date)
        return build_city_weather_summary(
            station=st,
            forecast=fc,
            target_date=ev.target_date,
            now_ts=now_ts,
            peak_tolerance_deg=settings.peak_tolerance_deg,
            trough_tolerance_deg=settings.trough_tolerance_deg,
            prob_threshold=(
                settings.weather_risk_prob_threshold
                if ev.category == "highest"
                else settings.low_weather_risk_prob_threshold
            ),
            sunset_hour=sunset_h,
            updated_ts=updated_ts,
            is_stale=is_stale,
            is_fallback=is_fallback,
            tracked_observed_max_c=tr_max,
            tracked_observed_min_c=tr_min,
        )

    def _compute_priority_ws_tokens(
        self,
        *,
        open_positions: list[OpenPositionView],
        open_orders: list[dict[str, Any]],
        strategies: list[StrategyConfig],
        settings: RuntimeSettings,
        now_ts: float,
    ) -> list[str]:
        """Compute tiered on-demand WS tokens (Positions/Orders -> FastReaction -> Today pre-qualified).

        Skips future-date events and cold buckets so single CLOB WS stays compact (typically 30-150 tokens).
        """
        ordered: list[str] = []
        seen: set[str] = set()

        def _add(tok: str | None) -> None:
            if tok and tok not in seen:
                seen.add(tok)
                ordered.append(tok)

        # Tier 1: Open positions & active open orders (highest priority for Guardian/Reflow/Maker protection)
        for pos in open_positions:
            _add(pos.token_id)
            _add(pos.counter_token_id)
        for o in open_orders:
            tok = str(o.get("token_id") or "")
            _add(tok)
            _add(self.book_hub.counter_token(tok))

        # Tier 2: FastReactionEngine monitored ladder targets
        for tok in sorted(self.fast_engine.active_subscribed_tokens()):
            _add(tok)

        # Tier 3: Active today/yesterday events with Gamma pre-qualified or currently timing buckets
        enabled_strats = [s for s in strategies if s.enabled]
        tail_strats = [
            s for s in enabled_strats if s.strategy_type in ("tail_market_taker", "tail_limit_maker")
        ]
        elim_strats = [s for s in enabled_strats if s.strategy_type == "low_temp_no"]

        timing_markets = {
            c.market_id
            for c in self._candidates
            if c.timer.status in ("TIMING", "TRIGGERED", "COOLDOWN")
        }

        for ev in self._events:
            if not ev.is_tradable or ev.verification.station is None:
                continue
            st = ev.verification.station
            city_ovr = settings.city_overrides.get(st.city)
            if city_ovr is not None and not city_ovr.enabled:
                continue
            local_today = datetime.fromtimestamp(now_ts, tz=ZoneInfo(st.tz_name)).date()
            # Never burn WS slots on future-date markets (tomorrow+ uses Gamma display prices)
            if ev.target_date > local_today:
                continue

            cat_tail = [
                s for s in tail_strats if s.market_category in ("both", ev.category)
            ]
            cat_elim = [
                s for s in elim_strats if s.market_category in ("both", ev.category)
            ]
            elim_market = pick_elimination_tier(ev.markets, ev.category) if cat_elim else None

            tail_floor = (
                min(min(s.min_price - Decimal("0.12"), Decimal("0.72")) for s in cat_tail)
                if cat_tail
                else Decimal("0.72")
            )
            elim_ceil = (
                max(max(s.max_price + Decimal("0.05"), Decimal("0.15")) for s in cat_elim)
                if cat_elim
                else Decimal("0.15")
            )

            for m in ev.markets:
                if m.closed or m.resolved or not m.accepting_orders:
                    continue
                top = self.book_hub.top_of_book(m.yes_token_id)
                yes_ref = (
                    top.best_ask
                    if (top is not None and top.best_ask is not None)
                    else m.gamma_yes_price
                )
                yes_bid = (
                    top.best_bid
                    if (top is not None and top.best_bid is not None)
                    else m.gamma_yes_price
                )

                qualifies = False
                if m.market_id in timing_markets:
                    qualifies = True
                elif cat_tail and (yes_ref >= tail_floor or yes_bid >= Decimal("0.70")):
                    qualifies = True
                elif elim_market is not None and m.market_id == elim_market.market_id:
                    if Decimal("0") < yes_ref <= elim_ceil:
                        qualifies = True

                if qualifies:
                    _add(m.yes_token_id)
                    _add(m.no_token_id)

        return ordered

    async def sync_catalog_once(self) -> None:
        raw_events = await self.gamma.fetch_events()
        events: list[WeatherEventSpec] = []
        now_ts = self.clock.now_ts()
        for ev in raw_events:
            if ev.verification.station is None and ev.verification.extracted_icao:
                ev = await self._resolve_dynamic_station(ev)
            # Filter expired yesterday events after local noon (original Weatherbot date rule)
            if ev.verification.station is not None:
                tz = ZoneInfo(ev.verification.station.tz_name)
                local_dt = datetime.fromtimestamp(now_ts, tz=tz)
                day_diff = (local_dt.date() - ev.target_date).days
                if day_diff > 1 or (day_diff == 1 and local_dt.hour >= 12):
                    continue
            events.append(ev)

        self._events = events
        self._events_by_id = {e.event_id: e for e in events}
        fee_map: dict[str, FeeSchedule] = {}
        for ev in events:
            for m in ev.markets:
                fee_map[m.market_id] = m.fee_schedule
                self.book_hub.register_pair(m.yes_token_id, m.no_token_id)
                ex_ver = 3 if m.protocol_version == "v2" else 2
                self.signer.register_token_exchange_version(m.yes_token_id, ex_ver)
                self.signer.register_token_exchange_version(m.no_token_id, ex_ver)
        self._fee_map = fee_map

        # Compute tiered on-demand WS subscriptions (avoid monolithic 3000+ token flood)
        settings = self.runtime_store.settings
        strategies = await self.strategy_store.list_all()
        open_positions = await self.ledger.list_open_positions()
        open_orders = await self.ledger.list_orders(
            states=("SIGNED_PENDING", "LIVE_OPEN", "LIVE_DELAYED", "RECONCILING", "PARTIALLY_FILLED"),
            limit=100,
        )
        priority_tokens = self._compute_priority_ws_tokens(
            open_positions=open_positions,
            open_orders=open_orders,
            strategies=strategies,
            settings=settings,
            now_ts=now_ts,
        )
        self._priority_tokens = priority_tokens
        await self.clob_ws.set_subscriptions(priority_tokens)
        await self._hydrate_missing_orderbooks(priority_tokens)
        await self._settle_resolved_positions()

    async def _hydrate_missing_orderbooks(self, token_ids: list[str] | set[str]) -> None:
        force_all = self._needs_snapshot_sync
        self._needs_snapshot_sync = False
        now_ts = self.clock.now_ts()
        targets = [
            tok
            for tok in token_ids
            if force_all or not self.book_hub.get_or_create(tok).has_snapshot
        ]
        sem = asyncio.Semaphore(10)

        async def _pull(tok: str) -> None:
            async with sem:
                snap = await self.clob.get_orderbook(tok)
                if snap is not None:
                    self.book_hub.get_or_create(tok).apply_snapshot(snap[0], snap[1], now_ts)

        if targets:
            await asyncio.gather(*(_pull(t) for t in targets), return_exceptions=True)

    async def _force_refresh_single_book(self, token_id: str) -> None:
        now_ts = self.clock.now_ts()
        snap = await self.clob.get_orderbook(token_id)
        if snap is not None:
            self.book_hub.get_or_create(token_id).apply_snapshot(snap[0], snap[1], now_ts)

    async def sync_weather_once(self, force: bool = False) -> None:
        now_ts = self.clock.now_ts()
        settings = self.runtime_store.settings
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

        # On-demand AI storm evaluation ONLY for high-temp cities with storm/unstable alerts (600s cached)
        ai_cfg = self.ai_sentinel.effective_config()
        if ai_cfg["enabled"]:
            for ev in self._events:
                if ev.category != "highest" or ev.verification.station is None:
                    continue
                summary = self._build_event_weather_summary(ev, settings, now_ts)
                if summary is not None and (summary.is_severe_storm or summary.has_unstable_weather):
                    await self.ai_sentinel.evaluate_severe_storm(
                        station=ev.verification.station,
                        summary=summary,
                        now_ts=now_ts,
                    )

    async def _manage_open_limit_orders(
        self,
        *,
        strategies_by_id: dict[str, StrategyConfig],
        settings: RuntimeSettings,
        now_ts: float,
    ) -> None:
        """Original Weatherbot active limit_maker management: bid2 invalidation cancel & expiry reprice."""
        active_orders = await self.ledger.list_orders(
            states=("LIVE_OPEN", "PARTIALLY_FILLED"), limit=100
        )
        timer = self._active_timer(settings)

        for ord_row in active_orders:
            if ord_row.get("order_kind") not in ("LIMIT_GTC", "LIMIT_GTD"):
                continue

            order_id = ord_row["order_id"]
            fs = self._fee_map.get(ord_row["market_id"], FeeSchedule())
            strat = strategies_by_id.get(ord_row["strategy_id"])
            deadline = float(ord_row.get("local_deadline_ts") or 0.0)

            # Fallback local GTD deadline cancellation for deleted strategies, non-maker strategies, or limit SELLs
            if ord_row.get("side") != "BUY" or strat is None or strat.strategy_type != "tail_limit_maker":
                if deadline > 0 and now_ts >= deadline:
                    await self.oms.cancel_order(
                        order_id=order_id,
                        reason="本地 GTD 挂单超时兜底撤单",
                        fee_schedule=fs,
                    )
                continue

            token_id = ord_row["token_id"]
            ev = self._events_by_id.get(ord_row["event_id"])
            market = (
                next((m for m in ev.markets if m.market_id == ord_row["market_id"]), None)
                if ev is not None
                else None
            )
            top = self.book_hub.top_of_book(token_id)
            timer_key = f"{strat.id}:{token_id}"

            # 1. Cancel on Bid2 invalidation (protects against collapsing support beneath our resting bid)
            if (
                strat.cancel_on_invalidation
                and strat.min_bid2_price_enabled
                and top is not None
                and top.best_bid2 is not None
                and top.best_bid2 < strat.min_bid2_price
            ):
                ok = await self.oms.cancel_order(
                    order_id=order_id,
                    reason=f"买二支撑跌破 ({top.best_bid2:.3f} < {strat.min_bid2_price}) 自动撤单",
                    fee_schedule=fs,
                )
                timer.set_cooldown(timer_key, now_ts=now_ts, seconds=60.0)
                if ok:
                    get_log_ring_buffer().add_event(
                        "WARNING",
                        f"[限价保护] {ord_row['city']} {ord_row['bucket_label']} 买二跌破 {strat.min_bid2_price} 已撤单并冷却 60s",
                        city=ord_row["city"],
                    )
                continue

            # 2. Local GTD timeout -> apply reprice_policy
            if deadline > 0 and now_ts >= deadline:
                policy = strat.reprice_policy
                if policy == "keep_until_expiry":
                    continue

                if policy == "cancel_and_reprice" and strat.enabled and ev is not None and market is not None and top is not None:
                    spread_ok = (
                        top.spread is not None
                        and strat.min_spread <= top.spread <= strat.max_spread
                    )
                    new_px, _ = compute_maker_limit_price(strat, market, top)
                    if spread_ok and new_px is not None:
                        cancelled = await self.oms.cancel_order(
                            order_id=order_id,
                            reason="限价超时自动撤单重挂",
                            fee_schedule=fs,
                        )
                        if not cancelled:
                            timer.set_cooldown(timer_key, now_ts=now_ts, seconds=60.0)
                            continue
                        # Re-read fresh order snapshot from DB after cancel (captures last-second partial/full fills!)
                        # Note: partially-filled-then-cancelled orders finalize with state='FILLED' and shares_filled < shares_requested,
                        # so we check remaining unfilled shares rather than state == 'FILLED'.
                        fresh = await self.ledger.get_order(order_id)
                        if fresh is None:
                            continue
                        req_sh = Decimal(str(fresh["shares_requested"]))
                        fil_sh = Decimal(str(fresh.get("shares_filled") or "0"))
                        rem_sh = max(_ZERO, req_sh - fil_sh)
                        if rem_sh <= _ZERO:
                            continue
                        rem_usdc = (rem_sh * new_px).quantize(Decimal("0.01"))
                        new_shares = quantize_shares(rem_usdc, new_px)
                        if rem_usdc >= Decimal("1") and new_shares >= market.min_order_size:
                            reprice_intent = OrderIntent(
                                idempotency_key=f"{strat.id}:{token_id}:REPRICE:{int(now_ts)}",
                                strategy_id=strat.id,
                                strategy_type=strat.strategy_type,
                                city=fresh["city"],
                                station_local_date=fresh["station_local_date"],
                                event_id=ev.event_id,
                                condition_id=market.condition_id,
                                market_id=market.market_id,
                                market_question=market.question,
                                bucket_label=market.bound.label,
                                token_id=token_id,
                                counter_token_id=market.no_token_id,
                                outcome="YES",
                                side="BUY",
                                order_kind="LIMIT_GTD" if strat.limit_timeout_seconds > 0 else "LIMIT_GTC",
                                limit_price=new_px,
                                amount_usdc=rem_usdc,
                                shares=new_shares,
                                tick_size=market.tick_size,
                                min_order_size=market.min_order_size,
                                neg_risk=ev.neg_risk,
                                post_only=strat.strict_maker,
                                local_timeout_seconds=strat.limit_timeout_seconds,
                                reason=f"[自动重挂] {strat.name} 新挂单价={new_px:.3f}",
                                created_ts=now_ts,
                                metadata={"reprice_parent_order_id": order_id},
                            )
                            risk = self.risk_gate.evaluate(
                                intent=reprice_intent,
                                event=ev,
                                truth=self._truths_by_event.get(ev.event_id),
                                settings=settings,
                                bot_running=self.bot_running,
                                emergency_halted=self.emergency_halted,
                                is_manual=False,
                            )
                            if risk.approved:
                                out = await self._submit_intent_and_sync_cash(
                                    intent=reprice_intent,
                                    risk=risk,
                                    allow_multi_same_side=settings.allow_multi_strategy_same_side,
                                    allow_existing_position_topup=(fil_sh > _ZERO),
                                    fee_schedule=fs,
                                )
                                get_log_ring_buffer().add_event(
                                    "INFO",
                                    f"[限价重挂] {fresh['city']} {fresh['bucket_label']} @{new_px:.3f}: {out.message}",
                                    city=fresh["city"],
                                )
                            else:
                                timer.set_cooldown(timer_key, now_ts=now_ts, seconds=30.0)
                        else:
                            timer.set_cooldown(timer_key, now_ts=now_ts, seconds=30.0)
                        continue

                # Default: cancel_and_cooldown
                cancelled = await self.oms.cancel_order(
                    order_id=order_id, reason="限价挂单超时撤单冷却", fee_schedule=fs
                )
                timer.set_cooldown(timer_key, now_ts=now_ts, seconds=30.0 if cancelled else 60.0)

    async def refresh_account_balances(self) -> dict[str, bool]:
        """Refresh on-chain collateral (pUSD/USDC/POL) and Polymarket Data API v2 position value."""
        if not self.signer.is_ready:
            self._live_wallet_cash_usdc = None
            self._last_rpc_wallet_cash_usdc = None
            self._recent_filled_buy_debits.clear()
            self._live_pol_balance = _ZERO
            self._live_remote_position_value_usdc = None
            return {"balance_ok": False, "position_value_ok": False}

        bal_res, pos_res = await asyncio.gather(
            self.clob.get_onchain_balances(),
            self.clob.get_remote_position_value(),
            return_exceptions=True,
        )
        balance_ok = False
        if isinstance(bal_res, dict) and bal_res.get("query_success"):
            now_ts = self.clock.now_ts()
            rpc_cash = bal_res["usdc_total"]
            # Drop debits older than 12s (already settled or superseded by chain truth)
            self._recent_filled_buy_debits = [
                (ts, amt) for ts, amt in self._recent_filled_buy_debits if (now_ts - ts) <= 12.0
            ]
            # If RPC cash dropped since previous query, reconcile confirmed debits FIFO
            if (
                self._last_rpc_wallet_cash_usdc is not None
                and rpc_cash < self._last_rpc_wallet_cash_usdc
                and self._recent_filled_buy_debits
            ):
                confirmed_drop = self._last_rpc_wallet_cash_usdc - rpc_cash
                remaining_debits: list[tuple[float, Decimal]] = []
                for ts, amt in self._recent_filled_buy_debits:
                    if confirmed_drop >= amt:
                        confirmed_drop -= amt
                    elif confirmed_drop > _ZERO:
                        remaining_debits.append((ts, amt - confirmed_drop))
                        confirmed_drop = _ZERO
                    else:
                        remaining_debits.append((ts, amt))
                self._recent_filled_buy_debits = remaining_debits

            self._last_rpc_wallet_cash_usdc = rpc_cash
            pending_debits = sum((amt for _, amt in self._recent_filled_buy_debits), _ZERO)
            self._live_wallet_cash_usdc = max(_ZERO, rpc_cash - pending_debits)
            self._live_pol_balance = bal_res["pol"]
            balance_ok = True
        else:
            self._live_wallet_cash_usdc = None
            self._last_rpc_wallet_cash_usdc = None
            self._recent_filled_buy_debits.clear()

        position_value_ok = False
        if isinstance(pos_res, dict) and pos_res.get("query_success"):
            self._live_remote_position_value_usdc = pos_res["position_value_usdc"]
            position_value_ok = True

        return {"balance_ok": balance_ok, "position_value_ok": position_value_ok}

    async def run_strategy_cycle(self) -> list[ExecutionOutcome]:
        async with self._cycle_lock:
            return await self._run_strategy_cycle_locked()

    async def _run_strategy_cycle_locked(self) -> list[ExecutionOutcome]:
        now_ts = self.clock.now_ts()
        settings = self.runtime_store.settings
        strategies = await self.strategy_store.list_all()
        strategies_by_id = {s.id: s for s in strategies}
        timer = self._active_timer(settings)

        await self.refresh_account_balances()

        fee_map: dict[str, FeeSchedule] = {}
        truths_by_event: dict[str, StationDailyTruth] = {}
        summaries_by_event: dict[str, CityWeatherSummary] = {}
        for ev in self._events:
            for m in ev.markets:
                fee_map[m.market_id] = m.fee_schedule
            if ev.verification.station is not None:
                st = ev.verification.station
                readings = self._get_station_readings(st)
                truths_by_event[ev.event_id] = build_station_daily_truth(
                    st, readings, target_date=ev.target_date, now_ts=now_ts
                )
                summary = self._build_event_weather_summary(ev, settings, now_ts)
                if summary is not None:
                    summaries_by_event[ev.event_id] = summary
        self._fee_map = fee_map
        self._truths_by_event = truths_by_event
        self._summaries_by_event = summaries_by_event

        # Sync Fast Reaction ladder state & dynamically update tiered WS subscriptions
        self.fast_engine.sync_context(
            events=self._events,
            summaries_by_event=summaries_by_event,
            strategies=strategies,
            settings=settings,
            now_ts=now_ts,
        )

        open_positions = await self.ledger.list_open_positions()
        active_orders_for_ws = await self.ledger.list_orders(
            states=("SIGNED_PENDING", "LIVE_OPEN", "LIVE_DELAYED", "RECONCILING", "PARTIALLY_FILLED"),
            limit=100,
        )
        priority_tokens = self._compute_priority_ws_tokens(
            open_positions=open_positions,
            open_orders=active_orders_for_ws,
            strategies=strategies,
            settings=settings,
            now_ts=now_ts,
        )
        self._priority_tokens = priority_tokens
        await self.clob_ws.set_subscriptions(priority_tokens)
        await self._hydrate_missing_orderbooks(priority_tokens)

        # Manage open limit_maker orders (bid2 invalidation & expiry reprice)
        await self._manage_open_limit_orders(
            strategies_by_id=strategies_by_id,
            settings=settings,
            now_ts=now_ts,
        )

        candidates: list[CandidateEvaluation] = []
        intents: list[tuple[OrderIntent, WeatherEventSpec, StationDailyTruth | None, str | None]] = []

        # 1. Optional Position Guardian Stop-Loss (default OFF; reflow is handled by ReflowEngine below)
        if settings.guardian_enabled:
            guardian_settings = settings.model_copy(update={"reflow_enabled": False})
            guardian_intents = evaluate_position_guardian(
                positions=open_positions,
                events_by_id=self._events_by_id,
                truths_by_event=truths_by_event,
                book_hub=self.book_hub,
                settings=guardian_settings,
                now_ts=now_ts,
            )
            for gi in guardian_intents:
                ev = self._events_by_id.get(gi.event_id)
                if ev is not None:
                    intents.append((gi, ev, truths_by_event.get(ev.event_id), None))

        # 2. Main Polling Strategies (tail_market_taker, tail_limit_maker, low_temp_no)
        for ev in self._events:
            if not ev.is_tradable or ev.verification.station is None:
                continue
            st = ev.verification.station
            truth = truths_by_event[ev.event_id]
            summary = summaries_by_event.get(ev.event_id)
            fc = self.open_meteo.get_cached(st.city)
            city_ovr = settings.city_overrides.get(st.city)
            peak_ovr = city_ovr.hard_min_peak_minute if city_ovr else None
            trough_ovr = city_ovr.hard_min_trough_minute if city_ovr else None
            ai_assess = self.ai_sentinel.get_assessment(st.city)
            ai_dec = ai_assess.decision if ai_assess is not None else None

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
                        timer=timer,
                        now_ts=now_ts,
                        settings=settings,
                        weather_summary=summary,
                        ai_decision=ai_dec,
                        hard_min_peak_minute_override=peak_ovr,
                        hard_min_trough_minute_override=trough_ovr,
                    )
                    candidates.extend(evals)
                    for c in evals:
                        if c.intent is not None:
                            intents.append((c.intent, ev, truth, c.timer.key))
                elif strat.strategy_type == "low_temp_no":
                    evals = evaluate_low_temp_eliminator(
                        strategy=strat,
                        event=ev,
                        truth=truth,
                        forecast=fc,
                        book_hub=self.book_hub,
                        timer=timer,
                        now_ts=now_ts,
                        settings=settings,
                        weather_summary=summary,
                        ai_decision=ai_dec,
                        hard_min_peak_minute_override=peak_ovr,
                        hard_min_trough_minute_override=trough_ovr,
                    )
                    candidates.extend(evals)
                    for c in evals:
                        if c.intent is not None:
                            intents.append((c.intent, ev, truth, c.timer.key))

        self._candidates = candidates
        timer.prune_stale(now_ts)

        outcomes: list[ExecutionOutcome] = []
        for intent, ev, truth, timer_key in intents:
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
                reason_display = (
                    f"{risk.reason}（请点击右上角「启动策略」）"
                    if risk.reason == "策略机器人处于暂停状态"
                    else risk.reason
                )
                self._log_throttled_warning(
                    ("risk", intent.token_id, risk.reason),
                    now_ts,
                    f"[风控拦截] {intent.side} {intent.outcome} {intent.city} {intent.bucket_label}: {reason_display}",
                    city=intent.city,
                )
                continue
            outcome = await self._submit_intent_and_sync_cash(
                intent=intent,
                risk=risk,
                allow_multi_same_side=settings.allow_multi_strategy_same_side,
                fee_schedule=fee_map.get(intent.market_id),
            )
            outcomes.append(outcome)
            if outcome.accepted:
                get_log_ring_buffer().add_event(
                    "INFO",
                    f"[实盘下单] {intent.side} {intent.outcome} {intent.city} {intent.bucket_label}: {outcome.message}",
                    city=intent.city,
                )
            elif outcome.state == "REJECTED_RISK":
                self._log_throttled_warning(
                    ("oms", intent.token_id, outcome.message),
                    now_ts,
                    f"[下单拦截] {intent.side} {intent.outcome} {intent.city} {intent.bucket_label}: {outcome.message}",
                    city=intent.city,
                )
            else:
                get_log_ring_buffer().add_event(
                    "WARNING",
                    f"[下单失败] {intent.side} {intent.outcome} {intent.city} {intent.bucket_label}: {outcome.message}",
                    city=intent.city,
                )
                if timer_key is not None:
                    timer.set_cooldown(timer_key, now_ts=now_ts, seconds=60.0)

        # 3. Capital Reflow (original Weatherbot interval/low-balance/cooldown state machine)
        if settings.reflow_enabled and not self.emergency_halted:
            reflow_outcomes, _ = await self.run_reflow(force=False)
            outcomes.extend(reflow_outcomes)

        return outcomes

    async def run_reflow(self, *, force: bool = False) -> tuple[list[ExecutionOutcome], str]:
        async with self._reflow_lock:
            return await self._run_reflow_locked(force=force)

    async def _run_reflow_locked(self, *, force: bool = False) -> tuple[list[ExecutionOutcome], str]:
        now_ts = self.clock.now_ts()
        settings = self.runtime_store.settings
        if self.emergency_halted:
            return [], "紧急熔断已激活，无法执行资金回流"
        positions = await self.ledger.list_open_positions()
        intents, summary = await self.reflow_engine.check_and_build_intents(
            positions=positions,
            events_by_id=self._events_by_id,
            settings=settings,
            wallet_cash_usdc=self._live_wallet_cash_usdc,
            now_ts=now_ts,
            force=force,
            force_refresh_book=self._force_refresh_single_book,
        )
        pos_by_id = {p.position_id: p for p in positions}
        outcomes: list[ExecutionOutcome] = []
        for intent in intents:
            ev = self._events_by_id.get(intent.event_id)
            risk = self.risk_gate.evaluate(
                intent=intent,
                event=ev,
                truth=self._truths_by_event.get(intent.event_id),
                settings=settings,
                bot_running=self.bot_running,
                emergency_halted=self.emergency_halted,
                is_manual=force,
            )
            if not risk.approved:
                continue
            out = await self._submit_intent_and_sync_cash(
                intent=intent,
                risk=risk,
                allow_multi_same_side=False,
                fee_schedule=self._fee_map.get(intent.market_id),
            )
            outcomes.append(out)
            if out.accepted:
                pos = pos_by_id.get(intent.position_id or "")
                if out.state == "FILLED" and pos is not None:
                    self.reflow_engine.record_filled_reflow(
                        proceeds_usdc=intent.amount_usdc,
                        cost_basis_usdc=pos.cost_basis_usdc,
                        now_ts=now_ts,
                    )
                get_log_ring_buffer().add_event(
                    "INFO",
                    f"[资金回流] 平仓 {intent.city} {intent.bucket_label}: {out.message}",
                    city=intent.city,
                )
        if force:
            get_log_ring_buffer().add_event("INFO", f"[资金回流] {summary}")
        return outcomes, summary

    async def manual_buy_bucket(
        self,
        *,
        event_id: str,
        market_id: str,
        outcome: str = "YES",
        amount_usdc: Decimal = Decimal("5"),
    ) -> ExecutionOutcome:
        """One-click manual live buy from Markets table (aligned with original 买入5U button)."""
        if not self.signer.is_ready:
            return ExecutionOutcome(False, None, "REJECTED_RISK", "未配置实盘私钥，只读模式不可下单")
        ev = self._events_by_id.get(event_id)
        if ev is None:
            return ExecutionOutcome(False, None, "REJECTED_RISK", "未找到对应盘口事件")
        market = next((m for m in ev.markets if m.market_id == market_id), None)
        if market is None or market.closed or market.resolved:
            return ExecutionOutcome(False, None, "REJECTED_RISK", "该温度档位已收盘或不可交易")

        out_side = "NO" if outcome.upper() == "NO" else "YES"
        token_id = market.no_token_id if out_side == "NO" else market.yes_token_id
        counter_id = market.yes_token_id if out_side == "NO" else market.no_token_id

        top = self.book_hub.top_of_book(token_id)
        if top is None or top.best_ask is None:
            await self._force_refresh_single_book(token_id)
            top = self.book_hub.top_of_book(token_id)
        if top is None or top.best_ask is None:
            return ExecutionOutcome(False, None, "REJECTED_RISK", "当前缺少卖一报价流动性")

        settings = self.runtime_store.settings
        now_ts = self.clock.now_ts()
        fill_p = quantize_price_to_tick(top.best_ask, market.tick_size)
        cap_p = min(
            quantize_price_to_tick(fill_p + settings.max_slippage, market.tick_size),
            Decimal("0.999"),
        )
        shares = quantize_shares(amount_usdc, fill_p)
        city = ev.verification.station.city if ev.verification.station else ev.city_hint

        intent = OrderIntent(
            idempotency_key=f"manual_buy:{token_id}:{int(now_ts * 10)}",
            strategy_id="manual_buy",
            strategy_type="manual_buy",
            city=city,
            station_local_date=ev.target_date.isoformat(),
            event_id=ev.event_id,
            condition_id=market.condition_id,
            market_id=market.market_id,
            market_question=market.question,
            bucket_label=market.bound.label,
            token_id=token_id,
            counter_token_id=counter_id,
            outcome=out_side,
            side="BUY",
            order_kind="MARKET_IOC",
            limit_price=cap_p,
            amount_usdc=amount_usdc.quantize(Decimal("0.01")),
            shares=shares,
            tick_size=market.tick_size,
            min_order_size=market.min_order_size,
            neg_risk=ev.neg_risk,
            post_only=False,
            reason=f"[手动下单] 买入 {amount_usdc}U {out_side} @{fill_p:.3f}",
            created_ts=now_ts,
        )
        risk = self.risk_gate.evaluate(
            intent=intent,
            event=ev,
            truth=self._truths_by_event.get(ev.event_id),
            settings=settings,
            bot_running=self.bot_running,
            emergency_halted=self.emergency_halted,
            is_manual=True,
        )
        if self.signer.is_ready and self._live_wallet_cash_usdc is None:
            await self.refresh_account_balances()

        outcome_res = await self._submit_intent_and_sync_cash(
            intent=intent,
            risk=risk,
            allow_multi_same_side=True,
            fee_schedule=market.fee_schedule,
        )
        get_log_ring_buffer().add_event(
            "INFO" if outcome_res.accepted else "WARNING",
            f"[手动买入] {city} {market.bound.label} {out_side} {amount_usdc}U: {outcome_res.message}",
            city=city,
        )
        return outcome_res

    async def manual_close_position(self, position_id: str) -> ExecutionOutcome:
        positions = await self.ledger.list_open_positions()
        pos: OpenPositionView | None = next(
            (p for p in positions if p.position_id == position_id), None
        )
        if pos is None:
            return ExecutionOutcome(False, None, "REJECTED_RISK", "未找到该持仓或已平仓")

        top = self.book_hub.top_of_book(pos.token_id)
        if top is None or top.best_bid is None:
            await self._force_refresh_single_book(pos.token_id)
            top = self.book_hub.top_of_book(pos.token_id)
        if top is None or top.best_bid is None:
            return ExecutionOutcome(False, None, "REJECTED_RISK", "当前买盘无流动性，无法平仓")

        now_ts = self.clock.now_ts()
        min_px = quantize_price_to_tick(
            max(pos.tick_size, top.best_bid * Decimal("0.90")), pos.tick_size
        )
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
            reason="操作员手动 IOC 市价平仓",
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
        return await self._submit_intent_and_sync_cash(
            intent=intent,
            risk=risk,
            allow_multi_same_side=False,
            fee_schedule=self._fee_map.get(pos.market_id),
        )

    async def _settle_resolved_positions(self) -> None:
        now_ts = self.clock.now_ts()
        positions = await self.ledger.list_open_positions()
        checked_closed: dict[str, WeatherEventSpec | None] = {}
        for pos in positions:
            ev = self._events_by_id.get(pos.event_id)
            if ev is None:
                if pos.event_id not in checked_closed:
                    checked_closed[pos.event_id] = await self.gamma.fetch_event_by_id(pos.event_id)
                ev = checked_closed[pos.event_id]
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

    async def export_logs_text(self) -> str:
        logs = get_log_ring_buffer().recent(300)
        orders = await self.ledger.list_orders(limit=150)
        lines = [
            f"# Weabot 2.0 日志与交易导出 ({datetime.now(timezone.utc).isoformat()})",
            "",
            "=== 系统实时日志 ===",
        ]
        for entry in logs:
            ts_str = datetime.fromtimestamp(float(entry["ts"]), tz=timezone.utc).strftime(
                "%Y-%m-%d %H:%M:%S"
            )
            lines.append(
                f"[{ts_str}] [{entry['level']}] [{entry.get('logger', 'Weabot')}] {entry['message']}"
            )
        lines.extend(["", "=== 最近订单记录 ==="])
        for o in orders:
            lines.append(
                f"{o['order_id']} | {o['city']} {o['bucket_label']} | {o['side']} {o['outcome']} "
                f"| {o['order_kind']} | {o['amount_usdc']}U @{o['limit_price']} | state={o['state']}"
            )
        return "\n".join(lines) + "\n"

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
                if not self._cycle_lock.locked():
                    await self.run_strategy_cycle()
            except asyncio.CancelledError:
                raise
            except Exception as e:
                logger.warning(f"[StrategyLoop] Error: {e}")
            await asyncio.sleep(self.runtime_store.settings.scan_interval_seconds)

    async def _reconcile_loop(self) -> None:
        while True:
            try:
                await self.oms.reconcile_open_orders(
                    fee_map=self._fee_map,
                    skip_local_deadline_cancel=True,
                )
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
        now_ts = self.clock.now_ts()
        settings = self.runtime_store.settings
        acct = await self.ledger.get_account_summary()
        positions = await self.ledger.list_positions(limit=100)
        open_orders = await self.ledger.list_orders(
            states=("SIGNED_PENDING", "LIVE_OPEN", "LIVE_DELAYED", "RECONCILING", "PARTIALLY_FILLED"),
            limit=100,
        )
        all_orders = await self.ledger.list_orders(limit=150)
        fills = await self.ledger.list_fills(limit=100)
        strategies = await self.strategy_store.list_all()

        # Enrich open positions with live mark-to-market bid
        enriched_pos: list[dict[str, Any]] = []
        unrealized_total = _ZERO
        position_value = _ZERO
        for p in positions:
            item = dict(p)
            if p["status"] == "OPEN":
                top = self.book_hub.top_of_book(p["token_id"])
                mark = (
                    top.best_bid
                    if (top and top.best_bid is not None)
                    else Decimal(str(p["avg_entry_price"]))
                )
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

        # Today's trade summary
        today_utc = datetime.fromtimestamp(now_ts, tz=timezone.utc).strftime("%Y-%m-%d")
        today_spend = _ZERO
        today_trades = 0
        for o in all_orders:
            o_day = datetime.fromtimestamp(float(o["created_ts"]), tz=timezone.utc).strftime("%Y-%m-%d")
            if o_day == today_utc and o["side"] == "BUY" and o["state"] in ("FILLED", "PARTIALLY_FILLED"):
                today_trades += 1
                today_spend += Decimal(str(o["amount_usdc"]))

        open_orders_amount = sum(
            (Decimal(str(o["reserved_usdc"])) for o in open_orders), _ZERO
        )

        # Weather pass rate stats across active events
        weather_pass_count = 0
        weather_restricted_count = 0
        total_options = 0
        for ev in self._events:
            total_options += len(ev.markets)
            sm = self._summaries_by_event.get(ev.event_id)
            if sm is not None:
                st = ev.verification.station
                ovr = settings.city_overrides.get(st.city) if st else None
                ai_dec = (
                    self.ai_sentinel.get_assessment(st.city).decision
                    if (st and self.ai_sentinel.get_assessment(st.city))
                    else None
                )
                wg = evaluate_weather_risk_gate(
                    summary=sm,
                    category=ev.category,
                    settings=settings,
                    peak_hour_override=ovr.peak_hour if ovr else None,
                    trough_hour_override=ovr.trough_hour if ovr else None,
                    ai_decision=ai_dec,
                )
                if wg.can_trade:
                    weather_pass_count += 1
                else:
                    weather_restricted_count += 1

        effective_position_value = (
            self._live_remote_position_value_usdc
            if self._live_remote_position_value_usdc is not None
            else position_value
        )
        cash = (
            self._live_wallet_cash_usdc
            if self._live_wallet_cash_usdc is not None
            else Decimal(str(acct["cash_usdc"]))
        )
        reserved = Decimal(str(acct["reserved_usdc"]))
        available = max(_ZERO, cash - reserved)
        equity = cash + effective_position_value

        tradable_count = sum(1 for e in self._events if e.is_tradable)
        observe_count = len(self._events) - tradable_count

        return {
            "ts": now_ts,
            "signer_ready": self.signer.is_ready,
            "wallet_address": self.signer.maker_address,
            "bot_running": self.bot_running,
            "emergency_halted": self.emergency_halted,
            "emergency_reason": self.emergency_reason,
            "clob_ws_status": self.clob_ws.status,
            "clob_ws_subscribed_tokens": self.clob_ws.subscribed_count,
            "clob_ws_messages": self.clob_ws.message_count,
            "account": {
                "cash_usdc": str(cash.quantize(Decimal("0.01"))),
                "reserved_usdc": str(reserved.quantize(Decimal("0.01"))),
                "available_usdc": str(available.quantize(Decimal("0.01"))),
                "position_value_usdc": str(effective_position_value.quantize(Decimal("0.01"))),
                "equity_usdc": str(equity.quantize(Decimal("0.01"))),
                "realized_pnl_usdc": str(
                    Decimal(str(acct["realized_pnl_usdc"])).quantize(Decimal("0.01"))
                ),
                "unrealized_pnl_usdc": str(unrealized_total.quantize(Decimal("0.01"))),
                "pol_balance": str(self._live_pol_balance.quantize(Decimal("0.0001"))),
                "live_balance_available": self._live_wallet_cash_usdc is not None,
            },
            "summary": {
                "total_events": len(self._events),
                "total_options": total_options,
                "tradable_events": tradable_count,
                "observe_only_events": observe_count,
                "enabled_strategies": sum(1 for s in strategies if s.enabled),
                "today_spend_usdc": str(today_spend.quantize(Decimal("0.01"))),
                "today_trades": today_trades,
                "open_orders_count": len(open_orders),
                "open_orders_amount_usdc": str(open_orders_amount.quantize(Decimal("0.01"))),
                "weather_pass_events": weather_pass_count,
                "weather_restricted_events": weather_restricted_count,
            },
            "reflow": self.reflow_engine.get_status(settings, now_ts),
            "fast_reaction": self.fast_engine.get_status_snapshot(self.clob_ws.status),
            "markets": self.get_markets_view(),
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
                    "net_ev_per_usdc": (
                        str(c.net_ev_per_usdc.quantize(Decimal("0.0001")))
                        if c.net_ev_per_usdc is not None
                        else None
                    ),
                    "peak_passed": c.peak_passed,
                    "peak_reasons": list(c.peak_reasons),
                    "conditions": c.conditions,
                    "timer": {
                        "key": c.timer.key,
                        "status": c.timer.status,
                        "elapsed_seconds": c.timer.elapsed_seconds,
                        "target_seconds": c.timer.target_seconds,
                        "duty_cycle": c.timer.duty_cycle,
                        "last_passed": c.timer.last_passed,
                        "started_at": c.timer.started_at,
                        "remaining_seconds": c.timer.remaining_seconds,
                        "cooldown_until": c.timer.cooldown_until,
                    },
                }
                for c in self._candidates[:60]
            ],
            "positions": enriched_pos,
            "open_orders": open_orders,
            "recent_orders": all_orders[:80],
            "recent_fills": fills,
            "logs": get_log_ring_buffer().recent(120),
        }

    def get_markets_view(self) -> list[dict[str, Any]]:
        now_ts = self.clock.now_ts()
        settings = self.runtime_store.settings

        # Index active candidates by market_id for per-row countdown & condition icons
        cand_by_market: dict[str, CandidateEvaluation] = {}
        for c in self._candidates:
            prev = cand_by_market.get(c.market_id)
            if prev is None or (
                c.timer.status in ("TRIGGERED", "TIMING")
                and prev.timer.status not in ("TRIGGERED", "TIMING")
            ):
                cand_by_market[c.market_id] = c

        out: list[dict[str, Any]] = []
        for ev in self._events:
            st = ev.verification.station
            truth = self._truths_by_event.get(ev.event_id)
            if truth is None and st is not None:
                readings = self._get_station_readings(st)
                truth = build_station_daily_truth(
                    st, readings, target_date=ev.target_date, now_ts=now_ts
                )
            summary = self._summaries_by_event.get(ev.event_id) or self._build_event_weather_summary(
                ev, settings, now_ts
            )

            city_name = st.city if st else ev.city_hint
            city_ovr = settings.city_overrides.get(city_name)
            city_enabled = city_ovr.enabled if city_ovr else True
            ai_assess = self.ai_sentinel.get_assessment(city_name)

            peak_ok = False
            peak_msg = ""
            weather_gate_dict: dict[str, Any] | None = None
            if st is not None and summary is not None:
                local_dt = datetime.fromtimestamp(now_ts, tz=ZoneInfo(st.tz_name))
                p_hr = (
                    city_ovr.peak_hour
                    if (city_ovr and city_ovr.peak_hour is not None)
                    else settings.peak_default_hour
                )
                t_hr = (
                    city_ovr.trough_hour
                    if (city_ovr and city_ovr.trough_hour is not None)
                    else settings.trough_default_hour
                )
                if ev.category == "highest":
                    peak_ok, peak_msg = check_peak_condition(
                        summary=summary,
                        local_date=local_dt.date(),
                        mode=settings.peak_check_mode,
                        peak_hour=p_hr,
                    )
                else:
                    peak_ok, peak_msg = check_trough_condition(
                        summary=summary,
                        local_date=local_dt.date(),
                        mode=settings.trough_check_mode,
                        trough_hour=t_hr,
                    )
                wg = evaluate_weather_risk_gate(
                    summary=summary,
                    category=ev.category,
                    settings=settings,
                    peak_hour_override=p_hr,
                    trough_hour_override=t_hr,
                    ai_decision=ai_assess.decision if ai_assess else None,
                )
                weather_gate_dict = {
                    "can_trade": wg.can_trade,
                    "should_limit": wg.should_limit,
                    "max_amount_usdc": str(wg.max_amount_usdc) if wg.max_amount_usdc else None,
                    "scenario": wg.scenario,
                    "reason": wg.reason,
                    "ai_exempted": wg.ai_exempted,
                    "ai_confirmed_meltdown": wg.ai_confirmed_meltdown,
                }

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
                    if _ZERO < y_ask < Decimal("1")
                    else None
                )
                cand = cand_by_market.get(m.market_id)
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
                        "no_best_bid": (
                            str(n_top.best_bid) if (n_top and n_top.best_bid is not None) else None
                        ),
                        "no_best_ask": (
                            str(n_top.best_ask) if (n_top and n_top.best_ask is not None) else None
                        ),
                        "spread": str(y_top.spread) if (y_top and y_top.spread is not None) else None,
                        "ask_depth_usdc": (
                            str(y_top.ask_depth_usdc.quantize(Decimal("0.01"))) if y_top else "0"
                        ),
                        "bid_depth_usdc": (
                            str(y_top.bid_depth_usdc.quantize(Decimal("0.01"))) if y_top else "0"
                        ),
                        "net_ev_per_usdc": (
                            str(net_ev.quantize(Decimal("0.0001"))) if net_ev is not None else None
                        ),
                        "closed": m.closed,
                        "conditions": cand.conditions if cand else None,
                        "timer": (
                            {
                                "status": cand.timer.status,
                                "elapsed_seconds": cand.timer.elapsed_seconds,
                                "target_seconds": cand.timer.target_seconds,
                                "started_at": cand.timer.started_at,
                                "remaining_seconds": cand.timer.remaining_seconds,
                                "cooldown_until": cand.timer.cooldown_until,
                            }
                            if cand
                            else None
                        ),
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
                    "city": city_name,
                    "name_cn": st.name_cn if st else "",
                    "city_enabled": city_enabled,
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
                    "peak_passed": peak_ok,
                    "peak_reason": peak_msg,
                    "weather_summary": (
                        {
                            "current_temp_c": (
                                str(summary.current_temp_c) if summary.current_temp_c is not None else None
                            ),
                            "today_max_c": (
                                str(summary.today_max_c) if summary.today_max_c is not None else None
                            ),
                            "today_min_c": (
                                str(summary.today_min_c) if summary.today_min_c is not None else None
                            ),
                            "max_temp_hour": summary.max_temp_hour,
                            "min_temp_hour": summary.min_temp_hour,
                            "today_max_precip_prob": str(summary.today_max_precip_prob),
                            "today_total_precip_mm": str(summary.today_total_precip_mm),
                            "weather_risk_level": summary.weather_risk_level,
                            "is_severe_storm": summary.is_severe_storm,
                        }
                        if summary
                        else None
                    ),
                    "weather_gate": weather_gate_dict,
                    "ai_sentinel": (
                        {
                            "verdict": ai_assess.verdict,
                            "decision": ai_assess.decision,
                            "reason": ai_assess.reason,
                        }
                        if ai_assess
                        else None
                    ),
                    "truth": (
                        {
                            "obs_count": truth.obs_count,
                            "latest_temp_int": (
                                truth.latest_reading.settlement_temp_int
                                if truth.latest_reading
                                else None
                            ),
                            "latest_temp_c": (
                                str(truth.latest_reading.temp_c) if truth.latest_reading else None
                            ),
                            "precision_grade": (
                                truth.latest_reading.precision_grade if truth.latest_reading else None
                            ),
                            "max_lower_bound": truth.max_lower_bound,
                            "max_upper_bound": truth.max_upper_bound,
                            "min_lower_bound": truth.min_lower_bound,
                            "min_upper_bound": truth.min_upper_bound,
                            "is_fresh": truth.is_fresh,
                            "report_age_seconds": (
                                int(truth.report_age_seconds)
                                if truth.report_age_seconds is not None
                                else None
                            ),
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

        active_cities = {
            ev.verification.station.city
            for ev in self._events
            if ev.verification.station is not None
        }

        out: list[dict[str, Any]] = []
        for st in stations:
            tz = ZoneInfo(st.tz_name)
            local_dt = self.clock.now_utc().astimezone(tz)
            readings = self._get_station_readings(st)
            truth = build_station_daily_truth(st, readings, target_date=local_dt.date(), now_ts=now_ts)
            fc = self.open_meteo.get_cached(st.city)
            updated_ts, is_stale, is_fallback = self.open_meteo.get_cache_meta(st.city, now_ts)
            sunset_h = self.open_meteo.get_sunset_hour(st.city, local_dt.date())
            tr_min, tr_max = self.open_meteo.get_tracked_extremes(st.city, local_dt.date())
            summary = build_city_weather_summary(
                station=st,
                forecast=fc,
                target_date=local_dt.date(),
                now_ts=now_ts,
                peak_tolerance_deg=settings.peak_tolerance_deg,
                trough_tolerance_deg=settings.trough_tolerance_deg,
                prob_threshold=settings.weather_risk_prob_threshold,
                sunset_hour=sunset_h,
                updated_ts=updated_ts,
                is_stale=is_stale,
                is_fallback=is_fallback,
                tracked_observed_max_c=tr_max,
                tracked_observed_min_c=tr_min,
            )
            entry = self._get_station_cache_entry(st)
            ovr = settings.city_overrides.get(st.city)
            policy = station_tradable_policy(st)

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
                    "precip_mm": str(p.precip_mm),
                    "weather_code": p.weather_code,
                    "shortwave_radiation": str(p.shortwave_radiation),
                }
                for p in fc
                if self.clock.now_utc().fromtimestamp(p.ts, tz=tz).date() == local_dt.date()
            ]
            ai = self.ai_sentinel.get_assessment(st.city)
            p_hr = ovr.peak_hour if (ovr and ovr.peak_hour is not None) else settings.peak_default_hour
            t_hr = ovr.trough_hour if (ovr and ovr.trough_hour is not None) else settings.trough_default_hour
            peak_ok, peak_msg = check_peak_condition(
                summary=summary,
                local_date=local_dt.date(),
                mode=settings.peak_check_mode,
                peak_hour=p_hr,
            )

            # Bias vs model current temp
            bias_c: Decimal | None = None
            bias_level = "LOW"
            if truth.latest_reading is not None and summary.current_temp_c is not None:
                bias_c = (truth.latest_reading.temp_c - summary.current_temp_c).quantize(
                    Decimal("0.1")
                )
                abs_b = abs(bias_c)
                bias_level = "HIGH" if abs_b > Decimal("1.5") else ("MEDIUM" if abs_b > Decimal("0.5") else "LOW")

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
                    "is_active_market": st.city in active_cities,
                    "hard_min_peak_minute": (
                        ovr.hard_min_peak_minute
                        if (ovr and ovr.hard_min_peak_minute is not None)
                        else st.hard_min_peak_minute
                    ),
                    "peak_hour": p_hr,
                    "trough_hour": t_hr,
                    "enabled": ovr.enabled if ovr else True,
                    "daily_cap_usdc": (
                        str(ovr.daily_cap_usdc)
                        if (ovr and ovr.daily_cap_usdc is not None)
                        else str(settings.default_city_daily_cap_usdc)
                    ),
                    "next_poll_in_seconds": max(0, int(entry.expires_ts - now_ts)) if entry else 0,
                    "last_error": entry.last_error if entry else "",
                    "weather_summary": {
                        "current_temp_c": (
                            str(summary.current_temp_c) if summary.current_temp_c is not None else None
                        ),
                        "today_max_c": (
                            str(summary.today_max_c) if summary.today_max_c is not None else None
                        ),
                        "today_min_c": (
                            str(summary.today_min_c) if summary.today_min_c is not None else None
                        ),
                        "max_temp_hour": summary.max_temp_hour,
                        "min_temp_hour": summary.min_temp_hour,
                        "sunset_hour": summary.sunset_hour,
                        "today_max_precip_prob": str(summary.today_max_precip_prob),
                        "today_total_precip_mm": str(summary.today_total_precip_mm),
                        "weather_risk_level": summary.weather_risk_level,
                        "peak_passed": peak_ok,
                        "peak_reason": peak_msg,
                        "bias_c": str(bias_c) if bias_c is not None else None,
                        "bias_level": bias_level,
                    },
                    "truth": {
                        "obs_count": truth.obs_count,
                        "latest_temp_int": (
                            truth.latest_reading.settlement_temp_int if truth.latest_reading else None
                        ),
                        "latest_temp_c": (
                            str(truth.latest_reading.temp_c) if truth.latest_reading else None
                        ),
                        "precision_grade": (
                            truth.latest_reading.precision_grade if truth.latest_reading else None
                        ),
                        "max_lower_bound": truth.max_lower_bound,
                        "max_upper_bound": truth.max_upper_bound,
                        "min_lower_bound": truth.min_lower_bound,
                        "min_upper_bound": truth.min_upper_bound,
                        "is_fresh": truth.is_fresh,
                        "report_age_seconds": (
                            int(truth.report_age_seconds)
                            if truth.report_age_seconds is not None
                            else None
                        ),
                        "raw_metar": truth.latest_reading.raw_metar if truth.latest_reading else "",
                    },
                    "peak_preview": peak_preview,
                    "ai_sentinel": (
                        {
                            "verdict": ai.verdict,
                            "decision": ai.decision,
                            "confidence": ai.confidence,
                            "risk_type": ai.risk_type,
                            "reason": ai.reason,
                        }
                        if ai
                        else None
                    ),
                    "hourly_forecast": day_fc,
                }
            )
        return out
