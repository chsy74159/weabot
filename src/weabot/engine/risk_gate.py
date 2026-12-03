"""Centralized Pre-Trade Risk Gate enforcing oracle alignment, limits, and Fail-Closed guards."""

from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal

from ..adapters.ai_sentinel import SentinelAssessment
from ..config import RuntimeSettings
from ..domain.models import WeatherEventSpec
from ..domain.oracle import StationDailyTruth
from ..domain.orders import OrderIntent, quantize_shares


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
    ) -> RiskDecision:
        city_override = settings.city_overrides.get(intent.city)
        city_cap = (
            city_override.daily_cap_usdc
            if (city_override and city_override.daily_cap_usdc is not None)
            else settings.default_city_daily_cap_usdc
        )
        target_cap = settings.default_target_cap_usdc

        if emergency_halted and not (is_manual and intent.side == "SELL"):
            return RiskDecision(False, "Emergency halt active (Fail-Closed)", None, city_cap, target_cap)

        # Allow Guardian stop-loss/reflow SELLs and manual closes even when automated entry loop is paused
        if intent.side == "BUY":
            if not bot_running and not is_manual:
                return RiskDecision(False, "Bot is paused", None, city_cap, target_cap)

            if event is None or not event.is_tradable:
                reason = event.observe_only_reason if event else "Unknown event"
                return RiskDecision(
                    False,
                    f"Non-tradable event ({reason})",
                    None,
                    city_cap,
                    target_cap,
                )

            if city_override is not None and not city_override.enabled:
                return RiskDecision(False, f"City {intent.city} is disabled", None, city_cap, target_cap)

            if truth is None or not truth.is_fresh:
                return RiskDecision(False, "Station weather observation missing or stale", None, city_cap, target_cap)

            if ai_assessment is not None:
                if ai_assessment.verdict == "VETO_BLOCK":
                    return RiskDecision(
                        False,
                        f"AI Sentinel VETO: {ai_assessment.reason}",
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
                            "AI Sentinel CAUTION reduced size below min_order_size",
                            None,
                            city_cap,
                            target_cap,
                        )
                    intent = OrderIntent(
                        **{
                            **intent.__dict__,
                            "amount_usdc": half_usdc,
                            "shares": new_shares,
                            "reason": f"{intent.reason} [AI CAUTION 50%]",
                        }
                    )

            if intent.shares < intent.min_order_size:
                return RiskDecision(
                    False,
                    f"Order shares {intent.shares} < min_order_size {intent.min_order_size}",
                    None,
                    city_cap,
                    target_cap,
                )

        return RiskDecision(True, "APPROVED", intent, city_cap, target_cap)
