"""Entry-gate tests for elimination-tier Buy NO (low_temp_no).

ELIMINATED is no longer an entry precondition: once a bucket is mathematically eliminated the
market has already repriced NO to ~0.999, so no edge remains under no_max_price. Entry is driven
by the peak/trough timing window plus the price band; a still-live bucket is an accepted tail risk.
"""

from __future__ import annotations

from datetime import date, datetime
from decimal import Decimal
from zoneinfo import ZoneInfo

from weabot.domain.fees import FeeSchedule
from weabot.domain.models import MarketOutcomeSpec, WeatherEventSpec
from weabot.domain.oracle import HourlyForecastPoint, build_station_daily_truth
from weabot.domain.orderbook import OrderBookHub
from weabot.domain.partition import MarketBucketInput, validate_event_partition
from weabot.domain.stations import SettlementRuleVerifier, resolve_station
from weabot.domain.units import build_observation_reading
from weabot.strategies.duty_timer import DebounceSustainTimer
from weabot.strategies.low_temp_eliminator import evaluate_low_temp_eliminator
from weabot.strategies.models import StrategyConfig

_DAY = date(2026, 8, 10)


def _make_london_lowest_event() -> tuple:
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
    ev = WeatherEventSpec(
        event_id="ev_lon_low",
        slug="ev_lon_low",
        title="Lowest temperature in London?",
        category="lowest",
        city_hint="London",
        target_date=_DAY,
        resolution_source=st.resolution_url,
        description="",
        neg_risk=True,
        verification=ver,
        partition=part,
        markets=markets,
    )
    return st, ev


def _book(now_ts: float) -> OrderBookHub:
    hub = OrderBookHub()
    hub.register_pair("y11", "n11")
    hub.get_or_create("y11").apply_snapshot(
        [(Decimal("0.02"), Decimal("100"))],
        [(Decimal("0.03"), Decimal("100"))],
        ts=now_ts,
    )
    return hub


def _strategy(**overrides: object) -> StrategyConfig:
    base = dict(
        name="ElimLow",
        strategy_type="low_temp_no",
        market_category="lowest",
        min_price=Decimal("0.001"),
        max_price=Decimal("0.10"),
        no_max_price=Decimal("0.99"),
        sustain_seconds=0,
    )
    base.update(overrides)
    return StrategyConfig(**base)  # type: ignore[arg-type]


def _fc_passed_trough(st) -> list[HourlyForecastPoint]:
    tz = ZoneInfo(st.tz_name)
    return [
        HourlyForecastPoint(
            ts=int(datetime(2026, 8, 10, 5, 0, tzinfo=tz).timestamp()), temp_c=Decimal("12.0")
        ),
        HourlyForecastPoint(
            ts=int(datetime(2026, 8, 10, 10, 0, tzinfo=tz).timestamp()), temp_c=Decimal("17.0")
        ),
    ]


def test_still_live_bucket_can_enter_once_trough_passed() -> None:
    """The whole point: no edge is left after elimination, so a live bucket must be tradable."""
    st, ev = _make_london_lowest_event()
    tz = ZoneInfo(st.tz_name)
    t_1000 = datetime(2026, 8, 10, 10, 0, tzinfo=tz).timestamp()

    # METAR daily min so far is 12C -> "11C or higher" is STILL_LIVE, not eliminated
    r_warm = build_observation_reading(
        obs_ts=int(t_1000 - 600),
        reported_temp_c=Decimal("12"),
        settlement_unit="C",
        raw_metar="METAR EGLC 100900Z 12/08",
    )
    truth = build_station_daily_truth(st, [r_warm], target_date=_DAY, now_ts=t_1000)

    evals = evaluate_low_temp_eliminator(
        strategy=_strategy(),
        event=ev,
        truth=truth,
        forecast=_fc_passed_trough(st),
        book_hub=_book(t_1000),
        timer=DebounceSustainTimer(),
        now_ts=t_1000,
    )
    assert evals[0].settlement_state == "STILL_LIVE"
    assert evals[0].conditions["peak"] is True
    assert evals[0].intent is not None
    assert evals[0].intent.outcome == "NO"


def test_missing_metar_blocks_when_require_fresh_metar() -> None:
    """Data-quality gate (not an elimination gate): never trade blind."""
    st, ev = _make_london_lowest_event()
    tz = ZoneInfo(st.tz_name)
    t_1000 = datetime(2026, 8, 10, 10, 0, tzinfo=tz).timestamp()
    truth_empty = build_station_daily_truth(st, [], target_date=_DAY, now_ts=t_1000)

    evals = evaluate_low_temp_eliminator(
        strategy=_strategy(),
        event=ev,
        truth=truth_empty,
        forecast=_fc_passed_trough(st),
        book_hub=_book(t_1000),
        timer=DebounceSustainTimer(),
        now_ts=t_1000,
    )
    assert evals[0].intent is None
    assert evals[0].conditions["peak"] is False
    assert any("require_fresh_metar" in r for r in evals[0].peak_reasons)


def test_missing_metar_allowed_when_require_fresh_metar_disabled() -> None:
    """Timing + price band alone are enough once the operator opts out of the METAR gate."""
    st, ev = _make_london_lowest_event()
    tz = ZoneInfo(st.tz_name)
    t_1000 = datetime(2026, 8, 10, 10, 0, tzinfo=tz).timestamp()
    truth_empty = build_station_daily_truth(st, [], target_date=_DAY, now_ts=t_1000)

    evals = evaluate_low_temp_eliminator(
        strategy=_strategy(require_fresh_metar=False),
        event=ev,
        truth=truth_empty,
        forecast=_fc_passed_trough(st),
        book_hub=_book(t_1000),
        timer=DebounceSustainTimer(),
        now_ts=t_1000,
    )
    assert evals[0].conditions["peak"] is True
    assert evals[0].intent is not None


def _make_london_highest_event() -> tuple:
    st = resolve_station("London")
    assert st is not None
    ver = SettlementRuleVerifier.verify("London", st.resolution_url)
    part = validate_event_partition(
        [
            MarketBucketInput("m1", "15°C or below", "15°C or below", "y15", "n15"),
            MarketBucketInput("m2", "16°C", "16°C", "y16", "n16"),
            MarketBucketInput("m3", "17°C or higher", "17°C or higher", "y17", "n17"),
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
    ev = WeatherEventSpec(
        event_id="ev_lon_high",
        slug="ev_lon_high",
        title="Highest temperature in London?",
        category="highest",
        city_hint="London",
        target_date=_DAY,
        resolution_source=st.resolution_url,
        description="",
        neg_risk=True,
        verification=ver,
        partition=part,
        markets=markets,
    )
    return st, ev


def _book_high(now_ts: float) -> OrderBookHub:
    hub = OrderBookHub()
    hub.register_pair("y15", "n15")
    hub.get_or_create("y15").apply_snapshot(
        [(Decimal("0.02"), Decimal("100"))],
        [(Decimal("0.03"), Decimal("100"))],
        ts=now_ts,
    )
    return hub


def _fc_afternoon_peak(st) -> list[HourlyForecastPoint]:
    tz = ZoneInfo(st.tz_name)
    return [
        HourlyForecastPoint(
            ts=int(datetime(2026, 8, 10, 10, 0, tzinfo=tz).timestamp()), temp_c=Decimal("16.0")
        ),
        HourlyForecastPoint(
            ts=int(datetime(2026, 8, 10, 15, 0, tzinfo=tz).timestamp()), temp_c=Decimal("22.0")
        ),
    ]


def test_pre_peak_blocked_by_default_but_allowed_when_require_peak_passed_disabled() -> None:
    """Default require_peak_passed=True blocks pre-peak entry; False allows entry on target date."""
    from weabot.config import RuntimeSettings

    st, ev = _make_london_highest_event()
    tz = ZoneInfo(st.tz_name)
    t_1100 = datetime(2026, 8, 10, 11, 0, tzinfo=tz).timestamp()
    r_obs = build_observation_reading(
        obs_ts=int(t_1100 - 600),
        reported_temp_c=Decimal("17"),
        settlement_unit="C",
        raw_metar="METAR EGLC 101050Z 17/10",
    )
    truth = build_station_daily_truth(st, [r_obs], target_date=_DAY, now_ts=t_1100)
    settings = RuntimeSettings(peak_check_mode="weather_only")

    blocked = evaluate_low_temp_eliminator(
        strategy=_strategy(market_category="highest"),
        event=ev,
        truth=truth,
        forecast=_fc_afternoon_peak(st),
        book_hub=_book_high(t_1100),
        timer=DebounceSustainTimer(),
        now_ts=t_1100,
        settings=settings,
    )
    assert blocked[0].conditions["peak"] is False
    assert blocked[0].intent is None

    allowed = evaluate_low_temp_eliminator(
        strategy=_strategy(market_category="highest", require_peak_passed=False),
        event=ev,
        truth=truth,
        forecast=_fc_afternoon_peak(st),
        book_hub=_book_high(t_1100),
        timer=DebounceSustainTimer(),
        now_ts=t_1100,
        settings=settings,
    )
    assert allowed[0].conditions["peak"] is True
    assert allowed[0].intent is not None
    assert allowed[0].intent.outcome == "NO"


def test_future_target_date_still_blocked_even_when_require_peak_passed_disabled() -> None:
    """Disabling require_peak_passed must never bypass the target-date redline."""
    st, ev = _make_london_highest_event()
    tz = ZoneInfo(st.tz_name)
    t_prev_day = datetime(2026, 8, 9, 20, 0, tzinfo=tz).timestamp()
    truth_empty = build_station_daily_truth(st, [], target_date=_DAY, now_ts=t_prev_day)

    evals = evaluate_low_temp_eliminator(
        strategy=_strategy(
            market_category="highest",
            require_peak_passed=False,
            require_fresh_metar=False,
        ),
        event=ev,
        truth=truth_empty,
        forecast=_fc_afternoon_peak(st),
        book_hub=_book_high(t_prev_day),
        timer=DebounceSustainTimer(),
        now_ts=t_prev_day,
    )
    assert evals[0].conditions["peak"] is False
    assert evals[0].intent is None
    assert any("尚未进入盘口目标日期" in r for r in evals[0].peak_reasons)


def test_require_peak_passed_disabled_still_enforces_fresh_metar_and_locked_win() -> None:
    """Disabling require_peak_passed must still enforce require_fresh_metar and LOCKED_WIN veto."""
    st, ev = _make_london_highest_event()
    tz = ZoneInfo(st.tz_name)
    t_1100 = datetime(2026, 8, 10, 11, 0, tzinfo=tz).timestamp()
    truth_empty = build_station_daily_truth(st, [], target_date=_DAY, now_ts=t_1100)

    evals = evaluate_low_temp_eliminator(
        strategy=_strategy(
            market_category="highest",
            require_peak_passed=False,
            require_fresh_metar=True,
        ),
        event=ev,
        truth=truth_empty,
        forecast=_fc_afternoon_peak(st),
        book_hub=_book_high(t_1100),
        timer=DebounceSustainTimer(),
        now_ts=t_1100,
    )
    assert evals[0].conditions["peak"] is False
    assert evals[0].intent is None
    assert any("require_fresh_metar" in r for r in evals[0].peak_reasons)


def test_lowest_pre_trough_allowed_when_require_peak_passed_disabled_and_update_model() -> None:
    """Lowest markets also honor require_peak_passed=False pre-trough, and StrategyUpdate accepts it."""
    from weabot.strategies.models import StrategyUpdate

    st, ev = _make_london_lowest_event()
    tz = ZoneInfo(st.tz_name)
    t_0400 = datetime(2026, 8, 10, 4, 0, tzinfo=tz).timestamp()
    r_obs = build_observation_reading(
        obs_ts=int(t_0400 - 600),
        reported_temp_c=Decimal("10"),
        settlement_unit="C",
        raw_metar="METAR EGLC 100350Z 10/08",
    )
    truth = build_station_daily_truth(st, [r_obs], target_date=_DAY, now_ts=t_0400)

    blocked = evaluate_low_temp_eliminator(
        strategy=_strategy(market_category="lowest", require_peak_passed=True),
        event=ev,
        truth=truth,
        forecast=_fc_passed_trough(st),
        book_hub=_book(t_0400),
        timer=DebounceSustainTimer(),
        now_ts=t_0400,
    )
    assert blocked[0].conditions["peak"] is False
    assert blocked[0].intent is None

    allowed = evaluate_low_temp_eliminator(
        strategy=_strategy(market_category="lowest", require_peak_passed=False),
        event=ev,
        truth=truth,
        forecast=_fc_passed_trough(st),
        book_hub=_book(t_0400),
        timer=DebounceSustainTimer(),
        now_ts=t_0400,
    )
    assert allowed[0].conditions["peak"] is True
    assert allowed[0].intent is not None
    assert allowed[0].intent.outcome == "NO"

    upd = StrategyUpdate(require_peak_passed=False)
    assert upd.require_peak_passed is False


