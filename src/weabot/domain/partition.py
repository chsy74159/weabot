"""Joint event-level temperature bucket parser and integer partition validator."""

from __future__ import annotations

import re
from dataclasses import dataclass
from decimal import Decimal
from typing import Literal, Sequence

from .units import TempUnit

BucketKind = Literal["BELOW", "EXACT", "RANGE", "ABOVE"]

_UNIT_PAT = r"(?:°\s*([CF])|deg(?:rees?)?\s*([CF])|([CF])\b)"
_BELOW_RE = re.compile(
    rf"(-?\d+)\s*{_UNIT_PAT}?\s*(?:or\s+(?:below|lower|less)|and\s+below)",
    re.IGNORECASE,
)
_PREFIX_BELOW_RE = re.compile(
    rf"(?:<=|below|under)\s*(-?\d+)\s*{_UNIT_PAT}",
    re.IGNORECASE,
)
_ABOVE_RE = re.compile(
    rf"(-?\d+)\s*{_UNIT_PAT}?\s*(?:or\s+(?:above|higher|more)|and\s+(?:above|higher)|\+)",
    re.IGNORECASE,
)
_PREFIX_ABOVE_RE = re.compile(
    rf"(?:>=|above|over)\s*(-?\d+)\s*{_UNIT_PAT}",
    re.IGNORECASE,
)
_BETWEEN_RE = re.compile(
    rf"between\s+(-?\d+)\s*(?:{_UNIT_PAT})?\s+(?:and|to|-)\s+(-?\d+)\s*{_UNIT_PAT}?",
    re.IGNORECASE,
)
_RANGE_RE = re.compile(
    rf"(-?\d+)\s*(?:{_UNIT_PAT})?\s*(?:-|–|—|to)\s*(-?\d+)\s*{_UNIT_PAT}?",
    re.IGNORECASE,
)
# Requires explicit unit marker so dates like "May 29" are never matched as temperatures.
_SINGLE_WITH_UNIT_RE = re.compile(
    r"(-?\d+)\s*(?:°\s*([CF])|deg(?:rees?)?\s*([CF])|([CF])\b)",
    re.IGNORECASE,
)
_PLAIN_INT_RE = re.compile(r"^\s*(-?\d+)\s*$")


@dataclass(frozen=True)
class BucketBound:
    """Inclusive integer settlement interval for a Polymarket temperature bucket."""

    kind: BucketKind
    lo_int: int | None
    hi_int: int | None
    unit: TempUnit

    def contains(self, temp_int: int) -> bool:
        if self.lo_int is not None and temp_int < self.lo_int:
            return False
        if self.hi_int is not None and temp_int > self.hi_int:
            return False
        return True

    @property
    def sort_key(self) -> tuple[int, int]:
        lo = self.lo_int if self.lo_int is not None else -10**9
        hi = self.hi_int if self.hi_int is not None else 10**9
        return (lo, hi)

    @property
    def label(self) -> str:
        sym = f"°{self.unit}"
        if self.kind == "BELOW" and self.hi_int is not None:
            return f"{self.hi_int}{sym} or below"
        if self.kind == "ABOVE" and self.lo_int is not None:
            return f"{self.lo_int}{sym} or higher"
        if self.kind == "RANGE" and self.lo_int is not None and self.hi_int is not None:
            return f"{self.lo_int}-{self.hi_int}{sym}"
        if self.lo_int is not None:
            return f"{self.lo_int}{sym}"
        return "unknown"


@dataclass(frozen=True)
class MarketBucketInput:
    market_id: str
    question: str
    group_item_title: str
    yes_token_id: str
    no_token_id: str


@dataclass(frozen=True)
class ParsedBucket:
    market_id: str
    question: str
    group_item_title: str
    yes_token_id: str
    no_token_id: str
    bound: BucketBound


@dataclass(frozen=True)
class PartitionValidation:
    is_valid: bool
    reason: str
    unit: TempUnit | None
    buckets: tuple[ParsedBucket, ...]


def _pick_unit(*groups: str | None, fallback: TempUnit) -> TempUnit:
    for g in groups:
        if g and g.upper() in ("C", "F"):
            return g.upper()  # type: ignore[return-value]
    return fallback


def _has_explicit_unit(*groups: str | None) -> bool:
    return any(g and g.upper() in ("C", "F") for g in groups)


def _match_range_bound(
    pattern: re.Pattern[str],
    text: str,
    *,
    default_unit: TempUnit,
    require_explicit_unit: bool,
) -> BucketBound | None:
    for m in pattern.finditer(text):
        unit_groups = (
            m.group(2),
            m.group(3),
            m.group(4),
            m.group(6),
            m.group(7),
            m.group(8),
        )
        if require_explicit_unit and not _has_explicit_unit(*unit_groups):
            continue
        v1 = int(m.group(1))
        v2 = int(m.group(5))
        unit = _pick_unit(*unit_groups, fallback=default_unit)
        lo, hi = min(v1, v2), max(v1, v2)
        return BucketBound(kind="RANGE", lo_int=lo, hi_int=hi, unit=unit)
    return None


def parse_bucket_text(
    text: str,
    *,
    default_unit: TempUnit = "C",
    require_explicit_unit_for_single: bool = False,
) -> BucketBound | None:
    s = (text or "").strip()
    if not s:
        return None

    bound = _match_range_bound(
        _BETWEEN_RE,
        s,
        default_unit=default_unit,
        require_explicit_unit=require_explicit_unit_for_single,
    )
    if bound is not None:
        return bound

    m = _BELOW_RE.search(s)
    if m:
        val = int(m.group(1))
        unit = _pick_unit(m.group(2), m.group(3), m.group(4), fallback=default_unit)
        return BucketBound(kind="BELOW", lo_int=None, hi_int=val, unit=unit)

    m = _PREFIX_BELOW_RE.search(s)
    if m:
        val = int(m.group(1))
        unit = _pick_unit(m.group(2), m.group(3), m.group(4), fallback=default_unit)
        return BucketBound(kind="BELOW", lo_int=None, hi_int=val, unit=unit)

    m = _ABOVE_RE.search(s)
    if m:
        val = int(m.group(1))
        unit = _pick_unit(m.group(2), m.group(3), m.group(4), fallback=default_unit)
        return BucketBound(kind="ABOVE", lo_int=val, hi_int=None, unit=unit)

    m = _PREFIX_ABOVE_RE.search(s)
    if m:
        val = int(m.group(1))
        unit = _pick_unit(m.group(2), m.group(3), m.group(4), fallback=default_unit)
        return BucketBound(kind="ABOVE", lo_int=val, hi_int=None, unit=unit)

    bound = _match_range_bound(
        _RANGE_RE,
        s,
        default_unit=default_unit,
        require_explicit_unit=require_explicit_unit_for_single,
    )
    if bound is not None:
        return bound

    m = _SINGLE_WITH_UNIT_RE.search(s)
    if m:
        val = int(m.group(1))
        unit = _pick_unit(m.group(2), m.group(3), m.group(4), fallback=default_unit)
        return BucketBound(kind="EXACT", lo_int=val, hi_int=val, unit=unit)

    if not require_explicit_unit_for_single:
        m = _PLAIN_INT_RE.match(s)
        if m:
            val = int(m.group(1))
            return BucketBound(kind="EXACT", lo_int=val, hi_int=val, unit=default_unit)

    return None


def parse_bucket_bound(
    group_item_title: str,
    question: str = "",
    *,
    default_unit: TempUnit = "C",
) -> BucketBound | None:
    """Parse groupItemTitle first; fallback to question ONLY with unit anchor."""
    if group_item_title and group_item_title.strip():
        bound = parse_bucket_text(
            group_item_title,
            default_unit=default_unit,
            require_explicit_unit_for_single=False,
        )
        if bound is not None:
            return bound

    if question and question.strip():
        return parse_bucket_text(
            question,
            default_unit=default_unit,
            require_explicit_unit_for_single=True,
        )
    return None


def validate_event_partition(
    markets: Sequence[MarketBucketInput],
    *,
    default_unit: TempUnit = "C",
) -> PartitionValidation:
    """Parse and validate that all markets in an event form a complete integer partition of Z."""
    if len(markets) < 2:
        return PartitionValidation(
            is_valid=False,
            reason=f"Expected at least 2 buckets in temperature ladder, got {len(markets)}",
            unit=None,
            buckets=(),
        )

    parsed: list[ParsedBucket] = []
    for m in markets:
        bound = parse_bucket_bound(
            m.group_item_title,
            m.question,
            default_unit=default_unit,
        )
        if bound is None:
            return PartitionValidation(
                is_valid=False,
                reason=f"Failed to parse bucket bound for market {m.market_id} ({m.group_item_title or m.question})",
                unit=None,
                buckets=(),
            )
        parsed.append(
            ParsedBucket(
                market_id=m.market_id,
                question=m.question,
                group_item_title=m.group_item_title,
                yes_token_id=m.yes_token_id,
                no_token_id=m.no_token_id,
                bound=bound,
            )
        )

    units = {b.bound.unit for b in parsed}
    if len(units) != 1:
        return PartitionValidation(
            is_valid=False,
            reason=f"Mixed temperature units in event partition: {sorted(units)}",
            unit=None,
            buckets=(),
        )
    unit = next(iter(units))

    ordered = sorted(parsed, key=lambda b: b.bound.sort_key)

    first = ordered[0].bound
    last = ordered[-1].bound
    if first.lo_int is not None or first.hi_int is None:
        return PartitionValidation(
            is_valid=False,
            reason=f"Lowest bucket must be open-bottom (BELOW), got {first.label}",
            unit=unit,
            buckets=tuple(ordered),
        )
    if last.hi_int is not None or last.lo_int is None:
        return PartitionValidation(
            is_valid=False,
            reason=f"Highest bucket must be open-top (ABOVE), got {last.label}",
            unit=unit,
            buckets=tuple(ordered),
        )

    for prev, curr in zip(ordered, ordered[1:], strict=False):
        if prev.bound.hi_int is None or curr.bound.lo_int is None:
            return PartitionValidation(
                is_valid=False,
                reason=f"Open-ended bucket found in interior: {prev.bound.label} -> {curr.bound.label}",
                unit=unit,
                buckets=tuple(ordered),
            )
        if curr.bound.lo_int != prev.bound.hi_int + 1:
            kind = "overlap" if curr.bound.lo_int <= prev.bound.hi_int else "gap"
            return PartitionValidation(
                is_valid=False,
                reason=(
                    f"Partition {kind} between {prev.bound.label} "
                    f"and {curr.bound.label}"
                ),
                unit=unit,
                buckets=tuple(ordered),
            )

    return PartitionValidation(
        is_valid=True,
        reason="Complete contiguous integer partition",
        unit=unit,
        buckets=tuple(ordered),
    )


def validate_probability_sum(
    mid_prices: Sequence[Decimal],
    *,
    min_sum: Decimal = Decimal("0.88"),
    max_sum: Decimal = Decimal("1.12"),
) -> bool:
    """Sanity check that YES mid-prices across a complete partition roughly sum to 1."""
    if not mid_prices:
        return False
    total = sum(mid_prices, Decimal("0"))
    return min_sum <= total <= max_sum
