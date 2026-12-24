from datetime import datetime, timezone

import pytest

from tooler.tools.extra import se_time
from tooler.tools.extra._common import CATEGORIES
from tooler.tools.extra.se_time import Cron_Expression_Tool, Date_Calculator_Tool, Timezone_Converter_Tool

TOOLS = [Cron_Expression_Tool, Timezone_Converter_Tool, Date_Calculator_Tool]


@pytest.fixture(autouse=True)
def fixed_now(monkeypatch):
    monkeypatch.setattr(se_time, "_now", lambda: datetime(2026, 12, 24, 10, 0, tzinfo=timezone.utc))


@pytest.mark.parametrize("cls", TOOLS)
def test_cards(cls):
    tool = cls()
    assert tool.tool_name == cls.__name__
    assert tool.tool_category in CATEGORIES
    assert cls.load_with_all is False
    assert tool.demo_commands and all("execution = tool.execute(" in d["command"] for d in tool.demo_commands)
    assert tool.user_metadata["limitation"] and tool.user_metadata["best_practice"]
    assert Cron_Expression_Tool().tool_category == "Software engineering"


# --------------------------------------------------------------------------- Cron
def test_cron_description_and_runs():
    out = Cron_Expression_Tool().execute(expression="*/15 9-17 * * 1-5", count="3")
    assert out["description"] == "Every 15 minutes, between 09:00 and 17:59, on Monday through Friday."
    assert [r["local"] for r in out["next_runs"]] == [
        "2026-12-24T10:15:00+00:00", "2026-12-24T10:30:00+00:00", "2026-12-24T10:45:00+00:00"]
    assert out["fields"]["dow"]["values"] == "Mon-Fri"
    assert any("GitHub Actions" in n for n in out["notes"])


@pytest.mark.parametrize("expression,description", [
    ("0 0 1 1 *", "At 00:00 on January 1."),
    ("@hourly", "At minute 0 past every hour."),
    ("0 */2 * * *", "At minute 0 past every 2nd hour."),
    ("30 0 9 * * MON-FRI", "At 09:00:30 on Monday through Friday."),
    ("0 0 12 ? * mon-fri", "At 12:00 on Monday through Friday."),
])
def test_cron_descriptions(expression, description):
    assert Cron_Expression_Tool().execute(expression=expression, count=0)["description"] == description


def test_cron_or_semantics_and_sunday_seven():
    out = Cron_Expression_Tool().execute(expression="0 9 1,15 * FRI", count=3)
    assert [r["local"][:10] for r in out["next_runs"]] == ["2026-12-25", "2027-01-01", "2027-01-08"]
    assert any("EITHER" in n for n in out["notes"])
    sunday = Cron_Expression_Tool().execute(expression="0 0 * * 7", count=1)
    assert sunday["next_runs"][0]["weekday"] == "Sunday"


def test_cron_dst_gap_and_repeat():
    tool = Cron_Expression_Tool()
    gap = tool.execute(expression="30 2 * * *", timezone="America/New_York", start="2027-03-13T12:00", count=2)
    assert gap["next_runs"][0]["local"] == "2027-03-14T03:00:00-04:00" and "jump" in gap["next_runs"][0]["note"]
    assert gap["next_runs"][1]["utc"] == "2027-03-15T06:30:00Z"
    fixed = tool.execute(expression="30 1 * * *", timezone="America/New_York", start="2027-11-06T12:00", count=2)
    assert [r["utc"] for r in fixed["next_runs"]] == ["2027-11-07T05:30:00Z", "2027-11-08T06:30:00Z"]
    wild = tool.execute(expression="*/30 1 * * *", timezone="America/New_York", start="2027-11-07T00:00", count=4)
    assert [r["utc"][11:16] for r in wild["next_runs"]] == ["05:00", "05:30", "06:00", "06:30"]
    warned = tool.execute(expression="30 2 * * *", timezone="America/New_York", start="2027-01-01", count=1)
    assert "2027-03-14" in warned["dst_warnings"][0]


def test_cron_command_line_and_uneven_step():
    out = Cron_Expression_Tool().execute(expression="0 5 * * * /usr/bin/backup.sh", count=1)
    assert out["normalized"] == "0 5 * * *" and any("command" in n for n in out["notes"])
    uneven = Cron_Expression_Tool().execute(expression="*/7 * * * *", count=0)
    assert any("4 minutes later" in n for n in uneven["notes"])


@pytest.mark.parametrize("expression,fragment", [
    ("", "Give a cron expression"),
    ("* * *", "Expected 5 fields"),
    ("61 * * * *", "out of range 0-59"),
    ("0 24 * * *", "midnight is 0"),
    ("5-1 * * * *", "runs backwards"),
    ("0 9 * * MOM", "not a number"),
    ("0 9 * MON *", "day name"),
    ("*/0 * * * *", "step"),
    ("0 0 L * *", "Quartz"),
    ("0 9 * * 1#1", "nth weekday"),
    ("0 0 30 2 *", "never runs"),
    ("@reboot", "@reboot"),
    ("0 0 12 * * ? 2026", "Quartz"),
])
def test_cron_errors(expression, fragment):
    out = Cron_Expression_Tool().execute(expression=expression)
    assert fragment in out["error"]


def test_cron_bad_timezone_and_start():
    assert "Unknown time zone" in Cron_Expression_Tool().execute(expression="* * * * *", timezone="Mars/Base")["error"]
    assert "start" in Cron_Expression_Tool().execute(expression="* * * * *", start="whenever")["error"]


# --------------------------------------------------------------------------- Time zones
def test_convert_with_alias_city_and_date_change():
    out = Timezone_Converter_Tool().execute(time="2026-12-24 15:00", from_timezone="America/New_York",
                                            to_timezones="Asia/Tokyo, IST, London")
    tokyo, india, london = out["conversions"]
    assert out["utc"] == "2026-12-24T20:00:00Z"
    assert tokyo["local"] == "2026-12-25T05:00:00+09:00" and tokyo["date_change"].startswith("next day")
    assert india["timezone"] == "Asia/Kolkata" and india["difference_from_source"] == "10h30m ahead"
    assert london["timezone"] == "Europe/London" and london["next_dst_change"].startswith("2027-03-28")
    assert any("ambiguous" in n for n in out["notes"])
    assert out["source"]["dst_in_effect"] is False


def test_convert_dst_gap_relative_times_and_offsets():
    tool = Timezone_Converter_Tool()
    gap = tool.execute(time="2026-03-08 02:30", from_timezone="America/New_York", to_timezones=["UTC"])
    assert gap["utc"] == "2026-03-08T07:30:00Z" and "does not exist" in gap["notes"][0]
    tomorrow = tool.execute(time="tomorrow 9am", from_timezone="Europe/Berlin", to_timezones=["UTC+05:30"])
    assert tomorrow["source"]["local"] == "2026-12-25T09:00:00+01:00"
    assert tomorrow["conversions"][0]["local"] == "2026-12-25T13:30:00+05:30"
    summer = tool.execute(time="2026-07-01T12:00:00Z", from_timezone="Europe/Paris", to_timezones=["PST"])
    assert summer["conversions"][0]["utc_offset"] == "UTC-07:00" and summer["conversions"][0]["dst_in_effect"]


def test_convert_errors():
    tool = Timezone_Converter_Tool()
    assert "Did you mean America/New_York" in tool.execute(to_timezones="Amrica/New_York")["error"]
    assert "Could not read the time" in tool.execute(time="sometime soon", to_timezones="UTC")["error"]
    assert "At most 20" in tool.execute(to_timezones=[f"UTC+{i // 2}:{30 * (i % 2):02d}" for i in range(21)])["error"]


def test_working_hours_overlap_and_compromise():
    tool = Timezone_Converter_Tool()
    out = tool.execute(time="2027-01-12", from_timezone="America/New_York", to_timezones=["Europe/Berlin"],
                       working_hours={"Europe/Berlin": "8-4"})
    assert out["windows"][0]["start_utc"] == "2027-01-12T14:00:00Z" and out["windows"][0]["minutes"] == 60
    assert any("08:00-16:00" in n for n in out["notes"])
    none = tool.execute(time="2027-01-12", from_timezone="Europe/London",
                        to_timezones="America/Los_Angeles, Asia/Kolkata", working_hours=True, meeting_minutes=60)
    assert none["windows"] == [] and len(none["best_slots"]) == 3
    assert "Working-hours mode needs" in tool.execute(working_hours=True)["error"]
    assert "should look like" in tool.execute(to_timezones="UTC", working_hours="nine to five-ish-x")["error"]


# --------------------------------------------------------------------------- Dates
def test_difference_with_holidays():
    out = Date_Calculator_Tool().execute(date="2026-12-24", end_date="2027-03-01",
                                         holidays=[{"date": "2026-12-25", "name": "Christmas"}, "2027-01-01"])
    assert out["action"] == "difference" and out["days"] == 67
    assert out["calendar"]["text"] == "2 months and 5 days" and out["weeks"] == "9 weeks and 4 days"
    assert out["business_days"] == 45 and out["business_days_inclusive"] == 46
    assert out["holidays_excluded"] == ["2026-12-25", "2027-01-01"]
    back = Date_Calculator_Tool().execute(action="diff", date="2027-03-01", end_date="2026-12-24")
    assert back["days"] == -67 and back["calendar"]["months"] == -2


def test_difference_elapsed_across_dst():
    out = Date_Calculator_Tool().execute(action="difference", date="2026-03-07 12:00", end_date="2026-03-08 12:00",
                                         timezone="America/New_York")
    assert out["elapsed"]["total_hours"] == 23.0 and any("Wall-clock" in n for n in out["notes"])


def test_add_and_subtract():
    tool = Date_Calculator_Tool()
    assert tool.execute(date="2026-12-24", duration="10 business days", holidays="2026-12-25,2027-01-01")["result"] == "2027-01-11"
    assert tool.execute(date="2026-12-24", duration="-10 business days", weekend="fri,sat")["result"] == "2026-12-10"
    clamp = tool.execute(action="add", date="2027-01-31", duration="1 month")
    assert clamp["result"] == "2027-02-28" and "clamped" in clamp["notes"][0]
    assert tool.execute(action="subtract", date="2026-12-24", duration="3 weeks 2 days")["result"] == "2026-12-01"
    assert tool.execute(date="2026-12-24 10:00", duration="2h30m")["result"] == "2026-12-24T12:30:00+00:00"
    assert tool.execute(date="2026-01-31", duration="P1M15D")["result"] == "2026-03-15"
    assert tool.execute(date="2026-03-07 12:00", duration="24 hours", timezone="America/New_York")["result"] == \
        "2026-03-08T13:00:00-04:00"
    assert tool.execute(date="2026-03-07 12:00", duration="1 day", timezone="America/New_York")["result"] == \
        "2026-03-08T12:00:00-04:00"
    assert "Could not read" in tool.execute(duration="3 fortnights")["error"]
    assert "whole numbers" in tool.execute(duration="1.5 months")["error"]


def test_info_and_timestamps():
    tool = Date_Calculator_Tool()
    info = tool.execute(date="Dec 24 2026")
    assert info["weekday"] == "Thursday" and info["iso_week"] == "2026-W52" and info["quarter"] == "Q4"
    assert info["weekday_in_month"] == "4th Thursday of December 2026" and info["days_from_today"] == 0
    assert tool.execute(action="info", date="2028-02-29")["leap_year"] is True
    ms = tool.execute(action="timestamp", timestamp="1798142400000", timezone="Europe/Berlin")
    assert ms["utc"] == "2026-12-24T20:00:00Z" and ms["local"] == "2026-12-24T21:00:00+01:00"
    assert "milliseconds" in ms["notes"][0]
    back = tool.execute(action="timestamp", date="2026-12-24T15:00-05:00")
    assert back["unix_seconds"] == 1798142400 and back["unix_milliseconds"] == 1798142400000
    assert "not a Unix timestamp" in tool.execute(action="timestamp", timestamp="soon")["error"]


def test_date_errors():
    tool = Date_Calculator_Tool()
    assert "Unknown action" in tool.execute(action="nope")["error"]
    assert "end_date" in tool.execute(action="difference", date="2026-01-01")["error"]
    assert "not an ISO date" in tool.execute(date="2026-01-01", end_date="2026-02-01", holidays=["xmas"])["error"]
    assert "not a day name" in tool.execute(date="2026-01-01", end_date="2026-02-01", weekend="7")["error"]
    assert "Could not read the date" in tool.execute(action="info", date="the day after")["error"]
