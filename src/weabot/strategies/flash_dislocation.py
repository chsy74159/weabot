"""Flash Dislocation strategy consuming real L2 top-of-book with strict upper/lower bound checks."""

from __future__ import annotations

from collections import deque
from dataclasses import dataclass
from decimal import Decimal
from typing import Literal, Sequence

from ..domain.models import MarketOutcomeSpec, WeatherEventSpec
from ..domain.oracle import (
    HourlyForecastPoint,
    StationDailyTruth,
    evaluate_bucket_settlement_state,
    evaluate_peak_pass,
)
from ..domain.orderbook import BinaryTopOfBook, OrderBookHub
from ..domain.orders import OrderIntent, quantize_price_to_tick
from .models import StrategyConfig
from .tail_harvester import compute_order_sizing


@dataclass(frozen=True)
class PricePoint:
    ts: float
    best_ask: Decimal


class FlashDislocationEvaluator:
    """Detects L2 ask dislocations and verifies settlement-physics safety before BUY_NO / BUY_YES."""

    _MAX_ASK_HISTORY_TOKENS = 2000

    def __init__(self) -> None:
        self._ask_history: dict[str, deque[PricePoint]] = {}

    def reset(self) -> None:
        self._ask_history.clear()

    def prune_tokens(self, active_tokens: set[str]) -> int:
        """Remove tracked ask history for tokens no longer in active_tokens."""
        stale = [tok for tok in self._ask_history if tok not in active_tokens]
        for tok in stale:
            self._ask_history.pop(tok, None)
        return len(stale)

    def _record_ask(self, token_id: str, best_ask: Decimal, now_ts: float, window: float) -> Decimal:
        q = self._ask_history.pop(token_id, None)
        if q is None:
            q = deque()
        self._ask_history[token_id] = q
        while len(self._ask_history) > self._MAX_ASK_HISTORY_TOKENS:
            oldest_tok = next(iter(self._ask_history))
            self._ask_history.pop(oldest_tok, None)

        q.append(PricePoint(ts=now_ts, best_ask=best_ask))
        cutoff = now_ts - window
        while q and q[0].ts < cutoff:
            q.popleft()
        if not q:
            return Decimal("0")
        peak_ask = max(p.best_ask for p in q)
        return peak_ask - best_ask

    def _maybe_build_intent(
        self,
        *,
        strategy: StrategyConfig,
        event: WeatherEventSpec,
        market: MarketOutcomeSpec,
        city: str,
        target_date_str: str,
        top: BinaryTopOfBook | None,
        outcome: Literal["YES", "NO"],
        win_prob: Decimal,
        key_tag: str,
        reason: str,
        now_ts: float,
    ) -> OrderIntent | None:
        if top is None or top.best_ask is None or top.spread is None:
            return None
        fill_p = quantize_price_to_tick(top.best_ask, market.tick_size)
        if not (
            strategy.min_price <= fill_p <= strategy.max_price
            and top.spread <= strategy.max_spread
            and top.ask_depth_usdc >= strategy.min_ask_depth_usdc
        ):
            return None
        net_ev = market.fee_schedule.net_ev_per_usdc(
            win_prob=win_prob,
            fill_price=fill_p,
            is_maker=False,
        )
        ev_ok = (
            strategy.min_net_ev_per_usdc <= Decimal("0")
            or net_ev >= strategy.min_net_ev_per_usdc
        )
        if not ev_ok:
            return None
        order_amount, shares = compute_order_sizing(strategy, fill_p)
        if shares < market.min_order_size or order_amount <= Decimal("0"):
            return None
        token_id = market.yes_token_id if outcome == "YES" else market.no_token_id
        counter_id = market.no_token_id if outcome == "YES" else market.yes_token_id
        order_kind = "MARKET_FOK" if strategy.taker_order_type == "FOK" else "MARKET_IOC"
        slot = int(now_ts // 60)
        return OrderIntent(
            idempotency_key=f"{strategy.id}:{token_id}:{key_tag}:{slot}",
            strategy_id=strategy.id,
            strategy_type=strategy.strategy_type,
            strategy_name=strategy.name,
            city=city,
            station_local_date=target_date_str,
            event_id=event.event_id,
            condition_id=market.condition_id,
            market_id=market.market_id,
            market_question=market.question,
            bucket_label=market.bound.label,
            token_id=token_id,
            counter_token_id=counter_id,
            outcome=outcome,
            side="BUY",
            order_kind=order_kind,
            limit_price=fill_p,
            amount_usdc=order_amount,
            shares=shares,
            tick_size=market.tick_size,
            min_order_size=market.min_order_size,
            neg_risk=event.neg_risk,
            post_only=False,
            reason=reason,
            created_ts=now_ts,
        )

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
        if strategy.market_category != "both" and strategy.market_category != event.category:
            return []
        station = event.verification.station
        if station.city in strategy.disabled_cities:
            return []
        if not truth.is_fresh:
            return []

        target_date_str = truth.target_date.isoformat()
        intents: list[OrderIntent] = []

        for m in event.markets:
            if m.closed or not m.accepting_orders or m.resolved:
                continue

            s_state = evaluate_bucket_settlement_state(m.bound, truth, event.category)

            # 1. BUY_NO on mathematically ELIMINATED buckets
            if strategy.flash_target_side in ("BUY_NO", "BOTH") and s_state == "ELIMINATED":
                no_intent = self._maybe_build_intent(
                    strategy=strategy,
                    event=event,
                    market=m,
                    city=station.city,
                    target_date_str=target_date_str,
                    top=book_hub.top_of_book(m.no_token_id),
                    outcome="NO",
                    win_prob=Decimal("0.998"),
                    key_tag="FLASH_NO",
                    reason=f"Flash BUY_NO: bucket {m.bound.label} mathematically ELIMINATED",
                    now_ts=now_ts,
                )
                if no_intent is not None:
                    intents.append(no_intent)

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

                yes_intent = self._maybe_build_intent(
                    strategy=strategy,
                    event=event,
                    market=m,
                    city=station.city,
                    target_date_str=target_date_str,
                    top=yes_top,
                    outcome="YES",
                    win_prob=Decimal("0.985"),
                    key_tag="FLASH_YES",
                    reason=f"Flash BUY_YES fake-drop ({drop:.3f}) verified safe ({s_state})",
                    now_ts=now_ts,
                )
                if yes_intent is not None:
                    intents.append(yes_intent)

        return intents
