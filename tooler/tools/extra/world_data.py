"""Country facts, public holidays and World Bank development indicators (three keyless "Knowledge" tools).

* Country_Info_Tool: country profiles from the REST Countries v3.1 dataset. restcountries.com retired its keyless
  v3.1 API (its v5 API needs a key), so the tool loads the same v3.1 data (~0.8 MB, cached a day) from the public
  mirror of the University of Helsinki's Full Stack Open course, falling back to the mledoze/countries dataset on
  GitHub, which lacks population, time zones, driving side and start of week.
* Public_Holidays_Tool: Nager.Date API v3 (date.nager.at): holidays, next holidays, long weekends, holiday checks for
  the ~120 countries it covers.
* World_Bank_Indicator_Tool: World Bank Indicators API v2 (api.worldbank.org): yearly time series for ~47 named
  indicators (aliases) or any World Development Indicators code, for up to 10 countries or aggregates.

No keys are needed. Country lists and big datasets are cached for a day per process.
"""

from __future__ import annotations

import datetime as dt
import re
import threading
import time
import unicodedata
from typing import Any, Callable, Dict, List, Optional, Tuple

from ..base import BaseTool
from ._common import ToolError, clip, error_result, http_get

DAY = 86400.0
COUNTRIES_URL = "https://studies.cs.helsinki.fi/restcountries/api/all"
COUNTRIES_FALLBACK_URL = "https://raw.githubusercontent.com/mledoze/countries/master/countries.json"
NAGER = "https://date.nager.at/api/v3"
WB = "https://api.worldbank.org/v2"

_STORE: Dict[str, Tuple[float, Any]] = {}
_STORE_LOCK = threading.Lock()


def _stored(key: str, loader: Callable[[], Any], ttl: float = DAY) -> Any:
    """``loader()`` cached in this module for ``ttl`` seconds (for slimmed copies of big downloads)."""
    with _STORE_LOCK:
        hit = _STORE.get(key)
        if hit and hit[0] > time.monotonic():
            return hit[1]
    value = loader()
    with _STORE_LOCK:
        _STORE[key] = (time.monotonic() + ttl, value)
    return value


def _norm(text: Any) -> str:
    text = unicodedata.normalize("NFKD", str(text or "")[:120]).encode("ascii", "ignore").decode()
    text = re.sub(r"[^a-z0-9]+", " ", text.lower()).strip()
    text = re.sub(r"\bst\b", "saint", text)
    return text[4:] if text.startswith("the ") else text


def _as_list(value: Any) -> List[str]:
    if value is None:
        return []
    if isinstance(value, (list, tuple, set)):
        return [str(v).strip() for v in value if str(v).strip()]
    text = str(value)
    parts = text.split(";") if ";" in text else text.split(",")
    return [p.strip() for p in parts if p.strip()]


def _int(value: Any, default: int) -> int:
    try:
        return int(float(str(value).strip()))
    except (TypeError, ValueError):
        return default


# Common names that the datasets spell differently, as ISO 3166-1 alpha-2 codes.
_ALIASES = {
    "usa": "US", "us": "US", "u s a": "US", "united states": "US", "united states of america": "US", "america": "US",
    "uk": "GB", "united kingdom": "GB", "great britain": "GB", "britain": "GB", "england": "GB", "scotland": "GB",
    "wales": "GB", "northern ireland": "GB", "russia": "RU", "south korea": "KR", "korea south": "KR",
    "republic of korea": "KR", "north korea": "KP", "dprk": "KP", "iran": "IR", "syria": "SY", "laos": "LA",
    "vietnam": "VN", "viet nam": "VN", "turkey": "TR", "turkiye": "TR", "czech republic": "CZ", "czechia": "CZ",
    "slovakia": "SK", "kyrgyzstan": "KG", "egypt": "EG", "venezuela": "VE", "yemen": "YE", "drc": "CD",
    "dr congo": "CD", "democratic republic of the congo": "CD", "congo kinshasa": "CD", "republic of the congo": "CG",
    "congo brazzaville": "CG", "ivory coast": "CI", "cote d ivoire": "CI", "cape verde": "CV", "cabo verde": "CV",
    "east timor": "TL", "timor leste": "TL", "burma": "MM", "swaziland": "SZ", "macedonia": "MK", "holland": "NL",
    "hong kong": "HK", "macau": "MO", "macao": "MO", "palestine": "PS", "vatican": "VA", "holy see": "VA",
    "micronesia": "FM", "bahamas": "BS", "gambia": "GM", "brunei": "BN", "moldova": "MD", "bolivia": "BO",
    "tanzania": "TZ", "uae": "AE", "emirates": "AE", "bosnia": "BA", "deutschland": "DE", "espana": "ES",
    "prc": "CN", "kosovo": "XK", "saint lucia": "LC", "saint kitts": "KN", "saint vincent": "VC",
}
# World Bank aggregates people ask for, as World Bank ids.
_WB_ALIASES = {"world": "WLD", "global": "WLD", "eu": "EUU", "european union": "EUU", "eurozone": "EMU",
               "euro zone": "EMU", "oecd": "OED"}


def _entry(record: Dict[str, Any], label: str, codes: List[Any], names: List[Any], alt_codes: List[Any] = (),
           exact_only: List[Any] = ()) -> Dict[str, Any]:
    record["_label"] = label
    record["_codes"] = {str(c).upper() for c in codes if c}
    record["_alt_codes"] = {str(c).upper() for c in alt_codes if c}
    record["_names"] = {_norm(n) for n in names if n} - {""}
    record["_exact"] = {_norm(n) for n in exact_only if n} - {""}
    return record


def _find(query: str, entries: List[Dict[str, Any]], what: str, extra: Optional[Dict[str, str]] = None) -> Dict:
    """The entry ``query`` names (code, alias, name or unique name prefix); raises :class:`ToolError` otherwise."""
    q = (query or "").strip()[:100]
    if not q:
        raise ToolError(f"Name a {what}.")
    if re.fullmatch(r"[A-Za-z]{2,3}|\d{3}", q):
        for key in ("_codes", "_alt_codes"):
            for e in entries:
                if q.upper() in e[key]:
                    return e
    n = _norm(q)
    target = (extra or {}).get(n) or _ALIASES.get(n)
    if target:
        for e in entries:
            if target in e["_codes"]:
                return e
    exact = [e for e in entries if n in e["_names"] or n in e["_exact"]]
    if len(exact) > 1:
        exact = [e for e in exact if _norm(e["_label"]) == n] or exact
    if len(exact) == 1:
        return exact[0]
    found = exact or ([e for e in entries if any(re.search(r"(^| )" + re.escape(n), x) for x in e["_names"])]
                      if len(n) >= 3 else [])
    if len(found) == 1:
        return found[0]
    if found:
        names = ", ".join(sorted(e["_label"] for e in found)[:8])
        raise ToolError(f"'{q}' matches several: {names}. Use the full name or an ISO code.")
    raise ToolError(f"No {what} matches '{q}'. Use an English name or an ISO 3166 code.")


def _public(record: Dict[str, Any]) -> Dict[str, Any]:
    return {k: v for k, v in record.items() if not k.startswith("_")}


# --------------------------------------------------------------------------- #
# Country_Info_Tool
# --------------------------------------------------------------------------- #
def _slim_country(x: Dict[str, Any]) -> Dict[str, Any]:
    name = x.get("name") or {}
    native = name.get("nativeName") or name.get("native") or {}
    idd = x.get("idd") or {}
    root, suffixes = idd.get("root") or "", idd.get("suffixes") or []
    calling = [] if not root else [root + s for s in suffixes] if 1 <= len(suffixes) <= 3 and root != "+7" else [root]
    population, area = x.get("population"), x.get("area")
    latlng = x.get("latlng") or []
    maps = x.get("maps") or ({"openStreetMaps": f"https://www.openstreetmap.org/#map=5/{latlng[0]}/{latlng[1]}"}
                             if len(latlng) == 2 else {})
    gini = x.get("gini") or {}
    demonym = ((x.get("demonyms") or {}).get("eng") or {}).get("m")
    record = {
        "name": name.get("common"), "official_name": name.get("official"),
        "native_names": list(dict.fromkeys(v.get("common") for v in native.values() if v.get("common")))[:3],
        "iso_alpha2": x.get("cca2"), "iso_alpha3": x.get("cca3"), "iso_numeric": x.get("ccn3"),
        "capital": x.get("capital") or [], "region": x.get("region"), "subregion": x.get("subregion"),
        "continents": x.get("continents"), "population": population, "area_km2": area,
        "population_density_per_km2": round(population / area, 1) if population and area else None,
        "currencies": [{"code": k, "name": v.get("name"), "symbol": v.get("symbol")}
                       for k, v in (x.get("currencies") or {}).items()],
        "languages": list((x.get("languages") or {}).values()), "timezones": x.get("timezones"),
        "borders": x.get("borders") or [], "calling_codes": calling, "tlds": x.get("tld") or [],
        "driving_side": (x.get("car") or {}).get("side"), "start_of_week": x.get("startOfWeek"),
        "flag": x.get("flag"), "flag_png": (x.get("flags") or {}).get("png"),
        "maps": {k: v for k, v in maps.items() if k in ("googleMaps", "openStreetMaps")},
        "demonym": demonym, "independent": x.get("independent"), "un_member": x.get("unMember"),
        "landlocked": x.get("landlocked"),
        "gini": {"year": max(gini), "value": gini[max(gini)]} if gini else None,
        "_language_codes": {k.lower() for k in (x.get("languages") or {})},
    }
    translations = [t.get("common") for t in (x.get("translations") or {}).values() if isinstance(t, dict)]
    names = [name.get("common"), name.get("official"), *(x.get("altSpellings") or [])]
    names += [v.get(k) for v in native.values() for k in ("common", "official")]
    return _entry(record, record["name"] or x.get("cca3"), [x.get("cca2"), x.get("cca3"), x.get("ccn3")], names,
                  alt_codes=[x.get("cioc")], exact_only=translations)


def _load_countries() -> Dict[str, Any]:
    problems = []
    for url, timeout in ((COUNTRIES_URL, 12), (COUNTRIES_FALLBACK_URL, 10)):
        try:
            raw = http_get(url, cache_ttl=0, timeout=timeout)
        except ToolError as exc:
            problems.append(str(exc))
            continue
        if isinstance(raw, list) and len(raw) > 100:
            records = [_slim_country(x) for x in raw if isinstance(x, dict) and x.get("cca3")]
            return {"source": url, "records": records, "by_cca3": {r["iso_alpha3"]: r for r in records}}
        problems.append(f"{url} returned unexpected data.")
    raise ToolError("Country data could not be loaded: " + " ".join(problems))


class Country_Info_Tool(BaseTool):
    tool_category = "Knowledge"
    load_with_all = False

    def __init__(self) -> None:
        super().__init__(
            tool_name="Country_Info_Tool",
            tool_description="Facts about countries from the REST Countries dataset: official and common names, ISO "
                             "codes, capital, region, population, area, density, currencies, languages, time zones, "
                             "neighbours, calling codes, internet TLDs, driving side, start of week, flag and map "
                             "links. Look up one country, compare up to 5 side by side, or list countries by region, "
                             "currency or language. For economic time series use World_Bank_Indicator_Tool; for "
                             "holidays use Public_Holidays_Tool.",
            tool_version="1.0.0",
            input_types={
                "country": "str - Country name or ISO code, e.g. 'Germany', 'DE', 'JPN', 'Côte d'Ivoire'.",
                "action": "str - 'info' (default for one country), 'compare' (2-5 countries) or 'list' (filter by "
                          "region, currency or language).",
                "countries": "list[str] - Countries to compare, e.g. ['France', 'Germany'] (or a comma-separated "
                             "string).",
                "region": "str - For 'list': region, subregion or continent, e.g. 'Europe', 'South America', "
                          "'Western Africa'.",
                "currency": "str - For 'list': currency code or name, e.g. 'EUR', 'dollar'.",
                "language": "str - For 'list': language name or ISO 639-3 code, e.g. 'Spanish', 'por'.",
                "limit": "int - For 'list': maximum countries (default 30, at most 60), largest population first.",
            },
            output_type="dict - 'info': the country's profile; 'compare': {'countries': [...], 'comparison': "
                        "{field: {country: value}}, 'highlights': ..., 'shared': ...}; 'list': {'total': n, "
                        "'countries': [{'name', 'iso_alpha3', 'capital', 'population', ...}]}; {'error': ...} on "
                        "failure.",
            demo_commands=[
                {"command": 'execution = tool.execute(country="Japan")', "description": "Profile of Japan."},
                {"command": 'execution = tool.execute(action="compare", countries=["Germany", "France", "Poland"])',
                 "description": "Compare three countries side by side."},
                {"command": 'execution = tool.execute(action="list", currency="EUR")',
                 "description": "Countries that use the euro."},
                {"command": 'execution = tool.execute(action="list", region="South America", language="Spanish")',
                 "description": "Spanish-speaking countries in South America."},
            ],
            user_metadata={
                "limitation": "Population and area are dataset snapshots (not live statistics); territories and "
                              "dependencies are included and may be listed alongside sovereign states. Borders are "
                              "land borders only.",
                "best_practice": "Pass ISO codes for unambiguous results. For current population, GDP or other "
                                 "statistics over time use World_Bank_Indicator_Tool.",
            },
        )

    def execute(self, country: str = "", action: str = "", countries: Any = None, region: str = "",
                currency: str = "", language: str = "", limit: int = 30) -> Dict[str, Any]:
        action = _norm(action).replace(" ", "_")
        filters = {"region": (region or "").strip(), "currency": (currency or "").strip(),
                   "language": (language or "").strip()}
        for key in filters:  # e.g. action="currency", country="EUR"
            if action in (key, "by_" + key, key[:4]) and not filters[key]:
                filters[key], country = (country or "").strip(), ""
                action = "list"
        names = _as_list(countries) or ([] if not country else [country])
        try:
            data = _stored("countries", _load_countries)
            records = data["records"]
            if action in ("list", "search", "filter") or (not action and not names and any(filters.values())):
                return self._list(data, filters, limit)
            if not names:
                return error_result("Give a country, e.g. country='Japan', or a filter with action='list'.")
            if len(names) == 1 and action != "compare":
                try:
                    return self._profile(_find(names[0], records, "country"), data)
                except ToolError:
                    if "," not in names[0]:
                        raise
                    names = _as_list(names[0])  # "Germany, France" in one string
            if len(names) < 2:
                return error_result("'compare' needs at least two countries, e.g. countries=['Spain', 'Portugal'].")
            found = [_find(n, records, "country") for n in names[:5]]
        except ToolError as exc:
            return error_result(str(exc))
        result = self._compare(found, data)
        if len(names) > 5:
            result["note"] = f"Only the first 5 of {len(names)} countries were compared."
        return result

    @staticmethod
    def _profile(record: Dict[str, Any], data: Dict[str, Any]) -> Dict[str, Any]:
        profile = _public(record)
        profile["borders"] = [data["by_cca3"][c]["name"] if c in data["by_cca3"] else c for c in record["borders"]]
        profile["source"] = data["source"]
        return {k: v for k, v in profile.items() if v not in (None, [], {})}

    def _compare(self, found: List[Dict[str, Any]], data: Dict[str, Any]) -> Dict[str, Any]:
        labels = [r["name"] for r in found]
        fields = {
            "capital": lambda r: ", ".join(r["capital"]), "region": lambda r: r["subregion"] or r["region"],
            "population": lambda r: r["population"], "area_km2": lambda r: r["area_km2"],
            "population_density_per_km2": lambda r: r["population_density_per_km2"],
            "currencies": lambda r: ", ".join(c["code"] for c in r["currencies"]),
            "languages": lambda r: ", ".join(r["languages"]), "timezones": lambda r: ", ".join(r["timezones"] or []),
            "calling_codes": lambda r: ", ".join(r["calling_codes"]), "driving_side": lambda r: r["driving_side"],
            "start_of_week": lambda r: r["start_of_week"], "landlocked": lambda r: r["landlocked"],
            "un_member": lambda r: r["un_member"], "border_count": lambda r: len(r["borders"]),
        }
        comparison = {f: {r["name"]: get(r) for r in found} for f, get in fields.items()}
        highlights = {}
        for title, field in (("most_populous", "population"), ("largest_area", "area_km2"),
                             ("most_densely_populated", "population_density_per_km2")):
            values = {k: v for k, v in comparison[field].items() if isinstance(v, (int, float))}
            if values:
                highlights[title] = max(values, key=values.get)
        codes = {r["iso_alpha3"]: r["name"] for r in found}
        neighbours = sorted({tuple(sorted((r["name"], codes[b]))) for r in found for b in r["borders"] if b in codes})
        shared = {
            "currencies": sorted(set.intersection(*[{c["code"] for c in r["currencies"]} for r in found])),
            "languages": sorted(set.intersection(*[set(r["languages"]) for r in found])),
            "neighbouring_pairs": [list(p) for p in neighbours],
        }
        return {"countries": labels, "comparison": comparison, "highlights": highlights, "shared": shared,
                "flags": {r["name"]: r["flag"] for r in found}, "source": data["source"]}

    @staticmethod
    def _list(data: Dict[str, Any], filters: Dict[str, str], limit: Any) -> Dict[str, Any]:
        if not any(filters.values()):
            return error_result("'list' needs region, currency or language, e.g. region='Europe'.")
        rows = data["records"]
        region, currency, language = (_norm(filters[k]) for k in ("region", "currency", "language"))
        if region:
            rows = [r for r in rows if region in {_norm(r["region"]), _norm(r["subregion"]),
                                                  *(_norm(c) for c in r["continents"] or [])}]
        if currency:
            code = currency.upper()
            rows = [r for r in rows if any(c["code"] == code or currency in _norm(c["name"]) for c in r["currencies"])]
        if language:
            rows = [r for r in rows if language in r["_language_codes"]
                    or any(language == _norm(n) or re.search(r"\b" + re.escape(language), _norm(n))
                           for n in r["languages"])]
        if not rows:
            used = ", ".join(f"{k}='{v}'" for k, v in filters.items() if v)
            return error_result(f"No country matches {used}. Regions are Africa, Americas, Asia, Europe, Oceania, "
                                "Antarctic, or subregions such as 'Western Europe'.")
        rows = sorted(rows, key=lambda r: -(r["population"] or 0))
        limit = max(1, min(_int(limit, 30), 60))
        return {
            "filters": {k: v for k, v in filters.items() if v}, "total": len(rows),
            "total_population": sum(r["population"] or 0 for r in rows) or None,
            "countries": [{"name": r["name"], "iso_alpha3": r["iso_alpha3"], "capital": ", ".join(r["capital"]),
                           "subregion": r["subregion"], "population": r["population"]} for r in rows[:limit]],
            "truncated": len(rows) > limit, "source": data["source"],
        }


# --------------------------------------------------------------------------- #
# Public_Holidays_Tool
# --------------------------------------------------------------------------- #
WEEKDAYS = ["Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday"]


def _nager_countries() -> List[Dict[str, Any]]:
    raw = http_get(f"{NAGER}/AvailableCountries", cache_ttl=DAY)
    if not isinstance(raw, list):
        raise ToolError("date.nager.at returned an unexpected country list.")
    return [_entry({"code": c["countryCode"], "name": c["name"]}, c["name"], [c["countryCode"]], [c["name"]])
            for c in raw if isinstance(c, dict) and c.get("countryCode")]


def _parse_date(text: str) -> dt.date:
    text = (text or "").strip()[:40]
    today = dt.datetime.now(dt.timezone.utc).date()
    if text.lower() in ("", "today", "now"):
        return today
    if text.lower() == "tomorrow":
        return today + dt.timedelta(days=1)
    try:
        return dt.date.fromisoformat(text[:10])
    except ValueError:
        pass
    for fmt in ("%Y/%m/%d", "%d.%m.%Y", "%d %B %Y", "%B %d %Y", "%B %d, %Y", "%d %b %Y", "%b %d, %Y"):
        try:
            return dt.datetime.strptime(text, fmt).date()
        except ValueError:
            continue
    raise ToolError(f"Could not read the date '{text}'. Use YYYY-MM-DD.")


def _holiday_row(h: Dict[str, Any]) -> Dict[str, Any]:
    day = dt.date.fromisoformat(h["date"])
    row = {"date": h["date"], "weekday": WEEKDAYS[day.weekday()], "name": h.get("name"),
           "local_name": h.get("localName"), "nationwide": bool(h.get("global")), "types": h.get("types") or []}
    if h.get("counties"):
        row["regions"] = h["counties"]
    return row


def _applies(row: Dict[str, Any], subdivision: str) -> bool:
    return row["nationwide"] or bool(subdivision and subdivision in row.get("regions", []))


class Public_Holidays_Tool(BaseTool):
    tool_category = "Knowledge"
    load_with_all = False

    def __init__(self) -> None:
        super().__init__(
            tool_name="Public_Holidays_Tool",
            tool_description="Public holidays from Nager.Date for about 120 countries: a year's holidays (date, "
                             "local and English name, nationwide or regional, types), the next holidays, holidays "
                             "worldwide in the coming week, long weekends with bridge days, and whether a date is a "
                             "public holiday. Accepts country names or ISO codes.",
            tool_version="1.0.0",
            input_types={
                "country": "str - Country name or ISO alpha-2 code, e.g. 'Germany', 'US'.",
                "action": "str - 'list' (default), 'next', 'worldwide', 'long_weekends', 'check' (is the date a "
                          "holiday) or 'countries' (covered countries).",
                "year": "int - Year for 'list' and 'long_weekends' (default: this year).",
                "date": "str - For 'check': YYYY-MM-DD (default: today, UTC).",
                "subdivision": "str - Optional ISO 3166-2 region code, e.g. 'DE-BY' (or 'BY' with country 'DE'), "
                               "to count that region's holidays too.",
                "month": "int - Optional month filter (1-12) for 'list'.",
                "limit": "int - Maximum rows (default 50 for lists, 10 for 'next').",
            },
            output_type="dict - {'country', 'country_code', 'holidays': [{'date', 'weekday', 'name', 'local_name', "
                        "'nationwide', 'regions', 'types'}], ...}; 'long_weekends': {'long_weekends': [{'start', "
                        "'end', 'days', 'bridge_days', 'holidays'}]}; 'check': {'is_public_holiday', 'is_weekend', "
                        "'holidays', ...}; {'error': ...} on failure.",
            demo_commands=[
                {"command": 'execution = tool.execute(country="Germany", year=2026)',
                 "description": "All German public holidays in 2026."},
                {"command": 'execution = tool.execute(country="US", action="next", limit=3)',
                 "description": "The next three US federal holidays."},
                {"command": 'execution = tool.execute(country="FR", action="check", date="2026-07-14")',
                 "description": "Is 14 July 2026 a holiday in France?"},
                {"command": 'execution = tool.execute(country="Germany", action="long_weekends", year=2026, '
                            'subdivision="DE-BY")',
                 "description": "Long weekends in Germany, with Bavarian holidays."},
            ],
            user_metadata={
                "limitation": "Covers only the countries Nager.Date lists (call action='countries'; e.g. India and "
                              "China are missing). Weekends are taken as Saturday and Sunday. Long weekends are "
                              "computed nationally. Regional holidays apply only to the listed ISO 3166-2 regions.",
                "best_practice": "Pair with Date_Calculator_Tool for business-day counts between dates, passing the "
                                 "nationwide holiday dates returned here.",
            },
        )

    def execute(self, country: str = "", action: str = "", year: int = 0, date: str = "", subdivision: str = "",
                month: int = 0, limit: int = 0) -> Dict[str, Any]:
        action = _norm(action).replace(" ", "_")
        action = {"": "check" if date else "list", "holidays": "list", "upcoming": "next", "is_holiday": "check",
                  "is_today": "check", "today": "check", "long_weekend": "long_weekends", "longweekends":
                  "long_weekends", "available_countries": "countries", "next_worldwide": "worldwide"}.get(action, action)
        if action == "next" and not (country or "").strip():
            action = "worldwide"
        if action not in ("list", "next", "worldwide", "long_weekends", "check", "countries"):
            return error_result("action must be 'list', 'next', 'worldwide', 'long_weekends', 'check' or "
                                "'countries'.")
        this_year = dt.datetime.now(dt.timezone.utc).year
        year = _int(year, 0) or this_year
        if not 1975 < year <= 2100:
            return error_result("year must be between 1976 and 2100.")
        try:
            if action == "countries":
                rows = [{"code": c["code"], "name": c["name"]} for c in _nager_countries()]
                return {"count": len(rows), "countries": rows, "source": f"{NAGER}/AvailableCountries"}
            if action == "worldwide":
                return self._worldwide(_int(limit, 0) or 40)
            match = _find(country, _nager_countries(), "country covered by Nager.Date")
            code = match["code"]
            sub = re.sub(r"[^A-Z0-9-]", "", (subdivision or "").upper())[:8]
            if sub and "-" not in sub:
                sub = f"{code}-{sub}"
            head = {"country": match["name"], "country_code": code, **({"subdivision": sub} if sub else {})}
            if action == "next":
                data = http_get(f"{NAGER}/NextPublicHolidays/{code}", cache_ttl=3600)
                today = dt.datetime.now(dt.timezone.utc).date()
                rows = [r for r in map(_holiday_row, data) if not sub or _applies(r, sub)]
                for r in rows:
                    r["days_until"] = (dt.date.fromisoformat(r["date"]) - today).days
                n = max(1, min(_int(limit, 0) or 10, 50))
                return {**head, "holidays": rows[:n], "source": f"{NAGER}/NextPublicHolidays/{code}"}
            if action == "check":
                return self._check(head, code, sub, date)
            rows = [_holiday_row(h) for h in self._year(year, code)]
            if action == "long_weekends":
                return self._long_weekends(head, year, code, rows, sub)
        except ToolError as exc:
            return error_result(str(exc))
        month = _int(month, 0)
        if 1 <= month <= 12:
            rows = [r for r in rows if int(r["date"][5:7]) == month]
        if sub:
            rows = [r for r in rows if _applies(r, sub)]
        off = [r for r in rows if _applies(r, sub) and "Public" in r["types"]]
        n = max(1, min(_int(limit, 0) or 50, 100))
        return {**head, "year": year, "count": len(rows),
                "public_holidays_off_on_weekdays": sum(1 for r in off if r["weekday"] not in ("Saturday", "Sunday")),
                "holidays": rows[:n], "truncated": len(rows) > n, "source": f"{NAGER}/PublicHolidays/{year}/{code}"}

    @staticmethod
    def _year(year: int, code: str) -> List[Dict[str, Any]]:
        data = http_get(f"{NAGER}/PublicHolidays/{year}/{code}", cache_ttl=DAY)
        if not isinstance(data, list):
            raise ToolError("date.nager.at returned unexpected holiday data.")
        return data

    def _check(self, head: Dict[str, Any], code: str, sub: str, date: str) -> Dict[str, Any]:
        day = _parse_date(date)
        if not 1975 < day.year <= 2100:
            raise ToolError("The date must be between 1976 and 2100.")
        rows = [_holiday_row(h) for h in self._year(day.year, code) if h.get("date") == day.isoformat()]
        holidays = [r for r in rows if _applies(r, sub)]
        public = any("Public" in r["types"] for r in holidays)
        weekend = day.weekday() >= 5
        result = {**head, "date": day.isoformat(), "weekday": WEEKDAYS[day.weekday()], "is_public_holiday": public,
                  "is_weekend": weekend, "is_working_day": not (public or weekend), "holidays": holidays,
                  "regional_holidays_elsewhere": [r for r in rows if r not in holidays],
                  "source": f"{NAGER}/PublicHolidays/{day.year}/{code}"}
        if not (date or "").strip() or (date or "").strip().lower() in ("today", "now"):
            # Nager.Date's own check uses the country's local date and counts regional holidays: 200 yes, 204 no.
            try:
                http_get(f"{NAGER}/IsTodayPublicHoliday/{code}", as_json=False, cache_ttl=600)
                result["today_local_is_holiday_somewhere"] = True
            except ToolError as exc:
                if "answered 204" in str(exc):
                    result["today_local_is_holiday_somewhere"] = False
            result["note"] = "'date' defaulted to today's UTC date."
        return result

    def _long_weekends(self, head: Dict[str, Any], year: int, code: str, rows: List[Dict[str, Any]],
                       sub: str) -> Dict[str, Any]:
        data = http_get(f"{NAGER}/LongWeekend/{year}/{code}", cache_ttl=DAY)
        weekends = []
        for w in data if isinstance(data, list) else []:
            start, end = w.get("startDate", ""), w.get("endDate", "")
            weekends.append({
                "start": start, "end": end, "days": w.get("dayCount"),
                "start_weekday": WEEKDAYS[dt.date.fromisoformat(start).weekday()] if start else None,
                "needs_bridge_day": bool(w.get("needBridgeDay")), "bridge_days": w.get("bridgeDays") or [],
                "holidays": [r["name"] for r in rows if start <= r["date"] <= end and _applies(r, sub)],
            })
        return {**head, "year": year, "count": len(weekends), "long_weekends": weekends,
                "note": "Bridge days are working days you would take off to get the long weekend.",
                "source": f"{NAGER}/LongWeekend/{year}/{code}"}

    @staticmethod
    def _worldwide(limit: int) -> Dict[str, Any]:
        data = http_get(f"{NAGER}/NextPublicHolidaysWorldwide", cache_ttl=3600)
        try:
            names = {c["code"]: c["name"] for c in _nager_countries()}
        except ToolError:
            names = {}
        rows = [{"date": h.get("date"), "country": names.get(h.get("countryCode"), h.get("countryCode")),
                 "country_code": h.get("countryCode"), "name": h.get("name"), "nationwide": bool(h.get("global"))}
                for h in data if isinstance(h, dict)]
        per_date: Dict[str, int] = {}
        for r in rows:
            per_date[r["date"]] = per_date.get(r["date"], 0) + 1
        n = max(1, min(limit, 100))
        return {"count": len(rows), "holidays_per_date": per_date, "holidays": rows[:n], "truncated": len(rows) > n,
                "source": f"{NAGER}/NextPublicHolidaysWorldwide"}


# --------------------------------------------------------------------------- #
# World_Bank_Indicator_Tool
# --------------------------------------------------------------------------- #
# alias: (code, extra search words). Names and units come from the API.
INDICATORS: Dict[str, Tuple[str, str]] = {
    "gdp": ("NY.GDP.MKTP.CD", "economy output size"),
    "gdp_per_capita": ("NY.GDP.PCAP.CD", "income per person"),
    "gdp_growth": ("NY.GDP.MKTP.KD.ZG", "economic growth real"),
    "gdp_ppp": ("NY.GDP.MKTP.PP.CD", "purchasing power"),
    "gdp_per_capita_ppp": ("NY.GDP.PCAP.PP.CD", "purchasing power income per person"),
    "gni_per_capita": ("NY.GNP.PCAP.CD", "national income atlas"),
    "population": ("SP.POP.TOTL", "people inhabitants"),
    "population_growth": ("SP.POP.GROW", "people"),
    "population_density": ("EN.POP.DNST", "people per km2"),
    "urban_population": ("SP.URB.TOTL.IN.ZS", "urbanization cities"),
    "population_65_plus": ("SP.POP.65UP.TO.ZS", "elderly aging old"),
    "inflation": ("FP.CPI.TOTL.ZG", "consumer prices cpi"),
    "unemployment": ("SL.UEM.TOTL.ZS", "jobless"),
    "youth_unemployment": ("SL.UEM.1524.ZS", "young jobless"),
    "labor_force_participation": ("SL.TLF.CACT.ZS", "labour workforce employment"),
    "life_expectancy": ("SP.DYN.LE00.IN", "lifespan longevity"),
    "fertility_rate": ("SP.DYN.TFRT.IN", "births per woman"),
    "birth_rate": ("SP.DYN.CBRT.IN", "births"),
    "infant_mortality": ("SP.DYN.IMRT.IN", "baby deaths"),
    "child_mortality": ("SH.DYN.MORT", "under 5 deaths"),
    "maternal_mortality": ("SH.STA.MMRT", "mothers deaths"),
    "internet_users": ("IT.NET.USER.ZS", "online connectivity"),
    "mobile_subscriptions": ("IT.CEL.SETS.P2", "cellular phones"),
    "literacy": ("SE.ADT.LITR.ZS", "reading adult"),
    "primary_enrollment": ("SE.PRM.ENRR", "school education"),
    "tertiary_enrollment": ("SE.TER.ENRR", "university college education"),
    "education_spending": ("SE.XPD.TOTL.GD.ZS", "expenditure government"),
    "health_spending": ("SH.XPD.CHEX.GD.ZS", "expenditure healthcare"),
    "military_spending": ("MS.MIL.XPND.GD.ZS", "defense defence expenditure"),
    "rd_spending": ("GB.XPD.RSDV.GD.ZS", "research development r&d innovation"),
    "co2_per_capita": ("EN.GHG.CO2.PC.CE.AR5", "carbon emissions climate"),
    "ghg_per_capita": ("EN.GHG.ALL.PC.CE.AR5", "greenhouse gas emissions climate"),
    "electricity_access": ("EG.ELC.ACCS.ZS", "power energy"),
    "renewable_energy": ("EG.FEC.RNEW.ZS", "renewables clean energy"),
    "energy_use_per_capita": ("EG.USE.PCAP.KG.OE", "energy consumption"),
    "forest_area": ("AG.LND.FRST.ZS", "forests trees land"),
    "poverty_headcount": ("SI.POV.DDAY", "extreme poverty poor"),
    "gini": ("SI.POV.GINI", "inequality income"),
    "exports": ("NE.EXP.GNFS.ZS", "trade goods services"),
    "imports": ("NE.IMP.GNFS.ZS", "trade goods services"),
    "trade": ("NE.TRD.GNFS.ZS", "openness goods services"),
    "fdi_inflows": ("BX.KLT.DINV.WD.GD.ZS", "foreign direct investment"),
    "government_debt": ("GC.DOD.TOTL.GD.ZS", "public debt central"),
    "tax_revenue": ("GC.TAX.TOTL.GD.ZS", "taxes"),
    "exchange_rate": ("PA.NUS.FCRF", "currency usd lcu"),
    "manufacturing": ("NV.IND.MANF.ZS", "industry value added"),
    "safe_drinking_water": ("SH.H2O.SMDW.ZS", "water sanitation"),
}
_CODE_RE = re.compile(r"^[A-Za-z0-9_]+(?:\.[A-Za-z0-9_]+){1,7}$")


def _wb(path: str, params: Dict[str, Any], cache_ttl: float = 3600) -> Tuple[Dict[str, Any], List[Any]]:
    payload = http_get(f"{WB}/{path}", params={"format": "json", **params}, cache_ttl=cache_ttl)
    if isinstance(payload, list) and payload and isinstance(payload[0], dict) and "message" in payload[0]:
        messages = payload[0]["message"] or [{}]
        raise ToolError(f"World Bank API: {messages[0].get('value') or messages[0].get('key') or 'error'}")
    if not isinstance(payload, list) or len(payload) < 2:
        return (payload[0] if isinstance(payload, list) and payload else {}), []
    return payload[0] or {}, payload[1] or []


def _wb_countries() -> List[Dict[str, Any]]:
    _, rows = _wb("country", {"per_page": 400}, cache_ttl=DAY)
    entries = []
    for c in rows:
        name = c.get("name") or ""
        variants = [name]
        if "," in name:  # "Korea, Rep." -> "Korea", "Rep. Korea"
            first, rest = name.split(",", 1)
            variants += [first, f"{rest} {first}"]
        aggregate = (c.get("region") or {}).get("value") == "Aggregates"
        entries.append(_entry({"id": c.get("id"), "iso2": c.get("iso2Code"), "name": name, "aggregate": aggregate}, name,
                              [c.get("id"), c.get("iso2Code")], variants))
    return entries


def _wdi_list() -> List[Tuple[str, str]]:
    _, rows = _wb("source/2/indicator", {"per_page": 2000}, cache_ttl=0)
    return [(r.get("id", ""), r.get("name", "")) for r in rows if isinstance(r, dict)]


def _alias_hits(query: str) -> List[Tuple[float, str]]:
    words = _norm(query.replace("_", " ")).split()
    hits = []
    for alias, (_code, extra) in INDICATORS.items():
        vocab = set(_norm(f"{alias.replace('_', ' ')} {extra}").split())
        score = sum(1.0 if w in vocab else 0.6 if any(v.startswith(w) for v in vocab) else 0 for w in words)
        if words and score >= max(1.0, 0.6 * len(words)):
            hits.append((score / len(words) - len(vocab) * 0.01, alias))
    return sorted(hits, reverse=True)


def _round(value: float) -> float:
    return round(value) if abs(value) >= 1000 else round(value, 3)


def _display(value: float, unit: str) -> str:
    for size, word in ((1e12, "trillion"), (1e9, "billion"), (1e6, "million")):
        if abs(value) >= size:
            text = f"{value / size:.2f} {word}"
            break
    else:
        text = f"{value:,.0f}" if abs(value) >= 1000 else f"{value:.2f}"
    return f"{text} ({unit})" if unit else text


class World_Bank_Indicator_Tool(BaseTool):
    tool_category = "Knowledge"
    load_with_all = False

    def __init__(self) -> None:
        aliases = ", ".join(INDICATORS)
        super().__init__(
            tool_name="World_Bank_Indicator_Tool",
            tool_description="Yearly development statistics from the World Bank Indicators API: GDP, GDP per "
                             "capita, growth, population, inflation, unemployment, life expectancy, internet use, "
                             "CO2 per capita, poverty, R&D spending, trade and ~1,500 other World Development "
                             "Indicators, for up to 10 countries or aggregates (World, EU, income groups). Returns "
                             "each series with the latest value, year and change over the period. Use action="
                             "'search' to find an indicator code. For static country facts use Country_Info_Tool.",
            tool_version="1.0.0",
            input_types={
                "indicator": f"str - An alias ({aliases}) or a World Bank code such as 'NY.GDP.MKTP.CD'.",
                "countries": "list[str] - Country names, ISO codes or aggregates, e.g. ['Germany', 'FRA', 'World'] "
                             "(or a comma-separated string). At most 10.",
                "start_year": "int - First year (default: 10 years ago).",
                "end_year": "int - Last year (default: this year; the latest data is usually 1-2 years old).",
                "action": "str - 'data' (default) or 'search' (find indicators by keyword in 'query').",
                "query": "str - For 'search': keywords, e.g. 'renewable electricity'.",
                "limit": "int - For 'search': maximum results (default 10, at most 25).",
            },
            output_type="dict - {'indicator': {'code', 'name', 'unit', 'source_note', 'source_organization'}, "
                        "'countries': [{'country', 'code', 'latest': {'year', 'value', 'display'}, 'first': ..., "
                        "'change': ..., 'series': {year: value}}], 'ranking_latest': [...], 'source': url}; "
                        "'search': {'aliases': [...], 'indicators': [...]}; {'error': ...} on failure.",
            demo_commands=[
                {"command": 'execution = tool.execute(indicator="gdp_per_capita", countries=["Germany", "France", '
                            '"Japan"])', "description": "GDP per capita over the last ten years."},
                {"command": 'execution = tool.execute(indicator="SP.POP.TOTL", countries="IND,CHN", '
                            'start_year=2000, end_year=2024)', "description": "Population of India and China."},
                {"command": 'execution = tool.execute(action="search", query="renewable electricity")',
                 "description": "Find indicator codes about renewable electricity."},
            ],
            user_metadata={
                "limitation": "Annual data only, usually 1-2 years behind; many indicators have gaps for some "
                              "countries and years (missing years are left out of the series). Values are as "
                              "published by the World Bank, with its country names (e.g. 'Korea, Rep.').",
                "best_practice": "Use an alias when one fits; otherwise call action='search' first and pass the "
                                 "code. Change is in percentage points for indicators measured in %.",
            },
        )

    def execute(self, indicator: str = "", countries: Any = None, start_year: int = 0, end_year: int = 0,
                action: str = "", query: str = "", limit: int = 10, country: str = "") -> Dict[str, Any]:
        action = _norm(action) or ("search" if query and not indicator else "data")
        try:
            if action in ("search", "find", "lookup"):
                return self._search(query or indicator, limit)
            if action != "data":
                return error_result("action must be 'data' or 'search'.")
            code, alias, note = self._resolve_indicator(indicator)
            names = _as_list(countries) or _as_list(country)
            if not names:
                return error_result("Give countries, e.g. countries=['Germany', 'France'] or 'World'.")
            entries = _wb_countries()
            whole = ", ".join(names)
            if len(names) > 1 and "," in whole:  # "Korea, Rep." split by the comma
                try:
                    names = [_find(whole, entries, "World Bank country", _WB_ALIASES)["_label"]]
                except ToolError:
                    pass
            found = list({e["id"]: e for e in (_find(n, entries, "World Bank country", _WB_ALIASES)
                                                for n in names[:10])}.values())
            this_year = dt.datetime.now(dt.timezone.utc).year
            end = min(_int(end_year, 0) or this_year, this_year)
            start = _int(start_year, 0) or end - 10
            start, end = max(1960, min(start, end)), max(1960, max(start, end))
            meta = self._meta(code)
            info, rows = _wb(f"country/{';'.join(e['id'] for e in found)}/indicator/{code}",
                             {"date": f"{start}:{end}", "per_page": min(5000, len(found) * (end - start + 1) + 10)})
        except ToolError as exc:
            return error_result(str(exc))
        return self._series(code, alias, note, meta, found, rows, info, start, end, len(names) > 10)

    @staticmethod
    def _resolve_indicator(text: str) -> Tuple[str, Optional[str], Optional[str]]:
        text = (text or "").strip()[:80]
        if not text:
            raise ToolError("Give an indicator, e.g. indicator='gdp' or 'NY.GDP.MKTP.CD' (or use action='search').")
        if _CODE_RE.match(text):
            code = text if "_" in text else text.upper()
            alias = next((a for a, (c, _) in INDICATORS.items() if c == code), None)
            return code, alias, None
        key = _norm(text).replace(" ", "_")
        if key in INDICATORS:
            return INDICATORS[key][0], key, None
        hits = _alias_hits(text)
        if hits and (len(hits) == 1 or hits[0][0] - hits[1][0] > 0.05):
            alias = hits[0][1]
            return INDICATORS[alias][0], alias, f"Interpreted '{text}' as the '{alias}' indicator."
        suggestions = ", ".join(a for _, a in hits[:5]) or "gdp, population, inflation, life_expectancy"
        raise ToolError(f"Unknown indicator '{text}'. Try: {suggestions}; or action='search' with query='{text}'.")

    @staticmethod
    def _meta(code: str) -> Dict[str, Any]:
        try:
            _, rows = _wb(f"indicator/{code}", {}, cache_ttl=DAY)
        except ToolError:
            rows = []
        if not rows:
            raise ToolError(f"The World Bank has no indicator '{code}'. Use action='search'.")
        m = rows[0]
        name = m.get("name") or code
        unit = m.get("unit") or (re.findall(r"\(([^()]*)\)", name) or [""])[-1]
        return {"code": code, "name": name, "unit": unit, "source": (m.get("source") or {}).get("value"),
                "source_note": clip(m.get("sourceNote"), 500), "source_organization": clip(m.get("sourceOrganization"),
                                                                                           200)}

    @staticmethod
    def _series(code: str, alias: Optional[str], note: Optional[str], meta: Dict[str, Any], found: List[Dict],
                rows: List[Any], info: Dict[str, Any], start: int, end: int, cut: bool) -> Dict[str, Any]:
        unit = meta["unit"]
        percent = "%" in unit or "%" in meta["name"]
        by_id: Dict[str, Dict[int, float]] = {e["id"]: {} for e in found}
        iso2 = {e.get("iso2"): e["id"] for e in found}
        for r in rows:
            cid = r.get("countryiso3code") or iso2.get((r.get("country") or {}).get("id"))
            if r.get("value") is not None and cid in by_id and str(r.get("date", "")).isdigit():
                by_id[cid][int(r["date"])] = float(r["value"])
        results, missing = [], []
        for e in found:
            series = dict(sorted(by_id[e["id"]].items()))
            if not series:
                missing.append(e["name"])
                continue
            (y0, v0), (y1, v1) = next(iter(series.items())), list(series.items())[-1]
            item = {"country": e["name"], "code": e["id"],
                    "latest": {"year": y1, "value": _round(v1), "display": _display(v1, unit)},
                    "first": {"year": y0, "value": _round(v0)}, "years_with_data": len(series),
                    "series": {str(y): _round(v) for y, v in series.items()}}
            if y1 > y0:
                change: Dict[str, Any] = {"from_year": y0, "to_year": y1}
                if percent:
                    change["points"] = round(v1 - v0, 3)
                    change["mean"] = round(sum(series.values()) / len(series), 3)
                else:
                    change["absolute"] = _round(v1 - v0)
                    if v0:
                        change["percent"] = round(100 * (v1 - v0) / abs(v0), 2)
                    if v0 > 0 and v1 > 0:
                        change["cagr_percent"] = round(100 * ((v1 / v0) ** (1 / (y1 - y0)) - 1), 2)
                item["change"] = change
            results.append(item)
        result: Dict[str, Any] = {"indicator": {**meta, **({"alias": alias} if alias else {})},
                                  "period": f"{start}:{end}", "countries": results}
        if len(results) > 1:
            result["ranking_latest"] = [f"{r['country']} ({r['latest']['year']}): {r['latest']['display']}"
                                        for r in sorted(results, key=lambda r: -r["latest"]["value"])]
        if missing:
            result["no_data"] = missing
        notes = [n for n in (note, "Only the first 10 countries were used." if cut else None) if n]
        if notes:
            result["note"] = " ".join(notes)
        if info.get("lastupdated"):
            result["last_updated"] = info["lastupdated"]
        result["source"] = f"https://data.worldbank.org/indicator/{code}?locations=" + "-".join(
            e["id"] for e in found)
        return result

    @staticmethod
    def _search(query: str, limit: Any) -> Dict[str, Any]:
        query = (query or "").strip()[:80]
        if not query:
            return error_result("Give search keywords in query, e.g. query='renewable energy'.")
        limit = max(1, min(_int(limit, 10), 25))
        aliases = [{"alias": a, "code": INDICATORS[a][0]} for _, a in _alias_hits(query)[:limit]]
        words = _norm(query).split()
        indicators, note = [], None
        try:
            wdi = _stored("wdi", _wdi_list)
            known = {a["code"] for a in aliases}
            matches = [(c, n) for c, n in wdi if c not in known and all(
                re.search(r"\b" + re.escape(w), _norm(f"{n} {c}")) for w in words)]
            indicators = [{"code": c, "name": n} for c, n in sorted(matches, key=lambda m: len(m[1]))[:limit]]
        except ToolError as exc:
            note = f"The full indicator list could not be searched: {exc}"
        if not aliases and not indicators:
            return error_result(f"No indicator matches '{query}'. Try fewer or other keywords.")
        result = {"query": query, "aliases": aliases, "indicators": indicators,
                  "hint": "Pass an alias or code as indicator=... with action='data'.",
                  "source": f"{WB}/source/2/indicator"}
        if note:
            result["note"] = note
        return result
