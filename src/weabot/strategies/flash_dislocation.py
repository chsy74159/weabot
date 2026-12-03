"""Flash Dislocation strategy consuming real L2 top-of-book with strict upper/lower bound checks."""

from __future__ import annotations

from collections import deque
from dataclasses import dataclass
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
from .models import StrategyConfig


@dataclass(frozen=True)
class PricePoint:
    ts: float
    best_ask: Decimal


class FlashDislocationEvaluator:
    """Detects L2 ask dislocations and verifies settlement-physics safety before BUY_NO / BUY_YES."""

    def __init__(self) -> None:
        self._ask_history: dict[str, deque[PricePoint]] = {}

    def reset(self) -> None:
        self._ask_history.clear()

    def _record_ask(self, token_id: str, best_ask: Decimal, now_ts: float, window: float) -> Decimal:
        q = self._ask_history.setdefault(token_id, deque())
        q.append(PricePoint(ts=now_ts, best_ask=best_ask))
        cutoff = now_ts - window
        while q and q[0].ts < cutoff:
            q.popleft()
        if not q:
            return Decimal("0")
        peak_ask = max(p.best_ask for p in q)
        return peak_ask - best_ask

    def evaluate(
        self,
        *,
        strategy: StrategyConfig,
        event: WeatherEventSpec,
        truth: StationDailyTruth,
        forecast: Sequence[HourlyForecastPoint],
        book_hub: OrderBookHub,
        now_ts: float,
        hard_min_peak_minute_override: int | None = None,
    ) -> list[OrderIntent]:
        if strategy.strategy_type != "flash_dislocation":
            return []
        if not strategy.enabled or not event.is_tradable or event.verification.station is None:
            return []
        if not truth.is_fresh:
            return []

        station = event.verification.station
        intents: list[OrderIntent] = []

        for m in event.markets:
            if m.closed or not m.accepting_orders or m.resolved:
                continue

            s_state = evaluate_bucket_settlement_state(m.bound, truth, event.category)

            # 1. BUY_NO on mathematically ELIMINATED buckets
            if strategy.flash_target_side in ("BUY_NO", "BOTH") and s_state == "ELIMINATED":
                no_top = book_hub.top_of_book(m.no_token_id)
                if no_top and no_top.best_ask is not None and no_top.spread is not None:
                    fill_p = quantize_price_to_tick(no_top.best_ask, m.tick_size)
                    if (
                        strategy.min_price <= fill_p <= strategy.max_price
                        and no_top.spread <= strategy.max_spread
                        and no_top.ask_depth_usdc >= strategy.min_ask_depth_usdc
                    ):
                        net_ev = m.fee_schedule.net_ev_per_usdc(
                            win_prob=Decimal("0.998"),
                            fill_price=fill_p,
                            is_maker=False,
                        )
                        shares = quantize_shares(strategy.order_amount_usdc, fill_p)
                        if net_ev >= strategy.min_net_ev_per_usdc and shares >= m.min_order_size:
                            slot = int(now_ts // 60)
                            intents.append(
                                OrderIntent(
                                    idempotency_key=f"{strategy.id}:{m.no_token_id}:FLASH_NO:{slot}",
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
                                    order_kind="MARKET_IOC",
                                    limit_price=fill_p,
                                    amount_usdc=strategy.order_amount_usdc,
                                    shares=shares,
                                    tick_size=m.tick_size,
                                    min_order_size=m.min_order_size,
                                    neg_risk=event.neg_risk,
                                    post_only=False,
                                    reason=f"Flash BUY_NO: bucket {m.bound.label} mathematically ELIMINATED",
                                    created_ts=now_ts,
                                )
                            )

            # 2. BUY_YES ("golden fake drop"): MUST verify bucket upper bound is NOT breached!
            if strategy.flash_target_side in ("BUY_YES", "BOTH"):
                yes_top = book_hub.top_of_book(m.yes_token_id)
                if yes_top is None or yes_top.best_ask is None or yes_top.spread is None:
                    continue
                drop = self._record_ask(
                    m.yes_token_id,
                    yes_top.best_ask,
                    now_ts,
                    strategy.flash_window_seconds,
                )
                if drop < strategy.flash_drop_threshold:
                    continue

                if s_state in ("ELIMINATED", "QUANTIZATION_AMBIGUOUS"):
                    continue

                # Non-open-top middle buckets must pass full physical peak gate & currently contain daily extreme
                is_safe_yes = False
                if s_state == "LOCKED_WIN":
                    is_safe_yes = True
                elif event.category == "highest" and truth.max_lower_bound is not None:
                    if m.bound.contains(truth.max_lower_bound):
                        peak = evaluate_peak_pass(
                            station=station,
                            truth=truth,
                            forecast=forecast,
                            now_ts=now_ts,
                            category="highest",
                            target_bound=m.bound,
                            hard_min_peak_minute_override=hard_min_peak_minute_override,
                        )
                        is_safe_yes = peak.passed

                if not is_safe_yes:
                    continue

                fill_p = quantize_price_to_tick(yes_top.best_ask, m.tick_size)
                if (
                    strategy.min_price <= fill_p <= strategy.max_price
                    and yes_top.spread <= strategy.max_spread
                    and yes_top.ask_depth_usdc >= strategy.min_ask_depth_usdc
                ):
                    net_ev = m.fee_schedule.net_ev_per_usdc(
                        win_prob=Decimal("0.985"),
                        fill_price=fill_p,
                        is_maker=False,
                    )
                    shares = quantize_shares(strategy.order_amount_usdc, fill_p)
                    if net_ev >= strategy.min_net_ev_per_usdc and shares >= m.min_order_size:
                        slot = int(now_ts // 60)
                        intents.append(
                            OrderIntent(
                                idempotency_key=f"{strategy.id}:{m.yes_token_id}:FLASH_YES:{slot}",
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
                                order_kind="MARKET_IOC",
                                limit_price=fill_p,
                                amount_usdc=strategy.order_amount_usdc,
                                shares=shares,
                                tick_size=m.tick_size,
                                min_order_size=m.min_order_size,
                                neg_risk=event.neg_risk,
                                post_only=False,
                                reason=f"Flash BUY_YES fake-drop ({drop:.3f}) verified safe ({s_state})",
                                created_ts=now_ts,
                            )
                        )

        return intents
