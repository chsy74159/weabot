"""Tail Harvester strategy (market_taker & limit_maker) with physical peak gates and duty timer."""

from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal
from typing import Sequence

from ..domain.models import MarketOutcomeSpec, WeatherEventSpec
from ..domain.oracle import (
    HourlyForecastPoint,
    PeakGateDecision,
    StationDailyTruth,
    evaluate_bucket_settlement_state,
    evaluate_peak_pass,
)
from ..domain.orderbook import OrderBookHub
from ..domain.orders import OrderIntent, quantize_price_to_tick, quantize_shares
from .duty_timer import RollingDutyCycleTimer, TimerSnapshot
from .models import StrategyConfig


@dataclass(frozen=True)
class CandidateEvaluation:
    """Rich diagnostic snapshot for dashboard spotlight & strategy telemetry."""

    strategy_id: str
    strategy_name: str
    strategy_type: str
    city: str
    event_id: str
    market_id: str
    token_id: str
    bucket_label: str
    outcome: str
    tradability: str
    settlement_state: str
    best_bid: Decimal | None
    best_ask: Decimal | None
    spread: Decimal | None
    ask_depth_usdc: Decimal
    net_ev_per_usdc: Decimal | None
    peak_passed: bool
    peak_reasons: tuple[str, ...]
    timer: TimerSnapshot
    intent: OrderIntent | None = None


def evaluate_tail_harvester(
    *,
    strategy: StrategyConfig,
    event: WeatherEventSpec,
    truth: StationDailyTruth,
    forecast: Sequence[HourlyForecastPoint],
    book_hub: OrderBookHub,
    timer: RollingDutyCycleTimer,
    now_ts: float,
    hard_min_peak_minute_override: int | None = None,
    hard_min_trough_minute_override: int | None = None,
) -> list[CandidateEvaluation]:
    """Evaluate tradable buckets for tail_market_taker / tail_limit_maker."""
    if strategy.strategy_type not in ("tail_market_taker", "tail_limit_maker"):
        return []
    if not strategy.enabled or not event.is_tradable or event.verification.station is None:
        return []
    if strategy.market_category != "both" and strategy.market_category != event.category:
        return []

    station = event.verification.station
    is_maker = strategy.strategy_type == "tail_limit_maker"

    # Gather real L2 tops for all buckets to detect any rival bucket breakout >= 0.80
    tops: dict[str, tuple[MarketOutcomeSpec, Decimal | None]] = {}
    for m in event.markets:
        top = book_hub.top_of_book(m.yes_token_id)
        tops[m.market_id] = (m, top.best_bid if top else None)

    results: list[CandidateEvaluation] = []
    for m in event.markets:
        if m.closed or not m.accepting_orders or m.resolved:
            continue

        top = book_hub.top_of_book(m.yes_token_id)
        if top is None or top.best_ask is None or top.best_bid is None or top.spread is None:
            continue

        # Fast-path skip buckets completely outside price vicinity to keep spotlight focused
        ref_price = top.best_bid if is_maker else top.best_ask
        if ref_price < strategy.min_price - Decimal("0.08"):
            continue

        s_state = evaluate_bucket_settlement_state(m.bound, truth, event.category)
        peak: PeakGateDecision = evaluate_peak_pass(
            station=station,
            truth=truth,
            forecast=forecast,
            now_ts=now_ts,
            category=event.category,
            target_bound=m.bound,
            hard_min_peak_minute_override=hard_min_peak_minute_override,
            hard_min_trough_minute_override=hard_min_trough_minute_override,
        )

        # Rival breakout check: if a higher (for highest) or lower (for lowest) bucket trades >= 0.80, block
        rival_breakout = False
        if s_state != "LOCKED_WIN":
            for other_m, other_bid in tops.values():
                if other_m.market_id == m.market_id or other_bid is None:
                    continue
                if event.category == "highest" and other_m.bound.sort_key > m.bound.sort_key:
                    if other_bid >= Decimal("0.80"):
                        rival_breakout = True
                        break
                elif event.category == "lowest" and other_m.bound.sort_key < m.bound.sort_key:
                    if other_bid >= Decimal("0.80"):
                        rival_breakout = True
                        break

        peak_reasons = list(peak.reasons)
        effective_peak_ok = peak.passed and not rival_breakout
        if rival_breakout:
            peak_reasons.append("Rival extreme bucket YES best_bid >= 0.80")

        # Book & EV checks
        if is_maker:
            fill_price = quantize_price_to_tick(top.best_bid, m.tick_size)
            if strategy.post_only and fill_price >= top.best_ask:
                fill_price = quantize_price_to_tick(top.best_ask - m.tick_size, m.tick_size)
            price_ok = strategy.min_price <= fill_price <= strategy.max_price
            bid2_ok = (
                top.best_bid2 is not None
                and top.best_bid2 >= strategy.min_bid2_support
                and top.bid2_depth_usdc >= strategy.min_bid2_depth_usdc
            )
            depth_ok = top.bid_depth_usdc >= strategy.min_bid_depth_usdc and bid2_ok
        else:
            fill_price = quantize_price_to_tick(top.best_ask, m.tick_size)
            price_ok = strategy.min_price <= fill_price <= strategy.max_price
            depth_ok = top.ask_depth_usdc >= strategy.min_ask_depth_usdc

        spread_ok = top.spread <= strategy.max_spread
        win_prob = Decimal("0.998") if s_state == "LOCKED_WIN" else Decimal("0.992")
        net_ev = m.fee_schedule.net_ev_per_usdc(
            win_prob=win_prob,
            fill_price=fill_price,
            is_maker=is_maker,
        )
        ev_ok = net_ev >= strategy.min_net_ev_per_usdc

        shares = quantize_shares(strategy.order_amount_usdc, fill_price)
        min_shares_ok = shares >= m.min_order_size

        cond_passed = (
            effective_peak_ok
            and price_ok
            and spread_ok
            and depth_ok
            and ev_ok
            and min_shares_ok
        )

        if not price_ok:
            peak_reasons.append(f"Price {fill_price} outside [{strategy.min_price}, {strategy.max_price}]")
        if not spread_ok:
            peak_reasons.append(f"Spread {top.spread} > {strategy.max_spread}")
        if not depth_ok:
            peak_reasons.append("Insufficient orderbook depth / bid2 support")
        if not ev_ok:
            peak_reasons.append(f"Fee-adjusted Net EV {net_ev:.4f} < {strategy.min_net_ev_per_usdc}")
        if not min_shares_ok:
            peak_reasons.append(f"Shares {shares} < market min_order_size {m.min_order_size}")

        eff_sustain = 0 if s_state == "LOCKED_WIN" else strategy.sustain_seconds
        timer_key = f"{strategy.id}:{m.yes_token_id}"
        t_snap = timer.record(
            timer_key,
            now_ts=now_ts,
            passed=cond_passed,
            sustain_seconds=eff_sustain,
            required_ratio=strategy.duty_cycle_ratio,
        )

        intent: OrderIntent | None = None
        if t_snap.status == "TRIGGERED":
            order_kind = (
                ("LIMIT_GTD" if strategy.limit_timeout_seconds > 0 else "LIMIT_GTC")
                if is_maker
                else ("MARKET_FOK" if strategy.taker_order_type == "FOK" else "MARKET_IOC")
            )
            bucket_slot = int(now_ts // max(60, strategy.sustain_seconds or 60))
            intent = OrderIntent(
                idempotency_key=f"{strategy.id}:{m.yes_token_id}:BUY:{bucket_slot}",
                strategy_id=strategy.id,
                strategy_type=strategy.strategy_type,
                city=station.city,
                station_local_date=truth.target_date.isoformat(),
                event_id=event.event_id,
                condition_id=m.condition_id,
                market_id=m.market_id,
                market_question=m.question,
                bucket_label=m.bound.label,
                token_id=m.yes_token_id,
                counter_token_id=m.no_token_id,
                outcome="YES",
                side="BUY",
                order_kind=order_kind,
                limit_price=fill_price,
                amount_usdc=strategy.order_amount_usdc,
                shares=shares,
                tick_size=m.tick_size,
                min_order_size=m.min_order_size,
                neg_risk=event.neg_risk,
                post_only=strategy.post_only if is_maker else False,
                local_timeout_seconds=strategy.limit_timeout_seconds if is_maker else 0,
                reason=f"{strategy.name} ({s_state}, NetEV={net_ev:.4f})",
                created_ts=now_ts,
            )

        results.append(
            CandidateEvaluation(
                strategy_id=strategy.id,
                strategy_name=strategy.name,
                strategy_type=strategy.strategy_type,
                city=station.city,
                event_id=event.event_id,
                market_id=m.market_id,
                token_id=m.yes_token_id,
                bucket_label=m.bound.label,
                outcome="YES",
                tradability=event.verification.tradability,
                settlement_state=s_state,
                best_bid=top.best_bid,
                best_ask=top.best_ask,
                spread=top.spread,
                ask_depth_usdc=top.ask_depth_usdc,
                net_ev_per_usdc=net_ev,
                peak_passed=effective_peak_ok,
                peak_reasons=tuple(peak_reasons),
                timer=t_snap,
                intent=intent,
            )
        )

    return results
