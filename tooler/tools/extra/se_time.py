"""Time tools: cron schedules, time-zone conversion with meeting overlaps, and date arithmetic.

* Cron_Expression_Tool explains and validates cron expressions (5 fields, 6 with seconds first, @-macros) and lists
  the next run times in an IANA time zone with Vixie cron/cronie rules (day-of-month OR day-of-week when both are
  restricted; fixed-time jobs in a DST gap run right after the jump, and only once in a repeated hour).
* Timezone_Converter_Tool converts a time between zones (IANA names, common abbreviations, city names, UTC offsets)
  and finds working-hour overlaps across zones.
* Date_Calculator_Tool: differences (incl. business days), adding durations, facts about a date, Unix timestamps.

Everything runs locally with the standard library's ``zoneinfo`` (system IANA database or the ``tzdata`` package):
no network, no key. Holidays are not built in; pass them in, e.g. from Public_Holidays_Tool.
"""

from __future__ import annotations

import difflib
import functools
import heapq
import json
import re
from dataclasses import dataclass, field
from datetime import date as Date
from datetime import datetime as DateTime
from datetime import time as Time
from datetime import timedelta
from datetime import timezone as FixedOffset
from datetime import tzinfo
from typing import Any, Dict, Iterator, List, Optional, Set, Tuple
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError, available_timezones

from ..base import BaseTool
from ._common import ToolError, clip, error_result

UTC = FixedOffset.utc
EPOCH = DateTime(1970, 1, 1, tzinfo=UTC)
WEEKDAYS = ["Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday"]  # date.weekday() order
MONTHS = ["January", "February", "March", "April", "May", "June", "July", "August", "September", "October",
          "November", "December"]
CRON_DAYS = ["Sunday", "Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday"]  # cron numbering 0-6


def _now() -> DateTime:
    """The current time (tests replace this)."""
    return DateTime.now(UTC)


# --------------------------------------------------------------------------- #
# Time zones
# --------------------------------------------------------------------------- #
_UTC_NAMES = {"UTC", "Z", "ZULU", "UCT", "ETC/UTC", "UNIVERSAL", "GMT0", "ETC/GMT"}
_ABBREVIATIONS: Dict[str, Tuple[str, str]] = {}
for _names, _zone, _extra in [
    ("PST PDT PT PACIFIC", "America/Los_Angeles", "It follows DST (PST/PDT); for a fixed offset write 'UTC-8'."),
    ("MST MDT MT MOUNTAIN", "America/Denver", "Arizona (America/Phoenix) stays on MST all year."),
    ("CST CDT CT CENTRAL", "America/Chicago", "CST also means China Standard Time (Asia/Shanghai, UTC+8)."),
    ("EST EDT ET EASTERN", "America/New_York", "It follows DST (EST/EDT); for a fixed offset write 'UTC-5'."),
    ("AKST AKDT", "America/Anchorage", ""), ("HST", "Pacific/Honolulu", ""),
    ("AST ADT", "America/Halifax", "AST also means Arabia Standard Time (Asia/Riyadh, UTC+3)."),
    ("GMT", "UTC", "For UK civil time (GMT/BST) use Europe/London."),
    ("BST", "Europe/London", "BST also means Bangladesh Standard Time (Asia/Dhaka, UTC+6)."),
    ("WET WEST", "Europe/Lisbon", ""),
    ("CET CEST MET MEST", "Europe/Berlin", "Most of continental Europe shares it."),
    ("EET EEST", "Europe/Athens", "Helsinki, Kyiv, Bucharest and Sofia share it."), ("MSK", "Europe/Moscow", ""),
    ("IST", "Asia/Kolkata", "IST also means Irish (Europe/Dublin) and Israel (Asia/Jerusalem) Standard Time."),
    ("PKT", "Asia/Karachi", ""), ("ICT", "Asia/Bangkok", ""), ("WIB", "Asia/Jakarta", ""),
    ("SGT", "Asia/Singapore", ""), ("HKT", "Asia/Hong_Kong", ""), ("JST", "Asia/Tokyo", ""), ("KST", "Asia/Seoul", ""),
    ("AWST", "Australia/Perth", ""), ("ACST ACDT", "Australia/Adelaide", "Darwin stays on ACST all year."),
    ("AEST AEDT", "Australia/Sydney", "Brisbane (Australia/Brisbane) stays on AEST all year."),
    ("NZST NZDT", "Pacific/Auckland", ""), ("SAST", "Africa/Johannesburg", ""), ("EAT", "Africa/Nairobi", ""),
    ("WAT", "Africa/Lagos", ""), ("GST", "Asia/Dubai", "GST also means South Georgia Time (UTC-2)."),
    ("BRT", "America/Sao_Paulo", ""),
]:
    for _name in _names.split():
        _ABBREVIATIONS[_name] = (_zone, _extra)
_CITIES = {
    "san francisco": "America/Los_Angeles", "seattle": "America/Los_Angeles", "boston": "America/New_York",
    "washington": "America/New_York", "miami": "America/New_York", "atlanta": "America/New_York",
    "austin": "America/Chicago", "dallas": "America/Chicago", "houston": "America/Chicago",
    "bangalore": "Asia/Kolkata", "bengaluru": "Asia/Kolkata", "mumbai": "Asia/Kolkata", "delhi": "Asia/Kolkata",
    "new delhi": "Asia/Kolkata", "beijing": "Asia/Shanghai", "shenzhen": "Asia/Shanghai", "osaka": "Asia/Tokyo",
    "munich": "Europe/Berlin", "frankfurt": "Europe/Berlin", "geneva": "Europe/Zurich", "milan": "Europe/Rome",
    "barcelona": "Europe/Madrid", "tel aviv": "Asia/Jerusalem", "hanoi": "Asia/Ho_Chi_Minh",
}
_REGIONS = {"Africa", "America", "Antarctica", "Asia", "Atlantic", "Australia", "Europe", "Indian", "Pacific"}
_OFFSET_RE = re.compile(r"^(?:utc|gmt)?\s*([+-])\s*(\d{1,2})(?::?(\d{2}))?$", re.I)


@dataclass
class Zone:
    tz: tzinfo
    name: str
    note: Optional[str] = None


@functools.lru_cache(maxsize=1)
def _zone_index() -> Tuple[Dict[str, str], Dict[str, str]]:
    try:
        names = sorted(n for n in available_timezones() if not n.startswith(("posix/", "right/")))
    except Exception:  # no database at all
        names = []
    by_lower = {n.lower(): n for n in names}
    cities: Dict[str, str] = {}
    for n in names:
        region, _, city = n.rpartition("/")
        if region.split("/")[0] in _REGIONS:
            cities.setdefault(city.lower(), n)
    return by_lower, cities


def _load_zone(key: str) -> tzinfo:
    if key == "UTC":
        return UTC
    try:
        return ZoneInfo(key)
    except ZoneInfoNotFoundError:
        raise ToolError(f"The time zone database on this server has no entry for '{key}' (is tzdata installed?). "
                        "UTC and fixed offsets such as 'UTC+05:30' always work.") from None
    except (ValueError, OSError):
        raise ToolError(f"'{clip(key, 40)}' is not a valid time zone name.") from None


def _fmt_offset(offset: Optional[timedelta]) -> str:
    total = int((offset or timedelta(0)).total_seconds())
    sign, total = ("-" if total < 0 else "+"), abs(total)
    return f"{sign}{total // 3600:02d}:{total % 3600 // 60:02d}"


def resolve_timezone(value: Any) -> Zone:
    """An IANA name, abbreviation, city or UTC offset as a :class:`Zone`; raises :class:`ToolError` if unknown."""
    raw = "" if value is None else str(value).strip()
    raw = raw or "UTC"
    if len(raw) > 64:
        raise ToolError("The time zone name is too long; use an IANA name such as 'Europe/Berlin'.")
    upper = raw.upper()
    if upper in _UTC_NAMES:
        return Zone(UTC, "UTC")
    match = _OFFSET_RE.match(raw)
    if match:
        minutes = (int(match.group(2)) * 60 + int(match.group(3) or 0)) * (-1 if match.group(1) == "-" else 1)
        if not -12 * 60 <= minutes <= 14 * 60 or int(match.group(3) or 0) > 59:
            raise ToolError(f"'{raw}' is not a valid UTC offset (the range is -12:00 to +14:00).")
        name = "UTC" + _fmt_offset(timedelta(minutes=minutes))
        return Zone(FixedOffset(timedelta(minutes=minutes), name), name, f"{name} is a fixed offset (no daylight saving).")
    if upper in _ABBREVIATIONS:
        zone, extra = _ABBREVIATIONS[upper]
        note = f"'{raw}' read as {zone}. {extra} Abbreviations are ambiguous; prefer IANA names.".replace("  ", " ")
        return Zone(_load_zone(zone), zone, note)
    by_lower, cities = _zone_index()
    key = re.sub(r"\s+", "_", raw).lower()
    if key in by_lower:
        name = by_lower[key]
        etc = re.fullmatch(r"Etc/GMT([+-])(\d+)", name)
        note = (f"{name} uses the POSIX sign convention: it is UTC{'-' if etc.group(1) == '+' else '+'}{etc.group(2)}."
                if etc else None)
        return Zone(_load_zone(name), name, note)
    city = _CITIES.get(raw.lower()) or cities.get(key)
    if city:
        return Zone(_load_zone(city), city, f"'{raw}' read as {city}.")
    if not by_lower:
        return Zone(_load_zone(raw), raw)
    close = difflib.get_close_matches(key, list(by_lower) + list(cities), n=3, cutoff=0.6)
    suggestions = sorted({by_lower.get(c) or cities[c] for c in close})
    hint = f" Did you mean {', '.join(suggestions)}?" if suggestions else ""
    raise ToolError(f"Unknown time zone '{clip(raw, 40)}'. Use an IANA name such as 'America/New_York', an "
                    f"abbreviation such as 'CET', or an offset such as 'UTC+05:30'.{hint}")


def localize(naive: DateTime, zone: Zone) -> Tuple[DateTime, Optional[str]]:
    """Attach ``zone`` to a wall-clock time; DST gaps move forward, repeated times take the first pass."""
    first = naive.replace(tzinfo=zone.tz, fold=0)
    second = naive.replace(tzinfo=zone.tz, fold=1)
    if first.utcoffset() == second.utcoffset():
        return first, None
    shown = f"{naive:%Y-%m-%d %H:%M}"
    normalized = first.astimezone(UTC).astimezone(zone.tz)
    if normalized.replace(tzinfo=None) != naive:
        return normalized, (f"{shown} does not exist in {zone.name} (clocks jump forward); read as "
                            f"{normalized:%H:%M} {normalized.tzname()}.")
    return first, (f"{shown} happens twice in {zone.name} (clocks go back); using the first "
                   f"({first.tzname()}, UTC{_fmt_offset(first.utcoffset())}), not {second.tzname()}.")


def _offset_at(tz: tzinfo, moment: DateTime) -> timedelta:
    return moment.astimezone(tz).utcoffset() or timedelta(0)


def next_transition(tz: tzinfo, after: DateTime, days: int = 400) -> Optional[Tuple[DateTime, timedelta, timedelta]]:
    """The next UTC-offset change after ``after`` within ``days``: (instant, offset before, offset after)."""
    if isinstance(tz, FixedOffset):
        return None
    t = after.astimezone(UTC)
    current = _offset_at(tz, t)
    try:
        for _ in range(days):
            nxt = t + timedelta(days=1)
            if _offset_at(tz, nxt) != current:
                lo, hi = int(t.timestamp()), int(nxt.timestamp())
                while hi - lo > 1:
                    mid = (lo + hi) // 2
                    lo, hi = (mid, hi) if _offset_at(tz, EPOCH + timedelta(seconds=mid)) == current else (lo, mid)
                at = EPOCH + timedelta(seconds=hi)
                return at, current, _offset_at(tz, at)
            t = nxt
    except OverflowError:
        return None
    return None


def _span(delta: timedelta) -> str:
    minutes = int(abs(delta.total_seconds()) // 60)
    h, m = divmod(minutes, 60)
    return (f"{h}h" if h else "") + (f"{m}m" if m or not h else "")


def _describe_transition(tz: tzinfo, at: DateTime, before: timedelta, after: timedelta) -> str:
    wall_before, wall_after = at.replace(tzinfo=None) + before, at.replace(tzinfo=None) + after
    fmt = "%H:%M" if wall_after.date() == wall_before.date() else "%Y-%m-%d %H:%M"
    return (f"{wall_before:%Y-%m-%d %H:%M} {(at - timedelta(seconds=1)).astimezone(tz).tzname()} → "
            f"{wall_after:{fmt}} {at.astimezone(tz).tzname()} "
            f"(clocks {'forward' if after > before else 'back'} {_span(after - before)})")


def _dst_status(tz: tzinfo, local: DateTime) -> Tuple[bool, bool]:
    """(zone observes DST this year, DST in effect at ``local``)."""
    if isinstance(tz, FixedOffset):
        return False, False
    jan = _offset_at(tz, DateTime(local.year, 1, 1, 12, tzinfo=UTC))
    jul = _offset_at(tz, DateTime(local.year, 7, 1, 12, tzinfo=UTC))
    return jan != jul, jan != jul and local.utcoffset() == max(jan, jul)


def _iso(moment: DateTime) -> str:
    spec = "seconds" if not moment.microsecond else "milliseconds" if moment.microsecond % 1000 == 0 else "microseconds"
    return moment.isoformat(timespec=spec)


def _iso_utc(moment: DateTime) -> str:
    return _iso(moment.astimezone(UTC)).replace("+00:00", "Z")


# --------------------------------------------------------------------------- #
# Reading dates and times
# --------------------------------------------------------------------------- #
@dataclass
class When:
    value: DateTime  # aware
    has_time: bool
    notes: List[str] = field(default_factory=list)
    explicit_offset: bool = False


_CLOCK_RE = re.compile(r"^(\d{1,2})(?::(\d{2}))?(?::(\d{2}))?\s*(am|pm)?$")
_UNIT_FACTORS = {"seconds": 1, "milliseconds": 1000, "microseconds": 10 ** 6, "nanoseconds": 10 ** 9}
_UNIT_ALIASES = {"": "auto", "auto": "auto", "s": "seconds", "sec": "seconds", "second": "seconds",
                 "seconds": "seconds", "ms": "milliseconds", "millisecond": "milliseconds",
                 "milliseconds": "milliseconds", "us": "microseconds", "microseconds": "microseconds",
                 "ns": "nanoseconds", "nanoseconds": "nanoseconds"}


def _parse_clock(text: str) -> Optional[Time]:
    t = text.strip().lower().replace("a.m.", "am").replace("p.m.", "pm")
    if t in ("noon", "midday"):
        return Time(12)
    if t == "midnight":
        return Time(0)
    match = _CLOCK_RE.match(t)
    if not match or (match.group(2) is None and not match.group(4)):
        return None  # a bare number is not a time of day
    hour, minute, second = int(match.group(1)), int(match.group(2) or 0), int(match.group(3) or 0)
    if match.group(4):
        if not 1 <= hour <= 12:
            raise ToolError(f"'{text}': with am/pm the hour must be 1-12.")
        hour = hour % 12 + (12 if match.group(4) == "pm" else 0)
    if hour > 23 or minute > 59 or second > 59:
        raise ToolError(f"'{text}' is not a valid time of day.")
    return Time(hour, minute, second)


def _weekday_index(word: str) -> Optional[int]:
    w = word.strip().lower().rstrip(".")
    for i, name in enumerate(WEEKDAYS):
        if len(w) >= 3 and name.lower().startswith(w):
            return i
    return None


def from_unix(value: Any, unit: Any = "auto") -> Tuple[DateTime, str]:
    """A Unix timestamp as an aware UTC datetime plus the unit used (auto-detected from its size)."""
    text = str(value).strip().replace("_", "")
    if isinstance(value, bool) or not re.fullmatch(r"[+-]?\d{1,20}(?:\.\d{1,9})?", text):
        raise ToolError(f"'{clip(value, 30)}' is not a Unix timestamp (a number of seconds or milliseconds).")
    unit_name = _UNIT_ALIASES.get(str(unit or "auto").strip().lower())
    if unit_name is None:
        raise ToolError("unit must be 'auto', 'seconds', 'milliseconds', 'microseconds' or 'nanoseconds'.")
    number: Any = float(text) if "." in text else int(text)
    if unit_name == "auto":
        size = abs(number)
        unit_name = ("seconds" if size < 1e11 else "milliseconds" if size < 1e14 else "microseconds" if size < 1e17
                     else "nanoseconds")
    factor = _UNIT_FACTORS[unit_name]
    micros = number * 10 ** 6 // factor if isinstance(number, int) else round(number * 10 ** 6 / factor)
    try:
        return EPOCH + timedelta(microseconds=micros), unit_name
    except OverflowError:
        raise ToolError(f"{text} {unit_name} is outside the supported range (years 1-9999).") from None


def _parse_date_text(text: str) -> Tuple[Optional[Date], List[str]]:
    t = re.sub(r"\s+", " ", text.strip().lower())
    try:
        return Date.fromisoformat(t.upper()), []
    except ValueError:
        pass
    try:
        match = re.fullmatch(r"(\d{4})[/.](\d{1,2})[/.](\d{1,2})", t)
        if match:
            return Date(int(match.group(1)), int(match.group(2)), int(match.group(3))), []
        match = re.fullmatch(r"(\d{1,2})([/.-])(\d{1,2})\2(\d{4})", t)
        if match:
            a, b, year = int(match.group(1)), int(match.group(3)), int(match.group(4))
            if match.group(2) == "." or a > 12:
                return Date(year, b, a), []
            note = [] if b > 12 or a == b else [f"'{text}' is ambiguous; read as month/day (US). Use YYYY-MM-DD."]
            return Date(year, a, b), note
    except ValueError as exc:
        raise ToolError(f"'{clip(text, 40)}' is not a valid date: {exc}.") from None
    notes: List[str] = []
    words = t.replace(",", " ").split()
    named_day = _weekday_index(words[0]) if len(words) > 1 else None
    if named_day is not None:
        words = words[1:]
    cleaned = re.sub(r"(\d)(st|nd|rd|th)\b", r"\1", " ".join(w for w in words if w != "of")).replace("sept ", "sep ")
    found: Optional[Date] = None
    attempts = [(cleaned, f) for f in ("%d %b %Y", "%d %B %Y", "%b %d %Y", "%B %d %Y", "%Y %b %d", "%Y %B %d")]
    attempts += [(f"{cleaned} {_now().year}", f + " %Y") for f in ("%d %b", "%d %B", "%b %d", "%B %d")]
    for candidate, fmt in attempts:
        try:
            found = DateTime.strptime(candidate, fmt).date()
        except ValueError:
            continue
        if candidate != cleaned:
            notes.append(f"No year in '{text}'; assumed {found.year}.")
        break
    if found and named_day is not None and found.weekday() != named_day:
        notes.append(f"{found.isoformat()} is a {WEEKDAYS[found.weekday()]}, not a {WEEKDAYS[named_day]}.")
    return found, notes


def _at(day: Date, clock: Optional[Time], zone: Zone) -> When:
    moment, note = localize(DateTime.combine(day, clock or Time()), zone)
    return When(moment, clock is not None, [note] if note else [])


def parse_when(value: Any, zone: Zone, what: str = "time") -> When:
    """Read a date/time ('now', ISO 8601, 'tomorrow 9am', 'friday 14:30', 'Dec 24 2026', Unix time) in ``zone``."""
    try:
        return _parse_when(value, zone, what)
    except (OverflowError, ValueError) as exc:
        raise ToolError(f"The {what} '{clip(value, 40)}' is out of range or invalid: {exc}.") from None


def _parse_when(value: Any, zone: Zone, what: str) -> When:
    if isinstance(value, bool):
        raise ToolError(f"The {what} must be a date or time, not {value}.")
    raw = "" if value is None else str(value).strip()
    if len(raw) > 80:
        raise ToolError(f"The {what} is too long; write it like '2026-12-24 15:00'.")
    low = re.sub(r"\s+", " ", raw.lower())
    now = _now().astimezone(zone.tz).replace(microsecond=0)
    if low in ("", "now"):
        return When(now, True)
    if re.fullmatch(r"[+-]?\d{9,19}(?:\.\d+)?", raw):
        moment, unit = from_unix(raw)
        return When(moment.astimezone(zone.tz), True, [f"Read {raw} as a Unix timestamp in {unit}."], True)
    match = re.fullmatch(r"(.+?)\s*(?:utc|gmt|z)", raw, re.I)
    if match and not re.fullmatch(r"\d{4}-?\d{2}-?\d{2}", match.group(1)):
        inner = _parse_when(match.group(1), Zone(UTC, "UTC"), what)
        if inner.value.tzinfo is UTC:
            return When(inner.value, inner.has_time, inner.notes, True)
    match = re.fullmatch(r"(?:in (\d{1,6}) ?(sec|second|min|minute|hr|hour|day|week)s?)|"
                         r"(?:(\d{1,6}) ?(sec|second|min|minute|hr|hour|day|week)s? ago)", low)
    if match:
        amount = int(match.group(1) or match.group(3)) * (1 if match.group(1) else -1)
        unit = match.group(2) or match.group(4)
        if unit in ("day", "week"):
            moment, note = localize(now.replace(tzinfo=None) + timedelta(days=amount * (7 if unit == "week" else 1)),
                                    zone)
            return When(moment, True, [note] if note else [])
        seconds = {"sec": 1, "second": 1, "min": 60, "minute": 60, "hr": 3600, "hour": 3600}[unit]
        return When((now.astimezone(UTC) + timedelta(seconds=amount * seconds)).astimezone(zone.tz), True)
    match = re.fullmatch(r"(today|tomorrow|yesterday)(?:,? (?:at )?(.+))?", low)
    if match:
        day = now.date() + timedelta(days={"today": 0, "tomorrow": 1, "yesterday": -1}[match.group(1)])
        clock = _parse_clock(match.group(2)) if match.group(2) else None
        if match.group(2) and clock is None:
            raise ToolError(f"Could not read the time '{match.group(2)}'; use e.g. '9am' or '14:30'.")
        return _at(day, clock, zone)
    match = re.fullmatch(r"(?:(next|this|coming) )?([a-z]{3,9})\.?(?:,? (?:at )?(.+))?", low)
    if match and _weekday_index(match.group(2)) is not None:
        clock = _parse_clock(match.group(3)) if match.group(3) else None
        if not match.group(3) or clock is not None:
            index = _weekday_index(match.group(2)) or 0
            ahead = (index - now.weekday()) % 7 or (7 if match.group(1) == "next" else 0)
            result = _at(now.date() + timedelta(days=ahead), clock, zone)
            result.notes.append(f"'{raw}' read as {WEEKDAYS[index]} {(now.date() + timedelta(days=ahead)).isoformat()}.")
            return result
    clock = _parse_clock(low)
    if clock is not None:
        return _at(now.date(), clock, zone)
    day, notes = _parse_date_text(raw)
    if day:
        result = _at(day, None, zone)
        result.notes[:0] = notes
        return result
    try:
        parsed = DateTime.fromisoformat(raw)
    except ValueError:
        parsed = None
    if parsed is not None:
        if parsed.tzinfo is not None:
            return When(parsed, True, [], True)
        moment, note = localize(parsed, zone)
        return When(moment, True, [note] if note else [])
    match = re.fullmatch(r"(.+?),? (?:at )?(\d{1,2}(?::\d{2}){0,2} ?(?:am|pm|a\.m\.|p\.m\.)?|noon|midnight|midday)", low)
    if match:
        clock = _parse_clock(match.group(2))
        day, notes = _parse_date_text(match.group(1)) if clock is not None else (None, [])
        if day:
            result = _at(day, clock, zone)
            result.notes[:0] = notes
            return result
    raise ToolError(f"Could not read the {what} '{clip(raw, 60)}'. Use ISO 8601 ('2026-12-24 15:00'), 'now', "
                    "'today', 'tomorrow 9am', 'friday 14:30', 'Dec 24 2026' or a Unix timestamp.")


def _coerce_int(value: Any, default: int, lo: int, hi: int, name: str) -> int:
    if value is None or (isinstance(value, str) and not value.strip()):
        return default
    try:
        number = int(float(str(value).strip()))
    except ValueError:
        raise ToolError(f"{name} must be a whole number, not '{clip(value, 30)}'.") from None
    return max(lo, min(hi, number))


def _join(items: List[str]) -> str:
    return items[0] if len(items) == 1 else ", ".join(items[:-1]) + " and " + items[-1] if items else ""


def _ordinal(n: int) -> str:
    suffix = "th" if 10 <= n % 100 <= 20 else {1: "st", 2: "nd", 3: "rd"}.get(n % 10, "th")
    return f"{n}{suffix}"


def _runs(values: List[int]) -> List[List[int]]:
    runs: List[List[int]] = []
    for v in values:
        if runs and v == runs[-1][1] + 1:
            runs[-1][1] = v
        else:
            runs.append([v, v])
    return runs


def _phrase(values: List[int], fmt: Any = str, through: str = " through ") -> str:
    parts: List[str] = []
    for a, b in _runs(values):
        parts.extend([fmt(a)] if a == b else [fmt(a), fmt(b)] if b == a + 1 else [f"{fmt(a)}{through}{fmt(b)}"])
    return ", ".join(parts[:9]) + ", …" if len(parts) > 10 else _join(parts)


# --------------------------------------------------------------------------- #
# Cron
# --------------------------------------------------------------------------- #
_CRON_INFO = {  # key: (label, lo, hi, names)
    "second": ("Second", 0, 59, None), "minute": ("Minute", 0, 59, None), "hour": ("Hour", 0, 23, None),
    "dom": ("Day-of-month", 1, 31, None), "month": ("Month", 1, 12, MONTHS), "dow": ("Day-of-week", 0, 7, CRON_DAYS),
}
_RANGE_HINTS = {"hour": " (midnight is 0)", "dom": " (days start at 1)", "month": " (1-12 or JAN-DEC)",
                "dow": " (0-7, where 0 and 7 are Sunday, or SUN-SAT)"}
_MACROS = {"@yearly": "0 0 1 1 *", "@annually": "0 0 1 1 *", "@monthly": "0 0 1 * *", "@weekly": "0 0 * * 0",
           "@daily": "0 0 * * *", "@midnight": "0 0 * * *", "@hourly": "0 * * * *"}
_FIELD_TOKEN = re.compile(r"^[0-9A-Za-z*?]+(?:-[0-9A-Za-z]+)?(?:/\d+)?(?:,[0-9A-Za-z*]+(?:-[0-9A-Za-z]+)?(?:/\d+)?)*$")
_MAX_DOM = [31, 29, 31, 30, 31, 30, 31, 31, 30, 31, 30, 31]


@dataclass
class CronField:
    key: str
    raw: str
    values: List[int]
    lo: int
    hi: int
    star: bool  # Vixie's DOM_STAR/DOW_STAR flag: the field text starts with '*'
    full: bool
    step: Optional[Tuple[int, int, int]] = None  # (step, first, last) for a single stepped item

    @property
    def label(self) -> str:
        return _CRON_INFO[self.key][0]


def _cron_name(token: str, names: Optional[List[str]], offset: int) -> Optional[int]:
    for i, name in enumerate(names or []):
        if len(token) >= 3 and name.upper().startswith(token):
            return i + offset
    return None


def _cron_value(token: str, key: str, raw: str) -> int:
    label, lo, hi, names = _CRON_INFO[key]
    t = token.strip().upper()
    if not t:
        raise ToolError(f"{label} field '{raw}': a range is missing a number.")
    value = int(t) if t.isdigit() else _cron_name(t, names, 1 if key == "month" else 0)
    if value is None:
        if t == "H":
            raise ToolError(f"{label} field '{raw}': Jenkins 'H' (hashed) values are not standard cron.")
        if key in ("dom", "dow") and re.fullmatch(r"\d*L|L-?\d*|LW|\d+W", t):
            raise ToolError(f"{label} field '{raw}': Quartz 'L'/'W' (last day / nearest weekday) is not standard "
                            "cron; list the days explicitly (e.g. 28-31) and check the date in the command.")
        if key != "dow" and _cron_name(t, CRON_DAYS, 0) is not None:
            raise ToolError(f"{label} field '{raw}': '{token}' is a day name; it belongs in the day-of-week field.")
        if key != "month" and _cron_name(t, MONTHS, 1) is not None:
            raise ToolError(f"{label} field '{raw}': '{token}' is a month name; it belongs in the month field.")
        hint = " Use SUN-SAT or 0-7." if key == "dow" else " Use JAN-DEC or 1-12." if key == "month" else ""
        raise ToolError(f"{label} field '{raw}': '{token}' is not a number.{hint}")
    if not lo <= value <= hi:
        raise ToolError(f"{label} field '{raw}': {value} is out of range {lo}-{hi}{_RANGE_HINTS.get(key, '')}.")
    return value


def _parse_cron_field(raw: str, key: str) -> CronField:
    label, lo, hi, _ = _CRON_INFO[key]
    text = raw.strip()
    if "#" in text:
        raise ToolError(f"{label} field '{raw}': '#' (nth weekday, Quartz) is not standard cron. Note that "
                        "'0 9 1-7 * 1' runs on days 1-7 OR on any Monday; for 'first Monday' use '0 9 1-7 * *' "
                        "and check the weekday in the command, e.g. [ \"$(date +\\%u)\" = 1 ].")
    bad = re.search(r"[^0-9A-Za-z*?,/\-]", text)
    if bad:
        raise ToolError(f"{label} field '{raw}': unexpected character '{bad.group(0)}'.")
    if "?" in text:
        if text != "?" or key not in ("dom", "dow"):
            raise ToolError(f"{label} field '{raw}': '?' may only stand alone in day-of-month or day-of-week.")
        text = "*"
    top = 6 if key == "dow" else hi
    values: Set[int] = set()
    items = text.split(",")
    step_info = None
    for item in items:
        if not item:
            raise ToolError(f"{label} field '{raw}': empty list item (check for a doubled or trailing comma).")
        base, slash, step_text = item.partition("/")
        step = 1
        if slash:
            if not step_text.isdigit() or int(step_text) == 0:
                raise ToolError(f"{label} field '{raw}': the step after '/' must be a whole number of 1 or more.")
            step = int(step_text)
        if base == "*":
            first, last = lo, top
        elif not base:
            raise ToolError(f"{label} field '{raw}': '/' needs something before it, e.g. '*/15'.")
        elif "-" in base:
            a_text, _, b_text = base.partition("-")
            first, last = _cron_value(a_text, key, raw), _cron_value(b_text, key, raw)
            if first > last:
                fix = f"{first}-7" if key == "dow" and last == 0 else f"{first}-{top},{lo}-{last}"
                raise ToolError(f"{label} field '{raw}': the range {base} runs backwards and cron does not wrap "
                                f"around; write {fix}.")
        else:
            first = _cron_value(base, key, raw)
            last = top if slash else first
        values.update(range(first, last + 1, step))
        if slash and len(items) == 1:
            step_info = (step, first, last)
    if key == "dow" and 7 in values:
        values.discard(7)
        values.add(0)
    return CronField(key, raw.strip(), sorted(values), lo, top, text.startswith("*"),
                     values == set(range(lo, top + 1)), step_info)


@dataclass
class CronSpec:
    normalized: str
    seconds: bool
    fields: Dict[str, CronField]
    macro: Optional[str] = None
    command: Optional[str] = None

    @property
    def wildcard(self) -> bool:  # cronie: a job whose minute or hour field starts with '*'
        f = self.fields
        return f["minute"].star or f["hour"].star or (self.seconds and f["second"].star)

    def day_matches(self, day: Date) -> bool:
        f = self.fields
        if day.month not in f["month"].values:
            return False
        dom_ok = day.day in f["dom"].values
        dow_ok = (day.weekday() + 1) % 7 in f["dow"].values
        return dom_ok and dow_ok if f["dom"].star or f["dow"].star else dom_ok or dow_ok


def _build_cron(parts: List[str], seconds: bool) -> Dict[str, CronField]:
    keys = ["second", "minute", "hour", "dom", "month", "dow"][0 if seconds else 1:]
    fields = {key: _parse_cron_field(parts[i], key) for i, key in enumerate(keys)}
    if not seconds:
        fields["second"] = CronField("second", "0", [0], 0, 59, False, False)
    dom, dow, month = fields["dom"], fields["dow"], fields["month"]
    if (dom.star or dow.star) and dow.full and not any(d <= _MAX_DOM[m - 1] for m in month.values for d in dom.values):
        raise ToolError(f"This schedule never runs: day-of-month '{dom.raw}' does not occur in "
                        f"{_phrase(month.values, lambda v: MONTHS[v - 1])}.")
    return fields


def parse_cron(expression: Any) -> CronSpec:
    text = ("" if expression is None else str(expression)).strip()
    if not text:
        raise ToolError("Give a cron expression, e.g. expression='*/15 * * * *' "
                        "(minute hour day-of-month month day-of-week).")
    if len(text) > 300:
        raise ToolError("The cron expression is too long (at most 300 characters).")
    parts = text.split()
    if parts[0].startswith("@"):
        name = parts[0].lower()
        if name == "@reboot":
            raise ToolError("'@reboot' runs once when the cron daemon starts, not on a schedule, so it has no next runs.")
        if name not in _MACROS:
            raise ToolError(f"Unknown macro '{clip(parts[0], 20)}'. Supported: @yearly (@annually), @monthly, @weekly, "
                            "@daily (@midnight) and @hourly." + (" '@every' is a robfig/cron extension."
                                                                 if name == "@every" else ""))
        return CronSpec(_MACROS[name], False, _build_cron(_MACROS[name].split(), False), name,
                        " ".join(parts[1:]) or None)
    if len(parts) < 5:
        raise ToolError(f"Expected 5 fields (minute hour day-of-month month day-of-week), or 6 with seconds first; "
                        f"got {len(parts)}: '{clip(text, 80)}'.")
    if len(parts) == 5:
        return CronSpec(text, False, _build_cron(parts, False))
    if len(parts) == 6:
        try:
            return CronSpec(" ".join(parts), True, _build_cron(parts, True))
        except ToolError:
            last = parts[5]
            looks_like_command = not _FIELD_TOKEN.match(last) or (
                last.isalpha() and len(last) > 3 and _cron_name(last.upper(), CRON_DAYS, 0) is None
                and _cron_name(last.upper(), MONTHS, 1) is None)
            if not looks_like_command:
                raise
    elif len(parts) == 7 and all(_FIELD_TOKEN.match(p) for p in parts) and re.fullmatch(r"\*|\d{4}\S*", parts[6]):
        raise ToolError("7 fields look like a Quartz expression with seconds and a year; this tool reads 5 fields, "
                        "or 6 with seconds first. Drop the year field.")
    return CronSpec(" ".join(parts[:5]), False, _build_cron(parts[:5], False), command=" ".join(parts[5:]))


def _unit_phrase(f: CronField, unit: str) -> str:
    if f.full:
        return f"every {unit}"
    if f.step:
        n, a, b = f.step
        text = f"every {n} {unit}s" if n > 1 else f"every {unit}"
        if a != f.lo or b != f.hi:
            text += f" from {unit} {a} through {b}"
        if (a != f.lo or (f.hi - f.lo + 1) % n) and len(f.values) <= 8:
            text += f" ({unit}s {_join([str(v) for v in f.values])})"
        return text
    if len(f.values) == 1:
        return f"at {unit} {f.values[0]}"
    runs = _runs(f.values)
    if len(runs) == 1:
        return f"every {unit} from {unit} {runs[0][0]} through {runs[0][1]}"
    return f"at {unit}s {_phrase(f.values, str, '-')}"


def _hour_phrase(h: CronField, every: bool) -> str:
    if h.full:
        return "" if every else "past every hour"
    if h.step:
        n, a, b = h.step
        text = ("during " if every else "past ") + ("every hour" if n == 1 else f"every {_ordinal(n)} hour")
        return text + (f" from {a:02d}:00 through {b:02d}:00" if a != 0 or b != 23 else "")
    runs = _runs(h.values)
    if every:
        if len(runs) > 4:
            return "during hours " + _phrase(h.values, lambda v: f"{v:02d}")
        return _join([f"between {a:02d}:00 and {b:02d}:59" for a, b in runs])
    if len(runs) == 1 and len(h.values) > 1:
        return f"past every hour from {runs[0][0]:02d}:00 through {runs[0][1]:02d}:00"
    return "past " + _phrase(h.values, lambda v: f"{v:02d}:00")


def describe_cron(spec: CronSpec) -> Tuple[str, Optional[str]]:
    """A plain-English description and, when it matters, a note on how the two day fields combine."""
    f = spec.fields
    s, m, h, dom, dow, month = (f[k] for k in ("second", "minute", "hour", "dom", "dow", "month"))
    use_seconds = spec.seconds and s.values != [0]

    def explicit(x: CronField) -> bool:
        return not x.full and x.step is None

    combos = len(h.values) * len(m.values) * (len(s.values) if use_seconds else 1)
    if explicit(m) and explicit(h) and (not use_seconds or explicit(s)) and combos <= 6:
        times = [f"{hh:02d}:{mm:02d}" + (f":{ss:02d}" if use_seconds else "")
                 for hh in h.values for mm in m.values for ss in (s.values if use_seconds else [0])]
        time_text = "at " + _join(times)
    elif use_seconds:
        parts = [_unit_phrase(s, "second")]
        if not m.full:
            parts.append(f"during minute{'s' if len(m.values) > 1 else ''} {_phrase(m.values)}")
        elif not (s.full or s.step):
            parts[0] += " of every minute"
        parts.append(_hour_phrase(h, True))
        time_text = ", ".join(p for p in parts if p)
    else:
        every = m.full or m.step is not None or (len(m.values) > 1 and len(_runs(m.values)) == 1)
        hour = _hour_phrase(h, every)
        time_text = _unit_phrase(m, "minute") + ((", " if every else " ") + hour if hour else "")
    dom_text = (f"every {_ordinal(dom.step[0])} day of the month" if dom.step and len(dom.values) > 4 else
                f"day {dom.values[0]} of the month" if len(dom.values) == 1 else
                f"days {_phrase(dom.values)} of the month")
    dow_text = "on " + _phrase(dow.values, lambda v: CRON_DAYS[v])
    note = None
    month_text = "" if month.full else "in " + _phrase(month.values, lambda v: MONTHS[v - 1])
    if dom.star or dow.star:  # Vixie: AND (a '*' field matches everything)
        if dow.full and dom.full:
            day_text = ""
        elif dow.full:
            if explicit(dom) and len(dom.values) <= 3 and len(month.values) == 1:
                day_text, month_text = f"on {MONTHS[month.values[0] - 1]} {_join([str(d) for d in dom.values])}", ""
            else:
                day_text = "on " + dom_text
        elif dom.full:
            day_text = dow_text
        else:
            day_text = f"on {dom_text} if it is also a {_phrase(dow.values, lambda v: CRON_DAYS[v], '-')}"
            note = (f"'{dom.raw if dom.star else dow.raw}' starts with '*', so Vixie cron/cronie require BOTH day "
                    "fields to match; some other cron implementations treat this as OR.")
    elif dom.full or dow.full:
        day_text = "every day"
        note = (f"Both day fields are restricted, so cron runs when either matches (OR), and "
                f"'{dom.raw if dom.full else dow.raw}' already covers every day.")
    else:
        day_text = f"on {dom_text} or {dow_text}"
        note = ("Both day-of-month and day-of-week are restricted, so (crontab(5), Vixie cron/cronie) the job runs "
                "when EITHER matches, not only when both do.")
    rest = " ".join(p for p in (day_text, month_text) if p)
    text = time_text + ((", " if "," in time_text else " ") + rest if rest else "")
    return text[0].upper() + text[1:] + ".", note


def _cron_wall_times(spec: CronSpec, day: Date, threshold: Optional[DateTime]) -> Iterator[DateTime]:
    f = spec.fields
    for hour in f["hour"].values:
        if threshold is not None and DateTime(day.year, day.month, day.day, hour) + timedelta(hours=1) <= threshold:
            continue
        for minute in f["minute"].values:
            for second in f["second"].values:
                yield DateTime(day.year, day.month, day.day, hour, minute, second)


def _gap_end(tz: tzinfo, early: DateTime, late: DateTime) -> DateTime:
    lo, hi = int(early.timestamp()), int(late.timestamp())
    before = _offset_at(tz, EPOCH + timedelta(seconds=lo))
    while hi - lo > 1:
        mid = (lo + hi) // 2
        lo, hi = (mid, hi) if _offset_at(tz, EPOCH + timedelta(seconds=mid)) == before else (lo, mid)
    return EPOCH + timedelta(seconds=hi)


def cron_next_runs(spec: CronSpec, zone: Zone, start: DateTime, count: int,
                   horizon_years: int = 50) -> Tuple[List[Dict[str, Any]], List[str]]:
    """The next ``count`` runs strictly after ``start``, with Vixie cron/cronie DST behaviour."""
    runs: List[Dict[str, Any]] = []
    notes: List[str] = []
    if count <= 0:
        return runs, notes
    tz, start_utc = zone.tz, start.astimezone(UTC)
    start_local = start_utc.astimezone(tz).replace(tzinfo=None)
    threshold = start_local - timedelta(hours=3)
    pending: List[Tuple[DateTime, int, str]] = []
    skipped: Dict[str, int] = {}
    state: Dict[str, Any] = {"last": None, "seq": 0}

    def emit(instant: DateTime, note: Optional[str]) -> None:
        if instant <= start_utc or (state["last"] is not None and instant <= state["last"]):
            return
        state["last"] = instant
        local = instant.astimezone(tz)
        entry: Dict[str, Any] = {"local": _iso(local), "weekday": WEEKDAYS[local.weekday()]}
        if zone.name != "UTC":
            entry["utc"] = _iso_utc(instant)
        if note:
            entry["note"] = note
        runs.append(entry)

    def primary(instant: DateTime, note: Optional[str]) -> None:
        while pending and pending[0][0] <= instant and len(runs) < count:
            item = heapq.heappop(pending)
            emit(item[0], item[2])
        if len(runs) < count:
            emit(instant, note)

    day = start_local.date() - timedelta(days=1)
    year, month, first_day = day.year, day.month, day.day
    last_year = min(9998, start_local.year + horizon_years)
    while year <= last_year and len(runs) < count:
        if month in spec.fields["month"].values:
            for dom in range(first_day, _days_in_month(year, month) + 1):
                current = Date(year, month, dom)
                if not spec.day_matches(current):
                    continue
                for wall in _cron_wall_times(spec, current, threshold):
                    a, b = wall.replace(tzinfo=tz), wall.replace(tzinfo=tz, fold=1)
                    if a.utcoffset() == b.utcoffset():
                        primary(a.astimezone(UTC), None)
                    elif a.astimezone(UTC).astimezone(tz).replace(tzinfo=None) == wall:  # repeated hour
                        if spec.wildcard:
                            primary(a.astimezone(UTC), None)
                            state["seq"] += 1
                            heapq.heappush(pending, (b.astimezone(UTC), state["seq"],
                                                     f"Second {wall:%H:%M} (clocks went back); wildcard schedules "
                                                     "run in both passes."))
                        else:
                            primary(a.astimezone(UTC), f"{wall:%H:%M} happens twice (clocks go back); cron runs "
                                                       "fixed-time jobs only once.")
                    elif spec.wildcard:  # in the gap
                        skipped[current.isoformat()] = skipped.get(current.isoformat(), 0) + 1
                    else:
                        primary(_gap_end(tz, b.astimezone(UTC), a.astimezone(UTC)),
                                f"{wall:%H:%M} does not exist on {current} (clocks jump forward); Vixie cron/cronie "
                                "run fixed-time jobs right after the jump, some schedulers skip them.")
                    if len(runs) >= count:
                        break
                if len(runs) >= count:
                    break
        first_day = 1
        month, year = (1, year + 1) if month == 12 else (month + 1, year)
    while pending and len(runs) < count:
        item = heapq.heappop(pending)
        emit(item[0], item[2])
    for day_text, n in skipped.items():
        notes.append(f"{n} scheduled time(s) on {day_text} fall in the DST gap in {zone.name} and do not run "
                     "(wildcard schedule, clocks jump forward).")
    return runs, notes


def _is_leap(year: int) -> bool:
    return year % 4 == 0 and (year % 100 != 0 or year % 400 == 0)


def _days_in_month(year: int, month: int) -> int:
    return 29 if month == 2 and _is_leap(year) else _MAX_DOM[month - 1] - (month == 2)


def _cron_dst_warnings(spec: CronSpec, zone: Zone, start: DateTime) -> List[str]:
    """Scheduled times that hit the next two DST changes (within about a year)."""
    warnings: List[str] = []
    moment = start
    for _ in range(2):
        found = next_transition(zone.tz, moment, days=370)
        if not found:
            break
        at, before, after = found
        moment = at + timedelta(seconds=1)
        lo = at.replace(tzinfo=None) + min(before, after)
        hi = at.replace(tzinfo=None) + max(before, after)
        hits: List[DateTime] = []
        day = lo.date()
        while day <= hi.date() and len(hits) <= 3:
            if spec.day_matches(day):
                for wall in _cron_wall_times(spec, day, lo):
                    if wall >= hi or len(hits) > 3:
                        break
                    if wall >= lo:
                        hits.append(wall)
            day += timedelta(days=1)
        if not hits:
            continue
        sample = ", ".join(f"{w:%H:%M}" for w in hits[:3]) + (" …" if len(hits) > 3 else "")
        if after > before:
            what = "are skipped (wildcard schedule)" if spec.wildcard else \
                "run once right after the jump in Vixie cron/cronie (other schedulers may skip them)"
            warnings.append(f"On {lo:%Y-%m-%d} clocks in {zone.name} jump from {lo:%H:%M} to {hi:%H:%M}: "
                            f"scheduled {sample} do not exist and {what}.")
        else:
            what = "run twice (wildcard schedule)" if spec.wildcard else "run only once in Vixie cron/cronie"
            warnings.append(f"On {lo:%Y-%m-%d} clocks in {zone.name} go back from {hi:%H:%M} to {lo:%H:%M}: "
                            f"scheduled {sample} happen twice and {what}.")
    return warnings


def _field_summary(f: CronField) -> Dict[str, str]:
    fmt = (lambda v: MONTHS[v - 1][:3]) if f.key == "month" else (lambda v: CRON_DAYS[v][:3]) if f.key == "dow" else str
    return {"expression": f.raw, "values": f"all ({f.lo}-{f.hi})" if f.full else _phrase(f.values, fmt, "-")}


class Cron_Expression_Tool(BaseTool):
    tool_category = "Software engineering"
    load_with_all = False

    def __init__(self) -> None:
        super().__init__(
            tool_name="Cron_Expression_Tool",
            tool_description=(
                "Explains, validates and previews cron schedules: 5-field crontab expressions (minute hour "
                "day-of-month month day-of-week), 6 fields with seconds first, and @daily-style macros. Returns a "
                "plain-English description, the values of each field, precise errors for invalid expressions, and "
                "the next run times after a start time in an IANA time zone, with Vixie cron/cronie rules (day-of-"
                "month OR day-of-week when both are restricted; DST gaps and repeated hours). Use it for crontab, "
                "GitHub Actions `schedule` and Kubernetes CronJob; for plain time conversion use "
                "Timezone_Converter_Tool."),
            tool_version="1.0.0",
            input_types={
                "expression": "str - The cron expression, e.g. '*/15 9-17 * * 1-5', '0 0 * * SUN', '@daily' or "
                              "'30 0 9 * * MON-FRI' (6 fields: seconds first). A crontab line with a command is "
                              "accepted; the command is ignored.",
                "count": "int - How many upcoming runs to list (default 5, at most 50; 0 only explains/validates).",
                "start": "str - List runs strictly after this time: 'now' (default) or ISO 8601 such as "
                         "'2027-03-13T00:00' (without an offset it is read in `timezone`).",
                "timezone": "str - IANA zone the scheduler uses, e.g. 'America/New_York' (default 'UTC', as GitHub "
                            "Actions and Kubernetes CronJob without spec.timeZone use).",
            },
            output_type="dict - {'expression', 'normalized', 'description', 'timezone', 'start', 'next_runs': "
                        "[{'local', 'utc', 'weekday', 'note'?}], 'fields': {...}, 'notes': [...]}; {'error': ...} "
                        "for an invalid expression or time zone.",
            demo_commands=[
                {"command": 'execution = tool.execute(expression="*/15 9-17 * * 1-5")',
                 "description": "Explain a business-hours schedule and list its next 5 runs (UTC)."},
                {"command": 'execution = tool.execute(expression="30 2 * * *", timezone="America/New_York", '
                            'start="2027-03-13T00:00", count=3)',
                 "description": "See what a 02:30 job does across the March DST change."},
                {"command": 'execution = tool.execute(expression="0 9 1,15 * FRI", count=10)',
                 "description": "Day-of-month and day-of-week both set: runs when either matches."},
            ],
            user_metadata={
                "limitation": "Follows Vixie cron/cronie; other schedulers differ in DST handling and day-field "
                              "logic. Quartz extensions (L, W, #, year field) and Jenkins 'H' are not supported, "
                              "and Quartz numbers day-of-week 1-7 from Sunday, unlike the 0-7 used here. Run times "
                              "are computed, not observed (GitHub Actions often starts scheduled runs late).",
                "best_practice": "Pass the scheduler's zone: 'UTC' for GitHub Actions and Kubernetes CronJob "
                                 "(unless spec.timeZone is set), the server's zone for system cron. To check DST "
                                 "behaviour set `start` just before a transition. Pass the expression exactly as "
                                 "written in the config.",
            },
        )

    def execute(self, expression: str = "", count: Any = 5, start: str = "now", timezone: str = "UTC") -> Dict[str, Any]:
        try:
            spec = parse_cron(expression)
            zone = resolve_timezone(timezone)
            n = _coerce_int(count, 5, 0, 50, "count")
            begin = parse_when(start, zone, "start")
            if not 1900 <= begin.value.year <= 9000:
                raise ToolError("start must be between the years 1900 and 9000.")
            description, day_note = describe_cron(spec)
            runs, run_notes = cron_next_runs(spec, zone, begin.value, n)
            dst = _cron_dst_warnings(spec, zone, begin.value)
        except ToolError as exc:
            return error_result(str(exc))
        f = spec.fields
        notes = [x for x in [zone.note, day_note] if x] + begin.notes + run_notes
        if spec.macro:
            notes.append(f"{spec.macro} is shorthand for '{spec.normalized}'. GitHub Actions does not accept "
                         "@-macros; Kubernetes CronJob does.")
        if spec.command:
            notes.append(f"Read '{clip(spec.command, 60)}' as the command; only the schedule fields are used.")
        if spec.seconds:
            notes.append("6 fields: the first is seconds (Spring/Quartz/node-cron style). crontab, GitHub Actions and "
                         "Kubernetes accept only 5. Day-of-week here is 0-7 (0 and 7 = Sunday), not Quartz's 1-7.")
        for key, unit, period in (("second", "second", 60), ("minute", "minute", 60), ("hour", "hour", 24)):
            fld = f[key]
            if fld.step and fld.star and period % fld.step[0] and len(fld.values) > 1:
                notes.append(f"'{fld.raw}' restarts at 0 every {'day' if key == 'hour' else 'hour' if key == 'minute' else 'minute'}: "
                             f"after {fld.values[-1]} the next run is {period - fld.values[-1]} {unit}s later, not "
                             f"{fld.step[0]}.")
        if zone.name == "UTC":
            notes.append("Times are in UTC, which GitHub Actions schedules and Kubernetes CronJobs (without "
                         "spec.timeZone) use.")
        else:
            notes.append(f"Times are in {zone.name}. GitHub Actions and Kubernetes CronJob (unless spec.timeZone is "
                         "set) evaluate cron in UTC; system cron uses the server's zone (cronie also honours CRON_TZ).")
        if n and not runs:
            notes.append("No run time found in the next 50 years.")
        if spec.seconds or (len(runs) > 1 and min(
                (DateTime.fromisoformat(b["local"]) - DateTime.fromisoformat(a["local"])).total_seconds()
                for a, b in zip(runs, runs[1:])) < 300):  # noqa: B905
            notes.append("GitHub Actions runs schedules at most every 5 minutes (and may delay them).")
        result: Dict[str, Any] = {
            "expression": str(expression).strip(), "normalized": spec.normalized, "description": description,
            "timezone": zone.name, "start": _iso(begin.value.astimezone(zone.tz)), "next_runs": runs,
            "fields": {k: _field_summary(f[k]) for k in (["second"] if spec.seconds else []) +
                       ["minute", "hour", "dom", "month", "dow"]},
            "notes": notes,
        }
        if dst:
            result["dst_warnings"] = dst
        return result


# --------------------------------------------------------------------------- #
# Time-zone conversion and meeting overlaps
# --------------------------------------------------------------------------- #
def _as_list(value: Any) -> List[str]:
    if value is None:
        return []
    items = re.split(r"[,;\n]", value) if isinstance(value, str) else (
        list(value) if isinstance(value, (list, tuple, set, dict)) else [value])
    out: List[str] = []
    for item in items:
        text = str(item).strip()
        if text and text not in out:
            out.append(text)
    return out


def _zone_facts(zone: Zone, moment: DateTime) -> Dict[str, Any]:
    local = moment.astimezone(zone.tz)
    observes, dst = _dst_status(zone.tz, local)
    facts: Dict[str, Any] = {
        "timezone": zone.name, "local": _iso(local), "display": f"{local:%a %d %b %Y, %H:%M} {local.tzname()}",
        "utc_offset": "UTC" + _fmt_offset(local.utcoffset()), "dst_in_effect": dst, "observes_dst": observes,
    }
    if observes:
        change = next_transition(zone.tz, moment)
        if change:
            facts["next_dst_change"] = _describe_transition(zone.tz, *change)
    return facts


def _ahead(delta: timedelta) -> str:
    if not delta:
        return "same time"
    return f"{_span(delta)} {'ahead' if delta > timedelta(0) else 'behind'}"


def _convert(time_value: Any, source: Zone, targets: List[Zone]) -> Dict[str, Any]:
    notes = [source.note] if source.note else []
    if not targets:
        targets = [Zone(UTC, "UTC")]
        notes.append("No to_timezones given; converted to UTC.")
    when = parse_when(time_value, source)
    notes += when.notes
    if when.explicit_offset and not re.fullmatch(r"[+-]?\d{9,19}(?:\.\d+)?", str(time_value).strip()):
        notes.append("The time carries its own UTC offset; from_timezone only sets how the source is shown.")
    if not when.has_time:
        notes.append("No time of day given; using 00:00.")
    moment = when.value.astimezone(UTC)
    src_local = moment.astimezone(source.tz)
    conversions = []
    for target in targets:
        facts = _zone_facts(target, moment)
        local = moment.astimezone(target.tz)
        facts["difference_from_source"] = _ahead((local.utcoffset() or timedelta(0)) - (src_local.utcoffset() or timedelta(0)))
        shift = (local.date() - src_local.date()).days
        if shift:
            facts["date_change"] = f"{'next' if shift > 0 else 'previous'} day ({local:%a %d %b})"
        if target.note and target.note not in notes:
            notes.append(target.note)
        conversions.append(facts)
    return {"source": _zone_facts(source, moment), "utc": _iso_utc(moment),
            "unix": int((moment - EPOCH).total_seconds()), "conversions": conversions, "notes": notes}


def _hours_point(text: str) -> Tuple[int, bool]:
    t = text.strip()
    if re.fullmatch(r"\d{1,2}", t) and int(t) <= 24:
        return int(t) * 60, True
    if t == "24:00":
        return 1440, False
    clock = _parse_clock(t)
    if clock is None:
        raise ToolError(f"Could not read '{clip(text, 20)}' in working hours; use e.g. '09:00-17:00' or '9am-5pm'.")
    return clock.hour * 60 + clock.minute, False


def _parse_hours_range(text: Any) -> Tuple[Tuple[int, int], Optional[str]]:
    t = re.sub(r"\s+to\s+", "-", str(text).strip().lower().replace("–", "-").replace("—", "-"))
    parts = re.split(r"\s*-\s*", t)
    if len(parts) != 2:
        raise ToolError(f"Working hours '{clip(text, 30)}' should look like '09:00-17:00' or '9am-5pm'.")
    (start, s_bare), (end, e_bare) = _hours_point(parts[0]), _hours_point(parts[1])
    note = None
    if s_bare and e_bare and end < start < 720 and end <= 720:  # '9-5'
        end += 720
        note = f"Read working hours '{text}' as {start // 60:02d}:{start % 60:02d}-{end // 60:02d}:{end % 60:02d}."
    if start == end:
        raise ToolError("Working hours cannot start and end at the same time.")
    return (start, end), note


def _parse_working_hours(value: Any) -> Optional[Tuple[Tuple[int, int], Dict[str, Tuple[int, int]], List[Zone], List[str]]]:
    default = (9 * 60, 17 * 60)
    if isinstance(value, str) and value.strip().startswith("{"):
        try:
            value = json.loads(value)
        except ValueError:
            raise ToolError("working_hours looks like JSON but could not be parsed.") from None
    if value is None or value is False:
        return None
    if isinstance(value, str):
        low = value.strip().lower()
        if low in ("", "no", "false", "off", "0", "none"):
            return None
        if low in ("yes", "true", "on", "1", "default"):
            return default, {}, [], []
        rng, note = _parse_hours_range(value)
        return rng, {}, [], [note] if note else []
    if isinstance(value, dict):
        if len(value) > 21:
            raise ToolError("At most 20 zones in working_hours.")
        per: Dict[str, Tuple[int, int]] = {}
        zones: List[Zone] = []
        notes: List[str] = []
        for key, val in value.items():
            rng, note = _parse_hours_range(val)
            notes += [note] if note else []
            if str(key).strip().lower() in ("default", "*", "all"):
                default = rng
            else:
                zone = resolve_timezone(key)
                per[zone.name] = rng
                zones.append(zone)
        return default, per, zones, notes
    if value is True or (isinstance(value, (int, float)) and value):
        return default, {}, [], []
    raise ToolError("working_hours must be true, a range like '09:00-17:00', or a dict of zone -> range.")


def _meeting_windows(time_value: Any, ref: Zone, targets: List[Zone], hours: Tuple[Any, ...],
                     meeting: int) -> Dict[str, Any]:
    default, per, extra, notes = hours
    zones: List[Zone] = []
    for z in [ref] + targets + extra:
        if z.name not in [y.name for y in zones]:
            zones.append(z)
    if len(zones) < 2:
        raise ToolError("Working-hours mode needs at least two zones: from_timezone plus to_timezones.")
    if len(zones) > 20:
        raise ToolError("At most 20 zones per call.")
    notes = [z.note for z in zones if z.note] + notes
    when = parse_when(time_value or "today", ref, "time")
    ref_day = when.value.astimezone(ref.tz).date()
    intervals: Dict[str, List[Tuple[DateTime, DateTime, Date]]] = {}
    for z in zones:
        start_min, end_min = per.get(z.name, default)
        end_min += 1440 if end_min <= start_min else 0
        rows = []
        for offset in range(-2, 3):
            day = ref_day + timedelta(days=offset)
            base = DateTime.combine(day, Time())
            rows.append((localize(base + timedelta(minutes=start_min), z)[0].astimezone(UTC),
                         localize(base + timedelta(minutes=end_min), z)[0].astimezone(UTC), day))
        intervals[z.name] = rows
    windows = [(a, b) for a, b, d in intervals[ref.name] if d == ref_day]
    for z in zones[1:]:
        windows = sorted({(max(a, c), min(b, d)) for a, b in windows for c, d, _ in intervals[z.name]
                          if min(b, d) > max(a, c)})

    def local_span(a: DateTime, b: DateTime, z: Zone) -> str:
        la, lb = a.astimezone(z.tz), b.astimezone(z.tz)
        return f"{la:%a %d %b %H:%M}–{lb:{'%H:%M' if la.date() == lb.date() else '%a %d %b %H:%M'}} {la.tzname()}"

    def hours_text(z: Zone) -> str:
        s, e = per.get(z.name, default)
        return f"{s // 60:02d}:{s % 60:02d}-{e // 60:02d}:{e % 60:02d}"

    result: Dict[str, Any] = {
        "mode": "working_hours", "date": ref_day.isoformat(), "reference_timezone": ref.name,
        "meeting_minutes": meeting,
        "zones": [{"timezone": z.name, "working_hours": hours_text(z)} for z in zones],
    }
    good = [(a, b) for a, b in windows if b - a >= timedelta(minutes=meeting)]
    result["windows"] = [{
        "start_utc": _iso_utc(a), "end_utc": _iso_utc(b), "minutes": int((b - a).total_seconds() // 60),
        "local": {z.name: local_span(a, b, z) for z in zones},
        "weekend_in": [z.name for z in zones if a.astimezone(z.tz).weekday() >= 5],
    } for a, b in good[:5]]
    if not good:
        day_start = localize(DateTime.combine(ref_day, Time()), ref)[0].astimezone(UTC)
        day_end = localize(DateTime.combine(ref_day + timedelta(days=1), Time()), ref)[0].astimezone(UTC)
        slot = timedelta(minutes=meeting)
        candidates = []
        t = day_start
        while t < day_end:
            penalty = {z.name: int(min(max(0.0, (c - t).total_seconds()) + max(0.0, (t + slot - d).total_seconds())
                                       for c, d, _ in intervals[z.name]) // 60) for z in zones}
            candidates.append((max(penalty.values()), sum(penalty.values()), t, penalty))
            t += timedelta(minutes=30)
        chosen: List[Tuple[Any, ...]] = []
        for cand in sorted(candidates, key=lambda c: (c[0], c[1], c[2])):
            if all(abs((cand[2] - other[2]).total_seconds()) >= 3600 for other in chosen):
                chosen.append(cand)
            if len(chosen) == 3:
                break
        result["best_slots"] = [{
            "start_utc": _iso_utc(c[2]), "local": {z.name: local_span(c[2], c[2] + slot, z) for z in zones},
            "minutes_outside_hours": c[3]} for c in chosen]
        notes.append(f"No {meeting}-minute window on {ref_day} is inside working hours in every zone; best_slots "
                     "lists the least-bad times (minutes outside each zone's hours).")
    notes.append("Weekends and public holidays are not excluded (see weekend_in, and Public_Holidays_Tool).")
    result["notes"] = notes
    return result


class Timezone_Converter_Tool(BaseTool):
    tool_category = "General"
    load_with_all = False

    def __init__(self) -> None:
        super().__init__(
            tool_name="Timezone_Converter_Tool",
            tool_description=(
                "Converts a time between time zones (IANA names like 'Europe/Berlin', abbreviations like PST/IST/CET "
                "with an ambiguity note, city names, or offsets like 'UTC+05:30'), showing each zone's local time, "
                "UTC offset, whether daylight saving is in effect, the next DST change and any date change. With "
                "working_hours it instead finds meeting windows on a date when every zone is within working hours "
                "(or the least-bad slots). Offline. For cron schedules use Cron_Expression_Tool; for date "
                "arithmetic Date_Calculator_Tool."),
            tool_version="1.0.0",
            input_types={
                "time": "str - The time, read in from_timezone: 'now' (default), '2026-12-24 15:00', ISO 8601 (an "
                        "offset like '+01:00' or 'Z' overrides from_timezone), 'tomorrow 9am', 'friday 14:30', "
                        "'3pm' or a Unix timestamp. In working-hours mode only its date is used.",
                "from_timezone": "str - Zone of the time (default 'UTC'); the reference zone in working-hours mode.",
                "to_timezones": "list[str] - Target zones, e.g. ['Asia/Tokyo', 'IST', 'London'], or a comma-separated "
                                "string (at most 20; default UTC).",
                "working_hours": "bool | str | dict - Meeting-overlap mode: true for 09:00-17:00 everywhere, a range "
                                 "like '08:30-18:00', or {'Asia/Kolkata': '10:00-19:00', 'default': '09:00-17:00'}.",
                "meeting_minutes": "int - Working-hours mode: shortest useful window in minutes (default 30).",
            },
            output_type="dict - convert: {'source', 'utc', 'unix', 'conversions': [{'timezone', 'local', 'display', "
                        "'utc_offset', 'dst_in_effect', 'next_dst_change', 'difference_from_source', 'date_change'?}], "
                        "'notes'}; working hours: {'date', 'zones', 'windows': [{'start_utc', 'end_utc', 'minutes', "
                        "'local', 'weekend_in'}], 'best_slots'?, 'notes'}; {'error': ...} on failure.",
            demo_commands=[
                {"command": 'execution = tool.execute(time="2026-12-24 15:00", from_timezone="America/New_York", '
                            'to_timezones=["Europe/Berlin", "Asia/Tokyo", "IST"])',
                 "description": "Convert a New York time to Berlin, Tokyo and India."},
                {"command": 'execution = tool.execute(time="2027-01-12", from_timezone="Europe/London", '
                            'to_timezones="America/Los_Angeles, Asia/Kolkata", working_hours=True, meeting_minutes=60)',
                 "description": "Find a one-hour slot inside 09:00-17:00 in London, Los Angeles and India."},
            ],
            user_metadata={
                "limitation": "Abbreviations are ambiguous (IST, CST, BST); each is mapped to one zone with a note. "
                              "Natural-language times are limited to the listed forms. Accuracy follows the "
                              "server's IANA database; future DST rules can change by law.",
                "best_practice": "Use IANA names (Region/City). Give the date for future times so DST is right. "
                                 "For meetings pass every participant's zone and their real hours as a dict; check "
                                 "holidays with Public_Holidays_Tool.",
            },
        )

    def execute(self, time: str = "now", from_timezone: str = "UTC", to_timezones: Any = None,
                working_hours: Any = None, meeting_minutes: Any = 30) -> Dict[str, Any]:
        try:
            source = resolve_timezone(from_timezone)
            names = _as_list(to_timezones)
            if len(names) > 20:
                raise ToolError("At most 20 target time zones per call.")
            targets = [resolve_timezone(n) for n in names]
            hours = _parse_working_hours(working_hours)
            if hours is not None:
                return _meeting_windows(time, source, targets, hours,
                                        _coerce_int(meeting_minutes, 30, 5, 720, "meeting_minutes"))
            return _convert(time, source, targets)
        except ToolError as exc:
            return error_result(str(exc))


# --------------------------------------------------------------------------- #
# Date arithmetic
# --------------------------------------------------------------------------- #
_ACTIONS = {"difference": "difference", "diff": "difference", "between": "difference", "days_between": "difference",
            "add": "add", "plus": "add", "subtract": "subtract", "minus": "subtract", "sub": "subtract",
            "info": "info", "describe": "info", "weekday": "info", "timestamp": "timestamp", "unix": "timestamp",
            "epoch": "timestamp", "convert": "timestamp", "to_unix": "timestamp", "from_unix": "timestamp"}
_DURATION_UNITS = [
    (r"business ?days?|working ?days?|work ?days?|weekdays?|bdays?|bd", "business_days"),
    (r"years?|yrs?|y", "years"), (r"months?|mons?|mos?", "months"), (r"weeks?|wks?|w", "weeks"),
    (r"days?|d", "days"), (r"hours?|hrs?|h", "hours"), (r"minutes?|mins?", "minutes"),
    (r"seconds?|secs?|s", "seconds"), (r"m", "m"),
]
_DURATION_TERM = re.compile(r"\s*([+-])?\s*(\d+(?:\.\d+)?)\s*(" + "|".join(p for p, _ in _DURATION_UNITS) + r")(?![a-z])")
_ISO_DURATION = re.compile(r"([+-])?p(?:(\d+)y)?(?:(\d+)m)?(?:(\d+(?:\.\d+)?)w)?(?:(\d+(?:\.\d+)?)d)?"
                           r"(?:t(?:(\d+(?:\.\d+)?)h)?(?:(\d+(?:\.\d+)?)m)?(?:(\d+(?:\.\d+)?)s)?)?")


def parse_duration(text: Any) -> Tuple[Dict[str, float], List[str]]:
    """'3 weeks 2 days', '-10 business days', '1y 2mo', '2h30m', 'P1M15D' -> {unit: amount}."""
    t = re.sub(r"\s+", " ", str(text or "").strip().lower())
    if not t:
        raise ToolError("Give a duration, e.g. duration='3 weeks 2 days' or '-10 business days'.")
    if len(t) > 120:
        raise ToolError("The duration is too long.")
    notes: List[str] = []
    terms: Dict[str, float] = {}
    iso = _ISO_DURATION.fullmatch(t)
    if iso and t.lstrip("+-") != "p":
        sign = -1 if iso.group(1) == "-" else 1
        for i, unit in enumerate(["years", "months", "weeks", "days", "hours", "minutes", "seconds"], start=2):
            if iso.group(i):
                terms[unit] = sign * float(iso.group(i))
    else:
        t = re.sub(r"\b(an?|one)\b", "1", re.sub(r"\band\b|,|&", " ", t)).strip()
        ago = t.endswith(" ago")
        t = t[:-4] if ago else t
        pos, sign = 0, 1
        while t[pos:].strip():
            match = _DURATION_TERM.match(t, pos)
            if not match:
                raise ToolError(f"Could not read '{clip(t[pos:].strip(), 30)}' in the duration. Use terms like "
                                "'3 weeks 2 days', '-10 business days', '1 month', '2h 30m' or ISO 'P1M2D'.")
            sign = (-1 if match.group(1) == "-" else 1) if match.group(1) else sign
            unit = next(name for pattern, name in _DURATION_UNITS if re.fullmatch(pattern, match.group(3)))
            terms[unit] = terms.get(unit, 0.0) + sign * float(match.group(2)) * (-1 if ago else 1)
            pos = match.end()
        if "m" in terms:
            unit = "minutes" if ("hours" in terms or "seconds" in terms) else "months"
            terms[unit] = terms.get(unit, 0.0) + terms.pop("m")
            notes.append(f"'m' read as {unit}; write 'min' or 'mo' to be explicit.")
    for key, limit in (("years", 9999), ("months", 120000), ("business_days", 20000)):
        if key in terms and (terms[key] != int(terms[key]) or abs(terms[key]) > limit):
            raise ToolError(f"{key.replace('_', ' ')} must be whole numbers up to {limit} in a duration.")
    return terms, notes


def _add_months(day: Date, months: int) -> Tuple[Date, bool]:
    total = day.year * 12 + day.month - 1 + months
    year, month = divmod(total, 12)
    if not 1 <= year <= 9999:
        raise ToolError("The result is outside the years 1-9999.")
    dim = _days_in_month(year, month + 1)
    return Date(year, month + 1, min(day.day, dim)), day.day > dim


def _count_business(a: Date, b: Date, weekend: Set[int], holidays: Set[Date]) -> Tuple[int, List[Date]]:
    """Business days in [a, b) for a <= b, and the holidays that were excluded."""
    full, rem = divmod((b - a).days, 7)
    count = full * (7 - len(weekend)) + sum(1 for i in range(rem) if (a.weekday() + i) % 7 not in weekend)
    excluded = sorted(h for h in holidays if a <= h < b and h.weekday() not in weekend)
    return count - len(excluded), excluded


def _add_business(day: Date, n: int, weekend: Set[int], holidays: Set[Date]) -> Tuple[Date, List[Date]]:
    """The n-th business day after (or before, n < 0) ``day``, like Excel WORKDAY."""
    step, remaining, skipped = (1 if n > 0 else -1), abs(n), []
    while remaining:
        day += timedelta(days=step)
        if day.weekday() in weekend:
            continue
        if day in holidays:
            skipped.append(day)
            continue
        remaining -= 1
    return day, skipped


def _parse_holidays(value: Any) -> Set[Date]:
    if value is None or value == "":
        return set()
    if isinstance(value, str):
        s = value.strip()
        try:
            items = json.loads(s) if s.startswith(("[", "{")) else re.split(r"[,;\s]+", s)
        except ValueError:
            raise ToolError("holidays looks like JSON but could not be parsed.") from None
        value = items
    if isinstance(value, dict):
        value = value.get("holidays") if isinstance(value.get("holidays"), list) else list(value)
    if not isinstance(value, (list, tuple, set)):
        raise ToolError("holidays must be a list of ISO dates, e.g. ['2026-12-25', '2027-01-01'].")
    if len(value) > 2000:
        raise ToolError("At most 2000 holidays.")
    out: Set[Date] = set()
    for item in value:
        raw = item.get("date") if isinstance(item, dict) else item
        if raw is None or not str(raw).strip():
            continue
        try:
            out.add(Date.fromisoformat(str(raw).strip()[:10]))
        except ValueError:
            raise ToolError(f"Holiday '{clip(raw, 30)}' is not an ISO date (YYYY-MM-DD).") from None
    return out


def _parse_weekend(value: Any) -> Set[int]:
    if value is None or (isinstance(value, str) and not value.strip()):
        return {5, 6}
    if isinstance(value, str) and value.strip().lower() in ("none", "no", "false"):
        return set()
    words = [str(v) for v in value] if isinstance(value, (list, tuple, set)) else re.split(r"[,;/\s]+", str(value))
    days: Set[int] = set()
    for word in words:
        if not word.strip():
            continue
        index = _weekday_index(word)
        if index is None:
            raise ToolError(f"Weekend day '{clip(word, 20)}' is not a day name; use e.g. 'sat,sun' or 'fri,sat'.")
        days.add(index)
    if len(days) == 7:
        raise ToolError("The weekend cannot be every day.")
    return days


def _show(when: When) -> str:
    return _iso(when.value) if when.has_time else when.value.date().isoformat()


def _plural(n: int, unit: str) -> str:
    return f"{n} {unit}{'' if n == 1 else 's'}"


def _elapsed_text(delta: timedelta) -> str:
    seconds = int(abs(delta.total_seconds()))
    days, rest = divmod(seconds, 86400)
    return (("-" if delta < timedelta(0) else "") + _plural(days, "day") +
            f", {rest // 3600:02d}:{rest % 3600 // 60:02d}:{rest % 60:02d}")


def _difference(start: When, end: When, weekend: Set[int], holidays: Set[Date]) -> Dict[str, Any]:
    a, b = start.value.date(), end.value.date()
    days = (b - a).days
    sign = -1 if days < 0 else 1
    lo, hi = (a, b) if days >= 0 else (b, a)
    months = (hi.year - lo.year) * 12 + hi.month - lo.month
    if _add_months(lo, months)[0] > hi:
        months -= 1
    rest = (hi - _add_months(lo, months)[0]).days
    biz, excluded = _count_business(lo, hi, weekend, holidays)
    biz_incl = _count_business(lo, hi + timedelta(days=1), weekend, holidays)[0] if hi < Date.max else biz
    parts = [_plural(x, u) for x, u in ((months // 12, "year"), (months % 12, "month"), (rest, "day")) if x]
    notes = start.notes + end.notes
    result: Dict[str, Any] = {
        "action": "difference", "start": _show(start), "end": _show(end),
        "start_weekday": WEEKDAYS[a.weekday()], "end_weekday": WEEKDAYS[b.weekday()], "days": days,
        "weeks": f"{_plural(abs(days) // 7, 'week')} and {_plural(abs(days) % 7, 'day')}",
        "calendar": {"years": sign * (months // 12), "months": sign * (months % 12), "days": sign * rest,
                     "text": _join(parts) if parts else "0 days"},
        "business_days": sign * biz, "business_days_inclusive": sign * biz_incl,
        "weekend": [WEEKDAYS[d] for d in sorted(weekend)],
        "holidays_excluded": [d.isoformat() for d in excluded[:60]],
    }
    if days < 0:
        notes.append("end_date is before date, so the counts are negative.")
    if start.has_time or end.has_time:
        elapsed = end.value.astimezone(UTC) - start.value.astimezone(UTC)
        result["elapsed"] = {"total_seconds": int(elapsed.total_seconds()),
                             "total_hours": round(elapsed.total_seconds() / 3600, 4), "text": _elapsed_text(elapsed)}
        wall = end.value.replace(tzinfo=None) - start.value.replace(tzinfo=None)
        if wall != elapsed:
            notes.append(f"Wall-clock difference is {_elapsed_text(wall)}; the UTC offset changes in between "
                         "(daylight saving or different offsets), so elapsed time differs.")
    notes.append("business_days counts the start date but not the end date (like numpy.busday_count); "
                 "business_days_inclusive counts both (like Excel NETWORKDAYS).")
    if not holidays:
        notes.append("No holidays given: only weekends are excluded. Get public holidays from Public_Holidays_Tool "
                     "and pass them in `holidays`.")
    result["notes"] = notes
    return result


def _add(start: When, zone: Zone, terms: Dict[str, float], notes: List[str], weekend: Set[int],
         holidays: Set[Date]) -> Dict[str, Any]:
    local = start.value
    eff_zone = Zone(local.tzinfo, local.tzname() or "offset") if start.explicit_offset else zone  # type: ignore[arg-type]
    day = local.date()
    months = int(terms.get("years", 0) * 12 + terms.get("months", 0))
    if months:
        new_day, clamped = _add_months(day, months)
        if clamped:
            notes.append(f"{MONTHS[new_day.month - 1]} {new_day.year} has no day {day.day}, so the result was "
                         f"clamped to the month's last day ({new_day.isoformat()}).")
        day = new_day
    days_total = terms.get("weeks", 0) * 7 + terms.get("days", 0)
    whole = int(days_total)
    day += timedelta(days=whole)
    skipped: List[Date] = []
    business = int(terms.get("business_days", 0))
    if business:
        if day.weekday() in weekend or day in holidays:
            notes.append(f"{day.isoformat()} is not a business day; counting starts from the next one "
                         "(like Excel WORKDAY).")
        if len(weekend) == 7:
            raise ToolError("No business days with that weekend.")
        day, skipped = _add_business(day, business, weekend, holidays)
    elapsed = (terms.get("hours", 0) * 3600 + terms.get("minutes", 0) * 60 + terms.get("seconds", 0)
               + (days_total - whole) * 86400)
    if start.has_time or elapsed:
        moment, note = localize(DateTime.combine(day, local.time()), eff_zone)
        notes += [note] if note and start.has_time else []
        if elapsed:
            moment = (moment.astimezone(UTC) + timedelta(seconds=elapsed)).astimezone(eff_zone.tz)
        if moment.utcoffset() != local.utcoffset():
            notes.append(f"The UTC offset changes from {_fmt_offset(local.utcoffset())} to "
                         f"{_fmt_offset(moment.utcoffset())}: days, weeks, months and years keep the wall-clock "
                         "time; hours, minutes and seconds count elapsed time.")
        result_text, weekday = _iso(moment), moment.weekday()
    else:
        result_text, weekday = day.isoformat(), day.weekday()
    out: Dict[str, Any] = {"start": _show(start), "interpreted_as": {k: (int(v) if v == int(v) else v)
                                                                      for k, v in terms.items() if v},
                           "result": result_text, "weekday": WEEKDAYS[weekday]}
    if skipped:
        out["holidays_skipped"] = [d.isoformat() for d in skipped[:60]]
    out["notes"] = notes
    return out


def _info(when: When, zone: Zone, weekend: Set[int]) -> Dict[str, Any]:
    local = when.value
    d = local.date()
    year_days = 366 if _is_leap(d.year) else 365
    day_of_year = d.timetuple().tm_yday
    dim = _days_in_month(d.year, d.month)
    iso_year, iso_week, iso_day = d.isocalendar()
    info: Dict[str, Any] = {
        "action": "info", "date": d.isoformat(), "weekday": WEEKDAYS[d.weekday()],
        "iso_week": f"{iso_year}-W{iso_week:02d}", "iso_weekday": iso_day, "quarter": f"Q{(d.month - 1) // 3 + 1}",
        "day_of_year": day_of_year, "days_left_in_year": year_days - day_of_year, "days_in_month": dim,
        "leap_year": _is_leap(d.year), "is_weekend": d.weekday() in weekend,
        "weekday_in_month": f"{_ordinal((d.day - 1) // 7 + 1)} {WEEKDAYS[d.weekday()]} of {MONTHS[d.month - 1]} "
                            f"{d.year}" + (" (the last one)" if d.day + 7 > dim else ""),
        "days_from_today": (d - _now().astimezone(zone.tz).date()).days, "timezone": zone.name,
    }
    if when.has_time:
        info.update({"datetime": _iso(local), "utc": _iso_utc(local), "utc_offset": "UTC" + _fmt_offset(local.utcoffset()),
                     "dst_in_effect": _dst_status(local.tzinfo, local)[1],  # type: ignore[arg-type]
                     "unix": int((local - EPOCH).total_seconds())})
    else:
        info["unix_start_of_day"] = int((local - EPOCH).total_seconds())
    info["notes"] = when.notes
    return info


def _unix_numbers(moment: DateTime) -> Dict[str, Any]:
    delta = moment - EPOCH
    seconds = delta.days * 86400 + delta.seconds
    return {"unix_seconds": seconds + delta.microseconds / 10 ** 6 if delta.microseconds else seconds,
            "unix_milliseconds": seconds * 1000 + delta.microseconds // 1000}


class Date_Calculator_Tool(BaseTool):
    tool_category = "General"
    load_with_all = False

    def __init__(self) -> None:
        super().__init__(
            tool_name="Date_Calculator_Tool",
            tool_description=(
                "Offline date arithmetic: the difference between two dates (days, weeks, years/months/days, business "
                "days excluding weekends and given holidays), adding or subtracting a duration ('3 weeks 2 days', "
                "'-10 business days', '1 month' with end-of-month clamping, '36 hours'), facts about a date "
                "(weekday, ISO week, quarter, day of year, leap year), and Unix timestamp (seconds or milliseconds) "
                "<-> ISO 8601 in a time zone. For real public holidays get them from Public_Holidays_Tool and pass "
                "them in `holidays`; to convert between zones use Timezone_Converter_Tool."),
            tool_version="1.0.0",
            input_types={
                "action": "str - 'difference', 'add', 'subtract', 'info' or 'timestamp' (default: inferred).",
                "date": "str - The (start) date or datetime: '2026-12-24', '2026-12-24 15:30', 'today' (default), "
                        "'tomorrow', 'Dec 24 2026'.",
                "end_date": "str - difference: the second date.",
                "duration": "str - add/subtract: '3 weeks 2 days', '-10 business days', '1 year 2 months', "
                            "'2h 30m' or ISO 'P1M15D'.",
                "holidays": "list[str] - Non-working dates for business days, e.g. ['2026-12-25', '2027-01-01'] "
                            "(Public_Holidays_Tool's list of {'date': ...} also works).",
                "weekend": "str - Weekend days (default 'sat,sun'; e.g. 'fri,sat' or 'none').",
                "timezone": "str - IANA zone for 'today'/'now', times without offset and timestamps (default UTC).",
                "timestamp": "int | str - timestamp: a Unix time in seconds or milliseconds (auto-detected) to turn "
                             "into ISO 8601; omit it to turn `date` into Unix time.",
                "unit": "str - timestamp unit: 'auto' (default), 'seconds', 'milliseconds', 'microseconds', "
                        "'nanoseconds'.",
            },
            output_type="dict - difference: {'days', 'weeks', 'calendar', 'business_days', ...}; add: {'result', "
                        "'weekday', 'interpreted_as', ...}; info: {'weekday', 'iso_week', 'quarter', ...}; timestamp: "
                        "{'utc', 'local', 'unix_seconds', 'unix_milliseconds'}; always 'notes'; {'error': ...} on "
                        "failure.",
            demo_commands=[
                {"command": 'execution = tool.execute(action="difference", date="2026-12-24", end_date="2027-03-01", '
                            'holidays=["2026-12-25", "2027-01-01"])',
                 "description": "Days, months and business days between two dates, skipping two holidays."},
                {"command": 'execution = tool.execute(action="add", date="2026-12-24", duration="10 business days")',
                 "description": "The tenth business day after Christmas Eve."},
                {"command": 'execution = tool.execute(action="timestamp", timestamp=1798142400000, '
                            'timezone="Europe/Berlin")',
                 "description": "Convert a millisecond Unix timestamp to ISO 8601 in Berlin."},
            ],
            user_metadata={
                "limitation": "No built-in holiday calendars: business days exclude only weekends and the holidays "
                              "you pass. Proleptic Gregorian calendar, years 1-9999. Ambiguous dates like 03/04/2026 "
                              "are read US-style (month first) with a note.",
                "best_practice": "Use ISO dates. For business days in a country, first call Public_Holidays_Tool for "
                                 "the years involved and pass its dates as `holidays`. Month arithmetic clamps to the "
                                 "month's end (Jan 31 + 1 month = Feb 28/29).",
            },
        )

    def execute(self, action: str = "", date: str = "", end_date: str = "", duration: str = "", holidays: Any = None,
                weekend: Any = "sat,sun", timezone: str = "UTC", timestamp: Any = None,
                unit: str = "auto") -> Dict[str, Any]:
        try:
            zone = resolve_timezone(timezone)
            key = str(action or "").strip().lower().replace("-", "_").replace(" ", "_")
            if not key:
                key = ("difference" if str(end_date or "").strip() else "add" if str(duration or "").strip()
                       else "timestamp" if timestamp not in (None, "") else "info")
            if key not in _ACTIONS:
                raise ToolError(f"Unknown action '{clip(action, 20)}'; use difference, add, subtract, info or timestamp.")
            act = _ACTIONS[key]
            days_off = _parse_weekend(weekend)
            holiday_set = _parse_holidays(holidays)
            if act == "difference":
                if not str(end_date or "").strip():
                    raise ToolError("difference needs end_date, e.g. date='2026-12-24', end_date='2027-03-01'.")
                return _difference(parse_when(date or "today", zone, "date"), parse_when(end_date, zone, "end_date"),
                                   days_off, holiday_set)
            if act in ("add", "subtract"):
                terms, notes = parse_duration(duration)
                if act == "subtract":
                    terms = {k: -v for k, v in terms.items()}
                start = parse_when(date or "today", zone, "date")
                try:
                    out = _add(start, zone, terms, start.notes + notes, days_off, holiday_set)
                except OverflowError:
                    raise ToolError("The result is outside the years 1-9999.") from None
                return {"action": act, "duration": str(duration), **out}
            if act == "info":
                return _info(parse_when(date or "today", zone, "date"), zone, days_off)
            if timestamp not in (None, "") and not isinstance(timestamp, bool):
                moment, unit_name = from_unix(timestamp, unit)
                notes = [] if str(unit or "auto").strip().lower() not in ("", "auto") else [
                    f"Read {timestamp} as {unit_name} (detected from its size; set unit to override)."]
            else:
                when = parse_when(date or "now", zone, "date")
                moment = when.value
                notes = when.notes + ([] if when.has_time else [f"No time given; using 00:00 in {zone.name}."])
            local = moment.astimezone(zone.tz)
            return {"action": "timestamp", "utc": _iso_utc(moment), "local": _iso(local), "timezone": zone.name,
                    "weekday": WEEKDAYS[local.weekday()], **_unix_numbers(moment.astimezone(UTC)), "notes": notes}
        except ToolError as exc:
            return error_result(str(exc))
