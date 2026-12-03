"""Low-temperature bucket elimination strategy (buys NO on mathematically dead low tiers)."""

from __future__ import annotations

from decimal import Decimal
from typing import Sequence

from ..domain.models import WeatherEventSpec
from ..domain.oracle import (
    HourlyForecastPoint,
    StationDailyTruth,
    evaluate_bucket_settlement_state,
    evaluate_peak_pass,
)
from ..domain.orderbook import OrderBookHub
from ..domain.orders import OrderIntent, quantize_price_to_tick, quantize_shares
from .duty_timer import RollingDutyCycleTimer
from .models import StrategyConfig
from .tail_harvester import CandidateEvaluation


def evaluate_low_temp_eliminator(
    *,
    strategy: StrategyConfig,
    event: WeatherEventSpec,
    truth: StationDailyTruth,
    forecast: Sequence[HourlyForecastPoint],
    book_hub: OrderBookHub,
    timer: RollingDutyCycleTimer,
    now_ts: float,
    hard_min_trough_minute_override: int | None = None,
) -> list[CandidateEvaluation]:
    """Buy NO on lowest-temperature buckets already eliminated by verified METAR min."""
    if strategy.strategy_type != "low_temp_no":
        return []
    if not strategy.enabled or not event.is_tradable or event.verification.station is None:
        return []
    if event.category != "lowest":
        return []

    station = event.verification.station
    results: list[CandidateEvaluation] = []

    for m in event.markets:
        if m.closed or not m.accepting_orders or m.resolved:
            continue

        top = book_hub.top_of_book(m.no_token_id)
        if top is None or top.best_ask is None or top.best_bid is None or top.spread is None:
            continue
        if top.best_ask < strategy.min_price - Decimal("0.08"):
            continue

        s_state = evaluate_bucket_settlement_state(m.bound, truth, "lowest")
        # For low_temp_no, ELIMINATED on YES means NO is 100% locked win!
        no_locked = s_state == "ELIMINATED" and truth.is_fresh

        if not no_locked:
            # Also allow post-trough elimination when daily min is safely below bucket lo_int
            trough_gate = evaluate_peak_pass(
                station=station,
                truth=truth,
                forecast=forecast,
                now_ts=now_ts,
                category="lowest",
                target_bound=m.bound,
                hard_min_trough_minute_override=hard_min_trough_minute_override,
            )
            gate_ok = (
                trough_gate.passed
                and truth.min_upper_bound is not None
                and m.bound.lo_int is not None
                and truth.min_upper_bound < m.bound.lo_int
            )
            gate_reasons = list(trough_gate.reasons)
        else:
            gate_ok = True
            gate_reasons = ["YES bucket ELIMINATED by observed station low; NO locked win"]

        fill_price = quantize_price_to_tick(top.best_ask, m.tick_size)
        price_ok = strategy.min_price <= fill_price <= strategy.max_price
        spread_ok = top.spread <= strategy.max_spread
        depth_ok = top.ask_depth_usdc >= strategy.min_ask_depth_usdc
        win_prob = Decimal("0.998") if no_locked else Decimal("0.99")
        net_ev = m.fee_schedule.net_ev_per_usdc(
            win_prob=win_prob,
            fill_price=fill_price,
            is_maker=False,
        )
        ev_ok = net_ev >= strategy.min_net_ev_per_usdc
        shares = quantize_shares(strategy.order_amount_usdc, fill_price)
        min_shares_ok = shares >= m.min_order_size

        cond_passed = gate_ok and price_ok and spread_ok and depth_ok and ev_ok and min_shares_ok
        eff_sustain = 0 if no_locked else strategy.sustain_seconds
        t_snap = timer.record(
            f"{strategy.id}:{m.no_token_id}",
            now_ts=now_ts,
            passed=cond_passed,
            sustain_seconds=eff_sustain,
            required_ratio=strategy.duty_cycle_ratio,
        )

        intent: OrderIntent | None = None
        if t_snap.status == "TRIGGERED":
            slot = int(now_ts // max(60, strategy.sustain_seconds or 60))
            order_kind = "MARKET_FOK" if strategy.taker_order_type == "FOK" else "MARKET_IOC"
            intent = OrderIntent(
                idempotency_key=f"{strategy.id}:{m.no_token_id}:BUY:{slot}",
                strategy_id=strategy.id,
                strategy_type=strategy.strategy_type,
                city=station.city,
                station_local_date=truth.target_date.isoformat(),
                event_id=event.event_id,
                condition_id=m.condition_id,
                market_id=m.market_id,
                market_question=m.question,
                bucket_label=m.bound.label,
                token_id=m.no_token_id,
                counter_token_id=m.yes_token_id,
                outcome="NO",
                side="BUY",
                order_kind=order_kind,
                limit_price=fill_price,
                amount_usdc=strategy.order_amount_usdc,
                shares=shares,
                tick_size=m.tick_size,
                min_order_size=m.min_order_size,
                neg_risk=event.neg_risk,
                post_only=False,
                reason=f"{strategy.name} (LowTemp NO {s_state}, NetEV={net_ev:.4f})",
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
                token_id=m.no_token_id,
                bucket_label=m.bound.label,
                outcome="NO",
                tradability=event.verification.tradability,
                settlement_state=s_state,
                best_bid=top.best_bid,
                best_ask=top.best_ask,
                spread=top.spread,
                ask_depth_usdc=top.ask_depth_usdc,
                net_ev_per_usdc=net_ev,
                peak_passed=gate_ok,
                peak_reasons=tuple(gate_reasons),
                timer=t_snap,
                intent=intent,
            )
        )

    return results
