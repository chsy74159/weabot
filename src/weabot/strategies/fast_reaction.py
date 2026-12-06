"""Original Weatherbot WebSocket-driven Fast Reaction Engine (ladder handover + BUY_NO/BUY_YES)."""

from __future__ import annotations

import asyncio
import logging
from collections import deque
from dataclasses import dataclass, field
from datetime import datetime
from decimal import Decimal
from typing import Any, Awaitable, Callable
from zoneinfo import ZoneInfo

from ..config import RuntimeSettings
from ..domain.models import MarketOutcomeSpec, WeatherEventSpec
from ..domain.oracle import StationDailyTruth, evaluate_bucket_settlement_state
from ..domain.orderbook import OrderBookHub
from ..domain.orders import OrderIntent, quantize_price_to_tick
from ..domain.weather_risk import (
    CityWeatherSummary,
    margin_c_to_unit,
    temp_c_to_unit,
)
from .models import StrategyConfig
from .tail_harvester import compute_order_sizing

logger = logging.getLogger("FastReactionEngine")
_ONE = Decimal("1")
_ZERO = Decimal("0")

FAST_REACTION_TEMPLATES: list[dict[str, Any]] = [
    {
        "key": "aggressive_front_run",
        "name": "激进抢跑 (BUY_NO)",
        "description": "1秒内暴跌 >= 0.35 立即追空买 NO，高灵敏度捕捉突发升温",
        "config": {
            "strategy_type": "flash_dislocation",
            "market_category": "highest",
            "flash_target_side": "BUY_NO",
            "fast_trigger_price": "0.75",
            "fast_max_price_release": "0.99",
            "fast_timeout_release_seconds": 300,
            "flash_window_seconds": 1.0,
            "flash_drop_threshold": "0.35",
            "fast_no_max_price": "0.50",
            "order_amount_usdc": "5",
            "taker_order_type": "IOC",
        },
    },
    {
        "key": "standard_balanced",
        "name": "标准平衡 (BUY_NO)",
        "description": "原版推荐默认参数：买一 >= 0.80 盯盘，1秒骤降 >= 0.50 追空买 NO（上限 0.70）",
        "config": {
            "strategy_type": "flash_dislocation",
            "market_category": "highest",
            "flash_target_side": "BUY_NO",
            "fast_trigger_price": "0.80",
            "fast_max_price_release": "0.99",
            "fast_timeout_release_seconds": 300,
            "flash_window_seconds": 1.0,
            "flash_drop_threshold": "0.50",
            "fast_no_max_price": "0.70",
            "order_amount_usdc": "5",
            "taker_order_type": "IOC",
        },
    },
    {
        "key": "extreme_cliff",
        "name": "极端断崖 (BUY_NO)",
        "description": "仅在 0.85+ 高位 1.5 秒内暴跌 >= 0.65 时出击，过滤常规流动性扫盘",
        "config": {
            "strategy_type": "flash_dislocation",
            "market_category": "highest",
            "flash_target_side": "BUY_NO",
            "fast_trigger_price": "0.85",
            "fast_max_price_release": "0.99",
            "fast_timeout_release_seconds": 300,
            "flash_window_seconds": 1.5,
            "flash_drop_threshold": "0.65",
            "fast_no_max_price": "0.80",
            "order_amount_usdc": "5",
            "taker_order_type": "IOC",
        },
    },
    {
        "key": "fake_drop_rebound_yes",
        "name": "假摔反弹抄底 (BUY_YES)",
        "description": "5重气象/达峰/金牌豁免防护 + 1秒反弹确认状态机，低吸误杀 YES",
        "config": {
            "strategy_type": "flash_dislocation",
            "market_category": "highest",
            "flash_target_side": "BUY_YES",
            "fast_trigger_price": "0.80",
            "fast_max_price_release": "0.99",
            "fast_timeout_release_seconds": 300,
            "flash_window_seconds": 1.5,
            "flash_drop_threshold": "0.45",
            "fast_yes_min_price": "0.15",
            "fast_yes_max_price": "0.45",
            "rebound_confirm_seconds": 1.0,
            "safety_weather_check": True,
            "safety_peak_time_check": True,
            "safety_temp_gap": "1.0",
            "order_amount_usdc": "5",
            "taker_order_type": "IOC",
        },
    },
]


class PriceDropDetector:
    """Sliding-window price-drop detector (mirrors original Weatherbot price_drop.py)."""

    def __init__(self) -> None:
        self._windows: dict[str, deque[tuple[float, Decimal]]] = {}

    def record(
        self,
        token_id: str,
        *,
        price: Decimal,
        now_ts: float,
        keep_seconds: float = 5.0,
    ) -> None:
        """Record a single price tick and prune samples older than max(keep_seconds, 5.0)."""
        q = self._windows.setdefault(token_id, deque())
        q.append((now_ts, price))

        prune_cutoff = now_ts - max(keep_seconds, 5.0)
        while q and q[0][0] < prune_cutoff:
            q.popleft()

    def check(
        self,
        token_id: str,
        *,
        price: Decimal,
        now_ts: float,
        window_seconds: float,
        drop_threshold: Decimal,
    ) -> tuple[bool, Decimal, Decimal]:
        """Read-only check for price drop within `window_seconds` without mutating history."""
        q = self._windows.get(token_id)
        if not q:
            return False, price, _ZERO

        win_cutoff = now_ts - window_seconds
        in_win = [p for ts, p in q if ts >= win_cutoff]
        if not in_win:
            return False, price, _ZERO

        max_p = max(in_win)
        drop = (max_p - price).quantize(Decimal("0.0001"))
        triggered = drop >= drop_threshold and drop > _ZERO
        return triggered, max_p, drop

    def record_and_check(
        self,
        token_id: str,
        *,
        price: Decimal,
        now_ts: float,
        window_seconds: float,
        drop_threshold: Decimal,
    ) -> tuple[bool, Decimal, Decimal]:
        """Convenience wrapper combining record() and check() for single-strategy callers."""
        self.record(
            token_id,
            price=price,
            now_ts=now_ts,
            keep_seconds=max(window_seconds * 2.0, 5.0),
        )
        return self.check(
            token_id,
            price=price,
            now_ts=now_ts,
            window_seconds=window_seconds,
            drop_threshold=drop_threshold,
        )

    def get_window_max(self, token_id: str, now_ts: float, window_seconds: float) -> Decimal | None:
        q = self._windows.get(token_id)
        if not q:
            return None
        win_cutoff = now_ts - window_seconds
        vals = [p for ts, p in q if ts >= win_cutoff]
        return max(vals) if vals else None

    def clear_token(self, token_id: str) -> None:
        self._windows.pop(token_id, None)

    def reset_all(self) -> None:
        self._windows.clear()


@dataclass
class MonitoredLadderTarget:
    event_id: str
    city: str
    target_date: str
    active_index: int
    ladder: list[MarketOutcomeSpec]
    status: str = "IDLE"  # IDLE | MONITORING | RELEASED | ELIMINATED | TRIGGERED
    status_reason: str = ""
    last_yes_price: Decimal = _ZERO
    last_no_price: Decimal = _ZERO
    window_max_price: Decimal = _ZERO
    last_drop: Decimal = _ZERO
    last_seen_above_threshold_ts: float = 0.0
    exhausted_tokens: set[str] = field(default_factory=set)

    @property
    def active_market(self) -> MarketOutcomeSpec | None:
        if 0 <= self.active_index < len(self.ladder):
            return self.ladder[self.active_index]
        return None


class FastReactionEngine:
    """Event-driven WS flash-crash follow (BUY_NO) & fake-drop rebound (BUY_YES) engine."""

    def __init__(self, *, book_hub: OrderBookHub) -> None:
        self._book_hub = book_hub
        self._detector = PriceDropDetector()
        self._targets: dict[str, MonitoredLadderTarget] = {}  # event_id -> target
        self._token_to_event: dict[str, str] = {}  # yes_token_id -> event_id
        self._events_by_id: dict[str, WeatherEventSpec] = {}
        self._summaries_by_event: dict[str, CityWeatherSummary] = {}
        self._truths_by_event: dict[str, StationDailyTruth] = {}
        self._strategies: list[StrategyConfig] = []
        self._settings: RuntimeSettings = RuntimeSettings()
        self._pending_rebounds: dict[str, dict[str, Any]] = {}  # key -> obs state
        self._on_intent_cb: Callable[[OrderIntent], Awaitable[None]] | None = None
        self._ws_tick_count: int = 0
        self._last_tick_ts: float = 0.0
        self._triggered_keys: set[str] = set()
        self._inflight_keys: set[str] = set()
        self._cooldown_until: dict[str, float] = {}
        self._rebound_tasks: set[asyncio.Task[Any]] = set()

    def set_intent_callback(self, cb: Callable[[OrderIntent], Awaitable[None]]) -> None:
        self._on_intent_cb = cb

    def reset_on_ws_reconnect(self) -> None:
        self._detector.reset_all()
        for obs in self._pending_rebounds.values():
            obs["cancelled"] = True
        self._pending_rebounds.clear()
        logger.info("[迅捷下单] WS 重连已清空滑窗价格历史，防止跨断线误触发")

    def complete_trigger(
        self,
        intent: OrderIntent,
        *,
        accepted: bool,
        now_ts: float,
        reject_cooldown_seconds: float = 10.0,
    ) -> None:
        """Two-phase trigger completion called after RiskGate + OMS submit finishes.

        Only permanently burns the trigger key & hands over the ladder when OMS accepts the order.
        Rejected/paused attempts apply a short cooldown without consuming the bucket.
        """
        meta = intent.metadata or {}
        yes_tok = meta.get("fast_yes_token_id") or intent.token_id
        trig_key = meta.get("fast_trig_key") or f"{intent.strategy_id}:{yes_tok}"
        self._inflight_keys.discard(trig_key)
        if accepted:
            self._triggered_keys.add(trig_key)
            self._cooldown_until.pop(trig_key, None)
            event_id = meta.get("fast_event_id") or intent.event_id
            target = self._targets.get(event_id)
            if target is not None and target.active_market is not None:
                if not meta.get("fast_yes_token_id") or target.active_market.yes_token_id == yes_tok:
                    self._handover(target, reason="TRIGGERED", now_ts=now_ts)
        else:
            self._cooldown_until[trig_key] = now_ts + reject_cooldown_seconds

    def active_subscribed_tokens(self) -> set[str]:
        tokens: set[str] = set()
        for t in self._targets.values():
            if t.status == "MONITORING" and t.active_market is not None:
                tokens.add(t.active_market.yes_token_id)
                tokens.add(t.active_market.no_token_id)
        return tokens

    def sync_context(
        self,
        *,
        events: list[WeatherEventSpec],
        summaries_by_event: dict[str, CityWeatherSummary],
        strategies: list[StrategyConfig],
        settings: RuntimeSettings,
        now_ts: float,
        truths_by_event: dict[str, StationDailyTruth] | None = None,
    ) -> set[str]:
        """Synchronize high-temp ladders and decide WS subscriptions (returns desired token set)."""
        self._settings = settings
        self._strategies = [
            s for s in strategies if s.enabled and s.strategy_type == "flash_dislocation"
        ]
        self._summaries_by_event = dict(summaries_by_event)
        self._truths_by_event = dict(truths_by_event or {})

        matching_strats = [
            s for s in self._strategies if s.market_category in ("highest", "both")
        ]
        if not settings.fast_reaction_enabled or not matching_strats:
            for t in self._targets.values():
                if t.status == "MONITORING":
                    t.status = "IDLE"
                    t.status_reason = "迅捷引擎未开启或无启用策略"
            return set()

        min_trigger = min(s.fast_trigger_price for s in matching_strats)
        max_release = max(s.fast_max_price_release for s in matching_strats)
        max_timeout = max(s.fast_timeout_release_seconds for s in matching_strats)

        valid_event_ids: set[str] = set()
        for ev in events:
            # Original FastReactionEngine operates strictly on highest-temp today events
            if ev.category != "highest" or not ev.is_tradable or ev.verification.station is None:
                continue
            tz = ZoneInfo(ev.verification.station.tz_name)
            local_today = datetime.fromtimestamp(now_ts, tz=tz).date()
            if ev.target_date != local_today:
                continue

            city_ov = settings.city_overrides.get(ev.verification.station.city)
            if city_ov is not None and not city_ov.enabled:
                continue

            ladder = sorted(
                [m for m in ev.markets if not m.closed and not m.resolved and m.accepting_orders],
                key=lambda m: m.bound.sort_key,
            )
            if not ladder:
                continue

            valid_event_ids.add(ev.event_id)
            self._events_by_id[ev.event_id] = ev

            target = self._targets.get(ev.event_id)
            if target is None:
                idx = self._find_first_active_index(ladder, set())
                target = MonitoredLadderTarget(
                    event_id=ev.event_id,
                    city=ev.verification.station.city,
                    target_date=ev.target_date.isoformat(),
                    active_index=idx,
                    ladder=ladder,
                )
                self._targets[ev.event_id] = target
            else:
                target.ladder = ladder
                if target.active_market is None or target.active_market.yes_token_id in target.exhausted_tokens:
                    target.active_index = self._find_first_active_index(ladder, target.exhausted_tokens)

            am = target.active_market
            if am is None:
                target.status = "ELIMINATED"
                target.status_reason = "所有温度档位均已淘汰"
                continue

            self._token_to_event[am.yes_token_id] = ev.event_id
            top = self._book_hub.top_of_book(am.yes_token_id)
            yes_p = (
                top.best_bid
                if (top is not None and top.best_bid is not None)
                else am.gamma_yes_price
            )
            no_p = (_ONE - yes_p) if yes_p > _ZERO else am.gamma_no_price
            target.last_yes_price = yes_p
            target.last_no_price = no_p

            if yes_p <= Decimal("0.05") and yes_p > _ZERO:
                self._handover(target, reason="ELIMINATED", now_ts=now_ts)
                continue

            if yes_p >= max_release:
                target.status = "RELEASED"
                target.status_reason = "PRICE_LIMIT (>= 释放上限)"
                continue

            if yes_p >= min_trigger:
                target.last_seen_above_threshold_ts = now_ts
                target.status = "MONITORING"
                target.status_reason = f"盯盘中 (YES {yes_p:.3f} >= {min_trigger})"
            elif target.status == "MONITORING":
                if (now_ts - target.last_seen_above_threshold_ts) >= float(max_timeout):
                    target.status = "RELEASED"
                    target.status_reason = f"TIMEOUT ({max_timeout}s 低于触发阈值)"
            else:
                target.status = "IDLE"
                target.status_reason = f"等待触发 (YES {yes_p:.3f} < {min_trigger})"

        # Prune vanished events and associated token/cooldown state (7x24 memory hygiene)
        active_tokens: set[str] = set()
        for eid in list(self._targets.keys()):
            if eid not in valid_event_ids:
                vanished = self._targets.pop(eid, None)
                self._events_by_id.pop(eid, None)
                if vanished is not None:
                    for m in vanished.ladder:
                        self._detector.clear_token(m.yes_token_id)
                        self._token_to_event.pop(m.yes_token_id, None)
            else:
                for m in self._targets[eid].ladder:
                    active_tokens.add(m.yes_token_id)

        if self._triggered_keys:
            self._triggered_keys = {
                k for k in self._triggered_keys if k.split(":", 1)[-1] in active_tokens
            }
        if self._cooldown_until:
            self._cooldown_until = {
                k: exp for k, exp in self._cooldown_until.items() if exp > now_ts
            }

        return self.active_subscribed_tokens()

    def _find_first_active_index(
        self, ladder: list[MarketOutcomeSpec], exhausted: set[str]
    ) -> int:
        for i, m in enumerate(ladder):
            if m.yes_token_id in exhausted:
                continue
            top = self._book_hub.top_of_book(m.yes_token_id)
            p = top.best_bid if (top is not None and top.best_bid is not None) else m.gamma_yes_price
            if p <= Decimal("0.05") and p > _ZERO:
                exhausted.add(m.yes_token_id)
                continue
            return i
        return len(ladder)

    def _handover(self, target: MonitoredLadderTarget, *, reason: str, now_ts: float) -> None:
        am = target.active_market
        if am is not None:
            target.exhausted_tokens.add(am.yes_token_id)
            self._detector.clear_token(am.yes_token_id)
            self._token_to_event.pop(am.yes_token_id, None)
        next_idx = self._find_first_active_index(target.ladder, target.exhausted_tokens)
        target.active_index = next_idx
        if next_idx < len(target.ladder):
            nxt = target.ladder[next_idx]
            self._token_to_event[nxt.yes_token_id] = target.event_id
            target.status = "IDLE"
            target.status_reason = f"{reason} -> 已交棒至 {nxt.bound.label}"
            target.last_seen_above_threshold_ts = now_ts
        else:
            target.status = reason
            target.status_reason = f"{reason} (无后续档位)"

    def on_ws_book_tick(self, token_id: str, now_ts: float) -> list[OrderIntent]:
        """Synchronous tick entry called directly from PolymarketWsAdapter on every L2 update.

        Returns immediate BUY_NO intents (and schedules async BUY_YES rebound confirmations if running in event loop).
        """
        if not self._settings.fast_reaction_enabled or not self._strategies:
            return []

        event_id = self._token_to_event.get(token_id)
        if event_id is None:
            return []
        target = self._targets.get(event_id)
        event = self._events_by_id.get(event_id)
        if target is None or event is None or target.active_market is None:
            return []
        market = target.active_market
        if market.yes_token_id != token_id:
            return []

        top = self._book_hub.top_of_book(token_id)
        if top is None or top.best_bid is None:
            return []

        self._ws_tick_count += 1
        self._last_tick_ts = now_ts
        cur_price = top.best_bid
        no_top = self._book_hub.top_of_book(market.no_token_id)
        no_ask = (
            no_top.best_ask
            if (no_top is not None and no_top.best_ask is not None)
            else (_ONE - cur_price)
        )
        target.last_yes_price = cur_price
        target.last_no_price = no_ask

        # Check active BUY_YES rebound monitors for meltdown cancellation
        for obs in list(self._pending_rebounds.values()):
            if obs["token_id"] == token_id and not obs["cancelled"]:
                if cur_price < obs["yes_min_price"] or cur_price <= Decimal("0.05"):
                    obs["cancelled"] = True

        # Refresh timeout anchor when >= 0.70
        if cur_price >= Decimal("0.70"):
            target.last_seen_above_threshold_ts = now_ts

        # Check elimination or release
        if cur_price <= Decimal("0.05"):
            self._handover(target, reason="ELIMINATED", now_ts=now_ts)
            return []

        max_release = max(s.fast_max_price_release for s in self._strategies)
        if cur_price >= max_release:
            target.status = "RELEASED"
            target.status_reason = f"PRICE_LIMIT (YES {cur_price:.3f} >= {max_release})"
            return []

        emitted: list[OrderIntent] = []
        summary = self._summaries_by_event.get(event_id)

        # Record price ONCE per WS tick using the widest window across all enabled strategies
        # so short-window strategies never truncate long-window history or duplicate samples.
        max_window = max(s.flash_window_seconds for s in self._strategies)
        self._detector.record(
            token_id,
            price=cur_price,
            now_ts=now_ts,
            keep_seconds=max(max_window * 2.0, 5.0),
        )

        tick_win_max = cur_price
        tick_max_drop = _ZERO
        for strat in self._strategies:
            if strat.market_category not in ("both", event.category):
                continue
            if target.city in strat.disabled_cities:
                continue
            is_trig, win_max, drop = self._detector.check(
                token_id,
                price=cur_price,
                now_ts=now_ts,
                window_seconds=strat.flash_window_seconds,
                drop_threshold=strat.flash_drop_threshold,
            )
            if win_max > tick_win_max:
                tick_win_max = win_max
            if drop > tick_max_drop:
                tick_max_drop = drop

            if not is_trig:
                continue
            if win_max < strat.fast_trigger_price or cur_price >= strat.fast_max_price_release:
                continue

            trig_key = f"{strat.id}:{token_id}"
            if (
                trig_key in self._triggered_keys
                or trig_key in self._inflight_keys
                or now_ts < self._cooldown_until.get(trig_key, 0.0)
            ):
                continue

            if strat.flash_target_side in ("BUY_NO", "BOTH"):
                intent = self._build_buy_no_intent(
                    strat=strat,
                    event=event,
                    market=market,
                    price_after=cur_price,
                    no_book_ask=no_ask,
                    drop=drop,
                    now_ts=now_ts,
                )
                if intent is not None:
                    self._inflight_keys.add(trig_key)
                    emitted.append(intent)
                    break

            if strat.flash_target_side in ("BUY_YES", "BOTH"):
                ok_safe, safe_reason = self._check_buy_yes_safeguards(
                    strat=strat,
                    event=event,
                    market=market,
                    cur_price=cur_price,
                    summary=summary,
                    now_ts=now_ts,
                )
                if not ok_safe:
                    logger.debug(
                        f"[迅捷下单 BUY_YES 拦截] {target.city} {market.bound.label}: {safe_reason}"
                    )
                    continue
                if strat.rebound_confirm_seconds <= 0:
                    intent = self._build_buy_yes_intent(
                        strat=strat,
                        event=event,
                        market=market,
                        cur_price=cur_price,
                        drop=drop,
                        now_ts=now_ts,
                    )
                    if intent is not None:
                        self._inflight_keys.add(trig_key)
                        emitted.append(intent)
                        break
                else:
                    self._schedule_rebound_confirm(
                        strat=strat,
                        target=target,
                        event=event,
                        market=market,
                        drop=drop,
                        now_ts=now_ts,
                    )

        target.window_max_price = tick_win_max
        target.last_drop = tick_max_drop
        return emitted

    def _build_buy_no_intent(
        self,
        *,
        strat: StrategyConfig,
        event: WeatherEventSpec,
        market: MarketOutcomeSpec,
        price_after: Decimal,
        no_book_ask: Decimal,
        drop: Decimal,
        now_ts: float,
    ) -> OrderIntent | None:
        no_top = self._book_hub.top_of_book(market.no_token_id)
        if no_top is not None and no_top.best_ask is not None and no_top.best_ask > _ZERO:
            no_ask = no_top.best_ask
        elif no_book_ask > _ZERO:
            no_ask = no_book_ask
        else:
            no_ask = (_ONE - price_after).quantize(Decimal("0.0001"))
        if no_ask <= _ZERO or no_ask > strat.fast_no_max_price:
            return None
        fill_p = quantize_price_to_tick(no_ask, market.tick_size)
        limit_p = min(strat.fast_no_max_price, fill_p)
        amount_usdc, shares = compute_order_sizing(strat, limit_p)
        if shares < market.min_order_size:
            return None
        order_kind = "MARKET_FOK" if strat.taker_order_type == "FOK" else "MARKET_IOC"
        return OrderIntent(
            idempotency_key=f"fast:{strat.id}:{market.no_token_id}:BUY_NO:{int(now_ts // 60)}",
            strategy_id=strat.id,
            strategy_type="flash_dislocation",
            city=event.verification.station.city if event.verification.station else event.city_hint,
            station_local_date=event.target_date.isoformat(),
            event_id=event.event_id,
            condition_id=market.condition_id,
            market_id=market.market_id,
            market_question=market.question,
            bucket_label=market.bound.label,
            token_id=market.no_token_id,
            counter_token_id=market.yes_token_id,
            outcome="NO",
            side="BUY",
            order_kind=order_kind,
            limit_price=limit_p,
            amount_usdc=amount_usdc,
            shares=shares,
            tick_size=market.tick_size,
            min_order_size=market.min_order_size,
            neg_risk=event.neg_risk,
            post_only=False,
            reason=f"[迅捷下单 BUY_NO] {strat.name} 闪崩 -{drop:.3f} 追空NO@{fill_p:.3f}",
            created_ts=now_ts,
            metadata={
                "fast_trig_key": f"{strat.id}:{market.yes_token_id}",
                "fast_event_id": event.event_id,
                "fast_yes_token_id": market.yes_token_id,
            },
        )

    def _build_buy_yes_intent(
        self,
        *,
        strat: StrategyConfig,
        event: WeatherEventSpec,
        market: MarketOutcomeSpec,
        cur_price: Decimal,
        drop: Decimal,
        now_ts: float,
    ) -> OrderIntent | None:
        top = self._book_hub.top_of_book(market.yes_token_id)
        ask_p = top.best_ask if (top is not None and top.best_ask is not None) else cur_price
        if ask_p < strat.fast_yes_min_price or ask_p > strat.fast_yes_max_price:
            return None
        fill_p = quantize_price_to_tick(ask_p, market.tick_size)
        limit_p = min(strat.fast_yes_max_price, fill_p)
        amount_usdc, shares = compute_order_sizing(strat, limit_p)
        if shares < market.min_order_size:
            return None
        order_kind = "MARKET_FOK" if strat.taker_order_type == "FOK" else "MARKET_IOC"
        return OrderIntent(
            idempotency_key=f"fast:{strat.id}:{market.yes_token_id}:BUY_YES:{int(now_ts // 60)}",
            strategy_id=strat.id,
            strategy_type="flash_dislocation",
            city=event.verification.station.city if event.verification.station else event.city_hint,
            station_local_date=event.target_date.isoformat(),
            event_id=event.event_id,
            condition_id=market.condition_id,
            market_id=market.market_id,
            market_question=market.question,
            bucket_label=market.bound.label,
            token_id=market.yes_token_id,
            counter_token_id=market.no_token_id,
            outcome="YES",
            side="BUY",
            order_kind=order_kind,
            limit_price=limit_p,
            amount_usdc=amount_usdc,
            shares=shares,
            tick_size=market.tick_size,
            min_order_size=market.min_order_size,
            neg_risk=event.neg_risk,
            post_only=False,
            reason=f"[迅捷下单 BUY_YES] {strat.name} 假摔 -{drop:.3f} 抄底YES@{fill_p:.3f}",
            created_ts=now_ts,
            metadata={
                "fast_trig_key": f"{strat.id}:{market.yes_token_id}",
                "fast_event_id": event.event_id,
                "fast_yes_token_id": market.yes_token_id,
            },
        )

    def _check_buy_yes_safeguards(
        self,
        *,
        strat: StrategyConfig,
        event: WeatherEventSpec,
        market: MarketOutcomeSpec,
        cur_price: Decimal,
        summary: CityWeatherSummary | None,
        now_ts: float,
    ) -> tuple[bool, str]:
        """Original Weatherbot 5-layer BUY_YES safeguards with Golden Ticket exemption."""
        # 1. Price band
        if not (strat.fast_yes_min_price <= cur_price <= strat.fast_yes_max_price):
            return (
                False,
                f"当前价 {cur_price:.3f} 不在抄底区间 [{strat.fast_yes_min_price}, {strat.fast_yes_max_price}]",
            )

        # 2. Golden Ticket Exemption (strictly open-top buckets confirmed LOCKED_WIN by fresh METAR truth)
        truth = self._truths_by_event.get(event.event_id)
        if (
            market.bound.hi_int is None
            and market.bound.lo_int is not None
            and truth is not None
            and truth.is_fresh
            and evaluate_bucket_settlement_state(market.bound, truth, event.category) == "LOCKED_WIN"
        ):
            return True, "金牌豁免(METAR实测已锁定开放顶档必胜)"

        if truth is not None:
            s_state = evaluate_bucket_settlement_state(market.bound, truth, event.category)
            if s_state in ("ELIMINATED", "QUANTIZATION_AMBIGUOUS"):
                return False, f"METAR实测已否定该档位 ({s_state})"

        if summary is None:
            return False, "缺少城市气象汇总数据"

        actual_max_u = (
            temp_c_to_unit(summary.observed_max_c, summary.unit)
            if summary.observed_max_c is not None
            else None
        )

        # Native-unit 0.5 rounding upper-bound check for middle and open-bottom buckets
        if market.bound.hi_int is not None and actual_max_u is not None:
            upper_boundary = Decimal(market.bound.hi_int) + Decimal("0.5")
            if actual_max_u >= upper_boundary:
                return (
                    False,
                    f"最高温 {actual_max_u:.2f}°{summary.unit} 已突破档位上限 {upper_boundary:.1f}°{summary.unit}",
                )

        # 3. Weather check
        if strat.safety_weather_check:
            if (
                summary.today_total_precip_mm > _ZERO
                or summary.has_rain
                or summary.has_unstable_weather
                or summary.weather_risk_level in ("DANGER", "UNKNOWN")
                or summary.is_fallback
                or summary.is_stale
            ):
                return False, f"气象防护拦截 (风险={summary.weather_risk_level}, 降雨={summary.has_rain})"

        # 4. Peak-time check (block if past peak hour without Golden Ticket exemption)
        if strat.safety_peak_time_check:
            station = event.verification.station
            assert station is not None
            local_dt = datetime.fromtimestamp(now_ts, tz=ZoneInfo(station.tz_name))
            city_ov = self._settings.city_overrides.get(station.city)
            peak_h = (
                city_ov.peak_hour
                if (city_ov is not None and city_ov.peak_hour is not None)
                else self._settings.peak_default_hour
            )
            if local_dt.hour >= peak_h:
                return False, f"已过达峰时间 {peak_h:02d}:00 且未触发金牌豁免"

        # 5. Temp-gap / lower-activation check (open-bottom buckets have no activation floor)
        if actual_max_u is None:
            return False, "缺少实测最高温"
        if market.bound.lo_int is None and market.bound.hi_int is None:
            return False, "缺少有效目标温度边界"
        if market.bound.lo_int is not None:
            target_floor = Decimal(market.bound.lo_int)
            gap_limit = margin_c_to_unit(strat.safety_temp_gap, summary.unit)
            if (target_floor - actual_max_u) > gap_limit:
                return False, f"温差 {(target_floor - actual_max_u):.2f}°{summary.unit} > 上限 {gap_limit:.2f}"

        return True, "5重抄底防护通过"

    def _schedule_rebound_confirm(
        self,
        *,
        strat: StrategyConfig,
        target: MonitoredLadderTarget,
        event: WeatherEventSpec,
        market: MarketOutcomeSpec,
        drop: Decimal,
        now_ts: float,
    ) -> None:
        key = f"{strat.id}:{market.yes_token_id}"
        if key in self._pending_rebounds:
            return
        obs = {
            "token_id": market.yes_token_id,
            "yes_min_price": strat.fast_yes_min_price,
            "cancelled": False,
        }
        self._pending_rebounds[key] = obs
        try:
            loop = asyncio.get_running_loop()
            task = loop.create_task(
                self._wait_and_confirm_rebound(
                    key=key,
                    obs=obs,
                    strat=strat,
                    target=target,
                    event=event,
                    market=market,
                    drop=drop,
                    confirm_seconds=strat.rebound_confirm_seconds,
                    start_ts=now_ts,
                )
            )
            self._rebound_tasks.add(task)
            task.add_done_callback(self._rebound_tasks.discard)
        except RuntimeError:
            self._pending_rebounds.pop(key, None)

    async def _wait_and_confirm_rebound(
        self,
        *,
        key: str,
        obs: dict[str, Any],
        strat: StrategyConfig,
        target: MonitoredLadderTarget,
        event: WeatherEventSpec,
        market: MarketOutcomeSpec,
        drop: Decimal,
        confirm_seconds: float,
        start_ts: float,
    ) -> None:
        try:
            await asyncio.sleep(confirm_seconds)
            if obs.get("cancelled"):
                logger.info(f"[迅捷下单 BUY_YES] {target.city} {market.bound.label} 确认期间继续击穿，熔断取消")
                return
            if not self._settings.fast_reaction_enabled:
                return
            if target.active_market is None or target.active_market.market_id != market.market_id:
                return
            top = self._book_hub.top_of_book(market.yes_token_id)
            if top is None or top.best_bid is None:
                return
            cur_ts = start_ts + confirm_seconds
            ok_safe, _ = self._check_buy_yes_safeguards(
                strat=strat,
                event=event,
                market=market,
                cur_price=top.best_bid,
                summary=self._summaries_by_event.get(event.event_id),
                now_ts=cur_ts,
            )
            if not ok_safe:
                return
            if (
                key in self._triggered_keys
                or key in self._inflight_keys
                or cur_ts < self._cooldown_until.get(key, 0.0)
            ):
                return
            intent = self._build_buy_yes_intent(
                strat=strat,
                event=event,
                market=market,
                cur_price=top.best_bid,
                drop=drop,
                now_ts=cur_ts,
            )
            if intent is not None and self._on_intent_cb is not None:
                self._inflight_keys.add(key)
                try:
                    await self._on_intent_cb(intent)
                finally:
                    self._inflight_keys.discard(key)
        finally:
            self._pending_rebounds.pop(key, None)

    def get_status_snapshot(self, ws_status: str = "DISCONNECTED") -> dict[str, Any]:
        targets_view: list[dict[str, Any]] = []
        monitoring_count = 0
        for t in self._targets.values():
            if t.status == "MONITORING":
                monitoring_count += 1
            am = t.active_market
            targets_view.append(
                {
                    "event_id": t.event_id,
                    "city": t.city,
                    "target_date": t.target_date,
                    "bucket_label": am.bound.label if am else "-",
                    "yes_token_id": am.yes_token_id if am else "",
                    "active_index": t.active_index,
                    "ladder_size": len(t.ladder),
                    "status": t.status,
                    "status_reason": t.status_reason,
                    "yes_price": str(t.last_yes_price),
                    "no_price": str(t.last_no_price),
                    "window_max_price": str(t.window_max_price),
                    "last_drop": str(t.last_drop),
                }
            )
        targets_view.sort(key=lambda x: (0 if x["status"] == "MONITORING" else 1, x["city"]))
        return {
            "enabled": self._settings.fast_reaction_enabled,
            "ws_status": ws_status,
            "ws_tick_count": self._ws_tick_count,
            "last_tick_ts": self._last_tick_ts,
            "monitoring_count": monitoring_count,
            "subscribed_tokens": len(self.active_subscribed_tokens()),
            "active_strategies": len(self._strategies),
            "targets": targets_view,
            "templates": FAST_REACTION_TEMPLATES,
        }
