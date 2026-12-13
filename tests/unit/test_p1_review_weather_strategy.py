"""Regression tests for P1 review items #10-#13 (METAR/NWS, weather_risk, PositionGuardian, AiSentinel)."""

from __future__ import annotations

import json
from datetime import date, datetime, timezone
from decimal import Decimal
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, MagicMock
from zoneinfo import ZoneInfo

import pytest

from weabot.adapters.ai_sentinel import AiAnomalySentinel
from weabot.adapters.http_factory import HttpClientFactory
from weabot.adapters.noaa_metar import NoaaMetarAdapter
from weabot.config import EnvSettings, RuntimeConfigStore, RuntimeSettings
from weabot.domain.fees import FeeSchedule
from weabot.domain.models import MarketOutcomeSpec, OpenPositionView, WeatherEventSpec
from weabot.domain.oracle import HourlyForecastPoint, build_station_daily_truth
from weabot.domain.orderbook import OrderBookHub
from weabot.domain.partition import MarketBucketInput, validate_event_partition
from weabot.domain.stations import SettlementRuleVerifier, StationSpec, resolve_station
from weabot.domain.units import build_observation_reading, f_to_c_exact
from weabot.domain.weather_risk import CityWeatherSummary, evaluate_high_temp_yes_breach
from weabot.strategies.position_guardian import evaluate_position_guardian


def _make_factory(tmp_path: Path) -> HttpClientFactory:
    env = EnvSettings(
        _env_file=None,
        WEABOT_DATA_DIR=tmp_path / "data",
        WEABOT_LOG_DIR=tmp_path / "logs",
        PROXY_ENABLED=False,
    )
    rt = RuntimeConfigStore(tmp_path / "data" / "runtime_config.json")
    return HttpClientFactory(env, runtime_store=rt)


def _make_nyc_station() -> StationSpec:
    return StationSpec(
        city="New York",
        name_cn="纽约",
        station_name="LaGuardia",
        icao="KLGA",
        source_type="NOAA_METAR",
        resolution_url="https://www.wunderground.com/history/daily/us/ny/new-york-city/KLGA",
        tz_name="America/New_York",
        lat=40.7769,
        lon=-73.8740,
        elevation_m=6,
        unit="F",
        schedule_type="US_ASOS",
    )


def _make_markets(buckets_spec: list[tuple[str, str, str, str]], unit: str) -> tuple:
    part = validate_event_partition(
        [MarketBucketInput(mid, title, title, yid, nid) for mid, title, yid, nid in buckets_spec],
        default_unit=unit,  # type: ignore[arg-type]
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
    return part, markets


# ---------------------------------------------------------------------------
# #10: NWS precision & 60s tolerance without obs_ts overwrite
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_p1_10_nws_tolerance_60s_and_preserves_obs_ts(tmp_path: Path) -> None:
    hf = _make_factory(tmp_path)
    adapter = NoaaMetarAdapter(hf)
    st = _make_nyc_station()
    target_ts = 1_700_000_000

    nws_payload: dict[str, Any] = {}

    class _FakeResp:
        status_code = 200

        def json(self) -> Any:
            return nws_payload

    class _FakeClient:
        is_closed = False

        async def get(self, url: str, **kwargs: Any) -> _FakeResp:
            return _FakeResp()

    hf._clients["weather"] = _FakeClient()  # type: ignore[assignment]

    # 120s skewed NWS report (> 60s) must be rejected
    nws_payload = {
        "properties": {
            "timestamp": datetime.fromtimestamp(target_ts - 120, tz=timezone.utc).isoformat(),
            "temperature": {"unitCode": "wmoUnit:degC", "value": 22.4},
            "rawMessage": "METAR KLGA",
        }
    }
    assert await adapter._try_fetch_nws_exact(st, target_ts) is None

    # 45s skewed NWS report (<= 60s) accepted and keeps its own obs_ts (not target_ts!)
    nws_ts = target_ts - 45
    nws_payload = {
        "properties": {
            "timestamp": datetime.fromtimestamp(nws_ts, tz=timezone.utc).isoformat(),
            "temperature": {"unitCode": "wmoUnit:degC", "value": 22.4},
            "rawMessage": "METAR KLGA",
        }
    }
    reading = await adapter._try_fetch_nws_exact(st, target_ts)
    assert reading is not None
    assert reading.obs_ts == nws_ts
    assert reading.precision_grade == "EXACT_T_GROUP_F"


@pytest.mark.asyncio
async def test_p1_10_nws_whole_degree_stays_quantized_unless_t_group_present(
    tmp_path: Path,
) -> None:
    hf = _make_factory(tmp_path)
    adapter = NoaaMetarAdapter(hf)
    st = _make_nyc_station()
    t0 = 1_700_000_000
    ts_iso = datetime.fromtimestamp(t0, tz=timezone.utc).isoformat()

    nws_props: dict[str, Any] = {}

    class _FakeResp:
        def __init__(self, status_code: int, payload: Any) -> None:
            self.status_code = status_code
            self._payload = payload

        def json(self) -> Any:
            return self._payload

    class _FakeClient:
        is_closed = False

        async def get(self, url: str, **kwargs: Any) -> _FakeResp:
            if "aviationweather.gov" in url:
                return _FakeResp(
                    200,
                    [{"icaoId": "KLGA", "obsTime": t0, "temp": 22, "rawOb": "KLGA 22/14"}],
                )
            return _FakeResp(200, {"properties": nws_props})

    hf._clients["weather"] = _FakeClient()  # type: ignore[assignment]

    # Whole-degree degC without T-group -> stays QUANTIZED_F
    nws_props = {
        "timestamp": ts_iso,
        "temperature": {"unitCode": "wmoUnit:degC", "value": 22.0},
        "rawMessage": "METAR KLGA 22/14",
    }
    direct_whole = await adapter._try_fetch_nws_exact(st, t0)
    assert direct_whole is not None
    assert direct_whole.precision_grade == "QUANTIZED_F"

    res_whole = await adapter.refresh_stations([st], now_ts=float(t0 + 60), force=True)
    assert res_whole["KLGA"][0].precision_grade == "QUANTIZED_F"

    # Non-degC unitCode without T-group -> rejected by _try_fetch_nws_exact, keeps QUANTIZED_F
    nws_props = {
        "timestamp": ts_iso,
        "temperature": {"unitCode": "wmoUnit:degF", "value": 72.3},
        "rawMessage": "METAR KLGA 22/14",
    }
    assert await adapter._try_fetch_nws_exact(st, t0) is None

    # Whole-degree degC WITH T-group in rawMessage -> EXACT_T_GROUP_F
    nws_props = {
        "timestamp": ts_iso,
        "temperature": {"unitCode": "wmoUnit:degC", "value": 22},
        "rawMessage": "METAR KLGA 22/14 RMK T02200140",
    }
    res_tgroup = await adapter.refresh_stations([st], now_ts=float(t0 + 60), force=True)
    assert res_tgroup["KLGA"][0].precision_grade == "EXACT_T_GROUP_F"

    # Direct build_observation_reading guard against whole-degree nws_exact_temp_c
    r_direct = build_observation_reading(
        obs_ts=t0,
        reported_temp_c=Decimal("22"),
        settlement_unit="F",
        raw_metar="METAR KLGA 22/14",
        nws_exact_temp_c=Decimal("22.0"),
    )
    assert r_direct.precision_grade == "QUANTIZED_F"


# ---------------------------------------------------------------------------
# #11: evaluate_high_temp_yes_breach native 0.5°F upper bound
# ---------------------------------------------------------------------------


def test_p1_11_high_temp_yes_breach_uses_native_half_degree_f_margin() -> None:
    _, markets = _make_markets(
        [
            ("m1", "73°F or below", "y73", "n73"),
            ("m2", "74-75°F", "y74_75", "n74_75"),
            ("m3", "76°F or higher", "y76", "n76"),
        ],
        unit="F",
    )

    def _summary(obs_max_c: Decimal) -> CityWeatherSummary:
        return CityWeatherSummary(
            city="New York",
            target_date=date(2026, 8, 10),
            unit="F",
            local_hour=13,
            local_minute=0,
            local_float_hour=13.0,
            current_temp_c=obs_max_c,
            today_max_c=obs_max_c,
            today_min_c=obs_max_c - Decimal("5"),
            observed_max_c=obs_max_c,
            observed_min_c=obs_max_c - Decimal("5"),
            future_min_c=None,
            future_max_c=None,
            max_temp_hour=14,
            min_temp_hour=6,
            sunset_hour=18,
            today_max_precip_prob=Decimal("0"),
            today_total_precip_mm=Decimal("0"),
            has_rain=False,
            has_unstable_weather=False,
            is_severe_storm=False,
            severe_storm_codes=(),
            unstable_codes=(),
            rain_hours=(),
            weather_risk_level="SAFE",
            is_stale=False,
            is_fallback=False,
            updated_ts=0.0,
            day_points=(),
            local_date=date(2026, 8, 10),
        )

    # 24.2°C = 75.56°F -> inside [75.5°F, 75.9°F) -> rounds to 76°F -> MUST breach 74-75°F
    breached_56, _ = evaluate_high_temp_yes_breach(
        target_market=markets[1],
        all_markets=markets,
        best_bid_by_yes_token={},
        summary=_summary(Decimal("24.2")),
    )
    assert breached_56 is True

    # Exact 75.5°F boundary -> MUST breach
    breached_exact, _ = evaluate_high_temp_yes_breach(
        target_market=markets[1],
        all_markets=markets,
        best_bid_by_yes_token={},
        summary=_summary(f_to_c_exact(Decimal("75.5"))),
    )
    assert breached_exact is True

    # 24.1°C = 75.38°F < 75.5°F -> inside 74-75°F -> MUST NOT breach
    breached_38, _ = evaluate_high_temp_yes_breach(
        target_market=markets[1],
        all_markets=markets,
        best_bid_by_yes_token={},
        summary=_summary(Decimal("24.1")),
    )
    assert breached_38 is False


# ---------------------------------------------------------------------------
# #12: PositionGuardian lock-win exemption & freshness checks
# ---------------------------------------------------------------------------


def _make_shanghai_high_event(target_date: date) -> tuple[StationSpec, WeatherEventSpec]:
    st = resolve_station("Shanghai")
    assert st is not None
    ver = SettlementRuleVerifier.verify("Shanghai", st.resolution_url)
    part, markets = _make_markets(
        [
            ("m1", "33°C or below", "y33", "n33"),
            ("m2", "34°C", "y34", "n34"),
            ("m3", "35°C or higher", "y35", "n35"),
        ],
        unit="C",
    )
    ev = WeatherEventSpec(
        event_id="ev_sh",
        slug="ev_sh",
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


def test_p1_12_position_guardian_lock_win_exemption_and_freshness_guards() -> None:
    day = date(2026, 8, 10)
    st, ev = _make_shanghai_high_event(day)
    tz = ZoneInfo(st.tz_name)
    now_ts = datetime(2026, 8, 10, 15, 0, tzinfo=tz).timestamp()

    # 1. YES on open-top 35°C+ bucket when fresh truth >= 35°C (LOCKED_WIN):
    #    must skip drawdown stop-loss even when bid crashed to 0.20!
    pos_yes_locked = OpenPositionView(
        position_id="p_yes_lock",
        city="Shanghai",
        station_local_date="2026-08-10",
        event_id=ev.event_id,
        condition_id="c_m3",
        market_id="m3",
        market_question="35°C or higher",
        bucket_label="35°C or higher",
        token_id="y35",
        counter_token_id="n35",
        outcome="YES",
        shares=Decimal("10"),
        avg_entry_price=Decimal("0.90"),
        cost_basis_usdc=Decimal("9.00"),
        neg_risk=True,
        tick_size=Decimal("0.01"),
        min_order_size=Decimal("5"),
        strategy_id="s1",
        opened_ts=now_ts - 600,
    )
    r_35_fresh = build_observation_reading(
        obs_ts=int(now_ts - 300),
        reported_temp_c=Decimal("35"),
        settlement_unit="C",
        raw_metar="METAR ZSPD 100655Z 35/24",
    )
    truth_fresh_35 = build_station_daily_truth(st, [r_35_fresh], target_date=day, now_ts=now_ts)
    assert truth_fresh_35.is_fresh is True

    hub = OrderBookHub()
    hub.register_pair("y35", "n35")
    hub.get_or_create("y35").apply_snapshot(
        [(Decimal("0.20"), Decimal("50"))], [(Decimal("0.22"), Decimal("50"))], ts=now_ts
    )
    settings = RuntimeSettings(
        guardian_enabled=True,
        reflow_enabled=True,
        reflow_target_price=Decimal("0.998"),
        stop_loss_price_ratio=Decimal("0.5"),
    )

    assert (
        evaluate_position_guardian(
            positions=[pos_yes_locked],
            events_by_id={ev.event_id: ev},
            truths_by_event={ev.event_id: truth_fresh_35},
            book_hub=hub,
            settings=settings,
            now_ts=now_ts,
        )
        == []
    )

    # Lock-win exemption does NOT block reflow take-profit at >= 0.998
    hub.get_or_create("y35").apply_snapshot([(Decimal("0.998"), Decimal("50"))], [], ts=now_ts)
    reflow = evaluate_position_guardian(
        positions=[pos_yes_locked],
        events_by_id={ev.event_id: ev},
        truths_by_event={ev.event_id: truth_fresh_35},
        book_hub=hub,
        settings=settings,
        now_ts=now_ts,
    )
    assert len(reflow) == 1
    assert reflow[0].strategy_type == "reflow"

    # 2. NO on 33°C or below bucket when fresh truth >= 35°C (YES ELIMINATED -> NO LOCKED_WIN):
    #    must skip drawdown stop-loss
    pos_no_locked = OpenPositionView(
        position_id="p_no_lock",
        city="Shanghai",
        station_local_date="2026-08-10",
        event_id=ev.event_id,
        condition_id="c_m1",
        market_id="m1",
        market_question="33°C or below",
        bucket_label="33°C or below",
        token_id="n33",
        counter_token_id="y33",
        outcome="NO",
        shares=Decimal("10"),
        avg_entry_price=Decimal("0.90"),
        cost_basis_usdc=Decimal("9.00"),
        neg_risk=True,
        tick_size=Decimal("0.01"),
        min_order_size=Decimal("5"),
        strategy_id="s1",
        opened_ts=now_ts - 600,
    )
    hub.register_pair("y33", "n33")
    hub.get_or_create("n33").apply_snapshot(
        [(Decimal("0.20"), Decimal("50"))], [(Decimal("0.22"), Decimal("50"))], ts=now_ts
    )
    assert (
        evaluate_position_guardian(
            positions=[pos_no_locked],
            events_by_id={ev.event_id: ev},
            truths_by_event={ev.event_id: truth_fresh_35},
            book_hub=hub,
            settings=settings,
            now_ts=now_ts,
        )
        == []
    )

    # 3. Stale truth (> 3600s for C) does NOT grant lock-win exemption -> drawdown stop-loss fires
    r_35_stale = build_observation_reading(
        obs_ts=int(now_ts - 4000),
        reported_temp_c=Decimal("35"),
        settlement_unit="C",
        raw_metar="METAR ZSPD 100555Z 35/24",
    )
    truth_stale_35 = build_station_daily_truth(st, [r_35_stale], target_date=day, now_ts=now_ts)
    assert truth_stale_35.is_fresh is False
    hub.get_or_create("y35").apply_snapshot(
        [(Decimal("0.20"), Decimal("50"))], [(Decimal("0.22"), Decimal("50"))], ts=now_ts
    )
    sl_when_stale_truth = evaluate_position_guardian(
        positions=[pos_yes_locked],
        events_by_id={ev.event_id: ev},
        truths_by_event={ev.event_id: truth_stale_35},
        book_hub=hub,
        settings=settings,
        now_ts=now_ts,
    )
    assert len(sl_when_stale_truth) == 1
    assert sl_when_stale_truth[0].strategy_type == "stoploss"

    # 4. Stale book (updated_ts > 120s old) skips drawdown stop-loss
    hub.get_or_create("y35").apply_snapshot(
        [(Decimal("0.20"), Decimal("50"))], [(Decimal("0.22"), Decimal("50"))], ts=now_ts - 150
    )
    assert (
        evaluate_position_guardian(
            positions=[pos_yes_locked],
            events_by_id={ev.event_id: ev},
            truths_by_event={ev.event_id: truth_stale_35},
            book_hub=hub,
            settings=settings,
            now_ts=now_ts,
        )
        == []
    )

    # 5. Stale truth skips thermal slope stop-loss on STILL_LIVE bucket (34°C)
    pos_mid = OpenPositionView(
        position_id="p_mid",
        city="Shanghai",
        station_local_date="2026-08-10",
        event_id=ev.event_id,
        condition_id="c_m2",
        market_id="m2",
        market_question="34°C",
        bucket_label="34°C",
        token_id="y34",
        counter_token_id="n34",
        outcome="YES",
        shares=Decimal("10"),
        avg_entry_price=Decimal("0.60"),
        cost_basis_usdc=Decimal("6.00"),
        neg_risk=True,
        tick_size=Decimal("0.01"),
        min_order_size=Decimal("5"),
        strategy_id="s1",
        opened_ts=now_ts - 600,
    )
    hub.register_pair("y34", "n34")
    hub.get_or_create("y34").apply_snapshot([(Decimal("0.60"), Decimal("50"))], [], ts=now_ts)
    r_prev = build_observation_reading(obs_ts=int(now_ts - 4500), reported_temp_c=Decimal("33.5"), settlement_unit="C")
    r_curr = build_observation_reading(obs_ts=int(now_ts - 4000), reported_temp_c=Decimal("34.3"), settlement_unit="C")
    truth_stale_slope = build_station_daily_truth(st, [r_prev, r_curr], target_date=day, now_ts=now_ts)
    assert truth_stale_slope.is_fresh is False
    assert (
        evaluate_position_guardian(
            positions=[pos_mid],
            events_by_id={ev.event_id: ev},
            truths_by_event={ev.event_id: truth_stale_slope},
            book_hub=hub,
            settings=RuntimeSettings(guardian_enabled=True, stop_loss_temp_buffer_c=Decimal("0.5")),
            now_ts=now_ts,
        )
        == []
    )


# ---------------------------------------------------------------------------
# #13: AI storm cache key includes target_date & user_payload includes target_date
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_p1_13_ai_sentinel_cache_key_and_payload_include_target_date(tmp_path: Path) -> None:
    env = EnvSettings(
        _env_file=None,
        WEABOT_DATA_DIR=tmp_path / "data",
        WEABOT_LOG_DIR=tmp_path / "logs",
        AI_SENTINEL_ENABLED=True,
        AI_API_KEY="sk-test-secret",
        AI_BASE_URL="https://api.deepseek.com/v1",
    )
    mock_client = MagicMock()
    mock_client.is_closed = False

    captured_payloads: list[dict[str, Any]] = []

    async def _fake_post(*args: Any, **kwargs: Any) -> MagicMock:
        user_msg = json.loads(kwargs["json"]["messages"][1]["content"])
        captured_payloads.append(user_msg)
        resp = MagicMock()
        resp.status_code = 200
        decision = "PASS" if user_msg["target_date"] == "2026-07-10" else "MELTDOWN"
        resp.json.return_value = {
            "choices": [
                {
                    "message": {
                        "content": json.dumps(
                            {
                                "decision": decision,
                                "risk_type": "STORM",
                                "confidence": 80,
                                "reason": f"for {user_msg['target_date']}",
                            }
                        )
                    }
                }
            ]
        }
        return resp

    mock_client.post = AsyncMock(side_effect=_fake_post)
    mock_factory = MagicMock()
    mock_factory.get.return_value = mock_client

    sentinel = AiAnomalySentinel(mock_factory, env)
    st = _make_nyc_station()
    t0 = 1_783_680_000.0

    def _storm_summary(day: date) -> CityWeatherSummary:
        return CityWeatherSummary(
            city=st.city,
            target_date=day,
            unit=st.unit,
            local_hour=12,
            local_minute=0,
            local_float_hour=12.0,
            current_temp_c=Decimal("25.0"),
            today_max_c=Decimal("28.0"),
            today_min_c=Decimal("18.0"),
            observed_max_c=Decimal("25.0"),
            observed_min_c=Decimal("18.0"),
            future_min_c=None,
            future_max_c=None,
            max_temp_hour=15,
            min_temp_hour=5,
            sunset_hour=20,
            today_max_precip_prob=Decimal("80"),
            today_total_precip_mm=Decimal("5.0"),
            has_rain=True,
            has_unstable_weather=True,
            is_severe_storm=True,
            severe_storm_codes=(95,),
            unstable_codes=(95,),
            rain_hours=(14,),
            weather_risk_level="SEVERE_STORM",
            is_stale=False,
            is_fallback=False,
            updated_ts=t0,
            day_points=(HourlyForecastPoint(ts=int(t0), temp_c=Decimal("25.0"), weather_code=95),),
        )

    d1 = date(2026, 7, 10)
    d2 = date(2026, 7, 11)
    res1 = await sentinel.evaluate_severe_storm(station=st, summary=_storm_summary(d1), now_ts=t0)
    res2 = await sentinel.evaluate_severe_storm(station=st, summary=_storm_summary(d2), now_ts=t0)

    assert res1 is not None and res1.decision == "PASS"
    assert res2 is not None and res2.decision == "MELTDOWN"
    assert mock_client.post.await_count == 2
    assert captured_payloads[0]["target_date"] == "2026-07-10"
    assert captured_payloads[1]["target_date"] == "2026-07-11"
    assert len(sentinel._cache) == 2


def test_guardian_drawdown_requires_best_ask_and_min_ask_depth() -> None:
    """Drawdown stop-loss must check mirrored best_ask <= ratio_floor with ask_depth_usdc >= $5."""
    day = date(2026, 8, 10)
    st, ev = _make_shanghai_high_event(day)
    tz = ZoneInfo(st.tz_name)
    now_ts = datetime(2026, 8, 10, 15, 0, tzinfo=tz).timestamp()
    reading_34 = build_observation_reading(
        obs_ts=int(now_ts - 300),
        reported_temp_c=Decimal("34"),
        settlement_unit="C",
        raw_metar="METAR ZSPD 100655Z 34/24",
    )
    truth_34 = build_station_daily_truth(st, [reading_34], target_date=day, now_ts=now_ts)
    pos = OpenPositionView(
        position_id="p_busan_like",
        city="Shanghai",
        station_local_date="2026-08-10",
        event_id=ev.event_id,
        condition_id="c_m2",
        market_id="m2",
        market_question="34°C",
        bucket_label="34°C",
        token_id="y34",
        counter_token_id="n34",
        outcome="YES",
        shares=Decimal("5.1"),
        avg_entry_price=Decimal("0.98"),
        cost_basis_usdc=Decimal("5.00"),
        neg_risk=True,
        tick_size=Decimal("0.001"),
        min_order_size=Decimal("5"),
        strategy_id="s1",
        opened_ts=now_ts - 600,
    )
    settings = RuntimeSettings(
        guardian_enabled=True,
        reflow_enabled=False,
        stop_loss_price_ratio=Decimal("0.5"),
    )

    # 1. Pure bid-side vacuum (bid=0.171, ask=0.980) -> must NOT stop-loss
    hub = OrderBookHub()
    hub.register_pair("y34", "n34")
    hub.get_or_create("y34").apply_snapshot(
        [(Decimal("0.171"), Decimal("20"))], [(Decimal("0.980"), Decimal("50"))], ts=now_ts
    )
    assert (
        evaluate_position_guardian(
            positions=[pos],
            events_by_id={ev.event_id: ev},
            truths_by_event={ev.event_id: truth_34},
            book_hub=hub,
            settings=settings,
            now_ts=now_ts,
        )
        == []
    )

    # 2. Dust fat-finger ask (ask=0.400 x 5 shares = $2.00 < $5) -> must NOT stop-loss
    hub.get_or_create("y34").apply_snapshot(
        [(Decimal("0.171"), Decimal("20"))], [(Decimal("0.400"), Decimal("5"))], ts=now_ts
    )
    assert (
        evaluate_position_guardian(
            positions=[pos],
            events_by_id={ev.event_id: ev},
            truths_by_event={ev.event_id: truth_34},
            book_hub=hub,
            settings=settings,
            now_ts=now_ts,
        )
        == []
    )

    # 3. Empty ask side (best_ask is None) -> must NOT stop-loss
    hub.get_or_create("y34").apply_snapshot([(Decimal("0.171"), Decimal("20"))], [], ts=now_ts)
    assert (
        evaluate_position_guardian(
            positions=[pos],
            events_by_id={ev.event_id: ev},
            truths_by_event={ev.event_id: truth_34},
            book_hub=hub,
            settings=settings,
            now_ts=now_ts,
        )
        == []
    )

    # 4. Genuine ask breakdown (ask=0.450 x 20 shares = $9.00 >= $5) -> MUST stop-loss
    hub.get_or_create("y34").apply_snapshot(
        [(Decimal("0.420"), Decimal("20"))], [(Decimal("0.450"), Decimal("20"))], ts=now_ts
    )
    intents = evaluate_position_guardian(
        positions=[pos],
        events_by_id={ev.event_id: ev},
        truths_by_event={ev.event_id: truth_34},
        book_hub=hub,
        settings=settings,
        now_ts=now_ts,
    )
    assert len(intents) == 1
    assert intents[0].strategy_type == "stoploss"
    assert "ask 0.450" in intents[0].reason

    # 5. Mirrored NO bid breakdown (n34 bid=0.550 x 20 -> effective y34 ask=0.450, depth=$9 >= $5) -> MUST stop-loss
    hub2 = OrderBookHub()
    hub2.register_pair("y34", "n34")
    hub2.get_or_create("y34").apply_snapshot([(Decimal("0.420"), Decimal("20"))], [], ts=now_ts)
    hub2.get_or_create("n34").apply_snapshot([(Decimal("0.550"), Decimal("20"))], [], ts=now_ts)
    mirrored_intents = evaluate_position_guardian(
        positions=[pos],
        events_by_id={ev.event_id: ev},
        truths_by_event={ev.event_id: truth_34},
        book_hub=hub2,
        settings=settings,
        now_ts=now_ts,
    )
    assert len(mirrored_intents) == 1
    assert mirrored_intents[0].strategy_type == "stoploss"
    assert "ask 0.450" in mirrored_intents[0].reason
