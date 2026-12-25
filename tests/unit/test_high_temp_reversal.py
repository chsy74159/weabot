"""Unit and replay tests for High-Temp Reversal Hunter (Type A) and enriched weather data."""

from __future__ import annotations

from dataclasses import replace
from datetime import date, datetime
from decimal import Decimal
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest

from weabot.adapters.noaa_metar import parse_awc_metar_items
from weabot.adapters.open_meteo import parse_open_meteo_hourly
from weabot.config import RuntimeSettings
from weabot.domain.fees import FeeSchedule
from weabot.domain.models import MarketOutcomeSpec, OpenPositionView, WeatherEventSpec
from weabot.domain.oracle import (
    HourlyForecastPoint,
    build_station_daily_truth,
)
from weabot.domain.orderbook import OrderBookHub
from weabot.domain.partition import MarketBucketInput, validate_event_partition
from weabot.domain.stations import (
    SettlementRuleVerifier,
    is_wind_in_sectors,
    resolve_station,
)
from weabot.domain.units import build_observation_reading, parse_metar_body
from weabot.domain.weather_risk import build_city_weather_summary
from weabot.engine.replay import ReplayFrame, ReplayHarness
from weabot.strategies.duty_timer import DebounceSustainTimer
from weabot.strategies.high_temp_reversal import (
    _compute_observed_extremes,
    compute_reversal_score,
    evaluate_high_temp_reversal,
    evaluate_reversal_exits,
)
from weabot.strategies.models import StrategyConfig


def _make_city_highest_event(
    *,
    city: str,
    buckets: list[MarketBucketInput],
    unit: str,
    target_date: date = date(2026, 8, 10),
    tick_size: Decimal = Decimal("0.01"),
    min_order_size: Decimal = Decimal("5"),
) -> tuple:
    st = resolve_station(city)
    assert st is not None
    ver = SettlementRuleVerifier.verify(city, st.resolution_url)
    part = validate_event_partition(buckets, default_unit=unit)  # type: ignore[arg-type]
    fs = FeeSchedule()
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
            min_order_size=min_order_size,
            fee_schedule=fs,
        )
        for b in part.buckets
    )
    ev = WeatherEventSpec(
        event_id=f"ev_{city.lower().replace(' ', '_')}",
        slug=f"ev_{city.lower().replace(' ', '_')}",
        title=f"Highest temperature in {city}?",
        category="highest",
        city_hint=city,
        target_date=target_date,
        resolution_source=st.resolution_url,
        description="",
        neg_risk=True,
        verification=ver,
        partition=part,
        markets=markets,
    )
    return st, ev


def test_metar_body_wind_dewpoint_and_sector_wraparound() -> None:
    # 1. KT with gust + 1/2SM visibility fraction should NOT confuse temp/dewpoint regex
    w1 = parse_metar_body("KLAX 101953Z 07015G24KT 1/2SM CLR 32/08 A2992 RMK AO2 T03220078")
    assert w1.wind_dir_deg == 70
    assert w1.wind_speed_kmh == Decimal("27.8")
    assert w1.wind_gust_kmh == Decimal("44.4")
    assert w1.body_dewpoint_c == Decimal("8")

    # 2. MPS and negative dewpoint M05
    w2 = parse_metar_body("ZBAA 100600Z 30006MPS 9999 FEW040 12/M05 Q1020")
    assert w2.wind_dir_deg == 300
    assert w2.wind_speed_kmh == Decimal("21.6")
    assert w2.body_dewpoint_c == Decimal("-5")

    # 3. KMH, VRB, and calm wind 00000KT
    w3 = parse_metar_body("ZSPD 100600Z VRB10KMH CAVOK 25/18 Q1010")
    assert w3.wind_dir_deg is None
    assert w3.wind_speed_kmh == Decimal("10.0")
    assert w3.body_dewpoint_c == Decimal("18")

    w4 = parse_metar_body("KDEN 100600Z 00000KT 10SM CLR 20/02 A3000")
    assert w4.wind_dir_deg is None
    assert w4.wind_speed_kmh == Decimal("0.0")

    # 4. RMK T-group overrides body integer dewpoint; fallback fills missing body fields
    r_exact = build_observation_reading(
        obs_ts=1_786_388_000,
        reported_temp_c=Decimal("32"),
        settlement_unit="F",
        raw_metar="KLAX 101953Z 07015G24KT 32/08 RMK T03220078",
    )
    assert r_exact.dewpoint_c == Decimal("7.8")
    assert r_exact.wind_dir_deg == 70
    assert r_exact.wind_speed_kmh == Decimal("27.8")

    # 5. AWC JSON fallback parsing
    st_la = resolve_station("Los Angeles")
    assert st_la is not None
    awc = parse_awc_metar_items(
        [
            {
                "icaoId": "KLAX",
                "obsTime": 1_786_388_000,
                "temp": 31,
                "dewp": 5.5,
                "wdir": 65,
                "wspd": 12,
                "wgst": 20,
                "rawOb": "KLAX 101953Z AUTO",
            }
        ],
        st_la,
    )
    assert len(awc) == 1
    assert awc[0].dewpoint_c == Decimal("5.5")
    assert awc[0].wind_dir_deg == 65
    assert awc[0].wind_speed_kmh == Decimal("22.2")
    assert awc[0].wind_gust_kmh == Decimal("37.0")

    # 6. 360° wrap-around sector check (Milan 315..45)
    assert is_wind_in_sectors(350, ((315, 45),)) is True
    assert is_wind_in_sectors(15, ((315, 45),)) is True
    assert is_wind_in_sectors(180, ((315, 45),)) is False
    assert is_wind_in_sectors(None, ((315, 45),)) is False


def test_open_meteo_new_fields_and_backward_compat() -> None:
    pts_full = parse_open_meteo_hourly(
        {
            "hourly": {
                "time": [1786363200, 1786366800],
                "temperature_2m": [28.5, 30.2],
                "precipitation_probability": [10, 5],
                "precipitation": [0.0, 0.0],
                "weather_code": [1, 0],
                "wind_speed_10m": [14.0, 18.5],
                "wind_direction_10m": [60, 355],
                "dew_point_2m": [11.2, 8.4],
                "relative_humidity_2m": [42, 26],
                "cloud_cover": [70, 20],
                "shortwave_radiation": [350, 720],
            }
        }
    )
    assert len(pts_full) == 2
    assert pts_full[0].wind_direction_deg == 60
    assert pts_full[1].dewpoint_c == Decimal("8.4")
    assert pts_full[1].relative_humidity_pct == Decimal("26")
    assert pts_full[1].cloud_cover_pct == Decimal("20")

    # Legacy minimal payload without new arrays still parses cleanly
    pts_legacy = parse_open_meteo_hourly(
        {
            "hourly": {
                "time": [1786363200],
                "temperature_2m": [25.0],
            }
        }
    )
    assert len(pts_legacy) == 1
    assert pts_legacy[0].wind_direction_deg is None
    assert pts_legacy[0].dewpoint_c is None
    assert pts_legacy[0].relative_humidity_pct is None
    assert pts_legacy[0].cloud_cover_pct is None


def test_orderbook_rolling_history_and_mirror_momentum() -> None:
    hub = OrderBookHub()
    hub.register_pair("y35", "n35")
    t0 = 1_786_360_000.0
    # 10m ago: y35 bid=0.05 -> n35 ask=0.95
    hub.get_or_create("y35").apply_snapshot(
        [(Decimal("0.05"), Decimal("50"))],
        [(Decimal("0.07"), Decimal("50"))],
        ts=t0,
    )
    # Unchanged price 5s later is throttled
    hub.get_or_create("y35").apply_snapshot(
        [(Decimal("0.05"), Decimal("50"))],
        [(Decimal("0.07"), Decimal("50"))],
        ts=t0 + 5.0,
    )
    # 2m ago: y35 bid jumps to 0.11 (+120%)
    hub.get_or_create("y35").apply_snapshot(
        [(Decimal("0.11"), Decimal("40"))],
        [(Decimal("0.13"), Decimal("40"))],
        ts=t0 + 600.0,
    )
    hist_y = hub.get_price_history("y35", since_ts=t0 - 10.0, until_ts=t0 + 900.0)
    hist_n = hub.get_price_history("n35", since_ts=t0 - 10.0, until_ts=t0 + 900.0)
    assert len(hist_y) == 2
    assert hist_y[0].best_bid == Decimal("0.05")
    assert hist_y[1].best_bid == Decimal("0.11")
    # Counter token n35 automatically got mirrored asks
    assert len(hist_n) == 2
    assert hist_n[0].best_ask == Decimal("0.95")
    assert hist_n[1].best_ask == Decimal("0.89")


def test_reversal_foehn_breakout_buy_no_and_buy_yes() -> None:
    st, ev = _make_city_highest_event(
        city="Beijing",
        unit="C",
        buckets=[
            MarketBucketInput("m33", "33°C or below", "33°C or below", "y33", "n33"),
            MarketBucketInput("m34", "34°C", "34°C", "y34", "n34"),
            MarketBucketInput("m35", "35°C or higher", "35°C or higher", "y35", "n35"),
        ],
    )
    tz = ZoneInfo(st.tz_name)
    t_1200 = datetime(2026, 8, 10, 12, 0, tzinfo=tz).timestamp()
    t_1300 = datetime(2026, 8, 10, 13, 0, tzinfo=tz).timestamp()
    t_1500 = datetime(2026, 8, 10, 15, 0, tzinfo=tz).timestamp()

    fc = [
        HourlyForecastPoint(ts=int(t_1200), temp_c=Decimal("31.5"), shortwave_radiation=Decimal("650")),
        HourlyForecastPoint(ts=int(t_1300), temp_c=Decimal("32.5"), shortwave_radiation=Decimal("700")),
        HourlyForecastPoint(ts=int(t_1500), temp_c=Decimal("34.0"), shortwave_radiation=Decimal("600")),
    ]
    # Beijing foehn sector is (270, 335). At 13:00 temp jumps +1.6C/h, dewpoint plunges -3.5C, wind 300° @ 14KT (25.9 km/h),
    # and temp 34.4C is 0.1C shy of 34.5C upper bound (S1=25, S2=15, S3=25, S5=15 -> 80 points)
    readings = [
        build_observation_reading(
            obs_ts=int(t_1200),
            reported_temp_c=Decimal("32.8"),
            settlement_unit="C",
            raw_metar="ZBAA 100400Z 21006KT 33/14",
            fallback_dewpoint_c=Decimal("14.0"),
        ),
        build_observation_reading(
            obs_ts=int(t_1300),
            reported_temp_c=Decimal("34.4"),
            settlement_unit="C",
            raw_metar="ZBAA 100500Z 30014KT 34/10",
            fallback_dewpoint_c=Decimal("10.5"),
        ),
    ]
    truth = build_station_daily_truth(st, readings, target_date=date(2026, 8, 10), now_ts=t_1300)
    summary = build_city_weather_summary(
        station=st, forecast=fc, target_date=date(2026, 8, 10), now_ts=t_1300
    )

    hub = OrderBookHub()
    hub.register_pair("y34", "n34")
    hub.register_pair("y35", "n35")
    hub.get_or_create("y34").apply_snapshot(
        [(Decimal("0.88"), Decimal("100"))],
        [(Decimal("0.90"), Decimal("100"))],
        ts=t_1300,
    )
    hub.get_or_create("n34").apply_snapshot(
        [(Decimal("0.10"), Decimal("100"))],
        [(Decimal("0.12"), Decimal("100"))],
        ts=t_1300,
    )
    hub.get_or_create("y35").apply_snapshot(
        [(Decimal("0.09"), Decimal("100"))],
        [(Decimal("0.11"), Decimal("100"))],
        ts=t_1300,
    )

    # 1. Default buy_consensus_no -> buys n34 (NO on 34°C)
    strat_no = StrategyConfig(
        name="RevNO",
        strategy_type="high_temp_reversal",
        reversal_target_mode="buy_consensus_no",
        observe_only=False,
        sustain_seconds=0,
        order_amount_usdc=Decimal("5"),
    )
    res_no = evaluate_high_temp_reversal(
        strategy=strat_no,
        event=ev,
        truth=truth,
        forecast=fc,
        book_hub=hub,
        timer=DebounceSustainTimer(),
        now_ts=t_1300,
        weather_summary=summary,
    )
    assert len(res_no) == 1
    assert res_no[0].intent is not None
    assert res_no[0].intent.token_id == "n34"
    assert res_no[0].intent.outcome == "NO"
    assert res_no[0].intent.side == "BUY"
    assert res_no[0].net_ev_per_usdc is not None and res_no[0].net_ev_per_usdc >= Decimal("0.15")

    # 2. Optional buy_next_yes -> buys y35 (YES on 35°C or higher)
    strat_yes = StrategyConfig(
        name="RevYES",
        strategy_type="high_temp_reversal",
        reversal_target_mode="buy_next_yes",
        observe_only=False,
        sustain_seconds=0,
        order_amount_usdc=Decimal("5"),
    )
    res_yes = evaluate_high_temp_reversal(
        strategy=strat_yes,
        event=ev,
        truth=truth,
        forecast=fc,
        book_hub=hub,
        timer=DebounceSustainTimer(),
        now_ts=t_1300,
        weather_summary=summary,
    )
    assert len(res_yes) == 1
    assert res_yes[0].intent is not None
    assert res_yes[0].intent.token_id == "y35"
    assert res_yes[0].intent.outcome == "YES"


def test_reversal_rain_rebound_seabreeze_cloud_momentum_and_vetoes() -> None:
    st, ev = _make_city_highest_event(
        city="Shanghai",
        unit="C",
        buckets=[
            MarketBucketInput("m29", "29°C or below", "29°C or below", "y29", "n29"),
            MarketBucketInput("m30", "30°C", "30°C", "y30", "n30"),
            MarketBucketInput("m31", "31°C or higher", "31°C or higher", "y31", "n31"),
        ],
    )
    tz = ZoneInfo(st.tz_name)
    t_1100 = datetime(2026, 8, 10, 11, 0, tzinfo=tz).timestamp()
    t_1300 = datetime(2026, 8, 10, 13, 0, tzinfo=tz).timestamp()
    t_1400 = datetime(2026, 8, 10, 14, 0, tzinfo=tz).timestamp()
    t_1430 = datetime(2026, 8, 10, 14, 30, tzinfo=tz).timestamp()
    t_1500 = datetime(2026, 8, 10, 15, 0, tzinfo=tz).timestamp()

    # Nominal peak is 14:00, but morning rain cleared + high afternoon solar + coastal offshore wind (290°, onshore is 70..150)
    # should extend effective peak to 15.5h, allowing entry at 14:30!
    fc = [
        HourlyForecastPoint(
            ts=int(t_1100),
            temp_c=Decimal("27.0"),
            precip_prob=Decimal("80"),
            precip_mm=Decimal("2.5"),
            weather_code=61,
            cloud_cover_pct=Decimal("85"),
            shortwave_radiation=Decimal("180"),
        ),
        HourlyForecastPoint(
            ts=int(t_1300),
            temp_c=Decimal("28.5"),
            precip_prob=Decimal("20"),
            precip_mm=Decimal("0"),
            weather_code=2,
            cloud_cover_pct=Decimal("70"),
            shortwave_radiation=Decimal("280"),
        ),
        HourlyForecastPoint(
            ts=int(t_1400),
            temp_c=Decimal("29.6"),
            precip_prob=Decimal("10"),
            precip_mm=Decimal("0"),
            weather_code=1,
            wind_direction_deg=110,
            cloud_cover_pct=Decimal("30"),
            shortwave_radiation=Decimal("640"),
        ),
        HourlyForecastPoint(
            ts=int(t_1500),
            temp_c=Decimal("29.4"),
            precip_prob=Decimal("10"),
            precip_mm=Decimal("0"),
            weather_code=1,
            wind_direction_deg=110,
            cloud_cover_pct=Decimal("20"),
            shortwave_radiation=Decimal("620"),
        ),
    ]
    readings = [
        build_observation_reading(
            obs_ts=int(t_1300),
            reported_temp_c=Decimal("29.6"),
            settlement_unit="C",
            raw_metar="ZSPD 100500Z 29010KT 30/21",
        ),
        build_observation_reading(
            obs_ts=int(t_1400),
            reported_temp_c=Decimal("30.3"),
            settlement_unit="C",
            raw_metar="ZSPD 100600Z 29012KT 30/20",
        ),
        build_observation_reading(
            obs_ts=int(t_1430),
            reported_temp_c=Decimal("30.4"),
            settlement_unit="C",
            raw_metar="ZSPD 100630Z 29012KT 30/20",
        ),
    ]
    truth = build_station_daily_truth(st, readings, target_date=date(2026, 8, 10), now_ts=t_1430)
    summary = build_city_weather_summary(
        station=st, forecast=fc, target_date=date(2026, 8, 10), now_ts=t_1430
    )

    hub = OrderBookHub()
    hub.register_pair("y30", "n30")
    hub.register_pair("y31", "n31")
    # Book momentum on B+1 (0.04 -> 0.10)
    hub.get_or_create("y31").apply_snapshot(
        [(Decimal("0.04"), Decimal("50"))], [(Decimal("0.06"), Decimal("50"))], ts=t_1430 - 600
    )
    hub.get_or_create("y31").apply_snapshot(
        [(Decimal("0.10"), Decimal("50"))], [(Decimal("0.12"), Decimal("50"))], ts=t_1430
    )
    hub.get_or_create("y30").apply_snapshot(
        [(Decimal("0.88"), Decimal("80"))], [(Decimal("0.90"), Decimal("80"))], ts=t_1430
    )
    hub.get_or_create("n30").apply_snapshot(
        [(Decimal("0.10"), Decimal("80"))], [(Decimal("0.12"), Decimal("80"))], ts=t_1430
    )

    bd = compute_reversal_score(
        station=st,
        truth=truth,
        summary=summary,
        consensus_market=ev.markets[1],
        next_market=ev.markets[2],
        book_hub=hub,
        peak_hour_cfg=16,
        city_ov=None,
        now_ts=t_1430,
    )
    assert bd.s4_rain_rebound >= 15
    assert bd.s6_seabreeze_delay == 12
    assert bd.s7_cloud_clearing == 10
    assert bd.s8_book_momentum == 10
    assert bd.effective_peak_hour == pytest.approx(15.5)

    strat = StrategyConfig(
        name="RevSH",
        strategy_type="high_temp_reversal",
        observe_only=False,
        sustain_seconds=0,
        order_amount_usdc=Decimal("5"),
    )
    res_ok = evaluate_high_temp_reversal(
        strategy=strat,
        event=ev,
        truth=truth,
        forecast=fc,
        book_hub=hub,
        timer=DebounceSustainTimer(),
        now_ts=t_1430,
        weather_summary=summary,
    )
    assert res_ok[0].intent is not None

    # Observe-only blocks live order emission while marking timer TRIGGERED
    strat_obs = strat.model_copy(update={"observe_only": True})
    res_obs = evaluate_high_temp_reversal(
        strategy=strat_obs,
        event=ev,
        truth=truth,
        forecast=fc,
        book_hub=hub,
        timer=DebounceSustainTimer(),
        now_ts=t_1430,
        weather_summary=summary,
    )
    assert res_obs[0].timer.status == "TRIGGERED"
    assert res_obs[0].intent is None

    # Same-event duplicate position veto
    res_dup = evaluate_high_temp_reversal(
        strategy=strat,
        event=ev,
        truth=truth,
        forecast=fc,
        book_hub=hub,
        timer=DebounceSustainTimer(),
        now_ts=t_1430,
        weather_summary=summary,
        active_event_ids={ev.event_id},
    )
    assert res_dup[0].intent is None
    assert any("同事件已有反转持仓" in r for r in res_dup[0].peak_reasons)

    # Severe storm veto
    res_storm = evaluate_high_temp_reversal(
        strategy=strat,
        event=ev,
        truth=truth,
        forecast=fc,
        book_hub=hub,
        timer=DebounceSustainTimer(),
        now_ts=t_1430,
        weather_summary=summary,
        ai_decision="MELTDOWN",
    )
    assert res_storm[0].intent is None
    assert any("强对流" in r for r in res_storm[0].peak_reasons)

    # Post-peak consecutive cooling veto (readings cooling after eff_peak)
    t_1540 = datetime(2026, 8, 10, 15, 40, tzinfo=tz).timestamp()
    t_1550 = datetime(2026, 8, 10, 15, 50, tzinfo=tz).timestamp()
    cool_readings = readings + [
        build_observation_reading(obs_ts=int(t_1540), reported_temp_c=Decimal("30.1"), settlement_unit="C"),
        build_observation_reading(obs_ts=int(t_1550), reported_temp_c=Decimal("29.5"), settlement_unit="C"),
    ]
    cool_truth = build_station_daily_truth(
        st, cool_readings, target_date=date(2026, 8, 10), now_ts=t_1550
    )
    cool_summary = build_city_weather_summary(
        station=st, forecast=fc, target_date=date(2026, 8, 10), now_ts=t_1550
    )
    res_cool = evaluate_high_temp_reversal(
        strategy=strat,
        event=ev,
        truth=cool_truth,
        forecast=fc,
        book_hub=hub,
        timer=DebounceSustainTimer(),
        now_ts=t_1550,
        weather_summary=cool_summary,
    )
    assert res_cool[0].intent is None
    assert any("连续降温" in r for r in res_cool[0].peak_reasons)


@pytest.mark.asyncio
async def test_replay_reversal_take_profit_and_post_peak_time_stop(tmp_path: Path) -> None:
    st, ev = _make_city_highest_event(
        city="Beijing",
        unit="C",
        buckets=[
            MarketBucketInput("m33", "33°C or below", "33°C or below", "y33", "n33"),
            MarketBucketInput("m34", "34°C", "34°C", "y34", "n34"),
            MarketBucketInput("m35", "35°C or higher", "35°C or higher", "y35", "n35"),
        ],
    )
    tz = ZoneInfo(st.tz_name)
    t_1200 = datetime(2026, 8, 10, 12, 0, tzinfo=tz).timestamp()
    t_1300 = datetime(2026, 8, 10, 13, 0, tzinfo=tz).timestamp()
    t_1330 = datetime(2026, 8, 10, 13, 30, tzinfo=tz).timestamp()
    t_1500 = datetime(2026, 8, 10, 15, 0, tzinfo=tz).timestamp()
    t_1615 = datetime(2026, 8, 10, 16, 15, tzinfo=tz).timestamp()

    fc = [
        HourlyForecastPoint(ts=int(t_1200), temp_c=Decimal("31.5")),
        HourlyForecastPoint(ts=int(t_1300), temp_c=Decimal("32.5")),
        HourlyForecastPoint(ts=int(t_1500), temp_c=Decimal("34.0")),
    ]
    readings = [
        build_observation_reading(
            obs_ts=int(t_1200),
            reported_temp_c=Decimal("32.8"),
            settlement_unit="C",
            raw_metar="ZBAA 100400Z 21006KT 33/14",
            fallback_dewpoint_c=Decimal("14.0"),
        ),
        build_observation_reading(
            obs_ts=int(t_1300),
            reported_temp_c=Decimal("34.4"),
            settlement_unit="C",
            raw_metar="ZBAA 100500Z 30014KT 34/10",
            fallback_dewpoint_c=Decimal("10.5"),
        ),
        build_observation_reading(
            obs_ts=int(t_1615),
            reported_temp_c=Decimal("33.5"),
            settlement_unit="C",
            raw_metar="ZBAA 100815Z 18004KT 34/13",
            fallback_dewpoint_c=Decimal("13.0"),
        ),
    ]
    strat = StrategyConfig(
        id="strat_rev_test",
        name="RevTest",
        strategy_type="high_temp_reversal",
        observe_only=False,
        sustain_seconds=0,
        order_amount_usdc=Decimal("5"),
        reversal_take_profit_multiple=Decimal("2.5"),
        reversal_time_stop_hours=Decimal("1.0"),
    )

    # Scenario A: Take-profit at 2.5x (0.12 -> 0.36)
    harness_tp = ReplayHarness(
        db_path=tmp_path / "tp.db",
        initial_balance=Decimal("100"),
        settings=RuntimeSettings(guardian_enabled=True),
    )
    report_tp = await harness_tp.run(
        event=ev,
        all_readings=readings[:2],
        forecast=fc,
        strategies=[strat],
        frames=[
            ReplayFrame(
                ts=t_1300,
                book_snapshots={
                    "y34": ([(Decimal("0.88"), Decimal("100"))], [(Decimal("0.90"), Decimal("100"))]),
                    "n34": ([(Decimal("0.10"), Decimal("100"))], [(Decimal("0.12"), Decimal("100"))]),
                    "y35": ([(Decimal("0.09"), Decimal("100"))], [(Decimal("0.11"), Decimal("100"))]),
                },
            ),
            ReplayFrame(
                ts=t_1330,
                book_snapshots={
                    "y34": ([(Decimal("0.62"), Decimal("100"))], [(Decimal("0.64"), Decimal("100"))]),
                    "n34": ([(Decimal("0.36"), Decimal("100"))], [(Decimal("0.38"), Decimal("100"))]),
                },
            ),
        ],
    )
    assert len(report_tp.outcomes) == 2
    assert report_tp.positions[0]["status"] == "CLOSED"
    assert Decimal(report_tp.account_summary["realized_pnl_usdc"]) > Decimal("0")

    # Scenario B: Post-peak time-stop salvage (16:15 > 15:00 + 1h, cooled from 34.4 to 33.5 -> sell @ 0.06)
    harness_ts = ReplayHarness(
        db_path=tmp_path / "ts.db",
        initial_balance=Decimal("100"),
        settings=RuntimeSettings(guardian_enabled=True),
    )
    report_ts = await harness_ts.run(
        event=ev,
        all_readings=readings,
        forecast=fc,
        strategies=[strat],
        frames=[
            ReplayFrame(
                ts=t_1300,
                book_snapshots={
                    "y34": ([(Decimal("0.88"), Decimal("100"))], [(Decimal("0.90"), Decimal("100"))]),
                    "n34": ([(Decimal("0.10"), Decimal("100"))], [(Decimal("0.12"), Decimal("100"))]),
                    "y35": ([(Decimal("0.09"), Decimal("100"))], [(Decimal("0.11"), Decimal("100"))]),
                },
            ),
            ReplayFrame(
                ts=t_1615,
                book_snapshots={
                    "y34": ([(Decimal("0.93"), Decimal("100"))], [(Decimal("0.95"), Decimal("100"))]),
                    "n34": ([(Decimal("0.06"), Decimal("100"))], [(Decimal("0.08"), Decimal("100"))]),
                },
            ),
        ],
    )
    assert len(report_ts.outcomes) == 2
    assert report_ts.positions[0]["status"] == "CLOSED"
    assert any(o["side"] == "SELL" for o in report_ts.orders)


def _make_open_position(
    *,
    event: WeatherEventSpec,
    market: MarketOutcomeSpec,
    outcome: str,
    strategy_id: str,
    avg_entry_price: Decimal,
    shares: Decimal = Decimal("40"),
    opened_ts: float = 0.0,
) -> OpenPositionView:
    token_id = market.no_token_id if outcome == "NO" else market.yes_token_id
    counter_id = market.yes_token_id if outcome == "NO" else market.no_token_id
    return OpenPositionView(
        position_id=f"pos_{market.market_id}_{outcome.lower()}",
        city=event.city_hint,
        station_local_date=event.target_date.isoformat(),
        event_id=event.event_id,
        condition_id=market.condition_id,
        market_id=market.market_id,
        market_question=market.question,
        bucket_label=market.bound.label,
        token_id=token_id,
        counter_token_id=counter_id,
        outcome=outcome,  # type: ignore[arg-type]
        shares=shares,
        avg_entry_price=avg_entry_price,
        cost_basis_usdc=(shares * avg_entry_price).quantize(Decimal("0.01")),
        neg_risk=event.neg_risk,
        tick_size=market.tick_size,
        min_order_size=market.min_order_size,
        strategy_id=strategy_id,
        opened_ts=opened_ts,
    )


def test_reversal_exits_locked_win_depth_tick_and_slippage() -> None:
    st, ev = _make_city_highest_event(
        city="Beijing",
        unit="C",
        buckets=[
            MarketBucketInput("m33", "33°C or below", "33°C or below", "y33", "n33"),
            MarketBucketInput("m34", "34°C", "34°C", "y34", "n34"),
            MarketBucketInput("m35", "35°C or higher", "35°C or higher", "y35", "n35"),
        ],
    )
    tz = ZoneInfo(st.tz_name)
    t_1300 = datetime(2026, 8, 10, 13, 0, tzinfo=tz).timestamp()
    t_1500 = datetime(2026, 8, 10, 15, 0, tzinfo=tz).timestamp()
    t_1630 = datetime(2026, 8, 10, 16, 30, tzinfo=tz).timestamp()

    fc = [
        HourlyForecastPoint(ts=int(t_1300), temp_c=Decimal("32.5")),
        HourlyForecastPoint(ts=int(t_1500), temp_c=Decimal("34.0")),
    ]
    strat = StrategyConfig(
        id="strat_exit_test",
        name="RevExit",
        strategy_type="high_temp_reversal",
        reversal_take_profit_multiple=Decimal("2.5"),
        reversal_time_stop_hours=Decimal("1.0"),
        min_bid_depth_usdc=Decimal("10"),
    )
    pos_no_34 = _make_open_position(
        event=ev,
        market=ev.markets[1],
        outcome="NO",
        strategy_id=strat.id,
        avg_entry_price=Decimal("0.12"),
        opened_ts=t_1300,
    )
    pos_yes_35 = _make_open_position(
        event=ev,
        market=ev.markets[2],
        outcome="YES",
        strategy_id=strat.id,
        avg_entry_price=Decimal("0.12"),
        opened_ts=t_1300,
    )

    # 1a. Locked win (35.0°C observed -> m34 ELIMINATED -> NO on m34 locked win; m35 LOCKED_WIN -> YES locked win)
    locked_truth = build_station_daily_truth(
        st,
        [build_observation_reading(obs_ts=int(t_1300), reported_temp_c=Decimal("35.0"), settlement_unit="C")],
        target_date=date(2026, 8, 10),
        now_ts=t_1300,
    )
    summary_1300 = build_city_weather_summary(
        station=st, forecast=fc, target_date=date(2026, 8, 10), now_ts=t_1300
    )
    hub = OrderBookHub()
    hub.get_or_create("n34").apply_snapshot(
        [(Decimal("0.85"), Decimal("100"))], [(Decimal("0.87"), Decimal("100"))], ts=t_1300
    )
    hub.get_or_create("y35").apply_snapshot(
        [(Decimal("0.85"), Decimal("100"))], [(Decimal("0.87"), Decimal("100"))], ts=t_1300
    )
    exits_locked = evaluate_reversal_exits(
        positions=[pos_no_34, pos_yes_35],
        strategies_by_id={strat.id: strat},
        events_by_id={ev.event_id: ev},
        truths_by_event={ev.event_id: locked_truth},
        summaries_by_event={ev.event_id: summary_1300},
        book_hub=hub,
        settings=RuntimeSettings(),
        now_ts=t_1300,
    )
    assert exits_locked == []

    # 1b. Thin bid depth blocks REV_TP (best_bid=0.35 >= tp_target=0.30, but depth=$3.50 < $10)
    live_truth = build_station_daily_truth(
        st,
        [
            build_observation_reading(
                obs_ts=int(t_1300),
                reported_temp_c=Decimal("34.4"),
                settlement_unit="C",
                raw_metar="ZBAA 100500Z 30014KT 34/10 RMK T03440100",
            )
        ],
        target_date=date(2026, 8, 10),
        now_ts=t_1300,
    )
    hub_thin = OrderBookHub()
    hub_thin.get_or_create("n34").apply_snapshot(
        [(Decimal("0.35"), Decimal("10"))], [(Decimal("0.37"), Decimal("10"))], ts=t_1300
    )
    exits_thin = evaluate_reversal_exits(
        positions=[pos_no_34],
        strategies_by_id={strat.id: strat},
        events_by_id={ev.event_id: ev},
        truths_by_event={ev.event_id: live_truth},
        summaries_by_event={ev.event_id: summary_1300},
        book_hub=hub_thin,
        settings=RuntimeSettings(),
        now_ts=t_1300,
    )
    assert exits_thin == []

    # 1c. REV_TP slippage floor never dips below tp_target=0.30 when best_bid=0.30
    hub_at_tp = OrderBookHub()
    hub_at_tp.get_or_create("n34").apply_snapshot(
        [(Decimal("0.30"), Decimal("100"))], [(Decimal("0.32"), Decimal("100"))], ts=t_1300
    )
    exits_at_tp = evaluate_reversal_exits(
        positions=[pos_no_34],
        strategies_by_id={strat.id: strat},
        events_by_id={ev.event_id: ev},
        truths_by_event={ev.event_id: live_truth},
        summaries_by_event={ev.event_id: summary_1300},
        book_hub=hub_at_tp,
        settings=RuntimeSettings(),
        now_ts=t_1300,
    )
    assert len(exits_at_tp) == 1
    assert exits_at_tp[0].limit_price == Decimal("0.30")
    assert exits_at_tp[0].tick_size == Decimal("0.01")

    # 1d. REV_TP uses live book_hub tick_size (0.001) and 0.97 slippage cap when best_bid > tp_target
    hub_live_tick = OrderBookHub()
    hub_live_tick.set_tick_size("n34", Decimal("0.001"))
    hub_live_tick.get_or_create("n34").apply_snapshot(
        [(Decimal("0.40"), Decimal("100"))], [(Decimal("0.42"), Decimal("100"))], ts=t_1300
    )
    exits_live_tick = evaluate_reversal_exits(
        positions=[pos_no_34],
        strategies_by_id={strat.id: strat},
        events_by_id={ev.event_id: ev},
        truths_by_event={ev.event_id: live_truth},
        summaries_by_event={ev.event_id: summary_1300},
        book_hub=hub_live_tick,
        settings=RuntimeSettings(),
        now_ts=t_1300,
    )
    assert len(exits_live_tick) == 1
    assert exits_live_tick[0].limit_price == Decimal("0.388")
    assert exits_live_tick[0].tick_size == Decimal("0.001")

    # 1e. REV_TIME still uses 0.92 slippage factor and live book_hub tick_size
    cooled_truth = build_station_daily_truth(
        st,
        [
            build_observation_reading(
                obs_ts=int(t_1300),
                reported_temp_c=Decimal("34.4"),
                settlement_unit="C",
                raw_metar="ZBAA 100500Z 30014KT 34/10 RMK T03440100",
            ),
            build_observation_reading(
                obs_ts=int(t_1630),
                reported_temp_c=Decimal("33.5"),
                settlement_unit="C",
                raw_metar="ZBAA 100830Z 18004KT 34/13 RMK T03350130",
            ),
        ],
        target_date=date(2026, 8, 10),
        now_ts=t_1630,
    )
    summary_1630 = build_city_weather_summary(
        station=st, forecast=fc, target_date=date(2026, 8, 10), now_ts=t_1630
    )
    hub_time = OrderBookHub()
    hub_time.set_tick_size("n34", Decimal("0.001"))
    hub_time.get_or_create("n34").apply_snapshot(
        [(Decimal("0.10"), Decimal("100"))], [(Decimal("0.12"), Decimal("100"))], ts=t_1630
    )
    exits_time = evaluate_reversal_exits(
        positions=[pos_no_34],
        strategies_by_id={strat.id: strat},
        events_by_id={ev.event_id: ev},
        truths_by_event={ev.event_id: cooled_truth},
        summaries_by_event={ev.event_id: summary_1630},
        book_hub=hub_time,
        settings=RuntimeSettings(),
        now_ts=t_1630,
    )
    assert len(exits_time) == 1
    assert "REV_TIME" in exits_time[0].idempotency_key
    assert exits_time[0].limit_price == Decimal("0.092")
    assert exits_time[0].tick_size == Decimal("0.001")


def test_observed_extremes_continuous_s5_and_cooling_drawdown() -> None:
    st, ev = _make_city_highest_event(
        city="Beijing",
        unit="C",
        buckets=[
            MarketBucketInput("m33", "33°C or below", "33°C or below", "y33", "n33"),
            MarketBucketInput("m34", "34°C", "34°C", "y34", "n34"),
            MarketBucketInput("m35", "35°C or higher", "35°C or higher", "y35", "n35"),
        ],
    )
    tz = ZoneInfo(st.tz_name)
    t_1300 = datetime(2026, 8, 10, 13, 0, tzinfo=tz).timestamp()
    t_1500 = datetime(2026, 8, 10, 15, 0, tzinfo=tz).timestamp()
    t_1615 = datetime(2026, 8, 10, 16, 15, tzinfo=tz).timestamp()
    fc = [
        HourlyForecastPoint(ts=int(t_1300), temp_c=Decimal("33.0")),
        HourlyForecastPoint(ts=int(t_1500), temp_c=Decimal("34.0")),
    ]
    summary_1300 = build_city_weather_summary(
        station=st, forecast=fc, target_date=date(2026, 8, 10), now_ts=t_1300
    )
    hub = OrderBookHub()

    # 2a. Continuous 33.6°C (settlement lb=34) must NOT inflate to 34.0°C, nor trigger S5
    r_336 = build_observation_reading(
        obs_ts=int(t_1300),
        reported_temp_c=Decimal("34"),
        settlement_unit="C",
        raw_metar="ZBAA 100500Z 18005KT 34/15 RMK T03360150",
    )
    truth_336 = build_station_daily_truth(st, [r_336], target_date=date(2026, 8, 10), now_ts=t_1300)
    assert truth_336.max_lower_bound == 34
    obs_max_u, obs_max_c, latest_c = _compute_observed_extremes(st, truth_336)
    assert obs_max_u == Decimal("33.6")
    assert obs_max_c == Decimal("33.6")
    assert latest_c == Decimal("33.6")

    bd_336 = compute_reversal_score(
        station=st,
        truth=truth_336,
        summary=summary_1300,
        consensus_market=ev.markets[1],
        next_market=ev.markets[2],
        book_hub=hub,
        peak_hour_cfg=15,
        city_ov=None,
        now_ts=t_1300,
    )
    assert bd_336.s5_boundary == 0

    # 2b. Small real drop 33.6°C -> 33.5°C (0.1°C) must NOT trigger REV_TIME cooling before stop_hour+1h
    r_335 = build_observation_reading(
        obs_ts=int(t_1615),
        reported_temp_c=Decimal("34"),
        settlement_unit="C",
        raw_metar="ZBAA 100815Z 18005KT 34/15 RMK T03350150",
    )
    truth_drop = build_station_daily_truth(
        st, [r_336, r_335], target_date=date(2026, 8, 10), now_ts=t_1615
    )
    summary_1615 = build_city_weather_summary(
        station=st, forecast=fc, target_date=date(2026, 8, 10), now_ts=t_1615
    )
    strat = StrategyConfig(
        id="strat_cool_test",
        name="RevCool",
        strategy_type="high_temp_reversal",
        reversal_time_stop_hours=Decimal("1.0"),
    )
    pos_no_34 = _make_open_position(
        event=ev,
        market=ev.markets[1],
        outcome="NO",
        strategy_id=strat.id,
        avg_entry_price=Decimal("0.12"),
        opened_ts=t_1300,
    )
    hub.get_or_create("n34").apply_snapshot(
        [(Decimal("0.10"), Decimal("100"))], [(Decimal("0.12"), Decimal("100"))], ts=t_1615
    )
    exits_no_false_cool = evaluate_reversal_exits(
        positions=[pos_no_34],
        strategies_by_id={strat.id: strat},
        events_by_id={ev.event_id: ev},
        truths_by_event={ev.event_id: truth_drop},
        summaries_by_event={ev.event_id: summary_1615},
        book_hub=hub,
        settings=RuntimeSettings(),
        now_ts=t_1615,
    )
    assert exits_no_false_cool == []

    # 2c. METAR 6-hour max remark (10350 -> 35.0°C) must NOT raise settlement truth or obs_max_u,
    # whereas an official daily_max_settlement (e.g. HKO) raises obs_max_u to 35 - 0.5 = 34.5°C.
    r_rmk6h = build_observation_reading(
        obs_ts=int(t_1300),
        reported_temp_c=Decimal("34"),
        settlement_unit="C",
        raw_metar="ZBAA 100500Z 18005KT 34/15 RMK T03380150 10350",
    )
    truth_rmk6h = build_station_daily_truth(
        st, [r_rmk6h], target_date=date(2026, 8, 10), now_ts=t_1300
    )
    assert truth_rmk6h.max_lower_bound == 34
    obs_max_6h, _, _ = _compute_observed_extremes(st, truth_rmk6h)
    assert obs_max_6h == Decimal("33.8")

    r_daily_max = build_observation_reading(
        obs_ts=int(t_1300),
        reported_temp_c=Decimal("33.8"),
        settlement_unit="C",
        raw_metar="HKO 202608101300 HKT HK Observatory 33.8C (Max 35.0C / Min 28.0C)",
        daily_max_settlement=35,
    )
    truth_daily_max = build_station_daily_truth(
        st, [r_daily_max], target_date=date(2026, 8, 10), now_ts=t_1300
    )
    assert truth_daily_max.max_lower_bound == 35
    obs_max_daily, _, _ = _compute_observed_extremes(st, truth_daily_max)
    assert obs_max_daily == Decimal("34.5")

    # 2d. S5 proximity: plain whole-degree 34°C (gap=0.50) gets 0; 34.1°C (gap=0.40) gets 10; 34.3°C (gap=0.20) gets 15
    r_whole_34 = build_observation_reading(
        obs_ts=int(t_1300),
        reported_temp_c=Decimal("34"),
        settlement_unit="C",
        raw_metar="ZBAA 100500Z 18005KT 34/15",
    )
    truth_whole_34 = build_station_daily_truth(
        st, [r_whole_34], target_date=date(2026, 8, 10), now_ts=t_1300
    )
    bd_whole = compute_reversal_score(
        station=st,
        truth=truth_whole_34,
        summary=summary_1300,
        consensus_market=ev.markets[1],
        next_market=ev.markets[2],
        book_hub=hub,
        peak_hour_cfg=15,
        city_ov=None,
        now_ts=t_1300,
    )
    assert bd_whole.s5_boundary == 0

    r_341 = build_observation_reading(
        obs_ts=int(t_1300),
        reported_temp_c=Decimal("34"),
        settlement_unit="C",
        raw_metar="ZBAA 100500Z 18005KT 34/15 RMK T03410150",
    )
    truth_341 = build_station_daily_truth(st, [r_341], target_date=date(2026, 8, 10), now_ts=t_1300)
    bd_341 = compute_reversal_score(
        station=st,
        truth=truth_341,
        summary=summary_1300,
        consensus_market=ev.markets[1],
        next_market=ev.markets[2],
        book_hub=hub,
        peak_hour_cfg=15,
        city_ov=None,
        now_ts=t_1300,
    )
    assert bd_341.s5_boundary == 10

    r_343 = build_observation_reading(
        obs_ts=int(t_1300),
        reported_temp_c=Decimal("34"),
        settlement_unit="C",
        raw_metar="ZBAA 100500Z 18005KT 34/15 RMK T03430150",
    )
    truth_343 = build_station_daily_truth(st, [r_343], target_date=date(2026, 8, 10), now_ts=t_1300)
    bd_343 = compute_reversal_score(
        station=st,
        truth=truth_343,
        summary=summary_1300,
        consensus_market=ev.markets[1],
        next_market=ev.markets[2],
        book_hub=hub,
        peak_hour_cfg=15,
        city_ov=None,
        now_ts=t_1300,
    )
    assert bd_343.s5_boundary == 15


def test_reversal_submit_price_quantized_to_tick() -> None:
    st, ev = _make_city_highest_event(
        city="Beijing",
        unit="C",
        buckets=[
            MarketBucketInput("m33", "33°C or below", "33°C or below", "y33", "n33"),
            MarketBucketInput("m34", "34°C", "34°C", "y34", "n34"),
            MarketBucketInput("m35", "35°C or higher", "35°C or higher", "y35", "n35"),
        ],
        tick_size=Decimal("0.01"),
    )
    tz = ZoneInfo(st.tz_name)
    t_1200 = datetime(2026, 8, 10, 12, 0, tzinfo=tz).timestamp()
    t_1300 = datetime(2026, 8, 10, 13, 0, tzinfo=tz).timestamp()
    t_1500 = datetime(2026, 8, 10, 15, 0, tzinfo=tz).timestamp()
    fc = [
        HourlyForecastPoint(ts=int(t_1200), temp_c=Decimal("31.5")),
        HourlyForecastPoint(ts=int(t_1300), temp_c=Decimal("32.5")),
        HourlyForecastPoint(ts=int(t_1500), temp_c=Decimal("34.0")),
    ]
    readings = [
        build_observation_reading(
            obs_ts=int(t_1200),
            reported_temp_c=Decimal("32.8"),
            settlement_unit="C",
            raw_metar="ZBAA 100400Z 21006KT 33/14",
            fallback_dewpoint_c=Decimal("14.0"),
        ),
        build_observation_reading(
            obs_ts=int(t_1300),
            reported_temp_c=Decimal("34.4"),
            settlement_unit="C",
            raw_metar="ZBAA 100500Z 30014KT 34/10",
            fallback_dewpoint_c=Decimal("10.5"),
        ),
    ]
    truth = build_station_daily_truth(st, readings, target_date=date(2026, 8, 10), now_ts=t_1300)
    summary = build_city_weather_summary(
        station=st, forecast=fc, target_date=date(2026, 8, 10), now_ts=t_1300
    )
    hub = OrderBookHub()
    hub.register_pair("y34", "n34")
    hub.get_or_create("y34").apply_snapshot(
        [(Decimal("0.78"), Decimal("100"))], [(Decimal("0.80"), Decimal("100"))], ts=t_1300
    )
    hub.get_or_create("n34").apply_snapshot(
        [(Decimal("0.20"), Decimal("100"))], [(Decimal("0.22"), Decimal("100"))], ts=t_1300
    )

    strat = StrategyConfig(
        name="RevQuant",
        strategy_type="high_temp_reversal",
        reversal_target_mode="buy_consensus_no",
        reversal_consensus_min_bid=Decimal("0.78"),
        reversal_max_entry_price=Decimal("0.225"),
        max_spread=Decimal("0.05"),
        observe_only=False,
        sustain_seconds=0,
        order_amount_usdc=Decimal("5"),
    )
    res_01 = evaluate_high_temp_reversal(
        strategy=strat,
        event=ev,
        truth=truth,
        forecast=fc,
        book_hub=hub,
        timer=DebounceSustainTimer(),
        now_ts=t_1300,
        settings=RuntimeSettings(max_slippage=Decimal("0.01")),
        weather_summary=summary,
    )
    assert len(res_01) == 1
    assert res_01[0].intent is not None
    assert res_01[0].intent.limit_price == Decimal("0.22")
    assert res_01[0].intent.tick_size == Decimal("0.01")

    # On a 0.001 live tick-size market, 0.225 is preserved cleanly
    hub.set_tick_size("n34", Decimal("0.001"))
    res_001 = evaluate_high_temp_reversal(
        strategy=strat,
        event=ev,
        truth=truth,
        forecast=fc,
        book_hub=hub,
        timer=DebounceSustainTimer(),
        now_ts=t_1300,
        settings=RuntimeSettings(max_slippage=Decimal("0.01")),
        weather_summary=summary,
    )
    assert len(res_001) == 1
    assert res_001[0].intent is not None
    assert res_001[0].intent.limit_price == Decimal("0.225")
    assert res_001[0].intent.tick_size == Decimal("0.001")


def test_reversal_winter_zero_degree_fc_ceil_not_falsy() -> None:
    st, ev = _make_city_highest_event(
        city="Beijing",
        unit="C",
        target_date=date(2026, 1, 15),
        buckets=[
            MarketBucketInput("m0", "0°C or below", "0°C or below", "y0", "n0"),
            MarketBucketInput("m1", "1°C", "1°C", "y1", "n1"),
            MarketBucketInput("m2", "2°C or higher", "2°C or higher", "y2", "n2"),
        ],
    )
    tz = ZoneInfo(st.tz_name)
    t_0900 = datetime(2026, 1, 15, 9, 0, tzinfo=tz).timestamp()
    t_1300 = datetime(2026, 1, 15, 13, 0, tzinfo=tz).timestamp()
    t_1500 = datetime(2026, 1, 15, 15, 0, tzinfo=tz).timestamp()

    # Morning was 3.0°C (today_max_c=3.0), but afternoon future_max_c is exactly 0.0°C!
    fc = [
        HourlyForecastPoint(ts=int(t_0900), temp_c=Decimal("3.0")),
        HourlyForecastPoint(ts=int(t_1300), temp_c=Decimal("0.6")),
        HourlyForecastPoint(ts=int(t_1500), temp_c=Decimal("0.0")),
    ]
    readings = [
        build_observation_reading(
            obs_ts=int(t_1300),
            reported_temp_c=Decimal("1"),
            settlement_unit="C",
            raw_metar="ZBAA 150500Z 18005KT 01/M05 RMK T00061050",
        )
    ]
    truth = build_station_daily_truth(st, readings, target_date=date(2026, 1, 15), now_ts=t_1300)
    summary = build_city_weather_summary(
        station=st, forecast=fc, target_date=date(2026, 1, 15), now_ts=t_1300
    )
    # Force explicit future_max_c == 0.0, today_max_c == 3.0, and peak hour 15 so P2 passes and P3 is isolated
    summary = replace(
        summary,
        future_max_c=Decimal("0.0"),
        today_max_c=Decimal("3.0"),
        max_temp_hour=15,
    )

    hub = OrderBookHub()
    hub.register_pair("y1", "n1")
    hub.get_or_create("y1").apply_snapshot(
        [(Decimal("0.88"), Decimal("100"))], [(Decimal("0.90"), Decimal("100"))], ts=t_1300
    )
    hub.get_or_create("n1").apply_snapshot(
        [(Decimal("0.10"), Decimal("100"))], [(Decimal("0.12"), Decimal("100"))], ts=t_1300
    )

    strat = StrategyConfig(
        name="RevWinter",
        strategy_type="high_temp_reversal",
        reversal_min_score=10,
        observe_only=False,
        sustain_seconds=0,
        order_amount_usdc=Decimal("5"),
    )
    res = evaluate_high_temp_reversal(
        strategy=strat,
        event=ev,
        truth=truth,
        forecast=fc,
        book_hub=hub,
        timer=DebounceSustainTimer(),
        now_ts=t_1300,
        weather_summary=summary,
    )
    assert len(res) == 1
    assert res[0].intent is None
    assert res[0].conditions["temp_ok"] is False
    # gap_c = 1.5 - 0.6 = 0.9°C; future_max_c = 0.0°C (NOT falsy!) -> upside_c = 0.0 < 0.9°C
    assert any("突破空间不足" in r for r in res[0].peak_reasons)


def test_reversal_s4_ignores_overnight_and_future_rain() -> None:
    st, ev = _make_city_highest_event(
        city="Beijing",
        unit="C",
        buckets=[
            MarketBucketInput("m29", "29°C or below", "29°C or below", "y29", "n29"),
            MarketBucketInput("m30", "30°C", "30°C", "y30", "n30"),
            MarketBucketInput("m31", "31°C or higher", "31°C or higher", "y31", "n31"),
        ],
    )
    tz = ZoneInfo(st.tz_name)
    t_0300 = datetime(2026, 8, 10, 3, 0, tzinfo=tz).timestamp()
    t_0900 = datetime(2026, 8, 10, 9, 0, tzinfo=tz).timestamp()
    t_1200 = datetime(2026, 8, 10, 12, 0, tzinfo=tz).timestamp()
    t_1300 = datetime(2026, 8, 10, 13, 0, tzinfo=tz).timestamp()
    t_1400 = datetime(2026, 8, 10, 14, 0, tzinfo=tz).timestamp()
    t_1500 = datetime(2026, 8, 10, 15, 0, tzinfo=tz).timestamp()

    readings = [
        build_observation_reading(
            obs_ts=int(t_1200),
            reported_temp_c=Decimal("29.8"),
            settlement_unit="C",
            raw_metar="ZBAA 100400Z 18005KT 30/18 RMK T02980180",
        )
    ]
    truth = build_station_daily_truth(st, readings, target_date=date(2026, 8, 10), now_ts=t_1200)
    hub = OrderBookHub()

    # 5a. Overnight rain at 03:00 must NOT trigger S4 or delay peak
    fc_overnight = [
        HourlyForecastPoint(
            ts=int(t_0300), temp_c=Decimal("22.0"), precip_prob=Decimal("80"), precip_mm=Decimal("3.0"), weather_code=61
        ),
        HourlyForecastPoint(ts=int(t_1200), temp_c=Decimal("28.5"), shortwave_radiation=Decimal("550")),
        HourlyForecastPoint(ts=int(t_1300), temp_c=Decimal("29.5"), shortwave_radiation=Decimal("700")),
        HourlyForecastPoint(ts=int(t_1500), temp_c=Decimal("30.2"), shortwave_radiation=Decimal("650")),
    ]
    sum_overnight = build_city_weather_summary(
        station=st, forecast=fc_overnight, target_date=date(2026, 8, 10), now_ts=t_1200
    )
    assert 3 in sum_overnight.rain_hours
    bd_overnight = compute_reversal_score(
        station=st,
        truth=truth,
        summary=sum_overnight,
        consensus_market=ev.markets[1],
        next_market=ev.markets[2],
        book_hub=hub,
        peak_hour_cfg=15,
        city_ov=None,
        now_ts=t_1200,
    )
    assert bd_overnight.s4_rain_rebound == 0
    assert bd_overnight.effective_peak_hour == pytest.approx(15.0)

    # 5b. Future afternoon rain at 14:00 (when local_hour=12) must NOT trigger S4 or delay peak
    fc_future_rain = [
        HourlyForecastPoint(ts=int(t_1200), temp_c=Decimal("28.5"), shortwave_radiation=Decimal("550")),
        HourlyForecastPoint(ts=int(t_1300), temp_c=Decimal("29.5"), shortwave_radiation=Decimal("700")),
        HourlyForecastPoint(
            ts=int(t_1400), temp_c=Decimal("29.0"), precip_prob=Decimal("80"), precip_mm=Decimal("2.0"), weather_code=61
        ),
        HourlyForecastPoint(ts=int(t_1500), temp_c=Decimal("30.2"), shortwave_radiation=Decimal("650")),
    ]
    sum_future = build_city_weather_summary(
        station=st, forecast=fc_future_rain, target_date=date(2026, 8, 10), now_ts=t_1200
    )
    assert 14 in sum_future.rain_hours
    bd_future = compute_reversal_score(
        station=st,
        truth=truth,
        summary=sum_future,
        consensus_market=ev.markets[1],
        next_market=ev.markets[2],
        book_hub=hub,
        peak_hour_cfg=15,
        city_ov=None,
        now_ts=t_1200,
    )
    assert bd_future.s4_rain_rebound == 0
    assert bd_future.effective_peak_hour == pytest.approx(15.0)

    # 5c. Morning pre-peak rain at 09:00 (6 <= 9 <= min(15, 12)) DOES trigger S4 and delays peak by +1.5h
    fc_morning_rain = [
        HourlyForecastPoint(
            ts=int(t_0900), temp_c=Decimal("25.0"), precip_prob=Decimal("80"), precip_mm=Decimal("2.5"), weather_code=61
        ),
        HourlyForecastPoint(ts=int(t_1200), temp_c=Decimal("28.5"), shortwave_radiation=Decimal("550")),
        HourlyForecastPoint(ts=int(t_1300), temp_c=Decimal("29.5"), shortwave_radiation=Decimal("700")),
        HourlyForecastPoint(ts=int(t_1500), temp_c=Decimal("30.2"), shortwave_radiation=Decimal("650")),
    ]
    sum_morning = build_city_weather_summary(
        station=st, forecast=fc_morning_rain, target_date=date(2026, 8, 10), now_ts=t_1200
    )
    assert 9 in sum_morning.rain_hours
    bd_morning = compute_reversal_score(
        station=st,
        truth=truth,
        summary=sum_morning,
        consensus_market=ev.markets[1],
        next_market=ev.markets[2],
        book_hub=hub,
        peak_hour_cfg=15,
        city_ov=None,
        now_ts=t_1200,
    )
    assert bd_morning.s4_rain_rebound == 15
    assert bd_morning.effective_peak_hour == pytest.approx(16.5)


def test_reversal_entry_min_bid_depth_enforcement() -> None:
    st, ev = _make_city_highest_event(
        city="Beijing",
        unit="C",
        buckets=[
            MarketBucketInput("m33", "33°C or below", "33°C or below", "y33", "n33"),
            MarketBucketInput("m34", "34°C", "34°C", "y34", "n34"),
            MarketBucketInput("m35", "35°C or higher", "35°C or higher", "y35", "n35"),
        ],
    )
    tz = ZoneInfo(st.tz_name)
    t_1200 = datetime(2026, 8, 10, 12, 0, tzinfo=tz).timestamp()
    t_1300 = datetime(2026, 8, 10, 13, 0, tzinfo=tz).timestamp()
    t_1500 = datetime(2026, 8, 10, 15, 0, tzinfo=tz).timestamp()
    fc = [
        HourlyForecastPoint(ts=int(t_1200), temp_c=Decimal("31.5")),
        HourlyForecastPoint(ts=int(t_1300), temp_c=Decimal("32.5")),
        HourlyForecastPoint(ts=int(t_1500), temp_c=Decimal("34.0")),
    ]
    readings = [
        build_observation_reading(
            obs_ts=int(t_1200),
            reported_temp_c=Decimal("32.8"),
            settlement_unit="C",
            raw_metar="ZBAA 100400Z 21006KT 33/14",
            fallback_dewpoint_c=Decimal("14.0"),
        ),
        build_observation_reading(
            obs_ts=int(t_1300),
            reported_temp_c=Decimal("34.4"),
            settlement_unit="C",
            raw_metar="ZBAA 100500Z 30014KT 34/10",
            fallback_dewpoint_c=Decimal("10.5"),
        ),
    ]
    truth = build_station_daily_truth(st, readings, target_date=date(2026, 8, 10), now_ts=t_1300)
    summary = build_city_weather_summary(
        station=st, forecast=fc, target_date=date(2026, 8, 10), now_ts=t_1300
    )

    # 6a. buy_next_yes honors full min_bid_depth_usdc=$10 (not capped at $1)
    hub_yes = OrderBookHub()
    hub_yes.get_or_create("y34").apply_snapshot(
        [(Decimal("0.88"), Decimal("100"))], [(Decimal("0.90"), Decimal("100"))], ts=t_1300
    )
    hub_yes.get_or_create("y35").apply_snapshot(
        [(Decimal("0.09"), Decimal("20"))], [(Decimal("0.11"), Decimal("100"))], ts=t_1300
    )
    strat_yes = StrategyConfig(
        name="RevYesDepth",
        strategy_type="high_temp_reversal",
        reversal_target_mode="buy_next_yes",
        min_bid_depth_usdc=Decimal("10"),
        observe_only=False,
        sustain_seconds=0,
        order_amount_usdc=Decimal("5"),
    )
    res_yes_thin = evaluate_high_temp_reversal(
        strategy=strat_yes,
        event=ev,
        truth=truth,
        forecast=fc,
        book_hub=hub_yes,
        timer=DebounceSustainTimer(),
        now_ts=t_1300,
        weather_summary=summary,
    )
    assert res_yes_thin[0].intent is None
    assert res_yes_thin[0].conditions["liquidity"] is False
    assert any("缺少买盘退出支撑" in r for r in res_yes_thin[0].peak_reasons)

    hub_yes.get_or_create("y35").apply_snapshot(
        [(Decimal("0.09"), Decimal("120"))], [(Decimal("0.11"), Decimal("100"))], ts=t_1300
    )
    res_yes_deep = evaluate_high_temp_reversal(
        strategy=strat_yes,
        event=ev,
        truth=truth,
        forecast=fc,
        book_hub=hub_yes,
        timer=DebounceSustainTimer(),
        now_ts=t_1300,
        weather_summary=summary,
    )
    assert res_yes_deep[0].intent is not None
    assert res_yes_deep[0].conditions["liquidity"] is True

    # 6b. buy_consensus_no enforces min_bid_depth_usdc across direct NO bid & mirrored YES ask
    hub_no = OrderBookHub()
    hub_no.get_or_create("y34").apply_snapshot(
        [(Decimal("0.88"), Decimal("100"))], [(Decimal("0.90"), Decimal("20"))], ts=t_1300
    )
    hub_no.get_or_create("n34").apply_snapshot(
        [(Decimal("0.10"), Decimal("20"))], [(Decimal("0.12"), Decimal("100"))], ts=t_1300
    )
    strat_no = StrategyConfig(
        name="RevNoDepth",
        strategy_type="high_temp_reversal",
        reversal_target_mode="buy_consensus_no",
        min_bid_depth_usdc=Decimal("10"),
        observe_only=False,
        sustain_seconds=0,
        order_amount_usdc=Decimal("5"),
    )
    res_no_thin = evaluate_high_temp_reversal(
        strategy=strat_no,
        event=ev,
        truth=truth,
        forecast=fc,
        book_hub=hub_no,
        timer=DebounceSustainTimer(),
        now_ts=t_1300,
        weather_summary=summary,
    )
    assert res_no_thin[0].intent is None
    assert res_no_thin[0].conditions["liquidity"] is False
    assert any("缺少买盘退出支撑" in r for r in res_no_thin[0].peak_reasons)

    # Mirrored YES ask (150 * (1 - 0.90) = $15 >= $10) satisfies exit bid depth even when direct n34 bid is thin
    hub_no.get_or_create("y34").apply_snapshot(
        [(Decimal("0.88"), Decimal("100"))], [(Decimal("0.90"), Decimal("150"))], ts=t_1300
    )
    res_no_mirror = evaluate_high_temp_reversal(
        strategy=strat_no,
        event=ev,
        truth=truth,
        forecast=fc,
        book_hub=hub_no,
        timer=DebounceSustainTimer(),
        now_ts=t_1300,
        weather_summary=summary,
    )
    assert res_no_mirror[0].intent is not None
    assert res_no_mirror[0].conditions["liquidity"] is True


def test_orderbook_high_frequency_ticks_preserve_anchor_and_ignore_flash_pull() -> None:
    st, ev = _make_city_highest_event(
        city="Beijing",
        unit="C",
        buckets=[
            MarketBucketInput("m33", "33°C or below", "33°C or below", "y33", "n33"),
            MarketBucketInput("m34", "34°C", "34°C", "y34", "n34"),
            MarketBucketInput("m35", "35°C or higher", "35°C or higher", "y35", "n35"),
        ],
    )
    tz = ZoneInfo(st.tz_name)
    t0 = datetime(2026, 8, 10, 13, 0, tzinfo=tz).timestamp()

    # 1. Rapid 1s updates rising 0.04 -> 0.10 MUST NOT overwrite dq[0] anchor
    hub = OrderBookHub()
    hub.register_pair("y35", "n35")
    for sec in range(0, 31):
        bid = Decimal("0.04") + (Decimal("0.06") * Decimal(sec) / Decimal("30")).quantize(Decimal("0.001"))
        hub.get_or_create("y35").apply_snapshot(
            [(bid, Decimal("50"))], [(bid + Decimal("0.02"), Decimal("50"))], ts=t0 + sec
        )
    hist = hub.get_price_history("y35", since_ts=t0 - 10.0, until_ts=t0 + 60.0)
    assert len(hist) >= 6
    assert hist[0].best_bid == Decimal("0.04")
    assert hist[-1].best_bid == Decimal("0.10")

    # 2. Transient 1-sample liquidity pull (0.08 -> 0.08 -> 0.01 -> 0.08) must NOT trigger S8 momentum
    hub_flash = OrderBookHub()
    hub_flash.register_pair("y34", "n34")
    hub_flash.register_pair("y35", "n35")
    hub_flash.get_or_create("y34").apply_snapshot(
        [(Decimal("0.88"), Decimal("50"))], [(Decimal("0.90"), Decimal("50"))], ts=t0
    )
    for dt_s, px in [(0, "0.08"), (20, "0.08"), (40, "0.01"), (60, "0.08")]:
        hub_flash.get_or_create("y35").apply_snapshot(
            [(Decimal(px), Decimal("50"))], [(Decimal(px) + Decimal("0.02"), Decimal("50"))], ts=t0 + dt_s
        )
    fc = [HourlyForecastPoint(ts=int(t0 + 3600), temp_c=Decimal("34.0"))]
    r = build_observation_reading(obs_ts=int(t0 + 60), reported_temp_c=Decimal("34.0"), settlement_unit="C")
    truth = build_station_daily_truth(st, [r], target_date=date(2026, 8, 10), now_ts=t0 + 60)
    summary = build_city_weather_summary(station=st, forecast=fc, target_date=date(2026, 8, 10), now_ts=t0 + 60)
    bd = compute_reversal_score(
        station=st,
        truth=truth,
        summary=summary,
        consensus_market=ev.markets[1],
        next_market=ev.markets[2],
        book_hub=hub_flash,
        peak_hour_cfg=15,
        city_ov=None,
        now_ts=t0 + 60,
    )
    assert bd.s8_book_momentum == 0


def test_s3_and_s6_reject_calm_vrb_wind_forecast_fallback_and_routine_diurnal_rh() -> None:
    st_bj, ev_bj = _make_city_highest_event(
        city="Beijing",
        unit="C",
        buckets=[
            MarketBucketInput("m33", "33°C or below", "33°C or below", "y33", "n33"),
            MarketBucketInput("m34", "34°C", "34°C", "y34", "n34"),
            MarketBucketInput("m35", "35°C or higher", "35°C or higher", "y35", "n35"),
        ],
    )
    tz_bj = ZoneInfo(st_bj.tz_name)
    t_1200 = datetime(2026, 8, 10, 12, 0, tzinfo=tz_bj).timestamp()
    t_1300 = datetime(2026, 8, 10, 13, 0, tzinfo=tz_bj).timestamp()
    t_1400 = datetime(2026, 8, 10, 14, 0, tzinfo=tz_bj).timestamp()
    # Forecast has Foehn wind 300° @ 22 km/h and routine diurnal RH drop 60% -> 42% (> 35%)
    fc_bj = [
        HourlyForecastPoint(
            ts=int(t_1200),
            temp_c=Decimal("32.0"),
            wind_direction_deg=300,
            wind_speed_kmh=Decimal("22"),
            relative_humidity_pct=Decimal("60"),
        ),
        HourlyForecastPoint(
            ts=int(t_1300),
            temp_c=Decimal("33.0"),
            wind_direction_deg=300,
            wind_speed_kmh=Decimal("22"),
            relative_humidity_pct=Decimal("52"),
        ),
        HourlyForecastPoint(
            ts=int(t_1400),
            temp_c=Decimal("34.0"),
            wind_direction_deg=300,
            wind_speed_kmh=Decimal("22"),
            relative_humidity_pct=Decimal("42"),
        ),
    ]
    hub_bj = OrderBookHub()
    summary_bj = build_city_weather_summary(
        station=st_bj, forecast=fc_bj, target_date=date(2026, 8, 10), now_ts=t_1300
    )

    # 1. Calm 00000KT METAR must NOT fall back to forecast 300° Foehn wind
    r_calm = [
        build_observation_reading(
            obs_ts=int(t_1200), reported_temp_c=Decimal("32.5"), settlement_unit="C", raw_metar="ZBAA 100400Z 00000KT 33/20"
        ),
        build_observation_reading(
            obs_ts=int(t_1300), reported_temp_c=Decimal("33.5"), settlement_unit="C", raw_metar="ZBAA 100500Z 00000KT 34/20"
        ),
    ]
    truth_calm = build_station_daily_truth(st_bj, r_calm, target_date=date(2026, 8, 10), now_ts=t_1300)
    bd_calm = compute_reversal_score(
        station=st_bj,
        truth=truth_calm,
        summary=summary_bj,
        consensus_market=ev_bj.markets[1],
        next_market=ev_bj.markets[2],
        book_hub=hub_bj,
        peak_hour_cfg=15,
        city_ov=None,
        now_ts=t_1300,
    )
    assert bd_calm.s3_foehn_dry == 0

    # 2. Light 30003KT (5.6 km/h < 12 km/h) breeze in Foehn azimuth with flat dewpoint -> S3 = 0
    r_light = [
        build_observation_reading(
            obs_ts=int(t_1200), reported_temp_c=Decimal("32.5"), settlement_unit="C", raw_metar="ZBAA 100400Z 30003KT 33/20"
        ),
        build_observation_reading(
            obs_ts=int(t_1300), reported_temp_c=Decimal("33.5"), settlement_unit="C", raw_metar="ZBAA 100500Z 30003KT 34/20"
        ),
    ]
    truth_light = build_station_daily_truth(st_bj, r_light, target_date=date(2026, 8, 10), now_ts=t_1300)
    bd_light = compute_reversal_score(
        station=st_bj,
        truth=truth_light,
        summary=summary_bj,
        consensus_market=ev_bj.markets[1],
        next_market=ev_bj.markets[2],
        book_hub=hub_bj,
        peak_hour_cfg=15,
        city_ov=None,
        now_ts=t_1300,
    )
    assert bd_light.s3_foehn_dry == 0

    # 3. Coastal Shanghai with calm 00000KT METAR must NOT fall back to forecast offshore wind for S6
    st_sh, ev_sh = _make_city_highest_event(
        city="Shanghai",
        unit="C",
        buckets=[
            MarketBucketInput("m29", "29°C or below", "29°C or below", "y29", "n29"),
            MarketBucketInput("m30", "30°C", "30°C", "y30", "n30"),
            MarketBucketInput("m31", "31°C or higher", "31°C or higher", "y31", "n31"),
        ],
    )
    fc_sh = [
        HourlyForecastPoint(ts=int(t_1300), temp_c=Decimal("29.5"), wind_direction_deg=290),
        HourlyForecastPoint(ts=int(t_1400), temp_c=Decimal("30.0"), wind_direction_deg=110),
    ]
    r_sh = [
        build_observation_reading(
            obs_ts=int(t_1300), reported_temp_c=Decimal("29.8"), settlement_unit="C", raw_metar="ZSPD 100500Z 00000KT 30/22"
        ),
    ]
    truth_sh = build_station_daily_truth(st_sh, r_sh, target_date=date(2026, 8, 10), now_ts=t_1300)
    summary_sh = build_city_weather_summary(
        station=st_sh, forecast=fc_sh, target_date=date(2026, 8, 10), now_ts=t_1300
    )
    bd_sh = compute_reversal_score(
        station=st_sh,
        truth=truth_sh,
        summary=summary_sh,
        consensus_market=ev_sh.markets[1],
        next_market=ev_sh.markets[2],
        book_hub=OrderBookHub(),
        peak_hour_cfg=15,
        city_ov=None,
        now_ts=t_1300,
    )
    assert bd_sh.s6_seabreeze_delay == 0


def test_p3_does_not_double_count_realized_warm_bias_near_peak() -> None:
    st, ev = _make_city_highest_event(
        city="Beijing",
        unit="C",
        buckets=[
            MarketBucketInput("m35", "35°C or below", "35°C or below", "y35", "n35"),
            MarketBucketInput("m36", "36°C", "36°C", "y36", "n36"),
            MarketBucketInput("m37", "37°C or higher", "37°C or higher", "y37", "n37"),
        ],
    )
    tz = ZoneInfo(st.tz_name)
    t_1400 = datetime(2026, 8, 10, 14, 0, tzinfo=tz).timestamp()
    t_1455 = datetime(2026, 8, 10, 14, 55, tzinfo=tz).timestamp()
    t_1500 = datetime(2026, 8, 10, 15, 0, tzinfo=tz).timestamp()

    # NWP peaks at 32.5°C at 15:00; station is already 35.1°C (+2.6°C warm bias already realized!).
    # Bias-adjusted projected peak is 32.5 + 2.6 = 35.1°C -> remaining upside above 35.1°C is 0.0°C (< 1.4°C gap to 36.5°C).
    fc = [
        HourlyForecastPoint(ts=int(t_1400), temp_c=Decimal("32.5")),
        HourlyForecastPoint(ts=int(t_1500), temp_c=Decimal("32.5")),
    ]
    readings = [
        build_observation_reading(
            obs_ts=int(t_1400), reported_temp_c=Decimal("35.1"), settlement_unit="C", raw_metar="ZBAA 100600Z 18005KT 35/18"
        ),
        build_observation_reading(
            obs_ts=int(t_1455), reported_temp_c=Decimal("35.1"), settlement_unit="C", raw_metar="ZBAA 100655Z 18005KT 35/18"
        ),
    ]
    truth = build_station_daily_truth(st, readings, target_date=date(2026, 8, 10), now_ts=t_1455)
    summary = build_city_weather_summary(station=st, forecast=fc, target_date=date(2026, 8, 10), now_ts=t_1455)

    hub = OrderBookHub()
    hub.register_pair("y36", "n36")
    hub.get_or_create("y36").apply_snapshot(
        [(Decimal("0.88"), Decimal("100"))], [(Decimal("0.90"), Decimal("100"))], ts=t_1455
    )
    hub.get_or_create("n36").apply_snapshot(
        [(Decimal("0.10"), Decimal("100"))], [(Decimal("0.12"), Decimal("100"))], ts=t_1455
    )

    strat = StrategyConfig(
        name="RevNoDoubleBias",
        strategy_type="high_temp_reversal",
        reversal_min_score=20,
        observe_only=False,
        sustain_seconds=0,
        order_amount_usdc=Decimal("5"),
    )
    res = evaluate_high_temp_reversal(
        strategy=strat,
        event=ev,
        truth=truth,
        forecast=fc,
        book_hub=hub,
        timer=DebounceSustainTimer(),
        now_ts=t_1455,
        weather_summary=summary,
    )
    assert len(res) == 1
    assert res[0].intent is None
    assert any("突破空间不足" in r for r in res[0].peak_reasons)


def test_confirmed_eliminated_no_snipe_bypasses_score_and_time_window() -> None:
    st, ev = _make_city_highest_event(
        city="Beijing",
        unit="C",
        buckets=[
            MarketBucketInput("m33", "33°C or below", "33°C or below", "y33", "n33"),
            MarketBucketInput("m34", "34°C", "34°C", "y34", "n34"),
            MarketBucketInput("m35", "35°C or higher", "35°C or higher", "y35", "n35"),
        ],
    )
    tz = ZoneInfo(st.tz_name)
    t_1500 = datetime(2026, 8, 10, 15, 0, tzinfo=tz).timestamp()
    t_1700 = datetime(2026, 8, 10, 17, 0, tzinfo=tz).timestamp()
    fc = [
        HourlyForecastPoint(ts=int(t_1500), temp_c=Decimal("35.0")),
        HourlyForecastPoint(ts=int(t_1700), temp_c=Decimal("34.5")),
    ]
    # Fresh METAR at 17:00 (past 15:00 peak, zero warm bias -> score < 45) mathematically eliminates m34 (34°C)
    r_elim = build_observation_reading(
        obs_ts=int(t_1700), reported_temp_c=Decimal("35.0"), settlement_unit="C", raw_metar="ZBAA 100900Z 18004KT 35/19"
    )
    truth = build_station_daily_truth(st, [r_elim], target_date=date(2026, 8, 10), now_ts=t_1700)
    summary = build_city_weather_summary(station=st, forecast=fc, target_date=date(2026, 8, 10), now_ts=t_1700)

    hub = OrderBookHub()
    hub.register_pair("y34", "n34")
    hub.get_or_create("y34").apply_snapshot(
        [(Decimal("0.85"), Decimal("100"))], [(Decimal("0.87"), Decimal("100"))], ts=t_1700
    )
    hub.get_or_create("n34").apply_snapshot(
        [(Decimal("0.13"), Decimal("100"))], [(Decimal("0.15"), Decimal("100"))], ts=t_1700
    )

    strat = StrategyConfig(
        name="RevSnipeElim",
        strategy_type="high_temp_reversal",
        reversal_target_mode="buy_consensus_no",
        reversal_min_score=60,
        observe_only=False,
        sustain_seconds=0,
        order_amount_usdc=Decimal("5"),
    )
    res = evaluate_high_temp_reversal(
        strategy=strat,
        event=ev,
        truth=truth,
        forecast=fc,
        book_hub=hub,
        timer=DebounceSustainTimer(),
        now_ts=t_1700,
        weather_summary=summary,
    )
    assert len(res) == 1
    assert res[0].intent is not None
    assert res[0].intent.token_id == "n34"
    assert res[0].intent.outcome == "NO"


@pytest.mark.asyncio
async def test_replay_cross_strategy_reversal_dedup_prevents_double_open(tmp_path: Path) -> None:
    st, ev = _make_city_highest_event(
        city="Beijing",
        unit="C",
        buckets=[
            MarketBucketInput("m33", "33°C or below", "33°C or below", "y33", "n33"),
            MarketBucketInput("m34", "34°C", "34°C", "y34", "n34"),
            MarketBucketInput("m35", "35°C or higher", "35°C or higher", "y35", "n35"),
        ],
    )
    tz = ZoneInfo(st.tz_name)
    t_1200 = datetime(2026, 8, 10, 12, 0, tzinfo=tz).timestamp()
    t_1300 = datetime(2026, 8, 10, 13, 0, tzinfo=tz).timestamp()
    t_1500 = datetime(2026, 8, 10, 15, 0, tzinfo=tz).timestamp()
    fc = [
        HourlyForecastPoint(ts=int(t_1200), temp_c=Decimal("31.5")),
        HourlyForecastPoint(ts=int(t_1300), temp_c=Decimal("32.5")),
        HourlyForecastPoint(ts=int(t_1500), temp_c=Decimal("34.0")),
    ]
    readings = [
        build_observation_reading(
            obs_ts=int(t_1200), reported_temp_c=Decimal("32.8"), settlement_unit="C",
            raw_metar="ZBAA 100400Z 21006KT 33/14", fallback_dewpoint_c=Decimal("14.0"),
        ),
        build_observation_reading(
            obs_ts=int(t_1300), reported_temp_c=Decimal("34.4"), settlement_unit="C",
            raw_metar="ZBAA 100500Z 30014KT 34/10", fallback_dewpoint_c=Decimal("10.5"),
        ),
    ]
    strat_no = StrategyConfig(
        id="rev_no", name="RevNO", strategy_type="high_temp_reversal",
        reversal_target_mode="buy_consensus_no", observe_only=False, sustain_seconds=0,
        order_amount_usdc=Decimal("5"),
    )
    strat_yes = StrategyConfig(
        id="rev_yes", name="RevYES", strategy_type="high_temp_reversal",
        reversal_target_mode="buy_next_yes", observe_only=False, sustain_seconds=0,
        order_amount_usdc=Decimal("5"),
    )

    harness = ReplayHarness(
        db_path=tmp_path / "dedup.db",
        initial_balance=Decimal("100"),
        settings=RuntimeSettings(),
    )
    report = await harness.run(
        event=ev,
        all_readings=readings,
        forecast=fc,
        strategies=[strat_no, strat_yes],
        frames=[
            ReplayFrame(
                ts=t_1300,
                book_snapshots={
                    "y34": ([(Decimal("0.88"), Decimal("100"))], [(Decimal("0.90"), Decimal("100"))]),
                    "n34": ([(Decimal("0.10"), Decimal("100"))], [(Decimal("0.12"), Decimal("100"))]),
                    "y35": ([(Decimal("0.09"), Decimal("100"))], [(Decimal("0.11"), Decimal("100"))]),
                },
            )
        ],
    )
    assert len(report.outcomes) == 1
    assert len(report.positions) == 1
