"""Regression tests for Tier-1 & Tier-2 audit fixes (F-01..F-08, F-11, F-14, F-16)."""

from __future__ import annotations

import json
from datetime import date, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, MagicMock
from zoneinfo import ZoneInfo

import httpx
import pytest
from eth_account import Account
from pydantic import SecretStr

from weabot import cli as cli_mod
from weabot.adapters.ai_sentinel import AiAnomalySentinel
from weabot.adapters.http_factory import HttpClientFactory
from weabot.adapters.polymarket_clob import ClobSubmitResult, OrderSigner, PolymarketClobAdapter
from weabot.adapters.polymarket_ws import PolymarketWsAdapter
from weabot.api.app import create_app
from weabot.config import CityOverride, EnvSettings, RuntimeConfigStore, RuntimeSettings
from weabot.domain.clock import VirtualClock
from weabot.domain.fees import FeeSchedule
from weabot.domain.models import MarketOutcomeSpec, WeatherEventSpec
from weabot.domain.oracle import HourlyForecastPoint, build_station_daily_truth
from weabot.domain.orderbook import OrderBookHub
from weabot.domain.orders import OrderIntent
from weabot.domain.partition import MarketBucketInput, validate_event_partition
from weabot.domain.stations import SettlementRuleVerifier, resolve_station
from weabot.domain.units import build_observation_reading
from weabot.domain.weather_risk import (
    build_city_weather_summary,
    evaluate_high_temp_yes_breach,
)
from weabot.engine.coordinator import TradingCoordinator
from weabot.engine.oms import OrderManagementSystem
from weabot.engine.risk_gate import PreTradeRiskGate, RiskDecision
from weabot.logging_utils import (
    clear_registered_redact_secrets,
    redact_secrets,
    register_redact_secrets,
)
from weabot.persistence.ledger import AsyncLedger
from weabot.strategies.duty_timer import DebounceSustainTimer
from weabot.strategies.fast_reaction import FAST_REACTION_TEMPLATES, FastReactionEngine
from weabot.strategies.low_temp_eliminator import evaluate_low_temp_eliminator
from weabot.strategies.models import StrategyConfig
from weabot.strategies.tail_harvester import evaluate_tail_harvester


def _make_shanghai_event(
    *,
    target_date: date = date(2026, 8, 10),
    tick_size: Decimal = Decimal("0.01"),
    buckets: list[tuple[str, str, str, str]] | None = None,
) -> tuple[Any, WeatherEventSpec]:
    st = resolve_station("Shanghai")
    assert st is not None
    ver = SettlementRuleVerifier.verify("Shanghai", st.resolution_url)
    raw_buckets = buckets or [
        ("m1", "31°C or below", "y31", "n31"),
        ("m2", "32°C", "y32", "n32"),
        ("m3", "33°C or higher", "y33", "n33"),
    ]
    part = validate_event_partition(
        [MarketBucketInput(mid, lbl, lbl, y, n) for mid, lbl, y, n in raw_buckets],
        default_unit="C",
    )
    markets = tuple(
        MarketOutcomeSpec(
            market_id=b.market_id,
            condition_id=f"c_{b.market_id}",
            question=b.question,
            group_item_title=b.group_item_title,
            slug=b.market_id,
            yes_token_id=b.yes_token_id,
            no_token_id=b.no_token_id,
            bound=b.bound,
            tick_size=tick_size,
            min_order_size=Decimal("5"),
            fee_schedule=FeeSchedule(),
        )
        for b in part.buckets
    )
    ev = WeatherEventSpec(
        event_id="ev_sh_audit",
        slug="ev_sh_audit",
        title="Highest temperature in Shanghai?",
        category="highest",
        city_hint="Shanghai",
        target_date=target_date,
        resolution_source=st.resolution_url,
        description="",
        neg_risk=True,
        verification=ver,
        partition=part,
        markets=markets,
    )
    return st, ev


def test_f01_metar_eliminated_blocks_default_settings_and_slims_high_temp_breach() -> None:
    st, ev = _make_shanghai_event()
    tz = ZoneInfo(st.tz_name)
    day = date(2026, 8, 10)
    t_1630 = datetime(2026, 8, 10, 16, 30, tzinfo=tz).timestamp()

    # 1. Airport METAR already observed 31.6°C (settles 32°C -> 31°C bucket is ELIMINATED),
    # while Open-Meteo lags at 30.8°C and default settings have METAR flags OFF.
    r_32 = build_observation_reading(
        obs_ts=int(t_1630 - 300),
        reported_temp_c=Decimal("31.6"),
        settlement_unit="C",
        raw_metar="METAR ZSPD 100825Z 32/24",
    )
    truth_elim = build_station_daily_truth(st, [r_32], target_date=day, now_ts=t_1630)
    fc_lagging = [
        HourlyForecastPoint(
            ts=int(datetime(2026, 8, 10, 14, 0, tzinfo=tz).timestamp()),
            temp_c=Decimal("30.8"),
        ),
        HourlyForecastPoint(ts=int(t_1630), temp_c=Decimal("30.5")),
    ]
    summary_lagging = build_city_weather_summary(
        station=st, forecast=fc_lagging, target_date=day, now_ts=t_1630
    )

    hub = OrderBookHub()
    for m in ev.markets:
        hub.register_pair(m.yes_token_id, m.no_token_id)
    hub.get_or_create("y31").apply_snapshot(
        [(Decimal("0.97"), Decimal("100"))], [(Decimal("0.98"), Decimal("100"))], ts=t_1630
    )
    hub.get_or_create("y32").apply_snapshot(
        [(Decimal("0.02"), Decimal("100"))], [(Decimal("0.03"), Decimal("100"))], ts=t_1630
    )

    taker_strat = StrategyConfig(
        name="DefaultTaker",
        strategy_type="tail_market_taker",
        market_category="highest",
        min_price=Decimal("0.95"),
        max_price=Decimal("0.99"),
        sustain_seconds=0,
    )
    default_settings = RuntimeSettings()
    assert default_settings.metar_hard_gate_enabled is False
    assert default_settings.metar_breach_guard_enabled is False

    evals = evaluate_tail_harvester(
        strategy=taker_strat,
        event=ev,
        truth=truth_elim,
        forecast=fc_lagging,
        book_hub=hub,
        timer=DebounceSustainTimer(),
        now_ts=t_1630,
        settings=default_settings,
        weather_summary=summary_lagging,
    )
    cand_31 = next(c for c in evals if c.token_id == "y31")
    assert cand_31.intent is None
    assert cand_31.conditions["temp_ok"] is False

    # PreTradeRiskGate also blocks BUY YES on mathematically ELIMINATED bucket
    gate = PreTradeRiskGate()
    bad_intent = OrderIntent(
        idempotency_key="k_elim",
        strategy_id="s1",
        strategy_type="tail_market_taker",
        city="Shanghai",
        station_local_date=day.isoformat(),
        event_id=ev.event_id,
        condition_id=ev.markets[0].condition_id,
        market_id=ev.markets[0].market_id,
        market_question=ev.markets[0].question,
        bucket_label=ev.markets[0].bound.label,
        token_id="y31",
        counter_token_id="n31",
        outcome="YES",
        side="BUY",
        order_kind="MARKET_IOC",
        limit_price=Decimal("0.98"),
        amount_usdc=Decimal("10"),
        shares=Decimal("10.2"),
        tick_size=Decimal("0.01"),
        min_order_size=Decimal("5"),
        neg_risk=True,
        post_only=False,
        reason="test",
        created_ts=t_1630,
    )
    dec = gate.evaluate(
        intent=bad_intent,
        event=ev,
        truth=truth_elim,
        settings=default_settings,
        bot_running=True,
        emergency_halted=False,
    )
    assert dec.approved is False
    assert "ELIMINATED" in dec.reason

    # 2. Slimmed evaluate_high_temp_yes_breach:
    # Fresh METAR says 31.0°C (31°C STILL_LIVE), while Open-Meteo falsely overshoots to 31.8°C (>= 31.5°C).
    # With has_fresh_metar=True, Open-Meteo overshoot is skipped; rival bid >= 0.80 still blocks!
    r_31 = build_observation_reading(
        obs_ts=int(t_1630 - 120),
        reported_temp_c=Decimal("31.0"),
        settlement_unit="C",
        raw_metar="METAR ZSPD 100828Z 31/24",
    )
    truth_31_live = build_station_daily_truth(st, [r_31], target_date=day, now_ts=t_1630)
    fc_overshoot = [
        HourlyForecastPoint(
            ts=int(datetime(2026, 8, 10, 14, 0, tzinfo=tz).timestamp()),
            temp_c=Decimal("31.8"),
        ),
        HourlyForecastPoint(ts=int(t_1630), temp_c=Decimal("31.2")),
    ]
    summary_overshoot = build_city_weather_summary(
        station=st, forecast=fc_overshoot, target_date=day, now_ts=t_1630
    )

    # Without fresh METAR -> Open-Meteo fallback blocks (31.8 >= 31.5)
    b_no_metar, _ = evaluate_high_temp_yes_breach(
        target_market=ev.markets[0],
        all_markets=ev.markets,
        best_bid_by_yes_token={"y31": Decimal("0.97"), "y32": Decimal("0.02"), "y33": None},
        summary=summary_overshoot,
        has_fresh_metar=False,
    )
    assert b_no_metar is True

    # With fresh METAR -> skips Open-Meteo false positive, passes!
    b_fresh_metar, _ = evaluate_high_temp_yes_breach(
        target_market=ev.markets[0],
        all_markets=ev.markets,
        best_bid_by_yes_token={"y31": Decimal("0.97"), "y32": Decimal("0.02"), "y33": None},
        summary=summary_overshoot,
        has_fresh_metar=True,
    )
    assert b_fresh_metar is False

    # Rival higher bucket bid >= 0.80 STILL blocks even with fresh METAR
    b_rival, _ = evaluate_high_temp_yes_breach(
        target_market=ev.markets[0],
        all_markets=ev.markets,
        best_bid_by_yes_token={"y31": Decimal("0.97"), "y32": Decimal("0.82"), "y33": None},
        summary=summary_overshoot,
        has_fresh_metar=True,
    )
    assert b_rival is True

    evals_saved = evaluate_tail_harvester(
        strategy=taker_strat,
        event=ev,
        truth=truth_31_live,
        forecast=fc_overshoot,
        book_hub=hub,
        timer=DebounceSustainTimer(),
        now_ts=t_1630,
        settings=default_settings,
        weather_summary=summary_overshoot,
    )
    cand_saved = next(c for c in evals_saved if c.token_id == "y31")
    assert cand_saved.conditions["temp_ok"] is True
    assert cand_saved.intent is not None


def test_f01_low_temp_eliminator_highest_validates_temperature_elimination() -> None:
    st, ev = _make_shanghai_event()
    tz = ZoneInfo(st.tz_name)
    day = date(2026, 8, 10)
    t_1400 = datetime(2026, 8, 10, 14, 0, tzinfo=tz).timestamp()

    hub = OrderBookHub()
    hub.register_pair("y31", "n31")
    hub.get_or_create("y31").apply_snapshot(
        [(Decimal("0.02"), Decimal("100"))], [(Decimal("0.03"), Decimal("100"))], ts=t_1400
    )
    strat_no = StrategyConfig(
        name="HighNo",
        strategy_type="low_temp_no",
        market_category="highest",
        min_price=Decimal("0.001"),
        max_price=Decimal("0.10"),
        no_max_price=Decimal("0.99"),
        sustain_seconds=0,
    )

    # 1. Fresh METAR shows 30.5°C (31°C or below is STILL_LIVE) -> must block BUY NO under default settings!
    r_cold = build_observation_reading(
        obs_ts=int(t_1400 - 120),
        reported_temp_c=Decimal("30.5"),
        settlement_unit="C",
        raw_metar="METAR ZSPD 100558Z 31/22",
    )
    truth_live = build_station_daily_truth(st, [r_cold], target_date=day, now_ts=t_1400)
    fc_warm_nwp = [HourlyForecastPoint(ts=int(t_1400), temp_c=Decimal("33.0"))]
    res_metar_live = evaluate_low_temp_eliminator(
        strategy=strat_no,
        event=ev,
        truth=truth_live,
        forecast=fc_warm_nwp,
        book_hub=hub,
        timer=DebounceSustainTimer(),
        now_ts=t_1400,
    )
    assert res_metar_live[0].intent is None
    assert res_metar_live[0].conditions["peak"] is False

    # 2. Missing METAR + cold snap (Open-Meteo observed max 31.2°C < 31.5 + 0.5 = 32.0°C) -> must block BUY NO!
    truth_empty = build_station_daily_truth(st, [], target_date=day, now_ts=t_1400)
    fc_cold_snap = [HourlyForecastPoint(ts=int(t_1400), temp_c=Decimal("31.2"))]
    res_cold_snap = evaluate_low_temp_eliminator(
        strategy=strat_no,
        event=ev,
        truth=truth_empty,
        forecast=fc_cold_snap,
        book_hub=hub,
        timer=DebounceSustainTimer(),
        now_ts=t_1400,
    )
    assert res_cold_snap[0].intent is None
    assert res_cold_snap[0].conditions["peak"] is False


class _TradesAwareGateway:
    def __init__(self) -> None:
        self.is_ready = True
        self.submit_result: ClobSubmitResult | None = None
        self.remote_orders: dict[str, dict[str, Any]] = {}
        self.trades: list[dict[str, Any]] = []

    def prepare_order(self, intent: OrderIntent, *, chain_expiration_ts: int) -> tuple[Any, str]:
        return {"intent": intent.idempotency_key}, f"0x{'1a' * 32}"

    async def submit_order(
        self, prepared: Any, order_hash: str, *, intent: OrderIntent, is_limit: bool
    ) -> ClobSubmitResult:
        assert self.submit_result is not None
        return self.submit_result

    async def get_order(self, clob_order_id: str) -> dict[str, Any] | None:
        return self.remote_orders.get(clob_order_id)

    async def lookup_order(self, order_id_or_hash: str) -> tuple[str, dict[str, Any] | None]:
        r = self.remote_orders.get(order_id_or_hash)
        return ("FOUND", r) if r is not None else ("NOT_FOUND", None)

    async def get_open_orders(self) -> list[dict[str, Any]]:
        return []

    async def get_trades(self) -> list[dict[str, Any]]:
        return list(self.trades)

    async def cancel_orders(self, clob_order_ids: list[str]) -> bool:
        return True

    async def cancel_all(self) -> bool:
        return True


@pytest.mark.asyncio
async def test_f02_oms_reconciles_actual_trade_vwap_and_live_open_initial_fill(
    tmp_path: Path,
) -> None:
    clock = VirtualClock(1_700_000_000.0)
    ledger = AsyncLedger(db_path=tmp_path / "live.db")
    await ledger.init()
    gw = _TradesAwareGateway()
    oms = OrderManagementSystem(clock=clock, ledger=ledger, gateway=gw)

    try:
        # 1. Non-postOnly limit BUY returns LIVE_OPEN with immediate partial fill 6 @ 0.88 (limit 0.92)
        buy_intent = OrderIntent(
            idempotency_key="f02_buy",
            strategy_id="s1",
            strategy_type="tail_market_taker",
            city="Shanghai",
            station_local_date="2026-08-10",
            event_id="ev1",
            condition_id="c1",
            market_id="m1",
            market_question="Q?",
            bucket_label="31°C",
            token_id="y31",
            counter_token_id="n31",
            outcome="YES",
            side="BUY",
            order_kind="LIMIT_GTC",
            limit_price=Decimal("0.92"),
            amount_usdc=Decimal("9.20"),
            shares=Decimal("10"),
            tick_size=Decimal("0.01"),
            min_order_size=Decimal("5"),
            neg_risk=True,
            post_only=False,
            reason="cross spread",
            created_ts=clock.now_ts(),
        )
        gw.submit_result = ClobSubmitResult(
            mapped_state="LIVE_OPEN",
            clob_order_id="clob_buy_1",
            order_hash=f"0x{'1a' * 32}",
            filled_shares=Decimal("6"),
            avg_fill_price=Decimal("0.88"),
            error_msg="",
            raw_status="live",
        )
        out_buy = await oms.submit_intent(
            intent=buy_intent,
            risk=RiskDecision(True, "OK", buy_intent, Decimal("100"), Decimal("100")),
            allow_multi_same_side=False,
            wallet_cash_usdc=Decimal("100"),
        )
        assert out_buy.state == "PARTIALLY_FILLED"
        assert out_buy.order_id is not None
        row1 = await ledger.get_order(out_buy.order_id)
        assert row1 is not None
        assert Decimal(row1["shares_filled"]) == Decimal("6")
        assert Decimal(row1["avg_fill_price"]) == Decimal("0.88")

        # Remaining 4 shares fill later at 0.90; remote /data/order only reports limit price 0.92!
        # /data/trades has 6@0.88 + 4@0.90 -> marginal price for delta 4 shares must be 0.90, cumulative avg 0.888!
        gw.remote_orders["clob_buy_1"] = {
            "id": "clob_buy_1",
            "status": "matched",
            "price": "0.92",
            "size_matched": "10",
        }
        gw.trades = [
            {"taker_order_id": "clob_buy_1", "size": "6", "price": "0.88"},
            {"taker_order_id": "clob_buy_1", "size": "4", "price": "0.90"},
        ]
        await oms.reconcile_open_orders()
        row_done = await ledger.get_order(out_buy.order_id)
        assert row_done is not None
        assert row_done["state"] == "FILLED"
        assert Decimal(row_done["avg_fill_price"]) == Decimal("0.888")

        # 2. Delayed market SELL with 10% slippage cushion (limit 0.81, actual trade 0.90)
        sell_intent = OrderIntent(
            idempotency_key="f02_sell",
            strategy_id="manual",
            strategy_type="manual_close",
            city="Shanghai",
            station_local_date="2026-08-10",
            event_id="ev1",
            condition_id="c1",
            market_id="m1",
            market_question="Q?",
            bucket_label="31°C",
            token_id="y31",
            counter_token_id="n31",
            outcome="YES",
            side="SELL",
            order_kind="MARKET_IOC",
            limit_price=Decimal("0.81"),
            amount_usdc=Decimal("8.10"),
            shares=Decimal("10"),
            tick_size=Decimal("0.01"),
            min_order_size=Decimal("5"),
            neg_risk=True,
            post_only=False,
            reason="close with slippage pad",
            created_ts=clock.now_ts(),
        )
        gw.submit_result = ClobSubmitResult(
            mapped_state="LIVE_DELAYED",
            clob_order_id="clob_sell_1",
            order_hash=f"0x{'2b' * 32}",
            filled_shares=Decimal("0"),
            avg_fill_price=Decimal("0"),
            error_msg="",
            raw_status="delayed",
        )
        out_sell = await oms.submit_intent(
            intent=sell_intent,
            risk=RiskDecision(True, "OK", sell_intent, Decimal("100"), Decimal("100")),
            allow_multi_same_side=False,
            wallet_cash_usdc=Decimal("100"),
        )
        assert out_sell.state == "LIVE_DELAYED"
        assert out_sell.order_id is not None

        gw.remote_orders["clob_sell_1"] = {
            "id": "clob_sell_1",
            "status": "matched",
            "price": "0.81",
            "size_matched": "10",
        }
        gw.trades = [{"taker_order_id": "clob_sell_1", "size": "10", "price": "0.90"}]
        await oms.reconcile_open_orders()

        sell_row = await ledger.get_order(out_sell.order_id)
        assert sell_row is not None
        assert Decimal(sell_row["avg_fill_price"]) == Decimal("0.90")
        acct = await ledger.get_account_summary()
        # Bought 10 @ 0.888 ($8.88), sold 10 @ 0.90 ($9.00) -> +$0.12 realized PnL (NOT -$0.78!)
        assert Decimal(acct["realized_pnl_usdc"]) == Decimal("0.12")
    finally:
        await ledger.close()


def test_f03_dynamic_0001_tick_size_in_tail_harvester_and_low_temp_eliminator() -> None:
    # Gamma catalog has stale tick_size = 0.01, while book_hub has live dynamic tick_size = 0.001
    st, ev = _make_shanghai_event(tick_size=Decimal("0.01"))
    tz = ZoneInfo(st.tz_name)
    day = date(2026, 8, 10)
    t_1630 = datetime(2026, 8, 10, 16, 30, tzinfo=tz).timestamp()

    fc = [
        HourlyForecastPoint(
            ts=int(datetime(2026, 8, 10, 14, 0, tzinfo=tz).timestamp()),
            temp_c=Decimal("32.0"),
        ),
        HourlyForecastPoint(ts=int(t_1630), temp_c=Decimal("31.5")),
    ]
    truth_empty = build_station_daily_truth(st, [], target_date=day, now_ts=t_1630)

    hub = OrderBookHub()
    for m in ev.markets:
        hub.register_pair(m.yes_token_id, m.no_token_id)
    # 32°C YES trades at 0.981 / 0.985 (4 ticks of 0.001)
    hub.set_tick_size("y32", Decimal("0.001"))
    hub.get_or_create("y32").apply_snapshot(
        [(Decimal("0.981"), Decimal("100")), (Decimal("0.975"), Decimal("100"))],
        [(Decimal("0.985"), Decimal("100"))],
        ts=t_1630,
    )
    # 31°C YES trades at 0.005 / 0.008 -> implied NO ask = 0.995
    hub.set_tick_size("y31", Decimal("0.001"))
    hub.set_tick_size("n31", Decimal("0.001"))
    hub.get_or_create("y31").apply_snapshot(
        [(Decimal("0.005"), Decimal("100"))],
        [(Decimal("0.008"), Decimal("100"))],
        ts=t_1630,
    )

    maker_strat = StrategyConfig(
        name="Maker0001",
        strategy_type="tail_limit_maker",
        market_category="highest",
        min_price=Decimal("0.97"),
        max_limit_price=Decimal("0.995"),
        strict_maker=True,
        min_bid2_price_enabled=False,
        sustain_seconds=0,
    )
    maker_evals = evaluate_tail_harvester(
        strategy=maker_strat,
        event=ev,
        truth=truth_empty,
        forecast=fc,
        book_hub=hub,
        timer=DebounceSustainTimer(),
        now_ts=t_1630,
    )
    c_maker = next(c for c in maker_evals if c.token_id == "y32")
    assert c_maker.intent is not None
    assert c_maker.intent.tick_size == Decimal("0.001")
    assert c_maker.intent.limit_price == Decimal("0.982")

    no_strat = StrategyConfig(
        name="No0001",
        strategy_type="low_temp_no",
        market_category="highest",
        min_price=Decimal("0.001"),
        max_price=Decimal("0.10"),
        no_max_price=Decimal("0.996"),
        sustain_seconds=0,
        require_fresh_metar=False,  # exercise the legacy NWP fallback path
    )
    no_evals = evaluate_low_temp_eliminator(
        strategy=no_strat,
        event=ev,
        truth=truth_empty,
        forecast=fc,
        book_hub=hub,
        timer=DebounceSustainTimer(),
        now_ts=t_1630,
    )
    assert no_evals[0].intent is not None
    assert no_evals[0].intent.tick_size == Decimal("0.001")
    assert no_evals[0].best_ask == Decimal("0.995")


def test_f04_fast_reaction_rebound_preserves_watch_and_aligns_negative_bounds_and_metar() -> None:
    # 1. Transient spread / ask overshoot at hold expiry reverts to SEEKING_BOTTOM instead of losing context
    st, ev = _make_shanghai_event()
    tz = ZoneInfo(st.tz_name)
    day = date(2026, 8, 10)
    t0 = datetime(2026, 8, 10, 16, 30, tzinfo=tz).timestamp()

    r_obs = build_observation_reading(
        obs_ts=int(t0 - 300),
        reported_temp_c=Decimal("32.0"),
        settlement_unit="C",
        raw_metar="METAR ZSPD 100825Z 32/24",
    )
    truth = build_station_daily_truth(st, [r_obs], target_date=day, now_ts=t0)
    fc = [
        HourlyForecastPoint(
            ts=int(datetime(2026, 8, 10, 14, 0, tzinfo=tz).timestamp()),
            temp_c=Decimal("32.0"),
        ),
        HourlyForecastPoint(
            ts=int(datetime(2026, 8, 10, 18, 0, tzinfo=tz).timestamp()),
            temp_c=Decimal("31.0"),
        ),
    ]
    summary = build_city_weather_summary(station=st, forecast=fc, target_date=day, now_ts=t0)

    tpl = next(t for t in FAST_REACTION_TEMPLATES if t["key"] == "high_pullback_rebound_yes")
    strat = StrategyConfig(name="Pullback", **tpl["config"])

    hub = OrderBookHub()
    for m in ev.markets:
        hub.register_pair(m.yes_token_id, m.no_token_id)
    hub.get_or_create("y32").apply_snapshot(
        [(Decimal("0.96"), Decimal("80"))], [(Decimal("0.97"), Decimal("80"))], ts=t0
    )
    hub.get_or_create("y33").apply_snapshot(
        [(Decimal("0.02"), Decimal("80"))], [(Decimal("0.03"), Decimal("80"))], ts=t0
    )

    engine = FastReactionEngine(book_hub=hub)
    engine.sync_context(
        events=[ev],
        summaries_by_event={ev.event_id: summary},
        strategies=[strat],
        settings=RuntimeSettings(fast_reaction_enabled=True),
        now_ts=t0,
        truths_by_event={ev.event_id: truth},
    )
    engine.on_ws_book_tick("y32", t0 + 1.0)
    # Dip to 0.85 -> SEEKING_BOTTOM
    hub.get_or_create("y32").apply_snapshot(
        [(Decimal("0.84"), Decimal("80"))], [(Decimal("0.85"), Decimal("80"))], ts=t0 + 2.0
    )
    engine.on_ws_book_tick("y32", t0 + 2.0)
    # Rebound to ask 0.89 -> enters HOLD_CONFIRM
    hub.get_or_create("y32").apply_snapshot(
        [(Decimal("0.88"), Decimal("80"))], [(Decimal("0.89"), Decimal("80"))], ts=t0 + 3.0
    )
    engine.on_ws_book_tick("y32", t0 + 3.0)
    # Right before 2s confirm poll, ask flickers to 0.94 (> 0.93 max) without an intermediate tick
    hub.get_or_create("y32").apply_snapshot(
        [(Decimal("0.90"), Decimal("80"))], [(Decimal("0.94"), Decimal("80"))], ts=t0 + 5.1
    )
    assert engine.poll_due_rebounds(t0 + 5.1) == []
    assert len(engine._pending_rebounds) == 1  # Preserved!

    # Ask settles back to 0.91 -> re-enters HOLD_CONFIRM and succeeds after 2s!
    hub.get_or_create("y32").apply_snapshot(
        [(Decimal("0.89"), Decimal("80"))], [(Decimal("0.91"), Decimal("80"))], ts=t0 + 6.0
    )
    engine.on_ws_book_tick("y32", t0 + 6.0)
    emitted = engine.poll_due_rebounds(t0 + 8.2)
    assert len(emitted) == 1
    assert emitted[0].limit_price == Decimal("0.91")

    # 2. METAR actual_max_u fusion: Open-Meteo says 31.8°C, but METAR observed 32.3°C (inside 0.3°C upper buffer of 32.5°C)
    r_hot = build_observation_reading(
        obs_ts=int(t0 - 120),
        reported_temp_c=Decimal("32.3"),
        settlement_unit="C",
        raw_metar="METAR ZSPD 100828Z 32/24",
    )
    truth_hot = build_station_daily_truth(st, [r_hot], target_date=day, now_ts=t0)
    engine.sync_context(
        events=[ev],
        summaries_by_event={ev.event_id: summary},
        strategies=[strat],
        settings=RuntimeSettings(fast_reaction_enabled=True),
        now_ts=t0,
        truths_by_event={ev.event_id: truth_hot},
    )
    ok_hot, reason_hot = engine._check_buy_yes_safeguards(
        strat=strat,
        event=ev,
        market=ev.markets[1],
        cur_price=Decimal("0.88"),
        summary=summary,
        now_ts=t0,
    )
    assert ok_hot is False
    assert "缓冲危险区" in reason_hot

    # 3. Winter negative bucket (-5°C): under ROUND_HALF_UP, -4.5°C rounds to -5°C (still in -5°C bucket!)
    _, ev_winter = _make_shanghai_event(
        target_date=date(2026, 1, 15),
        buckets=[
            ("w1", "-6°C or below", "ym6", "nm6"),
            ("w2", "-5°C", "ym5", "nm5"),
            ("w3", "-4°C or higher", "ym4", "nm4"),
        ],
    )
    t_win = datetime(2026, 1, 15, 16, 30, tzinfo=tz).timestamp()
    r_neg45 = build_observation_reading(
        obs_ts=int(t_win - 120),
        reported_temp_c=Decimal("-4.5"),
        settlement_unit="C",
        raw_metar="METAR ZSPD 150828Z M05/M10",
    )
    truth_win = build_station_daily_truth(st, [r_neg45], target_date=date(2026, 1, 15), now_ts=t_win)
    fc_win = [
        HourlyForecastPoint(
            ts=int(datetime(2026, 1, 15, 14, 0, tzinfo=tz).timestamp()),
            temp_c=Decimal("-4.5"),
        ),
        HourlyForecastPoint(
            ts=int(datetime(2026, 1, 15, 18, 0, tzinfo=tz).timestamp()),
            temp_c=Decimal("-6.0"),
        ),
    ]
    summary_win = build_city_weather_summary(
        station=st, forecast=fc_win, target_date=date(2026, 1, 15), now_ts=t_win
    )
    strat_no_buf = StrategyConfig(
        **{**strat.model_dump(), "rebound_upper_temp_buffer_c": Decimal("0")}
    )
    hub_win = OrderBookHub()
    for m in ev_winter.markets:
        hub_win.register_pair(m.yes_token_id, m.no_token_id)
    hub_win.get_or_create("ym4").apply_snapshot(
        [(Decimal("0.01"), Decimal("50"))], [(Decimal("0.02"), Decimal("50"))], ts=t_win
    )
    eng_win = FastReactionEngine(book_hub=hub_win)
    eng_win.sync_context(
        events=[ev_winter],
        summaries_by_event={ev_winter.event_id: summary_win},
        strategies=[strat_no_buf],
        settings=RuntimeSettings(fast_reaction_enabled=True),
        now_ts=t_win,
        truths_by_event={ev_winter.event_id: truth_win},
    )
    ok_neg45, msg_neg45 = eng_win._check_buy_yes_safeguards(
        strat=strat_no_buf,
        event=ev_winter,
        market=ev_winter.markets[1],  # -5°C bucket
        cur_price=Decimal("0.88"),
        summary=summary_win,
        now_ts=t_win,
    )
    assert ok_neg45 is True, msg_neg45


@pytest.mark.asyncio
async def test_f05_ws_unsubscribe_invalidates_snapshot_and_hub_prunes_tokens() -> None:
    hub = OrderBookHub()
    hub.register_pair("y_keep", "n_keep")
    hub.register_pair("y_old", "n_old")
    hub.set_tick_size("y_old", Decimal("0.001"))
    hub.get_or_create("y_keep").apply_snapshot(
        [(Decimal("0.90"), Decimal("50"))], [(Decimal("0.92"), Decimal("50"))], ts=100.0
    )
    hub.get_or_create("y_old").apply_snapshot(
        [(Decimal("0.50"), Decimal("50"))], [(Decimal("0.52"), Decimal("50"))], ts=100.0
    )
    assert hub.get_or_create("y_old").has_snapshot is True

    ws_adapter = PolymarketWsAdapter(hub, VirtualClock(100.0))
    fake_ws = MagicMock()
    sent_frames: list[dict[str, Any]] = []
    fake_ws.send = AsyncMock(side_effect=lambda raw: sent_frames.append(json.loads(raw)))
    ws_adapter._ws = fake_ws
    ws_adapter._channel_initialized = True
    ws_adapter._subscribed = {"y_keep", "y_old"}

    # Unsubscribe y_old -> must immediately invalidate y_old snapshot and clear stale bids/asks
    await ws_adapter.set_subscriptions(["y_keep"])
    assert any(f.get("operation") == "unsubscribe" and "y_old" in f["assets_ids"] for f in sent_frames)
    old_book = hub.get_or_create("y_old")
    assert old_book.has_snapshot is False
    assert old_book.bids == {}
    assert old_book.asks == {}

    # Prune inactive tokens from OrderBookHub & PolymarketClobAdapter
    hub.prune_tokens({"y_keep", "n_keep"})
    assert hub.get("y_old") is None
    assert hub.get_tick_size("y_old") is None

    env = EnvSettings(_env_file=None)
    clob = PolymarketClobAdapter(HttpClientFactory(env), env, OrderSigner(env))
    clob._book_tick_sizes["y_keep"] = Decimal("0.01")
    clob._book_tick_sizes["y_old"] = Decimal("0.001")
    clob.prune_tokens({"y_keep", "n_keep"})
    assert clob.get_book_tick_size("y_keep") == Decimal("0.01")
    assert clob.get_book_tick_size("y_old") is None


@pytest.mark.asyncio
async def test_f06_f08_f11_f14_f16_and_f07_cli_matching(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    # F-07: cli.py verified Weabot cmdline matching supports `weabot` entrypoint and rejects unrelated
    assert cli_mod._is_verified_weabot_cmdline("python -m weabot.cli") is True
    assert cli_mod._is_verified_weabot_cmdline("/opt/weabot/.venv/bin/python /opt/weabot/.venv/bin/weabot") is True
    assert cli_mod._is_verified_weabot_cmdline(r'"E:\Weabot\.venv\Scripts\python.exe" "E:\Weabot\.venv\Scripts\weabot-script.py"') is True
    assert cli_mod._is_verified_weabot_cmdline(r'"E:\Weabot\.venv\Scripts\weabot.exe"') is True
    assert cli_mod._is_verified_weabot_cmdline("nginx: master process") is False
    assert cli_mod._is_verified_weabot_cmdline("vim /tmp/weabot_notes.txt") is False

    # F-14: precise secret redaction preserves order_hash / clob_order_id while scrubbing bare keys & sk-...
    clear_registered_redact_secrets()
    pk = Account.create().key.to_0x_hex()
    bare_pk = pk[2:]
    register_redact_secrets(pk, "my_custom_auth_tok_99")
    order_hash = "0x" + ("cd" * 32)
    clob_id = "0x" + ("ef" * 32)
    unlabeled_hex = "0x" + ("12" * 32)
    sample = (
        f"order_hash={order_hash} clob_id={clob_id} order {order_hash} "
        f"bare={bare_pk} auth=my_custom_auth_tok_99 X-API-Token: hdr_secret_1 "
        f"ai=sk-abcdefghijklmnopqrstuvwxyz123456 raw={unlabeled_hex}"
    )
    redacted = redact_secrets(sample)
    assert order_hash in redacted
    assert clob_id in redacted
    assert bare_pk not in redacted
    assert "my_custom_auth_tok_99" not in redacted
    assert "hdr_secret_1" not in redacted
    assert "sk-abcdefghijklmnopqrstuvwxyz123456" not in redacted
    assert unlabeled_hex not in redacted

    # F-06 & F-11: stations view override fields + PUT /api/settings live forecast_sync_seconds update
    env = EnvSettings(
        _env_file=None,
        HOST="127.0.0.1",
        API_AUTH_TOKEN=SecretStr("tok_audit_test"),
        POLYMARKET_PRIVATE_KEY=SecretStr(pk),
        WEABOT_DATA_DIR=tmp_path / "data",
        WEABOT_LOG_DIR=tmp_path / "logs",
    )
    app = create_app(env=env, start_coordinator=False)
    headers = {"Authorization": "Bearer tok_audit_test"}
    async with app.router.lifespan_context(app):
        coord: TradingCoordinator = app.state.coordinator
        coord.runtime_store.mutate_city_overrides(
            lambda ovr: ovr.__setitem__(
                "Shanghai",
                CityOverride(enabled=True, daily_cap_usdc=Decimal("200")),
            )
        )
        stations = coord.get_stations_view()
        sh_view = next(s for s in stations if s["city"] == "Shanghai")
        lon_view = next(s for s in stations if s["city"] == "London")
        assert sh_view["daily_cap_usdc"] == "200"
        assert sh_view["daily_cap_override_usdc"] == "200"
        assert sh_view["peak_hour"] == 15
        assert lon_view["peak_hour"] == 16
        assert sh_view["peak_hour_override"] is None
        assert sh_view["trough_hour_override"] is None
        assert lon_view["daily_cap_override_usdc"] is None

        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
            r_put = await client.put(
                "/api/settings",
                json={"forecast_sync_seconds": 300},
                headers=headers,
            )
            assert r_put.status_code == 200
            assert coord.open_meteo._cache_ttl == 300.0

        # F-08: _recent_filled_buy_debits retained at 60s (>35s, <=120s) during slow Polygon settlement
        vclock = VirtualClock(1_000_000.0)
        coord.clock = vclock
        coord._record_filled_buy_debit(Decimal("8.00"), ts=1_000_000.0)
        vclock.set_ts(1_000_060.0)
        coord.clob.get_onchain_balances = AsyncMock(  # type: ignore[method-assign]
            return_value={
                "query_success": True,
                "usdc_collateral": Decimal("50.00"),
                "usdc_total": Decimal("50.00"),
                "pol": Decimal("1.0"),
            }
        )
        coord.clob.get_remote_position_value = AsyncMock(  # type: ignore[method-assign]
            return_value={"query_success": True, "position_value_usdc": Decimal("0")}
        )
        await coord.refresh_account_balances()
        assert coord._live_wallet_cash_usdc == Decimal("42.00")

        # F-16: AiAnomalySentinel runs assert_safe_ai_url via asyncio.to_thread without blocking
        thread_calls: list[str] = []
        import weabot.adapters.ai_sentinel as ai_mod

        orig_to_thread = ai_mod.asyncio.to_thread

        async def _spy_to_thread(fn: Any, *args: Any, **kwargs: Any) -> Any:
            thread_calls.append(getattr(fn, "__name__", str(fn)))
            return await orig_to_thread(fn, *args, **kwargs)

        monkeypatch.setattr(ai_mod.asyncio, "to_thread", _spy_to_thread)
        sentinel = AiAnomalySentinel(coord.http_factory, env, runtime_store=RuntimeConfigStore(tmp_path / "rt2.json"))
        res_bad = await sentinel.test_connection(base_url="http://127.0.0.1:11434/v1", api_key="k")
        assert res_bad["ok"] is False
        assert "assert_safe_ai_url" in thread_calls
