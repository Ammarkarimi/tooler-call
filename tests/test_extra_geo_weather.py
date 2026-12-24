import json

import pytest

from tooler.tools.extra import geo_weather as gw
from tooler.tools.extra._common import CATEGORIES, ToolError, clear_cache

PUNE = {"name": "Pune", "latitude": 18.51957, "longitude": 73.85535, "elevation": 554.0, "country_code": "IN",
        "timezone": "Asia/Kolkata", "population": 3124458, "country": "India", "admin1": "Maharashtra"}
PUNE_TL = {"name": "Pune", "latitude": -9.36944, "longitude": 124.31722, "country_code": "TL",
           "timezone": "Asia/Dili", "country": "Timor-Leste", "admin1": "Oecusse"}
SPRINGFIELD_MO = {"name": "Springfield", "latitude": 37.21533, "longitude": -93.29824, "country_code": "US",
                  "timezone": "America/Chicago", "population": 170188, "country": "United States",
                  "admin1": "Missouri"}
SPRINGFIELD_IL = {"name": "Springfield", "latitude": 39.80172, "longitude": -89.64371, "country_code": "US",
                  "timezone": "America/Chicago", "population": 116250, "country": "United States",
                  "admin1": "Illinois"}
MUMBAI = {"name": "Mumbai", "latitude": 19.07283, "longitude": 72.88261, "country_code": "IN",
          "timezone": "Asia/Kolkata", "population": 12691836, "country": "India", "admin1": "Maharashtra"}
GEO = {"Pune": [PUNE, PUNE_TL], "Springfield": [SPRINGFIELD_MO, SPRINGFIELD_IL], "Mumbai": [MUMBAI]}

FORECAST = {
    "timezone": "Asia/Kolkata", "timezone_abbreviation": "GMT+5:30", "utc_offset_seconds": 19800, "elevation": 542.0,
    "current_units": {"temperature_2m": "°C", "wind_speed_10m": "km/h", "precipitation": "mm"},
    "current": {"time": "2026-12-24T11:30", "temperature_2m": 28.8, "apparent_temperature": 27.9,
                "relative_humidity_2m": 30, "precipitation": 0.0, "weather_code": 0, "wind_speed_10m": 9.2,
                "wind_direction_10m": 45, "is_day": 1},
    "daily": {"time": ["2026-12-24", "2026-12-25"], "weather_code": [0, 63], "temperature_2m_max": [31.9, 30.1],
              "temperature_2m_min": [16.2, 17.0], "precipitation_sum": [0.0, 4.2],
              "precipitation_probability_max": [0, 70], "wind_speed_10m_max": [12.1, 20.4],
              "sunrise": ["2026-12-24T07:03", "2026-12-25T07:03"], "sunset": ["2026-12-24T18:05", "2026-12-25T18:06"],
              "uv_index_max": [6.3, 5.6]},
    "hourly": {"time": ["2026-12-24T11:00", "2026-12-24T12:00"], "temperature_2m": [28.8, 30.4],
               "apparent_temperature": [27.9, 29.5], "precipitation_probability": [0, 5], "precipitation": [0, 0],
               "weather_code": [0, 2], "wind_speed_10m": [9, 10]},
}

AIR = {
    "timezone": "Asia/Kolkata",
    "current": {"time": "2026-12-24T11:00", "us_aqi": 106, "european_aqi": 73, "pm2_5": 27.2, "pm10": 40.1,
                "carbon_monoxide": 300.0, "nitrogen_dioxide": 10.0, "ozone": 90.0, "sulphur_dioxide": 5.0,
                "uv_index": 4.2, "us_aqi_pm2_5": 106, "us_aqi_pm10": 38, "us_aqi_ozone": 31,
                "european_aqi_pm2_5": 47, "european_aqi_ozone": 73, "birch_pollen": None, "grass_pollen": None},
    "hourly": {"time": ["2026-12-24T00:00", "2026-12-24T14:00", "2026-12-25T03:00", "2026-12-25T04:00"],
               "us_aqi": [90, 155, 60, None], "european_aqi": [50, 85, 30, None],
               "birch_pollen": [None, None, None, None]},
}

REVERSE = {"lat": "18.5192839", "lon": "73.8524863", "osm_type": "node", "osm_id": 2266580379, "category": "place",
           "type": "suburb", "name": "Shaniwar Peth",
           "display_name": "Shaniwar Peth, Pune, Maharashtra, 411030, India",
           "address": {"suburb": "Shaniwar Peth", "city": "Pune", "state": "Maharashtra", "country": "India",
                       "country_code": "in"}}


@pytest.fixture
def calls(monkeypatch):
    clear_cache()
    gw.clear_nominatim_cache()
    log = []

    def fake(url, params=None, **kw):
        log.append((url, dict(params or {})))
        if url == gw.GEOCODING_URL:
            return {"results": GEO.get(params["name"], [])}
        if url == gw.FORECAST_URL:
            return FORECAST
        if url == gw.AIR_QUALITY_URL:
            return AIR
        if url.endswith("/reverse"):
            return REVERSE
        if url.endswith("/search"):
            if "Eiffel" not in params["q"]:
                return []
            return [{"lat": "48.8582602", "lon": "2.2944991", "name": "Eiffel Tower", "type": "attraction",
                     "display_name": "Eiffel Tower, Paris, France", "address": {"country": "France",
                                                                                "country_code": "fr"}}]
        raise AssertionError(url)

    monkeypatch.setattr(gw, "http_get", fake)
    monkeypatch.setattr(gw, "_sleep", lambda seconds: log.append(("sleep", seconds)))
    return log


@pytest.mark.parametrize("cls", [gw.Weather_Forecast_Tool, gw.Air_Quality_Tool, gw.Geocoding_Tool])
def test_cards(cls):
    tool = cls()
    assert tool.tool_name == cls.__name__
    assert cls.tool_category == "Geo & weather" and cls.tool_category in CATEGORIES
    assert cls.load_with_all is False
    assert tool.demo_commands and all(d["command"].startswith("execution = tool.execute(") for d in tool.demo_commands)
    assert tool.user_metadata["limitation"] and tool.input_types


def test_parse_coordinates_and_geometry():
    assert gw.parse_coordinates("18.52, 73.85") == (18.52, 73.85)
    assert gw.parse_coordinates("33.9S 151.2E") == (-33.9, 151.2)
    assert gw.parse_coordinates([40.7, "-74.0"]) == (40.7, -74.0)
    assert gw.parse_coordinates({"lat": 1, "lng": 2}) == (1.0, 2.0)
    assert gw.parse_coordinates("Pune, India") is None
    with pytest.raises(ToolError):
        gw.parse_coordinates("95, 10")
    # London to Paris is about 344 km, heading south-east.
    km = gw.haversine_km(51.5074, -0.1278, 48.8566, 2.3522)
    assert 340 < km < 348
    assert gw.compass_point(gw.initial_bearing(51.5074, -0.1278, 48.8566, 2.3522)) == "SSE"
    assert gw.compass_point(359) == "N" and gw.compass_point(90) == "E"


def test_resolve_place_ambiguity_and_qualifiers(calls):
    picked = gw.resolve_place("Springfield")
    assert picked["admin1"] == "Missouri"
    assert "several places" in picked["note"] and "Illinois" in picked["note"]
    picked = gw.resolve_place("Springfield, IL")
    assert picked["admin1"] == "Illinois"
    assert gw.resolve_place("Pune, India")["country_code"] == "IN"
    assert calls[-1][1]["name"] == "Pune"
    with pytest.raises(ToolError, match="Give both"):
        gw.resolve_place("", latitude=10)


def test_weather_forecast(calls):
    result = gw.Weather_Forecast_Tool().execute(place="Pune, India", days="2", hours=2)
    assert "error" not in result
    assert result["place"]["label"] == "Pune, Maharashtra, India"
    assert "note" not in result  # 'India' rules out Pune, Timor-Leste
    assert result["current"]["conditions"] == "Clear sky" and result["current"]["wind_from"] == "NE"
    assert result["daily"][1]["conditions"] == "Moderate rain" and result["daily"][1]["sunrise"] == "07:03"
    assert result["daily"][1]["summary"].startswith("Fri 25 Dec: Moderate rain, 17–30.1°C")
    assert "70% chance" in result["daily"][1]["summary"]
    assert len(result["hourly"]) == 2 and result["headline"].startswith("Now at Pune")
    params = calls[-1][1]
    assert params["forecast_days"] == 2 and params["forecast_hours"] == 2 and params["timezone"] == "auto"
    assert len(json.dumps(result, ensure_ascii=False)) < 8000
    assert "Timor-Leste" in gw.Weather_Forecast_Tool().execute(place="Pune")["note"]


def test_weather_imperial_coordinates_and_errors(calls):
    result = gw.Weather_Forecast_Tool().execute(latitude="41.88", longitude="-87.63", days=99, units="imperial")
    params = calls[-1][1]
    assert params["forecast_days"] == 16 and params["temperature_unit"] == "fahrenheit"
    assert params["wind_speed_unit"] == "mph" and "hourly" not in params
    assert result["place"]["resolved_from"] == "coordinates"
    assert "error" in gw.Weather_Forecast_Tool().execute()
    assert "No place" in gw.Weather_Forecast_Tool().execute(place="Xyzzyplace")["error"]
    assert "outside" in gw.Weather_Forecast_Tool().execute(latitude=200, longitude=1)["error"]


def test_weather_service_error(monkeypatch):
    clear_cache()

    def fail(url, params=None, **kw):
        raise ToolError("api.open-meteo.com did not answer in time.")

    monkeypatch.setattr(gw, "http_get", fail)
    result = gw.Weather_Forecast_Tool().execute(place="10, 20")
    assert result["error"].startswith("api.open-meteo.com")


def test_forecast_budget():
    result = {"daily": [{"date": f"2026-12-{i:02d}", "summary": "x" * 200, "conditions": "y" * 300}
                        for i in range(1, 17)], "hourly": [{"time": "t", "temp": "z" * 100} for _ in range(48)]}
    trimmed = gw._fit_budget(result)
    assert len(json.dumps(trimmed)) <= gw.RESULT_BUDGET
    assert "conditions" not in trimmed["daily"][0] and "hourly_note" in trimmed


def test_air_quality(calls):
    result = gw.Air_Quality_Tool().execute(place="18.52,73.85", days="2")
    us, eu = result["current"]["us_aqi"], result["current"]["european_aqi"]
    assert us["category"] == "Unhealthy for Sensitive Groups" and us["dominant_pollutant"].startswith("PM2.5")
    assert eu["category"] == "Poor" and eu["dominant_pollutant"].startswith("O3")
    assert result["current"]["pollutants_ug_m3"]["PM2.5"] == 27.2
    day1, day2 = result["daily_max"]
    assert day1["us_aqi_max"] == 155 and day1["us_category"] == "Unhealthy" and day1["peak_time"] == "14:00"
    assert day2["european_category"] == "Fair" and "birch_max" not in day1
    assert "Europe" in result["pollen"]["note"] and "not station" in result["data_note"]
    params = calls[-1][1]
    assert params["forecast_days"] == 2 and "us_aqi_pm2_5" in params["current"]


def test_air_quality_without_pollen(calls):
    result = gw.Air_Quality_Tool().execute(latitude=52.52, longitude=13.41, include_pollen="false")
    assert "pollen" not in result and "pollen" not in calls[-1][1]["current"]


def test_geocoding_search(calls):
    result = gw.Geocoding_Tool().execute(action="search", query="Springfield", count="1")
    assert result["count"] == 1 and result["candidates"][0]["admin1"] == "Missouri"
    assert result["candidates"][0]["population"] == 170188
    fallback = gw.Geocoding_Tool().execute(query="Eiffel Tower")
    assert fallback["candidates"][0]["latitude"] == 48.85826
    assert "OpenStreetMap" in fallback["attribution"]


def test_geocoding_reverse_throttle_and_cache(calls):
    tool = gw.Geocoding_Tool()
    result = tool.execute(latitude=18.52, longitude=73.85, zoom="suburb")
    assert result["action"] == "reverse" and result["address"]["city"] == "Pune"
    assert "OpenStreetMap contributors" in result["attribution"]
    nominatim = [c for c in calls if c[0] != "sleep" and "nominatim" in c[0]]
    assert nominatim[-1][1]["zoom"] == 14
    tool.execute(action="reverse", query="18.52, 73.85", zoom="suburb")  # cached: no new request
    assert len([c for c in calls if c[0] != "sleep" and "nominatim" in c[0]]) == 1
    tool.execute(action="reverse", query="18.53, 73.86")
    sleeps = [c[1] for c in calls if c[0] == "sleep"]
    assert sleeps and 0 < sleeps[0] <= 1.0


def test_geocoding_distance_and_timezone(calls):
    tool = gw.Geocoding_Tool()
    result = tool.execute(query="Pune, India", to="Mumbai")
    assert result["action"] == "distance"
    assert 115 < result["distance_km"] < 125 and result["compass"] in ("NW", "WNW", "NNW")
    assert abs(result["distance_miles"] - result["distance_km"] / 1.609344) < 0.02
    tz = tool.execute(action="timezone", query="18.52, 73.85")
    assert tz["timezone"] == "Asia/Kolkata" and tz["utc_offset"] == "UTC+05:30"
    assert len(tz["local_time"]) == 16


def test_geocoding_errors(calls):
    tool = gw.Geocoding_Tool()
    assert "Unknown action" in tool.execute(action="teleport", query="Pune")["error"]
    assert "destination" in tool.execute(action="distance", query="Pune")["error"]
    assert "error" in tool.execute(action="search", query="")
    assert "error" in tool.execute(action="reverse", query="not coordinates")
    assert "No place" in tool.execute(action="timezone", query="Atlantisxx")["error"]
