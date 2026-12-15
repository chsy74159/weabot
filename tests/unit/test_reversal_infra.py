"""Unit tests for high-temp reversal backend infrastructure fixes."""

from __future__ import annotations

from datetime import date, datetime, timezone
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest
from eth_account import Account
from pydantic import SecretStr, ValidationError

from weabot.adapters.noaa_metar import NoaaMetarAdapter, parse_awc_metar_items
from weabot.api.schemas import CityConfigUpdateRequest
from weabot.config import CityOverride, EnvSettings, RuntimeConfigStore
from weabot.domain.clock import VirtualClock
from weabot.domain.fees import FeeSchedule
from weabot.domain.models import MarketOutcomeSpec, WeatherEventSpec
from weabot.domain.partition import MarketBucketInput, validate_event_partition
from weabot.domain.stations import (
    SettlementRuleVerifier,
    is_wind_in_sectors,
    resolve_station,
)
from weabot.engine.coordinator import TradingCoordinator
from weabot.persistence.ledger import AsyncLedger
from weabot.persistence.strategy_store import StrategyStore
from weabot.strategies.models import StrategyConfig


def _make_coord(tmp_path: Path, now_ts: float) -> tuple[TradingCoordinator, AsyncLedger, StrategyStore]:
    pk = Account.create().key.to_0x_hex()
    data_dir = tmp_path / "data"
    env = EnvSettings(
        _env_file=None,
        HOST="127.0.0.1",
        POLYMARKET_PRIVATE_KEY=SecretStr(pk),
        WEABOT_DATA_DIR=data_dir,
        WEABOT_LOG_DIR=tmp_path / "logs",
    )
    rt = RuntimeConfigStore(data_dir / "runtime_config.json")
    ss = StrategyStore(data_dir / "strategies.db")
    ld = AsyncLedger(db_path=data_dir / "live.db")
    coord = TradingCoordinator(
        env=env,
        runtime_store=rt,
        strategy_store=ss,
        ledger=ld,
        clock=VirtualClock(now_ts),
    )
    return coord, ld, ss


# ---------------------------------------------------------------------------
# 1. Paired foehn sector override validation
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("model_cls", [CityOverride, CityConfigUpdateRequest])
def test_foehn_sector_pair_validation(model_cls: type[CityOverride] | type[CityConfigUpdateRequest]) -> None:
    expected_msg = (
        "foehn_sector_start_deg and foehn_sector_end_deg must both be provided or both omitted"
    )

    # Both omitted -> valid
    m_none = model_cls()
    assert m_none.foehn_sector_start_deg is None
    assert m_none.foehn_sector_end_deg is None

    # Both provided (including 0 and 360 and wrap-around) -> valid
    m_full = model_cls(foehn_sector_start_deg=0, foehn_sector_end_deg=360)
    assert m_full.foehn_sector_start_deg == 0
    assert m_full.foehn_sector_end_deg == 360

    m_wrap = model_cls(foehn_sector_start_deg=315, foehn_sector_end_deg=45)
    assert m_wrap.foehn_sector_start_deg == 315
    assert m_wrap.foehn_sector_end_deg == 45

    # Only start provided (including 0) -> invalid
    with pytest.raises(ValidationError, match=expected_msg):
        model_cls(foehn_sector_start_deg=0)

    with pytest.raises(ValidationError, match=expected_msg):
        model_cls(foehn_sector_start_deg=180, foehn_sector_end_deg=None)

    # Only end provided (including 0) -> invalid
    with pytest.raises(ValidationError, match=expected_msg):
        model_cls(foehn_sector_end_deg=0)

    with pytest.raises(ValidationError, match=expected_msg):
        model_cls(foehn_sector_start_deg=None, foehn_sector_end_deg=90)


# ---------------------------------------------------------------------------
# 2. Full-circle & wrap-around sector matching in is_wind_in_sectors
# ---------------------------------------------------------------------------


def test_is_wind_in_sectors_full_circle_and_wrap() -> None:
    # Full circle (0, 360) matches every wind direction, but not None
    assert is_wind_in_sectors(None, ((0, 360),)) is False
    for deg in (0, 1, 45, 90, 180, 270, 359, 360):
        assert is_wind_in_sectors(deg, ((0, 360),)) is True

    # Wrap to 360: (270, 360) matches [270, 359] and 0/360, rejects (1..269)
    for deg in (270, 315, 359, 0, 360):
        assert is_wind_in_sectors(deg, ((270, 360),)) is True
    for deg in (1, 90, 180, 269):
        assert is_wind_in_sectors(deg, ((270, 360),)) is False

    # Wrap across North: (315, 45)
    for deg in (315, 340, 359, 0, 15, 45):
        assert is_wind_in_sectors(deg, ((315, 45),)) is True
    for deg in (46, 120, 180, 314):
        assert is_wind_in_sectors(deg, ((315, 45),)) is False


# ---------------------------------------------------------------------------
# 3. Relaxed rev_floor WS subscription clamp in TradingCoordinator
# ---------------------------------------------------------------------------


def test_priority_ws_tokens_respects_low_reversal_consensus_min_bid(tmp_path: Path) -> None:
    now_ts = datetime(2026, 7, 10, 14, 0, tzinfo=timezone.utc).timestamp()
    coord, _, _ = _make_coord(tmp_path, now_ts)

    st = resolve_station("London")
    assert st is not None
    ver = SettlementRuleVerifier.verify("London", st.resolution_url)
    part = validate_event_partition(
        [
            MarketBucketInput("m1", "20°C or below", "20°C or below", "y20", "n20"),
            MarketBucketInput("m2", "21°C", "21°C", "y21", "n21"),
            MarketBucketInput("m3", "22°C", "22°C", "y22", "n22"),
            MarketBucketInput("m4", "23°C or higher", "23°C or higher", "y23", "n23"),
        ],
        default_unit="C",
    )
    prices = {
        "m1": Decimal("0.30"),
        "m2": Decimal("0.50"),  # >= 0.45 (0.55 - 0.10), would fail old 0.65 clamp
        "m3": Decimal("0.15"),
        "m4": Decimal("0.05"),
    }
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
            gamma_yes_price=prices[b.market_id],
        )
        for b in part.buckets
    )
    ev = WeatherEventSpec(
        event_id="ev_lon_rev",
        slug="ev_lon_rev",
        title="Highest temperature in London on July 10?",
        category="highest",
        city_hint="London",
        target_date=date(2026, 7, 10),
        resolution_source=st.resolution_url,
        description="",
        neg_risk=True,
        verification=ver,
        partition=part,
        markets=markets,
    )

    strat = StrategyConfig(
        name="Low Consensus Reversal",
        strategy_type="high_temp_reversal",
        enabled=True,
        market_category="highest",
        reversal_consensus_min_bid=Decimal("0.55"),
        reversal_consensus_max_bid=Decimal("0.96"),
    )

    tokens = coord._compute_priority_ws_tokens(
        open_positions=[],
        open_orders=[],
        strategies=[strat],
        settings=coord.runtime_store.settings,
        now_ts=now_ts,
        events=[ev],
    )

    # m2 qualifies (0.50 >= 0.45) and pulls in m3 as next ladder bucket; m1/m4 stay unsubscribed
    assert "y21" in tokens
    assert "n21" in tokens
    assert "y22" in tokens
    assert "n22" in tokens
    assert "y20" not in tokens
    assert "y23" not in tokens


# ---------------------------------------------------------------------------
# 4. Calm wind direction fallback fix (AWC & NWS)
# ---------------------------------------------------------------------------


def test_parse_awc_metar_calm_wind_fallback_sets_wind_dir_none() -> None:
    milan = resolve_station("Milan")
    assert milan is not None
    obs_ts = int(datetime(2026, 7, 10, 12, 0, tzinfo=timezone.utc).timestamp())

    items = [
        {
            "icaoId": "LIMC",
            "temp": 28,
            "dewp": 14,
            "wdir": 0,
            "wspd": 0,
            "obsTime": obs_ts,
            "rawOb": "",  # missing raw METAR triggers fallback fields
        },
        {
            "icaoId": "LIMC",
            "temp": 28,
            "dewp": 14,
            "wdir": 360,
            "wspd": 0,
            "obsTime": obs_ts + 600,
            "rawOb": "",
        },
        {
            "icaoId": "LIMC",
            "temp": 29,
            "dewp": 12,
            "wdir": 0,
            "wspd": 8,
            "obsTime": obs_ts + 1200,
            "rawOb": "",
        },
    ]

    readings = parse_awc_metar_items(items, milan)
    assert len(readings) == 3

    calm_0, calm_360, north_wind = readings
    assert calm_0.wind_speed_kmh == Decimal("0.0")
    assert calm_0.wind_dir_deg is None
    assert is_wind_in_sectors(calm_0.wind_dir_deg, milan.foehn_wind_sectors) is False

    assert calm_360.wind_speed_kmh == Decimal("0.0")
    assert calm_360.wind_dir_deg is None

    assert north_wind.wind_dir_deg == 0
    assert is_wind_in_sectors(north_wind.wind_dir_deg, milan.foehn_wind_sectors) is True


@pytest.mark.asyncio
async def test_nws_exact_calm_wind_fallback_sets_wind_dir_none() -> None:
    nyc = resolve_station("New York")
    assert nyc is not None
    obs_dt = datetime(2026, 7, 10, 16, 51, tzinfo=timezone.utc)
    obs_ts = int(obs_dt.timestamp())

    class _FakeResp:
        def __init__(self, payload: dict[str, Any]) -> None:
            self.status_code = 200
            self._payload = payload

        def json(self) -> dict[str, Any]:
            return self._payload

    class _FakeClient:
        def __init__(self, payload: dict[str, Any]) -> None:
            self._payload = payload

        async def get(self, *args: Any, **kwargs: Any) -> _FakeResp:
            return _FakeResp(self._payload)

    class _FakeHttpFactory:
        def __init__(self, payload: dict[str, Any]) -> None:
            self._client = _FakeClient(payload)

        def get(self, _route: str) -> _FakeClient:
            return self._client

    calm_payload = {
        "properties": {
            "timestamp": obs_dt.isoformat(),
            "temperature": {"value": 28.3, "unitCode": "wmoUnit:degC"},
            "dewpoint": {"value": 15.0, "unitCode": "wmoUnit:degC"},
            "windDirection": {"value": 0, "unitCode": "wmoUnit:degree_(angle)"},
            "windSpeed": {"value": 0, "unitCode": "wmoUnit:km_h-1"},
            "windGust": {"value": None, "unitCode": "wmoUnit:km_h-1"},
            "rawMessage": "",
        }
    }
    adapter_calm = NoaaMetarAdapter(_FakeHttpFactory(calm_payload))  # type: ignore[arg-type]
    r_calm = await adapter_calm._try_fetch_nws_exact(nyc, obs_ts)
    assert r_calm is not None
    assert r_calm.wind_speed_kmh == Decimal("0.0")
    assert r_calm.wind_dir_deg is None

    north_payload = {
        "properties": {
            "timestamp": obs_dt.isoformat(),
            "temperature": {"value": 28.3, "unitCode": "wmoUnit:degC"},
            "dewpoint": {"value": 15.0, "unitCode": "wmoUnit:degC"},
            "windDirection": {"value": 0, "unitCode": "wmoUnit:degree_(angle)"},
            "windSpeed": {"value": 12.0, "unitCode": "wmoUnit:km_h-1"},
            "windGust": {"value": None, "unitCode": "wmoUnit:km_h-1"},
            "rawMessage": "",
        }
    }
    adapter_north = NoaaMetarAdapter(_FakeHttpFactory(north_payload))  # type: ignore[arg-type]
    r_north = await adapter_north._try_fetch_nws_exact(nyc, obs_ts)
    assert r_north is not None
    assert r_north.wind_dir_deg == 0


# ---------------------------------------------------------------------------
# 5. has_onshore_sectors exposed on station view
# ---------------------------------------------------------------------------


def test_stations_view_exposes_has_onshore_sectors(tmp_path: Path) -> None:
    now_ts = datetime(2026, 7, 10, 14, 0, tzinfo=timezone.utc).timestamp()
    coord, _, _ = _make_coord(tmp_path, now_ts)

    nyc_views = coord.get_stations_view(city="New York")
    assert len(nyc_views) == 1
    assert nyc_views[0]["has_onshore_sectors"] is True
    assert nyc_views[0]["is_coastal_default"] is True

    denver_views = coord.get_stations_view(city="Denver")
    assert len(denver_views) == 1
    assert denver_views[0]["has_onshore_sectors"] is False
    assert denver_views[0]["is_coastal_default"] is False
