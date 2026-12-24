import json
import os

import pytest

from tooler.tools.extra import data_tools as dt
from tooler.tools.extra._common import CATEGORIES, FetchResult, ToolError

TOOLS = [(dt.CSV_Analyzer_Tool, "Data"), (dt.Chart_Generator_Tool, "Data"), (dt.ICS_Calendar_Tool, "General")]


@pytest.mark.parametrize("cls, category", TOOLS)
def test_cards(cls, category):
    card = cls().get_metadata()
    assert card["tool_name"] == cls.__name__
    assert cls.tool_category == category and category in CATEGORIES
    assert cls.load_with_all is False and not getattr(cls, "require_llm_engine", False)
    assert card["demo_commands"] and all("tool.execute(" in d["command"] for d in card["demo_commands"])


@pytest.fixture
def outdir(monkeypatch, tmp_path):
    for cls, _ in TOOLS:
        monkeypatch.setattr(cls, "ensure_output_dir", lambda self: str(tmp_path))
    return tmp_path


# ----------------------------------------------------------------------------- CSV_Analyzer_Tool
CSV = """name,dept,salary,start,active
Alice,Eng,120000,2020-01-15,true
Bob,Eng,95000,2021-03-01,false
Cara,Sales,70000,2019-07-30,true
Dan,Sales,,2022-11-11,true
Eve,Eng,130000,2018-05-05,yes
Eve,Eng,130000,2018-05-05,yes
"""


def test_csv_profile_and_issues():
    out = dt.CSV_Analyzer_Tool().execute(csv_text=CSV)
    assert out["format"] == {"delimiter": "comma", "has_header": True, "rows": 6, "columns": 5}
    cols = {c["name"]: c for c in out["columns"]}
    assert cols["salary"]["type"] == "integer" and cols["salary"]["missing"] == 1
    assert (cols["salary"]["min"], cols["salary"]["max"], cols["salary"]["median"]) == (70000, 130000, 120000)
    assert cols["start"]["type"] == "date" and cols["start"]["span_days"] == 1651
    assert cols["active"]["type"] == "boolean" and cols["dept"]["top_values"][0] == ["Eng", 4]
    assert {"issue": "duplicate_rows", "count": 1, "detail": "rows identical to an earlier row ([row, first seen at])",
            "examples": [[6, 5]]} in out["issues"]
    assert out["rows"][3]["salary"] is None and out["rows"][4]["active"] is True
    assert out["preview_markdown"].startswith("| name | dept | salary |")


def test_csv_operations():
    tool = dt.CSV_Analyzer_Tool()
    ops = [{"op": "filter", "column": "dept", "operator": "==", "value": "Eng"},
           {"op": "group_by", "by": "dept", "aggregates": {"salary": ["mean", "max", "count"]}}]
    out = tool.execute(csv_text=CSV, operations=ops, profile=False)
    assert out["rows"] == [{"dept": "Eng", "mean_salary": 118750.0, "max_salary": 130000, "count_salary": 4}]
    assert "columns" not in out
    out = tool.execute(csv_text=CSV, operations=[{"op": "sort", "by": "salary", "descending": True},
                                                 {"op": "top", "n": 3}, {"op": "select", "columns": ["name"]}])
    assert out["rows"] == [{"name": "Eve"}, {"name": "Eve"}, {"name": "Alice"}]
    text_ops = tool.execute(csv_text=CSV, operations="filter salary > 100000; sort salary desc", profile="no")
    assert text_ops["result_rows"] == 3 and text_ops["operations"][0] == "filter salary > 100000 -> 3 rows"
    assert "Unknown operation" in tool.execute(csv_text=CSV, operations=[{"op": "frobnicate"}])["error"]


def test_csv_delimiters_headers_and_limits():
    tool = dt.CSV_Analyzer_Tool()
    tsv = tool.execute(csv_text="a\tb\n1\t2\n3\t4\n")
    assert tsv["format"]["delimiter"] == "tab" and tsv["rows"] == [{"a": 1, "b": 2}, {"a": 3, "b": 4}]
    semi = tool.execute(csv_text="1;2;3\n4;5;6\n7;8;9\n")
    assert semi["format"]["has_header"] is False and semi["columns"][0]["name"] == "column_1"
    wide = tool.execute(csv_text="," * 50000)
    assert wide["format"]["columns"] == dt.MAX_CSV_COLUMNS and any("columns were read" in n for n in wide["notes"])
    assert len(json.dumps(wide)) < 9000
    assert "over 5 MB" in tool.execute(csv_text="x\n" + "1\n" * 3_000_000)["error"]
    assert "Give the CSV text" in tool.execute(csv_text="")["error"]


def test_csv_url(monkeypatch):
    seen = {}

    def fake(url, max_bytes=None, **kw):
        seen["url"] = url
        return FetchResult(url, 200, {"content-type": "text/csv"}, b"day,tip\nFri,2\nSat,3\nSat,5\n", [], 5, False)

    monkeypatch.setattr(dt, "fetch_public_url", fake)
    out = dt.CSV_Analyzer_Tool().execute(url="https://example.com/tips.csv",
                                         operations=[{"op": "group_by", "by": "day", "aggregates": {"tip": "sum"}}])
    assert seen["url"] == "https://example.com/tips.csv" and "error" not in out, out
    assert {r["day"]: r["sum_tip"] for r in out["rows"]} == {"Fri": 2, "Sat": 8}


# ----------------------------------------------------------------------------- Chart_Generator_Tool
DATA = [{"month": "Jan", "sales": 10, "region": "N"}, {"month": "Feb", "sales": 14, "region": "N"},
        {"month": "Jan", "sales": 7, "region": "S"}, {"month": "Feb", "sales": 9, "region": "S"}]
SVG = '<svg xmlns="http://www.w3.org/2000/svg"><rect/></svg>'


@pytest.fixture
def kroki(monkeypatch):
    posts = []

    def fake_post(url, data=None, **kw):
        posts.append((url, json.loads(data.decode("utf-8") if isinstance(data, bytes) else data)))
        return SVG

    monkeypatch.setattr(dt, "http_post", fake_post)
    return posts


@pytest.mark.parametrize("chart_type, kw, mark", [
    ("bar", {"x": "month", "y": "sales", "color": "region"}, "bar"),
    ("line", {"x": "month", "y": "sales"}, "line"),
    ("scatter", {"x": "sales", "y": "sales"}, "circle"),
    ("area", {"x": "month", "y": ["sales"]}, "area"),
    ("histogram", {"x": "sales"}, "bar"),
])
def test_chart_types(outdir, kroki, chart_type, kw, mark):
    out = dt.Chart_Generator_Tool().execute(data=DATA, chart_type=chart_type, title="T", **kw)
    assert "error" not in out, out
    spec = out["spec"]
    assert spec["$schema"].startswith("https://vega.github.io/schema/vega-lite/v5") and spec["mark"]["type"] == mark
    assert out["format"] == "svg" and out["renderer"] == "Kroki" and kroki[-1][0].endswith("/vegalite/svg")
    assert open(out["image"]).read() == SVG and os.path.dirname(out["image"]) == str(outdir)
    assert os.path.exists(out["spec_file"])


def test_chart_pie_csv_and_custom_spec(outdir, kroki):
    tool = dt.Chart_Generator_Tool()
    pie = tool.execute(data=DATA, chart_type="pie", x="region", y="sales")
    assert pie["spec"]["layer"][0]["mark"]["type"] == "arc" and pie["spec"]["encoding"]["theta"]["field"] == "sales"
    csv = tool.execute(data="month,sales\nJan,10\nFeb,14\n", chart_type="bar", x="month", y="sales")
    assert csv["points"] == 2 and "error" not in csv
    custom = tool.execute(spec={"mark": "bar", "data": {"values": DATA[:2]},
                                "encoding": {"x": {"field": "month"}, "y": {"field": "sales", "type": "quantitative"}}})
    assert custom["chart_type"] == "custom" and kroki[-1][1]["mark"] == "bar"


def test_chart_kroki_failure_returns_spec(outdir, monkeypatch):
    def down(*a, **kw):
        raise ToolError("Kroki answered HTTP 503")

    def down_png(*a, **kw):
        raise dt.RenderError("Kroki answered HTTP 503", syntax=False)

    monkeypatch.setattr(dt, "http_post", down)
    monkeypatch.setattr(dt, "render_kroki", down_png)
    for fmt in ("svg", "png"):
        out = dt.Chart_Generator_Tool().execute(data=DATA, chart_type="bar", x="month", y="sales", image_format=fmt)
        assert "Could not render" in out["error"] and out["spec"]["mark"]["type"] == "bar"
        assert os.path.exists(out["spec_file"])


def test_chart_errors(outdir, kroki):
    tool = dt.Chart_Generator_Tool()
    assert "Unknown x field 'nope'" in tool.execute(data=DATA, chart_type="bar", x="nope", y="sales")["error"]
    assert "Unknown chart_type" in tool.execute(data=DATA, chart_type="radar", x="month", y="sales")["error"]
    assert "Give data" in tool.execute(data=[], chart_type="bar")["error"]
    many = tool.execute(data=[{"x": i, "y": i} for i in range(dt.MAX_POINTS + 10)], chart_type="line", x="x", y="y")
    assert any("data points were used" in n for n in many["notes"])
    assert len(kroki) == 1 and len(kroki[0][1]["data"]["values"]) == dt.MAX_POINTS


# ----------------------------------------------------------------------------- ICS_Calendar_Tool
EVENTS = [
    {"title": "Team sync; weekly, with notes", "start": "2027-01-04 10:00", "duration": "30m",
     "timezone": "Europe/Berlin", "repeat": "every week on Monday and Wednesday until 2027-03-31",
     "reminder": "15 minutes before", "location": "Room 4, HQ", "description": "Agenda:\nline two " + "x" * 120},
    {"title": "Launch", "date": "2027-02-01", "all_day": True},
    {"title": "Monthly review", "start": "2027-01-15T09:00", "end": "2027-01-15T10:00",
     "repeat": "monthly on the last Friday", "timezone": "America/New_York"},
]


def test_ics_create_rfc5545(outdir):
    out = dt.ICS_Calendar_Tool().execute(events=EVENTS, calendar_name="Demo")
    assert out["event_count"] == 3 and os.path.dirname(out["path"]) == str(outdir)
    first = out["events"][0]
    assert first["rrule"] == "FREQ=WEEKLY;BYDAY=MO,WE;UNTIL=20270331T215959Z"  # end of day, CEST
    assert first["reminders"] == ["15 minutes before"] and first["end"] == "2027-01-04 10:30:00+01:00"
    assert out["events"][2]["rrule"] == "FREQ=MONTHLY;BYDAY=-1FR"
    ics = open(out["path"], newline="", encoding="utf-8").read()
    lines = ics.split("\r\n")
    assert "\n" not in ics.replace("\r\n", "") and max(len(line.encode()) for line in lines) <= 75
    for needle in ("BEGIN:VTIMEZONE", "TZID:Europe/Berlin", "DTSTART;TZID=Europe/Berlin:20270104T100000",
                   "SUMMARY:Team sync\\; weekly\\, with notes", "LOCATION:Room 4\\, HQ", "TRIGGER:-PT15M",
                   "DTSTART;VALUE=DATE:20270201", "X-WR-CALNAME:Demo"):
        assert needle in ics, needle
    assert sum(line.startswith("UID:") for line in lines) == 3 and any(line.startswith("DTSTAMP:") for line in lines)
    assert any(line.startswith(" ") for line in lines)  # folded description


def test_ics_round_trip_and_utf8_folding(outdir):
    tool = dt.ICS_Calendar_Tool()
    ics = open(tool.execute(events=EVENTS)["path"], newline="", encoding="utf-8").read()
    parsed = tool.execute(action="parse", ics_text=ics)
    by_name = {e["summary"]: e for e in parsed["events"]}
    sync = by_name["Team sync; weekly, with notes"]
    assert sync["recurrence"] == "Every week on Monday and Wednesday, until 31 March 2027."
    assert sync["location"] == "Room 4, HQ" and sync["description"].endswith("x" * 120)
    assert by_name["Launch"]["all_day"] is True and by_name["Monthly review"]["recurrence"] == \
        "Every month on the last Friday."
    title = ("Café ☕ " * 12).strip()
    out = tool.execute(events=[{"title": title, "start": "2027-01-05 09:00", "reminders": ["at start", "1 day before"]}])
    assert out["events"][0]["reminders"] == ["at start", "1 day before"]
    text = open(out["path"], newline="", encoding="utf-8").read()
    assert max(len(line.encode()) for line in text.split("\r\n")) <= 75
    assert tool.execute(ics_text=text)["events"][0]["summary"] == title


@pytest.mark.parametrize("words, rrule", [
    ("daily", "FREQ=DAILY"),
    ("every 2 weeks on Tuesday", "FREQ=WEEKLY;INTERVAL=2;BYDAY=TU"),
    ("every weekday", "FREQ=WEEKLY;BYDAY=MO,TU,WE,TH,FR"),
    ("every 3 months for 6 times", "FREQ=MONTHLY;INTERVAL=3;COUNT=6"),
    ("first Monday of every month", "FREQ=MONTHLY;BYDAY=1MO"),
    ("yearly", "FREQ=YEARLY"),
])
def test_ics_rrule_words(outdir, words, rrule):
    out = dt.ICS_Calendar_Tool().execute(events=[{"title": "x", "start": "2027-01-05 09:00", "repeat": words}])
    assert out["events"][0]["rrule"] == rrule


def test_ics_errors(outdir):
    tool = dt.ICS_Calendar_Tool()
    assert "Could not read the date/time" in tool.execute(events=[{"title": "bad", "start": "not a date"}])["error"]
    assert "Give events" in tool.execute(events=[])["error"]
    assert "BEGIN:VCALENDAR" in tool.execute(action="parse", ics_text="garbage")["error"]
    assert "Could not understand the recurrence" in tool.execute(
        events=[{"title": "x", "start": "2027-01-05 09:00", "repeat": "now and then"}])["error"]
