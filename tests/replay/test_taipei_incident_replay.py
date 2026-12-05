"""Deterministic replay tests on the real 2026-10-20 Taipei 34°C incident dataset."""

import json
from datetime import datetime
from decimal import Decimal
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest

from weabot.adapters.noaa_metar import parse_awc_metar_items
from weabot.adapters.polymarket_gamma import parse_gamma_event
from weabot.config import RuntimeSettings
from weabot.domain.models import OpenPositionView, WeatherEventSpec
from weabot.domain.oracle import HourlyForecastPoint
from weabot.domain.stations import StationSpec, VerificationResult
from weabot.engine.replay import ReplayFrame, ReplayHarness
from weabot.strategies.models import StrategyConfig

FIXTURE_DIR = Path(__file__).resolve().parents[1] / "fixtures" / "taipei_2026_10_20"


def _load_taipei_fixtures():
    event_list = json.loads((FIXTURE_DIR / "polymarket_taipei_event_2026-10-20.json").read_text(encoding="utf-8"))
    metar_items = json.loads((FIXTURE_DIR / "metar_rcss_2026-10-20.json").read_text(encoding="utf-8"))
    fc_raw = json.loads((FIXTURE_DIR / "forecast_open_meteo_taipei_2026-10-20.json").read_text(encoding="utf-8"))

    event = parse_gamma_event(event_list[0])
    assert event is not None
    assert event.verification.station is not None

    readings = parse_awc_metar_items(metar_items, event.verification.station)
    tz = ZoneInfo(event.verification.station.tz_name)

    hourly = fc_raw["hourly"]
    forecast: list[HourlyForecastPoint] = []
    for t_str, temp in zip(hourly["time"], hourly["temperature_2m"], strict=False):
        dt = datetime.fromisoformat(t_str).replace(tzinfo=tz)
        forecast.append(HourlyForecastPoint(ts=int(dt.timestamp()), temp_c=Decimal(str(temp))))

    return event, readings, forecast


@pytest.mark.asyncio
async def test_taipei_wu_event_tradable_but_blocked_before_peak_floor(tmp_path: Path) -> None:
    """Taipei (Weather Underground RCSS) is tradable via airport METAR, yet 13:00 false peak is blocked by 15:30 floor."""
    event, readings, forecast = _load_taipei_fixtures()
    assert event.verification.tradability == "TRADABLE_WUNDERGROUND"
    assert event.is_tradable is True

    m34 = next(m for m in event.markets if m.bound.lo_int == 34 and m.bound.hi_int == 34)
    tz = ZoneInfo("Asia/Taipei")
    t_1300 = datetime(2026, 10, 20, 13, 0, tzinfo=tz).timestamp()
    t_1320 = datetime(2026, 10, 20, 13, 20, tzinfo=tz).timestamp()

    frames = [
        ReplayFrame(
            ts=t_1300,
            book_snapshots={
                m34.yes_token_id: ([(Decimal("0.97"), Decimal("50"))], [(Decimal("0.985"), Decimal("50"))]),
            },
        ),
        ReplayFrame(
            ts=t_1320,
            book_snapshots={
                m34.yes_token_id: ([(Decimal("0.98"), Decimal("50"))], [(Decimal("0.988"), Decimal("50"))]),
            },
        ),
    ]

    strat = StrategyConfig(
        name="TailTaker",
        strategy_type="tail_market_taker",
        sustain_seconds=900,
        min_price=Decimal("0.96"),
        max_price=Decimal("0.99"),
    )
    harness = ReplayHarness(
        db_path=tmp_path / "replay_wu_floor.db",
        settings=RuntimeSettings(metar_hard_gate_enabled=True, guardian_enabled=True),
    )
    report = await harness.run(
        event=event,
        all_readings=readings,
        forecast=forecast,
        strategies=[strat],
        frames=frames,
    )
    assert report.outcomes == []
    assert report.orders == []


@pytest.mark.asyncio
async def test_taipei_curve_blocks_1300_false_peak_and_triggers_guardian_stoploss(
    tmp_path: Path,
) -> None:
    """Even if traded as a NOAA station, 15:30 hard floor blocks 13:00 entry and Guardian stops out 34°C at 15:00."""
    wu_event, readings, forecast = _load_taipei_fixtures()
    base_station = wu_event.verification.station
    assert base_station is not None

    sim_station = StationSpec(
        city=base_station.city,
        name_cn=base_station.name_cn,
        station_name=base_station.station_name,
        icao=base_station.icao,
        source_type="NOAA_METAR",
        resolution_url="https://www.weather.gov/wrh/timeseries?site=rcss",
        tz_name=base_station.tz_name,
        lat=base_station.lat,
        lon=base_station.lon,
        elevation_m=base_station.elevation_m,
        unit="C",
        schedule_type="GLOBAL_ICAO",
        hard_min_peak_minute=930,  # 15:30 local time
    )
    sim_event = WeatherEventSpec(
        event_id=wu_event.event_id,
        slug=wu_event.slug,
        title=wu_event.title,
        category=wu_event.category,
        city_hint=wu_event.city_hint,
        target_date=wu_event.target_date,
        resolution_source=sim_station.resolution_url,
        description=wu_event.description,
        neg_risk=wu_event.neg_risk,
        verification=VerificationResult(
            tradability="TRADABLE_NOAA_METAR",
            station=sim_station,
            resolved_source_type="NOAA_METAR",
            extracted_icao="RCSS",
            reason="Simulated NOAA stress test",
        ),
        partition=wu_event.partition,
        markets=wu_event.markets,
    )

    m34 = next(m for m in sim_event.markets if m.bound.lo_int == 34 and m.bound.hi_int == 34)
    m35 = next(m for m in sim_event.markets if m.bound.lo_int == 35 and m.bound.hi_int == 35)
    tz = ZoneInfo("Asia/Taipei")

    # Part A: Replay 12:00 ~ 13:30 false-peak dip (34°C -> 32°C) -> MUST NOT enter before 15:30!
    strat = StrategyConfig(
        name="TailTaker",
        strategy_type="tail_market_taker",
        sustain_seconds=600,
        min_price=Decimal("0.96"),
        max_price=Decimal("0.99"),
    )
    entry_frames = [
        ReplayFrame(
            ts=datetime(2026, 10, 20, 12, 30, tzinfo=tz).timestamp(),
            book_snapshots={
                m34.yes_token_id: ([(Decimal("0.97"), Decimal("50"))], [(Decimal("0.985"), Decimal("50"))]),
            },
        ),
        ReplayFrame(
            ts=datetime(2026, 10, 20, 13, 15, tzinfo=tz).timestamp(),
            book_snapshots={
                m34.yes_token_id: ([(Decimal("0.98"), Decimal("50"))], [(Decimal("0.988"), Decimal("50"))]),
            },
        ),
        ReplayFrame(
            ts=datetime(2026, 10, 20, 13, 30, tzinfo=tz).timestamp(),
            book_snapshots={
                m34.yes_token_id: ([(Decimal("0.982"), Decimal("50"))], [(Decimal("0.989"), Decimal("50"))]),
            },
        ),
    ]
    h_entry = ReplayHarness(
        db_path=tmp_path / "replay_entry.db",
        settings=RuntimeSettings(metar_hard_gate_enabled=True, guardian_enabled=True),
    )
    rep_entry = await h_entry.run(
        event=sim_event,
        all_readings=readings,
        forecast=forecast,
        strategies=[strat],
        frames=entry_frames,
    )
    assert rep_entry.orders == []  # 13:00~13:30 false-peak entry completely prevented!

    # Part B: Pre-seed a 34°C YES position and replay 14:30 -> 15:05 spike to 35°C -> Guardian stops out!
    seeded = OpenPositionView(
        position_id="pos_34c",
        city="Taipei",
        station_local_date="2026-10-20",
        event_id=sim_event.event_id,
        condition_id=m34.condition_id,
        market_id=m34.market_id,
        market_question=m34.question,
        bucket_label=m34.bound.label,
        token_id=m34.yes_token_id,
        counter_token_id=m34.no_token_id,
        outcome="YES",
        shares=Decimal("10"),
        avg_entry_price=Decimal("0.985"),
        cost_basis_usdc=Decimal("9.85"),
        neg_risk=True,
        tick_size=Decimal("0.001"),
        min_order_size=Decimal("5"),
        strategy_id="seeded",
        opened_ts=datetime(2026, 10, 20, 13, 15, tzinfo=tz).timestamp(),
    )
    sl_frames = [
        ReplayFrame(
            ts=datetime(2026, 10, 20, 14, 30, tzinfo=tz).timestamp(),
            book_snapshots={
                m34.yes_token_id: ([(Decimal("0.90"), Decimal("50"))], [(Decimal("0.92"), Decimal("50"))]),
                m35.yes_token_id: ([(Decimal("0.07"), Decimal("50"))], [(Decimal("0.09"), Decimal("50"))]),
            },
        ),
        ReplayFrame(
            ts=datetime(2026, 10, 20, 15, 5, tzinfo=tz).timestamp(),
            book_snapshots={
                m34.yes_token_id: ([(Decimal("0.55"), Decimal("50"))], [(Decimal("0.60"), Decimal("50"))]),
                m35.yes_token_id: ([(Decimal("0.46"), Decimal("50"))], [(Decimal("0.50"), Decimal("50"))]),
            },
        ),
    ]
    h_sl = ReplayHarness(
        db_path=tmp_path / "replay_sl.db",
        settings=RuntimeSettings(metar_hard_gate_enabled=True, guardian_enabled=True),
    )
    rep_sl = await h_sl.run(
        event=sim_event,
        all_readings=readings,
        forecast=forecast,
        strategies=[],
        frames=sl_frames,
        seeded_positions=[seeded],
        resolved_winning_bucket_market_id=m35.market_id,
    )
    assert any(o["side"] == "SELL" and o["state"] == "FILLED" for o in rep_sl.orders)
    assert rep_sl.positions[0]["status"] == "CLOSED"
    # Saved significant capital (~$5.50 recovered) instead of 100% wipeout to $0.00!
    assert Decimal(rep_sl.positions[0]["realized_pnl_usdc"]) > Decimal("-5.0")
