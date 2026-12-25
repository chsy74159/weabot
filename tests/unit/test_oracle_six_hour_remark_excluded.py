"""Regression test ensuring METAR 6-hour max/min remarks never pollute daily truth."""

from datetime import date, datetime, timezone
from decimal import Decimal

from weabot.domain.oracle import build_station_daily_truth, evaluate_bucket_settlement_state
from weabot.domain.partition import parse_bucket_bound
from weabot.domain.stations import resolve_station
from weabot.domain.units import build_observation_reading


def test_metar_six_hour_remarks_excluded_from_daily_truth_dallas_2026_12_24() -> None:
    station = resolve_station("Dallas")
    assert station is not None

    r_1753 = build_observation_reading(
        obs_ts=int(datetime(2026, 12, 24, 17, 53, 0, tzinfo=timezone.utc).timestamp()),
        reported_temp_c=Decimal("6"),
        settlement_unit="F",
        raw_metar=(
            "METAR KDAL 241753Z 32009KT 10SM BKN090 BKN110 BKN250 06/M09 A3029 "
            "RMK AO2 SLP258 T00561094 10056 21011 50002"
        ),
    )
    r_1953 = build_observation_reading(
        obs_ts=int(datetime(2026, 12, 24, 19, 53, 0, tzinfo=timezone.utc).timestamp()),
        reported_temp_c=Decimal("7"),
        settlement_unit="F",
        raw_metar=(
            "METAR KDAL 241953Z 26008G17KT 10SM BKN080 BKN110 BKN250 07/M12 A3023 "
            "RMK AO2 SLP239 VIRGA DSNT S-SW T00721117"
        ),
    )
    r_2253 = build_observation_reading(
        obs_ts=int(datetime(2026, 12, 24, 22, 53, 0, tzinfo=timezone.utc).timestamp()),
        reported_temp_c=Decimal("7"),
        settlement_unit="F",
        raw_metar=(
            "METAR KDAL 242253Z 27010G17KT 10SM FEW075 SCT090 07/M10 A3022 "
            "RMK AO2 SLP234 VIRGA DSNT NE-E T00721100"
        ),
    )
    r_2353 = build_observation_reading(
        obs_ts=int(datetime(2026, 12, 24, 23, 53, 0, tzinfo=timezone.utc).timestamp()),
        reported_temp_c=Decimal("6"),
        settlement_unit="F",
        raw_metar=(
            "METAR KDAL 242353Z 29008KT 10SM FEW070 06/M09 A3022 "
            "RMK AO2 SLP236 T00611089 10078 20050 53000"
        ),
    )

    # Parsing still extracts 6-hour remarks accurately.
    assert r_2353.six_hour_max_settlement == 46
    assert r_2353.six_hour_min_settlement == 41
    assert r_1753.six_hour_min_settlement == 30

    truth = build_station_daily_truth(
        station,
        [r_1753, r_1953, r_2253, r_2353],
        target_date=date(2026, 12, 24),
        now_ts=datetime(2026, 12, 24, 23, 55, 45, tzinfo=timezone.utc).timestamp(),
    )
    assert truth.obs_count == 4
    assert truth.max_lower_bound == 45
    assert truth.max_upper_bound == 45
    assert truth.min_lower_bound == 42
    assert truth.min_upper_bound == 42

    hi_bound = parse_bucket_bound("44-45°F", default_unit="F")
    assert hi_bound is not None
    assert evaluate_bucket_settlement_state(hi_bound, truth, "highest") == "STILL_LIVE"

    lo_bound = parse_bucket_bound("42-43°F", default_unit="F")
    assert lo_bound is not None
    assert evaluate_bucket_settlement_state(lo_bound, truth, "lowest") == "STILL_LIVE"
