"""Original Weatherbot Capital Reflow state machine (interval + low-balance + anti-deadlock cooldown)."""

from __future__ import annotations

import asyncio
import logging
import threading
from datetime import datetime, timezone
from decimal import ROUND_UP, Decimal
from typing import Any, Awaitable, Callable

from ..config import RuntimeSettings
from ..domain.models import MarketOutcomeSpec, OpenPositionView, WeatherEventSpec
from ..domain.orderbook import OrderBookHub
from ..domain.orders import OrderIntent

logger = logging.getLogger("ReflowEngine")
_ZERO = Decimal("0")


class ReflowEngine:
    """Early-sells winning positions whose best_bid >= reflow_target_price (default 0.999) to recycle USDC."""

    def __init__(self, *, book_hub: OrderBookHub) -> None:
        self._book_hub = book_hub
        self._lock = asyncio.Lock()
        self._counter_lock = threading.Lock()
        self._last_trigger_ts: float = 0.0
        self._last_interval_ts: float = 0.0
        self._today_key: str = ""
        self._today_count: int = 0
        self._today_amount_usdc: Decimal = _ZERO
        self._today_pnl_usdc: Decimal = _ZERO
        self._last_run_summary: str = "尚未触发"

    def _roll_day_if_needed(self, now_ts: float) -> None:
        day_key = datetime.fromtimestamp(now_ts, tz=timezone.utc).strftime("%Y-%m-%d")
        if day_key != self._today_key:
            self._today_key = day_key
            self._today_count = 0
            self._today_amount_usdc = _ZERO
            self._today_pnl_usdc = _ZERO

    def cooldown_remaining(self, settings: RuntimeSettings, now_ts: float) -> float:
        if self._last_trigger_ts <= 0:
            return 0.0
        return max(0.0, (self._last_trigger_ts + float(settings.reflow_cooldown_seconds)) - now_ts)

    def should_trigger(
        self,
        *,
        settings: RuntimeSettings,
        wallet_cash_usdc: Decimal | None,
        now_ts: float,
        force: bool = False,
        has_open_positions: bool = True,
    ) -> tuple[bool, str]:
        if force:
            return True, "手动触发立即回流"
        if not settings.reflow_enabled:
            return False, "资金回流未开启"

        rem_cd = self.cooldown_remaining(settings, now_ts)
        if rem_cd > 0:
            return False, f"冷却中 (剩余 {int(rem_cd)}s)"

        mode = settings.reflow_trigger_mode
        interval_sec = float(settings.reflow_interval_hours) * 3600.0
        interval_due = (now_ts - self._last_interval_ts) >= interval_sec
        low_bal_due = (
            wallet_cash_usdc is not None
            and wallet_cash_usdc < settings.reflow_low_balance_threshold
            and has_open_positions
        )

        if mode == "interval":
            return (True, f"定时回流到期 ({settings.reflow_interval_hours}h)") if interval_due else (False, "未到定时周期")
        if mode == "low_balance":
            return (True, f"可用余额 ${wallet_cash_usdc:.2f} < ${settings.reflow_low_balance_threshold}") if low_bal_due else (False, "余额充足")
        if low_bal_due:
            return True, f"低余额触发 (${wallet_cash_usdc:.2f} < ${settings.reflow_low_balance_threshold})"
        if interval_due:
            return True, f"定时周期触发 ({settings.reflow_interval_hours}h)"
        return False, "未满足触发条件"

    async def check_and_build_intents(
        self,
        *,
        positions: list[OpenPositionView],
        events_by_id: dict[str, WeatherEventSpec],
        settings: RuntimeSettings,
        wallet_cash_usdc: Decimal | None,
        now_ts: float,
        force: bool = False,
        force_refresh_book: Callable[[str], Awaitable[None]] | None = None,
    ) -> tuple[list[OrderIntent], str]:
        """Evaluate trigger + anti-deadlock lock and emit SELL IOC/FOK intents for qualifying positions."""
        if self._lock.locked():
            return [], "回流任务执行中"

        async with self._lock:
            with self._counter_lock:
                self._roll_day_if_needed(now_ts)
            ok, reason = self.should_trigger(
                settings=settings,
                wallet_cash_usdc=wallet_cash_usdc,
                now_ts=now_ts,
                force=force,
                has_open_positions=bool(positions),
            )
            if not ok:
                return [], reason

            # Anti-deadlock: immediately stamp cooldown even if 0 positions qualify
            self._last_trigger_ts = now_ts
            self._last_interval_ts = now_ts

            target_px = settings.reflow_target_price
            order_kind = "MARKET_FOK" if settings.reflow_order_type == "FOK" else "MARKET_IOC"
            intents: list[OrderIntent] = []

            for pos in positions:
                if pos.shares < Decimal("0.01"):
                    continue
                ev = events_by_id.get(pos.event_id)
                if ev is None:
                    continue
                market: MarketOutcomeSpec | None = next(
                    (m for m in ev.markets if m.market_id == pos.market_id), None
                )
                if market is None or market.resolved or market.closed:
                    continue
                if pos.shares < max(market.min_order_size, Decimal("0.01")):
                    continue

                top = self._book_hub.top_of_book(pos.token_id)
                best_bid = top.best_bid if top is not None else None
                if (best_bid is None or best_bid < target_px) and force_refresh_book is not None:
                    try:
                        await force_refresh_book(pos.token_id)
                        top = self._book_hub.top_of_book(pos.token_id)
                        best_bid = top.best_bid if top is not None else None
                    except Exception as exc:
                        logger.warning(
                            "[Reflow] force_refresh_book failed for token %s: %s",
                            pos.token_id,
                            exc,
                        )

                if best_bid is None or best_bid < target_px:
                    continue

                live_tick = self._book_hub.get_tick_size(pos.token_id)
                eff_tick = (
                    live_tick
                    if (live_tick is not None and live_tick > _ZERO)
                    else market.tick_size
                )
                tick = eff_tick if eff_tick > _ZERO else Decimal("0.01")
                min_sell_p = (target_px / tick).to_integral_value(rounding=ROUND_UP) * tick
                if min_sell_p < tick:
                    min_sell_p = tick
                if min_sell_p >= Decimal("1"):
                    continue
                slot = int(now_ts // 15)
                intents.append(
                    OrderIntent(
                        idempotency_key=f"reflow:{pos.position_id}:{slot}",
                        strategy_id="capital_reflow",
                        strategy_type="reflow",
                        strategy_name="资金回流",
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
                        order_kind=order_kind,
                        limit_price=min_sell_p,
                        amount_usdc=(pos.shares * best_bid).quantize(Decimal("0.01")),
                        shares=pos.shares,
                        tick_size=tick,
                        min_order_size=market.min_order_size,
                        neg_risk=ev.neg_risk,
                        post_only=False,
                        reason=f"[资金回流] {reason} (买一 {best_bid:.4f} >= {target_px})",
                        position_id=pos.position_id,
                        created_ts=now_ts,
                    )
                )

            self._last_run_summary = (
                f"{reason}: 命中 {len(intents)} 笔可回流持仓"
                if intents
                else f"{reason}: 当前无满足 >= {target_px} 的持仓"
            )
            return intents, self._last_run_summary

    def record_filled_reflow(
        self, *, proceeds_usdc: Decimal, cost_basis_usdc: Decimal, now_ts: float
    ) -> None:
        with self._counter_lock:
            self._roll_day_if_needed(now_ts)
            self._today_count += 1
            self._today_amount_usdc += proceeds_usdc
            self._today_pnl_usdc += proceeds_usdc - cost_basis_usdc

    def get_status(self, settings: RuntimeSettings, now_ts: float) -> dict[str, Any]:
        with self._counter_lock:
            self._roll_day_if_needed(now_ts)
            today_count = self._today_count
            today_amount = self._today_amount_usdc
            today_pnl = self._today_pnl_usdc
            last_run_summary = self._last_run_summary
        return {
            "enabled": settings.reflow_enabled,
            "target_price": str(settings.reflow_target_price),
            "trigger_mode": settings.reflow_trigger_mode,
            "interval_hours": settings.reflow_interval_hours,
            "low_balance_threshold": str(settings.reflow_low_balance_threshold),
            "cooldown_seconds": settings.reflow_cooldown_seconds,
            "cooldown_remaining_seconds": round(self.cooldown_remaining(settings, now_ts), 1),
            "order_type": settings.reflow_order_type,
            "today_count": today_count,
            "today_amount_usdc": str(today_amount.quantize(Decimal("0.01"))),
            "today_pnl_usdc": str(today_pnl.quantize(Decimal("0.01"))),
            "last_run_summary": last_run_summary,
        }
