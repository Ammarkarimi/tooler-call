"""Geo & weather tools: weather forecasts, air quality and geocoding, from free services that need no key.

* Weather_Forecast_Tool: current conditions, daily forecast (1-16 days) and optional hourly steps from the Open-Meteo
  forecast API, with WMO weather codes translated to text.
* Air_Quality_Tool: US and European AQI with categories and health advice, pollutant concentrations, the dominant
  pollutant, daily forecast maxima and (in Europe) pollen, from the Open-Meteo air-quality API (CAMS models).
* Geocoding_Tool: place names to coordinates (Open-Meteo geocoding, with a Nominatim fallback for landmarks and
  addresses), coordinates to an address (Nominatim reverse), great-circle distance and bearing, and time zones.

Places are given as a name ("Pune, India", "Springfield, IL") or coordinates ("18.52, 73.85", or latitude and
longitude arguments). Names are resolved by :func:`resolve_place`; when several places share a name, the most
relevant one is picked and the result's ``note`` says which, with the alternatives.

Open-Meteo data is CC BY 4.0 (credit Open-Meteo.com); it allows about 10,000 non-commercial calls a day. Nominatim
(OpenStreetMap) allows at most one request per second from an application, with a descriptive User-Agent and
caching: this module throttles its Nominatim requests to one per second and caches them for a day. Its data is
© OpenStreetMap contributors (ODbL), which every result built from it says.
"""

from __future__ import annotations

import json
import math
import re
import threading
import time
import unicodedata
from datetime import date, datetime, timedelta, timezone
from typing import Any, Dict, List, Optional, Tuple

from ..base import BaseTool, time_left
from ._common import ToolError, clip, error_result, http_get

GEOCODING_URL = "https://geocoding-api.open-meteo.com/v1/search"
FORECAST_URL = "https://api.open-meteo.com/v1/forecast"
AIR_QUALITY_URL = "https://air-quality-api.open-meteo.com/v1/air-quality"
NOMINATIM_URL = "https://nominatim.openstreetmap.org"
OPEN_METEO_CREDIT = "Open-Meteo.com (CC BY 4.0)"
OSM_ATTRIBUTION = "© OpenStreetMap contributors (ODbL 1.0, https://osm.org/copyright)"
EARTH_RADIUS_KM = 6371.0088
MAX_TEXT = 200
RESULT_BUDGET = 7800  # characters of JSON a forecast result may use

# --------------------------------------------------------------------------- #
# Lookup tables
# --------------------------------------------------------------------------- #
WMO_CODES = {
    0: "Clear sky", 1: "Mainly clear", 2: "Partly cloudy", 3: "Overcast",
    45: "Fog", 48: "Depositing rime fog",
    51: "Light drizzle", 53: "Moderate drizzle", 55: "Dense drizzle",
    56: "Light freezing drizzle", 57: "Dense freezing drizzle",
    61: "Slight rain", 63: "Moderate rain", 65: "Heavy rain",
    66: "Light freezing rain", 67: "Heavy freezing rain",
    71: "Slight snowfall", 73: "Moderate snowfall", 75: "Heavy snowfall", 77: "Snow grains",
    80: "Slight rain showers", 81: "Moderate rain showers", 82: "Violent rain showers",
    85: "Slight snow showers", 86: "Heavy snow showers",
    95: "Thunderstorm", 96: "Thunderstorm with slight hail", 99: "Thunderstorm with heavy hail",
}

COMPASS = ["N", "NNE", "NE", "ENE", "E", "ESE", "SE", "SSE", "S", "SSW", "SW", "WSW", "W", "WNW", "NW", "NNW"]

US_AQI_BANDS = [
    (50, "Good", "Air quality is satisfactory, and air pollution poses little or no risk."),
    (100, "Moderate", "Air quality is acceptable; people unusually sensitive to air pollution may be affected and "
                      "should consider limiting prolonged outdoor exertion."),
    (150, "Unhealthy for Sensitive Groups", "Children, older adults and people with heart or lung disease (such as "
                                            "asthma) should reduce prolonged or heavy outdoor exertion; the general "
                                            "public is less likely to be affected."),
    (200, "Unhealthy", "Everyone may begin to feel health effects; sensitive groups should avoid prolonged outdoor "
                       "exertion and everyone else should reduce it."),
    (300, "Very Unhealthy", "Health alert: everyone is at greater risk. Sensitive groups should avoid all outdoor "
                            "activity; everyone else should avoid prolonged or heavy exertion."),
    (math.inf, "Hazardous", "Health warning of emergency conditions: everyone should avoid outdoor activity and "
                            "keep windows closed."),
]

EU_AQI_BANDS = [
    (20, "Good", "The air quality is good. Enjoy your usual outdoor activities."),
    (40, "Fair", "Enjoy your usual outdoor activities."),
    (60, "Moderate", "Enjoy your usual outdoor activities; sensitive people should consider reducing intense outdoor "
                     "activities if they have symptoms."),
    (80, "Poor", "Consider reducing intense outdoor activities if you have symptoms such as sore eyes, a cough or a "
                 "sore throat; sensitive groups should reduce physical activity outdoors."),
    (100, "Very poor", "Reduce physical activity outdoors; sensitive groups should avoid it."),
    (math.inf, "Extremely poor", "Everyone should reduce physical activity outdoors; sensitive groups should avoid "
                                 "outdoor activity."),
]

POLLUTANTS = {
    "pm2_5": "PM2.5 (fine particles)",
    "pm10": "PM10 (coarse particles)",
    "nitrogen_dioxide": "NO2 (nitrogen dioxide)",
    "ozone": "O3 (ozone)",
    "sulphur_dioxide": "SO2 (sulphur dioxide)",
    "carbon_monoxide": "CO (carbon monoxide)",
}
POLLEN = ["alder_pollen", "birch_pollen", "grass_pollen", "mugwort_pollen", "olive_pollen", "ragweed_pollen"]

# Short region names after a comma ("Springfield, IL") mapped to (country code, admin1 name).
REGION_ABBREVIATIONS: Dict[str, List[Tuple[str, str]]] = {}
for _country, _table in {
    "US": "AL Alabama|AK Alaska|AZ Arizona|AR Arkansas|CA California|CO Colorado|CT Connecticut|DE Delaware|"
          "DC District of Columbia|FL Florida|GA Georgia|HI Hawaii|ID Idaho|IL Illinois|IN Indiana|IA Iowa|"
          "KS Kansas|KY Kentucky|LA Louisiana|ME Maine|MD Maryland|MA Massachusetts|MI Michigan|MN Minnesota|"
          "MS Mississippi|MO Missouri|MT Montana|NE Nebraska|NV Nevada|NH New Hampshire|NJ New Jersey|"
          "NM New Mexico|NY New York|NC North Carolina|ND North Dakota|OH Ohio|OK Oklahoma|OR Oregon|"
          "PA Pennsylvania|RI Rhode Island|SC South Carolina|SD South Dakota|TN Tennessee|TX Texas|UT Utah|"
          "VT Vermont|VA Virginia|WA Washington|WV West Virginia|WI Wisconsin|WY Wyoming|PR Puerto Rico",
    "CA": "AB Alberta|BC British Columbia|MB Manitoba|NB New Brunswick|NL Newfoundland and Labrador|"
          "NS Nova Scotia|NT Northwest Territories|NU Nunavut|ON Ontario|PE Prince Edward Island|QC Quebec|"
          "SK Saskatchewan|YT Yukon",
    "AU": "NSW New South Wales|VIC Victoria|QLD Queensland|WA Western Australia|SA South Australia|TAS Tasmania|"
          "NT Northern Territory|ACT Australian Capital Territory",
}.items():
    for _entry in _table.split("|"):
        _abbr, _name = _entry.split(" ", 1)
        REGION_ABBREVIATIONS.setdefault(_abbr.lower(), []).append((_country, _name))

COUNTRY_ALIASES = {
    "usa": "US", "us": "US", "united states of america": "US", "america": "US", "uk": "GB", "great britain": "GB",
    "britain": "GB", "united kingdom": "GB", "uae": "AE", "south korea": "KR", "korea": "KR", "north korea": "KP",
    "russia": "RU", "czechia": "CZ", "czech republic": "CZ", "holland": "NL", "the netherlands": "NL",
}

ZOOM_NAMES = {"country": 3, "state": 5, "region": 5, "county": 8, "city": 10, "town": 12, "village": 13,
              "suburb": 14, "neighbourhood": 14, "neighborhood": 14, "street": 17, "road": 16, "building": 18,
              "address": 18}

_COORDINATES = re.compile(
    r"^\s*\(?\s*([+-]?\d{1,3}(?:\.\d+)?)\s*°?\s*([NSns])?\s*[,;\s]\s*([+-]?\d{1,3}(?:\.\d+)?)\s*°?\s*([EWew])?"
    r"\s*\)?\s*$")
_PLACE_ALIASES = ("location", "city", "address", "name", "q", "query", "place_name")


# --------------------------------------------------------------------------- #
# Small helpers
# --------------------------------------------------------------------------- #
def _normalize(text: Any) -> str:
    """Lower case, no accents, punctuation as spaces: for comparing place names."""
    text = unicodedata.normalize("NFKD", str(text or ""))
    text = "".join(ch for ch in text if not unicodedata.combining(ch)).casefold()
    return " ".join(re.sub(r"[^\w]+", " ", text).split())


def _to_float(value: Any, name: str) -> Optional[float]:
    if value is None or (isinstance(value, str) and not value.strip()):
        return None
    if isinstance(value, bool):
        raise ToolError(f"{name} must be a number.")
    try:
        number = float(str(value).strip().rstrip("°")) if isinstance(value, str) else float(value)
    except (TypeError, ValueError):
        raise ToolError(f"{name} must be a number, not {clip(value, 40)!r}.") from None
    if math.isnan(number) or math.isinf(number):
        raise ToolError(f"{name} must be a finite number.")
    return number


def _to_int(value: Any, default: int, low: int, high: int) -> int:
    if isinstance(value, bool):
        return high if value else low
    try:
        number = int(float(str(value).strip())) if value not in (None, "") else default
    except (TypeError, ValueError):
        number = default
    return max(low, min(number, high))


def _to_bool(value: Any, default: bool = False) -> bool:
    if isinstance(value, bool):
        return value
    if value is None or value == "":
        return default
    if isinstance(value, (int, float)):
        return value != 0
    return str(value).strip().lower() in ("1", "true", "yes", "y", "on")


def _check_range(latitude: float, longitude: float) -> Tuple[float, float]:
    if not -90 <= latitude <= 90:
        raise ToolError(f"Latitude {latitude} is outside -90..90. Did you swap latitude and longitude?")
    if not -180 <= longitude <= 180:
        raise ToolError(f"Longitude {longitude} is outside -180..180.")
    return round(latitude, 5), round(longitude, 5)


def parse_coordinates(value: Any) -> Optional[Tuple[float, float]]:
    """``(lat, lon)`` from "18.52, 73.85", "18.52N 73.85E", [18.52, 73.85] or {"lat": .., "lon": ..}; else None."""
    if isinstance(value, dict):
        lat = next((value[k] for k in ("latitude", "lat") if k in value), None)
        lon = next((value[k] for k in ("longitude", "lon", "lng") if k in value), None)
        if lat is None or lon is None:
            return None
        return _check_range(_to_float(lat, "latitude"), _to_float(lon, "longitude"))
    if isinstance(value, (list, tuple)):
        if len(value) != 2:
            return None
        return _check_range(_to_float(value[0], "latitude"), _to_float(value[1], "longitude"))
    if not isinstance(value, str) or len(value) > 80:
        return None
    match = _COORDINATES.match(value)
    if not match:
        return None
    lat, lat_hemi, lon, lon_hemi = match.groups()
    latitude, longitude = float(lat), float(lon)
    if lat_hemi and lat_hemi.upper() == "S":
        latitude = -abs(latitude)
    if lon_hemi and lon_hemi.upper() == "W":
        longitude = -abs(longitude)
    return _check_range(latitude, longitude)


def compass_point(degrees: Optional[float]) -> Optional[str]:
    """The 16-point compass name of a bearing in degrees (0 = north)."""
    if degrees is None:
        return None
    return COMPASS[int(((degrees % 360) + 11.25) // 22.5) % 16]


def haversine_km(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    phi1, phi2 = math.radians(lat1), math.radians(lat2)
    d_phi, d_lambda = math.radians(lat2 - lat1), math.radians(lon2 - lon1)
    a = math.sin(d_phi / 2) ** 2 + math.cos(phi1) * math.cos(phi2) * math.sin(d_lambda / 2) ** 2
    return 2 * EARTH_RADIUS_KM * math.asin(min(1.0, math.sqrt(a)))


def initial_bearing(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    phi1, phi2 = math.radians(lat1), math.radians(lat2)
    d_lambda = math.radians(lon2 - lon1)
    x = math.sin(d_lambda) * math.cos(phi2)
    y = math.cos(phi1) * math.sin(phi2) - math.sin(phi1) * math.cos(phi2) * math.cos(d_lambda)
    return (math.degrees(math.atan2(x, y)) + 360) % 360


def _band(value: Optional[float], bands: List[Tuple[float, str, str]]) -> Tuple[Optional[str], Optional[str]]:
    if value is None:
        return None, None
    for upper, name, advice in bands:
        if value <= upper:
            return name, advice
    return None, None


def uv_category(uv: Optional[float]) -> Optional[str]:
    if uv is None:
        return None
    if uv < 3:
        return "low"
    if uv < 6:
        return "moderate"
    if uv < 8:
        return "high"
    if uv < 11:
        return "very high"
    return "extreme"


def weather_text(code: Any) -> Optional[str]:
    if code is None:
        return None
    try:
        return WMO_CODES.get(int(code), f"Unknown weather code {code}")
    except (TypeError, ValueError):
        return None


def _language(value: Any) -> str:
    text = str(value or "en").strip().lower()
    return text if re.fullmatch(r"[a-z]{2}", text) else "en"


def _pop_place_aliases(kwargs: Dict[str, Any]) -> Tuple[Any, Any, Any, List[str]]:
    """Place, latitude and longitude passed under other names, and the names of arguments that were ignored."""
    place = next((kwargs.pop(k) for k in _PLACE_ALIASES if kwargs.get(k)), None)
    lat = next((kwargs.pop(k) for k in ("lat",) if k in kwargs), None)
    lon = next((kwargs.pop(k) for k in ("lon", "lng", "long") if k in kwargs), None)
    ignored = sorted(k for k in kwargs if k not in _PLACE_ALIASES)
    return place, lat, lon, ignored


# --------------------------------------------------------------------------- #
# Nominatim: one request per second, cached for a day
# --------------------------------------------------------------------------- #
NOMINATIM_INTERVAL = 1.0
NOMINATIM_TTL = 86400.0
_nominatim_lock = threading.Lock()
_nominatim_last = [0.0]
_nominatim_cache: Dict[str, Tuple[float, Any]] = {}
_sleep = time.sleep  # tests replace this


def clear_nominatim_cache() -> None:
    with _nominatim_lock:
        _nominatim_cache.clear()
        _nominatim_last[0] = 0.0


def _nominatim_get(path: str, params: Dict[str, Any]) -> Any:
    """GET a Nominatim endpoint, at most once a second across all threads of this process, cached for a day."""
    key = json.dumps([path, sorted(params.items())], default=str)
    now = time.monotonic()
    with _nominatim_lock:
        hit = _nominatim_cache.get(key)
        if hit and hit[0] > now:
            return hit[1]
        wait = _nominatim_last[0] + NOMINATIM_INTERVAL - time.monotonic()
        if wait > 0:
            if wait > time_left(30.0) - 5:
                raise ToolError("Nominatim allows one request per second; try again in a moment.")
            _sleep(wait)
        try:
            data = http_get(f"{NOMINATIM_URL}/{path}", params=params, cache_ttl=0, timeout=10.0)
        finally:
            _nominatim_last[0] = time.monotonic()
        if len(_nominatim_cache) > 256:
            for old in sorted(_nominatim_cache, key=lambda k: _nominatim_cache[k][0])[:64]:
                _nominatim_cache.pop(old, None)
        _nominatim_cache[key] = (time.monotonic() + NOMINATIM_TTL, data)
    return data


def _nominatim_search(query: str, limit: int, language: str) -> List[Dict[str, Any]]:
    data = _nominatim_get("search", {"q": query, "format": "jsonv2", "limit": limit, "addressdetails": 1,
                                     "accept-language": language})
    results = []
    for item in data if isinstance(data, list) else []:
        try:
            latitude, longitude = float(item["lat"]), float(item["lon"])
        except (KeyError, TypeError, ValueError):
            continue
        address = item.get("address") or {}
        results.append({
            "name": item.get("name") or clip(item.get("display_name"), 80),
            "label": clip(item.get("display_name"), 200),
            "latitude": round(latitude, 5),
            "longitude": round(longitude, 5),
            "country": address.get("country"),
            "country_code": (address.get("country_code") or "").upper() or None,
            "admin1": address.get("state") or address.get("region"),
            "type": item.get("type"),
            "category": item.get("category"),
        })
    return results


# --------------------------------------------------------------------------- #
# Place resolution (shared by the three tools)
# --------------------------------------------------------------------------- #
def _label(candidate: Dict[str, Any]) -> str:
    if candidate.get("label"):
        return candidate["label"]
    parts = [candidate.get("name")]
    for key in ("admin1", "country"):
        value = candidate.get(key)
        if value and _normalize(value) not in {_normalize(p) for p in parts if p}:
            parts.append(value)
    return ", ".join(p for p in parts if p)


def _candidate(result: Dict[str, Any]) -> Dict[str, Any]:
    """An Open-Meteo geocoding result in this module's shape (no empty fields)."""
    candidate = {
        "name": result.get("name"),
        "latitude": result.get("latitude"),
        "longitude": result.get("longitude"),
        "country": result.get("country"),
        "country_code": result.get("country_code"),
        "admin1": result.get("admin1"),
        "admin2": result.get("admin2"),
        "admin3": result.get("admin3"),
        "admin4": result.get("admin4"),
        "timezone": result.get("timezone"),
        "population": result.get("population"),
        "elevation_m": result.get("elevation"),
        "feature_code": result.get("feature_code"),
    }
    candidate = {k: v for k, v in candidate.items() if v not in (None, "", [])}
    candidate["label"] = _label(candidate)
    return candidate


def _matches(candidate: Dict[str, Any], qualifier: str) -> bool:
    """Whether a qualifier after the comma ("India", "IL", "Maharashtra") fits a candidate."""
    q = _normalize(qualifier)
    if not q:
        return True
    code = (candidate.get("country_code") or "").upper()
    if len(q) == 2 and code == q.upper():
        return True
    if COUNTRY_ALIASES.get(q) == code and code:
        return True
    admin1 = _normalize(candidate.get("admin1"))
    for country, region in REGION_ABBREVIATIONS.get(q.replace(" ", ""), []):
        if code == country and admin1 == _normalize(region):
            return True
    for key in ("country", "admin1", "admin2", "admin3", "admin4"):
        field = _normalize(candidate.get(key))
        if field and (field == q or (len(q) >= 4 and q in field)):
            return True
    return False


def _rank(candidates: List[Dict[str, Any]], qualifiers: List[str]) -> Tuple[List[Dict[str, Any]], Optional[str]]:
    """Candidates that fit the most qualifiers first (the service's order otherwise), and a note if none fit."""
    if not qualifiers:
        return candidates, None
    scored = [(sum(_matches(c, q) for q in qualifiers), i, c) for i, c in enumerate(candidates)]
    scored.sort(key=lambda item: (-item[0], item[1]))
    best = scored[0][0] if scored else 0
    note = None
    if best == 0:
        note = f"No candidate matched {', '.join(qualifiers)!r}; showing the closest names instead."
    elif best < len(qualifiers):
        note = f"No candidate matched all of {', '.join(qualifiers)!r}; showing the best partial matches."
    return [c for _, _, c in scored], note


def _split_query(query: str) -> Tuple[str, List[str]]:
    parts = [p.strip() for p in query.split(",") if p.strip()]
    return (parts[0] if parts else ""), parts[1:4]


def search_places(query: str, count: int = 10, language: str = "en", country_code: str = "",
                  fallback: bool = True) -> Tuple[List[Dict[str, Any]], List[str], str]:
    """Candidates for a place name, best first, plus notes and the source used.

    Open-Meteo is searched for the part before the first comma; later parts ("Pune, Maharashtra, India") rank
    the candidates. Names it does not know (landmarks, street addresses) fall back to Nominatim.
    """
    query = " ".join(str(query or "").split())[:MAX_TEXT]
    name, qualifiers = _split_query(query)
    if len(name) < 2:
        raise ToolError("Give a place name of at least two characters, e.g. 'Pune, India', or coordinates.")
    params: Dict[str, Any] = {"name": name, "count": 20 if qualifiers else max(count, 10), "language": language,
                              "format": "json"}
    code = (country_code or "").strip().upper()
    if re.fullmatch(r"[A-Z]{2}", code):
        params["countryCode"] = code
    data = http_get(GEOCODING_URL, params=params, cache_ttl=86400)
    candidates = [_candidate(r) for r in (data.get("results") or []) if isinstance(r, dict)
                  and r.get("latitude") is not None and r.get("longitude") is not None]
    notes: List[str] = []
    if candidates:
        candidates, note = _rank(candidates, qualifiers)
        if note:
            notes.append(note)
        return candidates[:count], notes, "Open-Meteo geocoding (GeoNames), " + OPEN_METEO_CREDIT
    if not fallback:
        return [], notes, "Open-Meteo geocoding"
    search = query if not code else f"{query}, {code}"
    found = _nominatim_search(search, min(count, 10), language)
    if found:
        notes.append("Open-Meteo knows no place by that name; these results come from OpenStreetMap Nominatim.")
    return found, notes, f"OpenStreetMap Nominatim, {OSM_ATTRIBUTION}"


def resolve_place(place: Any = "", latitude: Any = None, longitude: Any = None,
                  language: str = "en") -> Dict[str, Any]:
    """One place for a name or coordinates: {'label', 'latitude', 'longitude', ..., 'note'?}.

    Raises :class:`ToolError` with a message the model can act on when nothing fits.
    """
    lat, lon = _to_float(latitude, "latitude"), _to_float(longitude, "longitude")
    if (lat is None) != (lon is None):
        raise ToolError("Give both latitude and longitude, or a place name.")
    if lat is not None and lon is not None:
        lat, lon = _check_range(lat, lon)
        return {"label": f"{lat}, {lon}", "latitude": lat, "longitude": lon, "resolved_from": "coordinates"}
    coordinates = parse_coordinates(place)
    if coordinates:
        lat, lon = coordinates
        return {"label": f"{lat}, {lon}", "latitude": lat, "longitude": lon, "resolved_from": "coordinates"}
    if isinstance(place, (dict, list, tuple)):
        raise ToolError("Give the place as a name ('Pune, India') or as 'latitude, longitude'.")
    text = " ".join(str(place or "").split())
    if not text:
        raise ToolError("Give a place name (e.g. 'Pune, India') or latitude and longitude.")
    if len(text) > MAX_TEXT:
        raise ToolError(f"The place name is too long (at most {MAX_TEXT} characters).")
    candidates, notes, source = search_places(text, count=10, language=_language(language))
    if not candidates:
        raise ToolError(f"No place called {text!r} was found. Check the spelling, add the country "
                        "(e.g. 'Springfield, Illinois'), or give latitude and longitude.")
    picked = dict(candidates[0])
    first, qualifiers = _split_query(text)
    others = [c for c in candidates[1:] if _normalize(c.get("name")) == _normalize(first)
              and all(_matches(c, q) for q in qualifiers)]
    if others:
        population = picked.get("population")
        size = f" (population {population:,})" if isinstance(population, int) else ""
        notes.append(f"{text!r} matches several places; picked {picked['label']}{size}. "
                     f"Others: {'; '.join(c['label'] for c in others[:4])}. Add a region or country, or give "
                     "latitude and longitude, to choose another.")
    picked["resolved_from"] = source.split(",")[0]
    if notes:
        picked["note"] = " ".join(notes)
    return picked


def _place_summary(place: Dict[str, Any]) -> Dict[str, Any]:
    keys = ("label", "latitude", "longitude", "country", "admin1", "timezone", "elevation_m", "resolved_from")
    return {k: place[k] for k in keys if place.get(k) is not None}


def _resolve_or_error(place: Any, latitude: Any, longitude: Any, language: str = "en"
                      ) -> Tuple[Optional[Dict[str, Any]], Optional[Dict[str, Any]]]:
    try:
        return resolve_place(place, latitude, longitude, language), None
    except ToolError as exc:
        return None, error_result(str(exc))


def _column(block: Dict[str, Any], name: str, index: int) -> Any:
    values = block.get(name) or []
    return values[index] if index < len(values) else None


# --------------------------------------------------------------------------- #
# Weather forecast
# --------------------------------------------------------------------------- #
CURRENT_VARIABLES = ("temperature_2m,apparent_temperature,relative_humidity_2m,precipitation,weather_code,"
                     "wind_speed_10m,wind_direction_10m,is_day")
DAILY_VARIABLES = ("weather_code,temperature_2m_max,temperature_2m_min,precipitation_sum,"
                   "precipitation_probability_max,wind_speed_10m_max,sunrise,sunset,uv_index_max")
HOURLY_VARIABLES = "temperature_2m,apparent_temperature,precipitation_probability,precipitation,weather_code," \
                   "wind_speed_10m"


def _unit_system(units: Any) -> str:
    text = str(units or "metric").strip().lower()
    if text in ("imperial", "us", "fahrenheit", "f", "°f", "mph", "english"):
        return "imperial"
    return "metric"


def _fmt(value: Any, unit: str = "", digits: int = 1) -> str:
    if value is None:
        return "?"
    number = round(float(value), digits)
    if digits == 0 or number == int(number):
        number = int(round(number))
    return f"{number}{(' ' + unit) if unit and not unit.startswith('°') and unit != '%' else unit}"


def _day_summary(row: Dict[str, Any], units: Dict[str, str]) -> str:
    try:
        day = date.fromisoformat(row["date"]).strftime("%a %d %b")
    except (KeyError, ValueError):
        day = row.get("date", "?")
    parts = [row.get("conditions") or "Unknown conditions"]
    if row.get("temp_min") is not None or row.get("temp_max") is not None:
        parts.append(f"{_fmt(row.get('temp_min'))}–{_fmt(row.get('temp_max'), units['temperature'])}")
    precipitation = row.get("precipitation_sum")
    probability = row.get("precipitation_probability_max")
    if precipitation is not None or probability is not None:
        text = f"precipitation {_fmt(precipitation, units['precipitation'], 2)}"
        if probability is not None:
            text += f" ({_fmt(probability, '%', 0)} chance)"
        parts.append(text)
    if row.get("wind_speed_max") is not None:
        parts.append(f"wind up to {_fmt(row['wind_speed_max'], units['wind_speed'], 0)}")
    if row.get("uv_index_max") is not None:
        parts.append(f"UV {_fmt(row['uv_index_max'])} ({uv_category(row['uv_index_max'])})")
    return f"{day}: " + ", ".join(parts) + "."


def _clock(value: Any) -> Optional[str]:
    text = str(value or "")
    return text.split("T", 1)[1] if "T" in text else (text or None)


class Weather_Forecast_Tool(BaseTool):
    tool_category = "Geo & weather"
    load_with_all = False

    def __init__(self) -> None:
        super().__init__(
            tool_name="Weather_Forecast_Tool",
            tool_description="Current weather and a 1-16 day daily forecast (optionally the next 1-48 hours) for a "
                             "place name or coordinates, from Open-Meteo: temperature, feels-like, humidity, "
                             "precipitation and its probability, wind, sunrise/sunset and UV, with weather codes "
                             "as text and a one-line summary per day. For pollution or pollen use "
                             "Air_Quality_Tool; to look up coordinates or time zones use Geocoding_Tool.",
            tool_version="1.0.0",
            input_types={
                "place": "str - A place name, e.g. 'Pune, India' or 'Springfield, IL', or coordinates "
                         "'18.52, 73.85'. Ambiguous names pick the most relevant place and say so in 'note'.",
                "latitude": "float - Latitude in degrees (instead of place).",
                "longitude": "float - Longitude in degrees (with latitude).",
                "days": "int - Days of daily forecast, 1-16 (default 7).",
                "units": "str - 'metric' (°C, km/h, mm; default) or 'imperial' (°F, mph, inch).",
                "hours": "int - Also return the next N hourly steps, 0-48 (default 0 = none).",
            },
            output_type="dict - {'place': {...}, 'note'?: str, 'timezone': str, 'units': {...}, 'headline': str, "
                        "'current': {...}, 'daily': [{'date', 'conditions', 'temp_min', 'temp_max', "
                        "'precipitation_sum', 'precipitation_probability_max', 'wind_speed_max', 'sunrise', "
                        "'sunset', 'uv_index_max', 'summary'}], 'hourly'?: [...], 'source': str}; "
                        "{'error': ...} on failure.",
            demo_commands=[
                {"command": 'execution = tool.execute(place="Pune, India")',
                 "description": "Current weather and a 7-day forecast for Pune."},
                {"command": 'execution = tool.execute(place="Chicago, IL", days=3, units="imperial", hours=24)',
                 "description": "A 3-day forecast in °F/mph/inch plus the next 24 hours, hour by hour."},
                {"command": 'execution = tool.execute(latitude=48.8566, longitude=2.3522, days=1)',
                 "description": "Today's weather at coordinates."},
            ],
            user_metadata={
                "limitation": "Model forecasts (Open-Meteo blends national weather models), reliable for a few days "
                              "and indicative beyond about a week; values are for a grid cell of a few km, not a "
                              "station. No historical weather, no severe-weather warnings. Ambiguous names "
                              "('Springfield') resolve to the most populous match unless a region or country is "
                              "added.",
                "best_practice": "Add the country or region to a place name, or pass coordinates. Read 'note' to "
                                 "see which place was picked. Use 'summary' lines for a quick answer and the "
                                 "fields for exact values; ask for 'hours' only when the question is about "
                                 "today or tomorrow by the hour.",
            },
        )

    def execute(self, place: Any = "", latitude: Any = None, longitude: Any = None, days: Any = 7,
                units: str = "metric", hours: Any = 0, **kwargs: Any) -> Dict[str, Any]:
        hourly = kwargs.pop("hourly", None)
        if hourly is not None and not hours:
            hours = 24 if _to_bool(hourly) else 0
        if hours is True:
            hours = 24
        alias_place, alias_lat, alias_lon, ignored = _pop_place_aliases(kwargs)
        resolved, error = _resolve_or_error(place or alias_place, latitude if latitude is not None else alias_lat,
                                            longitude if longitude is not None else alias_lon)
        if error:
            return error
        days = _to_int(days, 7, 1, 16)
        hours = _to_int(hours, 0, 0, 48)
        system = _unit_system(units)
        params: Dict[str, Any] = {
            "latitude": resolved["latitude"], "longitude": resolved["longitude"], "current": CURRENT_VARIABLES,
            "daily": DAILY_VARIABLES, "timezone": "auto", "forecast_days": days,
        }
        if hours:
            params.update({"hourly": HOURLY_VARIABLES, "forecast_hours": hours})
        if system == "imperial":
            params.update({"temperature_unit": "fahrenheit", "wind_speed_unit": "mph", "precipitation_unit": "inch"})
        try:
            data = http_get(FORECAST_URL, params=params, cache_ttl=600)
        except ToolError as exc:
            return error_result(str(exc), place=_place_summary(resolved))
        if not isinstance(data, dict) or data.get("error"):
            reason = data.get("reason") if isinstance(data, dict) else None
            return error_result(f"Open-Meteo could not make this forecast: {clip(reason or 'no data', 200)}")
        return self._format(resolved, data, system, ignored)

    @staticmethod
    def _format(resolved: Dict[str, Any], data: Dict[str, Any], system: str, ignored: List[str]) -> Dict[str, Any]:
        current_units = data.get("current_units") or {}
        daily_units = data.get("daily_units") or {}
        units = {
            "system": system,
            "temperature": current_units.get("temperature_2m") or ("°F" if system == "imperial" else "°C"),
            "wind_speed": current_units.get("wind_speed_10m") or ("mp/h" if system == "imperial" else "km/h"),
            "precipitation": current_units.get("precipitation") or daily_units.get("precipitation_sum")
            or ("inch" if system == "imperial" else "mm"),
        }
        current_raw = data.get("current") or {}
        current = {
            "time": current_raw.get("time"),
            "temperature": current_raw.get("temperature_2m"),
            "feels_like": current_raw.get("apparent_temperature"),
            "humidity_percent": current_raw.get("relative_humidity_2m"),
            "precipitation": current_raw.get("precipitation"),
            "weather_code": current_raw.get("weather_code"),
            "conditions": weather_text(current_raw.get("weather_code")),
            "wind_speed": current_raw.get("wind_speed_10m"),
            "wind_direction_deg": current_raw.get("wind_direction_10m"),
            "wind_from": compass_point(current_raw.get("wind_direction_10m")),
            "is_day": None if current_raw.get("is_day") is None else bool(current_raw.get("is_day")),
        }
        current = {k: v for k, v in current.items() if v is not None}
        headline = (f"Now at {resolved['label']}: {_fmt(current.get('temperature'), units['temperature'])} "
                    f"(feels like {_fmt(current.get('feels_like'), units['temperature'])}), "
                    f"{(current.get('conditions') or 'conditions unknown').lower()}, humidity "
                    f"{_fmt(current.get('humidity_percent'), '%', 0)}, wind "
                    f"{_fmt(current.get('wind_speed'), units['wind_speed'], 0)}"
                    + (f" from {current['wind_from']}" if current.get("wind_from") else "") + ".")

        daily_raw = data.get("daily") or {}
        daily: List[Dict[str, Any]] = []
        for i, day in enumerate(daily_raw.get("time") or []):
            row = {
                "date": day,
                "conditions": weather_text(_column(daily_raw, "weather_code", i)),
                "temp_min": _column(daily_raw, "temperature_2m_min", i),
                "temp_max": _column(daily_raw, "temperature_2m_max", i),
                "precipitation_sum": _column(daily_raw, "precipitation_sum", i),
                "precipitation_probability_max": _column(daily_raw, "precipitation_probability_max", i),
                "wind_speed_max": _column(daily_raw, "wind_speed_10m_max", i),
                "sunrise": _clock(_column(daily_raw, "sunrise", i)),
                "sunset": _clock(_column(daily_raw, "sunset", i)),
                "uv_index_max": _column(daily_raw, "uv_index_max", i),
            }
            row = {k: v for k, v in row.items() if v is not None}
            row["summary"] = _day_summary(row, units)
            daily.append(row)

        hourly_raw = data.get("hourly") or {}
        hourly: List[Dict[str, Any]] = []
        for i, moment in enumerate(hourly_raw.get("time") or []):
            row = {
                "time": moment,
                "temp": _column(hourly_raw, "temperature_2m", i),
                "feels_like": _column(hourly_raw, "apparent_temperature", i),
                "conditions": weather_text(_column(hourly_raw, "weather_code", i)),
                "precip_prob": _column(hourly_raw, "precipitation_probability", i),
                "precip": _column(hourly_raw, "precipitation", i),
                "wind": _column(hourly_raw, "wind_speed_10m", i),
            }
            hourly.append({k: v for k, v in row.items() if v is not None})

        result: Dict[str, Any] = {"place": _place_summary(resolved)}
        if resolved.get("note"):
            result["note"] = resolved["note"]
        result.update({
            "timezone": data.get("timezone"),
            "elevation_m": data.get("elevation"),
            "units": units,
            "headline": headline,
            "current": current,
            "daily": daily,
        })
        if hourly:
            result["hourly"] = hourly
        if ignored:
            result["ignored_arguments"] = ignored
        result["source"] = f"Open-Meteo forecast API ({FORECAST_URL}), weather data by {OPEN_METEO_CREDIT}"
        return _fit_budget(result)


def _fit_budget(result: Dict[str, Any]) -> Dict[str, Any]:
    """Shrink a forecast to about RESULT_BUDGET characters: shorter daily rows first, then fewer hourly rows."""
    def size() -> int:
        return len(json.dumps(result, ensure_ascii=False, default=str))

    if size() <= RESULT_BUDGET:
        return result
    keep = ("date", "summary", "sunrise", "sunset")
    result["daily"] = [{k: row[k] for k in keep if k in row} for row in result["daily"]]
    hourly = result.get("hourly") or []
    dropped = 0
    while hourly and size() > RESULT_BUDGET - 100:  # room for the note
        hourly.pop()
        dropped += 1
    if dropped:
        result["hourly_note"] = f"{dropped} later hourly steps were left out to keep the result short."
    return result


# --------------------------------------------------------------------------- #
# Air quality
# --------------------------------------------------------------------------- #
AIR_CURRENT = ["us_aqi", "european_aqi", *POLLUTANTS, "uv_index",
               *[f"us_aqi_{p}" for p in POLLUTANTS], *[f"european_aqi_{p}" for p in POLLUTANTS if p != "carbon_monoxide"]]


def _dominant(values: Dict[str, Any], prefix: str) -> Optional[str]:
    sub = {p: values.get(f"{prefix}_{p}") for p in POLLUTANTS}
    sub = {p: v for p, v in sub.items() if isinstance(v, (int, float))}
    if not sub:
        return None
    best = max(sub, key=lambda p: sub[p])
    return POLLUTANTS[best]


def _index_block(value: Any, bands: List[Tuple[float, str, str]], dominant: Optional[str]) -> Optional[Dict[str, Any]]:
    if not isinstance(value, (int, float)):
        return None
    category, advice = _band(value, bands)
    block = {"value": value, "category": category, "health_advice": advice}
    if dominant:
        block["dominant_pollutant"] = dominant
    return block


class Air_Quality_Tool(BaseTool):
    tool_category = "Geo & weather"
    load_with_all = False

    def __init__(self) -> None:
        super().__init__(
            tool_name="Air_Quality_Tool",
            tool_description="Air quality now and for the next 1-5 days at a place name or coordinates, from the "
                             "Open-Meteo air-quality API (CAMS models): US AQI and European AQI with category and "
                             "health advice, the dominant pollutant, PM2.5/PM10/NO2/O3/SO2/CO concentrations, UV "
                             "index, each day's maximum AQI, and pollen (Europe only). For temperature, rain or "
                             "wind use Weather_Forecast_Tool.",
            tool_version="1.0.0",
            input_types={
                "place": "str - A place name, e.g. 'Delhi, India', or coordinates '28.61, 77.21'.",
                "latitude": "float - Latitude in degrees (instead of place).",
                "longitude": "float - Longitude in degrees (with latitude).",
                "days": "int - Days of forecast for the daily maximum AQI, 1-5 (default 3).",
                "include_pollen": "bool - Include pollen counts where available (Europe; default True).",
            },
            output_type="dict - {'place': {...}, 'note'?: str, 'current': {'time', 'us_aqi': {'value', "
                        "'category', 'health_advice', 'dominant_pollutant'}, 'european_aqi': {...}, "
                        "'pollutants_ug_m3': {...}, 'uv_index'}, 'daily_max': [{'date', 'us_aqi_max', "
                        "'us_category', 'european_aqi_max', 'european_category', 'peak_time'}], 'pollen'?: {...}, "
                        "'data_note': str, 'source': str}; {'error': ...} on failure.",
            demo_commands=[
                {"command": 'execution = tool.execute(place="Delhi, India")',
                 "description": "Current AQI with health advice and a 3-day outlook for Delhi."},
                {"command": 'execution = tool.execute(place="Berlin, Germany", days=5, include_pollen=True)',
                 "description": "Air quality and birch/grass pollen for Berlin over five days."},
                {"command": 'execution = tool.execute(latitude=34.05, longitude=-118.24, days=1)',
                 "description": "Today's air quality at coordinates in Los Angeles."},
            ],
            user_metadata={
                "limitation": "Model-based estimates on a grid of about 11 km in Europe and 40 km elsewhere, not "
                              "readings from monitoring stations; local sources such as traffic or smoke can make "
                              "real values differ. Pollen is forecast only for Europe. US AQI here uses hourly "
                              "model values, not the EPA's official NowCast.",
                "best_practice": "Quote the category and advice for the index the user knows (US AQI in the "
                                 "Americas and Asia, European AQI in Europe) and say it is a model estimate. Pair "
                                 "with Weather_Forecast_Tool for outdoor plans.",
            },
        )

    def execute(self, place: Any = "", latitude: Any = None, longitude: Any = None, days: Any = 3,
                include_pollen: Any = True, **kwargs: Any) -> Dict[str, Any]:
        alias_place, alias_lat, alias_lon, ignored = _pop_place_aliases(kwargs)
        resolved, error = _resolve_or_error(place or alias_place, latitude if latitude is not None else alias_lat,
                                            longitude if longitude is not None else alias_lon)
        if error:
            return error
        days = _to_int(days, 3, 1, 5)
        pollen = _to_bool(include_pollen, True)
        current_vars = AIR_CURRENT + (POLLEN if pollen else [])
        params = {
            "latitude": resolved["latitude"], "longitude": resolved["longitude"], "current": ",".join(current_vars),
            "hourly": "us_aqi,european_aqi" + ("," + ",".join(POLLEN) if pollen else ""),
            "forecast_days": days, "timezone": "auto",
        }
        try:
            data = http_get(AIR_QUALITY_URL, params=params, cache_ttl=900)
        except ToolError as exc:
            return error_result(str(exc), place=_place_summary(resolved))
        if not isinstance(data, dict) or data.get("error"):
            reason = data.get("reason") if isinstance(data, dict) else None
            return error_result(f"Open-Meteo has no air-quality data here: {clip(reason or 'no data', 200)}")
        return self._format(resolved, data, pollen, ignored)

    @staticmethod
    def _format(resolved: Dict[str, Any], data: Dict[str, Any], pollen: bool, ignored: List[str]) -> Dict[str, Any]:
        raw = data.get("current") or {}
        current: Dict[str, Any] = {"time": raw.get("time")}
        us = _index_block(raw.get("us_aqi"), US_AQI_BANDS, _dominant(raw, "us_aqi"))
        eu = _index_block(raw.get("european_aqi"), EU_AQI_BANDS, _dominant(raw, "european_aqi"))
        if us:
            current["us_aqi"] = us
        if eu:
            current["european_aqi"] = eu
        current["pollutants_ug_m3"] = {POLLUTANTS[p].split(" ")[0]: raw.get(p) for p in POLLUTANTS
                                       if raw.get(p) is not None}
        if raw.get("uv_index") is not None:
            current["uv_index"] = raw["uv_index"]
            current["uv_category"] = uv_category(raw["uv_index"])

        hourly = data.get("hourly") or {}
        per_day: Dict[str, Dict[str, Any]] = {}
        for i, moment in enumerate(hourly.get("time") or []):
            day = per_day.setdefault(str(moment)[:10], {"date": str(moment)[:10]})
            us_value = _column(hourly, "us_aqi", i)
            eu_value = _column(hourly, "european_aqi", i)
            if isinstance(us_value, (int, float)) and us_value > day.get("us_aqi_max", -1):
                day["us_aqi_max"] = us_value
                day["peak_time"] = _clock(moment)
            if isinstance(eu_value, (int, float)) and eu_value > day.get("european_aqi_max", -1):
                day["european_aqi_max"] = eu_value
            if pollen:
                for name in POLLEN:
                    value = _column(hourly, name, i)
                    key = f"{name.split('_')[0]}_max"
                    if isinstance(value, (int, float)) and value > day.get(key, -1):
                        day[key] = value
        daily_max = []
        for day in per_day.values():
            if "us_aqi_max" not in day and "european_aqi_max" not in day:
                continue
            if "us_aqi_max" in day:
                day["us_category"] = _band(day["us_aqi_max"], US_AQI_BANDS)[0]
            if "european_aqi_max" in day:
                day["european_category"] = _band(day["european_aqi_max"], EU_AQI_BANDS)[0]
            daily_max.append(day)

        result: Dict[str, Any] = {"place": _place_summary(resolved)}
        if resolved.get("note"):
            result["note"] = resolved["note"]
        result.update({"timezone": data.get("timezone"), "current": current, "daily_max": daily_max})
        if pollen:
            values = {name.split("_")[0]: raw.get(name) for name in POLLEN if raw.get(name) is not None}
            if values:
                result["pollen"] = {"unit": "grains/m³", "current": values,
                                    "note": "Daily pollen maxima are in daily_max as <species>_max."}
            else:
                result["pollen"] = {"note": "No pollen forecast here: Open-Meteo forecasts pollen only for Europe."}
                for day in daily_max:
                    for name in POLLEN:
                        day.pop(f"{name.split('_')[0]}_max", None)
        if not us and not eu:
            result["error"] = "Open-Meteo returned no air-quality index for this place."
        if ignored:
            result["ignored_arguments"] = ignored
        result["data_note"] = ("Model-based estimates (Copernicus CAMS via Open-Meteo), not station measurements. "
                               "US AQI: 0-50 good ... 301+ hazardous; European AQI: 0-20 good ... 100+ extremely "
                               "poor. Daily maxima are per local calendar day.")
        result["source"] = f"Open-Meteo air-quality API ({AIR_QUALITY_URL}), {OPEN_METEO_CREDIT}"
        return result


# --------------------------------------------------------------------------- #
# Geocoding, reverse geocoding, distance and time zones
# --------------------------------------------------------------------------- #
def _zoom(value: Any) -> int:
    if isinstance(value, str) and _normalize(value) in ZOOM_NAMES:
        return ZOOM_NAMES[_normalize(value)]
    return _to_int(value, 18, 3, 18)


def _offset_text(seconds: Any) -> Optional[str]:
    if not isinstance(seconds, (int, float)):
        return None
    sign = "+" if seconds >= 0 else "-"
    minutes = int(abs(seconds)) // 60
    return f"UTC{sign}{minutes // 60:02d}:{minutes % 60:02d}"


class Geocoding_Tool(BaseTool):
    tool_category = "Geo & weather"
    load_with_all = False

    def __init__(self) -> None:
        super().__init__(
            tool_name="Geocoding_Tool",
            tool_description="Places and coordinates: 'search' turns a place name into candidates with latitude, "
                             "longitude, country, admin areas, time zone, population and elevation (Open-Meteo, "
                             "with an OpenStreetMap fallback for landmarks); 'reverse' turns coordinates into an "
                             "address (OpenStreetMap Nominatim); 'distance' gives the great-circle distance (km and "
                             "miles) and compass bearing between two places; 'timezone' gives a place's time zone, "
                             "UTC offset and local time. For weather use Weather_Forecast_Tool.",
            tool_version="1.0.0",
            input_types={
                "action": "str - 'search', 'reverse', 'distance' or 'timezone'. Default: 'distance' when 'to' is "
                          "given, 'reverse' for coordinates, else 'search'.",
                "query": "str - A place name ('Pune, India', 'Eiffel Tower') or coordinates ('18.52, 73.85'). The "
                         "origin for 'distance'.",
                "latitude": "float - Latitude in degrees (instead of query, for 'reverse', 'timezone' or the "
                            "'distance' origin).",
                "longitude": "float - Longitude in degrees (with latitude).",
                "to": "str - The destination for 'distance': a place name or 'lat, lon'.",
                "count": "int - Candidates for 'search', 1-20 (default 5).",
                "country_code": "str - Limit 'search' to an ISO country code, e.g. 'US'.",
                "zoom": "int|str - Detail for 'reverse', 3 (country) to 18 (building; default), or 'city', "
                        "'suburb', 'street', 'building'.",
                "language": "str - Two-letter language for names (default 'en').",
            },
            output_type="dict - search: {'query', 'candidates': [{'label', 'latitude', 'longitude', 'country', "
                        "'admin1', 'timezone', 'population', 'elevation_m', ...}], 'source'}; reverse: "
                        "{'display_name', 'address': {...}, 'attribution', ...}; distance: {'from', 'to', "
                        "'distance_km', 'distance_miles', 'initial_bearing_deg', 'compass'}; timezone: "
                        "{'timezone', 'utc_offset', 'local_time', ...}; {'error': ...} on failure.",
            demo_commands=[
                {"command": 'execution = tool.execute(action="search", query="Springfield", count=5)',
                 "description": "List places called Springfield with coordinates and admin areas."},
                {"command": 'execution = tool.execute(action="reverse", latitude=48.8584, longitude=2.2945)',
                 "description": "The address at a pair of coordinates."},
                {"command": 'execution = tool.execute(action="distance", query="Pune, India", to="Mumbai, India")',
                 "description": "Straight-line distance and bearing from Pune to Mumbai."},
                {"command": 'execution = tool.execute(action="timezone", query="Auckland, New Zealand")',
                 "description": "Time zone, current UTC offset and local time in Auckland."},
            ],
            user_metadata={
                "limitation": "Open-Meteo search knows place names (cities, towns, regions, some landmarks), not "
                              "street addresses; Nominatim covers those but allows one request per second, so "
                              "reverse lookups and landmark searches may wait a second. Distances are great-circle "
                              "('as the crow flies'), not road or travel distances. Offsets are for now and change "
                              "with daylight saving time.",
                "best_practice": "Add the region or country after a comma to pick among namesakes ('Paris, TX'). "
                                 "Use 'search' first when a name may be ambiguous and pass the chosen coordinates "
                                 "on to other tools. Credit OpenStreetMap when quoting a reverse address.",
            },
        )

    def execute(self, action: str = "", query: Any = "", latitude: Any = None, longitude: Any = None, to: Any = "",
                count: Any = 5, country_code: str = "", zoom: Any = 18, language: str = "en",
                **kwargs: Any) -> Dict[str, Any]:
        for alias in ("destination", "to_place", "place_b"):
            if not to and kwargs.get(alias):
                to = kwargs.pop(alias)
        for alias in ("origin", "from_place", "place_a", "place"):
            if not query and kwargs.get(alias):
                query = kwargs.pop(alias)
        alias_place, alias_lat, alias_lon, ignored = _pop_place_aliases(kwargs)
        query = query or alias_place or ""
        latitude = latitude if latitude is not None else alias_lat
        longitude = longitude if longitude is not None else alias_lon
        language = _language(language)
        action = _normalize(action).replace(" ", "_")
        has_coordinates = (latitude not in (None, "") and longitude not in (None, "")) or bool(
            _safe_coordinates(query))
        if not action:
            action = "distance" if to else ("reverse" if has_coordinates else "search")
        aliases = {"forward": "search", "geocode": "search", "find": "search", "lookup": "search",
                   "reverse_geocode": "reverse", "address": "reverse", "distance_between": "distance",
                   "bearing": "distance", "time_zone": "timezone", "tz": "timezone"}
        action = aliases.get(action, action)
        try:
            if action == "search":
                result = self._search(query, latitude, longitude, count, country_code, language)
            elif action == "reverse":
                result = self._reverse(query, latitude, longitude, zoom, language)
            elif action == "distance":
                result = self._distance(query, latitude, longitude, to, language)
            elif action == "timezone":
                result = self._timezone(query, latitude, longitude, language)
            else:
                return error_result(f"Unknown action {action!r}. Use 'search', 'reverse', 'distance' or 'timezone'.")
        except ToolError as exc:
            return error_result(str(exc), action=action)
        if ignored:
            result["ignored_arguments"] = ignored
        return result

    # ------------------------------------------------------------------ #
    @staticmethod
    def _search(query: Any, latitude: Any, longitude: Any, count: Any, country_code: str,
                language: str) -> Dict[str, Any]:
        text = " ".join(str(query or "").split())
        if _safe_coordinates(text) or (not text and latitude not in (None, "") and longitude not in (None, "")):
            return Geocoding_Tool._reverse(text, latitude, longitude, 18, language)
        if not text:
            raise ToolError("Give a place name to search for, e.g. query='Springfield, Illinois'.")
        if len(text) > MAX_TEXT:
            raise ToolError(f"The query is too long (at most {MAX_TEXT} characters).")
        count = _to_int(count, 5, 1, 20)
        candidates, notes, source = search_places(text, count=count, language=language, country_code=country_code)
        result: Dict[str, Any] = {"action": "search", "query": text, "count": len(candidates),
                                  "candidates": candidates}
        if not candidates:
            notes.append("No place found. Check the spelling, try the local name, or drop words after the comma.")
        if notes:
            result["note"] = " ".join(notes)
        result["source"] = source
        if "Nominatim" in source:
            result["attribution"] = OSM_ATTRIBUTION
        return result

    @staticmethod
    def _reverse(query: Any, latitude: Any, longitude: Any, zoom: Any, language: str) -> Dict[str, Any]:
        lat, lon = _to_float(latitude, "latitude"), _to_float(longitude, "longitude")
        if lat is None or lon is None:
            coordinates = _safe_coordinates(query)
            if not coordinates:
                raise ToolError("Give latitude and longitude (or query='lat, lon') to look up an address.")
            lat, lon = coordinates
        lat, lon = _check_range(lat, lon)
        zoom_level = _zoom(zoom)
        data = _nominatim_get("reverse", {"format": "jsonv2", "lat": lat, "lon": lon, "zoom": zoom_level,
                                          "addressdetails": 1, "accept-language": language})
        if not isinstance(data, dict) or data.get("error"):
            raise ToolError(f"No address was found at {lat}, {lon} (open water or an unmapped area?).")
        address = data.get("address") or {}
        result = {
            "action": "reverse",
            "latitude": lat,
            "longitude": lon,
            "zoom": zoom_level,
            "display_name": clip(data.get("display_name"), 300),
            "name": data.get("name") or None,
            "category": data.get("category"),
            "type": data.get("type"),
            "address": {k: clip(v, 120) for k, v in list(address.items())[:20] if isinstance(v, str)},
            "matched_point": {"latitude": _maybe_float(data.get("lat")), "longitude": _maybe_float(data.get("lon"))},
            "osm_object": f"{data.get('osm_type')}/{data.get('osm_id')}" if data.get("osm_id") else None,
            "attribution": OSM_ATTRIBUTION,
            "source": f"OpenStreetMap Nominatim ({NOMINATIM_URL}/reverse)",
        }
        return {k: v for k, v in result.items() if v not in (None, "", {})}

    @staticmethod
    def _distance(query: Any, latitude: Any, longitude: Any, to: Any, language: str) -> Dict[str, Any]:
        if not to:
            raise ToolError("Give the destination in 'to' (a place name or 'lat, lon') and the origin in 'query' "
                            "or latitude/longitude.")
        origin = resolve_place(query, latitude, longitude, language)
        destination = resolve_place(to, None, None, language)
        km = haversine_km(origin["latitude"], origin["longitude"], destination["latitude"], destination["longitude"])
        result: Dict[str, Any] = {
            "action": "distance",
            "from": _place_summary(origin),
            "to": _place_summary(destination),
            "distance_km": round(km, 2),
            "distance_miles": round(km / 1.609344, 2),
            "distance_nautical_miles": round(km / 1.852, 2),
        }
        if km > 0.001:
            bearing = initial_bearing(origin["latitude"], origin["longitude"], destination["latitude"],
                                      destination["longitude"])
            result["initial_bearing_deg"] = round(bearing, 1)
            result["compass"] = compass_point(bearing)
        notes = [f"From: {origin['note']}" if origin.get("note") else "",
                 f"To: {destination['note']}" if destination.get("note") else ""]
        if any(notes):
            result["note"] = " ".join(n for n in notes if n)
        result["method"] = ("Great-circle (haversine) distance on a sphere of radius 6371 km, 'as the crow flies'; "
                            "road and flight distances are longer. The bearing is the initial heading from the "
                            "origin (0° = north).")
        result["source"] = "Computed locally; places resolved with Open-Meteo geocoding"
        return result

    @staticmethod
    def _timezone(query: Any, latitude: Any, longitude: Any, language: str) -> Dict[str, Any]:
        place = resolve_place(query, latitude, longitude, language)
        result: Dict[str, Any] = {"action": "timezone", "place": _place_summary(place)}
        if place.get("note"):
            result["note"] = place["note"]
        try:
            data = http_get(FORECAST_URL, params={"latitude": place["latitude"], "longitude": place["longitude"],
                                                  "timezone": "auto", "forecast_days": 1}, cache_ttl=3600)
        except ToolError as exc:
            if not place.get("timezone"):
                raise
            data = {}
            result["warning"] = f"Could not get the current UTC offset: {exc}"
        if not isinstance(data, dict):
            data = {}
        zone = data.get("timezone") or place.get("timezone")
        if not zone:
            raise ToolError("No time zone was found for this place.")
        result["timezone"] = zone
        if place.get("timezone") and data.get("timezone") and place["timezone"] != data["timezone"]:
            result["geocoder_timezone"] = place["timezone"]
        seconds = data.get("utc_offset_seconds")
        if isinstance(seconds, (int, float)):
            local = datetime.now(timezone.utc) + timedelta(seconds=seconds)
            result.update({
                "abbreviation": data.get("timezone_abbreviation"),
                "utc_offset": _offset_text(seconds),
                "utc_offset_seconds": int(seconds),
                "local_time": local.strftime("%Y-%m-%dT%H:%M"),
                "local_weekday": local.strftime("%A"),
            })
        result["offset_note"] = "The offset is the one in force now; it can change with daylight saving time."
        result["source"] = f"Open-Meteo ({FORECAST_URL}, timezone=auto), {OPEN_METEO_CREDIT}"
        return result


def _safe_coordinates(value: Any) -> Optional[Tuple[float, float]]:
    try:
        return parse_coordinates(value)
    except ToolError:
        return None


def _maybe_float(value: Any) -> Optional[float]:
    try:
        return round(float(value), 6)
    except (TypeError, ValueError):
        return None
