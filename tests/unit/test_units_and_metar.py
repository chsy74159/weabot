"""Unit tests for meteorological rounding, METAR T-group remarks, and midnight cutoff."""

from datetime import date, datetime
from decimal import Decimal
from zoneinfo import ZoneInfo

from weabot.domain.oracle import build_station_daily_truth
from weabot.domain.stations import resolve_station
from weabot.domain.units import (
    build_observation_reading,
    parse_metar_remarks,
    round_half_up_int,
)


def test_round_half_up_vs_bankers_rounding() -> None:
    assert round_half_up_int(Decimal("2.5")) == 3
    assert round_half_up_int(Decimal("3.5")) == 4
    assert round_half_up_int(Decimal("68.5")) == 69
    assert round_half_up_int(Decimal("69.5")) == 70


def test_parse_metar_t_group_and_6hr_extremes() -> None:
    raw = "METAR KLGA 201851Z 24010KT 10SM FEW050 22/14 A3002 RMK AO2 T02170139 10250 20110"
    rem = parse_metar_remarks(raw)
    assert rem.is_speci is False
    assert rem.exact_temp_c == Decimal("21.7")
    assert rem.exact_dewpoint_c == Decimal("13.9")
    assert rem.six_hour_max_c == Decimal("25.0")
    assert rem.six_hour_min_c == Decimal("11.0")

    reading = build_observation_reading(
        obs_ts=1792522260,
        reported_temp_c=Decimal("22"),
        settlement_unit="F",
        raw_metar=raw,
    )
    assert reading.precision_grade == "EXACT_T_GROUP_F"
    # 21.7°C = 71.06°F -> 71°F (whereas whole 22°C = 71.6°F -> 72°F!)
    assert reading.settlement_temp_int == 71
    assert reading.min_possible_settlement == 71
    assert reading.max_possible_settlement == 71
    assert reading.six_hour_max_settlement == 77


def test_parse_negative_metar_t_group() -> None:
    raw = "SPECI KORD 150215Z 33015KT 2SM -SN BKN012 M02/M05 A2990 RMK AO2 T10221050"
    rem = parse_metar_remarks(raw)
    assert rem.is_speci is True
    assert rem.exact_temp_c == Decimal("-2.2")
    reading = build_observation_reading(
        obs_ts=1792522260,
        reported_temp_c=Decimal("-2"),
        settlement_unit="F",
        raw_metar=raw,
    )
    assert reading.settlement_temp_int == 28


def test_quantized_f_bounds_without_t_group() -> None:
    reading = build_observation_reading(
        obs_ts=1792522260,
        reported_temp_c=Decimal("24"),
        settlement_unit="F",
        raw_metar="METAR KLGA 201851Z 24010KT 10SM CLR 24/12 A3000",
    )
    assert reading.precision_grade == "QUANTIZED_F"
    # 23.5°C = 74.3°F -> 74; 24.5°C = 76.1°F -> 76
    assert reading.min_possible_settlement == 74
    assert reading.max_possible_settlement == 76


def test_strict_local_midnight_cutoff_excludes_yesterday_max() -> None:
    station = resolve_station("New York")
    assert station is not None
    tz = ZoneInfo(station.tz_name)

    yesterday_2351 = int(datetime(2026, 10, 19, 23, 51, tzinfo=tz).timestamp())
    today_0051 = int(datetime(2026, 10, 20, 0, 51, tzinfo=tz).timestamp())
    today_0151 = int(datetime(2026, 10, 20, 1, 51, tzinfo=tz).timestamp())

    r_yest = build_observation_reading(
        obs_ts=yesterday_2351,
        reported_temp_c=Decimal("25"),
        settlement_unit="F",
        raw_metar="METAR KLGA 200351Z 25/10 RMK T02500100",
    )
    # 00:51 observation carries a 6-hour max remark that includes yesterday evening!
    r_0051 = build_observation_reading(
        obs_ts=today_0051,
        reported_temp_c=Decimal("15"),
        settlement_unit="F",
        raw_metar="METAR KLGA 200451Z 15/10 RMK T01500100 10260 20150",
    )
    r_0151 = build_observation_reading(
        obs_ts=today_0151,
        reported_temp_c=Decimal("14"),
        settlement_unit="F",
        raw_metar="METAR KLGA 200551Z 14/10 RMK T01400100",
    )

    truth = build_station_daily_truth(
        station,
        [r_yest, r_0051, r_0151],
        target_date=date(2026, 10, 20),
        now_ts=float(today_0151 + 60),
    )
    assert truth.obs_count == 2
    assert truth.max_lower_bound == 59  # 15.0°C = 59°F, NOT yesterday's 77°F or 79°F!
    assert truth.min_upper_bound == 57  # 14.0°C = 57°F
