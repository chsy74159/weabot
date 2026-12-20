"""Regression tests for strategy & oracle review findings S-03, S-04, and S-05."""

from __future__ import annotations

from datetime import date, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import pytest

from weabot.adapters.ai_sentinel import SentinelAssessment
from weabot.adapters.noaa_metar import StationMetarCacheEntry
from weabot.adapters.polymarket_clob import ClobSubmitResult
from weabot.config import EnvSettings, RuntimeConfigStore, RuntimeSettings
from weabot.domain.clock import VirtualClock
from weabot.domain.fees import FeeSchedule
from weabot.domain.models import MarketOutcomeSpec, WeatherEventSpec
from weabot.domain.oracle import HourlyForecastPoint, build_station_daily_truth
from weabot.domain.orderbook import OrderBookHub
from weabot.domain.orders import OrderIntent
from weabot.domain.partition import MarketBucketInput, validate_event_partition
from weabot.domain.stations import SettlementRuleVerifier, resolve_station
from weabot.domain.units import build_observation_reading
from weabot.engine.coordinator import TradingCoordinator
from weabot.engine.oms import OrderManagementSystem
from weabot.engine.risk_gate import RiskDecision
from weabot.persistence.ledger import AsyncLedger
from weabot.persistence.strategy_store import StrategyStore
from weabot.strategies.duty_timer import DebounceSustainTimer, RollingDutyCycleTimer
from weabot.strategies.models import StrategyConfig
from weabot.strategies.tail_harvester import compute_maker_limit_price, evaluate_tail_harvester


def _make_london_highest_event(
    *,
    event_id: str = "ev_lon_s03",
    target_date: date = date(2026, 7, 10),
    tick_size: Decimal = Decimal("0.01"),
) -> WeatherEventSpec:
    st = resolve_station("London")
    assert st is not None
    ver = SettlementRuleVerifier.verify("London", st.resolution_url)
    part = validate_event_partition(
        [
            MarketBucketInput("m1", "19°C or below", "19°C or below", "y19", "n19"),
            MarketBucketInput("m2", "20°C", "20°C", "y20", "n20"),
            MarketBucketInput("m3", "21°C or higher", "21°C or higher", "y21", "n21"),
        ],
        default_unit="C",
    )
    markets = tuple(
        MarketOutcomeSpec(
            market_id=b.market_id,
            condition_id=f"c_{b.market_id}",
            question=b.question,
            group_item_title=b.group_item_title,
            slug=b.market_id,
            bound=b.bound,
            yes_token_id=b.yes_token_id,
            no_token_id=b.no_token_id,
            tick_size=tick_size,
            min_order_size=Decimal("5"),
            fee_schedule=FeeSchedule(),
            accepting_orders=True,
            closed=False,
            resolved=False,
            winning_outcome=None,
        )
        for b in part.buckets
    )
    return WeatherEventSpec(
        event_id=event_id,
        slug=event_id,
        title="Highest temperature in London on July 10?",
        category="highest",
        city_hint="London",
        target_date=target_date,
        resolution_source=st.resolution_url,
        description="",
        neg_risk=True,
        closed=False,
        verification=ver,
        partition=part,
        markets=markets,
        liquidity=Decimal("5000"),
        volume=Decimal("10000"),
    )


class _MockLiveGateway:
    is_ready = True

    def __init__(self, *, fill_market_ioc: bool = True) -> None:
        self.fill_market_ioc = fill_market_ioc
        self.submitted: list[OrderIntent] = []
        self.cancelled_ids: list[str] = []
        self.statuses: dict[str, str] = {}

    def prepare_order(
        self, intent: OrderIntent, *, chain_expiration_ts: int
    ) -> tuple[dict[str, Any], str]:
        return {"intent": intent}, f"0xh_{intent.idempotency_key}"

    async def submit_order(
        self, prepared: Any, order_hash: str, *, intent: OrderIntent, is_limit: bool
    ) -> ClobSubmitResult:
        self.submitted.append(intent)
        cid = f"clob_{len(self.submitted)}"
        if not is_limit and self.fill_market_ioc:
            self.statuses[cid] = "matched"
            return ClobSubmitResult(
                mapped_state="FILLED",
                clob_order_id=cid,
                order_hash=order_hash,
                filled_shares=intent.shares,
                avg_fill_price=intent.limit_price,
                error_msg="",
                raw_status="matched",
            )
        self.statuses[cid] = "live"
        return ClobSubmitResult(
            mapped_state="LIVE_OPEN",
            clob_order_id=cid,
            order_hash=order_hash,
            filled_shares=Decimal("0"),
            avg_fill_price=Decimal("0"),
            error_msg="",
            raw_status="live",
        )

    async def get_order(self, order_id: str) -> dict[str, Any] | None:
        return {
            "id": order_id,
            "status": self.statuses.get(order_id, "live"),
            "size_matched": "0",
            "price": "0.95",
        }

    async def get_open_orders(self) -> list[dict[str, Any]] | None:
        return []

    async def get_trades(self) -> list[dict[str, Any]] | None:
        return []

    async def cancel_orders(self, order_ids: list[str]) -> bool:
        self.cancelled_ids.extend(order_ids)
        for oid in order_ids:
            self.statuses[oid] = "canceled"
        return True

    async def cancel_all(self) -> bool:
        return True


async def _make_coord(
    tmp_path: Path, clock: VirtualClock
) -> tuple[TradingCoordinator, _MockLiveGateway]:
    env = EnvSettings(
        _env_file=None,
        WEABOT_DATA_DIR=tmp_path / "data",
        WEABOT_LOG_DIR=tmp_path / "logs",
    )
    rt = RuntimeConfigStore(tmp_path / "data" / "runtime_config.json")
    ss = StrategyStore(tmp_path / "data" / "strategies.db")
    ld = AsyncLedger(db_path=tmp_path / "data" / "live.db")
    await ss.init()
    await ld.init()
    coord = TradingCoordinator(env=env, runtime_store=rt, strategy_store=ss, ledger=ld, clock=clock)
    gw = _MockLiveGateway()
    coord.oms = OrderManagementSystem(clock=clock, ledger=ld, gateway=gw)
    coord.bot_running = True
    coord._live_wallet_cash_usdc = Decimal("500")

    async def _noop_balances() -> dict[str, bool]:
        return {"balance_ok": True, "position_value_ok": True}

    async def _noop_hydrate(tokens: list[str]) -> None:
        return None

    async def _noop_subs(tokens: list[str]) -> None:
        return None

    coord.refresh_account_balances = _noop_balances  # type: ignore[method-assign]
    coord._hydrate_missing_orderbooks = _noop_hydrate  # type: ignore[method-assign]
    coord.clob_ws.set_subscriptions = _noop_subs  # type: ignore[method-assign]
    return coord, gw


# ===========================================================================
# S-03: Guardian stop-loss / manual close anti-whipsaw cooldown, BUY timer
#       reset, and TailHarvester <-> PositionGuardian threshold alignment
# ===========================================================================


def test_s03_tail_harvester_aligns_rival_and_thermal_slope_with_guardian() -> None:
    st = resolve_station("London")
    assert st is not None
    tz = ZoneInfo(st.tz_name)
    t_1700 = datetime(2026, 7, 10, 17, 0, tzinfo=tz).timestamp()
    t_1720 = datetime(2026, 7, 10, 17, 20, tzinfo=tz).timestamp()
    ev = _make_london_highest_event()

    strat = StrategyConfig(
        id="s_tail",
        name="TailTaker",
        strategy_type="tail_market_taker",
        market_category="highest",
        min_price=Decimal("0.90"),
        max_price=Decimal("0.99"),
        sustain_seconds=0,
        weather_risk_enabled=False,
    )
    settings_guardian = RuntimeSettings(
        guardian_enabled=True,
        stop_loss_higher_bid_trigger=Decimal("0.45"),
        stop_loss_temp_buffer_c=Decimal("0.3"),
        weather_risk_enabled=False,
    )

    # 1. Rival higher bucket (20°C) has best_bid = 0.50 (>= 0.45 Guardian trigger, < 0.80 default)
    hub = OrderBookHub()
    hub.get_or_create("y19").apply_snapshot(
        [(Decimal("0.93"), Decimal("100"))], [(Decimal("0.94"), Decimal("100"))], ts=t_1720
    )
    hub.get_or_create("y20").apply_snapshot(
        [(Decimal("0.50"), Decimal("100"))], [(Decimal("0.55"), Decimal("100"))], ts=t_1720
    )
    r_cool = build_observation_reading(
        obs_ts=int(t_1720), reported_temp_c=Decimal("18.0"), settlement_unit="C"
    )
    truth_cool = build_station_daily_truth(st, [r_cool], target_date=date(2026, 7, 10), now_ts=t_1720)

    evals_rival = evaluate_tail_harvester(
        strategy=strat,
        event=ev,
        truth=truth_cool,
        forecast=[],
        book_hub=hub,
        timer=DebounceSustainTimer(),
        now_ts=t_1720,
        settings=settings_guardian,
    )
    c19_rival = next(c for c in evals_rival if c.market_id == "m1")
    assert not c19_rival.conditions["temp_ok"]
    assert c19_rival.intent is None

    # 2. Thermal slope buffer active (19.0°C -> 19.3°C warming slope +0.3°C within 0.3°C of 19.5°C bound)
    hub.get_or_create("y20").apply_snapshot(
        [(Decimal("0.05"), Decimal("100"))], [(Decimal("0.10"), Decimal("100"))], ts=t_1720
    )
    r1 = build_observation_reading(
        obs_ts=int(t_1700), reported_temp_c=Decimal("19.0"), settlement_unit="C"
    )
    r2 = build_observation_reading(
        obs_ts=int(t_1720), reported_temp_c=Decimal("19.3"), settlement_unit="C"
    )
    truth_slope = build_station_daily_truth(
        st, [r1, r2], target_date=date(2026, 7, 10), now_ts=t_1720
    )
    evals_slope = evaluate_tail_harvester(
        strategy=strat,
        event=ev,
        truth=truth_slope,
        forecast=[],
        book_hub=hub,
        timer=DebounceSustainTimer(),
        now_ts=t_1720,
        settings=settings_guardian,
    )
    c19_slope = next(c for c in evals_slope if c.market_id == "m1")
    assert not c19_slope.conditions["temp_ok"]
    assert c19_slope.intent is None


@pytest.mark.asyncio
async def test_s03_guardian_stop_loss_and_manual_close_prevent_whipsaw_rebuy_and_reset_buy_timer(
    tmp_path: Path,
) -> None:
    st = resolve_station("London")
    assert st is not None
    tz = ZoneInfo(st.tz_name)
    t0 = datetime(2026, 7, 10, 18, 0, tzinfo=tz).timestamp()
    clock = VirtualClock(t0)
    coord, gw = await _make_coord(tmp_path, clock)
    try:
        ev = _make_london_highest_event()
        coord._events = [ev]
        coord._events_by_id = {ev.event_id: ev}
        coord.runtime_store.update(
            {
                "guardian_enabled": True,
                "stop_loss_price_ratio": Decimal("0.82"),
                "stop_loss_higher_bid_trigger": Decimal("0.45"),
                "weather_risk_enabled": False,
            }
        )
        coord.metar._cache["EGLC"] = StationMetarCacheEntry(
            icao="EGLC",
            readings=[
                build_observation_reading(
                    obs_ts=int(t0), reported_temp_c=Decimal("18.0"), settlement_unit="C"
                )
            ],
            fetched_ts=t0,
            expires_ts=t0 + 600.0,
            last_obs_ts=int(t0),
        )

        strat = StrategyConfig(
            id="s_tail_whipsaw",
            name="TailTaker",
            strategy_type="tail_market_taker",
            market_category="highest",
            min_price=Decimal("0.70"),
            max_price=Decimal("0.99"),
            sustain_seconds=10,
            order_amount_usdc=Decimal("10"),
            weather_risk_enabled=False,
        )
        await coord.strategy_store.upsert(strat)

        # Book qualifies at 0.94 / 0.95 -> 5s scan intervals reach 10s sustain, trigger BUY, and reset timer!
        coord.book_hub.get_or_create("y19").apply_snapshot(
            [(Decimal("0.94"), Decimal("100"))], [(Decimal("0.95"), Decimal("100"))], ts=t0
        )
        coord.book_hub.get_or_create("y20").apply_snapshot(
            [(Decimal("0.04"), Decimal("100"))], [(Decimal("0.06"), Decimal("100"))], ts=t0
        )
        out_c1 = await coord.run_strategy_cycle()
        assert out_c1 == []
        assert f"{strat.id}:y19" in coord.debounce_timer._start_ts

        clock.set_ts(t0 + 5.0)
        coord.book_hub.get_or_create("y19").apply_snapshot(
            [(Decimal("0.94"), Decimal("100"))], [(Decimal("0.95"), Decimal("100"))], ts=t0 + 5.0
        )
        out_c1b = await coord.run_strategy_cycle()
        assert out_c1b == []

        clock.set_ts(t0 + 11.0)
        coord.book_hub.get_or_create("y19").apply_snapshot(
            [(Decimal("0.94"), Decimal("100"))], [(Decimal("0.95"), Decimal("100"))], ts=t0 + 11.0
        )
        out_c2 = await coord.run_strategy_cycle()
        assert len(out_c2) == 1 and out_c2[0].accepted
        # Accepted BUY MUST clear sustain timer so it is NOT permanently stuck in TRIGGERED
        assert coord.debounce_timer._start_ts.get(f"{strat.id}:y19") is None

        # Price flash-dips to 0.75 (< 0.95 * 0.82 = 0.779) while still inside strategy [0.70, 0.99]
        # Even if sustain_seconds is set to 0, Guardian SELL must NOT re-buy in same cycle OR next cycle!
        strat_instant = strat.model_copy(update={"sustain_seconds": 0})
        await coord.strategy_store.upsert(strat_instant)

        clock.set_ts(t0 + 20.0)
        coord.book_hub.get_or_create("y19").apply_snapshot(
            [(Decimal("0.75"), Decimal("100"))], [(Decimal("0.77"), Decimal("100"))], ts=t0 + 20.0
        )
        out_stop = await coord.run_strategy_cycle()
        assert len(out_stop) == 1
        assert gw.submitted[-1].side == "SELL"
        assert await coord.ledger.list_open_positions() == []

        # Next cycle 10s later (price rebounds to 0.95): token exit cooldown (1800s) MUST block re-buy!
        clock.set_ts(t0 + 30.0)
        coord.book_hub.get_or_create("y19").apply_snapshot(
            [(Decimal("0.94"), Decimal("100"))], [(Decimal("0.95"), Decimal("100"))], ts=t0 + 30.0
        )
        out_after_stop = await coord.run_strategy_cycle()
        assert out_after_stop == []
        assert len(gw.submitted) == 2  # Only initial BUY + Guardian SELL

        # Advance past 1800s cooldown -> entry allowed again; then verify manual_close_position also sets exit cooldown
        clock.set_ts(t0 + 1850.0)
        coord.metar._cache["EGLC"] = StationMetarCacheEntry(
            icao="EGLC",
            readings=[
                build_observation_reading(
                    obs_ts=int(t0 + 1850),
                    reported_temp_c=Decimal("18.0"),
                    settlement_unit="C",
                )
            ],
            fetched_ts=t0 + 1850.0,
            expires_ts=t0 + 2450.0,
            last_obs_ts=int(t0 + 1850),
        )
        coord.book_hub.get_or_create("y19").apply_snapshot(
            [(Decimal("0.94"), Decimal("100"))], [(Decimal("0.95"), Decimal("100"))], ts=t0 + 1850.0
        )
        out_reentry = await coord.run_strategy_cycle()
        assert len(out_reentry) == 1 and out_reentry[0].accepted
        positions = await coord.ledger.list_open_positions()
        assert len(positions) == 1

        clock.set_ts(t0 + 1860.0)
        close_out = await coord.manual_close_position(positions[0].position_id)
        assert close_out.accepted

        clock.set_ts(t0 + 1870.0)
        coord.book_hub.get_or_create("y19").apply_snapshot(
            [(Decimal("0.94"), Decimal("100"))], [(Decimal("0.95"), Decimal("100"))], ts=t0 + 1870.0
        )
        out_after_manual = await coord.run_strategy_cycle()
        assert out_after_manual == []
    finally:
        await coord.http_factory.close_all()
        await coord.ledger.close()
        await coord.strategy_store.close()


def test_s03_token_cooldown_covers_both_debounce_and_rolling_duty_timers() -> None:
    dt = DebounceSustainTimer()
    rt = RollingDutyCycleTimer()
    dt.set_token_cooldown("tok_1", now_ts=100.0, seconds=1800.0)
    rt.set_token_cooldown("tok_1", now_ts=100.0, seconds=1800.0)

    s1 = dt.record("any_strat:tok_1", now_ts=200.0, passed=True, sustain_seconds=0)
    s2 = rt.record(
        "any_strat:tok_1",
        now_ts=200.0,
        passed=True,
        sustain_seconds=15,
        required_ratio=Decimal("0.90"),
    )
    assert s1.status == "COOLDOWN" and s1.cooldown_until == 1900.0
    assert s2.status == "COOLDOWN" and s2.cooldown_until == 1900.0


# ===========================================================================
# S-04: TailLimitMaker 1-tick passive join & pre-deadline dynamic invalidation
# ===========================================================================


def test_s04_maker_1_tick_spread_joins_best_bid_without_crossing_on_001_and_01_ticks() -> None:
    ev_001 = _make_london_highest_event(tick_size=Decimal("0.001"))
    ev_01 = _make_london_highest_event(tick_size=Decimal("0.01"))
    hub = OrderBookHub()
    strat = StrategyConfig(
        id="s_m",
        name="Maker",
        strategy_type="tail_limit_maker",
        strict_maker=True,
        tick_step_mode="0.001",
        max_limit_price=Decimal("0.985"),
    )

    # 0.001 tick book: 0.984 / 0.985 (1 tick spread) -> joins 0.984 (< 0.985)
    hub.get_or_create("y19").apply_snapshot(
        [(Decimal("0.984"), Decimal("50"))], [(Decimal("0.985"), Decimal("50"))], ts=100.0
    )
    px_001, err_001 = compute_maker_limit_price(
        strat, ev_001.markets[0], hub.top_of_book("y19")  # type: ignore[arg-type]
    )
    assert err_001 == ""
    assert px_001 == Decimal("0.984")

    # 0.01 tick book: 0.97 / 0.98 (1 tick spread) -> joins 0.97 (< 0.98)
    hub.get_or_create("y19").apply_snapshot(
        [(Decimal("0.97"), Decimal("50"))], [(Decimal("0.98"), Decimal("50"))], ts=101.0
    )
    px_01, err_01 = compute_maker_limit_price(
        strat, ev_01.markets[0], hub.top_of_book("y19")  # type: ignore[arg-type]
    )
    assert err_01 == ""
    assert px_01 == Decimal("0.97")


@pytest.mark.asyncio
async def test_s04_resting_maker_orders_cancel_before_deadline_on_elimination_rival_ai_stop_or_disable(
    tmp_path: Path,
) -> None:
    st = resolve_station("London")
    assert st is not None
    tz = ZoneInfo(st.tz_name)
    t0 = datetime(2026, 7, 10, 17, 0, tzinfo=tz).timestamp()
    clock = VirtualClock(t0)
    coord, gw = await _make_coord(tmp_path, clock)
    try:
        ev = _make_london_highest_event()
        coord._events = [ev]
        coord._events_by_id = {ev.event_id: ev}

        # Use LIMIT_GTC + keep_until_expiry (the exact combo that previously NEVER cancelled!)
        strat = StrategyConfig(
            id="s_maker_gtc",
            name="MakerGTC",
            strategy_type="tail_limit_maker",
            reprice_policy="keep_until_expiry",
            limit_timeout_seconds=0,
            cancel_on_invalidation=True,
            min_price=Decimal("0.92"),
            max_limit_price=Decimal("0.98"),
            min_bid2_price_enabled=False,
            strict_maker=True,
            weather_risk_enabled=True,
        )

        async def _place_open_gtc(idx: int, ts_val: float) -> str:
            coord.book_hub.get_or_create("y19").apply_snapshot(
                [(Decimal("0.95"), Decimal("50")), (Decimal("0.94"), Decimal("50"))],
                [(Decimal("0.97"), Decimal("50"))],
                ts=ts_val,
            )
            coord.book_hub.get_or_create("y20").apply_snapshot(
                [(Decimal("0.03"), Decimal("50"))], [(Decimal("0.05"), Decimal("50"))], ts=ts_val
            )
            intent = OrderIntent(
                idempotency_key=f"maker_gtc_{idx}",
                strategy_id=strat.id,
                strategy_type="tail_limit_maker",
                city="London",
                station_local_date="2026-07-10",
                event_id=ev.event_id,
                condition_id="c_m1",
                market_id="m1",
                market_question="19°C or below",
                bucket_label="19°C or below",
                token_id="y19",
                counter_token_id="n19",
                outcome="YES",
                side="BUY",
                order_kind="LIMIT_GTC",
                limit_price=Decimal("0.96"),
                amount_usdc=Decimal("9.60"),
                shares=Decimal("10"),
                tick_size=Decimal("0.01"),
                min_order_size=Decimal("5"),
                neg_risk=True,
                post_only=True,
                local_timeout_seconds=0,
                created_ts=ts_val,
            )
            res = await coord._submit_intent_and_sync_cash(
                intent=intent,
                risk=RiskDecision(True, "OK", intent, Decimal("500"), Decimal("500")),
                allow_multi_same_side=False,
            )
            assert res.accepted and res.order_id is not None
            return res.order_id

        # (A) METAR mathematical ELIMINATED (20.2°C observed > 19°C bucket) -> unconditional immediate cancel
        oid_a = await _place_open_gtc(1, t0)
        r_elim = build_observation_reading(
            obs_ts=int(t0 + 2), reported_temp_c=Decimal("20.2"), settlement_unit="C"
        )
        coord._truths_by_event[ev.event_id] = build_station_daily_truth(
            st, [r_elim], target_date=date(2026, 7, 10), now_ts=t0 + 2
        )
        await coord._manage_open_limit_orders(
            strategies_by_id={strat.id: strat},
            settings=coord.runtime_store.settings,
            now_ts=t0 + 2.0,
        )
        row_a = await coord.ledger.get_order(oid_a)
        assert row_a is not None and row_a["state"] == "CANCELLED"

        # Reset truth to safe 18.0°C
        r_safe = build_observation_reading(
            obs_ts=int(t0 + 5), reported_temp_c=Decimal("18.0"), settlement_unit="C"
        )
        coord._truths_by_event[ev.event_id] = build_station_daily_truth(
            st, [r_safe], target_date=date(2026, 7, 10), now_ts=t0 + 5
        )

        # (B) Rival higher bucket breakout (y20 best_bid jumps to 0.82) -> immediate cancel before deadline
        oid_b = await _place_open_gtc(2, t0 + 5.0)
        coord.book_hub.get_or_create("y20").apply_snapshot(
            [(Decimal("0.82"), Decimal("50"))], [(Decimal("0.85"), Decimal("50"))], ts=t0 + 6.0
        )
        await coord._manage_open_limit_orders(
            strategies_by_id={strat.id: strat},
            settings=coord.runtime_store.settings,
            now_ts=t0 + 6.0,
        )
        row_b = await coord.ledger.get_order(oid_b)
        assert row_b is not None and row_b["state"] == "CANCELLED"

        # (C) AI Sentinel VETO_BLOCK meltdown while order is resting -> immediate cancel
        coord.runtime_store.update({"weather_risk_enabled": True})
        coord.open_meteo._cache["London"] = (
            t0 + 10.0,
            [HourlyForecastPoint(ts=int(t0), temp_c=Decimal("18.0"))],
        )
        oid_c = await _place_open_gtc(3, t0 + 10.0)
        coord.ai_sentinel.get_assessment = lambda *a, **kw: SentinelAssessment(  # type: ignore[method-assign]
            city="London",
            verdict="VETO_BLOCK",
            reason="Convective storm",
            ts=t0 + 11.0,
            decision="MELTDOWN",
        )
        await coord._manage_open_limit_orders(
            strategies_by_id={strat.id: strat},
            settings=coord.runtime_store.settings,
            now_ts=t0 + 11.0,
        )
        row_c = await coord.ledger.get_order(oid_c)
        assert row_c is not None and row_c["state"] == "CANCELLED"
        coord.runtime_store.update({"weather_risk_enabled": False})
        coord.ai_sentinel.get_assessment = lambda *a, **kw: None  # type: ignore[method-assign]

        # (D) Strategy disabled -> immediate cancel
        oid_d = await _place_open_gtc(4, t0 + 15.0)
        disabled_strat = strat.model_copy(update={"enabled": False})
        await coord._manage_open_limit_orders(
            strategies_by_id={strat.id: disabled_strat},
            settings=coord.runtime_store.settings,
            now_ts=t0 + 16.0,
        )
        row_d = await coord.ledger.get_order(oid_d)
        assert row_d is not None and row_d["state"] == "CANCELLED"

        # (E) Operator stops bot (stop_bot() -> bot_running=False) -> immediate cancel on next scan
        oid_e = await _place_open_gtc(5, t0 + 20.0)
        coord.stop_bot(persist=False)
        await coord._manage_open_limit_orders(
            strategies_by_id={strat.id: strat},
            settings=coord.runtime_store.settings,
            now_ts=t0 + 21.0,
        )
        row_e = await coord.ledger.get_order(oid_e)
        assert row_e is not None and row_e["state"] == "CANCELLED"
    finally:
        await coord.http_factory.close_all()
        await coord.ledger.close()
        await coord.strategy_store.close()


# ===========================================================================
# S-05: SettlementRuleVerifier strict positive oracle verification
# ===========================================================================


@pytest.mark.parametrize(
    ("city_hint", "src_url", "description"),
    [
        # Empty settlement source on registered NOAA, WU, and HKO cities
        ("Tokyo", "", ""),
        ("New York", "", ""),
        ("Jinan", "", ""),
        ("Hong Kong", "", ""),
        # Third-party / national met agency domains that do not match airport METAR / HKO
        ("Tokyo", "https://www.jma.go.jp/bosai/amedas/", ""),
        ("New York", "https://www.accuweather.com/en/us/new-york/10021/weather-forecast/349727", ""),
        ("Hong Kong", "https://www.accuweather.com/en/hk/hong-kong/1123655/weather-forecast/1123655", ""),
        # NWS Daily Climate Report (CLI) instead of NOAA WRH METAR timeseries
        ("New York", "https://www.weather.gov/wrh/climate?wfo=okx", ""),
        ("New York", "https://www.weather.gov/wrh/climate?wfo=okx", "Resolves via KLGA https://www.weather.gov/wrh/timeseries?site=KLGA"),
        # Weather Underground PWS or city forecast URL without airport daily ICAO
        ("New York", "https://www.wunderground.com/dashboard/pws/KNYNEWYO123", ""),
        ("Jinan", "https://www.wunderground.com/weather/cn/jinan", ""),
        ("Jinan", "https://www.wunderground.com", "Resolves via Weather Underground Jinan city page"),
        # Conflicting NOAA site between resolutionSource and description
        (
            "New York",
            "https://www.weather.gov/wrh/timeseries?site=KLGA",
            "Resolves via https://www.weather.gov/wrh/timeseries?site=KJFK",
        ),
        # Cross-oracle mismatches (HKO URL on non-HKO city, or WU URL alongside HKO)
        ("Tokyo", "https://www.hko.gov.hk/en/cis/climat.htm", ""),
        (
            "Hong Kong",
            "https://www.weather.gov.hk/en/cis/climat.htm",
            "https://www.wunderground.com/history/daily/hk/hong-kong/VHHH",
        ),
    ],
)
def test_s05_unverified_or_conflicting_settlement_sources_fail_closed_to_observe_only(
    city_hint: str, src_url: str, description: str
) -> None:
    res = SettlementRuleVerifier.verify(city_hint, src_url, description)
    assert res.tradability == "OBSERVE_ONLY", (
        f"Expected OBSERVE_ONLY for ({city_hint!r}, {src_url!r}, {description!r}), got {res}"
    )


def test_s05_verified_noaa_wu_and_hko_sources_remain_tradable() -> None:
    nyc_noaa = SettlementRuleVerifier.verify(
        "New York", "https://www.weather.gov/wrh/timeseries?site=KLGA"
    )
    assert nyc_noaa.tradability == "TRADABLE_NOAA_METAR"
    assert nyc_noaa.extracted_icao == "KLGA"

    taipei_wu_placeholder = SettlementRuleVerifier.verify(
        "Taipei",
        "https://www.wunderground.com",
        description="Resolves via https://www.wunderground.com/history/daily/tw/taipei/RCSS",
    )
    assert taipei_wu_placeholder.tradability == "TRADABLE_WUNDERGROUND"
    assert taipei_wu_placeholder.extracted_icao == "RCSS"

    hk_valid = SettlementRuleVerifier.verify(
        "Hong Kong",
        "https://polymarket.com",
        description="Official station: https://www.hko.gov.hk/en/cis/climat.htm",
    )
    assert hk_valid.tradability == "TRADABLE_HKO"


def test_s05_plain_text_official_placeholders_and_malformed_brackets() -> None:
    seoul_wu = SettlementRuleVerifier.verify(
        "Seoul",
        "Weather Underground",
        description="Resolves via https://www.wunderground.com/history/daily/kr/incheon/RKSI",
    )
    assert seoul_wu.tradability == "TRADABLE_WUNDERGROUND"
    assert seoul_wu.extracted_icao == "RKSI"

    nyc_noaa = SettlementRuleVerifier.verify(
        "New York",
        "NOAA",
        description="Official source: https://www.weather.gov/wrh/timeseries?site=KLGA",
    )
    assert nyc_noaa.tradability == "TRADABLE_NOAA_METAR"
    assert nyc_noaa.extracted_icao == "KLGA"

    hk_hko = SettlementRuleVerifier.verify(
        "Hong Kong",
        "Hong Kong Observatory",
        description="Official source: https://www.hko.gov.hk/en/cis/climat.htm",
    )
    assert hk_hko.tradability == "TRADABLE_HKO"

    # Plain-text placeholder without verified airport ICAO URL in description STILL fails closed
    jinan_no_icao = SettlementRuleVerifier.verify(
        "Jinan",
        "Weather Underground",
        description="Resolves via Jinan city page",
    )
    assert jinan_no_icao.tradability == "OBSERVE_ONLY"

    # Malformed bracket string must NOT raise ValueError from urlparse
    bracket_bad = SettlementRuleVerifier.verify(
        "New York",
        "NOAA [METAR]",
        description="https://www.weather.gov/wrh/timeseries?site=KLGA",
    )
    assert bracket_bad.tradability == "OBSERVE_ONLY"


def test_s03_fast_reaction_no_exit_cooldown_is_directional() -> None:
    from weabot.strategies.fast_reaction import FastReactionEngine

    hub = OrderBookHub()
    ev = _make_london_highest_event()
    for m in ev.markets:
        hub.register_pair(m.yes_token_id, m.no_token_id)

    engine = FastReactionEngine(book_hub=hub)
    strat = StrategyConfig(
        id="s_fast_both",
        name="FastBoth",
        strategy_type="flash_dislocation",
        flash_target_side="BOTH",
        market_category="highest",
    )
    t_now = datetime(2026, 7, 10, 14, 0, tzinfo=ZoneInfo("Europe/London")).timestamp()
    engine.sync_context(
        events=[ev],
        summaries_by_event={},
        strategies=[strat],
        settings=RuntimeSettings(fast_reaction_enabled=True),
        now_ts=t_now,
    )

    # Exiting NO token (n19) cools down BUY_NO only, leaving BUY_YES unblocked
    engine.apply_token_cooldown("n19", now_ts=t_now, seconds=1800.0)
    trig_key = f"{strat.id}:y19"
    assert engine._is_side_in_cooldown(trig_key, "NO", t_now + 100.0) is True
    assert engine._is_side_in_cooldown(trig_key, "YES", t_now + 100.0) is False

    # Exiting YES token (y19) cools down BUY_YES
    engine.apply_token_cooldown("y19", now_ts=t_now + 100.0, seconds=1800.0)
    assert engine._is_side_in_cooldown(trig_key, "YES", t_now + 200.0) is True


@pytest.mark.asyncio
async def test_s04_same_price_1_tick_passive_join_preserves_fifo_until_chain_expiry(
    tmp_path: Path,
) -> None:
    st = resolve_station("London")
    assert st is not None
    tz = ZoneInfo(st.tz_name)
    t0 = datetime(2026, 7, 10, 17, 0, tzinfo=tz).timestamp()
    clock = VirtualClock(t0)
    coord, gw = await _make_coord(tmp_path, clock)
    try:
        ev = _make_london_highest_event(tick_size=Decimal("0.01"))
        coord._events = [ev]
        coord._events_by_id = {ev.event_id: ev}
        r_safe = build_observation_reading(
            obs_ts=int(t0), reported_temp_c=Decimal("18.0"), settlement_unit="C"
        )
        coord._truths_by_event[ev.event_id] = build_station_daily_truth(
            st, [r_safe], target_date=date(2026, 7, 10), now_ts=t0
        )

        strat = StrategyConfig(
            id="s_maker_fifo",
            name="MakerFIFO",
            strategy_type="tail_limit_maker",
            reprice_policy="cancel_and_reprice",
            limit_timeout_seconds=30,
            min_price=Decimal("0.92"),
            max_limit_price=Decimal("0.98"),
            min_spread=Decimal("0.01"),
            max_spread=Decimal("0.05"),
            min_bid2_price_enabled=False,
            strict_maker=True,
            weather_risk_enabled=False,
        )
        # 1-tick book (0.97 / 0.98) -> passive join rests at 0.97
        coord.book_hub.get_or_create("y19").apply_snapshot(
            [(Decimal("0.97"), Decimal("50")), (Decimal("0.96"), Decimal("50"))],
            [(Decimal("0.98"), Decimal("50"))],
            ts=t0,
        )
        intent = OrderIntent(
            idempotency_key="maker_fifo_1",
            strategy_id=strat.id,
            strategy_type="tail_limit_maker",
            city="London",
            station_local_date="2026-07-10",
            event_id=ev.event_id,
            condition_id="c_m1",
            market_id="m1",
            market_question="19°C or below",
            bucket_label="19°C or below",
            token_id="y19",
            counter_token_id="n19",
            outcome="YES",
            side="BUY",
            order_kind="LIMIT_GTD",
            limit_price=Decimal("0.97"),
            amount_usdc=Decimal("9.70"),
            shares=Decimal("10"),
            tick_size=Decimal("0.01"),
            min_order_size=Decimal("5"),
            neg_risk=True,
            post_only=True,
            local_timeout_seconds=30,
            created_ts=t0,
        )
        res = await coord._submit_intent_and_sync_cash(
            intent=intent,
            risk=RiskDecision(True, "OK", intent, Decimal("500"), Decimal("500")),
            allow_multi_same_side=False,
        )
        assert res.accepted and res.order_id is not None

        # Past local_deadline (t0 + 35s), chain_exp is still ~60s away (> 20s) and new_px == 0.97 == old_px -> KEEP FIFO!
        clock.set_ts(t0 + 35.0)
        coord.book_hub.get_or_create("y19").apply_snapshot(
            [(Decimal("0.97"), Decimal("50")), (Decimal("0.96"), Decimal("50"))],
            [(Decimal("0.98"), Decimal("50"))],
            ts=t0 + 35.0,
        )
        await coord._manage_open_limit_orders(
            strategies_by_id={strat.id: strat},
            settings=coord.runtime_store.settings,
            now_ts=t0 + 35.0,
        )
        assert len(gw.submitted) == 1
        assert gw.cancelled_ids == []

        # Approaching chain_exp within 20s (t0 + 80s; chain_exp = t0 + 95s) -> refresh before on-chain expiry!
        clock.set_ts(t0 + 80.0)
        coord.book_hub.get_or_create("y19").apply_snapshot(
            [(Decimal("0.97"), Decimal("50")), (Decimal("0.96"), Decimal("50"))],
            [(Decimal("0.98"), Decimal("50"))],
            ts=t0 + 80.0,
        )
        await coord._manage_open_limit_orders(
            strategies_by_id={strat.id: strat},
            settings=coord.runtime_store.settings,
            now_ts=t0 + 80.0,
        )
        assert len(gw.cancelled_ids) == 1
        assert len(gw.submitted) == 2
    finally:
        await coord.http_factory.close_all()
        await coord.ledger.close()
        await coord.strategy_store.close()
