"""Single-coordinator orchestration engine bridging adapters, strategies, RiskGate, Reflow, and OMS."""

from __future__ import annotations

import asyncio
import inspect
import logging
from dataclasses import replace
from datetime import datetime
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
    VerificationResult,
    list_all_stations,
    register_dynamic_station,
)
from ..domain.units import ObservationReading, TempUnit
from ..domain.weather_risk import (
    LOWER_OR_HIGHER_BUCKET_BREAKOUT_BID,
    CityWeatherSummary,
    build_city_weather_summary,
    evaluate_high_temp_yes_breach,
    evaluate_low_temp_yes_breach,
    evaluate_weather_risk_gate,
    pick_elimination_tier,
    resolve_station_peak_hour,
)
from ..logging_utils import get_log_ring_buffer
from ..persistence.ledger import AsyncLedger, LedgerCorruptionError
from ..persistence.strategy_store import StrategyStore
from ..strategies.duty_timer import DebounceSustainTimer, RollingDutyCycleTimer
from ..strategies.fast_reaction import FastReactionEngine
from ..strategies.high_temp_reversal import (
    evaluate_high_temp_reversal,
    evaluate_reversal_exits,
)
from ..strategies.low_temp_eliminator import evaluate_low_temp_eliminator
from ..strategies.models import StrategyConfig
from ..strategies.position_guardian import (
    GUARDIAN_MAX_BOOK_AGE_SECONDS,
    check_guardian_thermal_slope_breach,
    evaluate_position_guardian,
)
from ..strategies.tail_harvester import (
    CandidateEvaluation,
    check_bid_solidity,
    compute_maker_limit_price,
    evaluate_tail_harvester,
)
from .dashboard_view import DashboardViewBuilder
from .oms import ExecutionOutcome, LiveClobGateway, OrderManagementSystem
from .reflow import ReflowEngine
from .risk_gate import PreTradeRiskGate, evaluate_nex_maintenance_window

logger = logging.getLogger("TradingCoordinator")
_ZERO = Decimal("0")
_GUARDIAN_BOOK_REFRESH_LEAD_SECONDS = 10.0
_BOOK_PROACTIVE_REFRESH_AGE_SECONDS = 95.0
_STALE_REFRESH_RETRY_COOLDOWN_SECONDS = 25.0
_EXIT_REENTRY_COOLDOWN_SECONDS = 1800.0
_ALLOWANCE_CHECK_INTERVAL_SECONDS = 300.0
_ALLOWANCE_UNHEALTHY_RETRY_SECONDS = 60.0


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
            on_book_resync=self._on_ws_book_resync,
        )

        self.debounce_timer = DebounceSustainTimer(grace_seconds=8.0)
        self.duty_timer = RollingDutyCycleTimer()
        self.fast_engine = FastReactionEngine(book_hub=self.book_hub)
        self.reflow_engine = ReflowEngine(book_hub=self.book_hub)

        self.risk_gate = PreTradeRiskGate()
        self.gateway = LiveClobGateway(signer=self.signer, clob=self.clob)
        self.oms = OrderManagementSystem(
            clock=self.clock,
            ledger=ledger,
            gateway=self.gateway,
            on_buy_fill=self._record_filled_buy_debit,
            should_abort_submit=self._should_abort_submit,
            wallet_cash_reader=lambda: self._live_wallet_cash_usdc,
            wallet_pusd_reader=self._read_wallet_pusd_for_v2,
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
        self._live_wallet_pusd_usdc: Decimal | None = None
        self._last_rpc_wallet_pusd_usdc: Decimal | None = None
        self._recent_filled_pusd_buy_debits: list[tuple[float, Decimal]] = []
        self._pusd_balance_tracked: bool = False
        self._maint_cancel_retry_after: dict[str, float] = {}
        self._live_wallet_usdce_usdc: Decimal | None = None
        self._live_pol_balance: Decimal = _ZERO
        self._live_remote_position_value_usdc: Decimal | None = None
        self._allowance_health: dict[str, Any] | None = None
        self._last_allowance_check_ts: float = 0.0
        self._last_allowance_query_ok: bool = True
        self._allowance_initial_logged: bool = False
        self._needs_snapshot_sync: bool = False
        self._snapshot_sync_gen: int = 0
        self._priority_tokens: list[str] = []
        self._stale_refresh_last_attempt_ts: dict[str, float] = {}
        self._tasks: list[asyncio.Task[None]] = []
        self._bg_tasks: set[asyncio.Task[Any]] = set()
        self._started = False
        self._ws_listeners: set[asyncio.Queue[dict[str, Any]]] = set()
        self._risk_log_last_ts: dict[tuple[str, str, str], float] = {}
        self._cycle_lock = asyncio.Lock()
        self._reflow_lock = asyncio.Lock()
        self._balance_lock = asyncio.Lock()
        self._allowance_lock = asyncio.Lock()
        self._view_builder = DashboardViewBuilder(self)

    def _get_ai_assessment(
        self,
        city: str,
        *,
        target_date: Any = None,
        now_ts: float | None = None,
    ) -> Any:
        fn = self.ai_sentinel.get_assessment
        params = inspect.signature(fn).parameters
        if "target_date" in params or "now_ts" in params:
            kwargs: dict[str, Any] = {}
            if "target_date" in params:
                kwargs["target_date"] = target_date
            if "now_ts" in params:
                kwargs["now_ts"] = now_ts
            return fn(city, **kwargs)
        return fn(city)

    def _clear_ai_assessment(self, city: str, *, target_date: Any = None) -> None:
        clear_fn = getattr(self.ai_sentinel, "clear_assessment", None)
        if not callable(clear_fn):
            return
        params = inspect.signature(clear_fn).parameters
        if "target_date" in params:
            clear_fn(city, target_date=target_date)
        else:
            clear_fn(city)

    def _record_filled_buy_debit(
        self, spent: Decimal, ts: float | None = None, protocol_version: str = ""
    ) -> None:
        if spent <= _ZERO:
            return
        debit_ts = self.clock.now_ts() if ts is None else ts
        if self._live_wallet_cash_usdc is not None:
            self._live_wallet_cash_usdc = max(_ZERO, self._live_wallet_cash_usdc - spent)
        self._recent_filled_buy_debits.append((debit_ts, spent))
        if str(protocol_version or "").strip().lower() != "v1":
            if self._live_wallet_pusd_usdc is not None:
                self._live_wallet_pusd_usdc = max(_ZERO, self._live_wallet_pusd_usdc - spent)
            self._recent_filled_pusd_buy_debits.append((debit_ts, spent))

    def _read_wallet_pusd_for_v2(self) -> Decimal | None:
        if self._live_wallet_pusd_usdc is not None:
            return self._live_wallet_pusd_usdc
        if self._pusd_balance_tracked:
            return None
        return self._live_wallet_cash_usdc

    def _register_persisted_protocol_versions(
        self,
        open_positions: list[OpenPositionView],
        open_orders: list[dict[str, Any]],
    ) -> None:
        """Seed OrderSigner with persisted V1/V2 protocol versions from SQLite across restarts."""
        for pos in open_positions:
            pv = str(pos.protocol_version or "").strip().lower()
            if pv in ("v1", "v2"):
                ex_ver = 3 if pv == "v2" else 2
                self.signer.register_token_exchange_version(pos.token_id, ex_ver)
                if pos.counter_token_id:
                    self.signer.register_token_exchange_version(pos.counter_token_id, ex_ver)
        for o in open_orders:
            pv = str(o.get("protocol_version") or "").strip().lower()
            if pv in ("v1", "v2"):
                ex_ver = 3 if pv == "v2" else 2
                tok = str(o.get("token_id") or "")
                ctok = str(o.get("counter_token_id") or "")
                if tok:
                    self.signer.register_token_exchange_version(tok, ex_ver)
                if ctok:
                    self.signer.register_token_exchange_version(ctok, ex_ver)

    def _attach_protocol_metadata(
        self,
        intent: OrderIntent,
        *,
        event: WeatherEventSpec | None = None,
        position: OpenPositionView | None = None,
    ) -> OrderIntent:
        """Attach explicit protocol_version/exchange_version metadata so signing & ledger never guess."""
        meta = dict(intent.metadata or {})
        pv = str(meta.get("protocol_version") or "").strip().lower()
        if pv not in ("v1", "v2"):
            ex_m = str(meta.get("exchange_version") or "").strip()
            if ex_m == "3":
                pv = "v2"
            elif ex_m == "2":
                pv = "v1"
        if pv not in ("v1", "v2"):
            ev = event if event is not None else self._events_by_id.get(intent.event_id)
            if ev is not None:
                mkt = next((m for m in ev.markets if m.market_id == intent.market_id), None)
                cand_pv = str(
                    (mkt.protocol_version if mkt is not None else ev.protocol_version) or ""
                ).strip().lower()
                if cand_pv in ("v1", "v2"):
                    pv = cand_pv
        if pv not in ("v1", "v2") and position is not None:
            pos_pv = str(position.protocol_version or "").strip().lower()
            if pos_pv in ("v1", "v2"):
                pv = pos_pv
        if pv not in ("v1", "v2"):
            cached_ex = self.signer._token_exchange_version.get(str(intent.token_id))
            if cached_ex == 3:
                pv = "v2"
            elif cached_ex == 2:
                pv = "v1"
        if pv not in ("v1", "v2"):
            return intent

        ex_ver = 3 if pv == "v2" else 2
        self.signer.register_token_exchange_version(intent.token_id, ex_ver)
        if intent.counter_token_id:
            self.signer.register_token_exchange_version(intent.counter_token_id, ex_ver)
        if meta.get("protocol_version") == pv and meta.get("exchange_version") == str(ex_ver):
            return intent
        meta["protocol_version"] = pv
        meta["exchange_version"] = str(ex_ver)
        return replace(intent, metadata=meta)

    def _log_throttled_warning(
        self,
        key: tuple[str, str, str],
        now_ts: float,
        message: str,
        *,
        city: str = "",
        interval_sec: float = 60.0,
        also_log: bool = False,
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
        if also_log:
            logger.warning(message)
        get_log_ring_buffer().add_event("WARNING", message, city=city)

    def _active_timer(self, settings: RuntimeSettings) -> DebounceSustainTimer | RollingDutyCycleTimer:
        return self.duty_timer if settings.sustain_timer_mode == "duty_cycle" else self.debounce_timer

    def _apply_exit_cooldown(
        self,
        token_id: str,
        *,
        now_ts: float,
        seconds: float = _EXIT_REENTRY_COOLDOWN_SECONDS,
    ) -> None:
        """Apply cross-strategy re-entry cooldown after stop-loss, auto-exit, reflow, or manual close."""
        if not token_id:
            return
        self.debounce_timer.set_token_cooldown(token_id, now_ts=now_ts, seconds=seconds)
        self.duty_timer.set_token_cooldown(token_id, now_ts=now_ts, seconds=seconds)
        apply_fast_cd = getattr(self.fast_engine, "apply_token_cooldown", None)
        if callable(apply_fast_cd):
            apply_fast_cd(token_id, now_ts=now_ts, seconds=seconds)

    def _should_abort_submit(self, intent: OrderIntent) -> bool:
        if not self.emergency_halted:
            return False
        if intent.side == "SELL" and intent.strategy_type == "manual_close":
            return False
        return True

    def _spawn_bg_task(self, coro: Any, *, name: str) -> asyncio.Task[Any]:
        task = asyncio.create_task(coro, name=name)
        self._bg_tasks.add(task)

        def _on_done(t: asyncio.Task[Any]) -> None:
            self._bg_tasks.discard(t)
            if t.cancelled():
                return
            exc = t.exception()
            if exc is not None:
                msg = f"[BgTask:{name}] 后台任务异常: {exc}"
                logger.error(msg, exc_info=exc)
                get_log_ring_buffer().add_event("ERROR", msg, logger_name="Coordinator")

        task.add_done_callback(_on_done)
        return task

    def _on_ws_reconnect(self) -> None:
        self.fast_engine.reset_on_ws_reconnect()
        self._needs_snapshot_sync = True
        self._snapshot_sync_gen += 1
        if self._priority_tokens:
            try:
                asyncio.get_running_loop()
            except RuntimeError:
                return
            self._spawn_bg_task(
                self._hydrate_missing_orderbooks(self._priority_tokens),
                name="ws_reconnect_hydrate",
            )

    async def _fallback_rest_resync_book(self, token_id: str, *, delay_seconds: float = 1.5) -> None:
        """Give WS resubscribe first shot at authoritative (epoch, seq) book; fall back to REST if still dirty."""
        if delay_seconds > 0.0:
            await asyncio.sleep(delay_seconds)
        book = self.book_hub.get(token_id)
        if book is not None and book.has_snapshot and not book.needs_resync:
            return
        await self._force_refresh_single_book(token_id)

    def _on_ws_book_resync(self, token_id: str, reason: str) -> None:
        """Clear fast-reaction history & schedule REST fallback if WS resubscribe does not heal book."""
        clear_fn = getattr(self.fast_engine, "clear_token_history", None)
        if callable(clear_fn):
            clear_fn(token_id)
            counter = self.book_hub.counter_token(token_id)
            if counter:
                clear_fn(counter)
        if reason in ("GAP", "EPOCH_CHANGED"):
            self._log_throttled_warning(
                ("ws_book_resync", token_id, reason),
                self.clock.now_ts(),
                f"[盘口同步] token {token_id[:10]}... 检测到 NEX {reason}，已清空脏盘口并触发重同步",
                interval_sec=30.0,
            )
        try:
            asyncio.get_running_loop()
        except RuntimeError:
            return
        ws_active_sub = (
            self.clob_ws.status == "CONNECTED" and token_id in self.clob_ws.subscribed_tokens
        )
        delay = 1.5 if ws_active_sub else 0.0
        self._spawn_bg_task(
            self._fallback_rest_resync_book(token_id, delay_seconds=delay),
            name=f"ws_resync_book:{token_id[:12]}",
        )

    def _effective_tick_size(self, token_id: str, fallback: Decimal) -> Decimal:
        live_tick = self.book_hub.get_tick_size(token_id)
        if live_tick is not None and live_tick > _ZERO:
            return live_tick
        return fallback if fallback > _ZERO else Decimal("0.01")

    def _dispatch_fast_intents(self, intents: list[OrderIntent]) -> None:
        if not intents:
            return
        try:
            asyncio.get_running_loop()
        except RuntimeError:
            return
        for intent in intents:
            self._spawn_bg_task(
                self._execute_fast_intent(intent),
                name=f"ws_fast_intent:{intent.token_id}",
            )

    def _on_ws_book_tick(self, token_id: str) -> None:
        """Real-time millisecond callback from PolymarketWsAdapter."""
        now_ts = self.clock.now_ts()
        intents = self.fast_engine.on_ws_book_tick(token_id, now_ts)
        due_intents = self.fast_engine.poll_due_rebounds(now_ts)
        if due_intents:
            intents = [*intents, *due_intents]
        self._dispatch_fast_intents(intents)

    async def _submit_intent_and_sync_cash(
        self,
        *,
        intent: OrderIntent,
        risk: Any,
        allow_multi_same_side: bool,
        allow_existing_position_topup: bool = False,
        fee_schedule: FeeSchedule | None = None,
        event: WeatherEventSpec | None = None,
        position: OpenPositionView | None = None,
    ) -> ExecutionOutcome:
        """Submit order via OMS, enforcing strict pUSD collateral on V2 BUYs and syncing cash guard."""
        enriched_intent = self._attach_protocol_metadata(intent, event=event, position=position)
        eff_risk = risk
        if getattr(risk, "adjusted_intent", None) is not None:
            adj = self._attach_protocol_metadata(
                risk.adjusted_intent, event=event, position=position
            )
            if adj is not risk.adjusted_intent:
                eff_risk = replace(risk, adjusted_intent=adj)

        eff_meta = (
            eff_risk.adjusted_intent.metadata
            if getattr(eff_risk, "adjusted_intent", None) is not None
            else enriched_intent.metadata
        )
        is_v2_buy = enriched_intent.side == "BUY" and (
            str(eff_meta.get("protocol_version") or "").lower() == "v2"
            or str(eff_meta.get("exchange_version") or "") == "3"
        )
        submit_params = inspect.signature(self.oms.submit_intent).parameters
        submit_kwargs: dict[str, Any] = {
            "intent": enriched_intent,
            "risk": eff_risk,
            "allow_multi_same_side": allow_multi_same_side,
            "allow_existing_position_topup": allow_existing_position_topup,
            "fee_schedule": fee_schedule,
            "wallet_cash_usdc": self._live_wallet_cash_usdc,
        }
        if "wallet_cash_reader" in submit_params:
            submit_kwargs["wallet_cash_reader"] = lambda: self._live_wallet_cash_usdc
        if is_v2_buy:
            if "wallet_pusd_usdc" in submit_params:
                submit_kwargs["wallet_pusd_usdc"] = self._read_wallet_pusd_for_v2()
                if "wallet_pusd_reader" in submit_params:
                    submit_kwargs["wallet_pusd_reader"] = self._read_wallet_pusd_for_v2
            elif self._live_wallet_pusd_usdc is not None or self._pusd_balance_tracked:
                submit_kwargs["wallet_cash_usdc"] = self._read_wallet_pusd_for_v2()
                if "wallet_cash_reader" in submit_params:
                    submit_kwargs["wallet_cash_reader"] = self._read_wallet_pusd_for_v2
        outcome = await self.oms.submit_intent(**submit_kwargs)
        if (
            enriched_intent.side == "BUY"
            and outcome.state == "FILLED"
            and self._live_wallet_cash_usdc is not None
            and getattr(self.oms, "_on_buy_fill", None) is None
        ):
            spent = (
                eff_risk.adjusted_intent.amount_usdc
                if getattr(eff_risk, "adjusted_intent", None) is not None
                else enriched_intent.amount_usdc
            )
            if outcome.order_id:
                ord_row = await self.ledger.get_order(outcome.order_id)
                if ord_row is not None:
                    actual_gross = Decimal(str(ord_row["shares_filled"])) * Decimal(
                        str(ord_row["avg_fill_price"])
                    )
                    actual_fee = Decimal(str(ord_row["fee_usdc"]))
                    if actual_gross + actual_fee > _ZERO:
                        spent = actual_gross + actual_fee
            self._record_filled_buy_debit(
                spent,
                self.clock.now_ts(),
                protocol_version=str(eff_meta.get("protocol_version") or ""),
            )
        return outcome

    async def _execute_fast_intent(self, intent: OrderIntent) -> None:
        accepted = False
        try:
            settings = self.runtime_store.settings
            now_ts = self.clock.now_ts()
            ev = self._events_by_id.get(intent.event_id)
            truth = self._truths_by_event.get(intent.event_id)
            target_date = ev.target_date if ev is not None else intent.station_local_date
            ai_assess = self._get_ai_assessment(
                intent.city, target_date=target_date, now_ts=now_ts
            )
            risk = self.risk_gate.evaluate(
                intent=intent,
                event=ev,
                truth=truth,
                settings=settings,
                bot_running=self.bot_running,
                emergency_halted=self.emergency_halted,
                ai_assessment=ai_assess,
                is_manual=False,
                now_ts=now_ts,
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
                event=ev,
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
            startup_positions = await self.ledger.list_open_positions()
            startup_orders = await self.ledger.list_orders(
                states=("SIGNED_PENDING", "LIVE_OPEN", "LIVE_DELAYED", "RECONCILING", "PARTIALLY_FILLED"),
                limit=1000,
            )
            self._register_persisted_protocol_versions(startup_positions, startup_orders)
        except LedgerCorruptionError as e:
            self.emergency_halted = True
            self.emergency_reason = str(e)
            self.bot_running = False
            self._persist_bot_running(False)
            logger.critical(f"[Fail-Closed] {e}")
            get_log_ring_buffer().add_event("ERROR", f"[Fail-Closed] {e}", logger_name="Coordinator")
            self._started = True
            self._tasks = [asyncio.create_task(self._broadcast_loop())]
            return

        if self.runtime_store.settings.bot_running:
            if self.signer.is_ready and not self.emergency_halted:
                self.bot_running = True
                logger.info("[Startup] 检测到持久化运行状态，已自动恢复实盘自动交易策略")
                get_log_ring_buffer().add_event(
                    "INFO", "检测到重启前处于运行状态，已自动恢复实盘自动交易策略"
                )
            else:
                self.bot_running = False
                logger.warning(
                    "[Startup] 持久化状态为运行中，但当前签名器未就绪或处于紧急熔断状态，已保持暂停"
                )

        self._started = True
        await self.clob_ws.start()
        if self.signer.is_ready:
            self._spawn_bg_task(
                self.refresh_allowance_health(force=True),
                name="startup_allowance_check",
            )
        self._tasks = [
            asyncio.create_task(self._catalog_loop()),
            asyncio.create_task(self._weather_loop()),
            asyncio.create_task(self._strategy_loop()),
            asyncio.create_task(self._fast_rebound_loop()),
            asyncio.create_task(self._reconcile_loop()),
            asyncio.create_task(self._broadcast_loop()),
        ]
        mode_note = "纯实盘就绪" if self.signer.is_ready else "只读观摩模式 (未配置私钥)"
        get_log_ring_buffer().add_event("INFO", f"Weabot 2.0 引擎已启动 — {mode_note}")

    async def shutdown(self) -> None:
        self.bot_running = False
        shutdown_fast = getattr(self.fast_engine, "shutdown", None)
        if callable(shutdown_fast):
            shutdown_fast()
        for t in self._tasks:
            t.cancel()
        for t in self._tasks:
            try:
                await t
            except asyncio.CancelledError:
                pass
        self._tasks.clear()
        bg_snapshot = list(self._bg_tasks)
        for t in bg_snapshot:
            t.cancel()
        if bg_snapshot:
            await asyncio.gather(*bg_snapshot, return_exceptions=True)
        self._bg_tasks.clear()
        await self.clob_ws.stop()
        await self.http_factory.close_all()
        await self.ledger.close()
        await self.strategy_store.close()
        self._started = False

    def _persist_bot_running(self, running: bool) -> None:
        try:
            if self.runtime_store.settings.bot_running != running:
                self.runtime_store.update({"bot_running": running})
        except Exception as exc:
            logger.warning(f"[Coordinator] 持久化 bot_running={running} 失败: {exc}")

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
        self._persist_bot_running(True)
        get_log_ring_buffer().add_event("INFO", "实盘自动交易策略已启动")
        return True, "策略已启动"

    def stop_bot(self, *, persist: bool = True) -> None:
        self.bot_running = False
        if persist:
            self._persist_bot_running(False)
        get_log_ring_buffer().add_event("INFO", "实盘自动交易策略已暂停")

    async def trigger_emergency_halt(self, reason: str = "操作员手动触发紧急熔断") -> int:
        self.bot_running = False
        self.emergency_halted = True
        self.emergency_reason = reason
        self._persist_bot_running(False)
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
        except Exception as exc:
            logger.warning(f"[Catalog] Invalid coordinates for dynamic station {icao}: {exc}")
            return ev
        try:
            elev = int(round(float(info.get("elev") or 0)))
        except Exception as exc:
            logger.debug(f"[Catalog] Invalid elevation for dynamic station {icao}: {exc}")
            elev = 0

        tz_name = await self.open_meteo.resolve_timezone(lat, lon)
        tz_valid = False
        if tz_name:
            try:
                ZoneInfo(tz_name)
                tz_valid = True
            except Exception as exc:
                logger.warning(
                    f"[Catalog] Invalid ZoneInfo '{tz_name}' for dynamic station {icao} "
                    f"({lat}, {lon}): {exc}; marking OBSERVE_ONLY"
                )
        else:
            logger.warning(
                f"[Catalog] Failed to resolve timezone for dynamic station {icao} "
                f"({lat}, {lon}); marking OBSERVE_ONLY"
            )
        if not tz_valid:
            return replace(
                ev,
                verification=VerificationResult(
                    tradability="OBSERVE_ONLY",
                    station=None,
                    resolved_source_type=ev.verification.resolved_source_type,
                    extracted_icao=ev.verification.extracted_icao,
                    reason=f"Timezone resolution failed for dynamic station {icao}",
                ),
            )
        assert tz_name is not None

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
        events: list[WeatherEventSpec] | None = None,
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
        rev_strats = [
            s
            for s in enabled_strats
            if s.strategy_type == "high_temp_reversal" and s.market_category != "lowest"
        ]

        timing_markets = {
            c.market_id
            for c in self._candidates
            if c.timer.status in ("TIMING", "TRIGGERED", "COOLDOWN")
        }

        for ev in (events if events is not None else self._events):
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
            cat_rev = rev_strats if ev.category == "highest" else []
            rev_floor = (
                min(max(Decimal("0.40"), s.reversal_consensus_min_bid - Decimal("0.10")) for s in cat_rev)
                if cat_rev
                else Decimal("0.70")
            )
            open_ladder = sorted(
                [m for m in ev.markets if not m.closed and not m.resolved and m.accepting_orders],
                key=lambda m: m.bound.sort_key,
            )

            for idx, m in enumerate(open_ladder):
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
                add_next_ladder = False
                if m.market_id in timing_markets:
                    qualifies = True
                elif cat_tail and (yes_ref >= tail_floor or yes_bid >= Decimal("0.70")):
                    qualifies = True
                elif elim_market is not None and m.market_id == elim_market.market_id:
                    if Decimal("0") < yes_ref <= elim_ceil:
                        qualifies = True
                if cat_rev and (yes_ref >= rev_floor or yes_bid >= rev_floor):
                    qualifies = True
                    add_next_ladder = True

                if qualifies:
                    _add(m.yes_token_id)
                    _add(m.no_token_id)
                if add_next_ladder and idx + 1 < len(open_ladder):
                    nxt = open_ladder[idx + 1]
                    _add(nxt.yes_token_id)
                    _add(nxt.no_token_id)

        return ordered

    async def sync_catalog_once(self) -> None:
        open_positions: list[OpenPositionView] = []
        open_orders: list[dict[str, Any]] = []
        if self.ledger.is_initialized:
            open_positions = await self.ledger.list_open_positions()
            open_orders = await self.ledger.list_orders(
                states=("SIGNED_PENDING", "LIVE_OPEN", "LIVE_DELAYED", "RECONCILING", "PARTIALLY_FILLED"),
                limit=1000,
            )
        protected_event_ids: set[str] = {
            p.event_id for p in open_positions if p.event_id
        } | {
            str(o["event_id"]) for o in open_orders if o.get("event_id")
        }

        prev_events_snap = list(self._events)
        prev_events_by_id = dict(self._events_by_id)
        raw_events = await self.gamma.fetch_events()
        now_ts = self.clock.now_ts()
        gamma_all_ok = getattr(self.gamma, "last_fetch_all_ok", True) is not False
        gamma_any_ok = getattr(self.gamma, "last_fetch_ok", True) is not False
        if not raw_events and prev_events_by_id and (not gamma_any_ok or not gamma_all_ok):
            self._log_throttled_warning(
                ("gamma_all_failed", "catalog", "retain"),
                now_ts,
                f"[Catalog] Gamma API {'全端点' if not gamma_any_ok else '部分端点'}拉取失败且无新事件，保留现有 {len(self._events)} 个盘口事件缓存与 WS 订阅等待恢复",
                interval_sec=60.0,
                also_log=True,
            )
            return

        events: list[WeatherEventSpec] = []
        for ev in raw_events:
            if ev.verification.station is None and ev.verification.extracted_icao:
                ev = await self._resolve_dynamic_station(ev)
            # Filter expired yesterday events after local noon (original Weatherbot date rule)
            # unless protected by an OPEN position or active open order.
            if ev.event_id not in protected_event_ids and ev.verification.station is not None:
                tz = ZoneInfo(ev.verification.station.tz_name)
                local_dt = datetime.fromtimestamp(now_ts, tz=tz)
                day_diff = (local_dt.date() - ev.target_date).days
                if day_diff > 1 or (day_diff == 1 and local_dt.hour >= 12):
                    continue
            events.append(ev)

        if not gamma_all_ok and prev_events_snap:
            fetched_ids = {e.event_id for e in events}
            merged_count = 0
            for prev_ev in prev_events_snap:
                if prev_ev.event_id in fetched_ids:
                    continue
                if prev_ev.event_id not in protected_event_ids and prev_ev.verification.station is not None:
                    tz = ZoneInfo(prev_ev.verification.station.tz_name)
                    local_dt = datetime.fromtimestamp(now_ts, tz=tz)
                    day_diff = (local_dt.date() - prev_ev.target_date).days
                    if day_diff > 1 or (day_diff == 1 and local_dt.hour >= 12):
                        continue
                events.append(prev_ev)
                fetched_ids.add(prev_ev.event_id)
                merged_count += 1
            if merged_count > 0:
                self._log_throttled_warning(
                    ("gamma_partial_failed", "catalog", "retain"),
                    now_ts,
                    f"[Catalog] Gamma API 部分端点拉取失败，已合并保留 {merged_count} 个未过期缓存盘口事件",
                    interval_sec=60.0,
                    also_log=True,
                )

        events_by_id: dict[str, WeatherEventSpec] = {e.event_id: e for e in events}
        for ev_id in protected_event_ids:
            if ev_id in events_by_id:
                continue
            retained: WeatherEventSpec | None = None
            try:
                retained = await self.gamma.fetch_event_by_id(ev_id)
            except Exception as exc:
                logger.debug(f"[Catalog] fetch_event_by_id({ev_id}) error: {exc}")
            if retained is not None and retained.verification.station is None and retained.verification.extracted_icao:
                retained = await self._resolve_dynamic_station(retained)
            if retained is None:
                retained = prev_events_by_id.get(ev_id)
            if retained is not None:
                events_by_id[ev_id] = retained

        self._events = events
        self._events_by_id = events_by_id
        fee_map: dict[str, FeeSchedule] = {}
        active_tokens: set[str] = set()
        for ev in events_by_id.values():
            for m in ev.markets:
                fee_map[m.market_id] = m.fee_schedule
                self.book_hub.register_pair(m.yes_token_id, m.no_token_id)
                ex_ver = 3 if m.protocol_version == "v2" else 2
                self.signer.register_token_exchange_version(m.yes_token_id, ex_ver)
                self.signer.register_token_exchange_version(m.no_token_id, ex_ver)
                if m.yes_token_id:
                    active_tokens.add(m.yes_token_id)
                if m.no_token_id:
                    active_tokens.add(m.no_token_id)
        for pos in open_positions:
            if pos.token_id:
                active_tokens.add(pos.token_id)
            if pos.counter_token_id:
                active_tokens.add(pos.counter_token_id)
        for o in open_orders:
            tok = str(o.get("token_id") or "")
            if tok:
                active_tokens.add(tok)
                c_tok = str(o.get("counter_token_id") or "") or (
                    self.book_hub.counter_token(tok) or ""
                )
                if c_tok:
                    active_tokens.add(c_tok)
        self._register_persisted_protocol_versions(open_positions, open_orders)
        market_proto_map = {
            m.market_id: m.protocol_version
            for ev in events_by_id.values()
            for m in ev.markets
            if m.protocol_version in ("v1", "v2")
        }
        if self.ledger.is_initialized and market_proto_map:
            backfill_fn = getattr(self.ledger, "backfill_protocol_versions", None)
            if callable(backfill_fn):
                backfilled = await backfill_fn(market_proto_map)
                if backfilled > 0:
                    open_positions = await self.ledger.list_open_positions()
                    open_orders = await self.ledger.list_orders(
                        states=("SIGNED_PENDING", "LIVE_OPEN", "LIVE_DELAYED", "RECONCILING", "PARTIALLY_FILLED"),
                        limit=1000,
                    )
                    self._register_persisted_protocol_versions(open_positions, open_orders)
        self._fee_map = fee_map

        for prune_target in (
            self.signer,
            self.book_hub,
            self.clob,
            getattr(self, "flash_evaluator", None),
        ):
            if prune_target is None:
                continue
            prune_fn = getattr(prune_target, "prune_tokens", None)
            if callable(prune_fn):
                prune_fn(active_tokens)
        self._stale_refresh_last_attempt_ts = {
            tok: ts
            for tok, ts in self._stale_refresh_last_attempt_ts.items()
            if tok in active_tokens
        }

        # Compute tiered on-demand WS subscriptions (avoid monolithic 3000+ token flood)
        settings = self.runtime_store.settings
        strategies = await self.strategy_store.list_all()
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
        if self.ledger.is_initialized:
            await self._settle_resolved_positions()

    async def _hydrate_missing_orderbooks(self, token_ids: list[str] | set[str]) -> None:
        gen = self._snapshot_sync_gen
        force_all = self._needs_snapshot_sync
        now_ts = self.clock.now_ts()

        sync_targets: set[str] = set()
        targets: list[str] = []
        seen: set[str] = set()
        for tok in token_ids:
            if not tok or tok in seen:
                continue
            seen.add(tok)
            book = self.book_hub.get_or_create(tok)
            if force_all or not book.has_snapshot or book.needs_resync:
                sync_targets.add(tok)
                targets.append(tok)
            elif (
                book.updated_ts > 0
                and (now_ts - book.updated_ts) >= _BOOK_PROACTIVE_REFRESH_AGE_SECONDS
            ):
                last_attempt = self._stale_refresh_last_attempt_ts.get(tok, 0.0)
                if (now_ts - last_attempt) >= _STALE_REFRESH_RETRY_COOLDOWN_SECONDS:
                    self._stale_refresh_last_attempt_ts[tok] = now_ts
                    targets.append(tok)

        if not targets:
            if self._snapshot_sync_gen == gen:
                self._needs_snapshot_sync = False
            return

        sem = asyncio.Semaphore(10)

        async def _pull(tok: str) -> bool:
            async with sem:
                book_before = self.book_hub.get(tok)
                pre_dirty = (
                    (book_before is None)
                    or (not book_before.has_snapshot)
                    or book_before.needs_resync
                )
                pre_epoch = book_before.epoch if book_before is not None else None
                pre_seq = book_before.seq if book_before is not None else None
                pre_updated_ts = book_before.updated_ts if book_before is not None else 0.0
                snap = await self.clob.get_orderbook(tok)
                if snap is None:
                    return False
                meta = self._get_clob_book_meta(tok)
                cur_ts = self.clock.now_ts()
                book = self.book_hub.get_or_create(tok)
                # Do not let an in-flight unsequenced REST response clobber a live WS (epoch, seq)
                # snapshot that arrived while the HTTP request was in flight.
                ws_arrived_inflight = (
                    meta.get("epoch") is None
                    and meta.get("seq") is None
                    and book.has_snapshot
                    and not book.needs_resync
                    and book.epoch is not None
                    and (
                        pre_dirty
                        or book.epoch != pre_epoch
                        or book.seq != pre_seq
                        or book.updated_ts > pre_updated_ts
                    )
                )
                if not ws_arrived_inflight:
                    book.apply_snapshot(
                        snap[0],
                        snap[1],
                        cur_ts,
                        epoch=meta.get("epoch"),
                        seq=meta.get("seq"),
                        server_ts_ms=meta.get("server_ts_ms"),
                    )
                self._stale_refresh_last_attempt_ts.pop(tok, None)
                get_tick_fn = getattr(self.clob, "get_book_tick_size", None)
                if callable(get_tick_fn):
                    tick = get_tick_fn(tok)
                    if tick is not None and tick > _ZERO:
                        self.book_hub.set_tick_size(tok, tick)
                return True

        results = await asyncio.gather(*(_pull(t) for t in targets), return_exceptions=True)
        sync_failed = 0
        stale_failed = 0
        for tok, res in zip(targets, results, strict=True):
            if isinstance(res, asyncio.CancelledError):
                raise res
            is_sync = tok in sync_targets
            if isinstance(res, BaseException):
                if is_sync:
                    sync_failed += 1
                    logger.warning(f"[BookHydrate] Orderbook fetch failed for {tok}: {res}")
                else:
                    stale_failed += 1
                    logger.debug(f"[BookHydrate] Stale orderbook refresh failed for {tok}: {res}")
            elif res is False:
                if is_sync:
                    sync_failed += 1
                    logger.warning(f"[BookHydrate] Orderbook unavailable for {tok}; will retry")
                else:
                    stale_failed += 1
                    logger.debug(
                        f"[BookHydrate] Stale orderbook refresh unavailable for {tok}; cooling down"
                    )

        if sync_failed == 0 and self._snapshot_sync_gen == gen:
            self._needs_snapshot_sync = False
        elif sync_failed > 0:
            logger.warning(
                f"[BookHydrate] {sync_failed}/{len(sync_targets)} orderbook fetch(es) failed; keeping snapshot sync pending"
            )
        if stale_failed > 0:
            logger.warning(
                f"[BookHydrate] {stale_failed}/{len(targets) - len(sync_targets)} aging orderbook refresh(es) failed; will retry after cooldown"
            )

    def _get_clob_book_meta(self, token_id: str) -> dict[str, Any]:
        get_meta_fn = getattr(self.clob, "get_book_meta", None)
        if callable(get_meta_fn):
            meta = get_meta_fn(token_id)
            if isinstance(meta, dict):
                return meta
        return {}

    async def _refresh_one_token_book(self, token_id: str) -> None:
        book_before = self.book_hub.get(token_id)
        pre_dirty = (
            (book_before is None)
            or (not book_before.has_snapshot)
            or book_before.needs_resync
        )
        pre_epoch = book_before.epoch if book_before is not None else None
        pre_seq = book_before.seq if book_before is not None else None
        pre_updated_ts = book_before.updated_ts if book_before is not None else 0.0
        snap = await self.clob.get_orderbook(token_id)
        if snap is not None:
            meta = self._get_clob_book_meta(token_id)
            cur_ts = self.clock.now_ts()
            book = self.book_hub.get_or_create(token_id)
            # Do not let an in-flight unsequenced REST response clobber a live WS (epoch, seq)
            # snapshot that arrived while the HTTP request was in flight.
            ws_arrived_inflight = (
                meta.get("epoch") is None
                and meta.get("seq") is None
                and book.has_snapshot
                and not book.needs_resync
                and book.epoch is not None
                and (
                    pre_dirty
                    or book.epoch != pre_epoch
                    or book.seq != pre_seq
                    or book.updated_ts > pre_updated_ts
                )
            )
            if not ws_arrived_inflight:
                book.apply_snapshot(
                    snap[0],
                    snap[1],
                    cur_ts,
                    epoch=meta.get("epoch"),
                    seq=meta.get("seq"),
                    server_ts_ms=meta.get("server_ts_ms"),
                )
            get_tick_fn = getattr(self.clob, "get_book_tick_size", None)
            if callable(get_tick_fn):
                tick = get_tick_fn(token_id)
                if tick is not None and tick > _ZERO:
                    self.book_hub.set_tick_size(token_id, tick)

    async def _force_refresh_single_book(self, token_id: str) -> None:
        counter_id = self.book_hub.counter_token(token_id)
        if counter_id and counter_id != token_id:
            c_book = self.book_hub.get(counter_id)
            if c_book is None or not c_book.has_snapshot or c_book.needs_resync:
                await asyncio.gather(
                    self._refresh_one_token_book(token_id),
                    self._refresh_one_token_book(counter_id),
                )
                return
        await self._refresh_one_token_book(token_id)

    async def _refresh_stale_guardian_books(
        self,
        *,
        positions: list[Any],
        events_by_id: dict[str, WeatherEventSpec],
        now_ts: float,
    ) -> None:
        """REST-refresh stale/missing orderbooks for open positions before PositionGuardian runs."""
        stale_tokens: set[str] = set()
        active_positions: list[tuple[Any, WeatherEventSpec, Any]] = []
        refresh_age_threshold = max(
            0.0, GUARDIAN_MAX_BOOK_AGE_SECONDS - _GUARDIAN_BOOK_REFRESH_LEAD_SECONDS
        )

        for pos in positions:
            ev = events_by_id.get(pos.event_id)
            if ev is None:
                continue
            market = next((m for m in ev.markets if m.market_id == pos.market_id), None)
            if market is None or market.resolved or market.closed or not market.accepting_orders:
                continue
            active_positions.append((pos, ev, market))

            top = self.book_hub.top_of_book(pos.token_id)
            if (
                top is None
                or top.best_bid is None
                or (top.updated_ts > 0 and (now_ts - top.updated_ts) > refresh_age_threshold)
            ):
                stale_tokens.add(pos.token_id)
                if pos.counter_token_id:
                    stale_tokens.add(pos.counter_token_id)

            if pos.outcome == "YES":
                for other_m in ev.markets:
                    if other_m.market_id == market.market_id:
                        continue
                    is_rival = (
                        (ev.category == "highest" and other_m.bound.sort_key > market.bound.sort_key)
                        or (ev.category == "lowest" and other_m.bound.sort_key < market.bound.sort_key)
                    )
                    if not is_rival:
                        continue
                    other_top = self.book_hub.top_of_book(other_m.yes_token_id)
                    if (
                        other_top is not None
                        and other_top.updated_ts > 0
                        and (now_ts - other_top.updated_ts) > refresh_age_threshold
                    ):
                        stale_tokens.add(other_m.yes_token_id)
                        if other_m.no_token_id:
                            stale_tokens.add(other_m.no_token_id)

        if stale_tokens:
            sem = asyncio.Semaphore(10)

            async def _refresh_one(tok: str) -> None:
                async with sem:
                    try:
                        await self._force_refresh_single_book(tok)
                    except asyncio.CancelledError:
                        raise
                    except Exception as exc:
                        logger.warning(f"[PositionGuardian] REST book refresh failed for {tok}: {exc}")

            await asyncio.gather(*(_refresh_one(tok) for tok in sorted(stale_tokens)))

        # Alert if any held position's book remains stale after REST fallback
        refreshed_ts = self.clock.now_ts()
        for pos, _ev, _market in active_positions:
            top = self.book_hub.top_of_book(pos.token_id)
            if top is None or top.best_bid is None:
                self._log_throttled_warning(
                    ("guardian_stale_book", pos.position_id, pos.city),
                    refreshed_ts,
                    f"[持仓守卫告警] {pos.city} {pos.bucket_label} ({pos.outcome}) 缺少买一盘口且 REST 兜底未恢复，盘口止损暂不可用",
                    city=pos.city,
                    also_log=True,
                )
            elif top.updated_ts > 0 and (refreshed_ts - top.updated_ts) > GUARDIAN_MAX_BOOK_AGE_SECONDS:
                age_sec = int(refreshed_ts - top.updated_ts)
                self._log_throttled_warning(
                    ("guardian_stale_book", pos.position_id, pos.city),
                    refreshed_ts,
                    f"[持仓守卫告警] {pos.city} {pos.bucket_label} ({pos.outcome}) 盘口已过期 {age_sec}s 且 REST 兜底刷新失败，价格回撤止损已暂停（METAR 实况止损仍生效）",
                    city=pos.city,
                    also_log=True,
                )

    async def sync_weather_once(self, force: bool = False) -> None:
        now_ts = self.clock.now_ts()
        settings = self.runtime_store.settings
        active_stations: dict[str, StationSpec] = {}
        for ev in self._events_by_id.values():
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
            for ev in list(self._events):
                if ev.category != "highest" or ev.verification.station is None:
                    continue
                st = ev.verification.station
                summary = self._build_event_weather_summary(ev, settings, now_ts)
                if summary is not None and (summary.is_severe_storm or summary.has_unstable_weather):
                    await self.ai_sentinel.evaluate_severe_storm(
                        station=st,
                        summary=summary,
                        now_ts=now_ts,
                    )
                else:
                    self._clear_ai_assessment(st.city, target_date=ev.target_date)

    async def _manage_open_limit_orders(
        self,
        *,
        strategies_by_id: dict[str, StrategyConfig],
        settings: RuntimeSettings,
        now_ts: float,
    ) -> None:
        """Active limit_maker management: live pre-deadline invalidation cancel & expiry reprice."""
        active_orders = await self.ledger.list_orders(
            states=("LIVE_OPEN", "LIVE_DELAYED", "PARTIALLY_FILLED"), limit=1000
        )
        active_order_ids = {str(o.get("order_id") or "") for o in active_orders}
        self._maint_cancel_retry_after = {
            oid: retry_ts
            for oid, retry_ts in self._maint_cancel_retry_after.items()
            if oid in active_order_ids
        }
        timer = self._active_timer(settings)

        for ord_row in active_orders:
            if ord_row.get("order_kind") not in ("LIMIT_GTC", "LIMIT_GTD"):
                continue
            if ord_row.get("state") == "LIVE_DELAYED" and not ord_row.get("clob_order_id"):
                continue

            order_id = ord_row["order_id"]
            fs = self._fee_map.get(ord_row["market_id"], FeeSchedule())
            strat = strategies_by_id.get(ord_row["strategy_id"])
            deadline = float(ord_row.get("local_deadline_ts") or 0.0)
            is_buy_limit = ord_row.get("side") == "BUY"
            is_maker_buy = (
                is_buy_limit
                and (
                    ord_row.get("strategy_type") == "tail_limit_maker"
                    or (strat is not None and strat.strategy_type == "tail_limit_maker")
                )
            )

            # 0a. Bot paused or emergency halted -> cancel ALL resting limit BUY orders immediately
            if is_buy_limit and (not self.bot_running or self.emergency_halted):
                reason = (
                    "紧急熔断激活，自动撤销在途限价买单"
                    if self.emergency_halted
                    else "策略机器人已暂停，自动撤销在途限价买单"
                )
                ok = await self.oms.cancel_order(
                    order_id=order_id,
                    reason=reason,
                    fee_schedule=fs,
                )
                if ok:
                    get_log_ring_buffer().add_event(
                        "WARNING",
                        f"[限价保护] {ord_row['city']} {ord_row['bucket_label']} {reason}",
                        city=ord_row["city"],
                    )
                continue

            # 0a-2. NEX daily maintenance window guard -> cancel ALL resting limit BUY orders before/during maintenance
            if is_buy_limit:
                in_maint, maint_reason = evaluate_nex_maintenance_window(now_ts, settings)
                if in_maint:
                    if now_ts < self._maint_cancel_retry_after.get(order_id, 0.0):
                        continue
                    ok = await self.oms.cancel_order(
                        order_id=order_id,
                        reason=f"{maint_reason}，自动撤销在途限价买单",
                        fee_schedule=fs,
                    )
                    if ok:
                        self._maint_cancel_retry_after.pop(order_id, None)
                        get_log_ring_buffer().add_event(
                            "WARNING",
                            f"[维护保护] {ord_row['city']} {ord_row['bucket_label']} {maint_reason}，已自动撤单",
                            city=ord_row["city"],
                        )
                    else:
                        self._maint_cancel_retry_after[order_id] = now_ts + 20.0
                    continue

            # Fallback local GTD deadline cancellation for non-maker strategies or limit SELLs
            if not is_maker_buy:
                if deadline > 0 and now_ts >= deadline:
                    await self.oms.cancel_order(
                        order_id=order_id,
                        reason="本地 GTD 挂单超时兜底撤单",
                        fee_schedule=fs,
                    )
                continue

            token_id = ord_row["token_id"]

            # 0b. Strategy deleted or disabled -> cancel resting maker BUY orders immediately
            if strat is None or not strat.enabled:
                ok = await self.oms.cancel_order(
                    order_id=order_id,
                    reason="策略已停用或已删除，自动撤销在途限价买单",
                    fee_schedule=fs,
                )
                if strat is not None:
                    timer.set_cooldown(f"{strat.id}:{token_id}", now_ts=now_ts, seconds=60.0)
                if ok:
                    get_log_ring_buffer().add_event(
                        "WARNING",
                        f"[限价保护] {ord_row['city']} {ord_row['bucket_label']} 所属策略已停用或删除，已自动撤单",
                        city=ord_row["city"],
                    )
                continue

            ev = self._events_by_id.get(ord_row["event_id"])
            market = (
                next((m for m in ev.markets if m.market_id == ord_row["market_id"]), None)
                if ev is not None
                else None
            )
            top = self.book_hub.top_of_book(token_id)
            timer_key = f"{strat.id}:{token_id}"

            # 0c. Event/market untradable, closed, resolved, or city disabled -> cancel immediately
            if (
                ev is None
                or not ev.is_tradable
                or ev.verification.station is None
                or market is None
                or market.closed
                or market.resolved
                or not market.accepting_orders
            ):
                ok = await self.oms.cancel_order(
                    order_id=order_id,
                    reason="盘口已关闭或不可交易，自动撤销在途限价买单",
                    fee_schedule=fs,
                )
                timer.set_cooldown(timer_key, now_ts=now_ts, seconds=60.0)
                if ok:
                    get_log_ring_buffer().add_event(
                        "WARNING",
                        f"[限价保护] {ord_row['city']} {ord_row['bucket_label']} 盘口已关闭或不可交易，已自动撤单",
                        city=ord_row["city"],
                    )
                continue

            st = ev.verification.station
            city_ov = settings.city_overrides.get(st.city)
            city_ok = (city_ov is None or city_ov.enabled) and st.city not in strat.disabled_cities
            if not city_ok:
                ok = await self.oms.cancel_order(
                    order_id=order_id,
                    reason="城市已被禁用，自动撤销在途限价买单",
                    fee_schedule=fs,
                )
                timer.set_cooldown(timer_key, now_ts=now_ts, seconds=60.0)
                if ok:
                    get_log_ring_buffer().add_event(
                        "WARNING",
                        f"[限价保护] {ord_row['city']} {ord_row['bucket_label']} 城市已禁用，已自动撤单",
                        city=ord_row["city"],
                    )
                continue

            # Precompute live oracle, weather, AI, and thermal/rival breach state on EVERY scan
            truth = self._truths_by_event.get(ev.event_id)
            s_state = (
                evaluate_bucket_settlement_state(market.bound, truth, ev.category)
                if truth is not None
                else "STILL_LIVE"
            )
            ord_outcome = str(ord_row.get("outcome") or "YES").upper()
            math_invalidated = (
                (ord_outcome == "YES" and s_state == "ELIMINATED")
                or (ord_outcome == "NO" and s_state == "LOCKED_WIN")
            )
            if math_invalidated:
                ok = await self.oms.cancel_order(
                    order_id=order_id,
                    reason=f"METAR 实测已数学否定该档位 ({s_state}) 自动撤单",
                    fee_schedule=fs,
                )
                self._apply_exit_cooldown(token_id, now_ts=now_ts)
                if ok:
                    get_log_ring_buffer().add_event(
                        "WARNING",
                        f"[限价保护] {ord_row['city']} {ord_row['bucket_label']} METAR 实测已数学否定 ({s_state})，已立即撤单并进入防买回冷却",
                        city=ord_row["city"],
                    )
                continue

            peak_ovr = city_ov.hard_min_peak_minute if city_ov else None
            trough_ovr = city_ov.hard_min_trough_minute if city_ov else None
            peak_hour_cfg = resolve_station_peak_hour(
                station=st,
                settings=settings,
                hard_min_peak_minute_override=peak_ovr,
            )
            trough_hour_cfg = (
                city_ov.trough_hour
                if (city_ov is not None and city_ov.trough_hour is not None)
                else (trough_ovr // 60 if trough_ovr is not None else settings.trough_default_hour)
            )
            has_fresh_metar = (
                truth is not None
                and truth.is_fresh
                and truth.obs_count > 0
                and s_state != "QUANTIZATION_AMBIGUOUS"
            )
            metar_ok = s_state != "ELIMINATED"
            metar_reason = ""
            if settings.metar_hard_gate_enabled:
                if truth is None or not truth.is_fresh:
                    metar_ok = False
                    metar_reason = "METAR 实测缺失或过期"
                else:
                    pp = evaluate_peak_pass(
                        station=st,
                        truth=truth,
                        forecast=self.open_meteo.get_cached(st.city),
                        now_ts=now_ts,
                        category=ev.category,
                        target_bound=market.bound,
                        hard_min_peak_minute_override=peak_ovr,
                        hard_min_trough_minute_override=trough_ovr,
                    )
                    metar_ok = pp.passed
                    if not metar_ok:
                        metar_reason = "; ".join(pp.reasons) or "METAR 硬门控未通过"
            elif settings.metar_breach_guard_enabled:
                metar_ok = s_state not in ("ELIMINATED", "QUANTIZATION_AMBIGUOUS")
                if not metar_ok:
                    metar_reason = f"METAR 边界保护拦截 ({s_state})"

            if not metar_ok:
                ok = await self.oms.cancel_order(
                    order_id=order_id,
                    reason=f"METAR 门控失效 ({metar_reason or s_state}) 自动撤单",
                    fee_schedule=fs,
                )
                timer.set_cooldown(timer_key, now_ts=now_ts, seconds=60.0)
                if ok:
                    get_log_ring_buffer().add_event(
                        "WARNING",
                        f"[限价保护] {ord_row['city']} {ord_row['bucket_label']} METAR 门控失效 ({metar_reason or s_state}) 已撤单并冷却 60s",
                        city=ord_row["city"],
                    )
                continue

            ai_assess = self._get_ai_assessment(
                st.city, target_date=ev.target_date, now_ts=now_ts
            )
            ai_dec = ai_assess.decision if ai_assess is not None else None
            summary = self._summaries_by_event.get(ev.event_id) or self._build_event_weather_summary(
                ev, settings, now_ts
            )
            weather_ok = True
            weather_reason = ""
            temp_ok = True
            breach_reason = ""
            weather_cap: Decimal | None = None
            if summary is not None:
                weather_gate = evaluate_weather_risk_gate(
                    summary=summary,
                    category=ev.category,
                    settings=settings,
                    strategy_weather_risk_enabled=strat.weather_risk_enabled,
                    is_no=(ord_outcome == "NO"),
                    peak_hour_override=peak_hour_cfg,
                    trough_hour_override=trough_hour_cfg,
                    ai_decision=ai_dec,
                )
                weather_ok = weather_gate.can_trade
                weather_reason = weather_gate.reason
                if weather_gate.should_limit and weather_gate.max_amount_usdc is not None:
                    weather_cap = weather_gate.max_amount_usdc
                if s_state == "ELIMINATED":
                    temp_ok = False
                    breach_reason = "METAR 已淘汰"
                elif s_state != "LOCKED_WIN":
                    best_bid_by_yes: dict[str, Decimal | None] = {
                        mk.yes_token_id: (
                            tb.best_bid
                            if (tb := self.book_hub.top_of_book(mk.yes_token_id))
                            else None
                        )
                        for mk in ev.markets
                    }
                    eff_rival_bid = (
                        min(LOWER_OR_HIGHER_BUCKET_BREAKOUT_BID, settings.stop_loss_higher_bid_trigger)
                        if settings.guardian_enabled
                        else LOWER_OR_HIGHER_BUCKET_BREAKOUT_BID
                    )
                    if ev.category == "highest":
                        breached, breach_reason = evaluate_high_temp_yes_breach(
                            target_market=market,
                            all_markets=ev.markets,
                            best_bid_by_yes_token=best_bid_by_yes,
                            summary=summary,
                            has_fresh_metar=has_fresh_metar,
                            rival_breakout_bid=eff_rival_bid,
                        )
                    else:
                        breached, breach_reason = evaluate_low_temp_yes_breach(
                            target_market=market,
                            all_markets=ev.markets,
                            best_bid_by_yes_token=best_bid_by_yes,
                            summary=summary,
                            cold_front_guard=settings.low_temp_cold_front_guard,
                            cold_front_margin_c=settings.low_temp_cold_front_margin_deg,
                            has_fresh_metar=has_fresh_metar,
                            metar_min_lower_bound=(
                                truth.min_lower_bound if truth is not None else None
                            ),
                            metar_min_upper_bound=(
                                truth.min_upper_bound if truth is not None else None
                            ),
                            rival_breakout_bid=eff_rival_bid,
                        )
                    if not breached and settings.guardian_enabled and truth is not None:
                        breached, breach_reason = check_guardian_thermal_slope_breach(
                            bound=market.bound,
                            truth=truth,
                            category=ev.category,
                            temp_buffer_c=settings.stop_loss_temp_buffer_c,
                        )
                    temp_ok = not breached

            ai_veto_blocked = (
                ev.category == "highest"
                and settings.weather_risk_enabled
                and ai_assess is not None
                and ai_assess.verdict == "VETO_BLOCK"
            )

            # 1. Pre-deadline dynamic invalidation protection (applies to LIMIT_GTC, LIMIT_GTD, and keep_until_expiry)
            if strat.cancel_on_invalidation:
                if not temp_ok:
                    ok = await self.oms.cancel_order(
                        order_id=order_id,
                        reason=f"温度/邻档突破失效 ({breach_reason}) 自动撤单",
                        fee_schedule=fs,
                    )
                    timer.set_cooldown(timer_key, now_ts=now_ts, seconds=60.0)
                    if ok:
                        get_log_ring_buffer().add_event(
                            "WARNING",
                            f"[限价保护] {ord_row['city']} {ord_row['bucket_label']} 温度/邻档突破失效 ({breach_reason}) 已撤单并冷却 60s",
                            city=ord_row["city"],
                        )
                    continue

                if not weather_ok or ai_veto_blocked:
                    veto_desc = (
                        f"AI 暴风雨熔断 ({ai_assess.reason})"
                        if ai_veto_blocked and ai_assess is not None
                        else weather_reason
                    )
                    ok = await self.oms.cancel_order(
                        order_id=order_id,
                        reason=f"气象/AI 风控熔断 ({veto_desc}) 自动撤单",
                        fee_schedule=fs,
                    )
                    timer.set_cooldown(timer_key, now_ts=now_ts, seconds=60.0)
                    if ok:
                        get_log_ring_buffer().add_event(
                            "WARNING",
                            f"[限价保护] {ord_row['city']} {ord_row['bucket_label']} 气象/AI 风控熔断 ({veto_desc}) 已撤单并冷却 60s",
                            city=ord_row["city"],
                        )
                    continue

                if (
                    strat.min_bid2_price_enabled
                    and top is not None
                    and (top.best_bid2 is None or top.best_bid2 < strat.min_bid2_price)
                ):
                    bid2_desc = f"{top.best_bid2:.3f}" if top.best_bid2 is not None else "买二缺失(空档)"
                    ok = await self.oms.cancel_order(
                        order_id=order_id,
                        reason=f"买二支撑跌破 ({bid2_desc} < {strat.min_bid2_price}) 自动撤单",
                        fee_schedule=fs,
                    )
                    timer.set_cooldown(timer_key, now_ts=now_ts, seconds=60.0)
                    if ok:
                        get_log_ring_buffer().add_event(
                            "WARNING",
                            f"[限价保护] {ord_row['city']} {ord_row['bucket_label']} 买二支撑失效 ({bid2_desc} < {strat.min_bid2_price}) 已撤单并冷却 60s",
                            city=ord_row["city"],
                        )
                    continue

            # 2. Local GTD timeout -> apply reprice_policy
            if deadline > 0 and now_ts >= deadline:
                policy = strat.reprice_policy
                if policy == "keep_until_expiry":
                    continue

                if policy == "cancel_and_reprice" and top is not None:
                    book_fresh = not (top.updated_ts > 0 and (now_ts - top.updated_ts) > 120.0)
                    spread_ok = (
                        top.spread is not None
                        and strat.min_spread <= top.spread <= strat.max_spread
                    )
                    eff_tick = self._effective_tick_size(token_id, market.tick_size)
                    eff_market = replace(market, tick_size=eff_tick)
                    new_px, _ = compute_maker_limit_price(strat, eff_market, top)
                    bid_min_ok = (
                        (top.best_bid is not None and top.best_bid >= strat.min_bid_price)
                        if strat.min_bid_price_enabled
                        else (top.best_bid is not None and top.best_bid > _ZERO)
                    )
                    price_ok = (
                        new_px is not None
                        and new_px >= strat.min_price
                        and top.best_bid is not None
                        and top.best_bid <= strat.max_limit_price
                        and bid_min_ok
                    )
                    bid_depth_ok = top.bid_depth_usdc >= strat.min_bid_depth_usdc
                    bid2_price_ok = (
                        not strat.min_bid2_price_enabled
                        or (top.best_bid2 is not None and top.best_bid2 >= strat.min_bid2_price)
                    )
                    bid2_depth_ok = (
                        strat.min_bid2_depth_usdc <= _ZERO
                        or top.bid2_depth_usdc >= strat.min_bid2_depth_usdc
                    )
                    solidity_ok, _ = check_bid_solidity(strat, top)

                    can_reprice = (
                        city_ok
                        and book_fresh
                        and spread_ok
                        and price_ok
                        and bid_depth_ok
                        and bid2_price_ok
                        and bid2_depth_ok
                        and solidity_ok
                        and metar_ok
                        and weather_ok
                        and not ai_veto_blocked
                        and temp_ok
                        and new_px is not None
                    )
                    if can_reprice and new_px is not None:
                        old_px = Decimal(str(ord_row.get("limit_price") or "0"))
                        chain_exp = int(ord_row.get("chain_expiration_ts") or 0)
                        is_same_price_passive_join = (
                            new_px == old_px
                            and top.best_bid == old_px
                            and top.best_ask is not None
                            and (top.best_ask - top.best_bid) <= eff_tick
                            and (chain_exp == 0 or (chain_exp - now_ts) > 20.0)
                        )
                        if is_same_price_passive_join:
                            # Preserve CLOB FIFO queue priority when resting on a 1-tick passive join
                            # until price moves or chain GTD expiration approaches within 20s.
                            continue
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
                        if weather_cap is not None:
                            rem_usdc = min(rem_usdc, weather_cap)
                        new_shares = quantize_shares(rem_usdc, new_px)
                        if rem_usdc >= Decimal("1") and new_shares >= market.min_order_size:
                            reprice_intent = OrderIntent(
                                idempotency_key=f"{strat.id}:{token_id}:REPRICE:{int(now_ts)}",
                                strategy_id=strat.id,
                                strategy_type=strat.strategy_type,
                                strategy_name=strat.name,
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
                                tick_size=eff_tick,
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
                                truth=truth,
                                settings=settings,
                                bot_running=self.bot_running,
                                emergency_halted=self.emergency_halted,
                                ai_assessment=ai_assess,
                                is_manual=False,
                                now_ts=now_ts,
                            )
                            if risk.approved:
                                out = await self._submit_intent_and_sync_cash(
                                    intent=reprice_intent,
                                    risk=risk,
                                    allow_multi_same_side=settings.allow_multi_strategy_same_side,
                                    allow_existing_position_topup=(fil_sh > _ZERO),
                                    fee_schedule=fs,
                                    event=ev,
                                )
                                if out.accepted:
                                    timer.clear(timer_key)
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

    async def refresh_allowance_health(self, *, force: bool = False) -> dict[str, Any] | None:
        """Read-only startup/periodic check for ExchangeV3 max pUSD & V2 PositionManager approvals."""
        async with self._allowance_lock:
            if not self.signer.is_ready:
                self._allowance_health = None
                self._last_allowance_check_ts = 0.0
                return None

            now_ts = self.clock.now_ts()
            prev = self._allowance_health
            interval = (
                _ALLOWANCE_CHECK_INTERVAL_SECONDS
                if (self._last_allowance_query_ok and prev is not None and prev.get("healthy"))
                else _ALLOWANCE_UNHEALTHY_RETRY_SECONDS
            )
            if not force and prev is not None and (now_ts - self._last_allowance_check_ts) < interval:
                return prev

            check_fn = getattr(self.clob, "get_v2_allowance_health", None)
            if not callable(check_fn):
                return prev

            try:
                res = await check_fn()
            except Exception as exc:
                self._last_allowance_query_ok = False
                self._last_allowance_check_ts = now_ts
                self._log_throttled_warning(
                    ("v2_allowance_rpc_failed", "exchange_v3", "rpc"),
                    now_ts,
                    f"[V2授权体检] 链上授权状态查询异常 ({exc})，稍后自动重试",
                    interval_sec=300.0,
                    also_log=True,
                )
                return prev

            if not isinstance(res, dict):
                self._last_allowance_query_ok = False
                self._last_allowance_check_ts = now_ts
                self._log_throttled_warning(
                    ("v2_allowance_rpc_failed", "exchange_v3", "rpc"),
                    now_ts,
                    "[V2授权体检] 链上授权状态返回格式异常，稍后自动重试",
                    interval_sec=300.0,
                    also_log=True,
                )
                return prev

            res_with_ts = {**res, "checked_ts": now_ts}
            self._last_allowance_check_ts = now_ts
            if not res_with_ts.get("query_success"):
                self._last_allowance_query_ok = False
                self._log_throttled_warning(
                    ("v2_allowance_rpc_failed", "exchange_v3", "rpc"),
                    now_ts,
                    "[V2授权体检] 链上授权状态查询失败 (Polygon RPC 不可用)，稍后自动重试",
                    interval_sec=300.0,
                    also_log=True,
                )
                # Preserve previously confirmed status across transient RPC blips so active alerts never flap off
                if prev is not None and prev.get("query_success"):
                    return prev
                self._allowance_health = res_with_ts
                return res_with_ts

            self._last_allowance_query_ok = True
            self._allowance_health = res_with_ts

            was_unhealthy = prev is not None and prev.get("query_success") and not prev.get("healthy")
            if res_with_ts.get("healthy"):
                if not self._allowance_initial_logged or was_unhealthy:
                    self._allowance_initial_logged = True
                    msg = (
                        "[V2授权体检] ExchangeV3 授权正常: "
                        "pUSD=MAX (uint256.max), PositionManager setApprovalForAll=True"
                    )
                    logger.info(msg)
                    get_log_ring_buffer().add_event("INFO", msg, logger_name="Allowance")
            else:
                self._allowance_initial_logged = True
                issues = "; ".join(str(x) for x in (res_with_ts.get("issues") or []))
                self._log_throttled_warning(
                    ("v2_allowance_unhealthy", "exchange_v3", issues),
                    now_ts,
                    f"[V2授权告警] {issues}",
                    interval_sec=300.0,
                    also_log=True,
                )
            return res_with_ts

    async def refresh_account_balances(self, *, force_allowance: bool = False) -> dict[str, bool]:
        """Refresh on-chain collateral (pUSD/USDC/POL), V2 allowance health, and Data API v2 position value."""
        async with self._balance_lock:
            if not self.signer.is_ready:
                self._live_wallet_cash_usdc = None
                self._last_rpc_wallet_cash_usdc = None
                self._recent_filled_buy_debits.clear()
                self._live_wallet_pusd_usdc = None
                self._last_rpc_wallet_pusd_usdc = None
                self._recent_filled_pusd_buy_debits.clear()
                self._pusd_balance_tracked = False
                self._live_wallet_usdce_usdc = None
                self._live_pol_balance = _ZERO
                self._live_remote_position_value_usdc = None
                self._allowance_health = None
                return {"balance_ok": False, "position_value_ok": False}

            rpc_start_ts = self.clock.now_ts()
            bal_res, pos_res = await asyncio.gather(
                self.clob.get_onchain_balances(),
                self.clob.get_remote_position_value(),
                return_exceptions=True,
            )
            balance_ok = False
            if isinstance(bal_res, dict) and bal_res.get("query_success"):
                now_ts = self.clock.now_ts()
                pusd_bal = bal_res.get("pusd")
                usdce_bal = bal_res.get("usdc_e")
                if (
                    isinstance(pusd_bal, Decimal)
                    and isinstance(usdce_bal, Decimal)
                    and usdce_bal > _ZERO
                    and pusd_bal < Decimal("5")
                ):
                    self._log_throttled_warning(
                        ("pusd_low_usdce_present", "wallet", "collateral"),
                        now_ts,
                        f"[V2抵押品提示] 钱包当前 pUSD=${pusd_bal:.2f}、USDC.e=${usdce_bal:.2f}；Protocol V2 天气盘仅接受 pUSD 结算，请确认已兑换为 pUSD",
                        interval_sec=600.0,
                        also_log=True,
                    )
                raw_collateral = bal_res.get("usdc_collateral")
                rpc_cash = raw_collateral if raw_collateral is not None else bal_res["usdc_total"]
                # Drop debits older than 120s (protects against Polygon Relayer settlement lag >35s while FIFO drop clears confirmed fills immediately)
                self._recent_filled_buy_debits = [
                    (ts, amt) for ts, amt in self._recent_filled_buy_debits if (now_ts - ts) <= 120.0
                ]
                # If RPC cash dropped since previous query, reconcile confirmed debits FIFO
                # ONLY match debits recorded at or before rpc_start_ts so in-flight debits are preserved.
                if (
                    self._last_rpc_wallet_cash_usdc is not None
                    and rpc_cash < self._last_rpc_wallet_cash_usdc
                    and self._recent_filled_buy_debits
                ):
                    confirmed_drop = self._last_rpc_wallet_cash_usdc - rpc_cash
                    remaining_debits: list[tuple[float, Decimal]] = []
                    for ts, amt in self._recent_filled_buy_debits:
                        if ts > rpc_start_ts:
                            remaining_debits.append((ts, amt))
                            continue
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
                if isinstance(pusd_bal, Decimal):
                    self._pusd_balance_tracked = True
                    self._recent_filled_pusd_buy_debits = [
                        (ts, amt)
                        for ts, amt in self._recent_filled_pusd_buy_debits
                        if (now_ts - ts) <= 120.0
                    ]
                    if (
                        self._last_rpc_wallet_pusd_usdc is not None
                        and pusd_bal < self._last_rpc_wallet_pusd_usdc
                        and self._recent_filled_pusd_buy_debits
                    ):
                        confirmed_p_drop = self._last_rpc_wallet_pusd_usdc - pusd_bal
                        rem_p: list[tuple[float, Decimal]] = []
                        for ts, amt in self._recent_filled_pusd_buy_debits:
                            if ts > rpc_start_ts:
                                rem_p.append((ts, amt))
                                continue
                            if confirmed_p_drop >= amt:
                                confirmed_p_drop -= amt
                            elif confirmed_p_drop > _ZERO:
                                rem_p.append((ts, amt - confirmed_p_drop))
                                confirmed_p_drop = _ZERO
                            else:
                                rem_p.append((ts, amt))
                        self._recent_filled_pusd_buy_debits = rem_p
                    self._last_rpc_wallet_pusd_usdc = pusd_bal
                    pending_p_debits = sum(
                        (amt for _, amt in self._recent_filled_pusd_buy_debits), _ZERO
                    )
                    self._live_wallet_pusd_usdc = max(_ZERO, pusd_bal - pending_p_debits)
                else:
                    self._live_wallet_pusd_usdc = self._live_wallet_cash_usdc
                self._live_wallet_usdce_usdc = usdce_bal if isinstance(usdce_bal, Decimal) else None
                self._live_pol_balance = bal_res["pol"]
                balance_ok = True
            else:
                self._live_wallet_cash_usdc = None
                self._live_wallet_pusd_usdc = None
                self._live_wallet_usdce_usdc = None

            position_value_ok = False
            if isinstance(pos_res, dict) and pos_res.get("query_success"):
                self._live_remote_position_value_usdc = pos_res["position_value_usdc"]
                position_value_ok = True

            await self.refresh_allowance_health(force=force_allowance)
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

        events_snap = list(self._events)
        events_by_id_snap = dict(self._events_by_id)

        await self.refresh_account_balances()

        fee_map: dict[str, FeeSchedule] = {}
        truths_by_event: dict[str, StationDailyTruth] = {}
        summaries_by_event: dict[str, CityWeatherSummary] = {}
        for ev in events_by_id_snap.values():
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
        sync_kwargs: dict[str, Any] = {
            "events": events_snap,
            "summaries_by_event": summaries_by_event,
            "strategies": strategies,
            "settings": settings,
            "now_ts": now_ts,
        }
        if "truths_by_event" in inspect.signature(self.fast_engine.sync_context).parameters:
            sync_kwargs["truths_by_event"] = truths_by_event
        self.fast_engine.sync_context(**sync_kwargs)
        self._dispatch_fast_intents(self.fast_engine.poll_due_rebounds(self.clock.now_ts()))

        open_positions = await self.ledger.list_open_positions()
        active_orders_for_ws = await self.ledger.list_orders(
            states=("SIGNED_PENDING", "LIVE_OPEN", "LIVE_DELAYED", "RECONCILING", "PARTIALLY_FILLED"),
            limit=1000,
        )
        priority_tokens = self._compute_priority_ws_tokens(
            open_positions=open_positions,
            open_orders=active_orders_for_ws,
            strategies=strategies,
            settings=settings,
            now_ts=now_ts,
            events=events_snap,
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
        exiting_tokens: set[str] = set()

        reversal_strat_ids = {
            s.id for s in strategies if s.strategy_type == "high_temp_reversal"
        }

        # 1. Optional Position Guardian Stop-Loss (default OFF; reflow is handled by ReflowEngine below)
        if settings.guardian_enabled:
            if open_positions:
                await self._refresh_stale_guardian_books(
                    positions=open_positions,
                    events_by_id=events_by_id_snap,
                    now_ts=now_ts,
                )
            guardian_settings = settings.model_copy(update={"reflow_enabled": False})
            guardian_intents = evaluate_position_guardian(
                positions=open_positions,
                events_by_id=events_by_id_snap,
                truths_by_event=truths_by_event,
                book_hub=self.book_hub,
                settings=guardian_settings,
                now_ts=self.clock.now_ts(),
                excluded_strategy_ids=reversal_strat_ids,
            )
            for gi in guardian_intents:
                ev = events_by_id_snap.get(gi.event_id)
                if ev is not None:
                    exiting_tokens.add(gi.token_id)
                    if self.bot_running and not self.emergency_halted:
                        self._apply_exit_cooldown(gi.token_id, now_ts=now_ts)
                    intents.append((gi, ev, truths_by_event.get(ev.event_id), None))

        # 1b. Dedicated High-Temp Reversal take-profit & post-peak time-stop exits
        rev_exit_positions = [
            p
            for p in open_positions
            if p.strategy_id in reversal_strat_ids
            and strategies_by_id[p.strategy_id].reversal_auto_exit_enabled
        ]
        if rev_exit_positions:
            if not settings.guardian_enabled:
                await self._refresh_stale_guardian_books(
                    positions=rev_exit_positions,
                    events_by_id=events_by_id_snap,
                    now_ts=now_ts,
                )
            rev_exit_intents = evaluate_reversal_exits(
                positions=rev_exit_positions,
                strategies_by_id=strategies_by_id,
                events_by_id=events_by_id_snap,
                truths_by_event=truths_by_event,
                summaries_by_event=summaries_by_event,
                book_hub=self.book_hub,
                settings=settings,
                now_ts=self.clock.now_ts(),
            )
            for ri in rev_exit_intents:
                ev = events_by_id_snap.get(ri.event_id)
                if ev is not None:
                    exiting_tokens.add(ri.token_id)
                    if self.bot_running and not self.emergency_halted:
                        self._apply_exit_cooldown(ri.token_id, now_ts=now_ts)
                    intents.append((ri, ev, truths_by_event.get(ev.event_id), None))

        active_reversal_event_ids: set[str] = set()
        blocked_reversal_tokens: set[str] = set()
        for pos in open_positions:
            if pos.strategy_id in reversal_strat_ids and pos.event_id:
                active_reversal_event_ids.add(pos.event_id)
            if pos.token_id:
                blocked_reversal_tokens.add(pos.token_id)
            if pos.counter_token_id:
                blocked_reversal_tokens.add(pos.counter_token_id)
        for o in active_orders_for_ws:
            sid = str(o.get("strategy_id") or "")
            ev_id = str(o.get("event_id") or "")
            if o.get("side") == "BUY":
                if sid in reversal_strat_ids and ev_id:
                    active_reversal_event_ids.add(ev_id)
                tok = str(o.get("token_id") or "")
                if tok:
                    blocked_reversal_tokens.add(tok)
                    ctok = self.book_hub.counter_token(tok)
                    if ctok:
                        blocked_reversal_tokens.add(ctok)

        # 2. Main Polling Strategies (tail_market_taker, tail_limit_maker, low_temp_no, high_temp_reversal)
        for ev in events_snap:
            if not ev.is_tradable or ev.verification.station is None:
                continue
            st = ev.verification.station
            truth = truths_by_event.get(ev.event_id)
            if truth is None:
                continue
            summary = summaries_by_event.get(ev.event_id)
            fc = self.open_meteo.get_cached(st.city)
            city_ovr = settings.city_overrides.get(st.city)
            peak_ovr = city_ovr.hard_min_peak_minute if city_ovr else None
            trough_ovr = city_ovr.hard_min_trough_minute if city_ovr else None
            ai_assess = self._get_ai_assessment(
                st.city, target_date=ev.target_date, now_ts=now_ts
            )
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
                        if c.intent is not None and c.intent.token_id not in exiting_tokens:
                            blocked_reversal_tokens.add(c.intent.token_id)
                            if c.intent.counter_token_id:
                                blocked_reversal_tokens.add(c.intent.counter_token_id)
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
                        if c.intent is not None and c.intent.token_id not in exiting_tokens:
                            blocked_reversal_tokens.add(c.intent.token_id)
                            if c.intent.counter_token_id:
                                blocked_reversal_tokens.add(c.intent.counter_token_id)
                            intents.append((c.intent, ev, truth, c.timer.key))
                elif strat.strategy_type == "high_temp_reversal":
                    evals = evaluate_high_temp_reversal(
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
                        active_event_ids=active_reversal_event_ids,
                        blocked_token_ids=blocked_reversal_tokens,
                    )
                    candidates.extend(evals)
                    for c in evals:
                        if c.intent is not None and c.intent.token_id not in exiting_tokens:
                            active_reversal_event_ids.add(ev.event_id)
                            blocked_reversal_tokens.add(c.intent.token_id)
                            if c.intent.counter_token_id:
                                blocked_reversal_tokens.add(c.intent.counter_token_id)
                            intents.append((c.intent, ev, truth, c.timer.key))
                        elif strat.observe_only and c.timer.status == "TRIGGERED":
                            self._log_throttled_warning(
                                ("rev_observe", strat.id, c.token_id),
                                now_ts,
                                f"[反转观察信号] {c.city} {c.bucket_label} ({c.outcome}): {'; '.join(c.peak_reasons)}",
                                city=c.city,
                                interval_sec=300.0,
                            )

        self._candidates = candidates
        timer.prune_stale(now_ts)

        open_pos_by_id = {p.position_id: p for p in open_positions}
        outcomes: list[ExecutionOutcome] = []
        for intent, ev, truth, timer_key in intents:
            live_tick = self.book_hub.get_tick_size(intent.token_id)
            if live_tick is not None and live_tick > _ZERO and live_tick != intent.tick_size:
                intent = replace(
                    intent,
                    tick_size=live_tick,
                    limit_price=quantize_price_to_tick(intent.limit_price, live_tick),
                )
            ai_assess = self._get_ai_assessment(
                intent.city, target_date=ev.target_date, now_ts=now_ts
            )
            risk = self.risk_gate.evaluate(
                intent=intent,
                event=ev,
                truth=truth,
                settings=settings,
                bot_running=self.bot_running,
                emergency_halted=self.emergency_halted,
                ai_assessment=ai_assess,
                is_manual=False,
                now_ts=now_ts,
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
                event=ev,
                position=open_pos_by_id.get(intent.position_id or ""),
            )
            outcomes.append(outcome)
            if outcome.accepted:
                if intent.side == "BUY" and timer_key is not None:
                    timer.clear(timer_key)
                elif intent.side == "SELL":
                    self._apply_exit_cooldown(intent.token_id, now_ts=now_ts)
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
        has_v2 = any(e.protocol_version == "v2" for e in self._events_by_id.values()) or any(
            str(p.protocol_version or "").lower() == "v2" for p in positions
        )
        reflow_cash = self._live_wallet_cash_usdc
        if has_v2 and self._live_wallet_pusd_usdc is not None:
            reflow_cash = (
                min(reflow_cash, self._live_wallet_pusd_usdc)
                if reflow_cash is not None
                else self._live_wallet_pusd_usdc
            )
        intents, summary = await self.reflow_engine.check_and_build_intents(
            positions=positions,
            events_by_id=self._events_by_id,
            settings=settings,
            wallet_cash_usdc=reflow_cash,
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
                now_ts=now_ts,
            )
            if not risk.approved:
                continue
            pos = pos_by_id.get(intent.position_id or "")
            out = await self._submit_intent_and_sync_cash(
                intent=intent,
                risk=risk,
                allow_multi_same_side=False,
                fee_schedule=self._fee_map.get(intent.market_id),
                event=ev,
                position=pos,
            )
            outcomes.append(out)
            if out.state in ("FILLED", "PARTIALLY_FILLED") and pos is not None:
                recorded = False
                if out.order_id:
                    ord_row = await self.ledger.get_order(out.order_id)
                    if ord_row is not None:
                        sh_filled = Decimal(str(ord_row.get("shares_filled") or "0"))
                        avg_px = Decimal(str(ord_row.get("avg_fill_price") or "0"))
                        fee_usdc = Decimal(str(ord_row.get("fee_usdc") or "0"))
                        if sh_filled > _ZERO:
                            eff_px = avg_px if avg_px > _ZERO else intent.limit_price
                            net_proceeds = max(_ZERO, sh_filled * eff_px - fee_usdc)
                            frac = (
                                min(Decimal("1"), sh_filled / pos.shares)
                                if pos.shares > _ZERO
                                else Decimal("1")
                            )
                            cost_slice = pos.cost_basis_usdc * frac
                            self.reflow_engine.record_filled_reflow(
                                proceeds_usdc=net_proceeds,
                                cost_basis_usdc=cost_slice,
                                now_ts=now_ts,
                            )
                            recorded = True
                if not recorded and out.state == "FILLED":
                    self.reflow_engine.record_filled_reflow(
                        proceeds_usdc=intent.amount_usdc,
                        cost_basis_usdc=pos.cost_basis_usdc,
                        now_ts=now_ts,
                    )
            if out.accepted or out.state == "PARTIALLY_FILLED":
                self._apply_exit_cooldown(intent.token_id, now_ts=now_ts)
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
        tick_size = self._effective_tick_size(token_id, market.tick_size)
        fill_p = quantize_price_to_tick(top.best_ask, tick_size)
        cap_p = min(
            quantize_price_to_tick(fill_p + settings.max_slippage, tick_size),
            Decimal("0.999"),
        )
        shares = quantize_shares(amount_usdc, fill_p)
        city = ev.verification.station.city if ev.verification.station else ev.city_hint

        intent = OrderIntent(
            idempotency_key=f"manual_buy:{token_id}:{int(now_ts * 10)}",
            strategy_id="manual_buy",
            strategy_type="manual_buy",
            strategy_name="手动买入",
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
            tick_size=tick_size,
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
            now_ts=now_ts,
        )
        if self.signer.is_ready and self._live_wallet_cash_usdc is None:
            await self.refresh_account_balances()

        outcome_res = await self._submit_intent_and_sync_cash(
            intent=intent,
            risk=risk,
            allow_multi_same_side=True,
            fee_schedule=market.fee_schedule,
            event=ev,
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

        ev = self._events_by_id.get(pos.event_id)
        market: MarketOutcomeSpec | None = (
            next((m for m in ev.markets if m.market_id == pos.market_id), None)
            if ev is not None
            else None
        )
        fallback_tick = market.tick_size if market is not None else pos.tick_size
        tick_size = self._effective_tick_size(pos.token_id, fallback_tick)
        min_order_size = market.min_order_size if market is not None else pos.min_order_size

        now_ts = self.clock.now_ts()
        min_px = quantize_price_to_tick(
            max(tick_size, top.best_bid * Decimal("0.90")), tick_size
        )
        intent = OrderIntent(
            idempotency_key=f"manual_close:{pos.position_id}:{int(now_ts * 10)}",
            strategy_id="manual_close",
            strategy_type="manual_close",
            strategy_name="手动平仓",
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
            tick_size=tick_size,
            min_order_size=min_order_size,
            neg_risk=pos.neg_risk,
            post_only=False,
            reason="操作员手动 IOC 市价平仓",
            position_id=pos.position_id,
            created_ts=now_ts,
        )
        risk = self.risk_gate.evaluate(
            intent=intent,
            event=ev,
            truth=self._truths_by_event.get(pos.event_id),
            settings=self.runtime_store.settings,
            bot_running=self.bot_running,
            emergency_halted=self.emergency_halted,
            is_manual=True,
            now_ts=now_ts,
        )
        out = await self._submit_intent_and_sync_cash(
            intent=intent,
            risk=risk,
            allow_multi_same_side=False,
            fee_schedule=self._fee_map.get(pos.market_id),
            event=ev,
            position=pos,
        )
        if out.accepted or out.state == "PARTIALLY_FILLED":
            self._apply_exit_cooldown(pos.token_id, now_ts=now_ts)
        return out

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
        return await self._view_builder.export_logs_text()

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

    async def _fast_rebound_loop(self) -> None:
        while True:
            try:
                due = self.fast_engine.poll_due_rebounds(self.clock.now_ts())
                self._dispatch_fast_intents(due)
            except asyncio.CancelledError:
                raise
            except Exception as e:
                logger.warning(f"[FastReboundLoop] Error: {e}")
            await asyncio.sleep(0.1)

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
            except Exception as exc:
                logger.warning(f"[BroadcastLoop] Snapshot broadcast error: {exc}")
            await asyncio.sleep(2.0)

    def subscribe_ws(self) -> asyncio.Queue[dict[str, Any]]:
        q: asyncio.Queue[dict[str, Any]] = asyncio.Queue(maxsize=10)
        self._ws_listeners.add(q)
        return q

    def unsubscribe_ws(self, q: asyncio.Queue[dict[str, Any]]) -> None:
        self._ws_listeners.discard(q)

    async def get_dashboard_snapshot(self) -> dict[str, Any]:
        return await self._view_builder.get_dashboard_snapshot()

    async def list_enriched_orders(self, *, limit: int = 150) -> list[dict[str, Any]]:
        return await self._view_builder.list_enriched_orders(limit=limit)

    async def list_enriched_positions_and_fills(
        self, *, limit: int = 200
    ) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
        return await self._view_builder.list_enriched_positions_and_fills(limit=limit)

    def get_markets_view(self) -> list[dict[str, Any]]:
        return self._view_builder.get_markets_view()

    def get_stations_view(self, city: str | None = None) -> list[dict[str, Any]]:
        return self._view_builder.get_stations_view(city=city)
