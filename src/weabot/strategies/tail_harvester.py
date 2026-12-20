"""Tail Harvester strategy (market_taker & limit_maker) aligned with original Weatherbot."""

from __future__ import annotations

from dataclasses import dataclass, field, replace
from datetime import datetime
from decimal import Decimal
from typing import Literal, Sequence
from zoneinfo import ZoneInfo

from ..config import RuntimeSettings
from ..domain.models import MarketOutcomeSpec, WeatherEventSpec
from ..domain.oracle import (
    HourlyForecastPoint,
    PeakGateDecision,
    StationDailyTruth,
    evaluate_bucket_settlement_state,
    evaluate_peak_pass,
)
from ..domain.orderbook import BinaryTopOfBook, OrderBookHub
from ..domain.orders import OrderIntent, quantize_price_to_tick, quantize_shares
from ..domain.weather_risk import (
    LOWER_OR_HIGHER_BUCKET_BREAKOUT_BID,
    CityWeatherSummary,
    build_city_weather_summary,
    check_peak_condition,
    check_trough_condition,
    evaluate_high_temp_yes_breach,
    evaluate_low_temp_yes_breach,
    evaluate_weather_risk_gate,
    resolve_station_peak_hour,
)
from .duty_timer import DebounceSustainTimer, RollingDutyCycleTimer, TimerSnapshot
from .models import StrategyConfig
from .position_guardian import check_guardian_thermal_slope_breach


@dataclass(frozen=True)
class CandidateEvaluation:
    """Rich diagnostic snapshot for dashboard spotlight, markets table, and strategy telemetry."""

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
    conditions: dict[str, bool] = field(default_factory=dict)


def resolve_tick_step(strategy: StrategyConfig, market: MarketOutcomeSpec, top: BinaryTopOfBook) -> Decimal:
    """Match original Weatherbot tick_step_mode ('auto' | '0.001' | '0.01'), respecting market.tick_size."""
    min_tick = market.tick_size if market.tick_size > Decimal("0") else Decimal("0.001")
    if strategy.tick_step_mode == "0.001":
        return max(Decimal("0.001"), min_tick)
    if strategy.tick_step_mode == "0.01":
        return max(Decimal("0.01"), min_tick)
    # auto: inspect market tick_size & orderbook decimal precision
    if market.tick_size > Decimal("0"):
        return market.tick_size
    for px in (top.best_bid, top.best_ask):
        if px is not None:
            norm = px.normalize()
            exp = -norm.as_tuple().exponent if isinstance(norm.as_tuple().exponent, int) else 0
            if exp >= 3:
                return max(Decimal("0.001"), min_tick)
    return max(Decimal("0.001"), min_tick)


def compute_order_sizing(
    strategy: StrategyConfig,
    fill_price: Decimal,
    *,
    max_usdc_cap: Decimal | None = None,
) -> tuple[Decimal, Decimal]:
    """Compute (amount_usdc, shares) honoring usdc vs shares mode and optional cap."""
    if strategy.order_size_mode == "shares":
        shares = strategy.order_shares.quantize(Decimal("0.01"))
        amount = (shares * fill_price).quantize(Decimal("0.01"))
        if max_usdc_cap is not None and amount > max_usdc_cap:
            amount = max_usdc_cap.quantize(Decimal("0.01"))
            shares = quantize_shares(amount, fill_price)
        return amount, shares
    amount = strategy.order_amount_usdc
    if max_usdc_cap is not None and amount > max_usdc_cap:
        amount = max_usdc_cap.quantize(Decimal("0.01"))
    shares = quantize_shares(amount, fill_price)
    return amount, shares


def check_bid_solidity(strategy: StrategyConfig, top: BinaryTopOfBook) -> tuple[bool, str]:
    """Original Weatherbot 4-check optional Bid Solidity pre-check."""
    if not strategy.bid_solidity_enabled:
        return True, ""
    if top.best_bid is None or top.best_bid2 is None:
        return False, "买盘深度档位不足(缺少买二价)"
    bid_gap = top.best_bid - top.best_bid2
    if bid_gap > strategy.max_bid_gap:
        return False, f"买一买二价差 {bid_gap:.3f} > {strategy.max_bid_gap}"
    if top.best_bid2 < strategy.min_bid2_entry_price:
        return False, f"买二价 {top.best_bid2:.3f} < {strategy.min_bid2_entry_price}"
    total_depth = top.bid_depth_usdc + top.bid2_depth_usdc
    if total_depth < strategy.min_bid_total_depth_usdc:
        return False, f"买盘总深度 ${total_depth:.1f} < ${strategy.min_bid_total_depth_usdc}"
    if top.bids_count < strategy.min_bids_count:
        return False, f"买盘档位数 {top.bids_count} < {strategy.min_bids_count}"
    return True, ""


def compute_maker_limit_price(
    strategy: StrategyConfig,
    market: MarketOutcomeSpec,
    top: BinaryTopOfBook,
) -> tuple[Decimal | None, str]:
    """Original Weatherbot limit_maker penny-jump pricing with Strict Maker protection."""
    if top.best_bid is None or top.best_ask is None:
        return None, "缺少买卖一报价"
    if strategy.strict_maker and top.best_ask <= top.best_bid:
        return None, "买卖盘零点差或倒挂，严格挂单模式放弃防吃单"
    tick = resolve_tick_step(strategy, market, top)
    if market.tick_size > Decimal("0"):
        tick = max(tick, market.tick_size)
    mkt_tick = market.tick_size if market.tick_size > Decimal("0") else tick
    max_limit_q = quantize_price_to_tick(strategy.max_limit_price, mkt_tick)
    calc_price = quantize_price_to_tick(top.best_bid + tick, tick)

    used_passive_join = False
    if strategy.strict_maker and calc_price >= top.best_ask:
        safe_price = quantize_price_to_tick(top.best_ask - mkt_tick, mkt_tick)
        if safe_price >= top.best_bid and safe_price < top.best_ask:
            calc_price = safe_price
            used_passive_join = True
        else:
            return None, "买卖盘零点差或倒挂，严格挂单模式放弃防吃单"

    final_price = quantize_price_to_tick(
        min(calc_price, max_limit_q),
        mkt_tick if used_passive_join else tick,
    )
    if strategy.strict_maker and final_price >= top.best_ask:
        return None, "计算挂单价触及卖一价，严格挂单模式放弃防吃单"

    if final_price >= Decimal("1") or final_price <= Decimal("0.01"):
        return None, f"计算挂单价 {final_price} 超出有效范围"
    return final_price, ""


def evaluate_tail_harvester(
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
    """Evaluate tradable buckets for tail_market_taker / tail_limit_maker (original Weatherbot baseline)."""
    if strategy.strategy_type not in ("tail_market_taker", "tail_limit_maker"):
        return []
    if not strategy.enabled or not event.is_tradable or event.verification.station is None:
        return []
    if strategy.market_category != "both" and strategy.market_category != event.category:
        return []

    station = event.verification.station
    eff_settings = settings or RuntimeSettings()

    # City check
    city_ov = eff_settings.city_overrides.get(station.city)
    if (city_ov is not None and not city_ov.enabled) or (station.city in strategy.disabled_cities):
        return []

    is_maker = strategy.strategy_type == "tail_limit_maker"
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

    peak_hour_cfg = resolve_station_peak_hour(
        station=station,
        settings=eff_settings,
        hard_min_peak_minute_override=hard_min_peak_minute_override,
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

    # Best bid map for rival breakout detection
    best_bid_by_yes: dict[str, Decimal | None] = {}
    for m in event.markets:
        t_m = book_hub.top_of_book(m.yes_token_id)
        best_bid_by_yes[m.yes_token_id] = t_m.best_bid if t_m else None

    # Pre-evaluate weather risk gate (shared across buckets of same event)
    weather_gate = evaluate_weather_risk_gate(
        summary=summary,
        category=event.category,
        settings=eff_settings,
        strategy_weather_risk_enabled=strategy.weather_risk_enabled,
        is_no=False,
        peak_hour_override=peak_hour_cfg,
        trough_hour_override=trough_hour_cfg,
        ai_decision=ai_decision,
    )

    results: list[CandidateEvaluation] = []
    for raw_m in event.markets:
        if raw_m.closed or not raw_m.accepting_orders or raw_m.resolved:
            continue
        live_tick = book_hub.get_tick_size(raw_m.yes_token_id)
        m = (
            replace(raw_m, tick_size=live_tick)
            if (live_tick is not None and live_tick > Decimal("0") and live_tick != raw_m.tick_size)
            else raw_m
        )

        top = book_hub.top_of_book(m.yes_token_id)
        if top is None or top.best_ask is None or top.best_bid is None or top.spread is None:
            continue

        # Keep spotlight focused on relevant candidates
        timer_key = f"{strategy.id}:{m.yes_token_id}"
        ref_price = top.best_bid if is_maker else top.best_ask
        if ref_price < min(strategy.min_price, Decimal("0.85")) - Decimal("0.08"):
            timer.record(
                timer_key,
                now_ts=now_ts,
                passed=False,
                sustain_seconds=strategy.sustain_seconds,
                required_ratio=strategy.duty_cycle_ratio,
            )
            continue

        s_state = evaluate_bucket_settlement_state(m.bound, truth, event.category)
        reasons: list[str] = []

        cond_book_fresh = not (top.updated_ts > 0 and (now_ts - top.updated_ts) > 120.0)
        if not cond_book_fresh:
            reasons.append("订单簿行情已过期")

        # 1. Peak / Trough check (original 4-mode check by default)
        if event.category == "highest":
            cond_peak, peak_msg = check_peak_condition(
                summary=summary,
                local_date=local_dt.date(),
                mode=eff_settings.peak_check_mode,
                peak_hour=peak_hour_cfg,
            )
        else:
            cond_peak, peak_msg = check_trough_condition(
                summary=summary,
                local_date=local_dt.date(),
                mode=eff_settings.trough_check_mode,
                trough_hour=trough_hour_cfg,
            )
        if not cond_peak:
            reasons.append(peak_msg)

        # Optional Weabot 2.0 METAR Hard Gate (default OFF)
        if eff_settings.metar_hard_gate_enabled:
            metar_peak: PeakGateDecision = evaluate_peak_pass(
                station=station,
                truth=truth,
                forecast=forecast,
                now_ts=now_ts,
                category=event.category,
                target_bound=m.bound,
                hard_min_peak_minute_override=hard_min_peak_minute_override,
                hard_min_trough_minute_override=hard_min_trough_minute_override,
            )
            if not metar_peak.passed:
                cond_peak = False
                reasons.extend(metar_peak.reasons)
        elif eff_settings.metar_breach_guard_enabled:
            if s_state in ("ELIMINATED", "QUANTIZATION_AMBIGUOUS"):
                cond_peak = False
                reasons.append(f"METAR 实测防突破拦截 ({s_state})")

        # 2. Temperature breakthrough guard (original Weatherbot + authoritative METAR elimination veto)
        has_fresh_metar = (
            truth.is_fresh
            and truth.obs_count > 0
            and s_state != "QUANTIZATION_AMBIGUOUS"
        )
        eff_rival_bid = (
            min(LOWER_OR_HIGHER_BUCKET_BREAKOUT_BID, eff_settings.stop_loss_higher_bid_trigger)
            if eff_settings.guardian_enabled
            else LOWER_OR_HIGHER_BUCKET_BREAKOUT_BID
        )
        if s_state == "ELIMINATED":
            breached, breach_msg = True, "METAR 实测已数学淘汰该档位 (ELIMINATED)"
        elif s_state != "LOCKED_WIN":
            if event.category == "highest":
                breached, breach_msg = evaluate_high_temp_yes_breach(
                    target_market=m,
                    all_markets=event.markets,
                    best_bid_by_yes_token=best_bid_by_yes,
                    summary=summary,
                    has_fresh_metar=has_fresh_metar,
                    rival_breakout_bid=eff_rival_bid,
                )
            else:
                breached, breach_msg = evaluate_low_temp_yes_breach(
                    target_market=m,
                    all_markets=event.markets,
                    best_bid_by_yes_token=best_bid_by_yes,
                    summary=summary,
                    cold_front_guard=eff_settings.low_temp_cold_front_guard,
                    cold_front_margin_c=eff_settings.low_temp_cold_front_margin_deg,
                    has_fresh_metar=has_fresh_metar,
                    metar_min_lower_bound=truth.min_lower_bound,
                    metar_min_upper_bound=truth.min_upper_bound,
                    rival_breakout_bid=eff_rival_bid,
                )
            if not breached and eff_settings.guardian_enabled:
                breached, breach_msg = check_guardian_thermal_slope_breach(
                    bound=m.bound,
                    truth=truth,
                    category=event.category,
                    temp_buffer_c=eff_settings.stop_loss_temp_buffer_c,
                )
        else:
            breached, breach_msg = False, ""

        cond_temp_ok = not breached
        if breached:
            reasons.append(breach_msg)

        # 3. Weather risk gate
        cond_weather_ok = weather_gate.can_trade
        if not cond_weather_ok:
            reasons.append(weather_gate.reason)

        # 4. Bid solidity pre-check (optional)
        cond_solidity, solid_msg = check_bid_solidity(strategy, top)
        if not cond_solidity:
            reasons.append(solid_msg)

        # 5. Price, spread & liquidity checks
        if is_maker:
            fill_price, maker_err = compute_maker_limit_price(strategy, m, top)
            bid_min_ok = (
                (top.best_bid >= strategy.min_bid_price)
                if strategy.min_bid_price_enabled
                else (top.best_bid > Decimal("0"))
            )
            maker_floor_ok = fill_price is not None and fill_price >= strategy.min_price
            cond_price = (
                fill_price is not None
                and top.best_bid <= strategy.max_limit_price
                and bid_min_ok
                and maker_floor_ok
            )
            if not cond_price:
                reasons.append(
                    maker_err
                    or f"买一价 {top.best_bid:.3f} 不满足限价条件 (区间 [{strategy.min_price}, {strategy.max_limit_price}])"
                )
            cond_spread = strategy.min_spread <= top.spread <= strategy.max_spread
            if not cond_spread:
                reasons.append(
                    f"点差 {top.spread:.4f} 超出 [{strategy.min_spread}, {strategy.max_spread}]"
                )
            bid_depth_ok = top.bid_depth_usdc >= strategy.min_bid_depth_usdc
            if not bid_depth_ok:
                reasons.append(
                    f"买盘深度 ${top.bid_depth_usdc:.1f} < 最低要求 ${strategy.min_bid_depth_usdc}"
                )
            bid2_price_ok = (
                not strategy.min_bid2_price_enabled
                or (top.best_bid2 is not None and top.best_bid2 >= strategy.min_bid2_price)
            )
            if not bid2_price_ok:
                if top.best_bid2 is None:
                    reasons.append(f"买二档位缺失 (无买二支撑，要求 >= {strategy.min_bid2_price})")
                else:
                    reasons.append(f"买二支撑价 {top.best_bid2:.3f} < {strategy.min_bid2_price}")
            bid2_depth_ok = (
                strategy.min_bid2_depth_usdc <= Decimal("0")
                or top.bid2_depth_usdc >= strategy.min_bid2_depth_usdc
            )
            if not bid2_depth_ok:
                reasons.append(
                    f"买二深度 ${top.bid2_depth_usdc:.1f} < 最低要求 ${strategy.min_bid2_depth_usdc}"
                )
            cond_liquidity = cond_solidity and bid_depth_ok and bid2_price_ok and bid2_depth_ok
            if fill_price is None:
                fill_price = quantize_price_to_tick(top.best_bid, m.tick_size)
            submit_price = fill_price
        else:
            fill_price = quantize_price_to_tick(top.best_ask, m.tick_size)
            bid_min_ok = (
                (top.best_bid >= strategy.min_bid_price)
                if strategy.min_bid_price_enabled
                else True
            )
            cond_price = strategy.min_price <= fill_price <= strategy.max_price and bid_min_ok
            if not cond_price:
                reasons.append(
                    f"卖一价 {fill_price:.3f} 超出 [{strategy.min_price}, {strategy.max_price}]"
                )
            cond_spread = top.spread <= strategy.max_spread
            if not cond_spread:
                reasons.append(f"点差 {top.spread:.4f} > {strategy.max_spread}")
            eff_depth = top.ask_depth_usdc
            cond_liquidity = eff_depth >= strategy.min_ask_depth_usdc and cond_solidity
            if eff_depth < strategy.min_ask_depth_usdc:
                reasons.append(
                    f"卖盘深度 ${eff_depth:.1f} < 最低要求 ${strategy.min_ask_depth_usdc}"
                )
            max_taker_cap = quantize_price_to_tick(strategy.max_price, m.tick_size)
            submit_price = min(
                quantize_price_to_tick(fill_price + eff_settings.max_slippage, m.tick_size),
                max_taker_cap,
                Decimal("0.999"),
            )

        # 6. Optional Net EV gate (disabled by default when min_net_ev_per_usdc <= 0)
        win_prob = Decimal("0.998") if s_state == "LOCKED_WIN" else Decimal("0.992")
        net_ev = m.fee_schedule.net_ev_per_usdc(
            win_prob=win_prob,
            fill_price=submit_price,
            is_maker=is_maker,
        )
        cond_ev = (
            True
            if strategy.min_net_ev_per_usdc <= Decimal("0")
            else (net_ev >= strategy.min_net_ev_per_usdc)
        )
        if not cond_ev:
            reasons.append(f"费后净 EV {net_ev:.4f} < {strategy.min_net_ev_per_usdc}")

        # 7. Sizing at submission price (apply weather limit cap if applicable)
        weather_cap = weather_gate.max_amount_usdc if weather_gate.should_limit else None
        order_amount, shares = compute_order_sizing(strategy, submit_price, max_usdc_cap=weather_cap)
        cond_min_shares = shares >= m.min_order_size and order_amount >= Decimal("1")
        if not cond_min_shares:
            reasons.append(f"下单份额 {shares} < 最小要求 {m.min_order_size}")

        cond_passed = (
            cond_book_fresh
            and cond_peak
            and cond_temp_ok
            and cond_weather_ok
            and cond_price
            and cond_spread
            and cond_liquidity
            and cond_ev
            and cond_min_shares
        )

        eff_sustain = (
            0
            if (eff_settings.metar_hard_gate_enabled and s_state == "LOCKED_WIN")
            else strategy.sustain_seconds
        )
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
                strategy_name=strategy.name,
                city=station.city,
                station_local_date=event.target_date.isoformat(),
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
                limit_price=submit_price,
                amount_usdc=order_amount,
                shares=shares,
                tick_size=m.tick_size,
                min_order_size=m.min_order_size,
                neg_risk=event.neg_risk,
                post_only=strategy.strict_maker if is_maker else False,
                local_timeout_seconds=strategy.limit_timeout_seconds if is_maker else 0,
                reason=f"{strategy.name} ({weather_gate.scenario}, 挂单价={fill_price:.3f})",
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
                peak_passed=cond_peak and cond_temp_ok and cond_weather_ok,
                peak_reasons=tuple(reasons) if reasons else ("所有入场条件满足",),
                timer=t_snap,
                intent=intent,
                conditions={
                    "city": True,
                    "peak": cond_peak,
                    "price": cond_price,
                    "spread": cond_spread,
                    "liquidity": cond_liquidity,
                    "weather_risk": cond_weather_ok,
                    "temp_ok": cond_temp_ok,
                },
            )
        )

    return results
