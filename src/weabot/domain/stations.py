"""Verified Polymarket settlement station registry and NOAA/METAR oracle verifier."""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Literal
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
    ),
    _s(
        "Taipei", "台北", "Taipei Songshan Airport Station", "RCSS",
        "Asia/Taipei", 25.0694, 121.5525, 8, "C",
        source_type="WUNDERGROUND",
        resolution_url="https://www.wunderground.com/history/daily/tw/taipei/RCSS",
        hard_min_peak_minute=930,
    ),
    _s(
        "Jinan", "济南", "Jinan Yaoqiang International Airport", "ZSJN",
        "Asia/Shanghai", 36.8572, 117.2161, 23, "C",
        source_type="WUNDERGROUND",
        resolution_url="https://www.wunderground.com/history/daily/cn/jinan/ZSJN",
        hard_min_peak_minute=930,
    ),
    # --- NOAA WRH METAR: US ASOS (°F) ---
    _s("New York", "纽约", "LaGuardia Airport (KLGA)", "KLGA", "America/New_York", 40.7769, -73.8740, 7, "F", hard_min_peak_minute=990),
    _s("Chicago", "芝加哥", "Chicago O'Hare Intl Airport (KORD)", "KORD", "America/Chicago", 41.9742, -87.9073, 205, "F", hard_min_peak_minute=960),
    _s("Denver", "丹佛", "Denver Intl Airport (KDEN)", "KDEN", "America/Denver", 39.8561, -104.6737, 1655, "F", hard_min_peak_minute=960),
    _s("Dallas", "达拉斯", "Dallas Love Field (KDAL)", "KDAL", "America/Chicago", 32.8471, -96.8517, 148, "F", hard_min_peak_minute=960),
    _s("Houston", "休斯敦", "William P. Hobby Airport (KHOU)", "KHOU", "America/Chicago", 29.6454, -95.2789, 14, "F", hard_min_peak_minute=960),
    _s("Miami", "迈阿密", "Miami International Airport (KMIA)", "KMIA", "America/New_York", 25.7959, -80.2870, 3, "F", hard_min_peak_minute=930),
    _s("Atlanta", "亚特兰大", "Hartsfield-Jackson Atlanta Intl (KATL)", "KATL", "America/New_York", 33.6407, -84.4277, 313, "F", hard_min_peak_minute=960),
    _s("Austin", "奥斯汀", "Austin-Bergstrom Intl (KAUS)", "KAUS", "America/Chicago", 30.1945, -97.6699, 165, "F", hard_min_peak_minute=960),
    _s("Seattle", "西雅图", "Seattle-Tacoma Intl (KSEA)", "KSEA", "America/Los_Angeles", 47.4502, -122.3088, 132, "F", hard_min_peak_minute=960),
    _s("Los Angeles", "洛杉矶", "Los Angeles Intl Airport (KLAX)", "KLAX", "America/Los_Angeles", 33.9416, -118.4085, 38, "F", hard_min_peak_minute=930),
    _s("San Francisco", "旧金山", "San Francisco Intl Airport (KSFO)", "KSFO", "America/Los_Angeles", 37.6213, -122.3790, 4, "F", hard_min_peak_minute=930),
    _s("Washington DC", "华盛顿", "Reagan Washington National (KDCA)", "KDCA", "America/New_York", 38.8512, -77.0402, 5, "F", hard_min_peak_minute=960),
    _s("Boston", "波士顿", "Boston Logan Intl Airport (KBOS)", "KBOS", "America/New_York", 42.3656, -71.0096, 6, "F", hard_min_peak_minute=960),
    _s("Philadelphia", "费城", "Philadelphia Intl Airport (KPHL)", "KPHL", "America/New_York", 39.8744, -75.2424, 11, "F", hard_min_peak_minute=960),
    _s("Las Vegas", "拉斯维加斯", "Harry Reid Intl Airport (KLAS)", "KLAS", "America/Los_Angeles", 36.0840, -115.1537, 665, "F", hard_min_peak_minute=960),
    _s("Phoenix", "凤凰城", "Phoenix Sky Harbor Intl (KPHX)", "KPHX", "America/Phoenix", 33.4343, -112.0116, 346, "F", hard_min_peak_minute=960),
    # --- NOAA WRH METAR: Global ICAO (°C) ---
    _s("Zhengzhou", "郑州", "Zhengzhou Xinzheng Intl (ZHCC)", "ZHCC", "Asia/Shanghai", 34.5197, 113.8408, 151, "C", hard_min_peak_minute=930),
    _s("Wellington", "惠灵顿", "Wellington Intl Airport (NZWN)", "NZWN", "Pacific/Auckland", -41.3272, 174.8053, 13, "C", hard_min_peak_minute=930),
    _s("Amsterdam", "阿姆斯特丹", "Amsterdam Schiphol (EHAM)", "EHAM", "Europe/Amsterdam", 52.3105, 4.7683, -3, "C", hard_min_peak_minute=960),
    _s("Ankara", "安卡拉", "Ankara Esenboga Intl (LTAC)", "LTAC", "Europe/Istanbul", 40.1281, 32.9951, 953, "C", hard_min_peak_minute=960),
    _s("Beijing", "北京", "Beijing Capital Intl (ZBAA)", "ZBAA", "Asia/Shanghai", 40.0799, 116.6031, 35, "C", hard_min_peak_minute=930),
    _s("Shanghai", "上海", "Shanghai Pudong Intl (ZSPD)", "ZSPD", "Asia/Shanghai", 31.1443, 121.8083, 4, "C", hard_min_peak_minute=930),
    _s("Guangzhou", "广州", "Guangzhou Baiyun Intl (ZGGG)", "ZGGG", "Asia/Shanghai", 23.3924, 113.2988, 15, "C", hard_min_peak_minute=930),
    _s("Shenzhen", "深圳", "Shenzhen Bao'an Intl (ZGSZ)", "ZGSZ", "Asia/Shanghai", 22.6393, 113.8107, 4, "C", hard_min_peak_minute=930),
    _s("Chengdu", "成都", "Chengdu Shuangliu Intl (ZUUU)", "ZUUU", "Asia/Shanghai", 30.5785, 103.9471, 495, "C", hard_min_peak_minute=990),
    _s("Chongqing", "重庆", "Chongqing Jiangbei Intl (ZUCK)", "ZUCK", "Asia/Shanghai", 29.7192, 106.6417, 416, "C", hard_min_peak_minute=930),
    _s("Wuhan", "武汉", "Wuhan Tianhe Intl (ZHHH)", "ZHHH", "Asia/Shanghai", 30.7838, 114.2081, 35, "C", hard_min_peak_minute=930),
    _s("Qingdao", "青岛", "Qingdao Jiaodong Intl (ZSQD)", "ZSQD", "Asia/Shanghai", 36.3647, 120.0972, 10, "C", hard_min_peak_minute=930),
    _s("Tokyo", "东京", "Tokyo Haneda Airport (RJTT)", "RJTT", "Asia/Tokyo", 35.5494, 139.7798, 11, "C", hard_min_peak_minute=930),
    _s("Seoul", "首尔", "Incheon Intl Airport (RKSI)", "RKSI", "Asia/Seoul", 37.4602, 126.4407, 7, "C", hard_min_peak_minute=930),
    _s("Busan", "釜山", "Gimhae Intl Airport (RKPK)", "RKPK", "Asia/Seoul", 35.1795, 128.9382, 2, "C", hard_min_peak_minute=930),
    _s("Singapore", "新加坡", "Singapore Changi Airport (WSSS)", "WSSS", "Asia/Singapore", 1.3644, 103.9915, 7, "C", hard_min_peak_minute=930),
    _s("Kuala Lumpur", "吉隆坡", "Kuala Lumpur Intl (WMKK)", "WMKK", "Asia/Kuala_Lumpur", 2.7456, 101.7099, 21, "C", hard_min_peak_minute=930),
    _s("Manila", "马尼拉", "Ninoy Aquino Intl (RPLL)", "RPLL", "Asia/Manila", 14.5086, 121.0194, 23, "C", hard_min_peak_minute=930),
    _s("Jakarta", "雅加达", "Soekarno-Hatta Intl (WIII)", "WIII", "Asia/Jakarta", -6.1256, 106.6558, 10, "C", hard_min_peak_minute=900),
    _s("Bangkok", "曼谷", "Suvarnabhumi Airport (VTBS)", "VTBS", "Asia/Bangkok", 13.6900, 100.7501, 2, "C", hard_min_peak_minute=930),
    _s("New Delhi", "新德里", "Indira Gandhi Intl (VIDP)", "VIDP", "Asia/Kolkata", 28.5562, 77.1000, 237, "C", hard_min_peak_minute=960),
    _s("Mumbai", "孟买", "Chhatrapati Shivaji Intl (VABB)", "VABB", "Asia/Kolkata", 19.0896, 72.8656, 11, "C", hard_min_peak_minute=930),
    _s("Lucknow", "勒克瑙", "Chaudhary Charan Singh Intl (VILK)", "VILK", "Asia/Kolkata", 26.7606, 80.8893, 125, "C", hard_min_peak_minute=930),
    _s("Karachi", "卡拉奇", "Jinnah Intl Airport (OPKC)", "OPKC", "Asia/Karachi", 24.9065, 67.1608, 30, "C", hard_min_peak_minute=930),
    _s("Dubai", "迪拜", "Dubai Intl Airport (OMDB)", "OMDB", "Asia/Dubai", 25.2532, 55.3657, 19, "C", hard_min_peak_minute=930),
    _s("Riyadh", "利雅得", "King Khalid Intl (OERK)", "OERK", "Asia/Riyadh", 24.9576, 46.6988, 625, "C", hard_min_peak_minute=930),
    _s("Jeddah", "吉达", "King Abdulaziz Intl (OEJN)", "OEJN", "Asia/Riyadh", 21.6796, 39.1565, 15, "C", hard_min_peak_minute=930),
    _s("Tel Aviv", "特拉维夫", "Ben Gurion Intl (LLBG)", "LLBG", "Asia/Jerusalem", 32.0055, 34.8854, 41, "C", hard_min_peak_minute=930),
    _s("Istanbul", "伊斯坦布尔", "Istanbul Airport (LTFM)", "LTFM", "Europe/Istanbul", 41.2753, 28.7519, 99, "C", hard_min_peak_minute=960),
    _s("London", "伦敦", "London City Airport (EGLC)", "EGLC", "Europe/London", 51.5048, 0.0495, 6, "C", hard_min_peak_minute=960),
    _s("Paris", "巴黎", "Paris-Le Bourget Airport (LFPB)", "LFPB", "Europe/Paris", 48.9694, 2.4414, 67, "C", hard_min_peak_minute=960),
    _s("Berlin", "柏林", "Berlin Brandenburg (EDDB)", "EDDB", "Europe/Berlin", 52.3667, 13.5033, 47, "C", hard_min_peak_minute=960),
    _s("Munich", "慕尼黑", "Munich Airport (EDDM)", "EDDM", "Europe/Berlin", 48.3537, 11.7750, 453, "C", hard_min_peak_minute=960),
    _s("Frankfurt", "法兰克福", "Frankfurt Airport (EDDF)", "EDDF", "Europe/Berlin", 50.0379, 8.5622, 111, "C", hard_min_peak_minute=960),
    _s("Madrid", "马德里", "Madrid-Barajas Airport (LEMD)", "LEMD", "Europe/Madrid", 40.4719, -3.5626, 610, "C", hard_min_peak_minute=990),
    _s("Milan", "米兰", "Milan Malpensa Airport (LIMC)", "LIMC", "Europe/Rome", 45.6301, 8.7255, 234, "C", hard_min_peak_minute=960),
    _s("Rome", "罗马", "Rome Fiumicino Airport (LIRF)", "LIRF", "Europe/Rome", 41.8003, 12.2389, 5, "C", hard_min_peak_minute=960),
    _s("Warsaw", "华沙", "Warsaw Chopin Airport (EPWA)", "EPWA", "Europe/Warsaw", 52.1657, 20.9671, 110, "C", hard_min_peak_minute=960),
    _s("Moscow", "莫斯科", "Vnukovo Intl Airport (UUWW)", "UUWW", "Europe/Moscow", 55.5915, 37.2615, 209, "C", hard_min_peak_minute=960),
    _s("Helsinki", "赫尔辛基", "Helsinki-Vantaa Airport (EFHK)", "EFHK", "Europe/Helsinki", 60.3172, 24.9633, 55, "C", hard_min_peak_minute=960),
    _s("Vienna", "维也纳", "Vienna Intl Airport (LOWW)", "LOWW", "Europe/Vienna", 48.1103, 16.5697, 183, "C", hard_min_peak_minute=960),
    _s("Prague", "布拉格", "Vaclav Havel Airport Prague (LKPR)", "LKPR", "Europe/Prague", 50.1008, 14.2600, 380, "C", hard_min_peak_minute=960),
    _s("Brussels", "布鲁塞尔", "Brussels Airport (EBBR)", "EBBR", "Europe/Brussels", 50.9014, 4.4844, 56, "C", hard_min_peak_minute=960),
    _s("Stockholm", "斯德哥尔摩", "Stockholm Arlanda Airport (ESSA)", "ESSA", "Europe/Stockholm", 59.6519, 17.9186, 42, "C", hard_min_peak_minute=960),
    _s("Dublin", "都柏林", "Dublin Airport (EIDW)", "EIDW", "Europe/Dublin", 53.4213, -6.2701, 74, "C", hard_min_peak_minute=960),
    _s("Lisbon", "里斯本", "Humberto Delgado Airport (LPPT)", "LPPT", "Europe/Lisbon", 38.7742, -9.1342, 114, "C", hard_min_peak_minute=960),
    _s("Athens", "雅典", "Athens Intl Airport (LGAV)", "LGAV", "Europe/Athens", 37.9364, 23.9445, 94, "C", hard_min_peak_minute=960),
    _s("Zurich", "苏黎世", "Zurich Airport (LSZH)", "LSZH", "Europe/Zurich", 47.4647, 8.5492, 432, "C", hard_min_peak_minute=960),
    _s("Toronto", "多伦多", "Toronto Pearson Intl (CYYZ)", "CYYZ", "America/Toronto", 43.6777, -79.6248, 173, "C", hard_min_peak_minute=990),
    _s("Montreal", "蒙特利尔", "Montreal-Trudeau Intl (CYUL)", "CYUL", "America/Toronto", 45.4706, -73.7408, 36, "C", hard_min_peak_minute=990),
    _s("Vancouver", "温哥华", "Vancouver Intl Airport (CYVR)", "CYVR", "America/Vancouver", 49.1967, -123.1815, 4, "C", hard_min_peak_minute=960),
    _s("Mexico City", "墨西哥城", "Benito Juarez Intl (MMMX)", "MMMX", "America/Mexico_City", 19.4363, -99.0721, 2230, "C", hard_min_peak_minute=930),
    _s("Panama City", "巴拿马城", "Marcos A. Gelabert Intl (MPMG)", "MPMG", "America/Panama", 8.9733, -79.5556, 9, "C", hard_min_peak_minute=900),
    _s("Sao Paulo", "圣保罗", "Sao Paulo-Guarulhos Intl (SBGR)", "SBGR", "America/Sao_Paulo", -23.4356, -46.4731, 750, "C", hard_min_peak_minute=930),
    _s("Buenos Aires", "布宜诺斯艾利斯", "Ministro Pistarini Intl (SAEZ)", "SAEZ", "America/Argentina/Buenos_Aires", -34.8222, -58.5358, 20, "C", hard_min_peak_minute=930),
    _s("Cape Town", "开普敦", "Cape Town Intl Airport (FACT)", "FACT", "Africa/Johannesburg", -33.9648, 18.6017, 46, "C", hard_min_peak_minute=930),
    _s("Cairo", "开罗", "Cairo Intl Airport (HECA)", "HECA", "Africa/Cairo", 30.1219, 31.4056, 116, "C", hard_min_peak_minute=930),
    _s("Sydney", "悉尼", "Sydney Kingsford Smith (YSSY)", "YSSY", "Australia/Sydney", -33.9399, 151.1753, 6, "C", hard_min_peak_minute=930),
    _s("Melbourne", "墨尔本", "Melbourne Airport (YMML)", "YMML", "Australia/Melbourne", -37.6690, 144.8410, 132, "C", hard_min_peak_minute=930),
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
    "washington": "Washington DC",
    "dc": "Washington DC",
    "washington dc": "Washington DC",
    "washington, d.c.": "Washington DC",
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
    """Extract 4-character airport ICAO code from a Weather Underground URL."""
    if not text:
        return None
    for match in _WU_URL_RE.finditer(text):
        url_str = match.group(0).rstrip(").,;\"'")
        if not url_str.lower().startswith("http"):
            url_str = f"https://{url_str}"
        parsed = urlparse(url_str)
        segments = [seg.strip() for seg in parsed.path.split("/") if seg.strip()]
        # Skip trailing date segment (e.g. /history/daily/tw/taipei/RCSS/date/2026-10-20)
        for seg in reversed(segments):
            cand = seg.upper()
            if cand in {"DATE", "DAILY", "WEEKLY", "MONTHLY", "HISTORY", "WEATHER"}:
                continue
            if _ICAO_RE.match(cand) and any(ch.isalpha() for ch in cand):
                return cand
    return None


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
        combined_text = f"{src_url}\n{desc}"

        if _has_multi_noaa_ids(src_url) or _has_multi_noaa_ids(desc):
            station = resolve_station(city_hint)
            return VerificationResult(
                tradability="OBSERVE_ONLY",
                station=station,
                resolved_source_type="NOAA_METAR",
                extracted_icao=None,
                reason="Ambiguous multi-station NOAA METAR URL",
            )

        noaa_icao = _extract_noaa_site(src_url) or _extract_noaa_site(desc)
        is_wu = bool(
            _WU_HOST_RE.search(src_url) or (not src_url and _WU_HOST_RE.search(desc))
        )
        wu_icao = (_extract_wu_icao(src_url) or _extract_wu_icao(desc)) if is_wu else None
        is_hko = bool(_HKO_HOST_RE.search(combined_text))

        extracted_icao = noaa_icao or wu_icao
        station = resolve_station(city_hint)
        if station is None and extracted_icao:
            station = resolve_station_by_icao(extracted_icao)
        if station is None and is_hko:
            station = resolve_station("Hong Kong")

        if station is None:
            resolved_src: OracleSourceType = (
                "HKO"
                if is_hko
                else ("WUNDERGROUND" if is_wu else ("NOAA_METAR" if noaa_icao else "UNKNOWN"))
            )
            return VerificationResult(
                tradability="OBSERVE_ONLY",
                station=None,
                resolved_source_type=resolved_src,
                extracted_icao=extracted_icao,
                reason=f"Unregistered city '{city_hint or 'Unknown'}' (pending dynamic station lookup)",
            )

        if extracted_icao and station.icao and extracted_icao != station.icao:
            return VerificationResult(
                tradability="OBSERVE_ONLY",
                station=station,
                resolved_source_type="WUNDERGROUND" if is_wu else "NOAA_METAR",
                extracted_icao=extracted_icao,
                reason=(
                    f"Oracle station mismatch: event specifies {extracted_icao}, "
                    f"registry expects {station.icao}"
                ),
            )

        if is_hko or station.source_type == "HKO":
            return VerificationResult(
                tradability="TRADABLE_HKO",
                station=station,
                resolved_source_type="HKO",
                extracted_icao=None,
                reason="Verified Hong Kong Observatory (HKO Open Data)",
            )

        if noaa_icao:
            return VerificationResult(
                tradability="TRADABLE_NOAA_METAR",
                station=station,
                resolved_source_type="NOAA_METAR",
                extracted_icao=noaa_icao,
                reason=f"Verified NOAA WRH METAR ({station.icao})",
            )

        if is_wu or station.source_type == "WUNDERGROUND":
            return VerificationResult(
                tradability="TRADABLE_WUNDERGROUND",
                station=station,
                resolved_source_type="WUNDERGROUND",
                extracted_icao=wu_icao or station.icao or None,
                reason=f"Verified Weather Underground via airport METAR ({station.icao})",
            )

        if station.icao:
            return VerificationResult(
                tradability="TRADABLE_CITY",
                station=station,
                resolved_source_type=station.source_type,
                extracted_icao=station.icao,
                reason=f"Verified registered station ({station.icao})",
            )

        return VerificationResult(
            tradability="OBSERVE_ONLY",
            station=station,
            resolved_source_type=station.source_type,
            extracted_icao=None,
            reason=f"Station {station.city} has no supported observation source",
        )
