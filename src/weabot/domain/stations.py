"""Verified Polymarket settlement station registry and NOAA/METAR oracle verifier."""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Literal, Sequence
from urllib.parse import parse_qs, urlparse

from .units import TempUnit

OracleSourceType = Literal["NOAA_METAR", "WUNDERGROUND", "HKO", "UNKNOWN"]
Tradability = Literal[
    "TRADABLE_NOAA_METAR",
    "TRADABLE_WUNDERGROUND",
    "TRADABLE_HKO",
    "TRADABLE_CITY",
    "OBSERVE_ONLY",
]
ScheduleType = Literal["US_ASOS", "GLOBAL_ICAO", "OTHER"]

_WU_HOST_RE = re.compile(r"wunderground\.com", re.IGNORECASE)
_WU_URL_RE = re.compile(r"(?:https?://)?(?:www\.)?wunderground\.com/\S+", re.IGNORECASE)
_HKO_HOST_RE = re.compile(r"(?:weather|hko)\.gov\.hk", re.IGNORECASE)
_NOAA_WRH_SITE_RE = re.compile(r"weather\.gov/wrh/timeseries\S*", re.IGNORECASE)
_NOAA_AWC_METAR_RE = re.compile(r"aviationweather\.gov/api/data/metar\S*", re.IGNORECASE)
_ICAO_RE = re.compile(r"^[A-Z0-9]{4}$")


@dataclass(frozen=True)
class StationSpec:
    """Authoritative Polymarket settlement station specification (airport coordinates)."""

    city: str
    name_cn: str
    station_name: str
    icao: str
    source_type: OracleSourceType
    resolution_url: str
    tz_name: str
    lat: float
    lon: float
    elevation_m: int
    unit: TempUnit
    schedule_type: ScheduleType
    hard_min_peak_minute: int = 960  # 16:00 local time default
    hard_min_trough_minute: int = 480  # 08:00 local time default
    foehn_wind_sectors: tuple[tuple[int, int], ...] = ()
    is_coastal: bool = False
    onshore_wind_sectors: tuple[tuple[int, int], ...] = ()
    typical_seabreeze_hour: int | None = None


def is_wind_in_sectors(
    wind_dir_deg: int | None,
    sectors: Sequence[tuple[int, int]],
) -> bool:
    """Return True if wind_dir_deg (0-359) lies inside any [start, end] sector (supports 360° wrap)."""
    if wind_dir_deg is None or not sectors:
        return False
    w = wind_dir_deg % 360
    for start_raw, end_raw in sectors:
        if abs(end_raw - start_raw) >= 360:
            return True
        start = start_raw % 360
        end = end_raw % 360
        if start <= end:
            if start <= w <= end:
                return True
        else:
            if w >= start or w <= end:
                return True
    return False


@dataclass(frozen=True)
class VerificationResult:
    """Result of verifying a Gamma event against official NOAA/METAR settlement policy."""

    tradability: Tradability
    station: StationSpec | None
    resolved_source_type: OracleSourceType
    extracted_icao: str | None
    reason: str


def _s(
    city: str,
    name_cn: str,
    station_name: str,
    icao: str,
    tz_name: str,
    lat: float,
    lon: float,
    elevation_m: int,
    unit: TempUnit = "C",
    source_type: OracleSourceType = "NOAA_METAR",
    resolution_url: str | None = None,
    schedule_type: ScheduleType | None = None,
    hard_min_peak_minute: int = 960,
    hard_min_trough_minute: int = 480,
    foehn_wind_sectors: tuple[tuple[int, int], ...] = (),
    is_coastal: bool = False,
    onshore_wind_sectors: tuple[tuple[int, int], ...] = (),
    typical_seabreeze_hour: int | None = None,
) -> StationSpec:
    if resolution_url is None:
        resolution_url = (
            f"https://www.weather.gov/wrh/timeseries?site={icao.lower()}"
            if source_type == "NOAA_METAR" and icao
            else ""
        )
    if schedule_type is None:
        if source_type == "HKO" or not icao:
            schedule_type = "OTHER"
        elif unit == "F" or icao.upper().startswith("K"):
            schedule_type = "US_ASOS"
        else:
            schedule_type = "GLOBAL_ICAO"
    return StationSpec(
        city=city,
        name_cn=name_cn,
        station_name=station_name,
        icao=icao.upper(),
        source_type=source_type,
        resolution_url=resolution_url,
        tz_name=tz_name,
        lat=lat,
        lon=lon,
        elevation_m=elevation_m,
        unit=unit,
        schedule_type=schedule_type,
        hard_min_peak_minute=hard_min_peak_minute,
        hard_min_trough_minute=hard_min_trough_minute,
        foehn_wind_sectors=foehn_wind_sectors,
        is_coastal=is_coastal,
        onshore_wind_sectors=onshore_wind_sectors,
        typical_seabreeze_hour=typical_seabreeze_hour,
    )


# Curated registry using exact airport coordinates & Polymarket-designated stations.
_STATIONS: tuple[StationSpec, ...] = (
    # --- Non-NOAA stations (HKO / Weather Underground — tradable via HKO Open Data & METAR) ---
    _s(
        "Hong Kong", "香港", "Hong Kong Observatory Headquarters", "",
        "Asia/Hong_Kong", 22.3019, 114.1742, 32, "C",
        source_type="HKO",
        resolution_url="https://www.weather.gov.hk/en/cis/climat.htm",
        hard_min_peak_minute=930,
        is_coastal=True,
        onshore_wind_sectors=((90, 200),),
        typical_seabreeze_hour=13,
    ),
    _s(
        "Jinan", "济南", "Jinan Yaoqiang International Airport", "ZSJN",
        "Asia/Shanghai", 36.8572, 117.2161, 23, "C",
        source_type="WUNDERGROUND",
        resolution_url="https://www.wunderground.com/history/daily/cn/jinan/ZSJN",
        hard_min_peak_minute=930,
        foehn_wind_sectors=((180, 245),),
    ),
    # --- NOAA WRH METAR: US ASOS (°F) — calibrated to NWS official ASOS sensor coordinates ---
    _s("New York", "纽约", "LaGuardia Airport (KLGA)", "KLGA", "America/New_York", 40.77917, -73.88000, 6, "F", hard_min_peak_minute=990, is_coastal=True, onshore_wind_sectors=((130, 210),), typical_seabreeze_hour=13),
    _s("Chicago", "芝加哥", "Chicago O'Hare Intl Airport (KORD)", "KORD", "America/Chicago", 41.97972, -87.90444, 203, "F", hard_min_peak_minute=960),
    _s("Denver", "丹佛", "Denver Intl Airport (KDEN)", "KDEN", "America/Denver", 39.84658, -104.65622, 1647, "F", hard_min_peak_minute=960, foehn_wind_sectors=((230, 305),)),
    _s("Dallas", "达拉斯", "Dallas Love Field (KDAL)", "KDAL", "America/Chicago", 32.85416, -96.85506, 145, "F", hard_min_peak_minute=960),
    _s("Houston", "休斯敦", "William P. Hobby Airport (KHOU)", "KHOU", "America/Chicago", 29.63750, -95.28250, 14, "F", hard_min_peak_minute=960, is_coastal=True, onshore_wind_sectors=((130, 200),), typical_seabreeze_hour=13),
    _s("Miami", "迈阿密", "Miami International Airport (KMIA)", "KMIA", "America/New_York", 25.79056, -80.31639, 3, "F", hard_min_peak_minute=930, is_coastal=True, onshore_wind_sectors=((60, 150),), typical_seabreeze_hour=13),
    _s("Atlanta", "亚特兰大", "Hartsfield-Jackson Atlanta Intl (KATL)", "KATL", "America/New_York", 33.64028, -84.42694, 313, "F", hard_min_peak_minute=960),
    _s("Austin", "奥斯汀", "Austin-Bergstrom Intl (KAUS)", "KAUS", "America/Chicago", 30.18304, -97.67987, 148, "F", hard_min_peak_minute=960),
    _s("Seattle", "西雅图", "Seattle-Tacoma Intl (KSEA)", "KSEA", "America/Los_Angeles", 47.44472, -122.31361, 130, "F", hard_min_peak_minute=960, is_coastal=True, onshore_wind_sectors=((210, 300),), typical_seabreeze_hour=13),
    _s("Los Angeles", "洛杉矶", "Los Angeles Intl Airport (KLAX)", "KLAX", "America/Los_Angeles", 33.93806, -118.38889, 38, "F", hard_min_peak_minute=930, foehn_wind_sectors=((20, 110),), is_coastal=True, onshore_wind_sectors=((220, 290),), typical_seabreeze_hour=13),
    _s("San Francisco", "旧金山", "San Francisco Intl Airport (KSFO)", "KSFO", "America/Los_Angeles", 37.61961, -122.36558, 3, "F", hard_min_peak_minute=930, foehn_wind_sectors=((30, 110),), is_coastal=True, onshore_wind_sectors=((250, 320),), typical_seabreeze_hour=13),
    # --- NOAA WRH METAR: Global ICAO (°C) ---
    _s("Taipei", "台北", "Taipei Songshan Airport (RCSS)", "RCSS", "Asia/Taipei", 25.0694, 121.5525, 8, "C", hard_min_peak_minute=930, foehn_wind_sectors=((100, 170),), is_coastal=True, onshore_wind_sectors=((280, 350),), typical_seabreeze_hour=13),
    _s("Zhengzhou", "郑州", "Zhengzhou Xinzheng Intl (ZHCC)", "ZHCC", "Asia/Shanghai", 34.5197, 113.8408, 151, "C", hard_min_peak_minute=930),
    _s("Wellington", "惠灵顿", "Wellington Intl Airport (NZWN)", "NZWN", "Pacific/Auckland", -41.3272, 174.8053, 13, "C", hard_min_peak_minute=930, foehn_wind_sectors=((290, 355),), is_coastal=True, onshore_wind_sectors=((150, 210),), typical_seabreeze_hour=14),
    _s("Amsterdam", "阿姆斯特丹", "Amsterdam Schiphol (EHAM)", "EHAM", "Europe/Amsterdam", 52.3150, 4.7900, -2, "C", hard_min_peak_minute=960, is_coastal=True, onshore_wind_sectors=((240, 320),), typical_seabreeze_hour=13),
    _s("Ankara", "安卡拉", "Ankara Esenboga Intl (LTAC)", "LTAC", "Europe/Istanbul", 40.1281, 32.9951, 953, "C", hard_min_peak_minute=960),
    _s("Beijing", "北京", "Beijing Capital Intl (ZBAA)", "ZBAA", "Asia/Shanghai", 40.0799, 116.6031, 35, "C", hard_min_peak_minute=930, foehn_wind_sectors=((270, 335),)),
    _s("Shanghai", "上海", "Shanghai Pudong Intl (ZSPD)", "ZSPD", "Asia/Shanghai", 31.1443, 121.8083, 4, "C", hard_min_peak_minute=930, is_coastal=True, onshore_wind_sectors=((70, 150),), typical_seabreeze_hour=13),
    _s("Guangzhou", "广州", "Guangzhou Baiyun Intl (ZGGG)", "ZGGG", "Asia/Shanghai", 23.3924, 113.2988, 15, "C", hard_min_peak_minute=930),
    _s("Shenzhen", "深圳", "Shenzhen Bao'an Intl (ZGSZ)", "ZGSZ", "Asia/Shanghai", 22.6390, 113.8030, 4, "C", hard_min_peak_minute=930, is_coastal=True, onshore_wind_sectors=((130, 220),), typical_seabreeze_hour=13),
    _s("Chengdu", "成都", "Chengdu Shuangliu Intl (ZUUU)", "ZUUU", "Asia/Shanghai", 30.5785, 103.9471, 495, "C", hard_min_peak_minute=990),
    _s("Chongqing", "重庆", "Chongqing Jiangbei Intl (ZUCK)", "ZUCK", "Asia/Shanghai", 29.7192, 106.6417, 416, "C", hard_min_peak_minute=930),
    _s("Wuhan", "武汉", "Wuhan Tianhe Intl (ZHHH)", "ZHHH", "Asia/Shanghai", 30.7838, 114.2081, 35, "C", hard_min_peak_minute=930),
    _s("Qingdao", "青岛", "Qingdao Jiaodong Intl (ZSQD)", "ZSQD", "Asia/Shanghai", 36.3647, 120.0972, 10, "C", hard_min_peak_minute=930, is_coastal=True, onshore_wind_sectors=((120, 210),), typical_seabreeze_hour=13),
    _s("Tokyo", "东京", "Tokyo Haneda Airport (RJTT)", "RJTT", "Asia/Tokyo", 35.5494, 139.7798, 11, "C", hard_min_peak_minute=930, is_coastal=True, onshore_wind_sectors=((130, 210),), typical_seabreeze_hour=13),
    _s("Seoul", "首尔", "Incheon Intl Airport (RKSI)", "RKSI", "Asia/Seoul", 37.4690, 126.4510, 7, "C", hard_min_peak_minute=930, is_coastal=True, onshore_wind_sectors=((230, 310),), typical_seabreeze_hour=13),
    _s("Busan", "釜山", "Gimhae Intl Airport (RKPK)", "RKPK", "Asia/Seoul", 35.1795, 128.9382, 2, "C", hard_min_peak_minute=930, is_coastal=True, onshore_wind_sectors=((140, 230),), typical_seabreeze_hour=13),
    _s("Singapore", "新加坡", "Singapore Changi Airport (WSSS)", "WSSS", "Asia/Singapore", 1.3680, 103.9820, 17, "C", hard_min_peak_minute=930, is_coastal=True, onshore_wind_sectors=((110, 200),), typical_seabreeze_hour=13),
    _s("Kuala Lumpur", "吉隆坡", "Kuala Lumpur Intl (WMKK)", "WMKK", "Asia/Kuala_Lumpur", 2.7456, 101.7099, 21, "C", hard_min_peak_minute=930),
    _s("Manila", "马尼拉", "Ninoy Aquino Intl (RPLL)", "RPLL", "Asia/Manila", 14.5070, 121.0040, 15, "C", hard_min_peak_minute=930, is_coastal=True, onshore_wind_sectors=((220, 300),), typical_seabreeze_hour=13),
    _s("Lucknow", "勒克瑙", "Chaudhary Charan Singh Intl (VILK)", "VILK", "Asia/Kolkata", 26.7606, 80.8893, 125, "C", hard_min_peak_minute=930),
    _s("Karachi", "卡拉奇", "Jinnah Intl Airport (OPKC)", "OPKC", "Asia/Karachi", 24.9020, 67.1390, 20, "C", hard_min_peak_minute=930),
    _s("Jeddah", "吉达", "King Abdulaziz Intl (OEJN)", "OEJN", "Asia/Riyadh", 21.6850, 39.1660, 8, "C", hard_min_peak_minute=930),
    _s("Tel Aviv", "特拉维夫", "Ben Gurion Intl (LLBG)", "LLBG", "Asia/Jerusalem", 32.0055, 34.8854, 41, "C", hard_min_peak_minute=930, is_coastal=True, onshore_wind_sectors=((250, 320),), typical_seabreeze_hour=13),
    _s("Istanbul", "伊斯坦布尔", "Istanbul Airport (LTFM)", "LTFM", "Europe/Istanbul", 41.2620, 28.7400, 99, "C", hard_min_peak_minute=960),
    _s("London", "伦敦", "London City Airport (EGLC)", "EGLC", "Europe/London", 51.5048, 0.0495, 6, "C", hard_min_peak_minute=960),
    _s("Paris", "巴黎", "Paris-Le Bourget Airport (LFPB)", "LFPB", "Europe/Paris", 48.9670, 2.4280, 50, "C", hard_min_peak_minute=960),
    _s("Munich", "慕尼黑", "Munich Airport (EDDM)", "EDDM", "Europe/Berlin", 48.3480, 11.8130, 445, "C", hard_min_peak_minute=960, foehn_wind_sectors=((140, 220),)),
    _s("Madrid", "马德里", "Madrid-Barajas Airport (LEMD)", "LEMD", "Europe/Madrid", 40.4660, -3.5550, 589, "C", hard_min_peak_minute=990),
    _s("Milan", "米兰", "Milan Malpensa Airport (LIMC)", "LIMC", "Europe/Rome", 45.6301, 8.7255, 234, "C", hard_min_peak_minute=960, foehn_wind_sectors=((315, 45),)),
    _s("Warsaw", "华沙", "Warsaw Chopin Airport (EPWA)", "EPWA", "Europe/Warsaw", 52.1657, 20.9671, 110, "C", hard_min_peak_minute=960),
    _s("Moscow", "莫斯科", "Vnukovo Intl Airport (UUWW)", "UUWW", "Europe/Moscow", 55.5920, 37.2610, 195, "C", hard_min_peak_minute=960),
    _s("Helsinki", "赫尔辛基", "Helsinki-Vantaa Airport (EFHK)", "EFHK", "Europe/Helsinki", 60.3270, 24.9570, 56, "C", hard_min_peak_minute=960),
    _s("Toronto", "多伦多", "Toronto Pearson Intl (CYYZ)", "CYYZ", "America/Toronto", 43.6777, -79.6248, 173, "C", hard_min_peak_minute=990),
    _s("Mexico City", "墨西哥城", "Benito Juarez Intl (MMMX)", "MMMX", "America/Mexico_City", 19.4363, -99.0721, 2230, "C", hard_min_peak_minute=930),
    _s("Panama City", "巴拿马城", "Marcos A. Gelabert Intl (MPMG)", "MPMG", "America/Panama", 8.9733, -79.5556, 9, "C", hard_min_peak_minute=900),
    _s("Sao Paulo", "圣保罗", "Sao Paulo-Guarulhos Intl (SBGR)", "SBGR", "America/Sao_Paulo", -23.4356, -46.4731, 750, "C", hard_min_peak_minute=930),
    _s("Buenos Aires", "布宜诺斯艾利斯", "Ministro Pistarini Intl (SAEZ)", "SAEZ", "America/Argentina/Buenos_Aires", -34.8222, -58.5358, 20, "C", hard_min_peak_minute=930, is_coastal=True, onshore_wind_sectors=((40, 130),), typical_seabreeze_hour=14),
    _s("Cape Town", "开普敦", "Cape Town Intl Airport (FACT)", "FACT", "Africa/Johannesburg", -33.9648, 18.6017, 46, "C", hard_min_peak_minute=930, is_coastal=True, onshore_wind_sectors=((150, 240),), typical_seabreeze_hour=13),
)

STATION_REGISTRY: dict[str, StationSpec] = {s.city: s for s in _STATIONS}
_STATIONS_BY_LOWER: dict[str, StationSpec] = {s.city.lower(): s for s in _STATIONS}
_STATIONS_BY_ICAO: dict[str, StationSpec] = {s.icao.upper(): s for s in _STATIONS if s.icao}

CITY_ALIASES: dict[str, str] = {
    "nyc": "New York",
    "new york city": "New York",
    "seoul (incheon)": "Seoul",
    "incheon": "Seoul",
    "dallas-fort worth": "Dallas",
    "la": "Los Angeles",
    "sf": "San Francisco",
    "hk": "Hong Kong",
}


def resolve_station(city_hint: str) -> StationSpec | None:
    """Resolve a city name via exact match or explicit alias (never substring fuzzy match)."""
    if not city_hint:
        return None
    raw = city_hint.strip()
    if raw in STATION_REGISTRY:
        return STATION_REGISTRY[raw]
    lowered = raw.lower()
    if lowered in CITY_ALIASES:
        return STATION_REGISTRY.get(CITY_ALIASES[lowered])
    return _STATIONS_BY_LOWER.get(lowered)


def resolve_station_by_icao(icao: str) -> StationSpec | None:
    if not icao:
        return None
    return _STATIONS_BY_ICAO.get(icao.strip().upper())


def list_all_stations() -> list[StationSpec]:
    return list(STATION_REGISTRY.values())


def list_noaa_stations() -> list[StationSpec]:
    return [s for s in STATION_REGISTRY.values() if s.source_type == "NOAA_METAR"]


def station_tradable_policy(station: StationSpec) -> Tradability:
    if station.source_type == "NOAA_METAR" and station.icao:
        return "TRADABLE_NOAA_METAR"
    if station.source_type == "WUNDERGROUND" and station.icao:
        return "TRADABLE_WUNDERGROUND"
    if station.source_type == "HKO":
        return "TRADABLE_HKO"
    if station.icao:
        return "TRADABLE_CITY"
    return "OBSERVE_ONLY"


def register_dynamic_station(spec: StationSpec) -> StationSpec:
    """Register a dynamically discovered Polymarket settlement station in memory."""
    STATION_REGISTRY[spec.city] = spec
    _STATIONS_BY_LOWER[spec.city.lower()] = spec
    if spec.icao:
        _STATIONS_BY_ICAO[spec.icao.upper()] = spec
    return spec


def _has_multi_noaa_ids(text: str) -> bool:
    if not text:
        return False
    m_awc = _NOAA_AWC_METAR_RE.search(text)
    if not m_awc:
        return False
    url_str = m_awc.group(0).rstrip(").,;\"'")
    if not url_str.lower().startswith("http"):
        url_str = f"https://{url_str}"
    qs = parse_qs(urlparse(url_str).query)
    raw_ids = (qs.get("ids") or [""])[0].strip().upper()
    parts = [p.strip() for p in raw_ids.split(",") if p.strip()]
    return len(parts) > 1


def _extract_noaa_site(text: str) -> str | None:
    if not text:
        return None
    m_awc = _NOAA_AWC_METAR_RE.search(text)
    if m_awc:
        url_str = m_awc.group(0).rstrip(").,;\"'")
        if not url_str.lower().startswith("http"):
            url_str = f"https://{url_str}"
        qs = parse_qs(urlparse(url_str).query)
        raw_ids = (qs.get("ids") or [""])[0].strip().upper()
        parts = [p.strip() for p in raw_ids.split(",") if p.strip()]
        if len(parts) == 1 and _ICAO_RE.match(parts[0]):
            return parts[0]
    m_wrh = _NOAA_WRH_SITE_RE.search(text)
    if m_wrh:
        url_str = m_wrh.group(0).rstrip(").,;\"'")
        if not url_str.lower().startswith("http"):
            url_str = f"https://{url_str}"
        qs = parse_qs(urlparse(url_str).query)
        site = (qs.get("site") or [""])[0].strip().upper()
        if _ICAO_RE.match(site):
            return site
    return None


def _extract_wu_icao(text: str) -> str | None:
    """Extract 4-character airport ICAO code from a Weather Underground history URL."""
    if not text:
        return None
    for match in _WU_URL_RE.finditer(text):
        url_str = match.group(0).rstrip(").,;\"'")
        if not url_str.lower().startswith("http"):
            url_str = f"https://{url_str}"
        parsed = urlparse(url_str)
        segments = [seg.strip() for seg in parsed.path.split("/") if seg.strip()]
        anchor_idx: int | None = None
        for i, seg in enumerate(segments):
            if seg.lower() in {"daily", "weekly", "monthly"}:
                anchor_idx = i
                break
        if anchor_idx is None:
            continue
        tail = segments[anchor_idx + 1 :]
        for i, seg in enumerate(tail):
            if seg.lower() == "date":
                tail = tail[:i]
                break
        if len(tail) < 3:
            continue
        cc = tail[0].lower()
        if not (len(cc) == 2 and cc.isalpha()):
            continue
        # US/CA/AU paths use <cc>/<state>/<city>/<ICAO> (4 segments);
        # other countries use <cc>/<city>/<ICAO> (3 segments).
        # Prevents 4-letter city names like /daily/us/tx/waco from matching as ICAO.
        if len(tail) == 3 and (cc in {"us", "ca", "au"} or len(tail[1]) <= 2):
            continue
        cand = tail[-1].upper()
        if cand in {"DATE", "DAILY", "WEEKLY", "MONTHLY", "HISTORY", "WEATHER"}:
            continue
        if _ICAO_RE.match(cand) and any(ch.isalpha() for ch in cand):
            return cand
    return None


_BENIGN_SOURCE_LABELS: frozenset[str] = frozenset(
    {
        "n/a",
        "na",
        "-",
        "none",
        "polymarket",
        "weather underground",
        "wunderground",
        "wu",
        "noaa",
        "nws",
        "national weather service",
        "noaa/nws",
        "noaa / nws",
        "hko",
        "hong kong observatory",
    }
)


def _is_benign_placeholder_source_url(src_url: str) -> bool:
    """Return True if `resolutionSource` is empty, a known official text label, or a bare root/Polymarket placeholder."""
    raw = src_url.strip()
    if not raw:
        return True
    norm_label = " ".join(raw.lower().split())
    if norm_label in _BENIGN_SOURCE_LABELS:
        return True
    try:
        parsed = urlparse(raw if "://" in raw else f"https://{raw}")
    except ValueError:
        return False
    host = (parsed.hostname or "").lower().rstrip(".")
    path = (parsed.path or "").strip("/")
    query = (parsed.query or "").strip()
    if host in {"polymarket.com", "www.polymarket.com"}:
        return True
    if path == "" and query == "" and (
        host == "wunderground.com"
        or host.endswith(".wunderground.com")
        or host == "weather.gov"
        or host.endswith(".weather.gov")
        or host == "aviationweather.gov"
        or host.endswith(".aviationweather.gov")
        or host in {"weather.gov.hk", "www.weather.gov.hk", "hko.gov.hk", "www.hko.gov.hk"}
    ):
        return True
    return False


class SettlementRuleVerifier:
    """Validates Polymarket temperature events across NOAA METAR, Weather Underground, and HKO."""

    @staticmethod
    def verify(
        city_hint: str,
        resolution_source: str,
        description: str = "",
    ) -> VerificationResult:
        src_url = (resolution_source or "").strip()
        desc = (description or "").strip()

        if _has_multi_noaa_ids(src_url) or _has_multi_noaa_ids(desc):
            station = resolve_station(city_hint)
            return VerificationResult(
                tradability="OBSERVE_ONLY",
                station=station,
                resolved_source_type="NOAA_METAR",
                extracted_icao=None,
                reason="Ambiguous multi-station NOAA METAR URL",
            )

        noaa_src_icao = _extract_noaa_site(src_url)
        noaa_desc_icao = _extract_noaa_site(desc)
        noaa_icao = noaa_src_icao or noaa_desc_icao

        is_wu_src = bool(_WU_HOST_RE.search(src_url))
        is_wu_desc = bool(_WU_HOST_RE.search(desc))
        is_wu = is_wu_src or is_wu_desc
        wu_src_icao = _extract_wu_icao(src_url) if is_wu_src else None
        wu_desc_icao = _extract_wu_icao(desc) if is_wu_desc else None
        wu_icao = wu_src_icao or wu_desc_icao

        is_hko_src = bool(_HKO_HOST_RE.search(src_url))
        is_hko_desc = bool(_HKO_HOST_RE.search(desc))
        is_hko = is_hko_src or is_hko_desc

        src_directly_verified = bool(noaa_src_icao or wu_src_icao or is_hko_src)
        src_is_allowed = src_directly_verified or _is_benign_placeholder_source_url(src_url)

        extracted_icao = noaa_icao or wu_icao
        station = resolve_station(city_hint)
        if station is None and extracted_icao and src_is_allowed:
            station = resolve_station_by_icao(extracted_icao)
        if station is None and is_hko and src_is_allowed and not (city_hint or "").strip():
            station = resolve_station("Hong Kong")

        # 1. Cross-field oracle conflicts (checked even before station check so invalid events never dynamic-register)
        if noaa_src_icao and noaa_desc_icao and noaa_src_icao != noaa_desc_icao:
            return VerificationResult(
                tradability="OBSERVE_ONLY",
                station=station,
                resolved_source_type="NOAA_METAR",
                extracted_icao=noaa_desc_icao if station is not None else None,
                reason=(
                    f"Oracle station mismatch: source specifies {noaa_src_icao}, "
                    f"description specifies {noaa_desc_icao}"
                ),
            )

        if wu_src_icao and wu_desc_icao and wu_src_icao != wu_desc_icao:
            return VerificationResult(
                tradability="OBSERVE_ONLY",
                station=station,
                resolved_source_type="WUNDERGROUND",
                extracted_icao=wu_desc_icao if station is not None else None,
                reason=(
                    f"Oracle station mismatch: source specifies {wu_src_icao}, "
                    f"description specifies {wu_desc_icao}"
                ),
            )

        if wu_icao and noaa_icao and wu_icao != noaa_icao:
            return VerificationResult(
                tradability="OBSERVE_ONLY",
                station=station,
                resolved_source_type="WUNDERGROUND",
                extracted_icao=wu_icao if station is not None else None,
                reason=f"Oracle station mismatch: NOAA {noaa_icao} vs Weather Underground {wu_icao}",
            )

        if is_hko and (is_wu or noaa_icao is not None):
            return VerificationResult(
                tradability="OBSERVE_ONLY",
                station=station,
                resolved_source_type="HKO",
                extracted_icao=None,
                reason="Oracle station mismatch: conflicting HKO and airport METAR/WU sources",
            )

        if station is None:
            if not src_is_allowed:
                return VerificationResult(
                    tradability="OBSERVE_ONLY",
                    station=None,
                    resolved_source_type="UNKNOWN",
                    extracted_icao=None,
                    reason=f"Unsupported or unverified resolutionSource URL for '{city_hint or 'Unknown'}'",
                )
            resolved_src: OracleSourceType = (
                "HKO"
                if is_hko
                else ("WUNDERGROUND" if wu_icao else ("NOAA_METAR" if noaa_icao else "UNKNOWN"))
            )
            return VerificationResult(
                tradability="OBSERVE_ONLY",
                station=None,
                resolved_source_type=resolved_src,
                extracted_icao=extracted_icao,
                reason=f"Unregistered city '{city_hint or 'Unknown'}' (pending dynamic station lookup)",
            )

        # 2. Registry station vs extracted oracle mismatches
        if extracted_icao and (not station.icao or extracted_icao != station.icao):
            return VerificationResult(
                tradability="OBSERVE_ONLY",
                station=station,
                resolved_source_type="WUNDERGROUND" if is_wu else "NOAA_METAR",
                extracted_icao=extracted_icao,
                reason=(
                    f"Oracle station mismatch: event specifies {extracted_icao}, "
                    f"registry expects {station.icao or station.source_type}"
                ),
            )

        if is_hko and station.source_type != "HKO":
            return VerificationResult(
                tradability="OBSERVE_ONLY",
                station=station,
                resolved_source_type="HKO",
                extracted_icao=None,
                reason=(
                    f"Oracle station mismatch: event specifies HKO, "
                    f"registry expects {station.icao or station.source_type}"
                ),
            )

        # 3. Reject unrecognized / non-airport resolutionSource URLs (e.g. NWS CLI, WU PWS/city page, AccuWeather, JMA)
        if not src_is_allowed:
            return VerificationResult(
                tradability="OBSERVE_ONLY",
                station=station,
                resolved_source_type="WUNDERGROUND" if is_wu_src else "UNKNOWN",
                extracted_icao=None,
                reason=f"Unsupported or unverified resolutionSource URL for {station.city}",
            )

        # 4. Positive settlement oracle authorization ONLY (no blind TRADABLE_CITY or station.source_type fallthrough)
        if is_hko and station.source_type == "HKO":
            return VerificationResult(
                tradability="TRADABLE_HKO",
                station=station,
                resolved_source_type="HKO",
                extracted_icao=None,
                reason="Verified Hong Kong Observatory (HKO Open Data)",
            )

        if noaa_icao and station.icao and noaa_icao == station.icao:
            return VerificationResult(
                tradability="TRADABLE_NOAA_METAR",
                station=station,
                resolved_source_type="NOAA_METAR",
                extracted_icao=noaa_icao,
                reason=f"Verified NOAA WRH METAR ({station.icao})",
            )

        if is_wu:
            if wu_icao and station.icao and wu_icao == station.icao:
                return VerificationResult(
                    tradability="TRADABLE_WUNDERGROUND",
                    station=station,
                    resolved_source_type="WUNDERGROUND",
                    extracted_icao=wu_icao,
                    reason=f"Verified Weather Underground via airport METAR ({station.icao})",
                )
            return VerificationResult(
                tradability="OBSERVE_ONLY",
                station=station,
                resolved_source_type="WUNDERGROUND",
                extracted_icao=None,
                reason=f"Weather Underground source lacks verified airport daily ICAO for {station.city}",
            )

        return VerificationResult(
            tradability="OBSERVE_ONLY",
            station=station,
            resolved_source_type="UNKNOWN",
            extracted_icao=None,
            reason=f"Missing or unverified official settlement source for {station.city}",
        )
