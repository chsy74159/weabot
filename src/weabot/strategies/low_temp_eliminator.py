"""Elimination-tier Buy NO strategy aligned with original Weatherbot (supports BOTH highest & lowest)."""

from __future__ import annotations

from dataclasses import replace
from datetime import datetime
from decimal import Decimal
from typing import Literal, Sequence
from zoneinfo import ZoneInfo

from ..config import RuntimeSettings
from ..domain.models import WeatherEventSpec
from ..domain.oracle import (
    HourlyForecastPoint,
    StationDailyTruth,
    evaluate_bucket_settlement_state,
)
from ..domain.orderbook import OrderBookHub
from ..domain.orders import OrderIntent, quantize_price_to_tick
from ..domain.weather_risk import (
    CityWeatherSummary,
    build_city_weather_summary,
    check_peak_condition,
    check_trough_condition,
    evaluate_high_no_tier_dead,
    evaluate_low_no_tier_dead,
    evaluate_weather_risk_gate,
    pick_elimination_tier,
)
from .duty_timer import DebounceSustainTimer, RollingDutyCycleTimer
from .models import StrategyConfig
from .tail_harvester import CandidateEvaluation, check_bid_solidity, compute_order_sizing

_ONE = Decimal("1")


def evaluate_low_temp_eliminator(
    *,
    strategy: StrategyConfig,
    event: WeatherEventSpec,
    truth: StationDailyTruth,
    forecast: Sequence[HourlyForecastPoint],
    book_hub: OrderBookHub,
    timer: DebounceSustainTimer | RollingDutyCycleTimer,
    now_ts: float,
    settings: RuntimeSettings | None = None,
    weather_summary: CityWeatherSummary | None = None,
    ai_decision: Literal["PASS", "MELTDOWN"] | None = None,
    hard_min_peak_minute_override: int | None = None,
    hard_min_trough_minute_override: int | None = None,
) -> list[CandidateEvaluation]:
    """Original Weatherbot lowest_temp_no: buys NO on the single elimination tier.

    - Highest markets: lowest open temperature bucket (open_ladder[0])
    - Lowest markets: highest open temperature bucket (open_ladder[-1])
    """
    if strategy.strategy_type != "low_temp_no":
        return []
    if not strategy.enabled or not event.is_tradable or event.verification.station is None:
        return []
    if strategy.market_category != "both" and strategy.market_category != event.category:
        return []

    station = event.verification.station
    eff_settings = settings or RuntimeSettings()
    city_ov = eff_settings.city_overrides.get(station.city)
    if (city_ov is not None and not city_ov.enabled) or (station.city in strategy.disabled_cities):
        return []

    elim_market = pick_elimination_tier(event.markets, event.category)
    if elim_market is None:
        return []
    live_tick = book_hub.get_tick_size(elim_market.no_token_id) or book_hub.get_tick_size(
        elim_market.yes_token_id
    )
    if live_tick is not None and live_tick > Decimal("0") and live_tick != elim_market.tick_size:
        elim_market = replace(elim_market, tick_size=live_tick)

    tz = ZoneInfo(station.tz_name)
    local_dt = datetime.fromtimestamp(now_ts, tz=tz)

    summary = weather_summary or build_city_weather_summary(
        station=station,
        forecast=forecast,
        target_date=event.target_date,
        now_ts=now_ts,
        peak_tolerance_deg=eff_settings.peak_tolerance_deg,
        trough_tolerance_deg=eff_settings.trough_tolerance_deg,
        prob_threshold=(
            eff_settings.weather_risk_prob_threshold
            if event.category == "highest"
            else eff_settings.low_weather_risk_prob_threshold
        ),
    )

    peak_hour_cfg = (
        city_ov.peak_hour
        if (city_ov is not None and city_ov.peak_hour is not None)
        else (
            hard_min_peak_minute_override // 60
            if hard_min_peak_minute_override is not None
            else eff_settings.peak_default_hour
        )
    )
    trough_hour_cfg = (
        city_ov.trough_hour
        if (city_ov is not None and city_ov.trough_hour is not None)
        else (
            hard_min_trough_minute_override // 60
            if hard_min_trough_minute_override is not None
            else eff_settings.trough_default_hour
        )
    )

    # Original lowest_temp_no inspects YES book (min_price..max_price = 0.001..0.10) and derives NO ask = 1 - yes_bid
    yes_top = book_hub.top_of_book(elim_market.yes_token_id)
    no_top = book_hub.top_of_book(elim_market.no_token_id)
    if yes_top is None or yes_top.best_ask is None or yes_top.best_bid is None or yes_top.spread is None:
        return []

    s_state = evaluate_bucket_settlement_state(elim_market.bound, truth, event.category)
    reasons: list[str] = []

    cond_book_fresh = not (yes_top.updated_ts > 0 and (now_ts - yes_top.updated_ts) > 120.0)
    if not cond_book_fresh:
        reasons.append("订单簿行情已过期")

    un_eliminable = (
        s_state == "LOCKED_WIN"
        or (event.category == "highest" and elim_market.bound.hi_int is None)
        or (event.category == "lowest" and elim_market.bound.lo_int is None)
    )
    cond_not_locked_win = not un_eliminable
    no_locked = s_state == "ELIMINATED" and truth.is_fresh and not un_eliminable

    # 1. Time / elimination condition
    if un_eliminable:
        cond_peak, peak_msg = False, "排除档已数学锁胜 (LOCKED_WIN) 或无淘汰边界，严禁买入 NO"
    elif no_locked:
        cond_peak, peak_msg = True, "METAR 实测已淘汰该排除档，NO 确认锁定"
    elif event.category == "highest":
        if truth.is_fresh and truth.obs_count > 0:
            cond_peak, peak_msg = False, f"METAR 实测最高温尚未淘汰该高温排除档 ({s_state})"
        else:
            tier_dead = evaluate_high_no_tier_dead(target_market=elim_market, summary=summary)
            if tier_dead is False:
                cond_peak, peak_msg = False, "高温排除档实测最高温尚未突破上界"
            elif tier_dead is True:
                is_high_period = (
                    11 <= summary.local_hour <= 22
                    or summary.local_hour >= max(0, peak_hour_cfg - 3)
                    or local_dt.date() > event.target_date
                )
                cond_peak, peak_msg = check_peak_condition(
                    summary=summary,
                    local_date=local_dt.date(),
                    mode=eff_settings.peak_check_mode,
                    peak_hour=peak_hour_cfg,
                    is_lowest_temp_tier=True,
                    is_high_temp_period=is_high_period,
                )
            else:
                cond_peak, peak_msg = check_peak_condition(
                    summary=summary,
                    local_date=local_dt.date(),
                    mode=eff_settings.peak_check_mode,
                    peak_hour=peak_hour_cfg,
                )
    else:
        if truth.is_fresh and truth.obs_count > 0:
            cond_peak, peak_msg = False, f"METAR 实测最低温尚未淘汰该低温排除档 ({s_state})"
        else:
            tier_dead = evaluate_low_no_tier_dead(target_market=elim_market, summary=summary)
            if tier_dead is True:
                cond_peak, peak_msg = True, "低温排除档实测最低温已击穿下界，NO 确认安全"
            elif tier_dead is False:
                cond_peak, peak_msg = False, "低温排除档实测最低温尚未击穿下界"
            else:
                cond_peak, peak_msg = check_trough_condition(
                    summary=summary,
                    local_date=local_dt.date(),
                    mode=eff_settings.trough_check_mode,
                    trough_hour=trough_hour_cfg,
                )

    if not cond_peak:
        reasons.append(peak_msg)

    # Optional METAR hard gate (for BUY_NO: require verified fresh METAR elimination, never BUY_YES peak_pass)
    if eff_settings.metar_hard_gate_enabled and not no_locked:
        cond_peak = False
        if truth.obs_count == 0 or not truth.is_fresh:
            reasons.append("METAR 实测硬门控已开启，但站点实测缺失或过期")
        elif s_state == "QUANTIZATION_AMBIGUOUS":
            reasons.append("METAR 实测处于量化模糊区间 (QUANTIZATION_AMBIGUOUS)，硬门控拦截 BUY_NO")
        else:
            reasons.append(f"METAR 实测硬门控要求排除档已被实测淘汰 (当前={s_state})，拦截 BUY_NO")

    # 2. Weather risk gate (respects weather_risk_restrict_no / low_weather_risk_restrict_no)
    weather_gate = evaluate_weather_risk_gate(
        summary=summary,
        category=event.category,
        settings=eff_settings,
        strategy_weather_risk_enabled=strategy.weather_risk_enabled,
        is_no=True,
        peak_hour_override=peak_hour_cfg,
        trough_hour_override=trough_hour_cfg,
        ai_decision=ai_decision,
    )
    cond_weather_ok = weather_gate.can_trade
    if not cond_weather_ok:
        reasons.append(weather_gate.reason)

    # 3. Price & spread checks (original YES ask 0.001..0.10 + implied NO ask <= no_max_price)
    no_ask = (
        no_top.best_ask
        if (no_top is not None and no_top.best_ask is not None)
        else (_ONE - yes_top.best_bid)
    )
    no_ask = quantize_price_to_tick(no_ask, elim_market.tick_size)

    bid_ok = (
        (yes_top.best_bid >= strategy.min_bid_price)
        if strategy.min_bid_price_enabled
        else (yes_top.best_bid > Decimal("0"))
    )
    cond_price = (
        strategy.min_price <= yes_top.best_ask <= strategy.max_price
        and yes_top.best_ask < Decimal("0.50")
        and no_ask >= Decimal("0.50")
        and bid_ok
        and no_ask <= strategy.no_max_price
    )
    if not cond_price:
        reasons.append(
            f"YES卖一={yes_top.best_ask:.3f} (区间[{strategy.min_price},{strategy.max_price}], 需<0.50) 或 NO买价={no_ask:.3f} (需>=0.50且<={strategy.no_max_price})"
        )

    cond_spread = strategy.min_spread <= yes_top.spread <= strategy.max_spread
    if not cond_spread:
        reasons.append(f"点差 {yes_top.spread:.4f} 超出 [{strategy.min_spread}, {strategy.max_spread}]")

    # 4. Liquidity (strictly USDC depth, never raw shares)
    no_depth_usdc = (yes_top.best_bid_size * (_ONE - yes_top.best_bid)).quantize(Decimal("0.01"))
    no_book_depth = no_top.ask_depth_usdc if no_top is not None else Decimal("0")
    effective_depth = max(yes_top.bid_depth_usdc, no_depth_usdc, no_book_depth)
    cond_solid, solid_msg = check_bid_solidity(strategy, yes_top)
    cond_liquidity = effective_depth >= strategy.min_ask_depth_usdc and cond_solid
    if effective_depth < strategy.min_ask_depth_usdc:
        reasons.append(f"NO 有效深度 ${effective_depth:.1f} < ${strategy.min_ask_depth_usdc}")
    if not cond_solid:
        reasons.append(solid_msg)

    live_max_p = min(
        strategy.no_max_price,
        min(_ONE, quantize_price_to_tick(no_ask + eff_settings.max_slippage, elim_market.tick_size)),
    )

    # 5. Optional Net EV
    win_prob = Decimal("0.998") if s_state == "ELIMINATED" else Decimal("0.992")
    net_ev = elim_market.fee_schedule.net_ev_per_usdc(
        win_prob=win_prob,
        fill_price=live_max_p,
        is_maker=False,
    )
    cond_ev = (
        True
        if strategy.min_net_ev_per_usdc <= Decimal("0")
        else (net_ev >= strategy.min_net_ev_per_usdc)
    )
    if not cond_ev:
        reasons.append(f"NO 费后净 EV {net_ev:.4f} < {strategy.min_net_ev_per_usdc}")

    weather_cap = weather_gate.max_amount_usdc if weather_gate.should_limit else None
    order_amount, shares = compute_order_sizing(strategy, live_max_p, max_usdc_cap=weather_cap)
    cond_min_shares = shares >= elim_market.min_order_size and order_amount >= Decimal("1")
    if not cond_min_shares:
        reasons.append(f"下单份额 {shares} < 最小要求 {elim_market.min_order_size}")

    cond_passed = (
        cond_book_fresh
        and cond_not_locked_win
        and cond_peak
        and cond_weather_ok
        and cond_price
        and cond_spread
        and cond_liquidity
        and cond_ev
        and cond_min_shares
    )

    eff_sustain = (
        0
        if (eff_settings.metar_hard_gate_enabled and no_locked)
        else strategy.sustain_seconds
    )
    t_snap = timer.record(
        f"{strategy.id}:{elim_market.no_token_id}",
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
            idempotency_key=f"{strategy.id}:{elim_market.no_token_id}:BUY:{slot}",
            strategy_id=strategy.id,
            strategy_type=strategy.strategy_type,
            strategy_name=strategy.name,
            city=station.city,
            station_local_date=event.target_date.isoformat(),
            event_id=event.event_id,
            condition_id=elim_market.condition_id,
            market_id=elim_market.market_id,
            market_question=elim_market.question,
            bucket_label=elim_market.bound.label,
            token_id=elim_market.no_token_id,
            counter_token_id=elim_market.yes_token_id,
            outcome="NO",
            side="BUY",
            order_kind=order_kind,
            limit_price=live_max_p,
            amount_usdc=order_amount,
            shares=shares,
            tick_size=elim_market.tick_size,
            min_order_size=elim_market.min_order_size,
            neg_risk=event.neg_risk,
            post_only=False,
            reason=f"{strategy.name} (排除档买NO {event.category}, NO价={no_ask:.3f})",
            created_ts=now_ts,
        )

    return [
        CandidateEvaluation(
            strategy_id=strategy.id,
            strategy_name=strategy.name,
            strategy_type=strategy.strategy_type,
            city=station.city,
            event_id=event.event_id,
            market_id=elim_market.market_id,
            token_id=elim_market.no_token_id,
            bucket_label=elim_market.bound.label,
            outcome="NO",
            tradability=event.verification.tradability,
            settlement_state=s_state,
            best_bid=yes_top.best_bid,
            best_ask=no_ask,
            spread=yes_top.spread,
            ask_depth_usdc=effective_depth,
            net_ev_per_usdc=net_ev,
            peak_passed=cond_peak and cond_weather_ok,
            peak_reasons=tuple(reasons) if reasons else ("排除档买 NO 条件全部满足",),
            timer=t_snap,
            intent=intent,
            conditions={
                "city": True,
                "peak": cond_peak,
                "price": cond_price,
                "spread": cond_spread,
                "liquidity": cond_liquidity,
                "weather_risk": cond_weather_ok,
                "temp_ok": cond_not_locked_win,
            },
        )
    ]
