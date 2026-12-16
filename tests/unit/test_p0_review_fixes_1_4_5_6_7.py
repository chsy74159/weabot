"""Regression tests for P0 review fixes #1, #4, #5, #6, and #7."""

from __future__ import annotations

from datetime import date, datetime, timezone
from decimal import Decimal
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import pytest

from weabot.adapters.ai_sentinel import SentinelAssessment
from weabot.adapters.http_factory import HttpClientFactory
from weabot.adapters.open_meteo import OpenMeteoAdapter
from weabot.adapters.polymarket_clob import ClobSubmitResult
from weabot.config import EnvSettings, RuntimeConfigStore, RuntimeSettings
from weabot.domain.clock import VirtualClock
from weabot.domain.fees import FeeSchedule
from weabot.domain.models import MarketOutcomeSpec, OpenPositionView, WeatherEventSpec
from weabot.domain.oracle import HourlyForecastPoint, build_station_daily_truth
from weabot.domain.orderbook import OrderBookHub
from weabot.domain.orders import OrderIntent, assert_valid_transition
from weabot.domain.partition import MarketBucketInput, validate_event_partition
from weabot.domain.stations import SettlementRuleVerifier, resolve_station
from weabot.domain.units import build_observation_reading
from weabot.domain.weather_risk import (
    build_city_weather_summary,
    evaluate_low_no_tier_dead,
    pick_elimination_tier,
)
from weabot.engine.coordinator import TradingCoordinator
from weabot.engine.oms import OrderManagementSystem
from weabot.engine.risk_gate import RiskDecision
from weabot.persistence.ledger import AsyncLedger
from weabot.persistence.strategy_store import StrategyStore
from weabot.strategies.duty_timer import DebounceSustainTimer
from weabot.strategies.low_temp_eliminator import evaluate_low_temp_eliminator
from weabot.strategies.models import StrategyConfig
from weabot.strategies.tail_harvester import evaluate_tail_harvester


def _make_london_highest_event(
    *,
    event_id: str = "ev_lon",
    target_date: date = date(2026, 7, 10),
    closed_first: bool = False,
    resolved_yes_first: bool = False,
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
    markets = []
    for idx, b in enumerate(part.buckets):
        is_first = idx == 0
        markets.append(
            MarketOutcomeSpec(
                market_id=b.market_id,
                condition_id=f"c_{b.market_id}",
                question=b.question,
                group_item_title=b.group_item_title,
                slug=b.market_id,
                yes_token_id=b.yes_token_id,
                no_token_id=b.no_token_id,
                bound=b.bound,
                tick_size=Decimal("0.01"),
                min_order_size=Decimal("5"),
                fee_schedule=FeeSchedule(),
                closed=closed_first if is_first else False,
                accepting_orders=not (closed_first if is_first else False),
                resolved=resolved_yes_first if is_first else False,
                winning_outcome="YES" if (resolved_yes_first and is_first) else None,
            )
        )
    return WeatherEventSpec(
        event_id=event_id,
        slug=event_id,
        title="Highest temperature in London?",
        category="highest",
        city_hint="London",
        target_date=target_date,
        resolution_source=st.resolution_url,
        description="",
        neg_risk=True,
        verification=ver,
        partition=part,
        markets=tuple(markets),
        closed=resolved_yes_first,
    )


def _make_london_lowest_event(target_date: date = date(2026, 7, 10)) -> WeatherEventSpec:
    st = resolve_station("London")
    assert st is not None
    ver = SettlementRuleVerifier.verify("London", st.resolution_url)
    part = validate_event_partition(
        [
            MarketBucketInput("m1", "9°C or below", "9°C or below", "y9", "n9"),
            MarketBucketInput("m2", "10°C", "10°C", "y10", "n10"),
            MarketBucketInput("m3", "11°C or higher", "11°C or higher", "y11", "n11"),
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
            yes_token_id=b.yes_token_id,
            no_token_id=b.no_token_id,
            bound=b.bound,
            tick_size=Decimal("0.01"),
            min_order_size=Decimal("5"),
            fee_schedule=FeeSchedule(),
        )
        for b in part.buckets
    )
    return WeatherEventSpec(
        event_id="ev_lon_low",
        slug="ev_lon_low",
        title="Lowest temperature in London?",
        category="lowest",
        city_hint="London",
        target_date=target_date,
        resolution_source=st.resolution_url,
        description="",
        neg_risk=True,
        verification=ver,
        partition=part,
        markets=markets,
    )


# ---------------------------------------------------------------------------
# Fix #1: Elimination-tier BUY_NO strategy (LOCKED_WIN, open-top, METAR hard gate)
# ---------------------------------------------------------------------------


def test_fix1_pick_elimination_tier_rejects_single_or_open_ended_tail() -> None:
    ev = _make_london_highest_event()
    # Close m1 and m2 -> only open-top m3 (21C or higher, hi_int is None) remains
    open_only_top = (
        MarketOutcomeSpec(**{**ev.markets[0].__dict__, "closed": True, "accepting_orders": False}),
        MarketOutcomeSpec(**{**ev.markets[1].__dict__, "closed": True, "accepting_orders": False}),
        ev.markets[2],
    )
    assert pick_elimination_tier(open_only_top, "highest") is None

    # Even if two buckets remain open, if only the open-top has hi_int=None on highest, reject
    two_with_open_top_first = (
        MarketOutcomeSpec(**{**ev.markets[0].__dict__, "closed": True, "accepting_orders": False}),
        ev.markets[1],
        ev.markets[2],
    )
    assert pick_elimination_tier(two_with_open_top_first, "highest") == ev.markets[1]

    # Single remaining bucket on normal ladder -> None (no elimination ladder)
    only_middle = (
        MarketOutcomeSpec(**{**ev.markets[0].__dict__, "closed": True, "accepting_orders": False}),
        ev.markets[1],
        MarketOutcomeSpec(**{**ev.markets[2].__dict__, "closed": True, "accepting_orders": False}),
    )
    assert pick_elimination_tier(only_middle, "highest") is None

    # Lowest event: if only open-bottom remains, reject
    ev_low = _make_london_lowest_event()
    only_bottom = (
        ev_low.markets[0],
        MarketOutcomeSpec(**{**ev_low.markets[1].__dict__, "closed": True, "accepting_orders": False}),
        MarketOutcomeSpec(**{**ev_low.markets[2].__dict__, "closed": True, "accepting_orders": False}),
    )
    assert pick_elimination_tier(only_bottom, "lowest") is None


def test_fix1_low_temp_eliminator_hard_gate_never_uses_buy_yes_peak_pass_and_respects_fresh_metar() -> None:
    ev = _make_london_highest_event()
    st = ev.verification.station
    assert st is not None
    tz = ZoneInfo(st.tz_name)
    day = date(2026, 7, 10)
    t_1700 = datetime(2026, 7, 10, 17, 0, tzinfo=tz).timestamp()

    # Daily max reached 19C (STILL_LIVE for 19C or below!) and is now cooling to 17C
    # Previously, evaluate_peak_pass returned passed=True (good for BUY_YES), wrongly letting BUY_NO trigger!
    r_peak = build_observation_reading(
        obs_ts=int(datetime(2026, 7, 10, 14, 0, tzinfo=tz).timestamp()),
        reported_temp_c=Decimal("19"),
        settlement_unit="C",
        raw_metar="METAR EGLC 101400Z 19/10",
    )
    r_cool = build_observation_reading(
        obs_ts=int(t_1700 - 120),
        reported_temp_c=Decimal("17"),
        settlement_unit="C",
        raw_metar="METAR EGLC 101650Z 17/10",
    )
    truth_still_live = build_station_daily_truth(st, [r_peak, r_cool], target_date=day, now_ts=t_1700)
    fc = [
        HourlyForecastPoint(ts=int(datetime(2026, 7, 10, 14, 0, tzinfo=tz).timestamp()), temp_c=Decimal("19")),
        HourlyForecastPoint(ts=int(t_1700), temp_c=Decimal("17")),
    ]
    hub = OrderBookHub()
    hub.register_pair("y19", "n19")
    hub.get_or_create("y19").apply_snapshot(
        [(Decimal("0.02"), Decimal("100"))],
        [(Decimal("0.03"), Decimal("100"))],
        ts=t_1700,
    )
    strat = StrategyConfig(
        name="ElimHigh",
        strategy_type="low_temp_no",
        market_category="highest",
        min_price=Decimal("0.001"),
        max_price=Decimal("0.10"),
        no_max_price=Decimal("0.99"),
        sustain_seconds=0,
    )
    settings_hard = RuntimeSettings(metar_hard_gate_enabled=True)
    evals_blocked = evaluate_low_temp_eliminator(
        strategy=strat,
        event=ev,
        truth=truth_still_live,
        forecast=fc,
        book_hub=hub,
        timer=DebounceSustainTimer(),
        now_ts=t_1700,
        settings=settings_hard,
    )
    assert len(evals_blocked) == 1
    # ELIMINATED is no longer an entry precondition: with fresh METAR and the peak already
    # passed, a still-live elimination tier may be bought (accepted tail risk).
    assert evals_blocked[0].conditions["peak"] is True
    assert evals_blocked[0].intent is not None
    assert evals_blocked[0].intent.outcome == "NO"

    # The hard gate now only enforces data freshness: a stale METAR report blocks the entry
    strat_no_fresh_req = StrategyConfig(
        name="ElimHighNoFreshReq",
        strategy_type="low_temp_no",
        market_category="highest",
        min_price=Decimal("0.001"),
        max_price=Decimal("0.10"),
        no_max_price=Decimal("0.99"),
        sustain_seconds=0,
        require_fresh_metar=False,
    )
    t_1900 = t_1700 + 7200.0
    truth_stale = build_station_daily_truth(st, [r_peak, r_cool], target_date=day, now_ts=t_1900)
    hub.get_or_create("y19").apply_snapshot(
        [(Decimal("0.02"), Decimal("100"))],
        [(Decimal("0.03"), Decimal("100"))],
        ts=t_1900,
    )
    evals_stale = evaluate_low_temp_eliminator(
        strategy=strat_no_fresh_req,
        event=ev,
        truth=truth_stale,
        forecast=fc,
        book_hub=hub,
        timer=DebounceSustainTimer(),
        now_ts=t_1900,
        settings=settings_hard,
    )
    assert evals_stale[0].intent is None
    assert any("硬门控" in r for r in evals_stale[0].peak_reasons)

    # Now METAR observes 20C -> 19C or below is ELIMINATED -> BUY_NO MUST pass!
    r_elim = build_observation_reading(
        obs_ts=int(t_1700 - 60),
        reported_temp_c=Decimal("20"),
        settlement_unit="C",
        raw_metar="METAR EGLC 101655Z 20/10",
    )
    truth_elim = build_station_daily_truth(st, [r_elim], target_date=day, now_ts=t_1700)
    evals_ok = evaluate_low_temp_eliminator(
        strategy=strat,
        event=ev,
        truth=truth_elim,
        forecast=fc,
        book_hub=hub,
        timer=DebounceSustainTimer(),
        now_ts=t_1700,
        settings=settings_hard,
    )
    assert evals_ok[0].conditions["peak"] is True
    assert evals_ok[0].intent is not None
    assert evals_ok[0].intent.outcome == "NO"

    # Lowest market: fresh METAR says 12C (STILL_LIVE for 11C or higher), must NOT be overridden by NWP observed_min_c=9.5C
    ev_low = _make_london_lowest_event(day)
    r_warm = build_observation_reading(
        obs_ts=int(t_1700 - 60),
        reported_temp_c=Decimal("12"),
        settlement_unit="C",
        raw_metar="METAR EGLC 101655Z 12/08",
    )
    truth_low_live = build_station_daily_truth(st, [r_warm], target_date=day, now_ts=t_1700)
    hub_low = OrderBookHub()
    hub_low.register_pair("y11", "n11")
    hub_low.get_or_create("y11").apply_snapshot(
        [(Decimal("0.02"), Decimal("100"))],
        [(Decimal("0.03"), Decimal("100"))],
        ts=t_1700,
    )
    summary_fake_cold = build_city_weather_summary(
        station=st,
        forecast=[HourlyForecastPoint(ts=int(t_1700), temp_c=Decimal("9.5"))],
        target_date=day,
        now_ts=t_1700,
        tracked_observed_min_c=Decimal("9.5"),
    )
    strat_low = StrategyConfig(
        name="ElimLow",
        strategy_type="low_temp_no",
        market_category="lowest",
        min_price=Decimal("0.001"),
        max_price=Decimal("0.10"),
        no_max_price=Decimal("0.99"),
        sustain_seconds=0,
    )
    evals_low = evaluate_low_temp_eliminator(
        strategy=strat_low,
        event=ev_low,
        truth=truth_low_live,
        forecast=[],
        book_hub=hub_low,
        timer=DebounceSustainTimer(),
        now_ts=t_1700,
        weather_summary=summary_fake_cold,
    )
    assert evals_low[0].intent is None
    assert evals_low[0].conditions["peak"] is False

    # Stale summary must return None in evaluate_low_no_tier_dead
    stale_summary = build_city_weather_summary(
        station=st,
        forecast=[HourlyForecastPoint(ts=int(t_1700), temp_c=Decimal("9.5"))],
        target_date=day,
        now_ts=t_1700,
        is_stale=True,
        tracked_observed_min_c=Decimal("9.5"),
    )
    assert evaluate_low_no_tier_dead(target_market=ev_low.markets[2], summary=stale_summary) is None


# ---------------------------------------------------------------------------
# Fix #4: Open-Meteo passes past_days=2 so Americas daytime hours survive 00:00 UTC
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_fix4_open_meteo_includes_past_days_and_preserves_americas_daytime_after_utc_midnight(
    tmp_path: Path,
) -> None:
    env = EnvSettings(_env_file=None, WEABOT_DATA_DIR=tmp_path / "d", WEABOT_LOG_DIR=tmp_path / "l")
    rt = RuntimeConfigStore(tmp_path / "d" / "rt.json")
    hf = HttpClientFactory(env, rt)
    adapter = OpenMeteoAdapter(hf)

    captured_params: dict[str, Any] = {}
    nyc = resolve_station("NYC")
    assert nyc is not None
    # 2026-07-11 01:00 UTC = 2026-07-10 21:00 EDT (NY local evening after UTC midnight!)
    now_ts = datetime(2026, 7, 11, 1, 0, tzinfo=timezone.utc).timestamp()
    noon_local_ts = int(datetime(2026, 7, 10, 14, 0, tzinfo=ZoneInfo(nyc.tz_name)).timestamp())
    evening_local_ts = int(datetime(2026, 7, 10, 21, 0, tzinfo=ZoneInfo(nyc.tz_name)).timestamp())

    class _FakeResp:
        status_code = 200

        def json(self) -> dict[str, Any]:
            return {
                "hourly": {
                    "time": [noon_local_ts, evening_local_ts],
                    "temperature_2m": [31.5, 24.0],
                    "precipitation_probability": [80, 10],
                    "precipitation": [5.2, 0.0],
                    "weather_code": [95, 1],
                    "wind_speed_10m": [20.0, 8.0],
                    "shortwave_radiation": [600.0, 0.0],
                },
                "daily": {"sunset": [evening_local_ts - 1800]},
            }

    class _FakeClient:
        is_closed = False

        async def get(self, url: str, params: dict[str, Any], timeout: float = 15.0) -> _FakeResp:
            captured_params.update(params)
            return _FakeResp()

    hf._clients["weather"] = _FakeClient()  # type: ignore[assignment]
    res = await adapter.refresh_stations([nyc], now_ts=now_ts, force=True)

    assert captured_params["timezone"] == "UTC"
    assert captured_params["past_days"] == "2"
    assert captured_params["forecast_days"] == "3"
    pts = res[nyc.city]
    assert len(pts) == 2

    summary = build_city_weather_summary(
        station=nyc,
        forecast=pts,
        target_date=date(2026, 7, 10),
        now_ts=now_ts,
        sunset_hour=adapter.get_sunset_hour(nyc.city, date(2026, 7, 10)),
    )
    assert summary.is_severe_storm is True
    assert summary.today_max_c == Decimal("31.5")
    assert summary.sunset_hour == 20


# ---------------------------------------------------------------------------
# Fix #5: sync_catalog_once fetches fresh protected event even when cached
# ---------------------------------------------------------------------------


async def _make_coordinator(tmp_path: Path, clock: VirtualClock) -> TradingCoordinator:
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
    coord.bot_running = True
    return coord


@pytest.mark.asyncio
async def test_fix5_sync_catalog_refreshes_protected_closed_event_for_auto_settlement(
    tmp_path: Path,
) -> None:
    t0 = datetime(2026, 7, 10, 18, 0, tzinfo=ZoneInfo("Europe/London")).timestamp()
    clock = VirtualClock(t0)
    coord = await _make_coordinator(tmp_path, clock)
    try:
        ev_open = _make_london_highest_event(event_id="ev_settle", resolved_yes_first=False)
        ev_resolved = _make_london_highest_event(event_id="ev_settle", resolved_yes_first=True)
        await coord.ledger.seed_open_position_for_test(
            OpenPositionView(
                position_id="pos_1",
                city="London",
                station_local_date="2026-07-10",
                event_id="ev_settle",
                condition_id="c_m1",
                market_id="m1",
                market_question="19°C or below",
                token_id="y19",
                counter_token_id="n19",
                outcome="YES",
                bucket_label="19°C or below",
                shares=Decimal("10"),
                avg_entry_price=Decimal("0.95"),
                cost_basis_usdc=Decimal("9.50"),
                neg_risk=True,
                tick_size=Decimal("0.01"),
                min_order_size=Decimal("5"),
                strategy_id="s1",
                opened_ts=t0 - 1000,
            )
        )

        # Seed stale unresolved snapshot in _events_by_id
        coord._events = [ev_open]
        coord._events_by_id = {"ev_settle": ev_open}

        async def _noop(*a: Any, **kw: Any) -> None:
            return None

        coord.clob_ws.set_subscriptions = _noop  # type: ignore[method-assign]
        coord._hydrate_missing_orderbooks = _noop  # type: ignore[method-assign]

        # Event disappeared from active feed (closed=false); fetch_event_by_id returns None first -> falls back
        async def _empty_events() -> list[WeatherEventSpec]:
            return []

        async def _fetch_none(_ev_id: str) -> WeatherEventSpec | None:
            return None

        coord.gamma.fetch_events = _empty_events  # type: ignore[method-assign]
        coord.gamma.fetch_event_by_id = _fetch_none  # type: ignore[method-assign]
        await coord.sync_catalog_once()
        assert coord._events_by_id["ev_settle"].closed is False

        # Next sync: fetch_event_by_id returns resolved event -> MUST replace stale cache and settle position!
        fetched_ids: list[str] = []

        async def _fetch_resolved(ev_id: str) -> WeatherEventSpec | None:
            fetched_ids.append(ev_id)
            return ev_resolved

        coord.gamma.fetch_event_by_id = _fetch_resolved  # type: ignore[method-assign]
        await coord.sync_catalog_once()
        assert fetched_ids == ["ev_settle"]
        assert coord._events_by_id["ev_settle"].markets[0].resolved is True

        await coord._settle_resolved_positions()
        assert await coord.ledger.list_open_positions() == []
    finally:
        await coord.http_factory.close_all()
        await coord.ledger.close()
        await coord.strategy_store.close()


# ---------------------------------------------------------------------------
# Fix #6: Bid2 missing fail-closed + cancel_and_reprice full risk re-validation
# ---------------------------------------------------------------------------


def test_fix6_tail_harvester_rejects_missing_bid2_when_enabled() -> None:
    ev = _make_london_highest_event()
    st = ev.verification.station
    assert st is not None
    tz = ZoneInfo(st.tz_name)
    t0 = datetime(2026, 7, 10, 18, 0, tzinfo=tz).timestamp()
    truth = build_station_daily_truth(st, [], target_date=date(2026, 7, 10), now_ts=t0)
    fc = [HourlyForecastPoint(ts=int(datetime(2026, 7, 10, 14, 0, tzinfo=tz).timestamp()), temp_c=Decimal("19"))]
    hub = OrderBookHub()
    hub.register_pair("y19", "n19")
    # Single-level bid book (best_bid2 is None)
    hub.get_or_create("y19").apply_snapshot(
        [(Decimal("0.96"), Decimal("20"))],
        [(Decimal("0.98"), Decimal("20"))],
        ts=t0,
    )
    strat = StrategyConfig(
        name="MakerBid2",
        strategy_type="tail_limit_maker",
        min_price=Decimal("0.95"),
        max_price=Decimal("0.99"),
        max_limit_price=Decimal("0.985"),
        min_bid2_price_enabled=True,
        min_bid2_price=Decimal("0.85"),
        sustain_seconds=0,
        weather_risk_enabled=False,
    )
    res = evaluate_tail_harvester(
        strategy=strat,
        event=ev,
        truth=truth,
        forecast=fc,
        book_hub=hub,
        timer=DebounceSustainTimer(),
        now_ts=t0,
    )
    assert len(res) >= 1
    assert res[0].intent is None


class _MockRepriceGateway:
    is_ready = True

    def __init__(self) -> None:
        self.submitted: list[OrderIntent] = []
        self.cancelled_ids: list[str] = []
        self.statuses: dict[str, str] = {}

    def prepare_order(self, intent: OrderIntent, *, chain_expiration_ts: int) -> tuple[dict[str, Any], str]:
        return {"intent": intent}, f"0xh_{intent.idempotency_key}"

    async def submit_order(
        self, prepared: Any, order_hash: str, *, intent: OrderIntent, is_limit: bool
    ) -> ClobSubmitResult:
        self.submitted.append(intent)
        idx = len(self.submitted)
        cid = f"clob_{idx}"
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
            "price": "0.96",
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


@pytest.mark.asyncio
async def test_fix6_manage_limits_cancels_missing_bid2_and_blocks_unsafe_reprice(
    tmp_path: Path,
) -> None:
    t0 = datetime(2026, 7, 10, 18, 0, tzinfo=ZoneInfo("Europe/London")).timestamp()
    clock = VirtualClock(t0)
    coord = await _make_coordinator(tmp_path, clock)
    gw = _MockRepriceGateway()
    coord.oms = OrderManagementSystem(clock=clock, ledger=coord.ledger, gateway=gw)
    try:
        ev = _make_london_highest_event()
        coord._events = [ev]
        coord._events_by_id = {ev.event_id: ev}
        coord._live_wallet_cash_usdc = Decimal("100")

        strat = StrategyConfig(
            id="s_maker",
            name="Maker",
            strategy_type="tail_limit_maker",
            reprice_policy="cancel_and_reprice",
            min_price=Decimal("0.94"),
            max_limit_price=Decimal("0.98"),
            min_bid2_price_enabled=True,
            min_bid2_price=Decimal("0.85"),
            min_spread=Decimal("0.01"),
            max_spread=Decimal("0.20"),
            limit_timeout_seconds=30,
            strict_maker=True,
            weather_risk_enabled=True,
        )

        # Case A: best_bid2 vanishes (None) -> immediate cancel on invalidation
        coord.book_hub.get_or_create("y19").apply_snapshot(
            [(Decimal("0.95"), Decimal("20"))], [(Decimal("0.98"), Decimal("20"))], ts=t0
        )
        i1 = OrderIntent(
            idempotency_key="k_bid2_none",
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
            limit_price=Decimal("0.96"),
            amount_usdc=Decimal("9.60"),
            shares=Decimal("10"),
            tick_size=Decimal("0.01"),
            min_order_size=Decimal("5"),
            neg_risk=True,
            post_only=True,
            local_timeout_seconds=30,
            created_ts=t0,
        )
        out1 = await coord._submit_intent_and_sync_cash(
            intent=i1, risk=RiskDecision(True, "OK", i1, Decimal("100"), Decimal("50")), allow_multi_same_side=False
        )
        assert out1.accepted and out1.order_id is not None
        await coord._manage_open_limit_orders(
            strategies_by_id={strat.id: strat},
            settings=coord.runtime_store.settings,
            now_ts=t0 + 1.0,
        )
        row1 = await coord.ledger.get_order(out1.order_id)
        assert row1 is not None and row1["state"] == "CANCELLED"
        assert len(gw.submitted) == 1

        # Case B1: bid2 is healthy, deadline expires, weather_risk_enabled=True + AI VETO_BLOCK -> MUST NOT reprice!
        coord.runtime_store.update({"weather_risk_enabled": True})
        coord.open_meteo._cache["London"] = (
            t0 + 5.0,
            [
                HourlyForecastPoint(
                    ts=int(datetime(2026, 7, 10, 14, 0, tzinfo=ZoneInfo("Europe/London")).timestamp()),
                    temp_c=Decimal("19"),
                )
            ],
        )
        coord.book_hub.get_or_create("y19").apply_snapshot(
            [(Decimal("0.95"), Decimal("20")), (Decimal("0.88"), Decimal("20"))],
            [(Decimal("0.98"), Decimal("20"))],
            ts=t0 + 5.0,
        )
        i2 = OrderIntent(**{**i1.__dict__, "idempotency_key": "k_ai_veto", "created_ts": t0 + 5.0})
        out2 = await coord._submit_intent_and_sync_cash(
            intent=i2, risk=RiskDecision(True, "OK", i2, Decimal("100"), Decimal("50")), allow_multi_same_side=False
        )
        assert out2.accepted and out2.order_id is not None

        coord.ai_sentinel.get_assessment = lambda *a, **kw: SentinelAssessment(  # type: ignore[method-assign]
            city="London", verdict="VETO_BLOCK", reason="Thunderstorm", ts=t0 + 40.0, decision="MELTDOWN"
        )
        clock.set_ts(t0 + 40.0)
        await coord._manage_open_limit_orders(
            strategies_by_id={strat.id: strat},
            settings=coord.runtime_store.settings,
            now_ts=clock.now_ts(),
        )
        row2 = await coord.ledger.get_order(out2.order_id)
        assert row2 is not None and row2["state"] == "CANCELLED"
        assert len(gw.submitted) == 2

        # Case B2: price dropped below strat.min_price (0.94) even with healthy bid2 -> MUST NOT reprice!
        coord.runtime_store.update({"weather_risk_enabled": False})
        coord.ai_sentinel.get_assessment = lambda *a, **kw: None  # type: ignore[method-assign]
        coord.book_hub.get_or_create("y19").apply_snapshot(
            [(Decimal("0.90"), Decimal("20")), (Decimal("0.86"), Decimal("20"))],
            [(Decimal("0.93"), Decimal("20"))],
            ts=t0 + 45.0,
        )
        i3 = OrderIntent(**{**i1.__dict__, "idempotency_key": "k_min_price_drop", "created_ts": t0 + 45.0})
        out3 = await coord._submit_intent_and_sync_cash(
            intent=i3, risk=RiskDecision(True, "OK", i3, Decimal("100"), Decimal("50")), allow_multi_same_side=False
        )
        assert out3.accepted and out3.order_id is not None
        clock.set_ts(t0 + 80.0)
        await coord._manage_open_limit_orders(
            strategies_by_id={strat.id: strat},
            settings=coord.runtime_store.settings,
            now_ts=clock.now_ts(),
        )
        row3 = await coord.ledger.get_order(out3.order_id)
        assert row3 is not None and row3["state"] == "CANCELLED"
        assert len(gw.submitted) == 3
    finally:
        await coord.http_factory.close_all()
        await coord.ledger.close()
        await coord.strategy_store.close()


# ---------------------------------------------------------------------------
# Fix #7: OMS remote terminal statuses & SIGNED_PENDING -> PARTIALLY_FILLED
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize("remote_status", ["unmatched", "rejected", "failed", "canceled_market_resolved"])
async def test_fix7_oms_reconciles_all_remote_terminal_cancel_statuses_and_releases_funds(
    tmp_path: Path, remote_status: str
) -> None:
    clock = VirtualClock(1000.0)
    ledger = AsyncLedger(db_path=tmp_path / f"{remote_status}.db")
    await ledger.init()

    class _Gateway:
        is_ready = True

        def prepare_order(self, intent: OrderIntent, *, chain_expiration_ts: int) -> tuple[Any, str]:
            return intent, "0xhash_1"

        async def submit_order(
            self, prepared: Any, order_hash: str, *, intent: OrderIntent, is_limit: bool
        ) -> ClobSubmitResult:
            return ClobSubmitResult(
                mapped_state="LIVE_DELAYED",
                clob_order_id="clob_1",
                order_hash=order_hash,
                filled_shares=Decimal("0"),
                avg_fill_price=Decimal("0"),
                error_msg="",
                raw_status="delayed",
            )

        async def get_order(self, order_id: str) -> dict[str, Any] | None:
            return {"id": order_id, "status": remote_status, "size_matched": "0", "price": "0.90"}

        async def get_open_orders(self) -> list[dict[str, Any]] | None:
            return []

        async def get_trades(self) -> list[dict[str, Any]] | None:
            return []

        async def cancel_orders(self, order_ids: list[str]) -> bool:
            return True

        async def cancel_all(self) -> bool:
            return True

    oms = OrderManagementSystem(clock=clock, ledger=ledger, gateway=_Gateway())
    try:
        intent = OrderIntent(
            idempotency_key=f"k_{remote_status}",
            strategy_id="s1",
            strategy_type="tail_limit_maker",
            city="London",
            station_local_date="2026-07-10",
            event_id="ev1",
            condition_id="c1",
            market_id="m1",
            market_question="20C",
            bucket_label="20C",
            token_id="y20",
            counter_token_id="n20",
            outcome="YES",
            side="BUY",
            order_kind="LIMIT_GTD",
            limit_price=Decimal("0.90"),
            amount_usdc=Decimal("9.00"),
            shares=Decimal("10"),
            tick_size=Decimal("0.01"),
            min_order_size=Decimal("5"),
            neg_risk=True,
            post_only=True,
            created_ts=1000.0,
        )
        out = await oms.submit_intent(
            intent=intent,
            risk=RiskDecision(True, "OK", intent, Decimal("100"), Decimal("50")),
            allow_multi_same_side=False,
            wallet_cash_usdc=Decimal("100"),
        )
        assert out.accepted and out.order_id is not None

        await oms.reconcile_open_orders()
        row = await ledger.get_order(out.order_id)
        assert row is not None and row["state"] == "CANCELLED"
        acct = await ledger.get_account_summary()
        assert Decimal(acct["reserved_usdc"]) == Decimal("0")
    finally:
        await ledger.close()


@pytest.mark.asyncio
async def test_fix7_signed_pending_orphan_partial_fill_transitions_without_error(
    tmp_path: Path,
) -> None:
    assert_valid_transition("SIGNED_PENDING", "PARTIALLY_FILLED")

    clock = VirtualClock(1000.0)
    ledger = AsyncLedger(db_path=tmp_path / "orphan_partial.db")
    await ledger.init()

    class _OrphanPartialGateway:
        is_ready = True

        def prepare_order(self, intent: OrderIntent, *, chain_expiration_ts: int) -> tuple[Any, str]:
            return intent, "0xorphan_hash"

        async def submit_order(
            self, prepared: Any, order_hash: str, *, intent: OrderIntent, is_limit: bool
        ) -> ClobSubmitResult:
            return ClobSubmitResult(
                mapped_state="LIVE_OPEN",
                clob_order_id="clob_o1",
                order_hash=order_hash,
                filled_shares=Decimal("0"),
                avg_fill_price=Decimal("0"),
                error_msg="",
                raw_status="live",
            )

        async def get_order(self, order_id: str) -> dict[str, Any] | None:
            if order_id == "0xorphan_hash":
                return {
                    "id": "clob_orphan_1",
                    "status": "live",
                    "size_matched": "4",
                    "price": "0.90",
                }
            return None

        async def get_open_orders(self) -> list[dict[str, Any]] | None:
            return []

        async def get_trades(self) -> list[dict[str, Any]] | None:
            return []

        async def cancel_orders(self, order_ids: list[str]) -> bool:
            return True

        async def cancel_all(self) -> bool:
            return True

    oms = OrderManagementSystem(clock=clock, ledger=ledger, gateway=_OrphanPartialGateway())
    try:
        intent = OrderIntent(
            idempotency_key="k_orphan_partial",
            strategy_id="s1",
            strategy_type="tail_limit_maker",
            city="London",
            station_local_date="2026-07-10",
            event_id="ev1",
            condition_id="c1",
            market_id="m1",
            market_question="20C",
            bucket_label="20C",
            token_id="y20",
            counter_token_id="n20",
            outcome="YES",
            side="BUY",
            order_kind="LIMIT_GTD",
            limit_price=Decimal("0.90"),
            amount_usdc=Decimal("9.00"),
            shares=Decimal("10"),
            tick_size=Decimal("0.01"),
            min_order_size=Decimal("5"),
            neg_risk=True,
            post_only=True,
            created_ts=1000.0,
        )
        res = await ledger.reserve_and_create_intent(
            intent=intent,
            order_hash="0xorphan_hash",
            chain_expiration_ts=0,
            local_deadline_ts=0.0,
            city_daily_cap=Decimal("100"),
            target_cap=Decimal("50"),
            allow_multi_strategy_same_side=False,
            wallet_cash_usdc=Decimal("100"),
            now_ts=1000.0,
        )
        assert res.accepted and res.order_id is not None

        clock.set_ts(1020.0)
        await oms.reconcile_open_orders()

        row = await ledger.get_order(res.order_id)
        assert row is not None
        assert row["state"] == "PARTIALLY_FILLED"
        assert row["clob_order_id"] == "clob_orphan_1"
        assert Decimal(str(row["shares_filled"])) == Decimal("4")
        positions = await ledger.list_open_positions()
        assert len(positions) == 1
        assert positions[0].shares == Decimal("4")
    finally:
        await ledger.close()
