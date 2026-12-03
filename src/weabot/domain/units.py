"""Temperature unit conversions, meteorological rounding, and METAR RMK T-group parsing."""

from __future__ import annotations

import re
from dataclasses import dataclass
from decimal import ROUND_HALF_UP, Decimal
from typing import Literal

TempUnit = Literal["C", "F"]
PrecisionGrade = Literal["EXACT_C", "EXACT_T_GROUP_F", "QUANTIZED_F"]

_ONE = Decimal("1")
_NINE_FIFTHS = Decimal("9") / Decimal("5")
_THIRTY_TWO = Decimal("32")
_HALF = Decimal("0.5")

_T_GROUP_RE = re.compile(r"\bT([01])(\d{3})(?:([01])(\d{3}))?\b")
_MAX6_RE = re.compile(r"\b1([01])(\d{3})\b")
_MIN6_RE = re.compile(r"\b2([01])(\d{3})\b")


@dataclass(frozen=True)
class MetarRemarks:
    """Parsed high-precision remarks from a raw METAR/SPECI string."""

    is_speci: bool
    exact_temp_c: Decimal | None
    exact_dewpoint_c: Decimal | None
    six_hour_max_c: Decimal | None
    six_hour_min_c: Decimal | None


@dataclass(frozen=True)
class ObservationReading:
    """Normalized settlement observation with explicit precision bounds."""

    obs_ts: int
    temp_c: Decimal
    settlement_unit: TempUnit
    settlement_temp_int: int
    min_possible_settlement: int
    max_possible_settlement: int
    precision_grade: PrecisionGrade
    is_speci: bool
    raw_metar: str
    six_hour_max_settlement: int | None = None
    six_hour_min_settlement: int | None = None
    daily_max_settlement: int | None = None
    daily_min_settlement: int | None = None


def _decode_signed_tenths(sign_digit: str, digits: str) -> Decimal:
    val = Decimal(int(digits)) / Decimal("10")
    return -val if sign_digit == "1" else val


def parse_metar_remarks(raw_metar: str) -> MetarRemarks:
    """Parse METAR RMK T-group (0.1°C) and 6-hour max/min temperature groups."""
    raw = (raw_metar or "").strip().upper()
    is_speci = raw.startswith("SPECI")

    rmk_section = raw
    if " RMK " in raw:
        rmk_section = raw.split(" RMK ", 1)[1]

    exact_temp_c: Decimal | None = None
    exact_dew_c: Decimal | None = None
    t_match = _T_GROUP_RE.search(rmk_section)
    if t_match:
        exact_temp_c = _decode_signed_tenths(t_match.group(1), t_match.group(2))
        if t_match.group(3) and t_match.group(4):
            exact_dew_c = _decode_signed_tenths(t_match.group(3), t_match.group(4))

    max6_c: Decimal | None = None
    min6_c: Decimal | None = None
    if " RMK " in raw:
        m6 = _MAX6_RE.search(rmk_section)
        if m6:
            max6_c = _decode_signed_tenths(m6.group(1), m6.group(2))
        n6 = _MIN6_RE.search(rmk_section)
        if n6:
            min6_c = _decode_signed_tenths(n6.group(1), n6.group(2))

    return MetarRemarks(
        is_speci=is_speci,
        exact_temp_c=exact_temp_c,
        exact_dewpoint_c=exact_dew_c,
        six_hour_max_c=max6_c,
        six_hour_min_c=min6_c,
    )


def round_half_up_int(val: Decimal) -> int:
    """Standard meteorological half-up rounding to whole integer (avoids Python banker's round)."""
    return int(val.quantize(_ONE, rounding=ROUND_HALF_UP))


def c_to_f_exact(c: Decimal) -> Decimal:
    return (c * _NINE_FIFTHS) + _THIRTY_TWO


def f_to_c_exact(f: Decimal) -> Decimal:
    return (f - _THIRTY_TWO) * Decimal("5") / Decimal("9")


def c_to_settlement_int(c: Decimal, unit: TempUnit) -> int:
    if unit == "C":
        return round_half_up_int(c)
    return round_half_up_int(c_to_f_exact(c))


def build_observation_reading(
    *,
    obs_ts: int,
    reported_temp_c: Decimal,
    settlement_unit: TempUnit,
    raw_metar: str = "",
    nws_exact_temp_c: Decimal | None = None,
    daily_max_settlement: int | None = None,
    daily_min_settlement: int | None = None,
) -> ObservationReading:
    """Build a normalized reading with exact T-group/NWS precision or quantization bounds."""
    remarks = parse_metar_remarks(raw_metar)
    precise_c = (
        remarks.exact_temp_c
        if remarks.exact_temp_c is not None
        else nws_exact_temp_c
    )

    if settlement_unit == "C":
        eff_c = precise_c if precise_c is not None else reported_temp_c
        whole_c = round_half_up_int(eff_c)
        max6 = (
            round_half_up_int(remarks.six_hour_max_c)
            if remarks.six_hour_max_c is not None
            else None
        )
        min6 = (
            round_half_up_int(remarks.six_hour_min_c)
            if remarks.six_hour_min_c is not None
            else None
        )
        return ObservationReading(
            obs_ts=obs_ts,
            temp_c=eff_c,
            settlement_unit="C",
            settlement_temp_int=whole_c,
            min_possible_settlement=whole_c,
            max_possible_settlement=whole_c,
            precision_grade="EXACT_C",
            is_speci=remarks.is_speci,
            raw_metar=raw_metar,
            six_hour_max_settlement=max6,
            six_hour_min_settlement=min6,
            daily_max_settlement=daily_max_settlement,
            daily_min_settlement=daily_min_settlement,
        )

    # Fahrenheit (US ASOS)
    if precise_c is not None:
        whole_f = round_half_up_int(c_to_f_exact(precise_c))
        max6_f = (
            round_half_up_int(c_to_f_exact(remarks.six_hour_max_c))
            if remarks.six_hour_max_c is not None
            else None
        )
        min6_f = (
            round_half_up_int(c_to_f_exact(remarks.six_hour_min_c))
            if remarks.six_hour_min_c is not None
            else None
        )
        return ObservationReading(
            obs_ts=obs_ts,
            temp_c=precise_c,
            settlement_unit="F",
            settlement_temp_int=whole_f,
            min_possible_settlement=whole_f,
            max_possible_settlement=whole_f,
            precision_grade="EXACT_T_GROUP_F",
            is_speci=remarks.is_speci,
            raw_metar=raw_metar,
            six_hour_max_settlement=max6_f,
            six_hour_min_settlement=min6_f,
            daily_max_settlement=daily_max_settlement,
            daily_min_settlement=daily_min_settlement,
        )

    # Quantized whole-°C fallback: underlying °C lies in [reported_temp_c - 0.5, reported_temp_c + 0.5]
    nominal_f = round_half_up_int(c_to_f_exact(reported_temp_c))
    lo_f = round_half_up_int(c_to_f_exact(reported_temp_c - _HALF))
    hi_f = round_half_up_int(c_to_f_exact(reported_temp_c + _HALF))
    return ObservationReading(
        obs_ts=obs_ts,
        temp_c=reported_temp_c,
        settlement_unit="F",
        settlement_temp_int=nominal_f,
        min_possible_settlement=lo_f,
        max_possible_settlement=hi_f,
        precision_grade="QUANTIZED_F",
        is_speci=remarks.is_speci,
        raw_metar=raw_metar,
        daily_max_settlement=daily_max_settlement,
        daily_min_settlement=daily_min_settlement,
    )
