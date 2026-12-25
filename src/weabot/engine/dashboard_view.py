"""Dashboard and API view-model serialization extracted from TradingCoordinator."""

from __future__ import annotations

import inspect
import json
import logging
from datetime import datetime, timezone
from decimal import Decimal
from typing import TYPE_CHECKING, Any
from zoneinfo import ZoneInfo

from ..config import RuntimeSettings
from ..domain.oracle import (
    StationDailyTruth,
    build_station_daily_truth,
    evaluate_bucket_settlement_state,
    evaluate_peak_pass,
)
from ..domain.stations import list_all_stations, station_tradable_policy
from ..domain.weather_risk import (
    build_city_weather_summary,
    check_peak_condition,
    check_trough_condition,
    evaluate_weather_risk_gate,
    resolve_station_peak_hour,
)
from ..logging_utils import get_log_ring_buffer
from ..persistence.ledger import is_v2_protocol_row
from ..strategies.models import StrategyConfig
from ..strategies.tail_harvester import CandidateEvaluation
from .risk_gate import evaluate_nex_maintenance_window

if TYPE_CHECKING:
    from .coordinator import TradingCoordinator

logger = logging.getLogger("DashboardViewBuilder")
_ZERO = Decimal("0")

BUILTIN_STRATEGY_NAMES: dict[str, str] = {
    "manual_buy": "手动买入",
    "manual_close": "手动平仓",
    "capital_reflow": "资金回流",
    "position_guardian": "持仓守护",
}


def _extract_metadata_strategy_name(metadata_raw: Any) -> str:
    if not metadata_raw:
        return ""
    if isinstance(metadata_raw, dict):
        val = metadata_raw.get("strategy_name")
        return str(val).strip() if val else ""
    if isinstance(metadata_raw, str):
        try:
            parsed = json.loads(metadata_raw)
        except (ValueError, TypeError):
            return ""
        if isinstance(parsed, dict):
            val = parsed.get("strategy_name")
            return str(val).strip() if val else ""
    return ""


def build_strategy_name_map(
    strategies: list[StrategyConfig],
    orders: list[dict[str, Any]] | None = None,
) -> dict[str, str]:
    names: dict[str, str] = {}
    if orders:
        for o in orders:
            sid = str(o.get("strategy_id") or "").strip()
            if sid and sid not in names:
                snap = _extract_metadata_strategy_name(o.get("metadata_json"))
                if snap:
                    names[sid] = snap
    for s in strategies:
        names[s.id] = s.name
    return names


def resolve_strategy_name(
    record: dict[str, Any],
    strategy_names: dict[str, str],
) -> str:
    explicit = str(record.get("strategy_name") or "").strip()
    if explicit:
        return explicit
    snap = _extract_metadata_strategy_name(
        record.get("metadata_json") or record.get("order_metadata_json")
    )
    if snap:
        return snap
    strategy_id = str(record.get("strategy_id") or "").strip()
    if strategy_id in strategy_names:
        return strategy_names[strategy_id]
    if strategy_id == "position_guardian":
        stype = str(record.get("strategy_type") or "").lower()
        if stype == "stoploss":
            return "持仓守护 (止损)"
        if stype == "reflow":
            return "持仓守护 (回流)"
        return BUILTIN_STRATEGY_NAMES["position_guardian"]
    if strategy_id in BUILTIN_STRATEGY_NAMES:
        return BUILTIN_STRATEGY_NAMES[strategy_id]
    return strategy_id


def enrich_orders_with_strategy_name(
    orders: list[dict[str, Any]],
    strategy_names: dict[str, str],
) -> list[dict[str, Any]]:
    enriched: list[dict[str, Any]] = []
    for o in orders:
        item = dict(o)
        item["strategy_name"] = resolve_strategy_name(o, strategy_names)
        enriched.append(item)
    return enriched


def enrich_fills_with_strategy_name(
    fills: list[dict[str, Any]],
    strategy_names: dict[str, str],
) -> list[dict[str, Any]]:
    enriched: list[dict[str, Any]] = []
    for f in fills:
        item = dict(f)
        item["strategy_name"] = resolve_strategy_name(f, strategy_names)
        item.pop("order_metadata_json", None)
        enriched.append(item)
    return enriched


class DashboardViewBuilder:
    """Builds dashboard snapshots, market/station views, and log exports from coordinator state."""

    def __init__(self, coordinator: TradingCoordinator) -> None:
        self._c = coordinator

    async def export_logs_text(self) -> str:
        """Render recent ring-buffer logs and recent ledger orders as plain text."""
        logs = get_log_ring_buffer().recent(300)
        orders = await self._c.ledger.list_orders(limit=150)
        try:
            strategies = await self._c.strategy_store.list_all()
        except Exception:
            strategies = []
        strategy_names = build_strategy_name_map(strategies, orders)
        enriched_orders = enrich_orders_with_strategy_name(orders, strategy_names)
        lines = [
            f"# Weabot 2.0 日志与交易导出 ({datetime.now(timezone.utc).isoformat()})",
            "",
            "=== 系统实时日志 ===",
        ]
        for entry in logs:
            ts_str = datetime.fromtimestamp(float(entry["ts"]), tz=timezone.utc).strftime(
                "%Y-%m-%d %H:%M:%S"
            )
            lines.append(
                f"[{ts_str}] [{entry['level']}] [{entry.get('logger', 'Weabot')}] {entry['message']}"
            )
        lines.extend(["", "=== 最近订单记录 ==="])
        for o in enriched_orders:
            strat_label = o.get("strategy_name") or o.get("strategy_id") or "-"
            lines.append(
                f"{o['order_id']} | {o['city']} {o['bucket_label']} | {o['side']} {o['outcome']} "
                f"| {o['order_kind']} | {strat_label} | {o['amount_usdc']}U @{o['limit_price']} | state={o['state']}"
            )
        return "\n".join(lines) + "\n"

    async def list_enriched_orders(self, *, limit: int = 150) -> list[dict[str, Any]]:
        orders = await self._c.ledger.list_orders(limit=limit)
        try:
            strategies = await self._c.strategy_store.list_all()
        except Exception:
            strategies = []
        strategy_names = build_strategy_name_map(strategies, orders)
        return enrich_orders_with_strategy_name(orders, strategy_names)

    async def list_enriched_positions_and_fills(
        self, *, limit: int = 200
    ) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
        positions = await self._c.ledger.list_positions(limit=limit)
        fills = await self._c.ledger.list_fills(limit=limit)
        orders = await self._c.ledger.list_orders(limit=limit)
        try:
            strategies = await self._c.strategy_store.list_all()
        except Exception:
            strategies = []
        strategy_names = build_strategy_name_map(strategies, orders)
        enriched_pos = [
            {**p, "strategy_name": resolve_strategy_name(p, strategy_names)}
            for p in positions
        ]
        enriched_fills = enrich_fills_with_strategy_name(fills, strategy_names)
        return enriched_pos, enriched_fills

    async def get_dashboard_snapshot(self) -> dict[str, Any]:
        """Build the full dashboard JSON payload for HTTP and WebSocket consumers."""
        c = self._c
        now_ts = c.clock.now_ts()
        settings = c.runtime_store.settings
        if not c.ledger.is_initialized:
            strategies: list[StrategyConfig] = []
            try:
                strategies = await c.strategy_store.list_all()
            except Exception as exc:
                logger.warning("Failed to list strategies in degraded snapshot: %s", exc)
                strategies = []
            return self._build_degraded_snapshot(now_ts, settings, strategies)

        acct = await c.ledger.get_account_summary()
        positions = await c.ledger.list_positions(limit=100)
        open_orders = await c.ledger.list_orders(
            states=("SIGNED_PENDING", "LIVE_OPEN", "LIVE_DELAYED", "RECONCILING", "PARTIALLY_FILLED"),
            limit=1000,
        )
        all_orders = await c.ledger.list_orders(limit=150)
        fills = await c.ledger.list_fills(limit=100)
        strategies = await c.strategy_store.list_all()
        strategy_names = build_strategy_name_map(strategies, all_orders)

        enriched_pos, position_value, unrealized_total = self._enrich_positions(
            positions, strategy_names=strategy_names
        )
        enriched_open_orders = enrich_orders_with_strategy_name(open_orders, strategy_names)
        enriched_recent_orders = enrich_orders_with_strategy_name(all_orders[:80], strategy_names)
        enriched_fills = enrich_fills_with_strategy_name(fills, strategy_names)
        today_spend, today_trades = await self._compute_today_summary(
            now_ts=now_ts, all_orders=all_orders
        )

        open_orders_amount = sum(
            (Decimal(str(o["reserved_usdc"])) for o in open_orders), _ZERO
        )
        weather_pass_count, weather_restricted_count, total_options = self._count_weather_gate_stats(
            settings, now_ts
        )

        effective_position_value = (
            c._live_remote_position_value_usdc
            if c._live_remote_position_value_usdc is not None
            else position_value
        )
        cash = (
            c._live_wallet_cash_usdc
            if c._live_wallet_cash_usdc is not None
            else Decimal(str(acct["cash_usdc"]))
        )
        reserved = Decimal(str(acct["reserved_usdc"]))
        available = max(_ZERO, cash - reserved)
        equity = cash + effective_position_value

        tradable_count = sum(1 for e in c._events if e.is_tradable)
        observe_count = len(c._events) - tradable_count
        in_maint, maint_reason = evaluate_nex_maintenance_window(now_ts, settings)
        pusd_bal = getattr(c, "_live_wallet_pusd_usdc", None)
        usdce_bal = getattr(c, "_live_wallet_usdce_usdc", None)
        v2_reserved = sum(
            (
                Decimal(str(o["reserved_usdc"]))
                for o in open_orders
                if o.get("side") == "BUY"
                and is_v2_protocol_row(
                    o.get("protocol_version"),
                    o.get("token_id"),
                    o.get("counter_token_id"),
                )
            ),
            _ZERO,
        )
        available_pusd = max(_ZERO, pusd_bal - v2_reserved) if pusd_bal is not None else None

        return {
            "ts": now_ts,
            "signer_ready": c.signer.is_ready,
            "wallet_address": c.signer.maker_address,
            "bot_running": c.bot_running,
            "emergency_halted": c.emergency_halted,
            "emergency_reason": c.emergency_reason,
            "clob_ws_status": c.clob_ws.status,
            "clob_ws_subscribed_tokens": c.clob_ws.subscribed_count,
            "clob_ws_messages": c.clob_ws.message_count,
            "clob_ws_seq_gaps": getattr(c.clob_ws, "seq_gap_count", 0),
            "clob_ws_epoch_changes": getattr(c.clob_ws, "epoch_change_count", 0),
            "allowance_health": getattr(c, "_allowance_health", None),
            "nex_maintenance_active": in_maint,
            "nex_maintenance_reason": maint_reason,
            "account": {
                "cash_usdc": str(cash.quantize(Decimal("0.01"))),
                "pusd_usdc": str(pusd_bal.quantize(Decimal("0.01"))) if pusd_bal is not None else None,
                "available_pusd_usdc": (
                    str(available_pusd.quantize(Decimal("0.01")))
                    if available_pusd is not None
                    else None
                ),
                "usdc_e_usdc": str(usdce_bal.quantize(Decimal("0.01"))) if usdce_bal is not None else None,
                "reserved_usdc": str(reserved.quantize(Decimal("0.01"))),
                "available_usdc": str(available.quantize(Decimal("0.01"))),
                "position_value_usdc": str(effective_position_value.quantize(Decimal("0.01"))),
                "equity_usdc": str(equity.quantize(Decimal("0.01"))),
                "realized_pnl_usdc": str(
                    Decimal(str(acct["realized_pnl_usdc"])).quantize(Decimal("0.01"))
                ),
                "unrealized_pnl_usdc": str(unrealized_total.quantize(Decimal("0.01"))),
                "pol_balance": str(c._live_pol_balance.quantize(Decimal("0.0001"))),
                "live_balance_available": c._live_wallet_cash_usdc is not None,
            },
            "summary": {
                "total_events": len(c._events),
                "total_options": total_options,
                "tradable_events": tradable_count,
                "observe_only_events": observe_count,
                "enabled_strategies": sum(1 for s in strategies if s.enabled),
                "today_spend_usdc": str(today_spend.quantize(Decimal("0.01"))),
                "today_trades": today_trades,
                "open_orders_count": len(open_orders),
                "open_orders_amount_usdc": str(open_orders_amount.quantize(Decimal("0.01"))),
                "weather_pass_events": weather_pass_count,
                "weather_restricted_events": weather_restricted_count,
            },
            "reflow": c.reflow_engine.get_status(settings, now_ts),
            "fast_reaction": c.fast_engine.get_status_snapshot(c.clob_ws.status),
            "markets": self.get_markets_view(),
            "candidates": [self._serialize_candidate(cand) for cand in c._candidates[:60]],
            "positions": enriched_pos,
            "open_orders": enriched_open_orders,
            "recent_orders": enriched_recent_orders,
            "recent_fills": enriched_fills,
            "logs": get_log_ring_buffer().recent(120),
        }

    def _build_degraded_snapshot(
        self,
        now_ts: float,
        settings: RuntimeSettings,
        strategies: list[StrategyConfig],
    ) -> dict[str, Any]:
        c = self._c
        in_maint, maint_reason = evaluate_nex_maintenance_window(now_ts, settings)
        return {
            "ts": now_ts,
            "signer_ready": c.signer.is_ready,
            "wallet_address": c.signer.maker_address,
            "bot_running": False,
            "emergency_halted": True,
            "emergency_reason": c.emergency_reason,
            "clob_ws_status": c.clob_ws.status,
            "clob_ws_subscribed_tokens": c.clob_ws.subscribed_count,
            "clob_ws_messages": c.clob_ws.message_count,
            "clob_ws_seq_gaps": getattr(c.clob_ws, "seq_gap_count", 0),
            "clob_ws_epoch_changes": getattr(c.clob_ws, "epoch_change_count", 0),
            "allowance_health": getattr(c, "_allowance_health", None),
            "nex_maintenance_active": in_maint,
            "nex_maintenance_reason": maint_reason,
            "account": {
                "cash_usdc": "0.00",
                "pusd_usdc": None,
                "available_pusd_usdc": None,
                "usdc_e_usdc": None,
                "reserved_usdc": "0.00",
                "available_usdc": "0.00",
                "position_value_usdc": "0.00",
                "equity_usdc": "0.00",
                "realized_pnl_usdc": "0.00",
                "unrealized_pnl_usdc": "0.00",
                "pol_balance": "0.0000",
                "live_balance_available": False,
            },
            "summary": {
                "total_events": 0,
                "total_options": 0,
                "tradable_events": 0,
                "observe_only_events": 0,
                "enabled_strategies": sum(1 for s in strategies if s.enabled),
                "today_spend_usdc": "0.00",
                "today_trades": 0,
                "open_orders_count": 0,
                "open_orders_amount_usdc": "0.00",
                "weather_pass_events": 0,
                "weather_restricted_events": 0,
            },
            "reflow": c.reflow_engine.get_status(settings, now_ts),
            "fast_reaction": c.fast_engine.get_status_snapshot(c.clob_ws.status),
            "markets": [],
            "candidates": [],
            "positions": [],
            "open_orders": [],
            "recent_orders": [],
            "recent_fills": [],
            "logs": get_log_ring_buffer().recent(120),
        }

    def _enrich_positions(
        self,
        positions: list[dict[str, Any]],
        strategy_names: dict[str, str] | None = None,
    ) -> tuple[list[dict[str, Any]], Decimal, Decimal]:
        enriched_pos: list[dict[str, Any]] = []
        unrealized_total = _ZERO
        position_value = _ZERO
        name_map = strategy_names or {}
        for p in positions:
            item = dict(p)
            item["strategy_name"] = resolve_strategy_name(p, name_map)
            if p["status"] == "OPEN":
                top = self._c.book_hub.top_of_book(p["token_id"])
                mark = (
                    top.best_bid
                    if (top and top.best_bid is not None)
                    else Decimal(str(p["avg_entry_price"]))
                )
                shares = Decimal(str(p["shares"]))
                cost = Decimal(str(p["cost_basis_usdc"]))
                mkt_val = shares * mark
                position_value += mkt_val
                unrealized_total += mkt_val - cost
                item["mark_price"] = str(mark)
                item["market_value_usdc"] = str(mkt_val.quantize(Decimal("0.01")))
                item["unrealized_pnl_usdc"] = str((mkt_val - cost).quantize(Decimal("0.01")))
            else:
                item["mark_price"] = p["avg_entry_price"]
                item["market_value_usdc"] = "0"
                item["unrealized_pnl_usdc"] = "0"
            enriched_pos.append(item)
        return enriched_pos, position_value, unrealized_total

    async def _compute_today_summary(
        self, *, now_ts: float, all_orders: list[dict[str, Any]]
    ) -> tuple[Decimal, int]:
        utc_now = datetime.fromtimestamp(now_ts, tz=timezone.utc)
        today_utc = utc_now.strftime("%Y-%m-%d")
        today_start_ts = utc_now.replace(hour=0, minute=0, second=0, microsecond=0).timestamp()

        today_trades = 0
        fallback_spend = _ZERO
        for o in all_orders:
            o_day = datetime.fromtimestamp(float(o["created_ts"]), tz=timezone.utc).strftime("%Y-%m-%d")
            if o_day == today_utc and o["side"] == "BUY" and o["state"] in ("FILLED", "PARTIALLY_FILLED"):
                today_trades += 1
                fallback_spend += Decimal(str(o["amount_usdc"]))

        spend_fn = getattr(self._c.ledger, "get_today_filled_spend_usdc", None)
        if callable(spend_fn):
            res = spend_fn(since_ts=today_start_ts)
            if inspect.isawaitable(res):
                res = await res
            today_spend = res if isinstance(res, Decimal) else Decimal(str(res))
        else:
            today_spend = fallback_spend

        return today_spend, today_trades

    def _count_weather_gate_stats(
        self, settings: RuntimeSettings, now_ts: float
    ) -> tuple[int, int, int]:
        c = self._c
        weather_pass_count = 0
        weather_restricted_count = 0
        total_options = 0
        for ev in c._events:
            total_options += len(ev.markets)
            sm = c._summaries_by_event.get(ev.event_id)
            if sm is not None:
                st = ev.verification.station
                ovr = settings.city_overrides.get(st.city) if st else None
                ai_assess = (
                    c._get_ai_assessment(st.city, target_date=ev.target_date, now_ts=now_ts)
                    if st
                    else None
                )
                ai_dec = ai_assess.decision if ai_assess is not None else None
                wg = evaluate_weather_risk_gate(
                    summary=sm,
                    category=ev.category,
                    settings=settings,
                    peak_hour_override=resolve_station_peak_hour(station=st, settings=settings),
                    trough_hour_override=ovr.trough_hour if ovr else None,
                    ai_decision=ai_dec,
                )
                if wg.can_trade:
                    weather_pass_count += 1
                else:
                    weather_restricted_count += 1
        return weather_pass_count, weather_restricted_count, total_options

    @staticmethod
    def _serialize_candidate(cand: CandidateEvaluation) -> dict[str, Any]:
        return {
            "strategy_id": cand.strategy_id,
            "strategy_name": cand.strategy_name,
            "strategy_type": cand.strategy_type,
            "city": cand.city,
            "event_id": cand.event_id,
            "market_id": cand.market_id,
            "token_id": cand.token_id,
            "bucket_label": cand.bucket_label,
            "outcome": cand.outcome,
            "settlement_state": cand.settlement_state,
            "best_bid": str(cand.best_bid) if cand.best_bid is not None else None,
            "best_ask": str(cand.best_ask) if cand.best_ask is not None else None,
            "spread": str(cand.spread) if cand.spread is not None else None,
            "ask_depth_usdc": str(cand.ask_depth_usdc.quantize(Decimal("0.01"))),
            "net_ev_per_usdc": (
                str(cand.net_ev_per_usdc.quantize(Decimal("0.0001")))
                if cand.net_ev_per_usdc is not None
                else None
            ),
            "peak_passed": cand.peak_passed,
            "peak_reasons": list(cand.peak_reasons),
            "conditions": cand.conditions,
            "timer": {
                "key": cand.timer.key,
                "status": cand.timer.status,
                "elapsed_seconds": cand.timer.elapsed_seconds,
                "target_seconds": cand.timer.target_seconds,
                "duty_cycle": cand.timer.duty_cycle,
                "last_passed": cand.timer.last_passed,
                "started_at": cand.timer.started_at,
                "remaining_seconds": cand.timer.remaining_seconds,
                "cooldown_until": cand.timer.cooldown_until,
            },
        }

    @staticmethod
    def _serialize_truth(truth: StationDailyTruth | None) -> dict[str, Any] | None:
        if truth is None:
            return None
        return {
            "obs_count": truth.obs_count,
            "latest_temp_int": (
                truth.latest_reading.settlement_temp_int if truth.latest_reading else None
            ),
            "latest_temp_c": (
                str(truth.latest_reading.temp_c) if truth.latest_reading else None
            ),
            "precision_grade": (
                truth.latest_reading.precision_grade if truth.latest_reading else None
            ),
            "max_lower_bound": truth.max_lower_bound,
            "max_upper_bound": truth.max_upper_bound,
            "min_lower_bound": truth.min_lower_bound,
            "min_upper_bound": truth.min_upper_bound,
            "is_fresh": truth.is_fresh,
            "report_age_seconds": (
                int(truth.report_age_seconds) if truth.report_age_seconds is not None else None
            ),
            "raw_metar": truth.latest_reading.raw_metar if truth.latest_reading else "",
        }

    def get_markets_view(self) -> list[dict[str, Any]]:
        """Serialize all tracked Polymarket events with live books, weather gates, and bucket states."""
        c = self._c
        now_ts = c.clock.now_ts()
        settings = c.runtime_store.settings

        cand_by_market: dict[str, CandidateEvaluation] = {}
        for cand in c._candidates:
            prev = cand_by_market.get(cand.market_id)
            if prev is None or (
                cand.timer.status in ("TRIGGERED", "TIMING")
                and prev.timer.status not in ("TRIGGERED", "TIMING")
            ):
                cand_by_market[cand.market_id] = cand

        out: list[dict[str, Any]] = []
        for ev in c._events:
            st = ev.verification.station
            truth = c._truths_by_event.get(ev.event_id)
            if truth is None and st is not None:
                readings = c._get_station_readings(st)
                truth = build_station_daily_truth(
                    st, readings, target_date=ev.target_date, now_ts=now_ts
                )
            summary = c._summaries_by_event.get(ev.event_id) or c._build_event_weather_summary(
                ev, settings, now_ts
            )

            city_name = st.city if st else ev.city_hint
            city_ovr = settings.city_overrides.get(city_name)
            city_enabled = city_ovr.enabled if city_ovr else True
            ai_assess = c._get_ai_assessment(city_name, target_date=ev.target_date, now_ts=now_ts)

            peak_ok = False
            peak_msg = ""
            weather_gate_dict: dict[str, Any] | None = None
            if st is not None and summary is not None:
                local_dt = datetime.fromtimestamp(now_ts, tz=ZoneInfo(st.tz_name))
                p_hr = resolve_station_peak_hour(station=st, settings=settings)
                t_hr = (
                    city_ovr.trough_hour
                    if (city_ovr and city_ovr.trough_hour is not None)
                    else settings.trough_default_hour
                )
                if ev.category == "highest":
                    peak_ok, peak_msg = check_peak_condition(
                        summary=summary,
                        local_date=local_dt.date(),
                        mode=settings.peak_check_mode,
                        peak_hour=p_hr,
                    )
                else:
                    peak_ok, peak_msg = check_trough_condition(
                        summary=summary,
                        local_date=local_dt.date(),
                        mode=settings.trough_check_mode,
                        trough_hour=t_hr,
                    )
                wg = evaluate_weather_risk_gate(
                    summary=summary,
                    category=ev.category,
                    settings=settings,
                    peak_hour_override=p_hr,
                    trough_hour_override=t_hr,
                    ai_decision=ai_assess.decision if ai_assess else None,
                )
                weather_gate_dict = {
                    "can_trade": wg.can_trade,
                    "should_limit": wg.should_limit,
                    "max_amount_usdc": str(wg.max_amount_usdc) if wg.max_amount_usdc else None,
                    "scenario": wg.scenario,
                    "reason": wg.reason,
                    "ai_exempted": wg.ai_exempted,
                    "ai_confirmed_meltdown": wg.ai_confirmed_meltdown,
                }

            buckets_view: list[dict[str, Any]] = []
            for m in ev.markets:
                y_top = c.book_hub.top_of_book(m.yes_token_id)
                n_top = c.book_hub.top_of_book(m.no_token_id)
                s_state = (
                    evaluate_bucket_settlement_state(m.bound, truth, ev.category)
                    if truth is not None
                    else "STILL_LIVE"
                )
                y_ask = y_top.best_ask if (y_top and y_top.best_ask is not None) else m.gamma_yes_price
                y_bid = y_top.best_bid if (y_top and y_top.best_bid is not None) else None
                net_ev = (
                    m.fee_schedule.net_ev_per_usdc(
                        win_prob=Decimal("0.992"), fill_price=y_ask, is_maker=False
                    )
                    if _ZERO < y_ask < Decimal("1")
                    else None
                )
                cand = cand_by_market.get(m.market_id)
                buckets_view.append(
                    {
                        "market_id": m.market_id,
                        "question": m.question,
                        "label": m.bound.label,
                        "kind": m.bound.kind,
                        "lo_int": m.bound.lo_int,
                        "hi_int": m.bound.hi_int,
                        "unit": m.bound.unit,
                        "yes_token_id": m.yes_token_id,
                        "no_token_id": m.no_token_id,
                        "tick_size": str(m.tick_size),
                        "min_order_size": str(m.min_order_size),
                        "fees_enabled": m.fee_schedule.fees_enabled,
                        "settlement_state": s_state,
                        "yes_best_bid": str(y_bid) if y_bid is not None else None,
                        "yes_best_ask": str(y_ask) if y_ask is not None else None,
                        "no_best_bid": (
                            str(n_top.best_bid) if (n_top and n_top.best_bid is not None) else None
                        ),
                        "no_best_ask": (
                            str(n_top.best_ask) if (n_top and n_top.best_ask is not None) else None
                        ),
                        "spread": str(y_top.spread) if (y_top and y_top.spread is not None) else None,
                        "ask_depth_usdc": (
                            str(y_top.ask_depth_usdc.quantize(Decimal("0.01"))) if y_top else "0"
                        ),
                        "bid_depth_usdc": (
                            str(y_top.bid_depth_usdc.quantize(Decimal("0.01"))) if y_top else "0"
                        ),
                        "net_ev_per_usdc": (
                            str(net_ev.quantize(Decimal("0.0001"))) if net_ev is not None else None
                        ),
                        "closed": m.closed,
                        "conditions": cand.conditions if cand else None,
                        "timer": (
                            {
                                "status": cand.timer.status,
                                "elapsed_seconds": cand.timer.elapsed_seconds,
                                "target_seconds": cand.timer.target_seconds,
                                "started_at": cand.timer.started_at,
                                "remaining_seconds": cand.timer.remaining_seconds,
                                "cooldown_until": cand.timer.cooldown_until,
                            }
                            if cand
                            else None
                        ),
                    }
                )

            local_time_str = ""
            if st is not None:
                local_time_str = (
                    c.clock.now_utc().astimezone(ZoneInfo(st.tz_name)).strftime("%Y-%m-%d %H:%M")
                )

            out.append(
                {
                    "event_id": ev.event_id,
                    "slug": ev.slug,
                    "title": ev.title,
                    "category": ev.category,
                    "city": city_name,
                    "name_cn": st.name_cn if st else "",
                    "city_enabled": city_enabled,
                    "target_date": ev.target_date.isoformat(),
                    "local_time": local_time_str,
                    "tradability": ev.verification.tradability,
                    "is_tradable": ev.is_tradable,
                    "observe_only_reason": ev.observe_only_reason,
                    "icao": ev.verification.extracted_icao or (st.icao if st else ""),
                    "source_type": ev.verification.resolved_source_type,
                    "resolution_source": ev.resolution_source,
                    "partition_valid": ev.partition.is_valid,
                    "partition_reason": ev.partition.reason,
                    "peak_passed": peak_ok,
                    "peak_reason": peak_msg,
                    "weather_summary": (
                        {
                            "current_temp_c": (
                                str(summary.current_temp_c)
                                if summary.current_temp_c is not None
                                else None
                            ),
                            "today_max_c": (
                                str(summary.today_max_c)
                                if summary.today_max_c is not None
                                else None
                            ),
                            "today_min_c": (
                                str(summary.today_min_c)
                                if summary.today_min_c is not None
                                else None
                            ),
                            "max_temp_hour": summary.max_temp_hour,
                            "min_temp_hour": summary.min_temp_hour,
                            "today_max_precip_prob": str(summary.today_max_precip_prob),
                            "today_total_precip_mm": str(summary.today_total_precip_mm),
                            "weather_risk_level": summary.weather_risk_level,
                            "is_severe_storm": summary.is_severe_storm,
                        }
                        if summary
                        else None
                    ),
                    "weather_gate": weather_gate_dict,
                    "ai_sentinel": (
                        {
                            "verdict": ai_assess.verdict,
                            "decision": ai_assess.decision,
                            "reason": ai_assess.reason,
                        }
                        if ai_assess
                        else None
                    ),
                    "truth": self._serialize_truth(truth),
                    "markets": buckets_view,
                }
            )
        return out

    def get_stations_view(self, city: str | None = None) -> list[dict[str, Any]]:
        """Serialize registered weather stations with METAR truth, forecast, and AI status."""
        c = self._c
        now_ts = c.clock.now_ts()
        settings = c.runtime_store.settings
        stations = list_all_stations()
        if city:
            stations = [s for s in stations if s.city.lower() == city.lower()]

        active_cities = {
            ev.verification.station.city
            for ev in c._events
            if ev.verification.station is not None
        }

        out: list[dict[str, Any]] = []
        for st in stations:
            tz = ZoneInfo(st.tz_name)
            local_dt = c.clock.now_utc().astimezone(tz)
            readings = c._get_station_readings(st)
            truth = build_station_daily_truth(st, readings, target_date=local_dt.date(), now_ts=now_ts)
            fc = c.open_meteo.get_cached(st.city)
            updated_ts, is_stale, is_fallback = c.open_meteo.get_cache_meta(st.city, now_ts)
            sunset_h = c.open_meteo.get_sunset_hour(st.city, local_dt.date())
            tr_min, tr_max = c.open_meteo.get_tracked_extremes(st.city, local_dt.date())
            summary = build_city_weather_summary(
                station=st,
                forecast=fc,
                target_date=local_dt.date(),
                now_ts=now_ts,
                peak_tolerance_deg=settings.peak_tolerance_deg,
                trough_tolerance_deg=settings.trough_tolerance_deg,
                prob_threshold=settings.weather_risk_prob_threshold,
                sunset_hour=sunset_h,
                updated_ts=updated_ts,
                is_stale=is_stale,
                is_fallback=is_fallback,
                tracked_observed_max_c=tr_max,
                tracked_observed_min_c=tr_min,
            )
            entry = c._get_station_cache_entry(st)
            ovr = settings.city_overrides.get(st.city)
            policy = station_tradable_policy(st)

            sample_bound = None
            for ev in c._events:
                if ev.verification.station and ev.verification.station.city == st.city and ev.markets:
                    sample_bound = ev.markets[len(ev.markets) // 2].bound
                    break

            peak_preview: dict[str, Any] | None = None
            if sample_bound is not None and policy != "OBSERVE_ONLY":
                pk = evaluate_peak_pass(
                    station=st,
                    truth=truth,
                    forecast=fc,
                    now_ts=now_ts,
                    category="highest",
                    target_bound=sample_bound,
                    hard_min_peak_minute_override=ovr.hard_min_peak_minute if ovr else None,
                )
                peak_preview = {
                    "passed": pk.passed,
                    "reasons": list(pk.reasons),
                    "bias_c": str(pk.bias_c),
                    "severe_storm_blocked": pk.severe_storm_blocked,
                }

            day_fc = [
                {
                    "ts": p.ts,
                    "local_hour": c.clock.now_utc().fromtimestamp(p.ts, tz=tz).strftime("%H:%M"),
                    "temp_c": str(p.temp_c),
                    "precip_prob": str(p.precip_prob),
                    "precip_mm": str(p.precip_mm),
                    "weather_code": p.weather_code,
                    "shortwave_radiation": str(p.shortwave_radiation),
                    "wind_direction_deg": p.wind_direction_deg,
                    "dewpoint_c": str(p.dewpoint_c) if p.dewpoint_c is not None else None,
                    "relative_humidity_pct": (
                        str(p.relative_humidity_pct)
                        if p.relative_humidity_pct is not None
                        else None
                    ),
                    "cloud_cover_pct": (
                        str(p.cloud_cover_pct) if p.cloud_cover_pct is not None else None
                    ),
                }
                for p in fc
                if c.clock.now_utc().fromtimestamp(p.ts, tz=tz).date() == local_dt.date()
            ]
            ai = c._get_ai_assessment(st.city, target_date=local_dt.date(), now_ts=now_ts)
            p_hr = resolve_station_peak_hour(station=st, settings=settings)
            t_hr = ovr.trough_hour if (ovr and ovr.trough_hour is not None) else settings.trough_default_hour
            peak_ok, peak_msg = check_peak_condition(
                summary=summary,
                local_date=local_dt.date(),
                mode=settings.peak_check_mode,
                peak_hour=p_hr,
            )

            bias_c: Decimal | None = None
            bias_level = "LOW"
            if truth.latest_reading is not None and summary.current_temp_c is not None:
                bias_c = (truth.latest_reading.temp_c - summary.current_temp_c).quantize(
                    Decimal("0.1")
                )
                abs_b = abs(bias_c)
                bias_level = (
                    "HIGH" if abs_b > Decimal("1.5") else ("MEDIUM" if abs_b > Decimal("0.5") else "LOW")
                )

            out.append(
                {
                    "city": st.city,
                    "name_cn": st.name_cn,
                    "station_name": st.station_name,
                    "icao": st.icao,
                    "source_type": st.source_type,
                    "tradable_policy": policy,
                    "resolution_url": st.resolution_url,
                    "tz_name": st.tz_name,
                    "local_time": local_dt.strftime("%Y-%m-%d %H:%M"),
                    "lat": st.lat,
                    "lon": st.lon,
                    "elevation_m": st.elevation_m,
                    "unit": st.unit,
                    "schedule_type": st.schedule_type,
                    "is_active_market": st.city in active_cities,
                    "hard_min_peak_minute": (
                        ovr.hard_min_peak_minute
                        if (ovr and ovr.hard_min_peak_minute is not None)
                        else st.hard_min_peak_minute
                    ),
                    "peak_hour": p_hr,
                    "trough_hour": t_hr,
                    "peak_hour_override": ovr.peak_hour if ovr else None,
                    "trough_hour_override": ovr.trough_hour if ovr else None,
                    "is_coastal": (
                        ovr.is_coastal_override
                        if (ovr and ovr.is_coastal_override is not None)
                        else st.is_coastal
                    ),
                    "is_coastal_default": st.is_coastal,
                    "is_coastal_override": ovr.is_coastal_override if ovr else None,
                    "has_onshore_sectors": bool(st.onshore_wind_sectors),
                    "default_foehn_sectors": [list(sec) for sec in st.foehn_wind_sectors],
                    "foehn_sector_start_deg": ovr.foehn_sector_start_deg if ovr else None,
                    "foehn_sector_end_deg": ovr.foehn_sector_end_deg if ovr else None,
                    "enabled": ovr.enabled if ovr else True,
                    "daily_cap_usdc": (
                        str(ovr.daily_cap_usdc)
                        if (ovr and ovr.daily_cap_usdc is not None)
                        else str(settings.default_city_daily_cap_usdc)
                    ),
                    "daily_cap_override_usdc": (
                        str(ovr.daily_cap_usdc)
                        if (ovr and ovr.daily_cap_usdc is not None)
                        else None
                    ),
                    "default_daily_cap_usdc": str(settings.default_city_daily_cap_usdc),
                    "next_poll_in_seconds": max(0, int(entry.expires_ts - now_ts)) if entry else 0,
                    "last_error": entry.last_error if entry else "",
                    "weather_summary": {
                        "current_temp_c": (
                            str(summary.current_temp_c)
                            if summary.current_temp_c is not None
                            else None
                        ),
                        "today_max_c": (
                            str(summary.today_max_c) if summary.today_max_c is not None else None
                        ),
                        "today_min_c": (
                            str(summary.today_min_c) if summary.today_min_c is not None else None
                        ),
                        "max_temp_hour": summary.max_temp_hour,
                        "min_temp_hour": summary.min_temp_hour,
                        "sunset_hour": summary.sunset_hour,
                        "today_max_precip_prob": str(summary.today_max_precip_prob),
                        "today_total_precip_mm": str(summary.today_total_precip_mm),
                        "weather_risk_level": summary.weather_risk_level,
                        "peak_passed": peak_ok,
                        "peak_reason": peak_msg,
                        "bias_c": str(bias_c) if bias_c is not None else None,
                        "bias_level": bias_level,
                    },
                    "truth": self._serialize_truth(truth),
                    "peak_preview": peak_preview,
                    "ai_sentinel": (
                        {
                            "verdict": ai.verdict,
                            "decision": ai.decision,
                            "confidence": ai.confidence,
                            "risk_type": ai.risk_type,
                            "reason": ai.reason,
                        }
                        if ai
                        else None
                    ),
                    "hourly_forecast": day_fc,
                }
            )
        return out
