"""Unit tests for joint event bucket parsing, partition validation, and boundary states."""

from datetime import date, datetime
from decimal import Decimal
from zoneinfo import ZoneInfo

from weabot.domain.oracle import (
    build_station_daily_truth,
    evaluate_bucket_settlement_state,
)
from weabot.domain.partition import (
    MarketBucketInput,
    parse_bucket_bound,
    validate_event_partition,
)
from weabot.domain.stations import resolve_station
from weabot.domain.units import build_observation_reading


def test_bucket_parsing_and_date_number_immunity() -> None:
    b_between = parse_bucket_bound("Between 74°F and 75°F", default_unit="F")
    assert b_between is not None
    assert b_between.kind == "RANGE"
    assert (b_between.lo_int, b_between.hi_int, b_between.unit) == (74, 75, "F")

    # Regression: question fallback must NEVER parse "May 29" as 29°C!
    b_question = parse_bucket_bound(
        "",
        "Will the highest temperature in London on May 29 be 14°C?",
        default_unit="C",
    )
    assert b_question is not None
    assert (b_question.lo_int, b_question.hi_int, b_question.unit) == (14, 14, "C")


def test_validate_complete_partition_and_reject_gaps() -> None:
    valid_inputs = [
        MarketBucketInput("m1", "q1", "30°C or below", "y1", "n1"),
        MarketBucketInput("m2", "q2", "31°C", "y2", "n2"),
        MarketBucketInput("m3", "q3", "32°C", "y3", "n3"),
        MarketBucketInput("m4", "q4", "33°C or higher", "y4", "n4"),
    ]
    res = validate_event_partition(valid_inputs, default_unit="C")
    assert res.is_valid is True
    assert len(res.buckets) == 4
    assert res.buckets[0].bound.lo_int is None
    assert res.buckets[-1].bound.hi_int is None

    gap_inputs = [
        MarketBucketInput("m1", "q1", "30°C or below", "y1", "n1"),
        MarketBucketInput("m2", "q2", "32°C or higher", "y2", "n2"),
    ]
    gap_res = validate_event_partition(gap_inputs, default_unit="C")
    assert gap_res.is_valid is False
    assert "gap" in gap_res.reason


def test_open_top_locked_win_and_middle_eliminated() -> None:
    st = resolve_station("London")
    assert st is not None
    tz = ZoneInfo(st.tz_name)
    ts = int(datetime(2026, 7, 15, 14, 30, tzinfo=tz).timestamp())
    reading = build_observation_reading(
        obs_ts=ts,
        reported_temp_c=Decimal("37"),
        settlement_unit="C",
        raw_metar="METAR EGLC 151330Z 37/15",
    )
    truth = build_station_daily_truth(
        st, [reading], target_date=date(2026, 7, 15), now_ts=float(ts + 60)
    )

    top_bucket = parse_bucket_bound("36°C or higher", default_unit="C")
    mid_bucket = parse_bucket_bound("34°C", default_unit="C")
    assert top_bucket is not None and mid_bucket is not None

    # Open-top bracket MUST lock win at 37°C (never self-blocked!)
    assert evaluate_bucket_settlement_state(top_bucket, truth, "highest") == "LOCKED_WIN"
    # Middle bracket MUST be eliminated at 37°C
    assert evaluate_bucket_settlement_state(mid_bucket, truth, "highest") == "ELIMINATED"
