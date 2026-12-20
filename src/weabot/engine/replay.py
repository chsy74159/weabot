"""Offline-only deterministic Replay Harness for historical incident verification."""

from __future__ import annotations

import hashlib
from dataclasses import dataclass
from decimal import Decimal
from pathlib import Path
from typing import Any, Sequence
from uuid import uuid4

from ..adapters.polymarket_clob import ClobSubmitResult
from ..config import RuntimeSettings
from ..domain.clock import VirtualClock
from ..domain.fees import FeeSchedule
from ..domain.models import OpenPositionView, WeatherEventSpec
from ..domain.oracle import HourlyForecastPoint, build_station_daily_truth
from ..domain.orderbook import OrderBookHub, simulate_buy_vwap, simulate_sell_vwap
from ..domain.orders import OrderIntent
from ..domain.units import ObservationReading
from ..domain.weather_risk import build_city_weather_summary
from ..persistence.ledger import AsyncLedger
from ..strategies.duty_timer import RollingDutyCycleTimer
from ..strategies.flash_dislocation import FlashDislocationEvaluator
from ..strategies.high_temp_reversal import (
    evaluate_high_temp_reversal,
    evaluate_reversal_exits,
)
from ..strategies.low_temp_eliminator import evaluate_low_temp_eliminator
from ..strategies.models import StrategyConfig
from ..strategies.position_guardian import evaluate_position_guardian
from ..strategies.tail_harvester import evaluate_tail_harvester
from .oms import ExecutionOutcome, OrderManagementSystem
from .risk_gate import PreTradeRiskGate

_ZERO = Decimal("0")


class SimulatedBookGateway:
    """Offline-only ExecutionGateway backed by L2OrderBook sweeps (never used in production)."""

    is_ready = True

    def __init__(self, book_hub: OrderBookHub):
        self._hub = book_hub

    def prepare_order(
        self, intent: OrderIntent, *, chain_expiration_ts: int  # noqa: ARG002
    ) -> tuple[OrderIntent, str]:
        order_hash = "replay_" + hashlib.sha256(
            intent.idempotency_key.encode("utf-8")
        ).hexdigest()[:24]
        return intent, order_hash

    async def submit_order(
        self,
        prepared: Any,
        order_hash: str,
        *,
        intent: OrderIntent,
        is_limit: bool,
    ) -> ClobSubmitResult:
        sim_id = f"sim_{uuid4().hex[:12]}"
        if is_limit:
            return ClobSubmitResult(
                mapped_state="LIVE_OPEN",
                clob_order_id=sim_id,
                order_hash=order_hash,
                filled_shares=_ZERO,
                avg_fill_price=_ZERO,
                error_msg="",
                raw_status="live",
            )

        if intent.side == "BUY":
            asks = self._hub.effective_asks(intent.token_id)
            cost, shares, vwap = simulate_buy_vwap(asks, intent.amount_usdc, intent.limit_price)
            if shares <= _ZERO:
                return ClobSubmitResult(
                    mapped_state="FAILED_FINAL",
                    clob_order_id=None,
                    order_hash=order_hash,
                    filled_shares=_ZERO,
                    avg_fill_price=_ZERO,
                    error_msg="Replay IOC/FOK: no ask liquidity within limit_price",
                    raw_status="unmatched",
                )
            if intent.order_kind == "MARKET_FOK" and cost < intent.amount_usdc * Decimal("0.98"):
                return ClobSubmitResult(
                    mapped_state="FAILED_FINAL",
                    clob_order_id=None,
                    order_hash=order_hash,
                    filled_shares=_ZERO,
                    avg_fill_price=_ZERO,
                    error_msg="Replay FOK: insufficient depth for full fill",
                    raw_status="unmatched",
                )
            return ClobSubmitResult(
                mapped_state="FILLED",
                clob_order_id=sim_id,
                order_hash=order_hash,
                filled_shares=shares,
                avg_fill_price=vwap,
                error_msg="",
                raw_status="matched",
            )

        bids = self._hub.effective_bids(intent.token_id)
        _, sold, vwap = simulate_sell_vwap(bids, intent.shares, intent.limit_price)
        if sold <= _ZERO:
            return ClobSubmitResult(
                mapped_state="FAILED_FINAL",
                clob_order_id=None,
                order_hash=order_hash,
                filled_shares=_ZERO,
                avg_fill_price=_ZERO,
                error_msg="Replay SELL: no bid liquidity above limit_price",
                raw_status="unmatched",
            )
        if intent.order_kind == "MARKET_FOK" and sold < intent.shares:
            return ClobSubmitResult(
                mapped_state="FAILED_FINAL",
                clob_order_id=None,
                order_hash=order_hash,
                filled_shares=_ZERO,
                avg_fill_price=_ZERO,
                error_msg="Replay FOK SELL: insufficient bid depth for full share fill",
                raw_status="unmatched",
            )
        return ClobSubmitResult(
            mapped_state="FILLED",
            clob_order_id=sim_id,
            order_hash=order_hash,
            filled_shares=sold,
            avg_fill_price=vwap,
            error_msg="",
            raw_status="matched",
        )

    async def get_order(self, clob_order_id: str) -> dict[str, Any] | None:  # noqa: ARG002
        return None

    async def lookup_order(self, order_id_or_hash: str) -> tuple[str, dict[str, Any] | None]:  # noqa: ARG002
        return "NOT_FOUND", None

    async def get_open_orders(self) -> list[dict[str, Any]] | None:
        return []

    async def get_trades(self) -> list[dict[str, Any]] | None:
        return []

    async def cancel_orders(self, clob_order_ids: list[str]) -> bool:  # noqa: ARG002
        return True

    async def cancel_all(self) -> bool:
        return True


@dataclass(frozen=True)
class ReplayFrame:
    """Single deterministic replay step with book quotes and latest station readings."""

    ts: float
    # token_id -> (bids, asks)
    book_snapshots: dict[str, tuple[list[tuple[Decimal, Decimal]], list[tuple[Decimal, Decimal]]]]


@dataclass(frozen=True)
class ReplayReport:
    outcomes: list[ExecutionOutcome]
    account_summary: dict[str, str]
    positions: list[dict]
    orders: list[dict]


class ReplayHarness:
    """Runs exact production strategies, RiskGate, and OMS over a VirtualClock."""

    def __init__(
        self,
        *,
        db_path: Path,
        initial_balance: Decimal = Decimal("1000"),
        settings: RuntimeSettings | None = None,
    ):
        self.clock = VirtualClock()
        self.book_hub = OrderBookHub()
        self.virtual_cash_usdc = initial_balance
        self.ledger = AsyncLedger(db_path=db_path)
        self.settings = settings or RuntimeSettings()
        self.timer = RollingDutyCycleTimer()
        self.flash_eval = FlashDislocationEvaluator()
        self.risk_gate = PreTradeRiskGate()
        self.gateway = SimulatedBookGateway(self.book_hub)
        self.oms = OrderManagementSystem(
            clock=self.clock,
            ledger=self.ledger,
            gateway=self.gateway,
        )

    async def _submit_and_track_cash(
        self,
        *,
        intent: OrderIntent,
        risk: Any,
        fee_schedule: FeeSchedule | None,
    ) -> ExecutionOutcome:
        outcome = await self.oms.submit_intent(
            intent=intent,
            risk=risk,
            allow_multi_same_side=self.settings.allow_multi_strategy_same_side,
            fee_schedule=fee_schedule,
            wallet_cash_usdc=self.virtual_cash_usdc,
        )
        if outcome.order_id and outcome.state == "FILLED":
            ord_row = await self.ledger.get_order(outcome.order_id)
            if ord_row:
                gross = Decimal(ord_row["shares_filled"]) * Decimal(ord_row["avg_fill_price"])
                fee = Decimal(ord_row["fee_usdc"])
                if ord_row["side"] == "BUY":
                    self.virtual_cash_usdc -= gross + fee
                else:
                    self.virtual_cash_usdc += gross - fee
        return outcome

    async def _process_resting_orders(self, fee_map: dict[str, FeeSchedule]) -> None:
        open_orders = await self.ledger.list_orders(states=("LIVE_OPEN", "PARTIALLY_FILLED"))
        now_ts = self.clock.now_ts()
        for ord_row in open_orders:
            top = self.book_hub.top_of_book(ord_row["token_id"])
            if top is None:
                continue
            lim_p = Decimal(str(ord_row["limit_price"]))
            side = ord_row["side"]
            can_fill = (
                (side == "BUY" and top.best_ask is not None and top.best_ask <= lim_p)
                or (side == "SELL" and top.best_bid is not None and top.best_bid >= lim_p)
            )
            if not can_fill:
                continue
            shares = Decimal(str(ord_row["shares_requested"]))
            fs = fee_map.get(ord_row["market_id"], FeeSchedule())
            is_maker = bool(ord_row["post_only"])
            delta = await self.ledger.apply_fill(
                order_id=ord_row["order_id"],
                cumulative_filled_shares=shares,
                fill_price=lim_p,
                fee_schedule=fs,
                is_maker=is_maker,
                is_final=True,
                now_ts=now_ts,
            )
            if delta > _ZERO:
                fee = fs.total_fee_usdc(delta, lim_p, is_maker=is_maker)
                if side == "BUY":
                    self.virtual_cash_usdc -= delta * lim_p + fee
                else:
                    self.virtual_cash_usdc += delta * lim_p - fee

    async def run(
        self,
        *,
        event: WeatherEventSpec,
        all_readings: Sequence[ObservationReading],
        forecast: Sequence[HourlyForecastPoint],
        strategies: Sequence[StrategyConfig],
        frames: Sequence[ReplayFrame],
        seeded_positions: Sequence[OpenPositionView] = (),
        resolved_winning_bucket_market_id: str | None = None,
    ) -> ReplayReport:
        await self.ledger.init()
        try:
            for pos in seeded_positions:
                await self.ledger.seed_open_position_for_test(pos)

            for m in event.markets:
                self.book_hub.register_pair(m.yes_token_id, m.no_token_id)

            fee_map = {m.market_id: m.fee_schedule for m in event.markets}
            strategies_by_id = {s.id: s for s in strategies}
            reversal_strat_ids = {
                s.id for s in strategies if s.strategy_type == "high_temp_reversal"
            }
            outcomes: list[ExecutionOutcome] = []

            for frame in frames:
                self.clock.set_ts(frame.ts)
                for tok, (bids, asks) in frame.book_snapshots.items():
                    self.book_hub.get_or_create(tok).apply_snapshot(bids, asks, frame.ts)

                await self._process_resting_orders(fee_map)

                available_readings = [r for r in all_readings if r.obs_ts <= int(frame.ts)]
                station = event.verification.station
                truth = (
                    build_station_daily_truth(
                        station,
                        available_readings,
                        target_date=event.target_date,
                        now_ts=frame.ts,
                    )
                    if station is not None
                    else None
                )
                summary = (
                    build_city_weather_summary(
                        station=station,
                        forecast=forecast,
                        target_date=event.target_date,
                        now_ts=frame.ts,
                        peak_tolerance_deg=self.settings.peak_tolerance_deg,
                        trough_tolerance_deg=self.settings.trough_tolerance_deg,
                        prob_threshold=(
                            self.settings.weather_risk_prob_threshold
                            if event.category == "highest"
                            else self.settings.low_weather_risk_prob_threshold
                        ),
                    )
                    if station is not None
                    else None
                )

                open_positions = await self.ledger.list_open_positions()
                exiting_tokens: set[str] = set()
                guardian_intents = evaluate_position_guardian(
                    positions=open_positions,
                    events_by_id={event.event_id: event},
                    truths_by_event={event.event_id: truth} if truth is not None else {},
                    book_hub=self.book_hub,
                    settings=self.settings,
                    now_ts=frame.ts,
                    excluded_strategy_ids=reversal_strat_ids,
                )
                for gi in guardian_intents:
                    exiting_tokens.add(gi.token_id)
                    self.timer.set_token_cooldown(gi.token_id, now_ts=frame.ts, seconds=1800.0)
                    risk = self.risk_gate.evaluate(
                        intent=gi,
                        event=event,
                        truth=truth,
                        settings=self.settings,
                        bot_running=True,
                        emergency_halted=False,
                    )
                    if risk.approved:
                        outcomes.append(
                            await self._submit_and_track_cash(
                                intent=gi,
                                risk=risk,
                                fee_schedule=fee_map.get(gi.market_id),
                            )
                        )

                if reversal_strat_ids and open_positions:
                    rev_exits = evaluate_reversal_exits(
                        positions=open_positions,
                        strategies_by_id=strategies_by_id,
                        events_by_id={event.event_id: event},
                        truths_by_event={event.event_id: truth} if truth is not None else {},
                        summaries_by_event={event.event_id: summary} if summary is not None else {},
                        book_hub=self.book_hub,
                        settings=self.settings,
                        now_ts=frame.ts,
                    )
                    for ri in rev_exits:
                        exiting_tokens.add(ri.token_id)
                        self.timer.set_token_cooldown(ri.token_id, now_ts=frame.ts, seconds=1800.0)
                        risk = self.risk_gate.evaluate(
                            intent=ri,
                            event=event,
                            truth=truth,
                            settings=self.settings,
                            bot_running=True,
                            emergency_halted=False,
                        )
                        if risk.approved:
                            outcomes.append(
                                await self._submit_and_track_cash(
                                    intent=ri,
                                    risk=risk,
                                    fee_schedule=fee_map.get(ri.market_id),
                                )
                            )

                if event.is_tradable and truth is not None:
                    open_positions = await self.ledger.list_open_positions()
                    open_buy_orders = await self.ledger.list_orders(
                        states=("SIGNED_PENDING", "LIVE_OPEN", "LIVE_DELAYED", "RECONCILING", "PARTIALLY_FILLED"),
                        limit=100,
                    )
                    for strat in strategies:
                        if not strat.enabled:
                            continue
                        if strat.strategy_type in ("tail_market_taker", "tail_limit_maker"):
                            evals = evaluate_tail_harvester(
                                strategy=strat,
                                event=event,
                                truth=truth,
                                forecast=forecast,
                                book_hub=self.book_hub,
                                timer=self.timer,
                                now_ts=frame.ts,
                                settings=self.settings,
                                weather_summary=summary,
                            )
                            for c in evals:
                                if c.intent is not None and c.intent.token_id not in exiting_tokens:
                                    risk = self.risk_gate.evaluate(
                                        intent=c.intent,
                                        event=event,
                                        truth=truth,
                                        settings=self.settings,
                                        bot_running=True,
                                        emergency_halted=False,
                                    )
                                    if risk.approved:
                                        out = await self._submit_and_track_cash(
                                            intent=c.intent,
                                            risk=risk,
                                            fee_schedule=fee_map.get(c.intent.market_id),
                                        )
                                        outcomes.append(out)
                                        if out.accepted:
                                            self.timer.clear(c.timer.key)
                                            open_positions = await self.ledger.list_open_positions()
                                            open_buy_orders = await self.ledger.list_orders(
                                                states=("SIGNED_PENDING", "LIVE_OPEN", "LIVE_DELAYED", "RECONCILING", "PARTIALLY_FILLED"),
                                                limit=100,
                                            )
                        elif strat.strategy_type == "low_temp_no":
                            evals = evaluate_low_temp_eliminator(
                                strategy=strat,
                                event=event,
                                truth=truth,
                                forecast=forecast,
                                book_hub=self.book_hub,
                                timer=self.timer,
                                now_ts=frame.ts,
                                settings=self.settings,
                                weather_summary=summary,
                            )
                            for c in evals:
                                if c.intent is not None and c.intent.token_id not in exiting_tokens:
                                    risk = self.risk_gate.evaluate(
                                        intent=c.intent,
                                        event=event,
                                        truth=truth,
                                        settings=self.settings,
                                        bot_running=True,
                                        emergency_halted=False,
                                    )
                                    if risk.approved:
                                        out = await self._submit_and_track_cash(
                                            intent=c.intent,
                                            risk=risk,
                                            fee_schedule=fee_map.get(c.intent.market_id),
                                        )
                                        outcomes.append(out)
                                        if out.accepted:
                                            self.timer.clear(c.timer.key)
                                            open_positions = await self.ledger.list_open_positions()
                                            open_buy_orders = await self.ledger.list_orders(
                                                states=("SIGNED_PENDING", "LIVE_OPEN", "LIVE_DELAYED", "RECONCILING", "PARTIALLY_FILLED"),
                                                limit=100,
                                            )
                        elif strat.strategy_type == "high_temp_reversal":
                            active_ev_ids = {
                                p.event_id
                                for p in open_positions
                                if p.strategy_id in reversal_strat_ids and p.event_id
                            } | {
                                str(o.get("event_id") or "")
                                for o in open_buy_orders
                                if o.get("strategy_id") in reversal_strat_ids and o.get("side") == "BUY"
                            }
                            blocked_toks: set[str] = set()
                            for p in open_positions:
                                if p.token_id:
                                    blocked_toks.add(p.token_id)
                                if p.counter_token_id:
                                    blocked_toks.add(p.counter_token_id)
                            for o in open_buy_orders:
                                if o.get("side") == "BUY":
                                    tok = str(o.get("token_id") or "")
                                    if tok:
                                        blocked_toks.add(tok)
                                        ctok = self.book_hub.counter_token(tok)
                                        if ctok:
                                            blocked_toks.add(ctok)
                            evals = evaluate_high_temp_reversal(
                                strategy=strat,
                                event=event,
                                truth=truth,
                                forecast=forecast,
                                book_hub=self.book_hub,
                                timer=self.timer,
                                now_ts=frame.ts,
                                settings=self.settings,
                                weather_summary=summary,
                                active_event_ids=active_ev_ids,
                                blocked_token_ids=blocked_toks,
                            )
                            for c in evals:
                                if c.intent is not None and c.intent.token_id not in exiting_tokens:
                                    risk = self.risk_gate.evaluate(
                                        intent=c.intent,
                                        event=event,
                                        truth=truth,
                                        settings=self.settings,
                                        bot_running=True,
                                        emergency_halted=False,
                                    )
                                    if risk.approved:
                                        out = await self._submit_and_track_cash(
                                            intent=c.intent,
                                            risk=risk,
                                            fee_schedule=fee_map.get(c.intent.market_id),
                                        )
                                        outcomes.append(out)
                                        if out.accepted:
                                            self.timer.clear(c.timer.key)
                                            open_positions = await self.ledger.list_open_positions()
                                            open_buy_orders = await self.ledger.list_orders(
                                                states=("SIGNED_PENDING", "LIVE_OPEN", "LIVE_DELAYED", "RECONCILING", "PARTIALLY_FILLED"),
                                                limit=100,
                                            )
                        elif strat.strategy_type == "flash_dislocation":
                            for fi in self.flash_eval.evaluate(
                                strategy=strat,
                                event=event,
                                truth=truth,
                                forecast=forecast,
                                book_hub=self.book_hub,
                                now_ts=frame.ts,
                            ):
                                if fi.token_id in exiting_tokens:
                                    continue
                                risk = self.risk_gate.evaluate(
                                    intent=fi,
                                    event=event,
                                    truth=truth,
                                    settings=self.settings,
                                    bot_running=True,
                                    emergency_halted=False,
                                )
                                if risk.approved:
                                    outcomes.append(
                                        await self._submit_and_track_cash(
                                            intent=fi,
                                            risk=risk,
                                            fee_schedule=fee_map.get(fi.market_id),
                                        )
                                    )

            if resolved_winning_bucket_market_id is not None:
                for pos in await self.ledger.list_open_positions():
                    win_out = "YES" if pos.market_id == resolved_winning_bucket_market_id else "NO"
                    settled = await self.ledger.settle_resolved_position(
                        position_id=pos.position_id,
                        winning_outcome=win_out,
                        now_ts=self.clock.now_ts(),
                    )
                    if settled and pos.outcome == win_out:
                        self.virtual_cash_usdc += pos.shares

            acct = await self.ledger.get_account_summary()
            acct["cash_usdc"] = str(self.virtual_cash_usdc)
            return ReplayReport(
                outcomes=outcomes,
                account_summary=acct,
                positions=await self.ledger.list_positions(),
                orders=await self.ledger.list_orders(),
            )
        finally:
            await self.ledger.close()
