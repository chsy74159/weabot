"""Position Guardian: emergency stop-loss exit and 0.998 binary-mirrored capital reflow."""

from __future__ import annotations

from decimal import Decimal

from ..config import RuntimeSettings
from ..domain.models import MarketOutcomeSpec, OpenPositionView, WeatherEventSpec
from ..domain.oracle import MarketCategory, StationDailyTruth, evaluate_bucket_settlement_state
from ..domain.orderbook import OrderBookHub
from ..domain.orders import OrderIntent, quantize_price_to_tick
from ..domain.partition import BucketBound
from ..domain.units import TempUnit, f_to_c_exact

_MIN_SELLABLE_SHARES = Decimal("0.01")
_MIN_RIVAL_BID_DEPTH_USDC = Decimal("5")
_MIN_DRAWDOWN_ASK_DEPTH_USDC = Decimal("5")
GUARDIAN_MAX_BOOK_AGE_SECONDS = 120.0
_MAX_RIVAL_BOOK_AGE_SECONDS = GUARDIAN_MAX_BOOK_AGE_SECONDS


def _bound_in_celsius(bound_val: Decimal, unit: TempUnit) -> Decimal:
    return bound_val if unit == "C" else f_to_c_exact(bound_val)


def check_guardian_thermal_slope_breach(
    *,
    bound: BucketBound,
    truth: StationDailyTruth | None,
    category: MarketCategory,
    temp_buffer_c: Decimal,
) -> tuple[bool, str]:
    """Return (breached, reason) when fresh METAR temperature is actively trending into YES bucket boundary."""
    if (
        truth is None
        or truth.obs_count == 0
        or not truth.is_fresh
        or truth.latest_reading is None
        or truth.previous_reading is None
    ):
        return False, ""

    if (
        category == "highest"
        and bound.hi_int is not None
        and truth.latest_reading.temp_c > truth.previous_reading.temp_c
    ):
        boundary_c = _bound_in_celsius(Decimal(bound.hi_int) + Decimal("0.5"), truth.unit)
        if truth.latest_reading.temp_c >= boundary_c - temp_buffer_c:
            return (
                True,
                f"Stop-loss: station temp {truth.latest_reading.temp_c}°C rising into "
                f"upper boundary {bound.label}",
            )

    if (
        category == "lowest"
        and bound.lo_int is not None
        and truth.latest_reading.temp_c < truth.previous_reading.temp_c
    ):
        boundary_c = _bound_in_celsius(Decimal(bound.lo_int) - Decimal("0.5"), truth.unit)
        if truth.latest_reading.temp_c <= boundary_c + temp_buffer_c:
            return (
                True,
                f"Stop-loss: station temp {truth.latest_reading.temp_c}°C falling into "
                f"lower boundary {bound.label}",
            )

    return False, ""


def evaluate_position_guardian(
    *,
    positions: list[OpenPositionView],
    events_by_id: dict[str, WeatherEventSpec],
    truths_by_event: dict[str, StationDailyTruth],
    book_hub: OrderBookHub,
    settings: RuntimeSettings,
    now_ts: float,
    excluded_strategy_ids: set[str] | None = None,
) -> list[OrderIntent]:
    """Emit SELL IOC intents for stop-loss breaches or high-bid capital reflow."""
    if not settings.guardian_enabled and not settings.reflow_enabled:
        return []

    intents: list[OrderIntent] = []
    for pos in positions:
        if pos.shares < _MIN_SELLABLE_SHARES:
            continue
        event = events_by_id.get(pos.event_id)
        if event is None:
            continue
        market: MarketOutcomeSpec | None = next(
            (m for m in event.markets if m.market_id == pos.market_id), None
        )
        if market is None or market.resolved or market.closed or not market.accepting_orders:
            continue
        if pos.shares < max(market.min_order_size, _MIN_SELLABLE_SHARES):
            continue

        top = book_hub.top_of_book(pos.token_id)
        if top is None or top.best_bid is None:
            continue

        truth = truths_by_event.get(pos.event_id)
        exit_reason: str | None = None
        is_stop_loss = False
        is_excluded = bool(excluded_strategy_ids and pos.strategy_id in excluded_strategy_ids)

        if settings.guardian_enabled and not is_excluded:
            is_locked_win = False
            if truth is not None and truth.obs_count > 0:
                s_state = evaluate_bucket_settlement_state(market.bound, truth, event.category)
                if truth.is_fresh and (
                    (pos.outcome == "YES" and s_state == "LOCKED_WIN")
                    or (pos.outcome == "NO" and s_state == "ELIMINATED")
                ):
                    is_locked_win = True
                elif pos.outcome == "YES" and s_state == "ELIMINATED":
                    exit_reason = f"Stop-loss: YES bucket {market.bound.label} mathematically ELIMINATED"
                    is_stop_loss = True
                elif pos.outcome == "NO" and s_state == "LOCKED_WIN":
                    exit_reason = f"Stop-loss: NO bucket {market.bound.label} invalidated (YES LOCKED_WIN)"
                    is_stop_loss = True
                elif pos.outcome == "YES":
                    slope_breached, slope_reason = check_guardian_thermal_slope_breach(
                        bound=market.bound,
                        truth=truth,
                        category=event.category,
                        temp_buffer_c=settings.stop_loss_temp_buffer_c,
                    )
                    if slope_breached:
                        exit_reason = slope_reason
                        is_stop_loss = True

            # Orderbook rival breakout or mark-to-market drawdown stop-loss
            if not is_stop_loss and not is_locked_win:
                if pos.outcome == "YES":
                    for other_m in event.markets:
                        if other_m.market_id == market.market_id:
                            continue
                        is_rival = (
                            (event.category == "highest" and other_m.bound.sort_key > market.bound.sort_key)
                            or (event.category == "lowest" and other_m.bound.sort_key < market.bound.sort_key)
                        )
                        if not is_rival:
                            continue
                        other_top = book_hub.top_of_book(other_m.yes_token_id)
                        if (
                            other_top
                            and other_top.best_bid is not None
                            and other_top.bid_depth_usdc >= _MIN_RIVAL_BID_DEPTH_USDC
                            and (
                                other_top.updated_ts == 0
                                or (now_ts - other_top.updated_ts) <= _MAX_RIVAL_BOOK_AGE_SECONDS
                            )
                            and other_top.best_bid >= settings.stop_loss_higher_bid_trigger
                        ):
                            exit_reason = (
                                f"Stop-loss: rival bucket {other_m.bound.label} bid "
                                f"{other_top.best_bid} >= {settings.stop_loss_higher_bid_trigger}"
                            )
                            is_stop_loss = True
                            break

            book_is_stale = (
                top.updated_ts > 0 and (now_ts - top.updated_ts) > _MAX_RIVAL_BOOK_AGE_SECONDS
            )
            if (
                not is_stop_loss
                and not is_locked_win
                and not book_is_stale
                and pos.avg_entry_price > Decimal("0")
            ):
                ratio_floor = pos.avg_entry_price * settings.stop_loss_price_ratio
                if (
                    top.best_ask is not None
                    and top.best_ask <= ratio_floor
                    and top.ask_depth_usdc >= _MIN_DRAWDOWN_ASK_DEPTH_USDC
                ):
                    exit_reason = (
                        f"Stop-loss: ask {top.best_ask} (depth ${top.ask_depth_usdc:.2f}) <= "
                        f"{settings.stop_loss_price_ratio} * entry {pos.avg_entry_price}"
                    )
                    is_stop_loss = True

        # Capital reflow take-profit (used in offline replay / unit tests; live runtime uses ReflowEngine)
        if exit_reason is None and settings.reflow_enabled:
            target_bid = settings.reflow_target_price
            if top.best_bid >= target_bid:
                exit_reason = f"Reflow take-profit: mirrored best_bid {top.best_bid} >= {target_bid}"

        if exit_reason is None:
            continue

        min_sell_p = quantize_price_to_tick(
            max(market.tick_size, top.best_bid * Decimal("0.92"))
            if is_stop_loss
            else settings.reflow_target_price,
            market.tick_size,
        )
        slot = int(now_ts // 15)
        kind_tag = "STOPLOSS" if is_stop_loss else "REFLOW"
        intents.append(
            OrderIntent(
                idempotency_key=f"guardian:{pos.position_id}:{kind_tag}:{slot}",
                strategy_id="position_guardian",
                strategy_type=kind_tag.lower(),
                strategy_name="持仓守护 (止损)" if is_stop_loss else "持仓守护 (回流)",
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
                limit_price=min_sell_p,
                amount_usdc=(pos.shares * top.best_bid).quantize(Decimal("0.01")),
                shares=pos.shares,
                tick_size=market.tick_size,
                min_order_size=market.min_order_size,
                neg_risk=event.neg_risk,
                post_only=False,
                reason=exit_reason,
                position_id=pos.position_id,
                created_ts=now_ts,
            )
        )

    return intents
