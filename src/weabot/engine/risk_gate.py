"""Centralized Pre-Trade Risk Gate aligned with original Weatherbot + optional METAR guard."""

from __future__ import annotations

import time
from dataclasses import dataclass
from datetime import datetime, timezone
from decimal import Decimal

from ..adapters.ai_sentinel import SentinelAssessment
from ..config import RuntimeSettings
from ..domain.models import WeatherEventSpec
from ..domain.oracle import StationDailyTruth, evaluate_bucket_settlement_state
from ..domain.orders import OrderIntent, quantize_shares


def evaluate_nex_maintenance_window(
    now_ts: float, settings: RuntimeSettings
) -> tuple[bool, str]:
    """Return (in_window, reason) when inside the configured daily NEX UTC maintenance window."""
    if not settings.nex_maintenance_guard_enabled:
        return False, ""
    dt = datetime.fromtimestamp(now_ts, tz=timezone.utc)
    minute_of_day = dt.hour * 60 + dt.minute + (dt.second / 60.0)
    base_min = settings.nex_maintenance_utc_hour * 60 + settings.nex_maintenance_utc_minute
    pre_min = max(0, int(settings.nex_maintenance_pre_cancel_minutes))
    dur_min = max(5, int(settings.nex_maintenance_duration_minutes))
    start_min = (base_min - pre_min) % 1440
    end_min = (base_min + dur_min) % 1440
    window_len = min(1440, pre_min + dur_min)
    elapsed = (minute_of_day - start_min) % 1440.0
    if elapsed < window_len:
        start_h, start_m = divmod(start_min, 60)
        end_h, end_m = divmod(end_min, 60)
        return (
            True,
            f"NEX 每日维护窗口保护中 ({start_h:02d}:{start_m:02d}–{end_h:02d}:{end_m:02d} UTC)，暂停自动开仓与挂单",
        )
    return False, ""


@dataclass(frozen=True)
class RiskDecision:
    approved: bool
    reason: str
    adjusted_intent: OrderIntent | None
    city_daily_cap: Decimal
    target_cap: Decimal


class PreTradeRiskGate:
    """Enforces non-negotiable pre-trade invariants before WAL reservation."""

    def evaluate(
        self,
        *,
        intent: OrderIntent,
        event: WeatherEventSpec | None,
        truth: StationDailyTruth | None,
        settings: RuntimeSettings,
        bot_running: bool,
        emergency_halted: bool,
        ai_assessment: SentinelAssessment | None = None,
        is_manual: bool = False,
        now_ts: float | None = None,
    ) -> RiskDecision:
        city_override = settings.city_overrides.get(intent.city)
        city_cap = (
            city_override.daily_cap_usdc
            if (city_override and city_override.daily_cap_usdc is not None)
            else settings.default_city_daily_cap_usdc
        )
        is_lowest = event is not None and event.category == "lowest"
        target_cap = (
            settings.low_default_target_cap_usdc
            if is_lowest
            else settings.default_target_cap_usdc
        )

        if emergency_halted and not (is_manual and intent.side == "SELL"):
            return RiskDecision(False, "紧急熔断已激活 (Fail-Closed)", None, city_cap, target_cap)

        # Allow Guardian stop-loss, Reflow SELLs, and manual closes even when automated entry loop is paused
        if intent.side == "BUY":
            if not bot_running and not is_manual:
                return RiskDecision(False, "策略机器人处于暂停状态", None, city_cap, target_cap)

            if not is_manual and settings.nex_maintenance_guard_enabled:
                check_ts = (
                    now_ts
                    if now_ts is not None
                    else (intent.created_ts if intent.created_ts > 0 else time.time())
                )
                in_maint, maint_reason = evaluate_nex_maintenance_window(check_ts, settings)
                if in_maint:
                    return RiskDecision(False, maint_reason, None, city_cap, target_cap)

            if event is None or (not event.is_tradable and not is_manual):
                reason = event.observe_only_reason if event else "未知盘口事件"
                return RiskDecision(
                    False,
                    f"盘口不可交易 ({reason})",
                    None,
                    city_cap,
                    target_cap,
                )

            if not is_manual and city_override is not None and not city_override.enabled:
                return RiskDecision(
                    False, f"城市 {intent.city} 已被禁用", None, city_cap, target_cap
                )

            # Fast reaction BUY_NO is intentionally decoupled from weather/METAR gates (original behavior)
            is_fast_buy_no = (
                intent.strategy_type == "flash_dislocation" and intent.outcome == "NO"
            )

            # Hard mathematical elimination guard: never buy an outcome already invalidated by official station observations
            if (
                not is_manual
                and not is_fast_buy_no
                and truth is not None
                and truth.obs_count > 0
            ):
                target_mkt = next(
                    (m for m in event.markets if m.market_id == intent.market_id),
                    None,
                )
                if target_mkt is not None:
                    s_state = evaluate_bucket_settlement_state(
                        target_mkt.bound, truth, event.category
                    )
                    if intent.outcome == "YES" and s_state == "ELIMINATED":
                        return RiskDecision(
                            False,
                            "METAR 实测已数学淘汰该档位 (ELIMINATED)，严禁买入 YES",
                            None,
                            city_cap,
                            target_cap,
                        )
                    if intent.outcome == "NO" and s_state == "LOCKED_WIN":
                        return RiskDecision(
                            False,
                            "METAR 实测已数学锁胜该档位 (LOCKED_WIN)，严禁买入 NO",
                            None,
                            city_cap,
                            target_cap,
                        )

            # Optional Weabot 2.0 strict METAR freshness gate (default OFF to match original Weatherbot)
            if (
                not is_manual
                and not is_fast_buy_no
                and settings.metar_hard_gate_enabled
                and (truth is None or not truth.is_fresh)
            ):
                return RiskDecision(
                    False,
                    "METAR 实测硬门控已开启，但站点实测缺失或过期",
                    None,
                    city_cap,
                    target_cap,
                )

            # AI storm assessment veto (only applies to non-manual high-temp non-fast-NO entries)
            if (
                not is_manual
                and not is_fast_buy_no
                and not is_lowest
                and ai_assessment is not None
            ):
                if ai_assessment.verdict == "VETO_BLOCK" and settings.weather_risk_enabled:
                    return RiskDecision(
                        False,
                        f"AI 暴风雨风控熔断: {ai_assessment.reason}",
                        None,
                        city_cap,
                        target_cap,
                    )
                if ai_assessment.verdict == "CAUTION_CAP_REDUCE":
                    half_usdc = (intent.amount_usdc / Decimal("2")).quantize(Decimal("0.01"))
                    new_shares = quantize_shares(half_usdc, intent.limit_price)
                    if new_shares < intent.min_order_size:
                        return RiskDecision(
                            False,
                            "AI 谨慎减仓后份额低于最小下单要求",
                            None,
                            city_cap,
                            target_cap,
                        )
                    intent = OrderIntent(
                        **{
                            **intent.__dict__,
                            "amount_usdc": half_usdc,
                            "shares": new_shares,
                            "reason": f"{intent.reason} [AI 减半仓]",
                        }
                    )

            if intent.shares < intent.min_order_size:
                return RiskDecision(
                    False,
                    f"下单份额 {intent.shares} < 最小份额要求 {intent.min_order_size}",
                    None,
                    city_cap,
                    target_cap,
                )
        else:
            if intent.shares < Decimal("0.01"):
                return RiskDecision(
                    False,
                    f"卖出份额 {intent.shares} 低于最小量化单位 0.01（粉尘残仓无法下单）",
                    None,
                    city_cap,
                    target_cap,
                )
            if intent.shares < intent.min_order_size:
                return RiskDecision(
                    False,
                    f"卖出份额 {intent.shares} < 最小份额要求 {intent.min_order_size}",
                    None,
                    city_cap,
                    target_cap,
                )

        return RiskDecision(True, "APPROVED", intent, city_cap, target_cap)
