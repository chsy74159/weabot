"""Unit tests for multi-source SettlementRuleVerifier, dynamic registration, and HKO parsing."""

from datetime import date, datetime
from decimal import Decimal
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import pytest

from weabot.adapters.hko_weather import (
    parse_hko_1min_temp_csv,
    parse_hko_maxmin_csv,
    parse_hko_rhrread_json,
)
from weabot.adapters.noaa_metar import NoaaMetarAdapter
from weabot.domain.oracle import build_station_daily_truth
from weabot.domain.stations import (
    _STATIONS_BY_ICAO,
    _STATIONS_BY_LOWER,
    STATION_REGISTRY,
    SettlementRuleVerifier,
    StationSpec,
    register_dynamic_station,
    resolve_station,
)
from weabot.domain.units import build_observation_reading, round_half_up_int


def test_noaa_metar_verified_stations() -> None:
    cases = [
        ("New York", "https://www.weather.gov/wrh/timeseries?site=klga", "KLGA"),
        ("London", "https://www.weather.gov/wrh/timeseries?site=eglc", "EGLC"),
        ("Taipei", "https://aviationweather.gov/api/data/metar?ids=RCSS&format=raw&date=2026-12-12T19:00:00Z&hours=30", "RCSS"),
        ("Shanghai", "https://www.weather.gov/wrh/timeseries?site=zspd", "ZSPD"),
        ("Zhengzhou", "https://www.weather.gov/wrh/timeseries?site=zhcc", "ZHCC"),
        ("Wellington", "https://www.weather.gov/wrh/timeseries?site=nzwn", "NZWN"),
        (
            "London",
            "https://aviationweather.gov/api/data/metar?ids=EGLC&format=raw&date=2026-11-30T03:00:00Z&hours=30",
            "EGLC",
        ),
        (
            "Denver",
            "https://aviationweather.gov/api/data/metar?ids=KDEN&format=raw&date=2026-11-30T10:00:00Z&hours=30",
            "KDEN",
        ),
    ]
    for city, url, icao in cases:
        res = SettlementRuleVerifier.verify(city, url)
        assert res.tradability == "TRADABLE_NOAA_METAR"
        assert res.extracted_icao == icao
        assert res.station is not None
        assert res.station.icao == icao


def test_non_noaa_wunderground_and_hko_stations_are_tradable() -> None:
    wu_taipei = SettlementRuleVerifier.verify(
        "Taipei", "https://www.wunderground.com/history/daily/tw/taipei/RCSS"
    )
    assert wu_taipei.tradability == "TRADABLE_WUNDERGROUND"
    assert wu_taipei.resolved_source_type == "WUNDERGROUND"
    assert wu_taipei.extracted_icao == "RCSS"
    assert wu_taipei.station is not None
    assert wu_taipei.station.schedule_type == "GLOBAL_ICAO"

    wu_jinan = SettlementRuleVerifier.verify(
        "Jinan", "https://www.wunderground.com/history/daily/cn/jinan/ZSJN"
    )
    assert wu_jinan.tradability == "TRADABLE_WUNDERGROUND"
    assert wu_jinan.extracted_icao == "ZSJN"

    wu_nyc = SettlementRuleVerifier.verify(
        "New York", "https://www.wunderground.com/history/daily/us/ny/new-york-city/KLGA/date/2026-10-20"
    )
    assert wu_nyc.tradability == "TRADABLE_WUNDERGROUND"
    assert wu_nyc.extracted_icao == "KLGA"
    assert wu_nyc.station is not None
    assert wu_nyc.station.icao == "KLGA"

    hko = SettlementRuleVerifier.verify(
        "Hong Kong", "https://www.weather.gov.hk/en/cis/climat.htm"
    )
    assert hko.tradability == "TRADABLE_HKO"
    assert hko.resolved_source_type == "HKO"
    assert hko.station is not None
    assert hko.station.city == "Hong Kong"

    hko_alt = SettlementRuleVerifier.verify(
        "Hong Kong", "https://www.hko.gov.hk/en/cis/climat.htm"
    )
    assert hko_alt.tradability == "TRADABLE_HKO"

    no_url_registered = SettlementRuleVerifier.verify("Tokyo", "")
    assert no_url_registered.tradability == "TRADABLE_CITY"
    assert no_url_registered.extracted_icao == "RJTT"


def test_mismatched_ambiguous_and_unregistered_stations_remain_observe_only() -> None:
    mismatch = SettlementRuleVerifier.verify(
        "New York", "https://www.weather.gov/wrh/timeseries?site=kjfk"
    )
    assert mismatch.tradability == "OBSERVE_ONLY"
    assert "mismatch" in mismatch.reason.lower()

    wu_mismatch = SettlementRuleVerifier.verify(
        "Taipei", "https://www.wunderground.com/history/daily/tw/taipei/RCTP"
    )
    assert wu_mismatch.tradability == "OBSERVE_ONLY"
    assert "mismatch" in wu_mismatch.reason.lower()

    unknown = SettlementRuleVerifier.verify(
        "San Jose", "https://www.weather.gov/wrh/timeseries?site=ksjc"
    )
    assert unknown.tradability == "OBSERVE_ONLY"
    assert unknown.extracted_icao == "KSJC"

    unknown_wu = SettlementRuleVerifier.verify(
        "San Jose", "https://www.wunderground.com/history/daily/us/ca/san-jose/KSJC"
    )
    assert unknown_wu.tradability == "OBSERVE_ONLY"
    assert unknown_wu.extracted_icao == "KSJC"

    multi_ids = SettlementRuleVerifier.verify(
        "London", "https://aviationweather.gov/api/data/metar?ids=EGLC,EGLL&format=raw"
    )
    assert multi_ids.tradability == "OBSERVE_ONLY"

    awc_mismatch = SettlementRuleVerifier.verify(
        "Denver", "https://aviationweather.gov/api/data/metar?ids=KBKF&format=raw"
    )
    assert awc_mismatch.tradability == "OBSERVE_ONLY"
    assert "mismatch" in awc_mismatch.reason.lower()


def test_dynamic_station_registration_enables_new_city() -> None:
    spec = StationSpec(
        city="San Jose",
        name_cn="",
        station_name="San Jose Intl Arpt (KSJC)",
        icao="KSJC",
        source_type="WUNDERGROUND",
        resolution_url="https://www.wunderground.com/history/daily/us/ca/san-jose/KSJC",
        tz_name="America/Los_Angeles",
        lat=37.3594,
        lon=-121.9244,
        elevation_m=13,
        unit="F",
        schedule_type="US_ASOS",
    )
    try:
        register_dynamic_station(spec)
        ver = SettlementRuleVerifier.verify(
            "San Jose", "https://www.wunderground.com/history/daily/us/ca/san-jose/KSJC"
        )
        assert ver.tradability == "TRADABLE_WUNDERGROUND"
        assert ver.station is not None
        assert ver.station.icao == "KSJC"
    finally:
        STATION_REGISTRY.pop("San Jose", None)
        _STATIONS_BY_LOWER.pop("san jose", None)
        _STATIONS_BY_ICAO.pop("KSJC", None)


def test_hko_csv_and_rhrread_parsing_feeds_daily_truth() -> None:
    curr_csv = (
        "Date time,Automatic Weather Station,Air Temperature(degree Celsius)\n"
        "202612031650,Chek Lap Kok,27.0\n"
        "202612031650,HK Observatory,26.1*\n"
    )
    maxmin_csv = (
        "Date time,Automatic Weather Station,Maximum Air Temperature Since Midnight(degree Celsius),"
        "Minimum Air Temperature Since Midnight(degree Celsius)\n"
        "202612031650,HK Observatory,28.9,22.6*\n"
    )
    parsed_curr = parse_hko_1min_temp_csv(curr_csv)
    parsed_mm = parse_hko_maxmin_csv(maxmin_csv)
    assert parsed_curr is not None
    assert parsed_mm is not None
    obs_ts, temp_c = parsed_curr
    _, max_c, min_c = parsed_mm
    assert temp_c == Decimal("26.1")
    assert max_c == Decimal("28.9")
    assert min_c == Decimal("22.6")

    rhr = parse_hko_rhrread_json(
        {
            "temperature": {
                "recordTime": "2026-12-03T17:00:00+08:00",
                "data": [{"place": "Hong Kong Observatory", "value": 26, "unit": "C"}],
            }
        }
    )
    assert rhr is not None
    assert rhr[1] == Decimal("26")

    hk = resolve_station("Hong Kong")
    assert hk is not None
    reading = build_observation_reading(
        obs_ts=obs_ts,
        reported_temp_c=temp_c,
        settlement_unit="C",
        raw_metar="HKO 202612031650 HKT HK Observatory 26.1C (Max 28.9C / Min 22.6C)",
        daily_max_settlement=round_half_up_int(max_c),
        daily_min_settlement=round_half_up_int(min_c),
    )
    tz = ZoneInfo("Asia/Hong_Kong")
    now_ts = datetime(2026, 12, 3, 17, 0, tzinfo=tz).timestamp()
    truth = build_station_daily_truth(hk, [reading], target_date=date(2026, 12, 3), now_ts=now_ts)
    assert truth.is_fresh is True
    assert truth.latest_reading is not None
    assert truth.latest_reading.settlement_temp_int == 26
    assert truth.max_lower_bound == 29
    assert truth.max_upper_bound == 29
    assert truth.min_lower_bound == 23
    assert truth.min_upper_bound == 23


@pytest.mark.asyncio
async def test_fetch_station_info_prefers_nws_for_us_and_falls_back_to_awc() -> None:
    calls: list[str] = []

    class _FakeResp:
        def __init__(self, status_code: int, body: object) -> None:
            self.status_code = status_code
            self._body = body

        def json(self) -> object:
            return self._body

    class _FakeClient:
        async def get(self, url: str, params: dict | None = None, headers: dict | None = None, timeout: float = 8.0):
            calls.append(url)
            if "api.weather.gov/stations/KDAL" in url:
                return _FakeResp(
                    200,
                    {
                        "geometry": {"coordinates": [-96.85506, 32.85416]},
                        "properties": {
                            "name": "Dallas Love Field",
                            "elevation": {"unitCode": "wmoUnit:m", "value": 145.0848},
                        },
                    },
                )
            if "api.weather.gov/stations/KXXX" in url:
                return _FakeResp(500, {})
            if "aviationweather.gov/api/data/stationinfo" in url:
                code = (params or {}).get("ids", "")
                if code == "KXXX":
                    return _FakeResp(
                        200,
                        [{"icaoId": "KXXX", "lat": 35.1, "lon": -90.2, "elev": 100, "country": "US", "site": "Fallback US"}],
                    )
                if code == "EDDM":
                    return _FakeResp(
                        200,
                        [{"icaoId": "EDDM", "lat": 48.348, "lon": 11.813, "elev": 445, "country": "DE", "site": "Munich Intl"}],
                    )
            return _FakeResp(404, {})

    adapter = NoaaMetarAdapter(SimpleNamespace(get=lambda _route: _FakeClient()))  # type: ignore[arg-type]

    # 1. US station prefers NWS official ASOS sensor coordinates (never hits AWC)
    kdal = await adapter.fetch_station_info("KDAL")
    assert kdal is not None
    assert kdal["lat"] == 32.85416
    assert kdal["lon"] == -96.85506
    assert kdal["elev"] == 145.1
    assert kdal["country"] == "US"
    assert len(calls) == 1 and "api.weather.gov/stations/KDAL" in calls[0]

    # 2. US station falls back to AWC when NWS fails
    calls.clear()
    kxxx = await adapter.fetch_station_info("KXXX")
    assert kxxx is not None
    assert kxxx["lat"] == 35.1
    assert len(calls) == 2

    # 3. Non-US station queries AWC directly without hitting NWS
    calls.clear()
    eddm = await adapter.fetch_station_info("EDDM")
    assert eddm is not None
    assert eddm["lat"] == 48.348
    assert len(calls) == 1 and "aviationweather.gov" in calls[0]

