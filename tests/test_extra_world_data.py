"""Tests for tooler/tools/extra/world_data.py (no network: http_get is faked)."""

from __future__ import annotations

import datetime as dt

import pytest

from tooler.tools.extra import world_data
from tooler.tools.extra._common import CATEGORIES, ToolError, clear_cache
from tooler.tools.extra.world_data import Country_Info_Tool, Public_Holidays_Tool, World_Bank_Indicator_Tool


def _country(cca2, cca3, common, official, population, area, borders=(), currency="EUR", lang=("deu", "German"),
             region="Europe", subregion="Western Europe"):
    return {"name": {"common": common, "official": official, "nativeName": {}}, "cca2": cca2, "cca3": cca3,
            "ccn3": "000", "capital": [common + " City"], "region": region, "subregion": subregion,
            "continents": [region], "population": population, "area": area,
            "currencies": {currency: {"name": currency.title(), "symbol": "¤"}}, "languages": {lang[0]: lang[1]},
            "timezones": ["UTC+01:00"], "borders": list(borders), "idd": {"root": "+4", "suffixes": ["9"]},
            "tld": [".x"], "car": {"side": "right"}, "startOfWeek": "monday", "flag": "F", "altSpellings": [cca2],
            "translations": {"fra": {"common": common + "e"}}}


COUNTRIES = [
    _country("DE", "DEU", "Germany", "Federal Republic of Germany", 83_000_000, 357_114, ["FRA", "POL"]),
    _country("FR", "FRA", "France", "French Republic", 67_000_000, 551_695, ["DEU"], lang=("fra", "French")),
    _country("PL", "POL", "Poland", "Republic of Poland", 38_000_000, 312_679, ["DEU"], currency="PLN",
             lang=("pol", "Polish"), subregion="Central Europe"),
    _country("KR", "KOR", "South Korea", "Republic of Korea", 51_000_000, 100_210, currency="KRW",
             lang=("kor", "Korean"), region="Asia", subregion="Eastern Asia"),
    _country("KP", "PRK", "North Korea", "Democratic People's Republic of Korea", 25_000_000, 120_538,
             currency="KPW", lang=("kor", "Korean"), region="Asia", subregion="Eastern Asia"),
] + [_country(f"Q{i % 10}", f"Q{i:02d}", f"Place {i}", f"Place {i}", 1000, 10) for i in range(100)]

HOLIDAYS_2026_DE = [
    {"date": "2026-01-01", "localName": "Neujahr", "name": "New Year's Day", "global": True, "counties": None,
     "types": ["Public"]},
    {"date": "2026-01-06", "localName": "Heilige Drei Könige", "name": "Epiphany", "global": False,
     "counties": ["DE-BW", "DE-BY"], "types": ["Public"]},
    {"date": "2026-10-03", "localName": "Tag der Deutschen Einheit", "name": "German Unity Day", "global": True,
     "counties": None, "types": ["Public"]},
]


@pytest.fixture(autouse=True)
def fresh_caches():
    clear_cache()
    world_data._STORE.clear()
    yield
    world_data._STORE.clear()


@pytest.fixture
def fake_http(monkeypatch):
    calls = []

    def install(routes):
        def fake(url, params=None, **kwargs):
            calls.append((url, params))
            for fragment, answer in routes.items():
                if fragment in url:
                    if isinstance(answer, Exception):
                        raise answer
                    return answer(url, params) if callable(answer) else answer
            raise ToolError(f"Not found ({url} answered 404).")

        monkeypatch.setattr(world_data, "http_get", fake)
        return calls

    return install


@pytest.mark.parametrize("cls", [Country_Info_Tool, Public_Holidays_Tool, World_Bank_Indicator_Tool])
def test_cards(cls):
    tool = cls()
    assert tool.tool_name == cls.__name__
    assert tool.tool_category == "Knowledge" and tool.tool_category in CATEGORIES
    assert tool.load_with_all is False
    assert tool.demo_commands and all(d["command"].startswith("execution = tool.execute(") for d in tool.demo_commands)
    assert tool.user_metadata["limitation"] and tool.user_metadata["best_practice"]


# Country_Info_Tool ------------------------------------------------------------
def test_country_profile_by_name_code_and_translation(fake_http):
    calls = fake_http({"restcountries": COUNTRIES})
    tool = Country_Info_Tool()
    result = tool.execute(country="germany")
    assert result["iso_alpha3"] == "DEU" and result["borders"] == ["France", "Poland"]
    assert result["population_density_per_km2"] == round(83_000_000 / 357_114, 1)
    assert result["calling_codes"] == ["+49"] and result["currencies"][0]["code"] == "EUR"
    assert tool.execute(country="FRA")["name"] == "France"
    assert tool.execute(country="Polande")["name"] == "Poland"  # a translation
    assert len(calls) == 1  # the dataset is loaded once


def test_country_ambiguous_and_unknown(fake_http):
    fake_http({"restcountries": COUNTRIES})
    tool = Country_Info_Tool()
    assert "North Korea, South Korea" in tool.execute(country="Korea")["error"]
    assert "No country" in tool.execute(country="Atlantis")["error"]
    assert "error" in tool.execute()


def test_country_compare_from_comma_string(fake_http):
    fake_http({"restcountries": COUNTRIES})
    result = Country_Info_Tool().execute(country="Germany, France, Poland")
    assert result["countries"] == ["Germany", "France", "Poland"]
    assert result["highlights"]["most_populous"] == "Germany"
    assert result["highlights"]["largest_area"] == "France"
    assert ["France", "Germany"] in result["shared"]["neighbouring_pairs"]
    assert result["comparison"]["currencies"]["Poland"] == "PLN"
    assert "error" in Country_Info_Tool().execute(action="compare", countries=["Germany"])


def test_country_list_filters_and_limit(fake_http):
    fake_http({"restcountries": COUNTRIES})
    tool = Country_Info_Tool()
    euro = tool.execute(action="currency", country="EUR", limit="1")
    assert euro["total"] >= 2 and euro["countries"][0]["name"] == "Germany" and euro["truncated"]
    korean = tool.execute(language="Korean")
    assert [c["name"] for c in korean["countries"]] == ["South Korea", "North Korea"]
    assert tool.execute(action="list", region="Central Europe")["countries"][0]["name"] == "Poland"
    assert "error" in tool.execute(action="list", region="Mars")


def test_country_falls_back_and_reports_errors(fake_http):
    fake_http({"restcountries": ToolError("timeout"), "mledoze": COUNTRIES})
    assert "mledoze" in Country_Info_Tool().execute(country="DE")["source"]
    world_data._STORE.clear()
    fake_http({"restcountries": ToolError("down"), "mledoze": ToolError("down too")})
    assert "could not be loaded" in Country_Info_Tool().execute(country="DE")["error"]


# Public_Holidays_Tool ---------------------------------------------------------
NAGER_ROUTES = {
    "AvailableCountries": [{"countryCode": "DE", "name": "Germany"}, {"countryCode": "US", "name": "United States"}],
    "PublicHolidays/2026/DE": HOLIDAYS_2026_DE,
    "LongWeekend/2026/DE": [{"startDate": "2026-01-01", "endDate": "2026-01-04", "dayCount": 4,
                             "needBridgeDay": True, "bridgeDays": ["2026-01-02"]}],
}


def test_holidays_list_with_subdivision_and_month(fake_http):
    fake_http(NAGER_ROUTES)
    tool = Public_Holidays_Tool()
    everything = tool.execute(country="Germany", year="2026")
    assert everything["count"] == 3 and everything["holidays"][1]["regions"] == ["DE-BW", "DE-BY"]
    berlin = tool.execute(country="DE", year=2026, subdivision="BE")
    assert berlin["subdivision"] == "DE-BE" and berlin["count"] == 2
    january = tool.execute(country="DE", year=2026, month=1, subdivision="DE-BY")
    assert [h["name"] for h in january["holidays"]] == ["New Year's Day", "Epiphany"]


def test_holidays_check_and_long_weekends(fake_http):
    fake_http(NAGER_ROUTES)
    tool = Public_Holidays_Tool()
    unity = tool.execute(country="Germany", date="2026-10-03")
    assert unity["is_public_holiday"] and unity["weekday"] == "Saturday" and unity["is_weekend"]
    epiphany = tool.execute(country="DE", action="check", date="6.1.2026")
    assert not epiphany["is_public_holiday"] and epiphany["regional_holidays_elsewhere"]
    assert tool.execute(country="DE", action="check", date="2026-01-06", subdivision="DE-BY")["is_public_holiday"]
    weekends = tool.execute(country="DE", action="long_weekends", year=2026)["long_weekends"]
    assert weekends[0]["bridge_days"] == ["2026-01-02"] and weekends[0]["holidays"] == ["New Year's Day"]


def test_holidays_today_uses_is_today_endpoint(fake_http, monkeypatch):
    today = dt.datetime.now(dt.timezone.utc).date()
    routes = dict(NAGER_ROUTES)
    routes[f"PublicHolidays/{today.year}/US"] = []
    routes["IsTodayPublicHoliday/US"] = ToolError("date.nager.at answered 204: ")
    fake_http(routes)
    result = Public_Holidays_Tool().execute(country="usa", action="today")
    assert result["date"] == today.isoformat() and result["today_local_is_holiday_somewhere"] is False


def test_holidays_next_worldwide_and_errors(fake_http):
    fake_http({**NAGER_ROUTES,
               "NextPublicHolidaysWorldwide": [{"date": "2026-12-25", "countryCode": "DE", "name": "Christmas",
                                                "global": True}],
               "NextPublicHolidays/US": [{"date": "2099-01-01", "localName": "NY", "name": "New Year",
                                          "global": True, "types": ["Public"]}]})
    tool = Public_Holidays_Tool()
    assert tool.execute(action="next")["holidays"][0]["country"] == "Germany"  # no country: worldwide
    assert tool.execute(country="US", action="upcoming")["holidays"][0]["days_until"] > 0
    assert "Nager.Date" in tool.execute(country="India")["error"]
    assert "error" in tool.execute(country="DE", action="bogus")
    assert "error" in tool.execute(country="DE", year=1800)
    assert "YYYY-MM-DD" in tool.execute(country="DE", date="someday")["error"]


# World_Bank_Indicator_Tool ----------------------------------------------------
WB_COUNTRIES = [{"page": 1}, [
    {"id": "DEU", "iso2Code": "DE", "name": "Germany", "region": {"value": "Europe & Central Asia"}},
    {"id": "FRA", "iso2Code": "FR", "name": "France", "region": {"value": "Europe & Central Asia"}},
    {"id": "KOR", "iso2Code": "KR", "name": "Korea, Rep.", "region": {"value": "East Asia & Pacific"}},
    {"id": "WLD", "iso2Code": "1W", "name": "World", "region": {"value": "Aggregates"}},
]]


def _wb_data(url, params):
    codes = url.split("/country/")[1].split("/")[0].split(";")
    rows = []
    for code in codes:
        for year, value in ((2015, 100.0), (2020, None), (2024, 121.0)):
            rows.append({"countryiso3code": code, "country": {"id": code[:2], "value": code}, "date": str(year),
                         "value": value if code != "FRA" else (value and value / 2)})
    return [{"page": 1, "pages": 1, "lastupdated": "2026-12-16"}, rows]


WB_ROUTES = {
    # Country list and data URLs both contain "v2/country", so this route must come first.
    "v2/country": lambda u, p: WB_COUNTRIES if u.endswith("/country") else _wb_data(u, p),
    "indicator/NY.GDP.MKTP.CD": [{}, [{"name": "GDP (current US$)", "sourceNote": "GDP note",
                                      "sourceOrganization": "WB", "source": {"value": "WDI"}}]],
    "indicator/FP.CPI.TOTL.ZG": [{}, [{"name": "Inflation, consumer prices (annual %)", "sourceNote": "",
                                      "source": {"value": "WDI"}}]],
}


def _routes():
    return WB_ROUTES | {
        "source/2/indicator": [{}, [{"id": "EG.ELC.RNEW.ZS", "name": "Renewable electricity output (% of total)"}]],
        "indicator/XX.NO.PE": [{"message": [{"id": "120", "value": "The provided parameter value is not valid"}]}],
    }


def test_world_bank_series_change_and_ranking(fake_http):
    calls = fake_http(_routes())
    result = World_Bank_Indicator_Tool().execute(indicator="gdp", countries="Germany; FR", start_year=2015,
                                                 end_year="2024")
    germany, france = result["countries"]
    assert germany["code"] == "DEU" and germany["latest"] == {"year": 2024, "value": 121.0, "display": "121.00 (current US$)"}
    assert germany["series"] == {"2015": 100.0, "2024": 121.0}  # the missing 2020 is left out
    assert germany["change"]["percent"] == 21.0 and "cagr_percent" in germany["change"]
    assert result["ranking_latest"][0].startswith("Germany") and result["indicator"]["alias"] == "gdp"
    data_call = next(p for u, p in calls if "/indicator/NY.GDP.MKTP.CD" in u and "/country/" in u)
    assert data_call["date"] == "2015:2024"


def test_world_bank_percent_indicator_comma_names_and_aggregates(fake_http):
    fake_http(_routes())
    tool = World_Bank_Indicator_Tool()
    result = tool.execute(indicator="consumer prices", countries="Korea, Rep.", start_year=2015, end_year=2024)
    assert result["countries"][0]["country"] == "Korea, Rep." and "Interpreted" in result["note"]
    assert result["countries"][0]["change"]["points"] == 21.0
    world = tool.execute(indicator="NY.GDP.MKTP.CD", country="world", start_year=2015, end_year=2024)
    assert world["countries"][0]["code"] == "WLD"


def test_world_bank_search_and_errors(fake_http):
    fake_http(_routes())
    tool = World_Bank_Indicator_Tool()
    found = tool.execute(action="search", query="renewable")
    assert found["aliases"][0]["alias"] == "renewable_energy"
    assert found["indicators"] == [{"code": "EG.ELC.RNEW.ZS", "name": "Renewable electricity output (% of total)"}]
    assert "Unknown indicator" in tool.execute(indicator="happiness", countries="DE")["error"]
    assert "no indicator" in tool.execute(indicator="xx.no.pe", countries="DE")["error"]
    assert "Give countries" in tool.execute(indicator="gdp")["error"]
    assert "No World Bank country" in tool.execute(indicator="gdp", countries="Narnia")["error"]
    assert "error" in tool.execute(action="search")
