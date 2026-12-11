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
_MAX6_RE = re.compile(r"(?:^|\s)1([01])(\d{3})(?=\s|$)")
_MIN6_RE = re.compile(r"(?:^|\s)2([01])(\d{3})(?=\s|$)")
_RMK_NON_6H_TEMP_RE = re.compile(
    r"\bPK WND \S+"
    r"|\bWSHFT \S+"
    r"|\bSLP\S+"
    r"|\bVIS \S+"
    r"|\bPRES\S+"
    r"|\bT[01]\d{3}(?:[01]\d{3})?\b"
    r"|\b[67]\d{4}\b"
    r"|\b4[01]\d{3}[01]\d{3}\b"
)
_MIN_VALID_TEMP_C = Decimal("-80")
_MAX_VALID_TEMP_C = Decimal("70")
_TEMP_6H_TOLERANCE_C = Decimal("0.2")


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


def _extract_valid_6h_temp(
    pattern: re.Pattern[str],
    cleaned_rmk: str,
    *,
    exact_temp_c: Decimal | None,
    is_max: bool,
) -> Decimal | None:
    """Extract and physically validate a 6-hour max/min temperature group from cleaned RMK text."""
    for match in pattern.finditer(cleaned_rmk):
        val = _decode_signed_tenths(match.group(1), match.group(2))
        if val < _MIN_VALID_TEMP_C or val > _MAX_VALID_TEMP_C:
            continue
        if exact_temp_c is not None:
            if is_max and val < exact_temp_c - _TEMP_6H_TOLERANCE_C:
                continue
            if not is_max and val > exact_temp_c + _TEMP_6H_TOLERANCE_C:
                continue
        return val
    return None


def parse_metar_remarks(raw_metar: str) -> MetarRemarks:
    """Parse METAR RMK T-group (0.1°C) and 6-hour max/min temperature groups."""
    raw = (raw_metar or "").strip().upper()
    is_speci = raw.startswith("SPECI")

    has_rmk = " RMK " in raw
    rmk_section = raw.split(" RMK ", 1)[1] if has_rmk else raw

    exact_temp_c: Decimal | None = None
    exact_dew_c: Decimal | None = None
    t_match = _T_GROUP_RE.search(rmk_section)
    if t_match:
        exact_temp_c = _decode_signed_tenths(t_match.group(1), t_match.group(2))
        if t_match.group(3) and t_match.group(4):
            exact_dew_c = _decode_signed_tenths(t_match.group(3), t_match.group(4))

    max6_c: Decimal | None = None
    min6_c: Decimal | None = None
    if has_rmk:
        cleaned_rmk = _RMK_NON_6H_TEMP_RE.sub(" ", rmk_section)
        max6_c = _extract_valid_6h_temp(
            _MAX6_RE, cleaned_rmk, exact_temp_c=exact_temp_c, is_max=True
        )
        min6_c = _extract_valid_6h_temp(
            _MIN6_RE, cleaned_rmk, exact_temp_c=exact_temp_c, is_max=False
        )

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
    valid_nws_c = (
        nws_exact_temp_c
        if nws_exact_temp_c is not None
        and nws_exact_temp_c.is_finite()
        and nws_exact_temp_c != nws_exact_temp_c.to_integral_value()
        else None
    )
    precise_c = (
        remarks.exact_temp_c
        if remarks.exact_temp_c is not None
        else valid_nws_c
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
    if precise_c is not None:
        whole_f = round_half_up_int(c_to_f_exact(precise_c))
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
        six_hour_max_settlement=max6_f,
        six_hour_min_settlement=min6_f,
        daily_max_settlement=daily_max_settlement,
        daily_min_settlement=daily_min_settlement,
    )
