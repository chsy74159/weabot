"""Unit tests for P2 domain, adapters, strategies, ledger, and replay fixes."""

from __future__ import annotations

import base64
import json
from datetime import date, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import pytest

from weabot.adapters.ai_sentinel import (
    AiAnomalySentinel,
    _extract_json_block,
    _parse_confidence,
)
from weabot.adapters.hko_weather import (
    HKO_1MIN_TEMP_CSV_URL,
    HKO_MAXMIN_CSV_URL,
    HkoWeatherAdapter,
)
from weabot.adapters.open_meteo import OpenMeteoAdapter
from weabot.adapters.polymarket_clob import (
    OrderSigner,
    PolymarketClobAdapter,
    _build_l2_hmac_signature,
)
from weabot.config import EnvSettings, RuntimeSettings
from weabot.domain.fees import FeeSchedule
from weabot.domain.models import MarketOutcomeSpec, OpenPositionView, WeatherEventSpec
from weabot.domain.oracle import HourlyForecastPoint, build_station_daily_truth
from weabot.domain.orderbook import L2OrderBook, OrderBookHub, compute_top_of_book
from weabot.domain.orders import OrderIntent
from weabot.domain.partition import (
    BucketBound,
    MarketBucketInput,
    parse_bucket_bound,
    validate_event_partition,
)
from weabot.domain.stations import SettlementRuleVerifier, resolve_station
from weabot.domain.units import build_observation_reading
from weabot.domain.weather_risk import (
    bucket_continuous_bounds,
    build_city_weather_summary,
    evaluate_low_temp_yes_breach,
)
from weabot.engine.replay import ReplayHarness, SimulatedBookGateway
from weabot.persistence.ledger import AsyncLedger
from weabot.strategies.flash_dislocation import FlashDislocationEvaluator
from weabot.strategies.models import StrategyConfig
from weabot.strategies.position_guardian import evaluate_position_guardian

_TEST_PK = "0x" + "11" * 32


class _FakeResponse:
    def __init__(self, status_code: int = 200, *, text: str = "", json_data: Any = None):
        self.status_code = status_code
        self.text = text
        self._json_data = json_data

    def json(self) -> Any:
        return self._json_data


class _FakeHttpFactory:
    def __init__(self, client: Any):
        self._client = client

    def get(self, _name: str) -> Any:
        return self._client


def _make_lowest_event(city: str = "London", day: date = date(2026, 7, 10)) -> WeatherEventSpec:
    st = resolve_station(city)
    assert st is not None
    ver = SettlementRuleVerifier.verify(city, st.resolution_url)
    buckets = [
        MarketBucketInput("m1", "8°C or below", "8°C or below", "y8", "n8"),
        MarketBucketInput("m2", "9°C", "9°C", "y9", "n9"),
        MarketBucketInput("m3", "10°C or higher", "10°C or higher", "y10", "n10"),
    ]
    part = validate_event_partition(buckets, default_unit="C")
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
        event_id="ev_low",
        slug="ev_low",
        title=f"Lowest temperature in {city} on July 10?",
        category="lowest",
        city_hint=city,
        target_date=day,
        resolution_source=st.resolution_url,
        description="",
        neg_risk=True,
        verification=ver,
        partition=part,
        markets=markets,
    )


# ---------------------------------------------------------------------------
# 1. Domain P2 tests
# ---------------------------------------------------------------------------


def test_quantized_f_populates_6h_settlement_bounds() -> None:
    reading = build_observation_reading(
        obs_ts=1792522260,
        reported_temp_c=Decimal("22"),
        settlement_unit="F",
        raw_metar="METAR KLGA 201851Z 24010KT 10SM CLR 22/12 A3000 RMK AO2 10250 20110",
    )
    assert reading.precision_grade == "QUANTIZED_F"
    assert reading.six_hour_max_settlement == 77
    assert reading.six_hour_min_settlement == 52


def test_bucket_continuous_bounds_negative_half_up_alignment() -> None:
    lo_neg, hi_neg = bucket_continuous_bounds(BucketBound("EXACT", -1, -1, "C"))
    assert lo_neg is not None and hi_neg is not None
    # -1.5 rounds to -2 (outside), -0.5 rounds to -1 (inside)
    assert Decimal("-1.5") < lo_neg
    assert Decimal("-1.49") >= lo_neg
    assert Decimal("-0.5") < hi_neg
    assert Decimal("-0.49") >= hi_neg

    lo_zero, hi_zero = bucket_continuous_bounds(BucketBound("EXACT", 0, 0, "C"))
    assert lo_zero is not None and hi_zero is not None
    # -0.5 rounds to -1 (outside), 0.5 rounds to 1 (outside)
    assert Decimal("-0.5") < lo_zero
    assert Decimal("0.5") >= hi_zero

    lo_pos, hi_pos = bucket_continuous_bounds(BucketBound("EXACT", 1, 1, "C"))
    assert lo_pos == Decimal("0.5")
    assert hi_pos == Decimal("1.5")

    # End-to-end low_temp_yes_breach check at -0.5°C on -1°C bucket
    st = resolve_station("London")
    assert st is not None
    tz = ZoneInfo(st.tz_name)
    day = date(2026, 1, 15)
    t0 = int(datetime(2026, 1, 15, 6, 0, tzinfo=tz).timestamp())
    pts = [HourlyForecastPoint(ts=t0, temp_c=Decimal("-0.5"))]
    sm = build_city_weather_summary(station=st, forecast=pts, target_date=day, now_ts=float(t0 + 60))
    m_neg1 = MarketOutcomeSpec(
        market_id="m_neg1",
        condition_id="c1",
        question="-1°C",
        group_item_title="-1°C",
        slug="m_neg1",
        yes_token_id="y_neg1",
        no_token_id="n_neg1",
        bound=BucketBound("EXACT", -1, -1, "C"),
        tick_size=Decimal("0.01"),
        min_order_size=Decimal("5"),
        fee_schedule=FeeSchedule(),
    )
    breached, _ = evaluate_low_temp_yes_breach(
        target_market=m_neg1,
        all_markets=[m_neg1],
        best_bid_by_yes_token={},
        summary=sm,
        cold_front_guard=False,
    )
    assert breached is False


def test_partition_question_fallback_ignores_iso_dates_and_day_ranges() -> None:
    b_iso = parse_bucket_bound(
        "",
        "Will the highest temperature in London on 2026-03-15 be 14°C?",
        default_unit="C",
    )
    assert b_iso == BucketBound("EXACT", 14, 14, "C")

    b_iso_range = parse_bucket_bound(
        "",
        "Will the highest temperature in NYC on 2026-03-15 be between 40 and 45°F?",
        default_unit="F",
    )
    assert b_iso_range == BucketBound("RANGE", 40, 45, "F")

    b_day_range = parse_bucket_bound(
        "",
        "Will the highest temperature in London on Mar 10-11 be 14-15°C?",
        default_unit="C",
    )
    assert b_day_range == BucketBound("RANGE", 14, 15, "C")

    b_month_f = parse_bucket_bound(
        "",
        "Temperature on 10-11 February?",
        default_unit="C",
    )
    assert b_month_f is None

    # groupItemTitle still accepts plain ranges without explicit unit
    b_title = parse_bucket_bound("75-76", "", default_unit="F")
    assert b_title == BucketBound("RANGE", 75, 76, "F")


def test_orderbook_snapshot_price_bounds_and_min_updated_ts() -> None:
    direct = L2OrderBook("yes_1")
    direct.apply_snapshot(
        bids=[(Decimal("0"), Decimal("10")), (Decimal("0.95"), Decimal("20")), (Decimal("1.0"), Decimal("5"))],
        asks=[(Decimal("0.98"), Decimal("15")), (Decimal("1.05"), Decimal("10"))],
        ts=100.0,
    )
    assert Decimal("0") not in direct.bids
    assert Decimal("1.0") not in direct.bids
    assert Decimal("1.05") not in direct.asks
    assert set(direct.bids.keys()) == {Decimal("0.95")}
    assert set(direct.asks.keys()) == {Decimal("0.98")}

    # Fresh counter book must NOT mask stale direct book when both have levels
    counter = L2OrderBook("no_1")
    counter.apply_snapshot(
        bids=[(Decimal("0.02"), Decimal("20"))],
        asks=[(Decimal("0.05"), Decimal("20"))],
        ts=500.0,
    )
    top = compute_top_of_book(direct, counter)
    assert top.updated_ts == 100.0

    # Empty direct book falls back to non-zero counter book timestamp
    empty_direct = L2OrderBook("yes_2")
    top_empty = compute_top_of_book(empty_direct, counter)
    assert top_empty.updated_ts == 500.0


# ---------------------------------------------------------------------------
# 2. Adapters P2 tests
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_hko_weather_drops_maxmin_across_hkt_midnight() -> None:
    class _HkoClient:
        def __init__(self, mm_csv: str):
            self.mm_csv = mm_csv

        async def get(self, url: str, timeout: float = 10.0) -> _FakeResponse:  # noqa: ARG002
            if url == HKO_1MIN_TEMP_CSV_URL:
                return _FakeResponse(
                    200,
                    text="Date time,Automatic Weather Station,Air Temperature(degree Celsius)\n202612070005,Hong Kong Observatory,18.4\n",
                )
            if url == HKO_MAXMIN_CSV_URL:
                return _FakeResponse(200, text=self.mm_csv)
            return _FakeResponse(404)

    # Yesterday HKT max/min -> must NOT attach
    adapter_cross = HkoWeatherAdapter(
        _FakeHttpFactory(
            _HkoClient(
                "Date time,Automatic Weather Station,Maximum,Minimum\n202612062355,Hong Kong Observatory,26.0,17.0\n"
            )
        )
    )
    r_cross = await adapter_cross.refresh(now_ts=1796573100.0, force=True)
    assert len(r_cross) == 1
    assert r_cross[0].daily_max_settlement is None
    assert r_cross[0].daily_min_settlement is None

    # Same HKT date -> MUST attach
    adapter_same = HkoWeatherAdapter(
        _FakeHttpFactory(
            _HkoClient(
                "Date time,Automatic Weather Station,Maximum,Minimum\n202612070004,Hong Kong Observatory,20.2,18.1\n"
            )
        )
    )
    r_same = await adapter_same.refresh(now_ts=1796573100.0, force=True)
    assert len(r_same) == 1
    assert r_same[0].daily_max_settlement == 20
    assert r_same[0].daily_min_settlement == 18


@pytest.mark.asyncio
async def test_open_meteo_backoff_on_stale_cache_and_invalid_items() -> None:
    st = resolve_station("London")
    assert st is not None
    calls = 0

    class _OmClient:
        def __init__(self) -> None:
            self.mode = "ok"

        async def get(self, url: str, params: dict | None = None, timeout: float = 10.0) -> _FakeResponse:  # noqa: ARG002
            nonlocal calls
            calls += 1
            if self.mode == "ok":
                return _FakeResponse(
                    200,
                    json_data={"hourly": {"time": [1790000000], "temperature_2m": [20.0]}, "daily": {"sunset": []}},
                )
            if self.mode == "error_item":
                return _FakeResponse(200, json_data={"error": True, "reason": "rate limit"})
            return _FakeResponse(429)

    client = _OmClient()
    adapter = OpenMeteoAdapter(_FakeHttpFactory(client), cache_ttl_seconds=100.0)

    # Seed valid cache at t=1000
    await adapter.refresh_stations([st], now_ts=1000.0)
    assert calls == 1
    assert len(adapter.get_cached("London")) == 1

    # Cache becomes stale at t=1200; Open-Meteo returns error item -> records _failed_ts
    client.mode = "error_item"
    await adapter.refresh_stations([st], now_ts=1200.0)
    assert calls == 2
    assert "London" in adapter._failed_ts

    # Next tick at t=1230 (< 90s backoff) on stale cache MUST back off (no HTTP call)
    client.mode = "429"
    await adapter.refresh_stations([st], now_ts=1230.0)
    assert calls == 2

    # Cache-miss empty pts also records _failed_ts and backs off
    adapter2 = OpenMeteoAdapter(_FakeHttpFactory(_OmClient()), cache_ttl_seconds=100.0)

    class _EmptyPtsClient:
        async def get(self, url: str, params: dict | None = None, timeout: float = 10.0) -> _FakeResponse:  # noqa: ARG002
            return _FakeResponse(200, json_data={"hourly": {"time": [], "temperature_2m": []}})

    adapter2._http = _FakeHttpFactory(_EmptyPtsClient())
    await adapter2.refresh_stations([st], now_ts=1000.0)
    assert adapter2._failed_ts.get("London") == 1000.0


@pytest.mark.asyncio
async def test_clob_408_shallow_copy_bad_amounts_base64_and_signer_prune() -> None:
    # Unpadded base64url secret
    raw_secret = b"0123456789abcdef0123456789abcdef"
    unpadded = base64.urlsafe_b64encode(raw_secret).decode("utf-8").rstrip("=")
    padded = base64.urlsafe_b64encode(raw_secret).decode("utf-8")
    assert _build_l2_hmac_signature(unpadded, "100", "POST", "/order", "{}") == _build_l2_hmac_signature(
        padded, "100", "POST", "/order", "{}"
    )

    # Checksum funder & 5000-entry cap + prune_tokens
    env = EnvSettings(
        _env_file=None,
        POLYMARKET_PRIVATE_KEY=_TEST_PK,
        POLYMARKET_FUNDER_ADDRESS="0xd7cb207cae6c92993c9a5bc1f5c652eaaf9b3de0",
        POLYMARKET_SIGNATURE_TYPE=2,
        CLOB_API_KEY="k1",
        CLOB_API_SECRET=unpadded,
        CLOB_API_PASSPHRASE="p1",
    )
    signer = OrderSigner(env)
    assert signer._funder == "0xD7cB207CAE6C92993C9A5bC1F5c652EAaf9b3DE0"

    for i in range(5010):
        signer.register_token_exchange_version(f"tok_{i}", 3)
    assert len(signer._token_exchange_version) == 5000
    pruned = signer.prune_tokens({"tok_5008", "tok_5009"})
    assert pruned == 4998
    assert set(signer._token_exchange_version.keys()) == {"tok_5008", "tok_5009"}

    class _ClobClient:
        def __init__(self, resp: _FakeResponse):
            self.resp = resp

        async def post(self, url: str, content: str = "", headers: dict | None = None, timeout: float = 10.0) -> _FakeResponse:  # noqa: ARG002
            return self.resp

    # HTTP 408 -> RECONCILING + caller payload NOT mutated with "owner"
    adapter_408 = PolymarketClobAdapter(_FakeHttpFactory(_ClobClient(_FakeResponse(408))), env, signer)
    orig_payload = {"order": {"side": "BUY"}, "orderType": "FAK"}
    res_408 = await adapter_408.post_signed_order(orig_payload, "0xabc", is_limit=False)
    assert res_408.mapped_state == "RECONCILING"
    assert "owner" not in orig_payload

    # Bad takingAmount/makingAmount preserves FILLED + clob_order_id
    adapter_bad_amt = PolymarketClobAdapter(
        _FakeHttpFactory(
            _ClobClient(
                _FakeResponse(
                    200,
                    json_data={"status": "matched", "orderID": "clob_999", "takingAmount": "N/A", "makingAmount": "5"},
                )
            )
        ),
        env,
        signer,
    )
    res_bad = await adapter_bad_amt.post_signed_order(orig_payload, "0xabc", is_limit=False)
    assert res_bad.mapped_state == "FILLED"
    assert res_bad.clob_order_id == "clob_999"
    assert res_bad.filled_shares == Decimal("0")


@pytest.mark.asyncio
async def test_ai_sentinel_raw_decode_confidence_and_prompt_separation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    prose = 'Analysis {ignore invalid} then {"decision":"PASS","confidence":"85%","risk_type":"LOCAL","reason":"ok"} tail {x}'
    parsed = _extract_json_block(prose)
    assert parsed["decision"] == "PASS"
    assert _parse_confidence("85%") == 85
    assert _parse_confidence("0.85") == 85
    assert _parse_confidence(0.85) == 85
    assert _parse_confidence("bad") == 0

    captured_body: dict[str, Any] = {}

    class _AiClient:
        async def post(self, url: str, headers: dict | None = None, json: dict | None = None, timeout: float = 10.0, follow_redirects: bool = False) -> _FakeResponse:  # noqa: ARG002
            captured_body.update(json or {})
            return _FakeResponse(
                200,
                json_data={
                    "choices": [
                        {"message": {"content": '{"decision":"PASS","confidence":"0.85","risk_type":"CELL","reason":"clear"}'}}
                    ]
                },
            )

    monkeypatch.setattr("weabot.adapters.ai_sentinel.assert_safe_ai_url", lambda u: u)
    env = EnvSettings(
        _env_file=None,
        AI_SENTINEL_ENABLED=True,
        AI_API_KEY="sk-test",
        AI_BASE_URL="https://api.openai.com/v1",
    )
    sentinel = AiAnomalySentinel(_FakeHttpFactory(_AiClient()), env)
    st = resolve_station("London")
    assert st is not None
    tz = ZoneInfo(st.tz_name)
    t0 = datetime(2026, 7, 10, 14, 0, tzinfo=tz).timestamp()
    sm = build_city_weather_summary(
        station=st,
        forecast=[HourlyForecastPoint(ts=int(t0), temp_c=Decimal("26.0"), weather_code=95)],
        target_date=date(2026, 7, 10),
        now_ts=t0,
        updated_ts=t0,
    )
    res = await sentinel.evaluate_severe_storm(station=st, summary=sm, now_ts=t0)
    assert res is not None
    assert res.decision == "PASS"
    assert res.confidence == 85
    msgs = captured_body["messages"]
    assert len(msgs) == 2
    assert msgs[0]["role"] == "system"
    assert msgs[1]["role"] == "user"
    user_json = json.loads(msgs[1]["content"])
    assert user_json["city"] == "London"


# ---------------------------------------------------------------------------
# 3. Strategies P2 tests
# ---------------------------------------------------------------------------


def test_position_guardian_accepting_orders_lowest_thermal_and_rival_depth() -> None:
    ev = _make_lowest_event("London", date(2026, 7, 10))
    st = ev.verification.station
    assert st is not None
    tz = ZoneInfo(st.tz_name)
    t0 = datetime(2026, 7, 10, 6, 0, tzinfo=tz).timestamp()

    pos = OpenPositionView(
        position_id="p_low",
        city="London",
        station_local_date="2026-07-10",
        event_id=ev.event_id,
        condition_id="c_m2",
        market_id="m2",
        market_question="9°C",
        bucket_label="9°C",
        token_id="y9",
        counter_token_id="n9",
        outcome="YES",
        shares=Decimal("10"),
        avg_entry_price=Decimal("0.90"),
        cost_basis_usdc=Decimal("9.00"),
        neg_risk=True,
        tick_size=Decimal("0.01"),
        min_order_size=Decimal("5"),
        strategy_id="s1",
        opened_ts=t0 - 100,
    )
    settings = RuntimeSettings(guardian_enabled=True, stop_loss_temp_buffer_c=Decimal("0.4"))
    hub = OrderBookHub()
    hub.register_pair("y9", "n9")
    hub.get_or_create("y9").apply_snapshot([(Decimal("0.88"), Decimal("20"))], [], ts=t0)

    # 1. Falling temperature approaching 9°C lower bound (8.5 + 0.4 = 8.9): 9.2 -> 8.8 triggers thermal stop-loss
    r1 = build_observation_reading(obs_ts=int(t0 - 60), reported_temp_c=Decimal("9.2"), settlement_unit="C")
    r2 = build_observation_reading(obs_ts=int(t0), reported_temp_c=Decimal("8.8"), settlement_unit="C")
    truth_fall = build_station_daily_truth(st, [r1, r2], target_date=date(2026, 7, 10), now_ts=t0 + 10)
    sl_fall = evaluate_position_guardian(
        positions=[pos],
        events_by_id={ev.event_id: ev},
        truths_by_event={ev.event_id: truth_fall},
        book_hub=hub,
        settings=settings,
        now_ts=t0 + 10,
    )
    assert len(sl_fall) == 1
    assert "falling" in sl_fall[0].reason

    # 2. Rival breakout requires depth >= $5 and fresh book (<= 120s)
    truth_steady = build_station_daily_truth(st, [r1], target_date=date(2026, 7, 10), now_ts=t0 + 10)
    hub.register_pair("y8", "n8")
    # Shallow rival bid ($2 < $5) -> must NOT trigger
    hub.get_or_create("y8").apply_snapshot([(Decimal("0.85"), Decimal("2"))], [], ts=t0 + 10)
    assert (
        evaluate_position_guardian(
            positions=[pos],
            events_by_id={ev.event_id: ev},
            truths_by_event={ev.event_id: truth_steady},
            book_hub=hub,
            settings=settings,
            now_ts=t0 + 10,
        )
        == []
    )
    # Stale rival bid (age 200s > 120s) -> must NOT trigger
    hub.get_or_create("y8").apply_snapshot([(Decimal("0.85"), Decimal("20"))], [], ts=t0 - 200)
    assert (
        evaluate_position_guardian(
            positions=[pos],
            events_by_id={ev.event_id: ev},
            truths_by_event={ev.event_id: truth_steady},
            book_hub=hub,
            settings=settings,
            now_ts=t0 + 10,
        )
        == []
    )
    # Fresh deep rival bid -> triggers
    hub.get_or_create("y8").apply_snapshot([(Decimal("0.85"), Decimal("20"))], [], ts=t0 + 10)
    sl_rival = evaluate_position_guardian(
        positions=[pos],
        events_by_id={ev.event_id: ev},
        truths_by_event={ev.event_id: truth_steady},
        book_hub=hub,
        settings=settings,
        now_ts=t0 + 10,
    )
    assert len(sl_rival) == 1
    assert "rival" in sl_rival[0].reason

    # 3. Skip market with accepting_orders=False
    closed_markets = tuple(
        MarketOutcomeSpec(**{**m.__dict__, "accepting_orders": (m.market_id != "m2")})
        for m in ev.markets
    )
    ev_paused = WeatherEventSpec(**{**ev.__dict__, "markets": closed_markets})
    assert (
        evaluate_position_guardian(
            positions=[pos],
            events_by_id={ev_paused.event_id: ev_paused},
            truths_by_event={ev_paused.event_id: truth_fall},
            book_hub=hub,
            settings=settings,
            now_ts=t0 + 10,
        )
        == []
    )


def test_flash_dislocation_category_cities_sizing_fok_ev_and_prune() -> None:
    ev = _make_lowest_event("London", date(2026, 7, 10))
    st = ev.verification.station
    assert st is not None
    tz = ZoneInfo(st.tz_name)
    t0 = datetime(2026, 7, 10, 6, 0, tzinfo=tz).timestamp()

    # Temp 7°C eliminates 9°C (m2) and 10°C or higher (m3)
    r = build_observation_reading(obs_ts=int(t0), reported_temp_c=Decimal("7"), settlement_unit="C")
    truth = build_station_daily_truth(st, [r], target_date=date(2026, 7, 10), now_ts=t0 + 10)
    hub = OrderBookHub()
    hub.register_pair("y9", "n9")
    # n9 ask at 0.99 has slightly negative EV at 0.998 if fees enabled, test min_net_ev_per_usdc=0
    hub.get_or_create("n9").apply_snapshot(
        [(Decimal("0.98"), Decimal("50"))],
        [(Decimal("0.99"), Decimal("50"))],
        ts=t0 + 10,
    )

    ev_eval = FlashDislocationEvaluator()
    strat_wrong_cat = StrategyConfig(
        name="Flash",
        strategy_type="flash_dislocation",
        market_category="highest",
        flash_target_side="BUY_NO",
    )
    assert ev_eval.evaluate(strategy=strat_wrong_cat, event=ev, truth=truth, forecast=[], book_hub=hub, now_ts=t0 + 10) == []

    strat_disabled_city = StrategyConfig(
        name="Flash",
        strategy_type="flash_dislocation",
        market_category="lowest",
        disabled_cities=["London"],
        flash_target_side="BUY_NO",
    )
    assert ev_eval.evaluate(strategy=strat_disabled_city, event=ev, truth=truth, forecast=[], book_hub=hub, now_ts=t0 + 10) == []

    strat_ok = StrategyConfig(
        name="Flash",
        strategy_type="flash_dislocation",
        market_category="lowest",
        order_size_mode="shares",
        order_shares=Decimal("12"),
        taker_order_type="FOK",
        min_price=Decimal("0.90"),
        max_price=Decimal("0.99"),
        min_net_ev_per_usdc=Decimal("0"),
        flash_target_side="BUY_NO",
    )
    intents = ev_eval.evaluate(strategy=strat_ok, event=ev, truth=truth, forecast=[], book_hub=hub, now_ts=t0 + 10)
    assert len(intents) == 1
    assert intents[0].order_kind == "MARKET_FOK"
    assert intents[0].shares == Decimal("12.00")
    assert intents[0].amount_usdc == Decimal("11.88")

    # _ask_history 2,000 cap and prune_tokens
    for i in range(2010):
        ev_eval._record_ask(f"tok_{i}", Decimal("0.50"), t0 + i, 5.0)
    assert len(ev_eval._ask_history) == 2000
    assert ev_eval.prune_tokens({"tok_2009"}) == 1999


# ---------------------------------------------------------------------------
# 4. Ledger & Replay P2 tests
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_ledger_p2_dust_pnl_sell_settlement_guard_and_today_spend(tmp_path: Path) -> None:
    ledger = AsyncLedger(db_path=tmp_path / "ledger_p2.db")
    await ledger.init()
    try:
        pos = OpenPositionView(
            position_id="pos_dust_1",
            city="London",
            station_local_date="2026-07-10",
            event_id="ev1",
            condition_id="c1",
            market_id="m1",
            market_question="10°C",
            bucket_label="10°C",
            token_id="tok_dust",
            counter_token_id="tok_dust_no",
            outcome="YES",
            shares=Decimal("0.005"),
            avg_entry_price=Decimal("0.80"),
            cost_basis_usdc=Decimal("0.0040"),
            neg_risk=True,
            tick_size=Decimal("0.01"),
            min_order_size=Decimal("5"),
            strategy_id="s1",
            opened_ts=1000.0,
        )
        await ledger.seed_open_position_for_test(pos)
        closed = await ledger.close_dust_positions(now_ts=1001.0)
        assert closed == 1
        acct = await ledger.get_account_summary()
        assert Decimal(acct["realized_pnl_usdc"]) == Decimal("-0.0040")
        pos_rows = await ledger.list_positions()
        dust_row = next(p for p in pos_rows if p["position_id"] == "pos_dust_1")
        assert Decimal(dust_row["realized_pnl_usdc"]) == Decimal("-0.0040")

        # Seed active position + BUY fill for spend query + open SELL order blocking settlement
        pos2 = OpenPositionView(
            position_id="pos_live_2",
            city="London",
            station_local_date="2026-07-10",
            event_id="ev1",
            condition_id="c2",
            market_id="m2",
            market_question="11°C",
            bucket_label="11°C",
            token_id="tok_live",
            counter_token_id="tok_live_no",
            outcome="YES",
            shares=Decimal("10"),
            avg_entry_price=Decimal("0.90"),
            cost_basis_usdc=Decimal("9.00"),
            neg_risk=True,
            tick_size=Decimal("0.01"),
            min_order_size=Decimal("5"),
            strategy_id="s1",
            opened_ts=1000.0,
        )
        await ledger.seed_open_position_for_test(pos2)

        buy_intent = OrderIntent(
            idempotency_key="buy_1",
            strategy_id="s2",
            strategy_type="tail_market_taker",
            city="London",
            station_local_date="2026-07-10",
            event_id="ev1",
            condition_id="c3",
            market_id="m3",
            market_question="12°C",
            bucket_label="12°C",
            token_id="tok_buy",
            counter_token_id="tok_buy_no",
            outcome="YES",
            side="BUY",
            order_kind="MARKET_IOC",
            limit_price=Decimal("0.95"),
            amount_usdc=Decimal("9.50"),
            shares=Decimal("10"),
            tick_size=Decimal("0.01"),
            min_order_size=Decimal("5"),
            neg_risk=True,
            post_only=False,
            reason="test",
            created_ts=2000.0,
        )
        res_buy = await ledger.reserve_and_create_intent(
            intent=buy_intent,
            order_hash="0xh_buy",
            chain_expiration_ts=0,
            local_deadline_ts=0.0,
            city_daily_cap=Decimal("100"),
            target_cap=Decimal("100"),
            allow_multi_strategy_same_side=False,
            wallet_cash_usdc=Decimal("100"),
            now_ts=2000.0,
        )
        assert res_buy.accepted and res_buy.order_id is not None
        await ledger.apply_fill(
            order_id=res_buy.order_id,
            cumulative_filled_shares=Decimal("10"),
            fill_price=Decimal("0.95"),
            fee_usdc=Decimal("0.05"),
            is_final=True,
            now_ts=2005.0,
        )
        assert await ledger.get_today_filled_spend_usdc(since_ts=2000.0) == Decimal("9.55")
        assert await ledger.get_today_filled_spend_usdc(since_ts=2010.0) == Decimal("0")

        # Open SELL order on tok_live blocks settlement
        sell_intent = OrderIntent(
            idempotency_key="sell_1",
            strategy_id="position_guardian",
            strategy_type="stoploss",
            city="London",
            station_local_date="2026-07-10",
            event_id="ev1",
            condition_id="c2",
            market_id="m2",
            market_question="11°C",
            bucket_label="11°C",
            token_id="tok_live",
            counter_token_id="tok_live_no",
            outcome="YES",
            side="SELL",
            order_kind="LIMIT_GTC",
            limit_price=Decimal("0.99"),
            amount_usdc=Decimal("9.90"),
            shares=Decimal("10"),
            tick_size=Decimal("0.01"),
            min_order_size=Decimal("5"),
            neg_risk=True,
            post_only=True,
            reason="test",
            position_id="pos_live_2",
            created_ts=2010.0,
        )
        res_sell = await ledger.reserve_and_create_intent(
            intent=sell_intent,
            order_hash="0xh_sell",
            chain_expiration_ts=0,
            local_deadline_ts=0.0,
            city_daily_cap=Decimal("100"),
            target_cap=Decimal("100"),
            allow_multi_strategy_same_side=True,
            wallet_cash_usdc=Decimal("100"),
            now_ts=2010.0,
        )
        assert res_sell.accepted and res_sell.order_id is not None
        assert (
            await ledger.settle_resolved_position(
                position_id="pos_live_2", winning_outcome="YES", now_ts=2020.0
            )
            is False
        )
        assert await ledger.cancel_order_atomic(order_id=res_sell.order_id, now_ts=2021.0) is True
        assert (
            await ledger.settle_resolved_position(
                position_id="pos_live_2", winning_outcome="YES", now_ts=2022.0
            )
            is True
        )
    finally:
        await ledger.close()


@pytest.mark.asyncio
async def test_replay_fok_sell_partial_buy_delta_and_resting_limit_sell(tmp_path: Path) -> None:
    # 1. MARKET_FOK SELL rejects partial bid depth
    hub = OrderBookHub()
    hub.register_pair("y1", "n1")
    hub.get_or_create("y1").apply_snapshot([(Decimal("0.80"), Decimal("4"))], [], ts=100.0)
    gw = SimulatedBookGateway(hub)
    fok_sell = OrderIntent(
        idempotency_key="fok_sell_1",
        strategy_id="s1",
        strategy_type="stoploss",
        city="London",
        station_local_date="2026-07-10",
        event_id="ev1",
        condition_id="c1",
        market_id="m1",
        market_question="q",
        bucket_label="10°C",
        token_id="y1",
        counter_token_id="n1",
        outcome="YES",
        side="SELL",
        order_kind="MARKET_FOK",
        limit_price=Decimal("0.75"),
        amount_usdc=Decimal("8.00"),
        shares=Decimal("10"),
        tick_size=Decimal("0.01"),
        min_order_size=Decimal("5"),
        neg_risk=True,
        post_only=False,
        reason="test",
        created_ts=100.0,
    )
    res_fok = await gw.submit_order(fok_sell, "0xh", intent=fok_sell, is_limit=False)
    assert res_fok.mapped_state == "FAILED_FINAL"

    # 2. _process_resting_orders uses delta (no double debit) and supports resting limit SELL
    harness = ReplayHarness(db_path=tmp_path / "replay_p2.db", initial_balance=Decimal("100"))
    await harness.ledger.init()
    try:
        harness.clock.set_ts(1000.0)
        harness.book_hub.register_pair("y_buy", "n_buy")
        harness.book_hub.get_or_create("y_buy").apply_snapshot(
            [], [(Decimal("0.90"), Decimal("20"))], ts=1000.0
        )

        # Partially filled resting BUY (4 of 10 shares already filled & debited)
        buy_intent = OrderIntent(
            idempotency_key="rest_buy",
            strategy_id="s1",
            strategy_type="tail_limit_maker",
            city="London",
            station_local_date="2026-07-10",
            event_id="ev1",
            condition_id="c1",
            market_id="m1",
            market_question="q",
            bucket_label="10°C",
            token_id="y_buy",
            counter_token_id="n_buy",
            outcome="YES",
            side="BUY",
            order_kind="LIMIT_GTC",
            limit_price=Decimal("0.90"),
            amount_usdc=Decimal("9.00"),
            shares=Decimal("10"),
            tick_size=Decimal("0.01"),
            min_order_size=Decimal("5"),
            neg_risk=True,
            post_only=True,
            reason="test",
            created_ts=1000.0,
        )
        res_b = await harness.ledger.reserve_and_create_intent(
            intent=buy_intent,
            order_hash="0xh_rb",
            chain_expiration_ts=0,
            local_deadline_ts=0.0,
            city_daily_cap=Decimal("100"),
            target_cap=Decimal("100"),
            allow_multi_strategy_same_side=False,
            wallet_cash_usdc=Decimal("100"),
            now_ts=1000.0,
        )
        assert res_b.accepted and res_b.order_id is not None
        await harness.ledger.mark_order_submitted(
            order_id=res_b.order_id, new_state="LIVE_OPEN", clob_order_id="c_rb", now_ts=1000.0
        )
        await harness.ledger.apply_fill(
            order_id=res_b.order_id,
            cumulative_filled_shares=Decimal("4"),
            fill_price=Decimal("0.90"),
            is_maker=True,
            is_final=False,
            now_ts=1001.0,
        )
        harness.virtual_cash_usdc -= Decimal("3.60")

        # Resting limit SELL on seeded position
        harness.book_hub.register_pair("y_sell", "n_sell")
        harness.book_hub.get_or_create("y_sell").apply_snapshot(
            [(Decimal("0.95"), Decimal("20"))], [], ts=1002.0
        )
        pos_sell = OpenPositionView(
            position_id="p_rs",
            city="London",
            station_local_date="2026-07-10",
            event_id="ev1",
            condition_id="c2",
            market_id="m2",
            market_question="q2",
            bucket_label="11°C",
            token_id="y_sell",
            counter_token_id="n_sell",
            outcome="YES",
            shares=Decimal("10"),
            avg_entry_price=Decimal("0.80"),
            cost_basis_usdc=Decimal("8.00"),
            neg_risk=True,
            tick_size=Decimal("0.01"),
            min_order_size=Decimal("5"),
            strategy_id="s1",
            opened_ts=900.0,
        )
        await harness.ledger.seed_open_position_for_test(pos_sell)
        sell_intent = OrderIntent(
            idempotency_key="rest_sell",
            strategy_id="s1",
            strategy_type="reflow",
            city="London",
            station_local_date="2026-07-10",
            event_id="ev1",
            condition_id="c2",
            market_id="m2",
            market_question="q2",
            bucket_label="11°C",
            token_id="y_sell",
            counter_token_id="n_sell",
            outcome="YES",
            side="SELL",
            order_kind="LIMIT_GTC",
            limit_price=Decimal("0.95"),
            amount_usdc=Decimal("9.50"),
            shares=Decimal("10"),
            tick_size=Decimal("0.01"),
            min_order_size=Decimal("5"),
            neg_risk=True,
            post_only=True,
            reason="test",
            position_id="p_rs",
            created_ts=1002.0,
        )
        res_s = await harness.ledger.reserve_and_create_intent(
            intent=sell_intent,
            order_hash="0xh_rs",
            chain_expiration_ts=0,
            local_deadline_ts=0.0,
            city_daily_cap=Decimal("100"),
            target_cap=Decimal("100"),
            allow_multi_strategy_same_side=True,
            wallet_cash_usdc=Decimal("100"),
            now_ts=1002.0,
        )
        assert res_s.accepted and res_s.order_id is not None
        await harness.ledger.mark_order_submitted(
            order_id=res_s.order_id, new_state="LIVE_OPEN", clob_order_id="c_rs", now_ts=1002.0
        )

        harness.clock.set_ts(1005.0)
        await harness._process_resting_orders({"m1": FeeSchedule(), "m2": FeeSchedule()})

        # Cash started at 100 - 3.60 = 96.40; remaining 6 BUY @ 0.90 = -5.40; 10 SELL @ 0.95 = +9.50 -> 100.50
        assert harness.virtual_cash_usdc == Decimal("100.50")
        assert await harness.ledger.list_open_positions() != []  # y_buy position now open
        s_ord = await harness.ledger.get_order(res_s.order_id)
        assert s_ord is not None and s_ord["state"] == "FILLED"
    finally:
        await harness.ledger.close()
