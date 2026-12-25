"""Polymarket Gamma API discovery, event parsing, and NOAA/METAR alignment gate."""

from __future__ import annotations

import json
import logging
import re
from datetime import date, datetime, timezone
from decimal import Decimal, InvalidOperation
from typing import Any, Literal

from ..domain.fees import FeeSchedule
from ..domain.models import MarketOutcomeSpec, WeatherEventSpec
from ..domain.oracle import MarketCategory
from ..domain.partition import (
    MarketBucketInput,
    validate_event_partition,
)
from ..domain.stations import SettlementRuleVerifier
from .http_factory import HttpClientFactory

logger = logging.getLogger("PolymarketGammaAdapter")

GAMMA_BASE_URL = "https://gamma-api.polymarket.com"

_CITY_TITLE_RE = re.compile(
    r"(?:highest|lowest)\s+temperature\s+in\s+(.+?)\s+on\s+",
    re.IGNORECASE,
)


def _safe_decimal(raw: Any, default: str = "0") -> Decimal:
    """Parse Decimal safely from raw Gamma fields, handling '', 'NaN', and None."""
    if raw is None:
        return Decimal(default)
    s = str(raw).strip()
    if not s:
        return Decimal(default)
    try:
        val = Decimal(s)
    except (InvalidOperation, ValueError):
        return Decimal(default)
    if not val.is_finite():
        return Decimal(default)
    return val


def _resolve_yes_no_indices(raw_outcomes: Any) -> tuple[int, int]:
    """Resolve (yes_idx, no_idx) from Gamma outcomes list, defaulting to (0, 1)."""
    outcomes = _parse_json_list(raw_outcomes)
    yes_idx: int | None = None
    no_idx: int | None = None
    for idx, item in enumerate(outcomes):
        label = str(item).strip().lower()
        if label == "yes" and yes_idx is None:
            yes_idx = idx
        elif label == "no" and no_idx is None:
            no_idx = idx
    if yes_idx is not None and no_idx is not None:
        return yes_idx, no_idx
    if yes_idx is not None and len(outcomes) >= 2:
        return yes_idx, (1 if yes_idx == 0 else 0)
    if no_idx is not None and len(outcomes) >= 2:
        return (1 if no_idx == 0 else 0), no_idx
    return 0, 1


def _parse_json_list(raw: Any) -> list[Any]:
    if isinstance(raw, list):
        return raw
    if isinstance(raw, str):
        try:
            parsed = json.loads(raw)
            return parsed if isinstance(parsed, list) else []
        except Exception:
            return []
    return []


def extract_city_from_title(title: str) -> str:
    m = _CITY_TITLE_RE.search(title or "")
    if m:
        return m.group(1).strip()
    return ""


def parse_target_date(event_raw: dict[str, Any], markets_raw: list[dict[str, Any]]) -> date:
    for m in markets_raw:
        iso = str(m.get("endDateIso") or "").strip()
        if len(iso) >= 10:
            try:
                return date.fromisoformat(iso[:10])
            except Exception:
                pass
    end_date = str(event_raw.get("endDate") or "").strip()
    if len(end_date) >= 10:
        try:
            return date.fromisoformat(end_date[:10])
        except Exception:
            pass
    return datetime.now(timezone.utc).date()


def parse_gamma_event(event_raw: dict[str, Any]) -> WeatherEventSpec | None:
    title = str(event_raw.get("title") or "")
    slug = str(event_raw.get("slug") or "")
    title_l = title.lower()
    slug_l = slug.lower()

    is_highest = "highest temperature in" in title_l or "highest-temperature-in-" in slug_l
    is_lowest = "lowest temperature in" in title_l or "lowest-temperature-in-" in slug_l
    if not (is_highest or is_lowest):
        return None

    category: MarketCategory = "lowest" if (is_lowest and not is_highest) else "highest"
    city_hint = extract_city_from_title(title)
    resolution_source = str(event_raw.get("resolutionSource") or "").strip()
    description = str(event_raw.get("description") or "").strip()

    raw_markets: list[dict[str, Any]] = [
        m for m in (event_raw.get("markets") or []) if isinstance(m, dict)
    ]
    if not raw_markets:
        return None

    if not resolution_source:
        resolution_source = str(raw_markets[0].get("resolutionSource") or "").strip()
    if not description:
        description = str(raw_markets[0].get("description") or "").strip()

    verification = SettlementRuleVerifier.verify(city_hint, resolution_source, description)
    default_unit = verification.station.unit if verification.station else "C"

    bucket_inputs: list[MarketBucketInput] = []
    raw_by_market_id: dict[str, dict[str, Any]] = {}
    tokens_by_market_id: dict[str, tuple[str, str]] = {}
    outcome_indices_by_market_id: dict[str, tuple[int, int]] = {}

    for m in raw_markets:
        try:
            m_id = str(m.get("id") or "")
            pos_ids = _parse_json_list(m.get("positionIds"))
            clob_ids = pos_ids if len(pos_ids) >= 2 else _parse_json_list(m.get("clobTokenIds"))
            yes_idx, no_idx = _resolve_yes_no_indices(m.get("outcomes"))
            if not m_id or max(yes_idx, no_idx) >= len(clob_ids):
                continue
            yes_tok = str(clob_ids[yes_idx])
            no_tok = str(clob_ids[no_idx])
            bucket_inputs.append(
                MarketBucketInput(
                    market_id=m_id,
                    question=str(m.get("question") or ""),
                    group_item_title=str(m.get("groupItemTitle") or ""),
                    yes_token_id=yes_tok,
                    no_token_id=no_tok,
                )
            )
            raw_by_market_id[m_id] = m
            tokens_by_market_id[m_id] = (yes_tok, no_tok)
            outcome_indices_by_market_id[m_id] = (yes_idx, no_idx)
        except Exception as e:
            logger.warning(f"[Gamma] Skipping malformed market in event {slug or '?'}: {e}")
            continue

    partition = validate_event_partition(bucket_inputs, default_unit=default_unit)
    outcomes: list[MarketOutcomeSpec] = []

    source_buckets = partition.buckets
    for b in source_buckets:
        m = raw_by_market_id[b.market_id]
        try:
            yes_tok, no_tok = tokens_by_market_id[b.market_id]
            yes_idx, no_idx = outcome_indices_by_market_id[b.market_id]
            prices = _parse_json_list(m.get("outcomePrices"))
            y_price = _safe_decimal(prices[yes_idx], "0") if yes_idx < len(prices) else Decimal("0")
            n_price = _safe_decimal(prices[no_idx], "0") if no_idx < len(prices) else Decimal("0")
            tick_size = _safe_decimal(m.get("orderPriceMinTickSize"), "0.01")
            if tick_size <= Decimal("0"):
                tick_size = Decimal("0.01")
            min_order_size = _safe_decimal(m.get("orderMinSize"), "5")
            if min_order_size <= Decimal("0"):
                min_order_size = Decimal("5")

            is_closed = bool(m.get("closed", False))
            uma_status = str(m.get("umaResolutionStatus") or "").strip().lower()
            yes_settled = y_price >= Decimal("0.99") and n_price <= Decimal("0.01")
            no_settled = n_price >= Decimal("0.99") and y_price <= Decimal("0.01")
            resolved = (uma_status == "resolved") or (
                is_closed
                and uma_status not in ("proposed", "disputed")
                and (yes_settled or no_settled)
            )
            win_out: Literal["YES", "NO"] | None = None
            if resolved and yes_settled:
                win_out = "YES"
            elif resolved and no_settled:
                win_out = "NO"

            try:
                fee_schedule = FeeSchedule.from_gamma_market(m)
            except Exception:
                fee_schedule = FeeSchedule()

            m_proto_ver = (
                "v2"
                if (
                    str(m.get("version") or event_raw.get("version") or "").strip().lower() == "v2"
                    or len(_parse_json_list(m.get("positionIds"))) >= 2
                )
                else "v1"
            )
            outcomes.append(
                MarketOutcomeSpec(
                    market_id=b.market_id,
                    condition_id=str(m.get("conditionId") or ""),
                    question=b.question,
                    group_item_title=b.group_item_title,
                    slug=str(m.get("slug") or ""),
                    yes_token_id=yes_tok,
                    no_token_id=no_tok,
                    bound=b.bound,
                    tick_size=tick_size,
                    min_order_size=min_order_size,
                    fee_schedule=fee_schedule,
                    gamma_yes_price=y_price,
                    gamma_no_price=n_price,
                    closed=is_closed,
                    accepting_orders=bool(m.get("acceptingOrders", True)),
                    resolved=resolved,
                    winning_outcome=win_out,
                    protocol_version=m_proto_ver,
                )
            )
        except Exception as e:
            logger.warning(f"[Gamma] Failed parsing market outcome {b.market_id}: {e}")
            continue

    ev_proto_ver = (
        "v2"
        if (
            str(event_raw.get("version") or "").strip().lower() == "v2"
            or any(o.protocol_version == "v2" for o in outcomes)
        )
        else "v1"
    )
    target_date = parse_target_date(event_raw, raw_markets)
    return WeatherEventSpec(
        event_id=str(event_raw.get("id") or slug),
        slug=slug,
        title=title,
        category=category,
        city_hint=city_hint,
        target_date=target_date,
        resolution_source=resolution_source,
        description=description,
        neg_risk=bool(event_raw.get("negRisk", False)),
        verification=verification,
        partition=partition,
        markets=tuple(outcomes),
        closed=bool(event_raw.get("closed", False)),
        liquidity=_safe_decimal(event_raw.get("liquidity"), "0"),
        volume=_safe_decimal(event_raw.get("volume"), "0"),
        protocol_version=ev_proto_ver,
    )


class PolymarketGammaAdapter:
    """Discovers active daily temperature events from Polymarket Gamma API."""

    def __init__(self, http_factory: HttpClientFactory):
        self._http = http_factory
        self.last_fetch_ok: bool = True
        self.last_fetch_all_ok: bool = True
        self.last_fetch_succeeded_endpoints: int = 0
        self.last_fetch_total_endpoints: int = 0

    async def fetch_events(self) -> list[WeatherEventSpec]:
        client = self._http.get("polymarket")
        endpoints = (
            f"{GAMMA_BASE_URL}/events?tag_slug=daily-temperature&closed=false&limit=200",
            f"{GAMMA_BASE_URL}/events?tag_slug=highest-temperature&closed=false&limit=200",
            f"{GAMMA_BASE_URL}/events?tag_slug=lowest-temperature&closed=false&limit=200",
            f"{GAMMA_BASE_URL}/events?tag_slug=weather&closed=false&limit=200",
        )
        seen_slugs: set[str] = set()
        specs: list[WeatherEventSpec] = []
        succeeded_endpoints = 0

        for url in endpoints:
            try:
                resp = await client.get(url, timeout=12.0)
                if resp.status_code != 200:
                    continue
                items = resp.json()
                if not isinstance(items, list):
                    continue
                succeeded_endpoints += 1
                for raw in items:
                    if not isinstance(raw, dict):
                        continue
                    try:
                        slug = str(raw.get("slug") or "")
                        if not slug or slug in seen_slugs:
                            continue
                        if raw.get("archived", False) or not raw.get("active", True):
                            continue
                        parsed = parse_gamma_event(raw)
                        if parsed is not None:
                            seen_slugs.add(slug)
                            specs.append(parsed)
                    except Exception as e:
                        logger.warning(f"[Gamma] Skipping malformed event ({raw.get('slug', '?')}): {e}")
                        continue
            except Exception as e:
                cause = f" (cause={e.__cause__!r})" if getattr(e, "__cause__", None) else ""
                logger.warning(f"[Gamma] Fetch failed ({url}): {type(e).__name__}: {e!r}{cause}")
        self.last_fetch_total_endpoints = len(endpoints)
        self.last_fetch_succeeded_endpoints = succeeded_endpoints
        self.last_fetch_ok = succeeded_endpoints > 0
        self.last_fetch_all_ok = succeeded_endpoints == len(endpoints)
        return specs

    async def fetch_event_by_id(self, event_id: str) -> WeatherEventSpec | None:
        """Fetch a single event (including closed/resolved ones) to settle open positions."""
        if not event_id:
            return None
        client = self._http.get("polymarket")
        try:
            resp = await client.get(f"{GAMMA_BASE_URL}/events/{event_id}", timeout=10.0)
            if resp.status_code == 200:
                raw = resp.json()
                if isinstance(raw, dict):
                    return parse_gamma_event(raw)
        except Exception as e:
            logger.debug(f"[Gamma] fetch_event_by_id({event_id}) failed: {e}")
        return None
