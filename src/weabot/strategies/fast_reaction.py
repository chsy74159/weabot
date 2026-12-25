"""Original Weatherbot WebSocket-driven Fast Reaction Engine (ladder handover + BUY_NO/BUY_YES)."""

from __future__ import annotations

import logging
from collections import deque
from dataclasses import dataclass, field
from datetime import datetime
from decimal import Decimal
from typing import Any, Literal
from zoneinfo import ZoneInfo

from ..config import RuntimeSettings
from ..domain.models import MarketOutcomeSpec, WeatherEventSpec
from ..domain.oracle import StationDailyTruth, evaluate_bucket_settlement_state
from ..domain.orderbook import OrderBookHub, simulate_buy_vwap
from ..domain.orders import OrderIntent, quantize_price_to_tick
from ..domain.weather_risk import (
    CityWeatherSummary,
    bucket_continuous_bounds,
    margin_c_to_unit,
    resolve_station_peak_hour,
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
    {
        "key": "high_pullback_rebound_yes",
        "name": "0.95+ 高位回落反弹 (BUY_YES)",
        "description": "0.95+ 卖一(ask) 120s 记忆窗 + 寻底/反弹 >=0.03/企稳 2s 状态机 + 盘口深度/点差/竞争档/鲜METAR/过峰档内全校验",
        "config": {
            "strategy_type": "flash_dislocation",
            "market_category": "highest",
            "flash_target_side": "BUY_YES",
            "fast_trigger_price": "0.95",
            "fast_max_price_release": "1.00",
            "fast_timeout_release_seconds": 300,
            "flash_window_seconds": 120.0,
            "flash_drop_threshold": "0.08",
            "fast_yes_min_price": "0.55",
            "fast_yes_max_price": "0.93",
            "rebound_min_rise": "0.03",
            "rebound_confirm_seconds": 2.0,
            "rebound_watch_timeout_seconds": 90.0,
            "rebound_max_spread": "0.06",
            "rebound_min_bid_depth_usdc": "15",
            "rebound_rival_max_bid": "0.25",
            "rebound_require_fresh_metar": True,
            "rebound_upper_temp_buffer_c": "0.3",
            "rebound_allow_post_peak_in_bucket": True,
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
        self._detector = PriceDropDetector()  # YES best_bid window (BUY_NO flash-crash)
        self._ask_detector = PriceDropDetector()  # YES best_ask window (BUY_YES pullback/rebound)
        self._targets: dict[str, MonitoredLadderTarget] = {}  # event_id -> target
        self._token_to_event: dict[str, str] = {}  # yes_token_id -> event_id
        self._rival_token_to_event: dict[str, str] = {}  # rival yes_token_id -> event_id
        self._events_by_id: dict[str, WeatherEventSpec] = {}
        self._summaries_by_event: dict[str, CityWeatherSummary] = {}
        self._truths_by_event: dict[str, StationDailyTruth] = {}
        self._strategies: list[StrategyConfig] = []
        self._settings: RuntimeSettings = RuntimeSettings()
        self._pending_rebounds: dict[str, dict[str, Any]] = {}  # key -> obs state
        self._ws_tick_count: int = 0
        self._last_tick_ts: float = 0.0
        self._triggered_keys: set[str] = set()
        self._inflight_keys: set[str] = set()
        self._cooldown_until: dict[str, float] = {}
        self._side_cooldown_until: dict[tuple[str, Literal["YES", "NO"]], float] = {}

    def _has_token_inflight(self, yes_token_id: str) -> bool:
        suffix = f":{yes_token_id}"
        return any(k.endswith(suffix) for k in self._inflight_keys)

    def _has_token_reservation(self, yes_token_id: str) -> bool:
        if self._has_token_inflight(yes_token_id):
            return True
        return any(
            obs.get("token_id") == yes_token_id and not obs.get("cancelled")
            for obs in self._pending_rebounds.values()
        )

    def _cancel_pending_rebounds_for_token(self, yes_token_id: str) -> None:
        for key, obs in list(self._pending_rebounds.items()):
            if obs.get("token_id") == yes_token_id:
                obs["cancelled"] = True
                self._pending_rebounds.pop(key, None)

    def shutdown(self) -> None:
        """Clear all pending clock-driven BUY_YES rebounds."""
        for obs in self._pending_rebounds.values():
            obs["cancelled"] = True
        self._pending_rebounds.clear()

    def reset_on_ws_reconnect(self) -> None:
        self._detector.reset_all()
        self._ask_detector.reset_all()
        self.shutdown()
        logger.info("[迅捷下单] WS 重连已清空滑窗价格历史，防止跨断线误触发")

    def clear_token_history(self, token_id: str) -> None:
        """Clear sliding price windows & pending rebounds for a token undergoing orderbook resync."""
        if not token_id:
            return
        self._detector.clear_token(token_id)
        self._ask_detector.clear_token(token_id)
        self._cancel_pending_rebounds_for_token(token_id)
        logger.debug(f"[迅捷下单] 盘口重同步已清空单 token 滑窗历史: {token_id}")

    def _is_side_in_cooldown(
        self, trig_key: str, outcome_side: Literal["YES", "NO"], now_ts: float
    ) -> bool:
        if now_ts < self._cooldown_until.get(trig_key, 0.0):
            return True
        return now_ts < self._side_cooldown_until.get((trig_key, outcome_side), 0.0)

    def apply_token_cooldown(self, token_id: str, *, now_ts: float, seconds: float) -> None:
        """Apply directional re-entry cooldown on `token_id` (exiting NO does not block BUY_YES)."""
        if not token_id:
            return
        matched: MarketOutcomeSpec | None = None
        counter_id = self._book_hub.counter_token(token_id)
        for cand_tok in (token_id, counter_id):
            if not cand_tok:
                continue
            ev_id = self._token_to_event.get(cand_tok)
            if ev_id is not None:
                ev = self._events_by_id.get(ev_id)
                if ev is not None:
                    matched = next(
                        (m for m in ev.markets if token_id in (m.yes_token_id, m.no_token_id)),
                        None,
                    )
                    if matched is not None:
                        break
        if matched is None:
            for ev in self._events_by_id.values():
                matched = next(
                    (m for m in ev.markets if token_id in (m.yes_token_id, m.no_token_id)),
                    None,
                )
                if matched is not None:
                    break

        if matched is not None:
            yes_tok = matched.yes_token_id
            sides: tuple[Literal["YES", "NO"], ...] = (
                ("NO",) if token_id == matched.no_token_id else ("YES",)
            )
        else:
            yes_tok = token_id
            sides = ("YES", "NO")

        if "YES" in sides:
            self._cancel_pending_rebounds_for_token(yes_tok)

        exp = now_ts + float(seconds)
        for strat in self._strategies:
            trig_key = f"{strat.id}:{yes_tok}"
            for side in sides:
                prev = self._side_cooldown_until.get((trig_key, side), 0.0)
                self._side_cooldown_until[(trig_key, side)] = max(prev, exp)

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
        watch_rivals = any(s.rebound_rival_max_bid > _ZERO for s in self._strategies)
        for t in self._targets.values():
            if t.status == "MONITORING" and t.active_market is not None:
                tokens.add(t.active_market.yes_token_id)
                tokens.add(t.active_market.no_token_id)
                if watch_rivals:
                    for rival_m in t.ladder[t.active_index + 1 :]:
                        tokens.add(rival_m.yes_token_id)
                        tokens.add(rival_m.no_token_id)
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
            for obs in self._pending_rebounds.values():
                obs["cancelled"] = True
            self._pending_rebounds.clear()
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
                idx = self._find_preferred_active_index(
                    ladder, set(), min_trigger=min_trigger, max_release=max_release
                )
                target = MonitoredLadderTarget(
                    event_id=ev.event_id,
                    city=ev.verification.station.city,
                    target_date=ev.target_date.isoformat(),
                    active_index=idx,
                    ladder=ladder,
                )
                self._targets[ev.event_id] = target
            else:
                prev_am = target.active_market
                target.ladder = ladder
                if (
                    target.active_market is None
                    or target.active_market.yes_token_id in target.exhausted_tokens
                ):
                    target.active_index = self._find_preferred_active_index(
                        ladder,
                        target.exhausted_tokens,
                        min_trigger=min_trigger,
                        max_release=max_release,
                    )
                elif not self._has_token_reservation(target.active_market.yes_token_id) and (
                    target.status in ("IDLE", "RELEASED")
                    or self._market_yes_price(target.active_market) < min_trigger
                ):
                    leader_idx = self._find_leader_index(
                        ladder,
                        target.exhausted_tokens,
                        min_trigger=min_trigger,
                        max_release=max_release,
                    )
                    if leader_idx is not None and leader_idx != target.active_index:
                        if prev_am is not None:
                            self._token_to_event.pop(prev_am.yes_token_id, None)
                            self._token_to_event.pop(prev_am.no_token_id, None)
                            self._detector.clear_token(prev_am.yes_token_id)
                            self._ask_detector.clear_token(prev_am.yes_token_id)
                        target.active_index = leader_idx
                        target.last_seen_above_threshold_ts = now_ts

            am = target.active_market
            if am is None:
                target.status = "ELIMINATED"
                target.status_reason = "所有温度档位均已淘汰"
                continue

            self._token_to_event[am.yes_token_id] = ev.event_id
            self._token_to_event[am.no_token_id] = ev.event_id
            top = self._book_hub.top_of_book(am.yes_token_id)
            yes_p = (
                top.best_bid
                if (top is not None and top.best_bid is not None)
                else (
                    top.best_ask
                    if (top is not None and top.best_ask is not None)
                    else am.gamma_yes_price
                )
            )
            no_p = (_ONE - yes_p) if yes_p > _ZERO else am.gamma_no_price
            target.last_yes_price = yes_p
            target.last_no_price = no_p

            if yes_p <= Decimal("0.05") and yes_p > _ZERO:
                self._cancel_pending_rebounds_for_token(am.yes_token_id)
                self._handover(target, reason="ELIMINATED", now_ts=now_ts)
                continue

            if yes_p >= max_release:
                target.status = "RELEASED"
                target.status_reason = "PRICE_LIMIT (>= 释放上限)"
                self._detector.clear_token(am.yes_token_id)
                self._ask_detector.clear_token(am.yes_token_id)
                self._cancel_pending_rebounds_for_token(am.yes_token_id)
                continue

            if yes_p >= min_trigger:
                target.last_seen_above_threshold_ts = now_ts
                target.status = "MONITORING"
                target.status_reason = f"盯盘中 (YES {yes_p:.3f} >= {min_trigger})"
            elif target.status == "MONITORING":
                if (
                    not self._has_token_reservation(am.yes_token_id)
                    and (now_ts - target.last_seen_above_threshold_ts) >= float(max_timeout)
                ):
                    target.status = "RELEASED"
                    target.status_reason = f"TIMEOUT ({max_timeout}s 低于触发阈值)"
                    self._detector.clear_token(am.yes_token_id)
                    self._ask_detector.clear_token(am.yes_token_id)
                    self._cancel_pending_rebounds_for_token(am.yes_token_id)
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
                        self._ask_detector.clear_token(m.yes_token_id)
                        self._cancel_pending_rebounds_for_token(m.yes_token_id)
                        self._token_to_event.pop(m.yes_token_id, None)
                        self._token_to_event.pop(m.no_token_id, None)
                        self._rival_token_to_event.pop(m.yes_token_id, None)
                        self._rival_token_to_event.pop(m.no_token_id, None)
            else:
                for m in self._targets[eid].ladder:
                    active_tokens.add(m.yes_token_id)

        # Rebuild rival token index cleanly from active targets (covers both YES and NO mirror ticks)
        new_rival_map: dict[str, str] = {}
        for eid, t in self._targets.items():
            if t.active_market is None:
                continue
            for rival_m in t.ladder[t.active_index + 1 :]:
                new_rival_map[rival_m.yes_token_id] = eid
                new_rival_map[rival_m.no_token_id] = eid
        self._rival_token_to_event = new_rival_map

        if self._triggered_keys:
            self._triggered_keys = {
                k for k in self._triggered_keys if k.split(":", 1)[-1] in active_tokens
            }
        if self._cooldown_until:
            self._cooldown_until = {
                k: exp for k, exp in self._cooldown_until.items() if exp > now_ts
            }

        return self.active_subscribed_tokens()

    def _market_yes_price(self, m: MarketOutcomeSpec) -> Decimal:
        top = self._book_hub.top_of_book(m.yes_token_id)
        return (
            top.best_bid if (top is not None and top.best_bid is not None) else m.gamma_yes_price
        )

    def _find_leader_index(
        self,
        ladder: list[MarketOutcomeSpec],
        exhausted: set[str],
        *,
        min_trigger: Decimal,
        max_release: Decimal,
    ) -> int | None:
        """Pick the highest-priced non-exhausted bucket already in [min_trigger, max_release)."""
        best_idx: int | None = None
        best_p = _ZERO
        for i, m in enumerate(ladder):
            if m.yes_token_id in exhausted:
                continue
            p = self._market_yes_price(m)
            if p <= Decimal("0.05"):
                continue
            if min_trigger <= p < max_release and p > best_p:
                best_p = p
                best_idx = i
        return best_idx

    def _find_preferred_active_index(
        self,
        ladder: list[MarketOutcomeSpec],
        exhausted: set[str],
        *,
        min_trigger: Decimal,
        max_release: Decimal,
    ) -> int:
        leader_idx = self._find_leader_index(
            ladder, exhausted, min_trigger=min_trigger, max_release=max_release
        )
        if leader_idx is not None:
            return leader_idx
        return self._find_first_active_index(ladder, exhausted)

    def _find_first_active_index(
        self, ladder: list[MarketOutcomeSpec], exhausted: set[str]
    ) -> int:
        for i, m in enumerate(ladder):
            if m.yes_token_id in exhausted:
                continue
            p = self._market_yes_price(m)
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
            self._ask_detector.clear_token(am.yes_token_id)
            self._cancel_pending_rebounds_for_token(am.yes_token_id)
            self._token_to_event.pop(am.yes_token_id, None)
            self._token_to_event.pop(am.no_token_id, None)
        if self._strategies:
            min_trigger = min(s.fast_trigger_price for s in self._strategies)
            max_release = max(s.fast_max_price_release for s in self._strategies)
            next_idx = self._find_preferred_active_index(
                target.ladder,
                target.exhausted_tokens,
                min_trigger=min_trigger,
                max_release=max_release,
            )
        else:
            next_idx = self._find_first_active_index(target.ladder, target.exhausted_tokens)
        target.active_index = next_idx
        if next_idx < len(target.ladder):
            nxt = target.ladder[next_idx]
            self._token_to_event[nxt.yes_token_id] = target.event_id
            self._token_to_event[nxt.no_token_id] = target.event_id
            self._rival_token_to_event.pop(nxt.yes_token_id, None)
            self._rival_token_to_event.pop(nxt.no_token_id, None)
            for rival_m in target.ladder[next_idx + 1 :]:
                self._rival_token_to_event[rival_m.yes_token_id] = target.event_id
                self._rival_token_to_event[rival_m.no_token_id] = target.event_id
            target.status = "IDLE"
            target.status_reason = f"{reason} -> 已交棒至 {nxt.bound.label}"
            target.last_seen_above_threshold_ts = now_ts
        else:
            target.status = reason
            target.status_reason = f"{reason} (无后续档位)"

    def _check_cancel_pending_rebounds_on_rival(self, event_id: str, now_ts: float) -> None:
        for key, obs in list(self._pending_rebounds.items()):
            if obs["event"].event_id != event_id or obs.get("cancelled"):
                continue
            strat: StrategyConfig = obs["strat"]
            if strat.rebound_rival_max_bid <= _ZERO:
                continue
            ok_rival, reason = self._check_rival_buckets(
                strat=strat,
                event=obs["event"],
                market=obs["market"],
                now_ts=now_ts,
            )
            if not ok_rival:
                obs["cancelled"] = True
                obs["cancel_reason"] = reason
                self._pending_rebounds.pop(key, None)
                logger.info(
                    f"[迅捷下单 BUY_YES] {obs['target'].city} {obs['market'].bound.label} 竞争档异动熔断取消: {reason}"
                )

    def _update_pending_rebounds_on_tick(
        self, token_id: str, cur_price: Decimal, now_ts: float
    ) -> None:
        for key, obs in list(self._pending_rebounds.items()):
            if obs["token_id"] != token_id or obs.get("cancelled"):
                continue
            if cur_price < obs["yes_min_price"] or cur_price <= Decimal("0.05"):
                obs["cancelled"] = True
                obs["cancel_reason"] = f"击穿下限 ({cur_price:.3f} < {obs['yes_min_price']})"
                self._pending_rebounds.pop(key, None)
                continue

            min_rise: Decimal = obs["rebound_min_rise"]
            if min_rise <= _ZERO:
                continue

            if (now_ts - float(obs["start_ts"])) > float(obs["watch_timeout_seconds"]):
                obs["cancelled"] = True
                obs["cancel_reason"] = "观察超时未形成有效反弹"
                self._pending_rebounds.pop(key, None)
                continue

            strat: StrategyConfig = obs["strat"]
            if strat.rebound_rival_max_bid > _ZERO:
                ok_rival, rival_reason = self._check_rival_buckets(
                    strat=strat,
                    event=obs["event"],
                    market=obs["market"],
                    now_ts=now_ts,
                )
                if not ok_rival:
                    obs["cancelled"] = True
                    obs["cancel_reason"] = rival_reason
                    self._pending_rebounds.pop(key, None)
                    continue

            trough_ask: Decimal = obs["trough_ask"]
            if cur_price < trough_ask:
                obs["trough_ask"] = cur_price
                obs["drop"] = max(
                    obs["drop"],
                    (obs["high_anchor"] - cur_price).quantize(Decimal("0.0001")),
                )
                obs["stage"] = "SEEKING_BOTTOM"
                obs["hold_start_ts"] = None
                obs["confirm_at_ts"] = None
            else:
                rebound_target = trough_ask + min_rise
                if rebound_target <= cur_price <= obs["yes_max_price"]:
                    if obs["stage"] != "HOLD_CONFIRM":
                        obs["stage"] = "HOLD_CONFIRM"
                        obs["hold_start_ts"] = now_ts
                        obs["confirm_at_ts"] = now_ts + float(obs["confirm_seconds"])
                else:
                    obs["stage"] = "SEEKING_BOTTOM"
                    obs["hold_start_ts"] = None
                    obs["confirm_at_ts"] = None

    def on_ws_book_tick(self, token_id: str, now_ts: float) -> list[OrderIntent]:
        """Synchronous tick entry called directly from PolymarketWsAdapter on every L2 update.

        Returns immediate BUY_NO intents (driven by YES best_bid) and registers/updates
        clock-driven BUY_YES rebound state machines (driven by YES best_ask) evaluated via
        poll_due_rebounds().
        """
        if not self._settings.fast_reaction_enabled or not self._strategies:
            return []

        event_id = self._token_to_event.get(token_id)
        if event_id is None:
            rival_eid = self._rival_token_to_event.get(token_id)
            if rival_eid is not None:
                self._check_cancel_pending_rebounds_on_rival(rival_eid, now_ts)
            return []
        target = self._targets.get(event_id)
        event = self._events_by_id.get(event_id)
        if target is None or event is None or target.active_market is None:
            return []
        market = target.active_market
        if token_id not in (market.yes_token_id, market.no_token_id):
            rival_eid = self._rival_token_to_event.get(token_id)
            if rival_eid is not None:
                self._check_cancel_pending_rebounds_on_rival(rival_eid, now_ts)
            return []

        yes_token_id = market.yes_token_id
        top = self._book_hub.top_of_book(yes_token_id)
        if top is None or (top.best_bid is None and top.best_ask is None):
            return []

        self._ws_tick_count += 1
        self._last_tick_ts = now_ts
        bid_price = top.best_bid
        ask_price = top.best_ask
        lifecycle_price = bid_price if bid_price is not None else ask_price
        assert lifecycle_price is not None

        no_top = self._book_hub.top_of_book(market.no_token_id)
        no_ask = (
            no_top.best_ask
            if (no_top is not None and no_top.best_ask is not None)
            else (_ONE - lifecycle_price)
        )
        target.last_yes_price = lifecycle_price
        target.last_no_price = no_ask

        # Update active BUY_YES rebound monitors using mirrored YES best_ask
        if ask_price is not None:
            self._update_pending_rebounds_on_tick(yes_token_id, ask_price, now_ts)

        if target.status != "MONITORING":
            self._cancel_pending_rebounds_for_token(yes_token_id)
            return []

        # Refresh timeout anchor when >= 0.70
        if lifecycle_price >= Decimal("0.70"):
            target.last_seen_above_threshold_ts = now_ts

        # Check elimination or release
        if lifecycle_price <= Decimal("0.05"):
            self._cancel_pending_rebounds_for_token(yes_token_id)
            self._handover(target, reason="ELIMINATED", now_ts=now_ts)
            return []

        max_release = max(s.fast_max_price_release for s in self._strategies)
        if lifecycle_price >= max_release:
            target.status = "RELEASED"
            target.status_reason = f"PRICE_LIMIT (YES {lifecycle_price:.3f} >= {max_release})"
            self._detector.clear_token(yes_token_id)
            self._ask_detector.clear_token(yes_token_id)
            self._cancel_pending_rebounds_for_token(yes_token_id)
            return []

        emitted: list[OrderIntent] = []
        summary = self._summaries_by_event.get(event_id)

        # Record prices ONCE per WS tick using the widest window across all enabled strategies:
        # - _detector tracks YES best_bid (for BUY_NO flash-crash follow)
        # - _ask_detector tracks YES best_ask (for BUY_YES pullback/rebound)
        max_window = max(s.flash_window_seconds for s in self._strategies)
        keep_secs = max(max_window * 2.0, 5.0)
        if bid_price is not None:
            self._detector.record(
                yes_token_id,
                price=bid_price,
                now_ts=now_ts,
                keep_seconds=keep_secs,
            )
        if ask_price is not None:
            self._ask_detector.record(
                yes_token_id,
                price=ask_price,
                now_ts=now_ts,
                keep_seconds=keep_secs,
            )

        tick_win_max = _ZERO
        tick_max_drop = _ZERO
        for strat in self._strategies:
            if strat.market_category not in ("both", event.category):
                continue
            if target.city in strat.disabled_cities:
                continue

            trig_key = f"{strat.id}:{yes_token_id}"
            can_trigger = not (
                trig_key in self._triggered_keys
                or trig_key in self._inflight_keys
                or now_ts < self._cooldown_until.get(trig_key, 0.0)
                or self._has_token_reservation(yes_token_id)
            )

            # 1. BUY_NO branch: driven by YES best_bid
            if strat.flash_target_side in ("BUY_NO", "BOTH") and bid_price is not None:
                is_trig, win_max, drop = self._detector.check(
                    yes_token_id,
                    price=bid_price,
                    now_ts=now_ts,
                    window_seconds=strat.flash_window_seconds,
                    drop_threshold=strat.flash_drop_threshold,
                )
                if win_max > tick_win_max:
                    tick_win_max = win_max
                if drop > tick_max_drop:
                    tick_max_drop = drop

                if (
                    is_trig
                    and can_trigger
                    and not self._is_side_in_cooldown(trig_key, "NO", now_ts)
                    and win_max >= strat.fast_trigger_price
                    and bid_price < strat.fast_max_price_release
                ):
                    intent = self._build_buy_no_intent(
                        strat=strat,
                        event=event,
                        market=market,
                        price_after=bid_price,
                        no_book_ask=no_ask,
                        drop=drop,
                        now_ts=now_ts,
                    )
                    if intent is not None:
                        self._inflight_keys.add(trig_key)
                        emitted.append(intent)
                        break

            # 2. BUY_YES branch: driven by mirrored YES best_ask
            if strat.flash_target_side in ("BUY_YES", "BOTH") and ask_price is not None:
                is_ask_trig, ask_win_max, ask_drop = self._ask_detector.check(
                    yes_token_id,
                    price=ask_price,
                    now_ts=now_ts,
                    window_seconds=strat.flash_window_seconds,
                    drop_threshold=strat.flash_drop_threshold,
                )
                if ask_win_max > tick_win_max:
                    tick_win_max = ask_win_max
                if ask_drop > tick_max_drop:
                    tick_max_drop = ask_drop

                if (
                    not is_ask_trig
                    or not can_trigger
                    or self._is_side_in_cooldown(trig_key, "YES", now_ts)
                    or ask_win_max < strat.fast_trigger_price
                    or ask_price >= strat.fast_max_price_release
                ):
                    continue

                ok_safe, safe_reason = self._check_buy_yes_safeguards(
                    strat=strat,
                    event=event,
                    market=market,
                    cur_price=ask_price,
                    summary=summary,
                    now_ts=now_ts,
                )
                if not ok_safe:
                    logger.debug(
                        f"[迅捷下单 BUY_YES 拦截] {target.city} {market.bound.label}: {safe_reason}"
                    )
                    continue
                if strat.rebound_confirm_seconds <= 0 and strat.rebound_min_rise <= _ZERO:
                    ok_l2, l2_reason = self._check_l2_microstructure(
                        strat=strat, market=market
                    )
                    if not ok_l2:
                        logger.debug(
                            f"[迅捷下单 BUY_YES 盘口拦截] {target.city} {market.bound.label}: {l2_reason}"
                        )
                        continue
                    intent = self._build_buy_yes_intent(
                        strat=strat,
                        event=event,
                        market=market,
                        cur_price=ask_price,
                        drop=ask_drop,
                        now_ts=now_ts,
                    )
                    if intent is not None:
                        self._inflight_keys.add(trig_key)
                        emitted.append(intent)
                        break
                else:
                    if self._schedule_rebound_confirm(
                        strat=strat,
                        target=target,
                        event=event,
                        market=market,
                        win_max=ask_win_max,
                        cur_price=ask_price,
                        drop=ask_drop,
                        now_ts=now_ts,
                    ):
                        break

        target.window_max_price = tick_win_max if tick_win_max > _ZERO else lifecycle_price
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
        eff_tick = self._book_hub.get_tick_size(market.no_token_id) or market.tick_size
        fill_p = quantize_price_to_tick(no_ask, eff_tick)
        limit_p = min(strat.fast_no_max_price, fill_p)
        amount_usdc, shares = compute_order_sizing(strat, limit_p)
        if shares < market.min_order_size:
            city_name = event.verification.station.city if event.verification.station else event.city_hint
            logger.warning(
                f"[迅捷下单 BUY_NO] {city_name} {market.bound.label} 下单份额拦截: "
                f"份额 {shares} < 最小要求 {market.min_order_size} (金额=${amount_usdc}, 价格={limit_p:.3f})"
            )
            return None
        order_kind = "MARKET_FOK" if strat.taker_order_type == "FOK" else "MARKET_IOC"
        return OrderIntent(
            idempotency_key=f"fast:{strat.id}:{market.no_token_id}:BUY_NO:{int(now_ts // 60)}",
            strategy_id=strat.id,
            strategy_type="flash_dislocation",
            strategy_name=strat.name,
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
            tick_size=eff_tick,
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
        high_anchor: Decimal | None = None,
        trough_ask: Decimal | None = None,
    ) -> OrderIntent | None:
        top = self._book_hub.top_of_book(market.yes_token_id)
        ask_p = top.best_ask if (top is not None and top.best_ask is not None) else cur_price
        city_name = event.verification.station.city if event.verification.station else event.city_hint
        if ask_p < strat.fast_yes_min_price or ask_p > strat.fast_yes_max_price:
            logger.info(
                f"[迅捷下单 BUY_YES] {city_name} {market.bound.label} 卖一价拦截: "
                f"ask={ask_p:.3f} 超出 [{strat.fast_yes_min_price}, {strat.fast_yes_max_price}]"
            )
            return None
        eff_tick = self._book_hub.get_tick_size(market.yes_token_id) or market.tick_size
        fill_p = quantize_price_to_tick(ask_p, eff_tick)
        limit_p = min(strat.fast_yes_max_price, fill_p)
        amount_usdc, shares = compute_order_sizing(strat, limit_p)
        if shares < market.min_order_size:
            logger.warning(
                f"[迅捷下单 BUY_YES] {city_name} {market.bound.label} 下单份额拦截: "
                f"份额 {shares} < 最小要求 {market.min_order_size} (金额=${amount_usdc}, 价格={limit_p:.3f})"
            )
            return None

        # Verify executable ask depth / VWAP when enhanced rebound guards are active
        if (
            strat.rebound_min_rise > _ZERO
            or strat.rebound_max_spread > _ZERO
            or strat.rebound_min_bid_depth_usdc > _ZERO
        ):
            asks = self._book_hub.effective_asks(market.yes_token_id)
            if asks:
                _filled_usdc, filled_shares, vwap = simulate_buy_vwap(
                    asks, amount_usdc, strat.fast_yes_max_price
                )
                if (
                    filled_shares < market.min_order_size
                    or vwap <= _ZERO
                    or vwap > strat.fast_yes_max_price
                ):
                    logger.info(
                        f"[迅捷下单 BUY_YES] {city_name} {market.bound.label} 卖盘深度/VWAP拦截: "
                        f"可成交份额={filled_shares} (<{market.min_order_size}), VWAP={vwap:.3f} (上限={strat.fast_yes_max_price})"
                    )
                    return None

        order_kind = "MARKET_FOK" if strat.taker_order_type == "FOK" else "MARKET_IOC"
        if high_anchor is not None and trough_ask is not None and strat.rebound_min_rise > _ZERO:
            rise = max(_ZERO, cur_price - trough_ask)
            reason = (
                f"[迅捷下单 BUY_YES] {strat.name} 高位{high_anchor:.3f}→谷底{trough_ask:.3f}"
                f"→反弹+{rise:.3f} 抄底YES@{fill_p:.3f}"
            )
        else:
            reason = f"[迅捷下单 BUY_YES] {strat.name} 假摔 -{drop:.3f} 抄底YES@{fill_p:.3f}"

        return OrderIntent(
            idempotency_key=f"fast:{strat.id}:{market.yes_token_id}:BUY_YES:{int(now_ts // 60)}",
            strategy_id=strat.id,
            strategy_type="flash_dislocation",
            strategy_name=strat.name,
            city=city_name,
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
            tick_size=eff_tick,
            min_order_size=market.min_order_size,
            neg_risk=event.neg_risk,
            post_only=False,
            reason=reason,
            created_ts=now_ts,
            metadata={
                "fast_trig_key": f"{strat.id}:{market.yes_token_id}",
                "fast_event_id": event.event_id,
                "fast_yes_token_id": market.yes_token_id,
                **(
                    {
                        "rebound_high_anchor": str(high_anchor),
                        "rebound_trough_ask": str(trough_ask),
                    }
                    if high_anchor is not None and trough_ask is not None
                    else {}
                ),
            },
        )

    def _check_rival_buckets(
        self,
        *,
        strat: StrategyConfig,
        event: WeatherEventSpec,
        market: MarketOutcomeSpec,
        now_ts: float,
    ) -> tuple[bool, str]:
        if strat.rebound_rival_max_bid <= _ZERO:
            return True, ""
        for other_m in event.markets:
            if other_m.market_id == market.market_id or other_m.closed or other_m.resolved:
                continue
            is_rival = (
                event.category == "highest" and other_m.bound.sort_key > market.bound.sort_key
            ) or (event.category == "lowest" and other_m.bound.sort_key < market.bound.sort_key)
            if not is_rival:
                continue
            other_top = self._book_hub.top_of_book(other_m.yes_token_id)
            if other_top is not None and other_top.best_bid is not None:
                book_fresh = other_top.updated_ts == 0 or (now_ts - other_top.updated_ts) <= 120.0
                if book_fresh and other_top.best_bid >= strat.rebound_rival_max_bid:
                    return (
                        False,
                        f"竞争高档位 {other_m.bound.label} 买一 {other_top.best_bid:.3f} >= 阈值 {strat.rebound_rival_max_bid}",
                    )
            elif other_m.gamma_yes_price >= strat.rebound_rival_max_bid:
                return (
                    False,
                    f"竞争高档位 {other_m.bound.label} Gamma价 {other_m.gamma_yes_price:.3f} >= 阈值 {strat.rebound_rival_max_bid}",
                )
        return True, ""

    def _check_l2_microstructure(
        self,
        *,
        strat: StrategyConfig,
        market: MarketOutcomeSpec,
    ) -> tuple[bool, str]:
        top = self._book_hub.top_of_book(market.yes_token_id)
        if strat.rebound_max_spread > _ZERO:
            if top is None or top.spread is None:
                return False, "缺少完整 L2 买卖盘口，无法验证点差"
            if top.spread > strat.rebound_max_spread:
                return False, f"盘口点差 {top.spread:.3f} > 上限 {strat.rebound_max_spread}"
        if strat.rebound_min_bid_depth_usdc > _ZERO:
            depth = top.bid_depth_usdc if top is not None else _ZERO
            if depth < strat.rebound_min_bid_depth_usdc:
                return (
                    False,
                    f"买盘托底深度 ${depth:.2f} < 下限 ${strat.rebound_min_bid_depth_usdc}",
                )
        return True, ""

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
        """BUY_YES safeguards: 5-layer weather/oracle protection + rival veto + upper buffer + post-peak in-bucket."""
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

        # 2b. Cross-bucket rival breakout veto
        ok_rival, rival_reason = self._check_rival_buckets(
            strat=strat, event=event, market=market, now_ts=now_ts
        )
        if not ok_rival:
            return False, rival_reason

        # 2c. METAR freshness & settlement state hard gate
        if strat.rebound_require_fresh_metar:
            if truth is None or not truth.is_fresh or truth.obs_count == 0:
                return False, "缺少新鲜 METAR 实测数据"

        if truth is not None:
            s_state = evaluate_bucket_settlement_state(market.bound, truth, event.category)
            if s_state in ("ELIMINATED", "QUANTIZATION_AMBIGUOUS"):
                return False, f"METAR实测已否定该档位 ({s_state})"

        if summary is None:
            return False, "缺少城市气象汇总数据"

        max_candidates_u: list[Decimal] = []
        if summary.observed_max_c is not None:
            max_candidates_u.append(temp_c_to_unit(summary.observed_max_c, summary.unit))
        if truth is not None and truth.is_fresh and truth.obs_count > 0:
            if truth.max_lower_bound is not None:
                max_candidates_u.append(Decimal(truth.max_lower_bound))
            if truth.latest_reading is not None:
                max_candidates_u.append(
                    temp_c_to_unit(truth.latest_reading.temp_c, summary.unit)
                )
            if truth.previous_reading is not None:
                max_candidates_u.append(
                    temp_c_to_unit(truth.previous_reading.temp_c, summary.unit)
                )
        actual_max_u = max(max_candidates_u) if max_candidates_u else None

        # Native-unit ROUND_HALF_UP continuous bounds check + optional buffer / forecast / rising slope guard
        lo_boundary, upper_boundary = bucket_continuous_bounds(market.bound)
        buf_u = margin_c_to_unit(strat.rebound_upper_temp_buffer_c, summary.unit)
        if upper_boundary is not None:
            if actual_max_u is not None:
                if actual_max_u >= upper_boundary:
                    return (
                        False,
                        f"最高温 {actual_max_u:.2f}°{summary.unit} 已突破档位上限 {upper_boundary:.1f}°{summary.unit}",
                    )
                if buf_u > _ZERO and actual_max_u > (upper_boundary - buf_u):
                    return (
                        False,
                        f"最高温 {actual_max_u:.2f}°{summary.unit} 已进入上限缓冲危险区 ({upper_boundary - buf_u:.2f}°{summary.unit})",
                    )
            if buf_u > _ZERO and summary.future_max_c is not None:
                future_max_u = temp_c_to_unit(summary.future_max_c, summary.unit)
                if future_max_u >= (upper_boundary - buf_u):
                    return (
                        False,
                        f"未来预报最高温 {future_max_u:.2f}°{summary.unit} 逼近/超出档位上限 {upper_boundary:.1f}°{summary.unit}",
                    )
            if (
                (buf_u > _ZERO or strat.rebound_allow_post_peak_in_bucket)
                and truth is not None
                and truth.is_fresh
                and truth.latest_reading is not None
                and truth.previous_reading is not None
                and truth.latest_reading.temp_c > truth.previous_reading.temp_c
            ):
                latest_u = temp_c_to_unit(truth.latest_reading.temp_c, summary.unit)
                guardian_buf_u = margin_c_to_unit(
                    self._settings.stop_loss_temp_buffer_c, summary.unit
                )
                eff_rise_buf_u = max(buf_u, guardian_buf_u)
                if latest_u >= (upper_boundary - eff_rise_buf_u):
                    return (
                        False,
                        f"METAR 实测升温 ({latest_u:.2f}°{summary.unit}) 正逼近档位上限 {upper_boundary:.1f}°{summary.unit}",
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

        # 4. Peak-time check (block if past peak hour without Golden Ticket or post-peak in-bucket safety)
        if strat.safety_peak_time_check:
            station = event.verification.station
            assert station is not None
            local_dt = datetime.fromtimestamp(now_ts, tz=ZoneInfo(station.tz_name))
            peak_h = resolve_station_peak_hour(
                station=station,
                settings=self._settings,
            )
            if local_dt.hour >= peak_h:
                post_peak_in_bucket_ok = False
                if strat.rebound_allow_post_peak_in_bucket and actual_max_u is not None:
                    lo_ok = lo_boundary is None or actual_max_u >= lo_boundary
                    hi_ok = upper_boundary is None or actual_max_u < upper_boundary
                    truth_in_bucket = True
                    if truth is not None and truth.is_fresh and truth.max_lower_bound is not None:
                        truth_in_bucket = market.bound.contains(truth.max_lower_bound)
                    elif strat.rebound_require_fresh_metar:
                        truth_in_bucket = False
                    future_ok = True
                    if upper_boundary is not None and summary.future_max_c is not None:
                        future_max_u = temp_c_to_unit(summary.future_max_c, summary.unit)
                        if future_max_u >= (upper_boundary - buf_u):
                            future_ok = False
                    post_peak_in_bucket_ok = lo_ok and hi_ok and truth_in_bucket and future_ok
                if not post_peak_in_bucket_ok:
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

        return True, "抄底全维度防护通过"

    def _schedule_rebound_confirm(
        self,
        *,
        strat: StrategyConfig,
        target: MonitoredLadderTarget,
        event: WeatherEventSpec,
        market: MarketOutcomeSpec,
        win_max: Decimal,
        cur_price: Decimal,
        drop: Decimal,
        now_ts: float,
    ) -> bool:
        key = f"{strat.id}:{market.yes_token_id}"
        if key in self._pending_rebounds or self._has_token_reservation(market.yes_token_id):
            return False
        confirm_seconds = float(strat.rebound_confirm_seconds)
        use_inflection = strat.rebound_min_rise > _ZERO
        obs: dict[str, Any] = {
            "key": key,
            "token_id": market.yes_token_id,
            "yes_min_price": strat.fast_yes_min_price,
            "yes_max_price": strat.fast_yes_max_price,
            "rebound_min_rise": strat.rebound_min_rise,
            "confirm_seconds": confirm_seconds,
            "watch_timeout_seconds": float(strat.rebound_watch_timeout_seconds),
            "high_anchor": win_max,
            "trough_ask": cur_price,
            "stage": "SEEKING_BOTTOM" if use_inflection else "HOLD_CONFIRM",
            "cancelled": False,
            "cancel_reason": "",
            "strat": strat,
            "target": target,
            "event": event,
            "market": market,
            "drop": drop,
            "start_ts": now_ts,
            "hold_start_ts": None if use_inflection else now_ts,
            "confirm_at_ts": None if use_inflection else (now_ts + confirm_seconds),
        }
        self._pending_rebounds[key] = obs
        return True

    def poll_due_rebounds(self, now_ts: float) -> list[OrderIntent]:
        """Evaluate clock-driven pending BUY_YES rebounds whose confirm window has elapsed."""
        emitted: list[OrderIntent] = []
        for key, obs in list(self._pending_rebounds.items()):
            if obs.get("cancelled"):
                self._pending_rebounds.pop(key, None)
                continue
            if obs["rebound_min_rise"] > _ZERO and (
                now_ts - float(obs["start_ts"])
            ) > float(obs["watch_timeout_seconds"]):
                self._pending_rebounds.pop(key, None)
                logger.info(
                    f"[迅捷下单 BUY_YES] {obs['target'].city} {obs['market'].bound.label} "
                    f"观察超时 ({obs['watch_timeout_seconds']}s) 未形成有效反弹，取消"
                )
                continue
            confirm_at = obs.get("confirm_at_ts")
            if confirm_at is None or now_ts < float(confirm_at):
                continue
            intent = self._evaluate_pending_rebound(key, now_ts=now_ts)
            if intent is not None:
                emitted.append(intent)
        return emitted

    def _revert_rebound_to_watch(self, key: str, obs: dict[str, Any], now_ts: float) -> bool:
        """Keep rebound context alive in SEEKING_BOTTOM when still within watch_timeout_seconds."""
        if (
            obs["rebound_min_rise"] > _ZERO
            and not obs.get("cancelled")
            and (now_ts - float(obs["start_ts"])) <= float(obs["watch_timeout_seconds"])
            and key not in self._pending_rebounds
        ):
            obs["stage"] = "SEEKING_BOTTOM"
            obs["hold_start_ts"] = None
            obs["confirm_at_ts"] = None
            self._pending_rebounds[key] = obs
            return True
        return False

    def _evaluate_pending_rebound(self, key: str, *, now_ts: float) -> OrderIntent | None:
        obs = self._pending_rebounds.pop(key, None)
        if obs is None:
            return None
        target: MonitoredLadderTarget = obs["target"]
        market: MarketOutcomeSpec = obs["market"]
        event: WeatherEventSpec = obs["event"]
        strat: StrategyConfig = obs["strat"]
        drop: Decimal = obs["drop"]
        token_id: str = obs["token_id"]
        trough_ask: Decimal = obs["trough_ask"]
        high_anchor: Decimal = obs["high_anchor"]
        min_rise: Decimal = obs["rebound_min_rise"]

        if obs.get("cancelled"):
            logger.info(f"[迅捷下单 BUY_YES] {target.city} {market.bound.label} 确认期间熔断取消")
            return None
        if not self._settings.fast_reaction_enabled:
            return None
        cur_target = self._targets.get(event.event_id)
        if cur_target is None or cur_target is not target:
            return None
        if target.status != "MONITORING":
            return None
        if target.active_market is None or target.active_market.market_id != market.market_id:
            return None
        top = self._book_hub.top_of_book(token_id)
        if top is None or top.best_ask is None:
            self._revert_rebound_to_watch(key, obs, now_ts)
            return None
        cur_price = top.best_ask
        if cur_price < obs["yes_min_price"] or cur_price <= Decimal("0.05"):
            logger.info(f"[迅捷下单 BUY_YES] {target.city} {market.bound.label} 确认到期卖一价击穿，熔断取消")
            return None
        if min_rise > _ZERO and cur_price < (trough_ask + min_rise):
            if cur_price < trough_ask:
                obs["trough_ask"] = cur_price
                obs["drop"] = max(
                    obs["drop"],
                    (high_anchor - cur_price).quantize(Decimal("0.0001")),
                )
            reverted = self._revert_rebound_to_watch(key, obs, now_ts)
            logger.info(
                f"[迅捷下单 BUY_YES] {target.city} {market.bound.label} 到期卖一价 {cur_price:.3f} 回落至反弹线 {trough_ask + min_rise:.3f} 下方，"
                f"{'退回寻底观察' if reverted else '取消'}"
            )
            return None
        if cur_price > obs["yes_max_price"]:
            reverted = self._revert_rebound_to_watch(key, obs, now_ts)
            logger.info(
                f"[迅捷下单 BUY_YES] {target.city} {market.bound.label} 到期卖一价 {cur_price:.3f} 暂高于上限 {obs['yes_max_price']}，"
                f"{'退回观察等待回落' if reverted else '取消'}"
            )
            return None
        ok_l2, l2_reason = self._check_l2_microstructure(strat=strat, market=market)
        if not ok_l2:
            self._revert_rebound_to_watch(key, obs, now_ts)
            logger.info(f"[迅捷下单 BUY_YES] {target.city} {market.bound.label} 盘口拦截: {l2_reason}")
            return None
        ok_safe, safe_reason = self._check_buy_yes_safeguards(
            strat=strat,
            event=event,
            market=market,
            cur_price=cur_price,
            summary=self._summaries_by_event.get(event.event_id),
            now_ts=now_ts,
        )
        if not ok_safe:
            logger.info(f"[迅捷下单 BUY_YES] {target.city} {market.bound.label} 防护拦截: {safe_reason}")
            return None
        if (
            key in self._triggered_keys
            or key in self._inflight_keys
            or self._is_side_in_cooldown(key, "YES", now_ts)
            or self._has_token_inflight(token_id)
        ):
            return None

        eff_tick = self._book_hub.get_tick_size(market.yes_token_id) or market.tick_size
        est_limit_p = min(strat.fast_yes_max_price, quantize_price_to_tick(cur_price, eff_tick))
        _, est_shares = compute_order_sizing(strat, est_limit_p)
        intent = self._build_buy_yes_intent(
            strat=strat,
            event=event,
            market=market,
            cur_price=cur_price,
            drop=drop,
            now_ts=now_ts,
            high_anchor=high_anchor,
            trough_ask=trough_ask,
        )
        if intent is not None:
            self._inflight_keys.add(key)
        elif est_shares >= market.min_order_size:
            self._revert_rebound_to_watch(key, obs, now_ts)
        return intent

    def get_status_snapshot(self, ws_status: str = "DISCONNECTED") -> dict[str, Any]:
        targets_view: list[dict[str, Any]] = []
        monitoring_count = 0
        pending_by_token: dict[str, dict[str, Any]] = {}
        for obs in self._pending_rebounds.values():
            if not obs.get("cancelled"):
                pending_by_token[obs["token_id"]] = obs

        for t in self._targets.values():
            if t.status == "MONITORING":
                monitoring_count += 1
            am = t.active_market
            rebound_obs = pending_by_token.get(am.yes_token_id) if am else None
            status_reason = t.status_reason
            rebound_stage = ""
            rebound_trough = ""
            if rebound_obs is not None:
                rebound_stage = str(rebound_obs.get("stage") or "")
                trough_val = rebound_obs.get("trough_ask")
                high_val = rebound_obs.get("high_anchor")
                rebound_trough = str(trough_val) if trough_val is not None else ""
                stage_cn = "寻底中" if rebound_stage == "SEEKING_BOTTOM" else "反弹企稳中"
                if high_val is not None and trough_val is not None:
                    status_reason = f"{stage_cn} (高 {high_val:.3f} → 谷 {trough_val:.3f})"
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
                    "status_reason": status_reason,
                    "yes_price": str(t.last_yes_price),
                    "no_price": str(t.last_no_price),
                    "window_max_price": str(t.window_max_price),
                    "last_drop": str(t.last_drop),
                    "rebound_stage": rebound_stage,
                    "rebound_trough": rebound_trough,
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
