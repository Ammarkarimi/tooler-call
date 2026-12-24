"""Data tools: CSV profiling and querying, Vega-Lite charts rendered by Kroki, and iCalendar (.ics) files.

* CSV_Analyzer_Tool: pure standard library. Profiles CSV/TSV text of up to 5 MB (or a public CSV URL): delimiter
  and header sniffing, column types, missing/unique counts, numeric summaries, top values, data-quality issues, and
  filter/select/sort/group_by/top operations.
* Chart_Generator_Tool: builds a Vega-Lite v5 spec from data (deterministic, no LLM) and renders it with Kroki
  (https://kroki.io, free, no key; ``TOOLER_KROKI_URL`` points at a self-hosted Kroki, ``off`` turns rendering off)
  to SVG (or PNG). Without Kroki the spec comes back so it can be rendered elsewhere. At most 5,000 data points.
* ICS_Calendar_Tool: writes RFC 5545 calendars (escaping, CRLF, 75-octet folding, UID/DTSTAMP, TZID + VTIMEZONE,
  RRULE from plain words, VALARM reminders) and parses .ics text into events. VTIMEZONE blocks need the IANA time
  zone database (system zoneinfo or the ``tzdata`` package); without it TZID is written alone.
"""

from __future__ import annotations

import csv
import difflib
import hashlib
import io
import itertools
import json
import math
import os
import re
import statistics
import uuid
from collections import Counter
from datetime import date, datetime, time as dtime, timedelta, timezone, tzinfo
from functools import lru_cache
from typing import Any, Dict, List, Optional, Sequence, Tuple

from ..base import BaseTool, time_left
from ..diagram import KROKI, RenderError, kroki_base, render_kroki
from ._common import ToolError, clip, error_result, fetch_public_url, http_post

try:
    from zoneinfo import ZoneInfo, ZoneInfoNotFoundError
except ImportError:  # pragma: no cover - Python < 3.9
    ZoneInfo = None  # type: ignore
    ZoneInfoNotFoundError = Exception  # type: ignore

OUTPUT_BUDGET = 8000


# --------------------------------------------------------------------------- #
# Small shared helpers
# --------------------------------------------------------------------------- #
def _as_int(value: Any, default: int, low: int, high: int) -> int:
    try:
        number = default if value in (None, "") else int(float(str(value).strip()))
    except (TypeError, ValueError):
        number = default
    return max(low, min(number, high))


def _as_bool(value: Any, default: bool = False) -> bool:
    if isinstance(value, bool):
        return value
    if value is None or value == "":
        return default
    if isinstance(value, (int, float)):
        return value != 0
    text = str(value).strip().lower()
    if text in ("true", "yes", "y", "1", "on"):
        return True
    if text in ("false", "no", "n", "0", "off", "none"):
        return False
    return default


def _split_outside_quotes(text: str, seps: str) -> List[str]:
    """Split ``text`` at any character of ``seps`` outside quotes and brackets."""
    parts: List[str] = []
    current: List[str] = []
    quote, depth, prev = "", 0, " "
    for ch in text:
        if quote:
            current.append(ch)
            if ch == quote:
                quote = ""
        elif ch in "\"'`" and (prev.isspace() or prev in "=,(<>![:"):
            quote = ch
            current.append(ch)
        elif ch in seps and depth == 0:
            parts.append("".join(current))
            current = []
        else:
            if ch in "([{":
                depth += 1
            elif ch in ")]}":
                depth = max(0, depth - 1)
            current.append(ch)
        prev = ch
    parts.append("".join(current))
    return parts


def _unquote(text: str) -> str:
    text = text.strip()
    if len(text) >= 2 and text[0] == text[-1] and text[0] in "\"'`":
        return text[1:-1]
    return text


def _as_list(value: Any) -> List[Any]:
    if value is None or value == "":
        return []
    if isinstance(value, (list, tuple)):
        return [v for v in value if v not in (None, "")]
    if isinstance(value, str):
        text = value.strip()
        if text.startswith("["):
            try:
                parsed = json.loads(text)
                if isinstance(parsed, list):
                    return parsed
            except ValueError:
                pass
        return [_unquote(p) for p in _split_outside_quotes(text.strip("[]()"), ",") if p.strip()]
    return [value]


def _load_json(value: Any) -> Any:
    if isinstance(value, str) and value.strip()[:1] in ("[", "{"):
        try:
            return json.loads(value)
        except ValueError:
            raise ToolError("The value looks like JSON but does not parse; check quotes and commas.") from None
    return value


def _save(folder: str, stem: str, ext: str, data: bytes) -> str:
    stem = re.sub(r"[^a-z0-9]+", "_", (stem or "").lower()).strip("_")[:40] or ext
    path = os.path.join(folder, f"{stem}_{uuid.uuid4().hex[:8]}.{ext}")
    with open(path, "wb") as handle:
        handle.write(data)
    return path


def _fits(result: Dict[str, Any], budget: int = OUTPUT_BUDGET) -> bool:
    return len(json.dumps(result, default=str, ensure_ascii=False)) <= budget


# --------------------------------------------------------------------------- #
# Cell typing
# --------------------------------------------------------------------------- #
NULL_TOKENS = frozenset({"", "na", "n/a", "nan", "null", "none", "nil", "#n/a", "<na>"})
CURRENCY = "$€£¥₹"
ISO = "ISO 8601"
INT_RE = re.compile(r"[+-]?(?:0|[1-9]\d*)")
INT_GROUPED_RE = re.compile(r"[+-]?[1-9]\d{0,2}(?:,\d{3})+")
FLOAT_RE = re.compile(r"[+-]?(?:(?:0|[1-9]\d*)(?:\.\d*)?|\.\d+)(?:[eE][+-]?\d+)?")
FLOAT_GROUPED_RE = re.compile(r"[+-]?[1-9]\d{0,2}(?:,\d{3})+\.\d+")
_DATE_SHAPES: List[Tuple[Any, Tuple[str, ...], str]] = [
    (re.compile(r"\d{4}-\d{1,2}-\d{1,2}"), ("%Y-%m-%d", ISO), "date"),
    (re.compile(r"\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}(?::\d{2}(?:[.,]\d{1,6})?)?(?:Z|[+-]\d{2}(?::?\d{2})?)?", re.I),
     (ISO,), "datetime"),
    (re.compile(r"\d{4}/\d{1,2}/\d{1,2}"), ("%Y/%m/%d",), "date"),
    (re.compile(r"\d{4}-\d{2}"), ("%Y-%m",), "date"),
    (re.compile(r"\d{1,2}/\d{1,2}/\d{4}"), ("%m/%d/%Y", "%d/%m/%Y"), "date"),
    (re.compile(r"\d{1,2}/\d{1,2}/\d{2}"), ("%m/%d/%y", "%d/%m/%y"), "date"),
    (re.compile(r"\d{1,2}-\d{1,2}-\d{4}"), ("%d-%m-%Y", "%m-%d-%Y"), "date"),
    (re.compile(r"\d{1,2}\.\d{1,2}\.\d{4}"), ("%d.%m.%Y",), "date"),
    (re.compile(r"\d{1,2}[ -][A-Za-z]{3,9}[ -]\d{4}"), ("%d %b %Y", "%d %B %Y", "%d-%b-%Y", "%d-%B-%Y"), "date"),
    (re.compile(r"[A-Za-z]{3,9} \d{1,2},? \d{4}"), ("%b %d %Y", "%B %d %Y", "%b %d, %Y", "%B %d, %Y"), "date"),
    (re.compile(r"\d{1,2}/\d{1,2}/\d{4} \d{1,2}:\d{2}(?::\d{2})?"),
     ("%m/%d/%Y %H:%M", "%d/%m/%Y %H:%M", "%m/%d/%Y %H:%M:%S", "%d/%m/%Y %H:%M:%S"), "datetime"),
    (re.compile(r"\d{1,2}/\d{1,2}/\d{4} \d{1,2}:\d{2} ?[AaPp][Mm]"), ("%m/%d/%Y %I:%M %p", "%m/%d/%Y %I:%M%p"),
     "datetime"),
    (re.compile(r"\d{1,2}\.\d{1,2}\.\d{4} \d{1,2}:\d{2}(?::\d{2})?"), ("%d.%m.%Y %H:%M", "%d.%m.%Y %H:%M:%S"),
     "datetime"),
]
_FORMAT_PRIORITY = [f for _, formats, _ in _DATE_SHAPES for f in formats]


def _format_label(fmt: str) -> str:
    if fmt == ISO:
        return ISO
    for code, label in (("%Y", "YYYY"), ("%m", "MM"), ("%d", "DD"), ("%y", "YY"), ("%H", "HH"), ("%M", "mm"),
                        ("%S", "ss"), ("%b", "Mon"), ("%B", "Month"), ("%I", "hh"), ("%p", "AM/PM")):
        fmt = fmt.replace(code, label)
    return fmt


def _iso_normalize(text: str) -> str:
    text = text.replace(",", ".")
    text = re.sub(r"[zZ]$", "+00:00", text)
    text = re.sub(r"([+-]\d{2})(\d{2})$", r"\1:\2", text)
    return re.sub(r"([+-]\d{2})$", r"\1:00", text) if re.search(r"[T ]\d{2}:\d{2}.*[+-]\d{2}$", text) else text


@lru_cache(maxsize=65536)
def _parse_with(text: str, fmt: str) -> Any:
    try:
        if fmt == ISO:
            value = datetime.fromisoformat(_iso_normalize(text))
            return value.date() if len(text) <= 10 else value
        value = datetime.strptime(text, fmt)
    except ValueError:
        return None
    return value if ("%H" in fmt or "%I" in fmt) else value.date()


@lru_cache(maxsize=131072)
def _classify(text: str) -> Tuple[str, Any, Tuple[str, ...], str]:
    """(kind, number, date formats, unit) of a stripped, non-null cell; kind is integer, float, boolean, date,
    datetime or string."""
    first = text[0]
    if first.isdigit() or first in "+-.$€£¥₹" or text[-1] == "%":
        body, unit, sign = text, "", ""
        if body.endswith("%"):
            body, unit = body[:-1].rstrip(), "%"
        if body[:1] in ("+", "-"):
            sign, body = body[0], body[1:]
        if body[:1] and body[0] in CURRENCY:
            unit, body = unit or body[0], body[1:].lstrip()
        candidate = sign + body
        if body:
            if INT_RE.fullmatch(candidate):
                return "integer", int(candidate), (), unit
            if INT_GROUPED_RE.fullmatch(candidate):
                return "integer", int(candidate.replace(",", "")), (), unit
            if FLOAT_RE.fullmatch(candidate) or FLOAT_GROUPED_RE.fullmatch(candidate):
                number = float(candidate.replace(",", ""))
                if math.isfinite(number):
                    return "float", number, (), unit
        if unit:
            return "string", None, (), ""
    lowered = text.casefold()
    if lowered in ("true", "yes", "false", "no"):
        return "boolean", lowered in ("true", "yes"), (), ""
    if 6 <= len(text) <= 40 and (first.isdigit() or first.isalpha()):
        for shape, formats, kind in _DATE_SHAPES:
            if shape.fullmatch(text):
                ok = tuple(f for f in formats if _parse_with(text, f) is not None)
                return (kind, None, ok, "") if ok else ("string", None, (), "")
    return "string", None, (), ""


def _is_null(text: str) -> bool:
    return not text or (len(text) <= 4 and text.casefold() in NULL_TOKENS)


def _group_of(kind: str) -> str:
    return {"integer": "number", "float": "number", "date": "date", "datetime": "date"}.get(kind, kind)


def _naive_utc(value: datetime) -> datetime:
    return value.astimezone(timezone.utc).replace(tzinfo=None) if value.tzinfo else value


def _sort_key(value: Any) -> Tuple[int, Any]:
    if isinstance(value, (bool, int, float)):
        return 0, value
    if isinstance(value, datetime):
        return 1, _naive_utc(value)
    if isinstance(value, date):
        return 1, datetime(value.year, value.month, value.day)
    return 2, str(value).casefold()


def _round(value: float) -> Any:
    if isinstance(value, int) or value is None:
        return value
    if value.is_integer() and abs(value) < 1e15:
        return int(value)
    return round(value, 4) if abs(value) >= 0.01 else float(f"{value:.4g}")


def _text(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, float):
        return str(_round(value))
    if isinstance(value, datetime):
        return value.isoformat(sep=" ")
    if isinstance(value, date):
        return value.isoformat()
    return str(value)


def _json_value(value: Any) -> Any:
    if isinstance(value, (date, datetime)):
        return value.isoformat()
    if isinstance(value, float):
        return round(value, 6)
    return value


class _Column:
    """A column's inferred type and how to convert its cells."""

    def __init__(self, name: str) -> None:
        self.name, self.type, self.fmt, self.alt_formats, self.unit = name, "empty", "", [], ""

    def convert(self, raw: str) -> Any:
        text = raw.strip()
        if _is_null(text):
            return None
        kind, number, formats, _ = _classify(text)
        if self.type in ("integer", "float"):
            return number if number is not None else text
        if self.type == "boolean":
            return number if kind == "boolean" else text
        if self.type in ("date", "datetime"):
            for fmt in [self.fmt, *self.alt_formats, *formats]:
                if fmt and fmt in formats:
                    return _parse_with(text, fmt)
            return text
        return text


def _profile_column(name: str, values: Sequence[str], stats: bool = True
                    ) -> Tuple[_Column, Dict[str, Any], List[Dict[str, Any]]]:
    col = _Column(name)
    kinds: Counter = Counter()
    fmt_sets: Counter = Counter()
    units: Counter = Counter()
    counts: Counter = Counter()
    null_marks: Counter = Counter()
    numbers: List[Tuple[int, float]] = []
    examples: Dict[str, List[str]] = {}
    missing = padded = 0
    for index, raw in enumerate(values):
        text = raw.strip()
        if _is_null(text):
            missing += 1
            if text:
                null_marks[text] += 1
            continue
        padded += len(text) != len(raw)
        counts[text] += 1
        kind, number, formats, unit = _classify(text)
        kinds[kind] += 1
        if number is not None and kind != "boolean":
            numbers.append((index, number))
            if unit:
                units[unit] += 1
        elif formats:
            fmt_sets[formats] += 1
        seen = examples.setdefault(_group_of(kind), [])
        if len(seen) < 3 and text not in seen:
            seen.append(text)
    issues: List[Dict[str, Any]] = []
    n = sum(kinds.values())
    groups = Counter()
    for kind, count in kinds.items():
        groups[_group_of(kind)] += count
    if n:
        group, best = max(groups.items(), key=lambda kv: (kv[1], kv[0] != "string"))
        chosen = group if best == n or (group != "string" and best / n >= 0.8) else "string"
        if chosen == "number":
            col.type = "float" if kinds["float"] else "integer"
            if units and max(units.values()) >= len(numbers) / 2:
                col.unit = units.most_common(1)[0][0]
        elif chosen == "date":
            col.type = "datetime" if kinds["datetime"] else "date"
            hits: Counter = Counter()
            for formats, count in fmt_sets.items():
                for fmt in formats:
                    hits[fmt] += count
            covering = [f for f, c in hits.items() if c == groups["date"]]
            if covering:
                col.fmt = min(covering, key=_FORMAT_PRIORITY.index)
                others = [f for f in covering if f != col.fmt and {f, col.fmt} != {"%Y-%m-%d", ISO}]
                if others:
                    issues.append({"issue": "ambiguous_dates", "column": name,
                                   "detail": f"dates fit {_format_label(col.fmt)} and {_format_label(others[0])}; "
                                             f"assumed {_format_label(col.fmt)}"})
            else:
                remaining, used = dict(fmt_sets), []
                while remaining:
                    hits = Counter()
                    for formats, count in remaining.items():
                        for fmt in formats:
                            hits[fmt] += count
                    fmt = max(hits, key=lambda f: (hits[f], -_FORMAT_PRIORITY.index(f)))
                    used.append((fmt, hits[fmt]))
                    remaining = {fs: c for fs, c in remaining.items() if fmt not in fs}
                col.fmt, col.alt_formats = used[0][0], [f for f, _ in used[1:]]
                issues.append({"issue": "inconsistent_date_formats", "column": name, "detail": ", ".join(
                    f"{_format_label(f)} ({c})" for f, c in used)})
        else:
            col.type = chosen
        if best < n:
            odd = [e for g, ex in examples.items() if g != chosen for e in ex][:3]
            if chosen != "string":
                issues.append({"issue": "mixed_types", "column": name, "count": n - best,
                               "detail": f"{n - best} value(s) in a {col.type} column are not {chosen}s",
                               "examples": odd})
            elif best / n < 0.9:
                shares = ", ".join(f"{g} {round(100 * c / n)}%" for g, c in groups.most_common())
                issues.append({"issue": "mixed_types", "column": name, "detail": f"values mix {shares}"})
    else:
        issues.append({"issue": "empty_column", "column": name, "detail": "every value is missing"})
    if not stats:
        return col, {}, issues
    total = len(values)
    profile: Dict[str, Any] = {"name": name, "type": col.type}
    if col.fmt:
        profile["format"] = _format_label(col.fmt)
    if col.unit:
        profile["unit"] = col.unit
    profile.update(missing=missing, unique=len(counts))
    if null_marks:
        profile["null_markers"] = dict(null_marks.most_common(3))
    if col.type in ("integer", "float") and numbers:
        nums = [v for _, v in numbers]
        profile.update(min=_round(min(nums)), max=_round(max(nums)), mean=_round(statistics.fmean(nums)),
                       median=_round(statistics.median(nums)),
                       std=_round(statistics.stdev(nums)) if len(nums) > 1 else 0)
        if len(nums) >= 8:
            q1, _, q3 = statistics.quantiles(nums, n=4)
            iqr = q3 - q1
            if iqr > 0:
                low, high = q1 - 3 * iqr, q3 + 3 * iqr
                out = [(i, v) for i, v in numbers if v < low or v > high]
                if out:
                    issues.append({"issue": "outliers", "column": name, "count": len(out),
                                   "detail": f"outside [{_round(low)}, {_round(high)}] (3 x IQR)",
                                   "examples": [{"row": i + 1, "value": _round(v)} for i, v in out[:5]]})
    elif col.type in ("date", "datetime"):
        parsed = [v for v in (col.convert(t) for t in counts) if isinstance(v, date)]
        if parsed:
            low, high = min(parsed, key=_sort_key), max(parsed, key=_sort_key)
            profile.update(min=_text(low), max=_text(high), span_days=(_sort_key(high)[1] - _sort_key(low)[1]).days)
    if col.type in ("string", "boolean") and counts and (len(counts) <= 50 or len(counts) <= n / 2) \
            or col.type == "integer" and 0 < len(counts) <= 10:
        profile["top_values"] = [[value, count] for value, count in counts.most_common(5)]
    elif col.type == "string" and counts:
        profile["examples"] = list(counts)[:3]
        profile["max_length"] = max(len(v) for v in counts)
    if padded:
        issues.append({"issue": "whitespace", "column": name, "count": padded,
                       "detail": f"{padded} value(s) have leading or trailing spaces"})
    if n > 1 and len(counts) == 1:
        issues.append({"issue": "constant_column", "column": name, "detail": f"every value is {next(iter(counts))!r}"})
    if total and n and missing / total > 0.5:
        issues.append({"issue": "mostly_missing", "column": name, "detail": f"{round(100 * missing / total)}% missing"})
    return col, profile, issues


# --------------------------------------------------------------------------- #
# Reading CSV text
# --------------------------------------------------------------------------- #
MAX_CSV_BYTES = 5_000_000
MAX_CSV_ROWS = 200_000
MAX_CSV_COLUMNS = 1000
DELIMITER_NAMES = {",": "comma", "\t": "tab", ";": "semicolon", "|": "pipe", " ": "space"}


def _delimiter_arg(value: Any) -> Optional[str]:
    text = "" if value is None else str(value)
    key = text.strip().lower()
    if key in ("", "auto", "detect", "sniff"):
        return None
    named = {"tab": "\t", "\\t": "\t", "tsv": "\t", "comma": ",", "csv": ",", "semicolon": ";", "pipe": "|",
             "space": " "}
    if key in named:
        return named[key]
    if len(text) == 1:
        return text
    if len(text.strip()) == 1:
        return text.strip()
    raise ToolError("delimiter must be 'auto', ',', ';', 'tab', '|' or another single character.")


def _sniff_delimiter(text: str) -> str:
    sample = text[:65536]
    if len(text) > 65536 and "\n" in sample:
        sample = sample[: sample.rfind("\n")]
    best, best_score = ",", None
    for delim in (",", "\t", ";", "|"):
        if delim not in sample:
            continue
        try:
            rows = [r for r in itertools.islice(csv.reader(io.StringIO(sample, newline=""), delimiter=delim), 100)
                    if r and any(c.strip() for c in r)]
        except csv.Error:
            continue
        if not rows:
            continue
        width, freq = Counter(len(r) for r in rows).most_common(1)[0]
        score = (round(freq / len(rows), 2), width)
        if width > 1 and (best_score is None or score > best_score):
            best, best_score = delim, score
    return best


def _detect_header(rows: List[List[str]]) -> bool:
    """Header unless a first-row cell is typed like the rest of its column (numbers, dates, booleans)."""
    if len(rows) < 2:
        return True
    rest = rows[1:101]
    for i, cell in enumerate(rows[0]):
        text = cell.strip()
        if _is_null(text):
            continue
        group = _group_of(_classify(text)[0])
        if group == "string":
            continue
        column = [_group_of(_classify(r[i].strip())[0]) for r in rest if i < len(r) and not _is_null(r[i].strip())]
        if column and sum(1 for g in column if g == group) >= len(column) / 2:
            return False
    return True


def _read_table(text: str, delimiter: Optional[str], has_header: Optional[bool]) -> Dict[str, Any]:
    text = text.lstrip("\ufeff")
    hint = re.match(r"sep=(.)\r?\n", text)
    if hint:
        delimiter, text = delimiter or hint.group(1), text[hint.end():]
    delimiter = delimiter or _sniff_delimiter(text)
    rows: List[List[str]] = []
    truncated = False
    try:
        for row in csv.reader(io.StringIO(text, newline=""), delimiter=delimiter):
            if not row or (len(row) == 1 and not row[0].strip()):
                continue
            if len(rows) > MAX_CSV_ROWS:
                truncated = True
                break
            rows.append(row)
    except csv.Error as exc:
        raise ToolError(f"The CSV could not be parsed: {exc}.") from None
    if not rows:
        raise ToolError("The CSV text has no rows.")
    header_flag = _detect_header(rows) if has_header is None else has_header
    header = [h.strip() for h in rows[0]] if header_flag else []
    body = rows[1:] if header_flag else rows
    width = max(len(header), Counter(len(r) for r in body).most_common(1)[0][0] if body else 0)
    full_width, width = width, min(width, MAX_CSV_COLUMNS)
    names: List[str] = []
    taken: set = set()
    duplicates: List[str] = []
    for i in range(width):
        base = (header[i] if i < len(header) else "") or f"column_{i + 1}"
        name, k = base, 1
        while name in taken:
            k += 1
            name = f"{base}_{k}"
        if k > 1:
            duplicates.append(base)
        names.append(name)
        taken.add(name)
    ragged = [i + 1 for i, r in enumerate(body) if len(r) != full_width]
    fixed = [r if len(r) == width else (r + [""] * width)[:width] for r in body]
    return {"delimiter": delimiter, "has_header": header_flag, "columns": names, "rows": fixed, "ragged": ragged,
            "duplicate_headers": duplicates, "truncated": truncated,
            "columns_cut": full_width - width}


# --------------------------------------------------------------------------- #
# Operations
# --------------------------------------------------------------------------- #
OPERATORS = {"==": "=", "=": "=", "eq": "=", "equals": "=", "!=": "!=", "<>": "!=", "ne": "!=", "<": "<", "lt": "<",
             "<=": "<=", "le": "<=", "lte": "<=", ">": ">", "gt": ">", ">=": ">=", "ge": ">=", "gte": ">=",
             "contains": "contains", "not contains": "not contains", "not_contains": "not contains",
             "startswith": "startswith", "starts with": "startswith", "starts_with": "startswith",
             "endswith": "endswith", "ends with": "endswith", "ends_with": "endswith", "in": "in",
             "not in": "not in", "not_in": "not in", "nin": "not in", "is null": "is null", "is_null": "is null",
             "isnull": "is null", "is empty": "is null", "is not null": "not null", "not null": "not null",
             "not_null": "not null", "notnull": "not null", "is not empty": "not null"}
OPERATOR_RE = re.compile(r"==|!=|<>|<=|>=|=|<|>|\b(?:not\s+in|in|not\s+contains|contains|starts\s*with|startswith|"
                         r"ends\s*with|endswith|is\s+not\s+null|is\s+null|is\s+not\s+empty|is\s+empty|not\s+null)\b",
                         re.I)
AGG_FUNCS = {"count": "count", "sum": "sum", "total": "sum", "mean": "mean", "avg": "mean", "average": "mean",
             "min": "min", "max": "max", "median": "median", "nunique": "nunique", "count_distinct": "nunique",
             "distinct": "nunique", "unique": "nunique", "std": "std", "stdev": "std", "stddev": "std"}
OP_LINE_RE = re.compile(r"^\s*(filter|where|select|columns|keep|sort\s+by|sort_by|sortby|sort|order\s+by|orderby|"
                        r"group\s+by|group_by|groupby|group|aggregate|agg|summarize|top|bottom|head|limit|first)\b"
                        r"[\s:]*(.*)$", re.I | re.S)
AGG_CALL_RE = re.compile(r"^\s*(\w+)\s*\(\s*(.*?)\s*\)\s*(?:as\s+(.+?))?\s*$", re.I)


def _try_column(name: Any, columns: Sequence[str]) -> Optional[str]:
    raw = _unquote(str(name)).strip("[]")
    if raw in columns:
        return raw
    for squash in (str.casefold, lambda s: re.sub(r"[\s_-]+", "", s.casefold())):
        table = {squash(c): c for c in columns}
        if squash(raw) in table:
            return table[squash(raw)]
    return None


def _column(name: Any, columns: Sequence[str]) -> str:
    found = _try_column(name, columns)
    if found is None:
        close = difflib.get_close_matches(str(name), list(columns), n=3)
        hint = f" Did you mean {', '.join(close)}?" if close else ""
        raise ToolError(f"Unknown column '{name}'.{hint} Columns: {', '.join(list(columns)[:30])}.")
    return found


def _parse_condition(text: str, columns: Sequence[str]) -> Tuple[str, str, Any]:
    matches = list(OPERATOR_RE.finditer(text))
    if not matches:
        raise ToolError(f"Could not read the condition '{text}'; write e.g. 'price > 10' or 'region in (N, S)'.")
    chosen = next((m for m in matches if _try_column(text[:m.start()].strip(), columns)), matches[0])
    column = _column(text[:chosen.start()].strip(), columns)
    operator = OPERATORS[re.sub(r"\s+", " ", chosen.group(0).lower()).replace("starts with", "startswith")
                         .replace("ends with", "endswith")]
    value: Any = text[chosen.end():].strip()
    value = _as_list(value) if operator in ("in", "not in") else _unquote(value)
    return column, operator, value


def _split_conditions(text: str, columns: Sequence[str]) -> List[str]:
    pieces = re.split(r"\s+and\s+", text, flags=re.I)
    merged: List[str] = []
    for piece in pieces:
        starts_condition = any(_try_column(piece[:m.start()].strip(), columns) for m in OPERATOR_RE.finditer(piece))
        if merged and not starts_condition:
            merged[-1] += " and " + piece
        else:
            merged.append(piece)
    return merged


@lru_cache(maxsize=4096)
def _coerce(value: str, family: str) -> Any:
    text = value.strip()
    if family == "number":
        kind, number, _, _ = _classify(text) if text else ("", None, (), "")
        return number if kind in ("integer", "float") else None
    if family == "bool":
        return {"true": True, "yes": True, "1": True, "false": False, "no": False, "0": False}.get(text.lower())
    for fmt in (ISO, *(_classify(text)[2] if text else ())):
        parsed = _parse_with(text, fmt)
        if parsed is not None:
            return parsed
    return None


def _compare(cell: Any, value: Any) -> Optional[int]:
    if cell is None or value is None:
        return None
    if isinstance(cell, (bool, int, float)) or isinstance(cell, date):
        family = "bool" if isinstance(cell, bool) else "number" if isinstance(cell, (int, float)) else "date"
        target = value if (family != "date" and isinstance(value, (int, float)) and not isinstance(value, bool)) \
            else _coerce(_text(value), family)
        if target is not None:
            a, b = cell, target
            if family == "date":
                if not isinstance(b, datetime) and isinstance(a, datetime):
                    a = a.date()
                a, b = _sort_key(a)[1], _sort_key(b)[1]
            return (a > b) - (a < b)
    a, b = _text(cell).casefold(), _text(value).casefold()
    return (a > b) - (a < b)


def _matches(cell: Any, operator: str, value: Any) -> bool:
    empty = cell is None or cell == ""
    if operator in ("is null", "not null"):
        return empty if operator == "is null" else not empty
    if operator in ("in", "not in"):
        hit = not empty and any(_compare(cell, item) == 0 for item in value)
        return hit if operator == "in" else not hit
    if operator in ("contains", "not contains", "startswith", "endswith"):
        text, needle = _text(cell).casefold(), _text(value).casefold()
        if operator == "startswith":
            return not empty and text.startswith(needle)
        if operator == "endswith":
            return not empty and text.endswith(needle)
        return (needle in text) == (operator == "contains")
    result = _compare(cell, value)
    if result is None:
        return operator == "!="
    return {"=": result == 0, "!=": result != 0, "<": result < 0, "<=": result <= 0, ">": result > 0,
            ">=": result >= 0}[operator]


def _parse_aggs(spec: Any) -> List[Tuple[str, Optional[str], str]]:
    """[(function, column or None for count(*), output name)]."""
    items: List[Any] = []
    if isinstance(spec, dict):
        for key, value in spec.items():
            if isinstance(value, str) and AGG_CALL_RE.match(value):
                items.append(f"{value} as {key}")
            else:
                items += [f"{func}({key})" for func in _as_list(value)]
    else:
        items = _as_list(spec) if not isinstance(spec, str) else [p for p in _split_outside_quotes(spec, ",")]
    out: List[Tuple[str, Optional[str], str]] = []
    for item in items:
        if isinstance(item, dict):
            func = str(item.get("func") or item.get("agg") or item.get("op") or item.get("function") or "")
            column = item.get("column") or item.get("col") or item.get("field")
            alias = item.get("as") or item.get("name") or item.get("alias")
            item = f"{func}({column or '*'})" + (f" as {alias}" if alias else "")
        text = str(item).strip()
        if not text:
            continue
        match = AGG_CALL_RE.match(text)
        if match:
            func, column, alias = match.group(1), match.group(2), match.group(3)
        else:
            word = re.match(r"^(\w+)(?:\s+(?:of\s+)?(.+))?$", text)
            if not word:
                raise ToolError(f"Could not read the aggregate '{text}'; write e.g. 'sum(sales)' or 'count(*)'.")
            func, column, alias = word.group(1), word.group(2) or "*", None
        name = AGG_FUNCS.get(func.lower())
        if not name:
            raise ToolError(f"Unknown aggregate '{func}'. Use count, sum, mean, min, max, median, nunique or std.")
        column = _unquote(column or "*")
        column = None if column in ("*", "") else column
        out.append((name, column, _unquote(alias) if alias else (name if column is None else f"{name}_{column}")))
    return out


def _parse_operations(value: Any) -> List[Dict[str, Any]]:
    value = _load_json(value)
    if value in (None, "", [], {}):
        return []
    items = value if isinstance(value, list) else [value]
    ops: List[Dict[str, Any]] = []
    for item in items:
        if isinstance(item, str):
            for part in _split_outside_quotes(item, ";\n|"):
                if part.strip():
                    ops.append(_text_op(part.strip()))
        elif isinstance(item, dict):
            ops.append(_dict_op(item))
        else:
            raise ToolError(f"Operation {item!r} is neither a dict nor text.")
    return ops


def _text_op(text: str) -> Dict[str, Any]:
    match = OP_LINE_RE.match(text)
    if not match:
        raise ToolError(f"Unknown operation '{text}'. Start each step with filter, select, sort, group_by, "
                        "aggregate or top; separate steps with ';'.")
    word, rest = re.sub(r"[\s_]+", " ", match.group(1).lower()), match.group(2).strip()
    if word in ("filter", "where"):
        return {"op": "filter", "conditions": [rest]}
    if word in ("select", "columns", "keep"):
        return {"op": "select", "columns": _as_list(rest)}
    if word in ("sort by", "sortby", "sort", "order by", "orderby"):
        return {"op": "sort", "keys": _sort_keys(re.sub(r"^by\s+", "", rest, flags=re.I))}
    if word in ("group by", "groupby", "group", "aggregate", "agg", "summarize"):
        rest = re.sub(r"^by\s+", "", rest, flags=re.I)
        if word in ("aggregate", "agg", "summarize"):
            return {"op": "group_by", "keys": [], "aggs": _parse_aggs(rest)}
        split = re.search(r":|\s+(?:agg(?:regate)?|with|compute)\s+|->|=>", rest)
        if not split:
            split = re.search(r"\b(?:" + "|".join(AGG_FUNCS) + r")\s*\(", rest, re.I)
            keys, aggs = (rest[:split.start()], rest[split.start():]) if split else (rest, "")
        else:
            keys, aggs = rest[:split.start()], rest[split.end():]
        return {"op": "group_by", "keys": _as_list(keys.strip().rstrip(",")), "aggs": _parse_aggs(aggs or "count")}
    number = re.match(r"^(\d+)\s*(?:rows?\s*)?(?:(?:by|on)\s+)?(.*?)\s*(asc|desc|ascending|descending)?$", rest, re.I)
    if not number:
        raise ToolError(f"Write '{word} N' or '{word} N by column', not '{text}'.")
    desc = word == "top" if not number.group(3) else number.group(3).lower().startswith("desc")
    return {"op": "top", "n": int(number.group(1)), "by": number.group(2) or None, "desc": desc}


def _sort_keys(spec: Any) -> List[Tuple[str, bool]]:
    keys: List[Tuple[str, bool]] = []
    for item in _as_list(spec) if not isinstance(spec, dict) else [spec]:
        if isinstance(item, dict):
            column = item.get("column") or item.get("by") or item.get("field") or item.get("col")
            order = str(item.get("order") or item.get("direction") or "")
            desc = order.lower().startswith("desc") or _as_bool(item.get("descending")) or \
                item.get("ascending") is False
            keys.append((str(column), desc))
            continue
        text = str(item).strip()
        desc = text.startswith("-")
        match = re.match(r"^(.*?)\s+(asc|desc|ascending|descending)$", text.lstrip("-"), re.I)
        if match:
            text, desc = match.group(1), match.group(2).lower().startswith("desc")
        keys.append((_unquote(text.lstrip("-")), desc))
    if not keys:
        raise ToolError("sort needs at least one column, e.g. 'sort price desc'.")
    return keys


def _dict_op(item: Dict[str, Any]) -> Dict[str, Any]:
    lower = {str(k).lower(): v for k, v in item.items()}
    name = str(lower.get("op") or lower.get("type") or lower.get("action") or "").lower()
    if name in OPERATORS:  # {'column': ..., 'op': '>', 'value': ...}
        lower["operator"], name = lower["op"], "filter"
    if name in ("filter", "where") or any(k in lower for k in ("filter", "where")) or "operator" in lower:
        spec = lower.get("filter", lower.get("where"))
        conditions: List[Any] = []
        for cond in (spec if isinstance(spec, list) else [spec] if spec is not None else [lower]):
            if isinstance(cond, str):
                conditions.append(cond)
            elif isinstance(cond, dict) and ("column" in cond or "col" in cond or "field" in cond):
                op = OPERATORS.get(str(cond.get("operator") or cond.get("op") or cond.get("cmp") or "=").lower())
                if not op:
                    raise ToolError(f"Unknown filter operator in {cond}.")
                value = cond.get("value", cond.get("values"))
                conditions.append((cond.get("column") or cond.get("col") or cond.get("field"), op,
                                   _as_list(value) if op in ("in", "not in") else value))
            elif isinstance(cond, dict):
                conditions += [(k, "in" if isinstance(v, list) else "=", v) for k, v in cond.items()]
        return {"op": "filter", "conditions": conditions}
    if name == "select" or "select" in lower:
        return {"op": "select", "columns": _as_list(lower.get("select") or lower.get("columns"))}
    if name in ("sort", "order", "order_by", "sort_by") or any(k in lower for k in ("sort", "sort_by", "order_by")):
        spec = lower.get("sort") or lower.get("sort_by") or lower.get("order_by") or lower.get("by") or \
            lower.get("columns") or lower.get("column")
        keys = _sort_keys(spec)
        if lower.get("descending") is not None or lower.get("ascending") is not None or lower.get("order"):
            desc = _as_bool(lower.get("descending")) or lower.get("ascending") is False or \
                str(lower.get("order", "")).lower().startswith("desc")
            keys = [(k, desc) for k, _ in keys]
        return {"op": "sort", "keys": keys}
    if name in ("group_by", "groupby", "group", "aggregate") or any(k in lower for k in ("group_by", "groupby")):
        keys = _as_list(lower.get("group_by") or lower.get("groupby") or lower.get("by") or lower.get("keys"))
        spec = next((lower[k] for k in ("aggregates", "aggregate", "aggs", "agg", "aggregations", "metrics")
                     if lower.get(k)), "count")
        return {"op": "group_by", "keys": keys, "aggs": _parse_aggs(spec)}
    for word in ("top", "bottom", "head", "limit", "first"):
        if name == word or word in lower:
            spec = lower.get(word, lower.get("n"))
            if isinstance(spec, dict):
                lower.update({k.lower(): v for k, v in spec.items()})
                spec = lower.get("n")
            order = str(lower.get("order", "")).lower()
            desc = word == "top" if not order else order.startswith("desc")
            return {"op": "top", "n": _as_int(spec, 10, 1, 100_000), "by": lower.get("by"), "desc": desc}
    raise ToolError(f"Unknown operation {item}. Use filter, select, sort, group_by or top.")


def _apply(columns: List[str], rows: List[Dict[str, Any]], ops: List[Dict[str, Any]]
           ) -> Tuple[List[str], List[Dict[str, Any]], List[str]]:
    steps: List[str] = []
    for op in ops:
        kind = op["op"]
        if kind == "filter":
            conditions: List[Tuple[str, str, Any]] = []
            for cond in op["conditions"]:
                if isinstance(cond, str):
                    conditions += [_parse_condition(c, columns) for c in _split_conditions(cond, columns)]
                else:
                    conditions.append((_column(cond[0], columns), cond[1], cond[2]))
            rows = [r for r in rows if all(_matches(r.get(c), o, v) for c, o, v in conditions)]
            label = " and ".join(f"{c} {o} {v if not isinstance(v, list) else list(v)}".rstrip()
                                 for c, o, v in conditions)
            steps.append(f"filter {label} -> {len(rows)} rows")
        elif kind == "select":
            chosen = [_column(c, columns) for c in op["columns"]]
            if not chosen:
                raise ToolError("select needs column names.")
            columns, rows = chosen, [{c: r.get(c) for c in chosen} for r in rows]
            steps.append(f"select {', '.join(chosen)}")
        elif kind == "sort":
            keys = [(_column(c, columns), desc) for c, desc in op["keys"]]
            rows = _sorted(rows, keys)
            steps.append("sort " + ", ".join(f"{c} {'desc' if d else 'asc'}" for c, d in keys))
        elif kind == "group_by":
            columns, rows = _group(columns, rows, op["keys"], op["aggs"])
            steps.append(f"group_by {', '.join(columns[:len(op['keys'])]) or '(all rows)'}: "
                         f"{', '.join(columns[len(op['keys']):])} -> {len(rows)} rows")
        elif kind == "top":
            by = _column(op["by"], columns) if op.get("by") else None
            if by:
                rows = _sorted(rows, [(by, op["desc"])])
            rows = rows[:op["n"]]
            steps.append(f"top {op['n']}" + (f" by {by} {'desc' if op['desc'] else 'asc'}" if by else "") +
                         f" -> {len(rows)} rows")
    return columns, rows, steps


def _sorted(rows: List[Dict[str, Any]], keys: List[Tuple[str, bool]]) -> List[Dict[str, Any]]:
    for column, desc in reversed(keys):
        present = [r for r in rows if r.get(column) is not None]
        missing = [r for r in rows if r.get(column) is None]
        present.sort(key=lambda r, c=column: _sort_key(r[c]), reverse=desc)
        rows = present + missing
    return rows


def _aggregate(func: str, values: List[Any]) -> Any:
    present = [v for v in values if v is not None and v != ""]
    if func == "count":
        return len(present)
    if func == "nunique":
        return len(set(present))
    if func in ("min", "max"):
        return (min if func == "min" else max)(present, key=_sort_key) if present else None
    nums = [v for v in present if isinstance(v, (int, float)) and not isinstance(v, bool)]
    if not nums:
        return None
    if func == "sum":
        return sum(nums)
    if func == "mean":
        return statistics.fmean(nums)
    if func == "median":
        return statistics.median(nums)
    return statistics.stdev(nums) if len(nums) > 1 else 0.0


def _group(columns: List[str], rows: List[Dict[str, Any]], keys: List[Any],
           aggs: List[Tuple[str, Optional[str], str]]) -> Tuple[List[str], List[Dict[str, Any]]]:
    keys = [_column(k, columns) for k in keys]
    aggs = [(f, _column(c, columns) if c else None, n) for f, c, n in aggs] or [("count", None, "count")]
    groups: Dict[Tuple[Any, ...], List[Dict[str, Any]]] = {}
    for row in rows:
        groups.setdefault(tuple(row.get(k) for k in keys), []).append(row)
    ordered = sorted(groups.items(), key=lambda kv: tuple((v is None, _sort_key(v) if v is not None else (0, 0))
                                                          for v in kv[0]))
    out_columns = keys + [n for _, _, n in aggs]
    out: List[Dict[str, Any]] = []
    for key, members in ordered:
        record = dict(zip(keys, key, strict=True))
        for func, column, name in aggs:
            record[name] = len(members) if column is None and func == "count" else \
                _aggregate(func, [m.get(column) for m in members] if column else [1] * len(members))
        out.append(record)
    return out_columns, out


def _markdown(columns: List[str], rows: List[Dict[str, Any]], max_rows: int, max_cols: int = 12) -> str:
    cols = columns[:max_cols]

    def cell(value: Any) -> str:
        return clip(_text(value).replace("|", "\\|").replace("\n", " ").replace("\r", " "), 40)

    numeric = [all(isinstance(r.get(c), (int, float)) for r in rows[:max_rows] if r.get(c) is not None) for c in cols]
    lines = ["| " + " | ".join(cell(c) for c in cols) + " |",
             "| " + " | ".join("---:" if n else "---" for n in numeric) + " |"]
    lines += ["| " + " | ".join(cell(r.get(c)) for c in cols) + " |" for r in rows[:max_rows]]
    extra = []
    if len(rows) > max_rows:
        extra.append(f"{max_rows} of {len(rows)} rows shown")
    if len(columns) > max_cols:
        extra.append(f"{max_cols} of {len(columns)} columns shown")
    return "\n".join(lines) + (f"\n\n({'; '.join(extra)})" if extra else "")


# --------------------------------------------------------------------------- #
# CSV_Analyzer_Tool
# --------------------------------------------------------------------------- #
class CSV_Analyzer_Tool(BaseTool):
    tool_category = "Data"
    load_with_all = False

    def __init__(self) -> None:
        super().__init__(
            tool_name="CSV_Analyzer_Tool",
            tool_description=(
                "Profiles and queries CSV/TSV text (up to 5 MB) or a public CSV URL with exact computation, no LLM: "
                "detects delimiter and header, infers column types (integer, float, boolean, date/datetime with "
                "format, string), counts missing and unique values, summarizes numbers (min, max, mean, median, "
                "std) and top categories, and flags data-quality issues (mixed types, duplicate rows, stray "
                "whitespace, inconsistent date formats, outliers, ragged rows). Optional operations filter, "
                "select, sort, group/aggregate and take the top N, returning a Markdown table and JSON rows. "
                "To plot the result pass its rows to Chart_Generator_Tool."),
            tool_version="1.0.0",
            input_types={
                "csv_text": "str - The CSV/TSV text, header row first (up to 5 MB). Either this or url.",
                "url": "str - Public http(s) URL of a CSV/TSV file to analyze instead (first 5 MB).",
                "operations": "list|str - Steps applied in order. Text, separated by ';': 'filter region = North "
                              "and units > 5; group_by region: sum(units), mean(price); sort sum_units desc; top 3'. "
                              "Or dicts: [{'filter': 'price > 10'}, {'select': ['name', 'price']}, {'sort': "
                              "'price desc'}, {'group_by': ['region'], 'aggregates': {'units': 'sum'}}, {'top': 5, "
                              "'by': 'units'}]. Filter operators: = != < <= > >= contains startswith endswith in "
                              "'not in' 'is null' 'not null'. Aggregates: count sum mean min max median nunique std.",
                "delimiter": "str - 'auto' (default), ',', ';', 'tab' or '|'.",
                "has_header": "bool|str - 'auto' (default), true or false.",
                "columns": "list - Profile only these columns (default: all, at most 40).",
                "max_rows": "int - Rows in the Markdown preview (default 20, at most 20).",
                "profile": "bool - Include the column profile and issues (default true); false returns only the "
                           "table/operation result.",
            },
            output_type=("dict - {'format': {delimiter, has_header, rows, columns}, 'columns': [per-column type, "
                         "missing, unique, stats, top_values], 'issues': [...], 'operations': [step -> rows], "
                         "'result_rows': n, 'preview_markdown': table, 'rows': JSON rows (at most 50)}; "
                         "{'error': ...} on failure."),
            demo_commands=[
                {"command": 'execution = tool.execute(csv_text="date,region,units,price\\n2026-01-03,North,12,9.99'
                            '\\n2026-01-04,South,3,24.50\\n2026-01-05,North,7,9.99")',
                 "description": "Profile a small sales table: types, stats, issues."},
                {"command": 'execution = tool.execute(csv_text=sales_csv, operations="filter units >= 5; group_by '
                            'region: sum(units), mean(price); sort sum_units desc")',
                 "description": "Total units and mean price per region for orders of 5+ units."},
                {"command": "execution = tool.execute(url='https://example.org/data/population.csv', operations=["
                            "{'filter': 'year = 2020'}, {'top': 10, 'by': 'population'}], profile=False)",
                 "description": "Top 10 rows of a public CSV by a column."},
            ],
            user_metadata={
                "limitation": "At most 5 MB / 200,000 rows. Types are inferred by pattern: dates like 03/04/2026 "
                              "are ambiguous (the profile says which order was assumed). No joins, pivots or "
                              "computed columns. String comparisons ignore case. Row numbers count data rows from "
                              "1, header excluded.",
                "best_practice": "Profile first (no operations) to learn exact column names and types, then query. "
                                 "Group_by output columns are named like sum_units or count; use 'as' to rename "
                                 "('sum(units) as total'). Use profile=false for compact query results.",
            },
        )

    def execute(self, csv_text: str = "", url: str = "", operations: Any = None, delimiter: str = "auto",
                has_header: Any = "auto", columns: Any = None, max_rows: int = 20,
                profile: Any = True) -> Dict[str, Any]:
        text, source, notes = (csv_text or ""), "csv_text", []
        try:
            if not text.strip() and (url or "").strip():
                fetched = fetch_public_url(url.strip(), max_bytes=MAX_CSV_BYTES)
                if fetched.status != 200:
                    return error_result(f"The URL answered HTTP {fetched.status}.")
                text, source = fetched.text(), fetched.url
                if fetched.truncated:
                    text = text[: text.rfind("\n")]
                    notes.append("Only the first 5 MB of the file were read.")
            if not text.strip():
                return error_result("Give the CSV text in csv_text (header row first), or a public CSV url.")
            if len(text) > MAX_CSV_BYTES or len(text.encode("utf-8")) > MAX_CSV_BYTES:
                return error_result("The CSV text is over 5 MB; pass a smaller extract or filter it first.")
            header_flag = None if str(has_header).strip().lower() in ("auto", "", "none") else _as_bool(has_header)
            table = _read_table(text, _delimiter_arg(delimiter), header_flag)
            ops = _parse_operations(operations)
            names, raw_rows = table["columns"], table["rows"]
            wanted = [_column(c, names) for c in _as_list(columns)]
        except ToolError as exc:
            return error_result(str(exc))
        want_profile = _as_bool(profile, True)
        max_rows = _as_int(max_rows, 20, 1, 20)
        targets = set(wanted or names[:40])
        if want_profile and not wanted and len(names) > 40:
            notes.append(f"Profiled the first 40 of {len(names)} columns; pass columns=[...] for others.")
        if table["truncated"]:
            notes.append(f"Only the first {MAX_CSV_ROWS:,} rows were read.")
        if table["columns_cut"]:
            notes.append(f"Only the first {MAX_CSV_COLUMNS:,} of {len(names) + table['columns_cut']:,} columns were "
                         "read.")
        issues: List[Dict[str, Any]] = []
        if table["duplicate_headers"]:
            issues.append({"issue": "duplicate_header", "detail": "renamed with _2, _3: " +
                           ", ".join(sorted(set(table["duplicate_headers"])))})
        if table["ragged"]:
            issues.append({"issue": "ragged_rows", "count": len(table["ragged"]), "detail": (
                f"rows with a different number of fields than the {len(names)} columns (padded or cut)"),
                "examples": table["ragged"][:5]})
        seen: Dict[Tuple[str, ...], int] = {}
        duplicates: List[List[int]] = []
        for i, row in enumerate(raw_rows):
            key = tuple(row)
            if key in seen:
                duplicates.append([i + 1, seen[key]])
            else:
                seen[key] = i + 1
        if duplicates:
            issues.append({"issue": "duplicate_rows", "count": len(duplicates),
                           "detail": "rows identical to an earlier row ([row, first seen at])",
                           "examples": duplicates[:5]})
        infos: List[_Column] = []
        profiles: List[Dict[str, Any]] = []
        for j, name in enumerate(names):
            col, prof, col_issues = _profile_column(name, [r[j] for r in raw_rows], want_profile and name in targets)
            infos.append(col)
            if prof:
                profiles.append(prof)
                issues += col_issues
        needed = raw_rows if ops else raw_rows[:max_rows]
        rows = [{c.name: c.convert(r[j]) for j, c in enumerate(infos)} for r in needed]
        out_columns, steps = names, []
        if ops:
            try:
                out_columns, rows, steps = _apply(names, rows, ops)
            except ToolError as exc:
                return error_result(str(exc), columns=names)
        result: Dict[str, Any] = {
            "source": source,
            "format": {"delimiter": DELIMITER_NAMES.get(table["delimiter"], table["delimiter"]),
                       "has_header": table["has_header"], "rows": len(raw_rows), "columns": len(names)}}
        if want_profile:
            result["columns"] = profiles
            result["issues"] = issues[:30]
        if ops:
            result["operations"] = steps
            result["result_rows"] = len(rows)
            result["result_columns"] = out_columns
        json_rows = [{c: _json_value(r.get(c)) for c in out_columns} for r in rows[:50]]
        result["preview_markdown"] = _markdown(out_columns, rows, max_rows)
        result["rows"] = json_rows
        if notes:
            result["notes"] = notes
        for keep in (20, 10, 5, 0):  # stay within the output budget
            if _fits(result):
                break
            result["rows"] = json_rows[:keep]
        shrink_steps = [lambda: [p.pop("examples", None) for p in result.get("issues", [])],
                        lambda: [p.pop(k, None) for p in result.get("columns", []) for k in ("examples", "null_markers")],
                        lambda: result.__setitem__("preview_markdown", _markdown(out_columns, rows, 8, 8)),
                        lambda: result.__setitem__("issues", result.get("issues", [])[:10]),
                        lambda: [p.pop("top_values", None) for p in result.get("columns", [])[10:]]]
        for step in shrink_steps:
            if _fits(result):
                break
            step()
        while not _fits(result) and len(result.get("columns", [])) > 5:
            result["columns"] = result["columns"][: len(result["columns"]) * 2 // 3]
            result["notes"] = notes + ["Column profiles were cut to fit; pass columns=[...] to see others."]
        if len(result.get("rows", [])) < len(json_rows):
            result.setdefault("notes", []).append(f"'rows' holds {len(result['rows'])} rows to fit the output size.")
        return result


# --------------------------------------------------------------------------- #
# Chart_Generator_Tool
# --------------------------------------------------------------------------- #
CHART_TYPES = ("bar", "horizontal_bar", "grouped_bar", "stacked_bar", "line", "area", "scatter", "pie", "donut",
               "histogram")
CHART_ALIASES = {"column": "bar", "vertical_bar": "bar", "barh": "horizontal_bar", "hbar": "horizontal_bar",
                 "horizontal": "horizontal_bar", "grouped": "grouped_bar", "clustered_bar": "grouped_bar",
                 "stacked": "stacked_bar", "stacked_column": "stacked_bar", "lines": "line", "time_series": "line",
                 "timeseries": "line", "stacked_area": "area", "point": "scatter", "points": "scatter",
                 "dot": "scatter", "doughnut": "donut", "ring": "donut", "hist": "histogram",
                 "distribution": "histogram"}
MAX_POINTS = 5000
VEGA_LITE_SCHEMA = "https://vega.github.io/schema/vega-lite/v5.json"
# Categorical slots in a fixed, colour-vision-checked order; text and grid in neutral inks.
PALETTE = ["#257de0", "#f47230", "#00b894", "#f2a600", "#ee7fac", "#008a17", "#6a4ce2", "#ec4647"]
THEME = {"background": "#ffffff", "font": "Helvetica, Arial, sans-serif", "view": {"stroke": None},
         "range": {"category": PALETTE},
         "axis": {"labelColor": "#666666", "titleColor": "#191919", "gridColor": "#ececec", "domainColor": "#cccccc",
                  "tickColor": "#cccccc", "titleFontWeight": "normal", "labelFontSize": 11, "titleFontSize": 12},
         "legend": {"labelColor": "#191919", "titleColor": "#191919", "titleFontWeight": "normal"},
         "title": {"color": "#191919", "fontSize": 15, "anchor": "start"},
         "bar": {"color": PALETTE[0]}, "line": {"color": PALETTE[0]}, "area": {"color": PALETTE[0]},
         "circle": {"color": PALETTE[0]}}


def _field_ref(name: str) -> str:
    """Vega-Lite reads dots and brackets in field names as nesting; escape them."""
    return re.sub(r"([.\[\]])", r"\\\1", name)


def _records_from(data: Any) -> Tuple[List[Dict[str, Any]], Optional[str]]:
    """Records from the accepted data shapes, and a series field name when the shape implies one."""
    data = _load_json(data)
    if isinstance(data, str):
        if not data.strip():
            raise ToolError("data is empty.")
        table = _read_table(data, None, None)
        return [dict(zip(table["columns"], r, strict=True)) for r in table["rows"]], None
    if isinstance(data, dict):
        lower = {str(k).lower(): v for k, v in data.items()}
        for key in ("rows", "records", "items", "data"):
            if isinstance(lower.get(key), list) and lower[key] and isinstance(lower[key][0], dict):
                return _records_from(lower[key])
        labels = next((lower[k] for k in ("labels", "categories", "x") if isinstance(lower.get(k), list)), None)
        if labels is not None:
            series = next((lower[k] for k in ("series", "datasets") if lower.get(k)), None)
            values = next((lower[k] for k in ("values", "data", "y") if k in lower), None)
            if series is None and isinstance(values, dict):
                series = values
            if series is None and isinstance(values, list) and values and all(isinstance(v, list) for v in values):
                series = {f"series {i + 1}": v for i, v in enumerate(values)}
            if series is not None:
                if isinstance(series, list):
                    series = {str(s.get("name") or s.get("label") or f"series {i + 1}"):
                              s.get("values", s.get("data", [])) for i, s in enumerate(series) if isinstance(s, dict)}
                records = [{"label": label, "series": str(name), "value": vals[i] if i < len(vals) else None}
                           for name, vals in series.items() for i, label in enumerate(labels)]
                return records, "series"
            if not isinstance(values, list) or len(values) != len(labels):
                raise ToolError("'labels' and 'values' must be lists of the same length.")
            return [{"label": label, "value": v} for label, v in zip(labels, values, strict=True)], None
        lists = [v for v in data.values() if isinstance(v, list)]
        if lists and len(lists) == len(data) and len({len(v) for v in lists}) == 1:
            keys = list(data)
            return [{k: data[k][i] for k in keys} for i in range(len(lists[0]))], None
        if data and all(isinstance(v, (int, float)) and not isinstance(v, bool) for v in data.values()):
            return [{"label": k, "value": v} for k, v in data.items()], None
        raise ToolError("Unsupported data dict; use records, {'labels': [...], 'values': [...]} or "
                        "{'labels': [...], 'series': {name: [...]}}.")
    if isinstance(data, list) and data:
        if all(isinstance(r, dict) for r in data):
            return [{str(k): (json.dumps(v) if isinstance(v, (dict, list)) else v) for k, v in r.items()}
                    for r in data], None
        if all(isinstance(r, (list, tuple)) for r in data):
            first = [str(c) for c in data[0]]
            header = all(isinstance(c, str) for c in data[0]) and _detect_header(
                [first] + [[_text(c) for c in r] for r in data[1:]])
            body = data[1:] if header else data
            width = max(len(r) for r in body) if body else len(first)
            names = first if header else (["label", "value"] if width == 2 else [f"col{i + 1}" for i in range(width)])
            return [{names[i]: r[i] for i in range(min(len(r), len(names)))} for r in body], None
        if all(isinstance(v, (int, float, str)) and not isinstance(v, bool) for v in data):
            return [{"index": i + 1, "value": v} for i, v in enumerate(data)], None
    raise ToolError("Give data as a non-empty list of records, CSV text, or {'labels': [...], 'values': [...]}.")


def _typed(records: List[Dict[str, Any]]) -> Tuple[List[Dict[str, Any]], List[str], Dict[str, str]]:
    """Records with numbers as numbers and dates as ISO strings, the fields, and each field's Vega-Lite type."""
    fields: List[str] = []
    for record in records:
        fields += [k for k in record if k not in fields]
    kinds: Dict[str, str] = {}
    for field in fields:
        raw = ["" if r.get(field) is None else _text(r.get(field)) if not isinstance(r.get(field), str)
               else r[field] for r in records]
        col, _, _ = _profile_column(field, raw, stats=False)
        kinds[field] = {"integer": "quantitative", "float": "quantitative", "date": "temporal",
                        "datetime": "temporal"}.get(col.type, "nominal")
        for record, text in zip(records, raw, strict=True):
            value = col.convert(text) if kinds[field] != "nominal" else record.get(field)
            record[field] = _json_value(value) if not isinstance(value, float) else value
    return records, fields, kinds


class Chart_Generator_Tool(BaseTool):
    tool_category = "Data"
    load_with_all = False

    def __init__(self) -> None:
        super().__init__(
            tool_name="Chart_Generator_Tool",
            tool_description=(
                "Makes a chart image (SVG, or PNG) from data: bar, horizontal_bar, grouped_bar, stacked_bar, line, "
                "area, scatter, pie, donut or histogram. Builds a Vega-Lite v5 spec deterministically (no LLM) "
                "from records, CSV text or {'labels': [...], 'values': [...]} / several series, or renders a full "
                "Vega-Lite spec you give, with the public Kroki renderer. Returns the image path and the spec. "
                "For flowcharts and architecture diagrams use Diagram_Generator_Tool; to compute the numbers "
                "first use CSV_Analyzer_Tool."),
            tool_version="1.0.0",
            input_types={
                "data": "list|dict|str - Records [{'month': 'Jan', 'sales': 120}, ...], CSV text, {'labels': [...], "
                        "'values': [...]}, {'labels': [...], 'series': {'2025': [...], '2026': [...]}} or "
                        "{'A': 3, 'B': 5}. At most 5,000 points.",
                "chart_type": "str - bar (default), horizontal_bar, grouped_bar, stacked_bar, line, area, scatter, "
                              "pie, donut or histogram.",
                "x": "str - Field for the x axis (categories, dates or numbers); slice labels for pie/donut. "
                     "Inferred if omitted.",
                "y": "str|list - Numeric field(s) for the y axis or slice sizes; several fields become one series "
                     "each. Inferred if omitted; a bar chart of categories only counts rows.",
                "color": "str - Field that splits the data into series (grouped/stacked bars, lines, scatter).",
                "title": "str - Chart title.",
                "x_label": "str - x axis title (default: the field name).",
                "y_label": "str - y axis title (default: the field name).",
                "spec": "dict|str - A complete Vega-Lite v5 spec to render as is (inline data.values); data, if "
                        "given too, replaces its data.",
                "aggregate": "str - Combine rows sharing an x value: sum, mean, median, min, max or count "
                             "(default: sum when x values repeat).",
                "sort": "str - Bar order: 'none' (data order, default), 'descending' or 'ascending' by value, or "
                        "'x' by label.",
                "bins": "int - Histogram bins (default 20).",
                "width": "int - Plot width in pixels (default 640).",
                "height": "int - Plot height in pixels (default 360).",
                "image_format": "str - 'svg' (default) or 'png'.",
            },
            output_type=("dict - {'image': file path, 'files': [path], 'spec': Vega-Lite spec, 'spec_file': path, "
                         "'chart_type', 'encoding': {x, y, color}, 'points', 'notes'}; if rendering fails, "
                         "{'error': ..., 'spec': ..., 'spec_file': ...}."),
            demo_commands=[
                {"command": "execution = tool.execute(data=[{'month': 'Jan', 'sales': 120}, {'month': 'Feb', "
                            "'sales': 135}, {'month': 'Mar', 'sales': 160}], chart_type='bar', title='Sales')",
                 "description": "A bar chart from records."},
                {"command": "execution = tool.execute(data={'labels': ['Q1', 'Q2', 'Q3'], 'series': {'2025': "
                            "[10, 12, 9], '2026': [11, 15, 14]}}, chart_type='grouped_bar', y_label='Revenue (M$)')",
                 "description": "Grouped bars for two years."},
                {"command": "execution = tool.execute(data='date,temp\\n2026-01-01,3.1\\n2026-01-02,4.5\\n"
                            "2026-01-03,2.2', chart_type='line')",
                 "description": "A line chart over dates from CSV text."},
            ],
            user_metadata={
                "limitation": "Renders with the public Kroki service (TOOLER_KROKI_URL can point elsewhere); if it "
                              "is unreachable, only the spec is returned. One y scale per chart (no dual axes). "
                              "Colours repeat after 8 series; pie/donut fold slices beyond 7 into 'Other'.",
                "best_practice": "Aggregate first with CSV_Analyzer_Tool and pass its 'rows' as data. Name x, y "
                                 "and color explicitly when the data has several numeric or text fields.",
            },
        )

    def execute(self, data: Any = None, chart_type: str = "bar", x: str = "", y: Any = None, color: str = "",
                title: str = "", x_label: str = "", y_label: str = "", spec: Any = None, aggregate: str = "",
                sort: str = "", bins: int = 20, width: int = 640, height: int = 360,
                image_format: str = "svg") -> Dict[str, Any]:
        notes: List[str] = []
        fmt = (image_format or "svg").strip().lower().lstrip(".")
        if fmt not in ("svg", "png"):
            return error_result("image_format must be 'svg' or 'png'.")
        try:
            records: List[Dict[str, Any]] = []
            if data not in (None, "", [], {}):
                records, series_field = _records_from(data)
                if len(records) > MAX_POINTS:
                    notes.append(f"Only the first {MAX_POINTS:,} of {len(records):,} data points were used.")
                    records = records[:MAX_POINTS]
            if spec not in (None, "", {}):
                built, encoding, kind = self._given_spec(spec, records), {}, "custom"
            else:
                if not records:
                    return error_result("Give data (records, CSV text or {'labels': [...], 'values': [...]}) or "
                                        "a full Vega-Lite spec.")
                kind = re.sub(r"[\s-]+", "_", (chart_type or "bar").strip().lower()).replace("_chart", "")
                kind = CHART_ALIASES.get(kind, kind)
                if kind not in CHART_TYPES:
                    return error_result(f"Unknown chart_type '{chart_type}'. Use one of: {', '.join(CHART_TYPES)}.")
                records, fields, kinds = _typed(records)
                if series_field and not color and not y:
                    color = series_field
                built, encoding, kind = _build_spec(
                    records, fields, kinds, kind, x, _as_list(y), color, notes,
                    {"title": title, "x_label": x_label, "y_label": y_label, "aggregate": aggregate, "sort": sort,
                     "bins": _as_int(bins, 20, 2, 200), "width": _as_int(width, 640, 100, 2000),
                     "height": _as_int(height, 360, 100, 2000), "height_given": height not in (None, "", 360)})
        except ToolError as exc:
            return error_result(str(exc))
        spec_json = json.dumps(built, ensure_ascii=False, default=str)
        folder = self.ensure_output_dir()
        stem = title or (built.get("title", {}) or {}).get("text", "") if isinstance(built.get("title"), dict) \
            else title or str(built.get("title") or f"{kind}_chart")
        spec_file = _save(folder, stem or f"{kind}_chart", "vl.json", spec_json.encode("utf-8"))
        shown = built
        if len(spec_json) > 3500:
            shown = dict(built)
            values = (built.get("data") or {}).get("values") if isinstance(built.get("data"), dict) else None
            if isinstance(values, list):
                shown["data"] = {"values": values[:5]}
                notes.append(f"'spec' shows 5 of {len(values)} data rows; the full spec is in spec_file.")
            if len(json.dumps(shown, default=str)) > 5000:
                shown = {"note": "spec too large to show; see spec_file"}
        result: Dict[str, Any] = {"chart_type": kind, "encoding": encoding, "points": len(records) or None,
                                  "spec": shown, "spec_file": spec_file}
        image, error = self._render(spec_json, fmt)
        if image is None:
            result.update(error=f"Could not render the chart: {error}", notes=notes + [
                "The Vega-Lite spec is included so it can be fixed or rendered elsewhere (e.g. the Vega editor)."])
            return result
        path = _save(folder, stem or f"{kind}_chart", fmt, image)
        base = kroki_base()
        result.update(image=path, files=[path], format=fmt,
                      renderer="Kroki" if base == KROKI else f"Kroki ({base})")
        if notes:
            result["notes"] = notes
        return result

    @staticmethod
    def _given_spec(spec: Any, records: List[Dict[str, Any]]) -> Dict[str, Any]:
        spec = _load_json(spec)
        if not isinstance(spec, dict):
            raise ToolError("spec must be a Vega-Lite spec (a JSON object).")
        if len(json.dumps(spec, default=str)) > 2_000_000:
            raise ToolError("The spec is over 2 MB.")
        if not any(k in spec for k in ("mark", "layer", "hconcat", "vconcat", "concat", "facet", "repeat")):
            raise ToolError("The spec has no 'mark' (or layer/concat/facet/repeat); it is not a Vega-Lite spec.")
        spec = dict(spec)
        spec.setdefault("$schema", VEGA_LITE_SCHEMA)
        if records:
            spec["data"] = {"values": _typed(records)[0]}
        data = spec.get("data")
        if isinstance(data, dict) and "url" in data or '"url"' in json.dumps(spec.get("datasets", {})):
            raise ToolError("Data must be inline (data.values); URLs are not loaded.")
        if isinstance(data, dict) and len(data.get("values") or []) > MAX_POINTS:
            raise ToolError(f"The spec holds more than {MAX_POINTS:,} data points.")
        return spec

    @staticmethod
    def _render(spec_json: str, fmt: str) -> Tuple[Optional[bytes], str]:
        base = kroki_base()
        if not base:
            return None, "chart rendering is turned off on this server (TOOLER_KROKI_URL=off)"
        if fmt == "png":
            try:
                return render_kroki(base, "vegalite", spec_json, max(3.0, min(20.0, time_left(25.0) - 3))), ""
            except RenderError as exc:
                return None, ("Kroki rejected the spec: " if exc.syntax else "") + str(exc)
        try:
            svg = http_post(f"{base}/vegalite/svg", data=spec_json.encode("utf-8"),
                            headers={"Content-Type": "text/plain"}, timeout=20, as_json=False)
        except ToolError as exc:
            return None, str(exc)
        if "<svg" not in svg[:3000]:
            return None, "Kroki did not return an SVG image"
        return svg.encode("utf-8"), ""


def _build_spec(records: List[Dict[str, Any]], fields: List[str], kinds: Dict[str, str], kind: str, x: str,
                ys: List[Any], color: str, notes: List[str], opt: Dict[str, Any]
                ) -> Tuple[Dict[str, Any], Dict[str, Any], str]:
    def pick(name: Any, role: str) -> Optional[str]:
        if name in (None, ""):
            return None
        found = _try_column(name, fields)
        if not found:
            raise ToolError(f"Unknown {role} field '{name}'. Fields: {', '.join(fields[:30])}.")
        return found

    x_field, color_field = pick(x, "x"), pick(color, "color")
    y_fields = [pick(v, "y") for v in ys]
    quant = [f for f in fields if kinds[f] == "quantitative"]
    others = [f for f in fields if kinds[f] != "quantitative"]
    for field in y_fields:
        if kinds[field] != "quantitative":
            raise ToolError(f"The y field '{field}' is not numeric.")

    def distinct(field: str) -> int:
        return len({str(r.get(field)) for r in records})

    def auto_series(exclude: Sequence[Optional[str]], limit: int) -> Optional[str]:
        return next((f for f in others if f not in exclude and 1 < distinct(f) <= limit
                     and distinct(f) < len(records) / 2 + 1), None)

    fold: List[str] = []
    if kind == "histogram":
        field = x_field or (y_fields[0] if y_fields else None) or (quant[0] if quant else None)
        if not field or kinds[field] != "quantitative":
            raise ToolError("A histogram needs a numeric field (x).")
        encoding = {"x": {"field": _field_ref(field), "bin": {"maxbins": opt["bins"]}, "type": "quantitative",
                          "title": opt["x_label"] or field},
                    "y": {"aggregate": "count", "type": "quantitative", "title": opt["y_label"] or "Count"}}
        if color_field:
            encoding["color"] = {"field": _field_ref(color_field), "type": "nominal"}
        spec = _base_spec(records, opt, {"type": "bar", "tooltip": True}, encoding)
        return spec, {"x": field, "bins": opt["bins"], "color": color_field}, kind
    if kind == "scatter":
        x_field = x_field or next((q for q in quant if q not in y_fields), None)
        y_field = y_fields[0] if y_fields else next((q for q in quant if q != x_field), None)
        if not x_field or not y_field:
            raise ToolError("A scatter plot needs two numeric fields (x and y).")
        color_field = color_field or auto_series([x_field, y_field], 8)
    else:
        if len(y_fields) > 1:
            if color_field:
                raise ToolError("With several y fields the series come from their names; drop color.")
            if kind in ("pie", "donut"):
                raise ToolError("Pie and donut charts take one y field.")
            fold = y_fields
        if kind in ("line", "area"):
            x_field = x_field or next((f for f in fields if kinds[f] == "temporal"), None) or \
                (others[0] if others else quant[0] if quant else None)
            candidates = [q for q in quant if q != x_field]
            if not y_fields and not color_field and len(candidates) > 1:
                fold = candidates[:8]
            y_field = y_fields[0] if y_fields else (candidates[0] if candidates else None)
            color_field = color_field or (None if fold else auto_series([x_field], 12))
        else:
            x_field = x_field or (others[0] if others else fields[0])
            y_field = y_fields[0] if y_fields else next((q for q in quant if q != x_field), None)
            if kind in ("grouped_bar", "stacked_bar") and not color_field and not fold:
                color_field = next((f for f in others if f != x_field), None)
                if not color_field:
                    extra = [q for q in quant if q != x_field]
                    if len(extra) > 1:
                        fold = extra[:8]
                    else:
                        notes.append("No series field found; drawn as a plain bar chart.")
                        kind = "bar"
            if fold and kind == "bar":
                kind = "grouped_bar"
        if not y_field and kind in ("line", "area"):
            raise ToolError("A line or area chart needs a numeric y field.")
    if fold:
        names = set(fields)
        series_name = next(n for n in ("series", "series_", "__series") if n not in names)
        value_name = next(n for n in ("value", "value_", "__value") if n not in names)
        y_field, color_field = value_name, series_name
    if y_field and kinds.get(y_field, "quantitative") != "quantitative":
        raise ToolError(f"The y field '{y_field}' is not numeric.")
    agg = (opt["aggregate"] or "").strip().lower()
    agg = {"avg": "mean", "average": "mean", "total": "sum"}.get(agg, agg)
    if agg and agg not in ("sum", "mean", "median", "min", "max", "count"):
        raise ToolError("aggregate must be sum, mean, median, min, max or count.")
    if not agg and y_field and kind != "scatter" and not fold:
        keys = Counter((str(r.get(x_field)), str(r.get(color_field)) if color_field else "") for r in records)
        if keys and max(keys.values()) > 1:
            agg = "sum"
            notes.append(f"Several rows share an {x_field} value; their {y_field} values are summed "
                         "(pass aggregate='mean' to average them).")
    if kind in ("pie", "donut") and y_field:
        totals: Dict[str, float] = {}
        for r in records:
            value = r.get(y_field)
            if isinstance(value, (int, float)):
                key = _text(r.get(x_field))
                totals[key] = totals.get(key, 0) + value
        if len(totals) > 8:
            ranked = sorted(totals.items(), key=lambda kv: -kv[1])
            totals = dict(ranked[:7] + [("Other", sum(v for _, v in ranked[7:]))])
            notes.append(f"{len(ranked) - 7} smaller slices were folded into 'Other'.")
        records = [{x_field: k, y_field: v} for k, v in totals.items()]
        agg = ""
    y_title = opt["y_label"] or ((f"{agg} of {y_field}" if agg and agg != "sum" else y_field) if y_field else "Count")
    y_enc: Dict[str, Any] = {"field": _field_ref(y_field), "type": "quantitative", "title": y_title} if y_field \
        else {"aggregate": "count", "type": "quantitative", "title": opt["y_label"] or "Count"}
    if agg and y_field:
        y_enc["aggregate"] = agg
    if fold:
        y_enc["title"] = opt["y_label"] or None
    color_enc = {"field": _field_ref(color_field), "type": "nominal", "title": None if fold else color_field} \
        if color_field else None
    if color_field and len({str(r.get(color_field)) for r in records}) > 8 and not fold:
        notes.append(f"'{color_field}' has more than 8 values, so colours repeat; filter or group it first.")
    x_kind = kinds.get(x_field, "nominal")
    x_values = [r.get(x_field) for r in records]
    yearlike = x_kind == "quantitative" and all(isinstance(v, int) and 1800 <= v <= 2200 for v in x_values if v)
    sort_word = (opt["sort"] or "").strip().lower()
    horizontal = kind == "horizontal_bar"
    value_channel = "x" if horizontal else "y"
    if sort_word in ("desc", "descending", "-y", "value desc", "largest"):
        sort_spec: Any = f"-{value_channel}"
    elif sort_word in ("asc", "ascending", "y", "value", "smallest"):
        sort_spec = value_channel
    elif sort_word in ("x", "label", "labels", "alphabetical", "name", "category") or x_kind != "nominal":
        sort_spec = "ascending"
    else:
        sort_spec = None
    encoding: Dict[str, Any]
    if kind in ("pie", "donut"):
        radius = max(40, min(opt["width"], opt["height"]) // 2 - 30)
        size = (radius + 30) * 2
        share = f"datum[{json.dumps(y_field)}] / datum.__total"
        layers = [{"mark": {"type": "arc", "outerRadius": radius, "innerRadius": int(radius * 0.55)
                            if kind == "donut" else 0, "stroke": "#ffffff", "strokeWidth": 2, "tooltip": True}}]
        if len(records) <= 12:
            layers.append({"mark": {"type": "text", "radius": radius + 16, "fontSize": 11, "color": "#191919"},
                           "encoding": {"text": {"field": "__share", "type": "quantitative", "format": ".0%"}}})
        spec = _base_spec(records, dict(opt, width=size, height=size), None,
                          {"theta": {"field": _field_ref(y_field), "type": "quantitative", "stack": True},
                           "color": {"field": _field_ref(x_field), "type": "nominal", "sort": None,
                                     "title": opt["x_label"] or x_field}})
        spec.pop("mark")
        spec["transform"] = [{"joinaggregate": [{"op": "sum", "field": _field_ref(y_field), "as": "__total"}]},
                             {"calculate": share, "as": "__share"}]
        spec["layer"] = layers
        return spec, {"label": x_field, "value": y_field}, kind
    if kind in ("line", "area", "scatter"):
        if x_kind == "temporal":
            x_enc: Dict[str, Any] = {"field": _field_ref(x_field), "type": "temporal"}
        elif x_kind == "quantitative":
            x_enc = {"field": _field_ref(x_field), "type": "quantitative", "scale": {"zero": False}}
            if yearlike:
                x_enc["axis"] = {"format": "d"}
        else:
            x_enc = {"field": _field_ref(x_field), "type": "ordinal", "sort": None}
        x_enc["title"] = opt["x_label"] or x_field
        encoding = {"x": x_enc, "y": y_enc}
        if kind == "scatter":
            y_enc["scale"] = {"zero": False}
            mark: Dict[str, Any] = {"type": "circle", "size": 64, "opacity": 0.85, "stroke": "#ffffff",
                                    "strokeWidth": 1, "tooltip": True}
        elif kind == "line":
            per_series = len(records) / max(1, len({str(r.get(color_field)) for r in records}) if color_field
                                            else len(fold) or 1)
            mark = {"type": "line", "strokeWidth": 2, "tooltip": True}
            if per_series <= 40:
                mark["point"] = {"filled": True, "size": 50}
        else:
            mark = {"type": "area", "line": {"strokeWidth": 2}, "fillOpacity": 0.3, "tooltip": True} \
                if not color_field else {"type": "area", "opacity": 0.85, "tooltip": True}
    else:
        x_type = "nominal" if x_kind == "nominal" else "ordinal"
        labels = [_text(v) for v in dict.fromkeys(x_values)]
        cat_enc: Dict[str, Any] = {"field": _field_ref(x_field), "type": x_type, "sort": sort_spec,
                                   "title": opt["x_label"] or x_field}
        if not horizontal and sum(len(t) for t in labels) * 7 > opt["width"]:
            cat_enc["axis"] = {"labelAngle": -40, "labelLimit": 140}
        if horizontal:
            y_enc["title"] = opt["y_label"] or y_enc.get("title")
            encoding = {"y": dict(cat_enc, title=opt["y_label"] or x_field),
                        "x": dict(y_enc, title=opt["x_label"] or y_enc.get("title"))}
            if not opt["height_given"]:
                opt = dict(opt, height=min(2000, max(opt["height"], 24 * len(labels))))
        else:
            encoding = {"x": cat_enc, "y": y_enc}
            if len(labels) * (len({str(r.get(color_field)) for r in records}) if kind == "grouped_bar" and
                              color_field else 1) * 18 > opt["width"]:
                opt = dict(opt, width=min(2000, len(labels) * 24))
        mark = {"type": "bar", "tooltip": True}
        if color_field and kind != "grouped_bar":
            mark.update(stroke="#ffffff", strokeWidth=1.5)
        else:
            mark["cornerRadiusEnd"] = 4
        if kind == "grouped_bar" and color_field:
            encoding["xOffset"] = {"field": _field_ref(color_field), "type": "nominal"}
    if color_enc:
        encoding["color"] = color_enc
    spec = _base_spec(records, opt, mark, encoding)
    if fold:
        spec["transform"] = [{"fold": [_field_ref(f) for f in fold], "as": [color_field, y_field]}]
    summary = {"x": x_field, "y": fold or y_field or "count", "color": None if fold else color_field}
    if agg:
        summary["aggregate"] = agg
    return spec, summary, kind


def _base_spec(records: List[Dict[str, Any]], opt: Dict[str, Any], mark: Optional[Dict[str, Any]],
               encoding: Dict[str, Any]) -> Dict[str, Any]:
    spec: Dict[str, Any] = {"$schema": VEGA_LITE_SCHEMA}
    if opt.get("title"):
        spec["title"] = {"text": str(opt["title"])[:200]}
    spec.update(width=opt["width"], height=opt["height"], data={"values": records}, mark=mark, encoding=encoding,
                config=THEME)
    return spec


# --------------------------------------------------------------------------- #
# iCalendar helpers
# --------------------------------------------------------------------------- #
PRODID = "-//tooler-call//ICS_Calendar_Tool 1.0//EN"
DAY_CODES = ["MO", "TU", "WE", "TH", "FR", "SA", "SU"]
DAY_NAMES = dict(zip(DAY_CODES, ["Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday"],
                     strict=True))
DAY_WORDS = {"monday": "MO", "mon": "MO", "tuesday": "TU", "tues": "TU", "tue": "TU", "wednesday": "WE",
             "weds": "WE", "wed": "WE", "thursday": "TH", "thurs": "TH", "thur": "TH", "thu": "TH", "friday": "FR",
             "fri": "FR", "saturday": "SA", "sat": "SA", "sunday": "SU", "sun": "SU"}
DAY_RE = r"(monday|tuesday|wednesday|thursday|friday|saturday|sunday|mon|tues|tue|weds|wed|thurs|thur|thu|fri|sat|sun)s?"
ORDINAL_WORDS = {"first": 1, "1st": 1, "second": 2, "2nd": 2, "third": 3, "3rd": 3, "fourth": 4, "4th": 4,
                 "fifth": 5, "5th": 5, "last": -1, "second to last": -2, "second-to-last": -2, "penultimate": -2}
FREQ_UNITS = {"DAILY": "day", "WEEKLY": "week", "MONTHLY": "month", "YEARLY": "year", "HOURLY": "hour",
              "MINUTELY": "minute", "SECONDLY": "second"}
RRULE_KEYS = ("FREQ", "INTERVAL", "BYMONTH", "BYWEEKNO", "BYYEARDAY", "BYMONTHDAY", "BYDAY", "BYHOUR", "BYMINUTE",
              "BYSECOND", "BYSETPOS", "WKST", "COUNT", "UNTIL")
EMAIL_RE = re.compile(r"[^@\s<>\"]+@[^@\s<>\"]+\.[^@\s<>\"]+")
WINDOWS_ZONES = {"pacific standard time": "America/Los_Angeles", "mountain standard time": "America/Denver",
                 "central standard time": "America/Chicago", "eastern standard time": "America/New_York",
                 "gmt standard time": "Europe/London", "w. europe standard time": "Europe/Berlin",
                 "romance standard time": "Europe/Paris", "central europe standard time": "Europe/Budapest",
                 "india standard time": "Asia/Kolkata", "china standard time": "Asia/Shanghai",
                 "tokyo standard time": "Asia/Tokyo", "aus eastern standard time": "Australia/Sydney"}


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


def ics_escape(text: Any) -> str:
    text = str(text).replace("\\", "\\\\").replace(";", "\\;").replace(",", "\\,")
    return text.replace("\r\n", "\n").replace("\r", "\n").replace("\n", "\\n")


def ics_unescape(text: str) -> str:
    return re.sub(r"\\([\\;,nN])", lambda m: "\n" if m.group(1) in "nN" else m.group(1), text)


def fold_line(line: str) -> str:
    """Fold a content line into chunks of at most 75 octets (continuations start with a space)."""
    if len(line.encode("utf-8")) <= 75:
        return line
    parts, current, size, limit = [], [], 0, 75
    for ch in line:
        width = len(ch.encode("utf-8"))
        if size + width > limit:
            parts.append("".join(current))
            current, size, limit = [], 0, 74
        current.append(ch)
        size += width
    parts.append("".join(current))
    return "\r\n ".join(parts)


def _param(value: Any) -> str:
    text = re.sub(r'[\r\n"]', "", str(value)).strip()
    return f'"{text}"' if re.search(r"[;:,]", text) else text


def _ordinal(n: int) -> str:
    suffix = "th" if 10 <= abs(n) % 100 <= 20 else {1: "st", 2: "nd", 3: "rd"}.get(abs(n) % 10, "th")
    return f"{n}{suffix}"


def _ordinal_word(n: int) -> str:
    return {1: "first", 2: "second", 3: "third", 4: "fourth", 5: "fifth", -1: "last", -2: "second to last"}.get(
        n, _ordinal(n) if n > 0 else f"{_ordinal(-n)} to last")


def _join(items: Sequence[str]) -> str:
    return items[0] if len(items) == 1 else ", ".join(items[:-1]) + " and " + items[-1]


def _human_date(value: Any) -> str:
    if isinstance(value, datetime):
        text = f"{value.day} {value.strftime('%B %Y')}"
        return text if value.time() == dtime(23, 59, 59) else f"{text} {value.strftime('%H:%M')}"
    return f"{value.day} {value.strftime('%B %Y')}"


def _parse_when(value: Any) -> Tuple[Any, bool]:
    """(date or datetime, has_time) from ISO-like text."""
    if isinstance(value, datetime):
        return value, True
    if isinstance(value, date):
        return value, False
    text = str(value).strip()
    try:
        if re.fullmatch(r"\d{8}", text):
            return datetime.strptime(text, "%Y%m%d").date(), False
        compact = re.fullmatch(r"(\d{8}T\d{6})(Z?)", text, re.I)
        if compact:
            moment = datetime.strptime(compact.group(1).upper(), "%Y%m%dT%H%M%S")
            return (moment.replace(tzinfo=timezone.utc) if compact.group(2) else moment), True
        if re.fullmatch(r"\d{4}-\d{1,2}-\d{1,2}", text):
            return datetime.strptime(text, "%Y-%m-%d").date(), False
        ampm = re.fullmatch(r"(\d{4}-\d{1,2}-\d{1,2})[ T](\d{1,2})(?::(\d{2}))?\s*([ap])\.?m\.?", text, re.I)
        if ampm:
            hour = int(ampm.group(2)) % 12 + (12 if ampm.group(4).lower() == "p" else 0)
            day = datetime.strptime(ampm.group(1), "%Y-%m-%d")
            return day.replace(hour=hour, minute=int(ampm.group(3) or 0)), True
        return datetime.fromisoformat(_iso_normalize(text)), True
    except ValueError:
        raise ToolError(f"Could not read the date/time '{text}'; use ISO format like '2027-01-10 14:00' or "
                        "'2027-01-10' for an all-day event.") from None


ISO_DURATION_RE = re.compile(r"([+-])?P(?:(\d+)W)?(?:(\d+)D)?(?:T(?:(\d+)H)?(?:(\d+)M)?(?:(\d+)S)?)?", re.I)


def _iso_duration(text: str) -> Optional[timedelta]:
    match = ISO_DURATION_RE.fullmatch(text.strip())
    if not match or not any(match.groups()[1:]):
        return None
    weeks, days, hours, minutes, seconds = (int(g or 0) for g in match.groups()[1:])
    delta = timedelta(weeks=weeks, days=days, hours=hours, minutes=minutes, seconds=seconds)
    return -delta if match.group(1) == "-" else delta


def _parse_duration(value: Any) -> timedelta:
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return timedelta(minutes=float(value))
    text = str(value).strip().lower()
    if re.fullmatch(r"\d+(?:\.\d+)?", text):
        return timedelta(minutes=float(text))
    iso = _iso_duration(text.upper())
    if iso is not None:
        return iso
    clock = re.fullmatch(r"(\d+):(\d{2})", text)
    if clock:
        return timedelta(hours=int(clock.group(1)), minutes=int(clock.group(2)))
    units = {"w": "weeks", "d": "days", "h": "hours", "hr": "hours", "m": "minutes", "min": "minutes",
             "s": "seconds", "sec": "seconds"}
    total = timedelta()
    pattern = re.compile(r"(\d+(?:\.\d+)?)\s*(weeks?|w|days?|d|hours?|hrs?|h|minutes?|mins?|m|seconds?|secs?|s)\b")
    for amount, unit in pattern.findall(text):
        key = unit.rstrip("s") if len(unit) > 1 else unit
        key = {"week": "w", "day": "d", "hour": "h", "minute": "m", "second": "s"}.get(key, key)
        total += timedelta(**{units[key]: float(amount)})
    if not total or re.sub(r"and|,|\s", "", pattern.sub("", text)):
        raise ToolError(f"Could not read the duration '{value}'; write e.g. '90 minutes', '1h30m' or 'PT1H30M'.")
    return total


def _format_duration(delta: timedelta) -> str:
    seconds = int(abs(delta).total_seconds())
    days, rest = divmod(seconds, 86400)
    hours, rest = divmod(rest, 3600)
    minutes, secs = divmod(rest, 60)
    if days and not rest and days % 7 == 0:
        body = f"P{days // 7}W"
    else:
        timepart = "".join(f"{v}{u}" for v, u in ((hours, "H"), (minutes, "M"), (secs, "S")) if v)
        body = "P" + (f"{days}D" if days else "") + (f"T{timepart}" if timepart else "")
        body = "PT0S" if body == "P" else body
    return ("-" if delta < timedelta() else "") + body


def _human_duration(delta: timedelta) -> str:
    seconds = int(abs(delta).total_seconds())
    parts = []
    for unit, size in (("week", 604800), ("day", 86400), ("hour", 3600), ("minute", 60)):
        count, seconds = divmod(seconds, size)
        if count:
            parts.append(f"{count} {unit}{'s' if count != 1 else ''}")
    return " ".join(parts) or "0 minutes"


def _load_zone(name: str) -> Tuple[Optional[tzinfo], str]:
    """(tzinfo, kind): kind is 'utc', 'offset', 'iana' or 'iana-nodb' (an IANA-looking name with no zone data)."""
    text = name.strip()
    if text.upper() in ("UTC", "Z", "GMT", "ETC/UTC", "ZULU"):
        return timezone.utc, "utc"
    offset = re.fullmatch(r"(?:UTC|GMT)?\s*([+-])(\d{1,2})(?::?(\d{2}))?", text, re.I)
    if offset:
        delta = timedelta(hours=int(offset.group(2)), minutes=int(offset.group(3) or 0))
        return timezone(-delta if offset.group(1) == "-" else delta), "offset"
    if ZoneInfo is not None:
        try:
            return ZoneInfo(text), "iana"
        except (ZoneInfoNotFoundError, ValueError, OSError):
            pass
        try:
            ZoneInfo("Europe/Berlin")
        except (ZoneInfoNotFoundError, ValueError, OSError):
            if re.fullmatch(r"[A-Za-z_]+(?:/[A-Za-z0-9_+-]+)+", text):
                return None, "iana-nodb"
    raise ToolError(f"Unknown time zone '{name}'; use an IANA name like 'Europe/Berlin' or 'America/New_York'.")


def _zone_for_tzid(tzid: str) -> Optional[tzinfo]:
    text = tzid.strip().strip('"')
    candidates = [text, WINDOWS_ZONES.get(text.lower(), "")]
    parts = text.strip("/").split("/")
    candidates += ["/".join(parts[-n:]) for n in (3, 2) if len(parts) > n]
    for candidate in candidates:
        if not candidate:
            continue
        try:
            zone, _ = _load_zone(candidate)
            if zone is not None:
                return zone
        except ToolError:
            continue
    return None


def _offset_text(delta: timedelta) -> str:
    total = int(delta.total_seconds())
    sign = "-" if total < 0 else "+"
    hours, rest = divmod(abs(total), 3600)
    minutes, seconds = divmod(rest, 60)
    return f"{sign}{hours:02d}{minutes:02d}" + (f"{seconds:02d}" if seconds else "")


def build_vtimezone(name: str, zone: tzinfo, first_year: int, last_year: int) -> List[str]:
    """VTIMEZONE lines with the zone's transitions; yearly rules become RRULEs, others explicit onsets."""
    transitions = []
    for year in range(first_year, last_year + 1):
        moment = datetime(year, 1, 1, tzinfo=timezone.utc)
        before = moment.astimezone(zone).utcoffset()
        end = datetime(year + 1, 1, 1, tzinfo=timezone.utc)
        while moment < end:
            step = moment + timedelta(days=1)
            after = step.astimezone(zone).utcoffset()
            if after != before:
                low, high = moment, step
                while high - low > timedelta(minutes=1):
                    mid = low + (high - low) / 2
                    if mid.astimezone(zone).utcoffset() == before:
                        low = mid
                    else:
                        high = mid
                local = high.astimezone(zone)
                onset = (high + before).replace(tzinfo=None, second=0, microsecond=0)
                transitions.append((bool(local.dst()), before, after, local.tzname() or name, onset))
                before = after
            moment = step
    lines = ["BEGIN:VTIMEZONE", f"TZID:{name}"]
    if not transitions:
        probe = datetime(first_year, 1, 1, tzinfo=timezone.utc).astimezone(zone)
        offset = _offset_text(probe.utcoffset() or timedelta())
        return lines + ["BEGIN:STANDARD", "DTSTART:19700101T000000", f"TZOFFSETFROM:{offset}",
                        f"TZOFFSETTO:{offset}", f"TZNAME:{probe.tzname() or name}", "END:STANDARD", "END:VTIMEZONE"]
    groups: Dict[Tuple[Any, ...], List[datetime]] = {}
    for dst, before, after, tzname, onset in transitions:
        groups.setdefault((dst, before, after, tzname), []).append(onset)
    for (dst, before, after, tzname), onsets in groups.items():
        kind = "DAYLIGHT" if dst else "STANDARD"
        lines += [f"BEGIN:{kind}", f"DTSTART:{onsets[0].strftime('%Y%m%dT%H%M%S')}"]
        rule = _yearly_rule(onsets, last_year)
        if rule:
            lines.append(f"RRULE:{rule}")
        elif len(onsets) > 1:
            lines.append("RDATE:" + ",".join(o.strftime("%Y%m%dT%H%M%S") for o in onsets[1:]))
        lines += [f"TZOFFSETFROM:{_offset_text(before)}", f"TZOFFSETTO:{_offset_text(after)}", f"TZNAME:{tzname}",
                  f"END:{kind}"]
    return lines + ["END:VTIMEZONE"]


def _yearly_rule(onsets: List[datetime], last_year: int) -> Optional[str]:
    if len(onsets) < 2 or onsets[-1].year != last_year or \
            [o.year for o in onsets] != list(range(onsets[0].year, last_year + 1)):
        return None
    shapes = {(o.month, o.weekday(), o.time()) for o in onsets}
    if len(shapes) != 1:
        return None
    month, weekday, _ = shapes.pop()
    day = DAY_CODES[weekday]
    if all((o + timedelta(days=7)).month != o.month for o in onsets):
        return f"FREQ=YEARLY;BYMONTH={month};BYDAY=-1{day}"
    nth = {(o.day - 1) // 7 + 1 for o in onsets}
    return f"FREQ=YEARLY;BYMONTH={month};BYDAY={nth.pop()}{day}" if len(nth) == 1 else None


def _parse_rrule_text(text: str) -> Dict[str, Any]:
    text = text.strip()
    if text.upper().startswith("RRULE:"):
        text = text[6:]
    parts: Dict[str, Any] = {}
    for item in text.split(";"):
        if not item.strip():
            continue
        if "=" not in item:
            raise ToolError(f"Bad RRULE part '{item}'; parts look like FREQ=WEEKLY.")
        key, value = (p.strip().upper() for p in item.split("=", 1))
        if key not in RRULE_KEYS or not re.fullmatch(r"[A-Z0-9,+\-]+", value):
            raise ToolError(f"Unsupported RRULE part '{item}'.")
        parts[key] = value
    if parts.get("FREQ") not in FREQ_UNITS:
        raise ToolError("An RRULE needs FREQ=DAILY, WEEKLY, MONTHLY or YEARLY (or HOURLY/MINUTELY/SECONDLY).")
    for key in ("INTERVAL", "COUNT"):
        if key in parts and not parts[key].isdigit():
            raise ToolError(f"RRULE {key} must be a whole number.")
    if "BYDAY" in parts and not all(re.fullmatch(r"[+-]?\d{0,2}(MO|TU|WE|TH|FR|SA|SU)", d)
                                    for d in parts["BYDAY"].split(",")):
        raise ToolError("RRULE BYDAY takes day codes like MO,WE or 1MO, -1FR.")
    if "UNTIL" in parts:
        parts["UNTIL"] = _parse_when(parts["UNTIL"])[0]
    return parts


def _add_units(start: date, count: int, unit: str) -> date:
    if unit in ("day", "week"):
        return start + timedelta(days=count * (7 if unit == "week" else 1))
    months = count * (12 if unit == "year" else 1)
    year, month = divmod(start.month - 1 + months, 12)
    year += start.year
    day = min(start.day, [31, 29 if year % 4 == 0 and (year % 100 or year % 400 == 0) else 28, 31, 30, 31, 30, 31,
                          31, 30, 31, 30, 31][month])
    return date(year, month + 1, day)


def parse_recurrence(text: str, start: date) -> Dict[str, Any]:
    """RRULE parts from plain words ('weekly on Mon,Wed until 2027-01-31') or an RRULE string."""
    raw = str(text).strip()
    if "FREQ=" in raw.upper():
        return _parse_rrule_text(raw)
    s = " " + re.sub(r"\s+", " ", raw.lower()) + " "
    parts: Dict[str, Any] = {}
    until = re.search(r"\b(?:until|till|through|thru|ending(?: on)?|ends?(?: on)?)\s+(\d{4}-\d{1,2}-\d{1,2}|\d{8}|"
                      r"[a-z]{3,9}\.? \d{1,2}(?:st|nd|rd|th)?,? \d{4}|\d{1,2}(?:st|nd|rd|th)? [a-z]{3,9},? \d{4})", s)
    if until:
        value = re.sub(r"(\d)(st|nd|rd|th)", r"\1", until.group(1)).replace(",", "").replace(".", "")
        parsed = None
        for fmt in ("%Y-%m-%d", "%Y%m%d", "%b %d %Y", "%B %d %Y", "%d %b %Y", "%d %B %Y"):
            try:
                parsed = datetime.strptime(value, fmt).date()
                break
            except ValueError:
                continue
        if parsed is None:
            raise ToolError(f"Could not read the end date '{until.group(1)}'; write it as YYYY-MM-DD.")
        parts["UNTIL"] = parsed
        s = s[:until.start()] + " " + s[until.end():]
    elif re.search(r"\b(?:until|till)\b", s):
        raise ToolError("Could not read the date after 'until'; write it as YYYY-MM-DD.")
    count = re.search(r"\b(?:for )?(\d+) ?(?:x|times|occurrences|sessions|meetings|events)\b", s) or \
        re.search(r"\bcount ?[=:]? ?(\d+)\b", s)
    if count:
        parts["COUNT"] = int(count.group(1))
        s = s[:count.start()] + " " + s[count.end():]
    span = re.search(r"\bfor (?:the next )?(\d+) (day|week|month|year)s?\b", s)
    if span:
        s = s[:span.start()] + " " + s[span.end():]
    freq, interval = None, 1
    every = re.search(r"\bevery (other|\d+)(?:st|nd|rd|th)? (day|week|month|year)s?\b", s)
    if every:
        interval = 2 if every.group(1) == "other" else int(every.group(1))
        freq = {"day": "DAILY", "week": "WEEKLY", "month": "MONTHLY", "year": "YEARLY"}[every.group(2)]
    elif re.search(r"\b(?:bi-?weekly|fortnightly|every fortnight)\b", s):
        freq, interval = "WEEKLY", 2
    else:
        for pattern, value in ((r"\b(?:daily|every day|each day)\b", "DAILY"),
                               (r"\b(?:weekly|every week|each week)\b", "WEEKLY"),
                               (r"\b(?:monthly|every month|each month)\b", "MONTHLY"),
                               (r"\b(?:yearly|annually|every year|each year)\b", "YEARLY")):
            if re.search(pattern, s):
                freq = value
                break
    byday: List[str] = []
    monthdays: List[int] = []
    if re.search(r"\b(?:week ?days|weekday|workdays?|business days?)\b", s):
        byday = ["MO", "TU", "WE", "TH", "FR"]
    elif re.search(r"\bweekends?\b", s):
        byday = ["SA", "SU"]
    if re.search(r"\blast day of (?:the |each |every )?month\b", s):
        monthdays.append(-1)
    ordinal_re = r"\b(first|1st|second|2nd|third|3rd|fourth|4th|fifth|5th|second[ -]to[ -]last|penultimate|last) "
    for match in re.finditer(ordinal_re + DAY_RE + r"\b", s):
        byday.append(f"{ORDINAL_WORDS[match.group(1).replace('-', ' ')]}{DAY_WORDS[match.group(2)]}")
    s = re.sub(ordinal_re + DAY_RE + r"\b", " ", s)
    if not byday:
        byday = sorted({DAY_WORDS[m] for m in re.findall(r"\b" + DAY_RE + r"\b", s)}, key=DAY_CODES.index)
    for number in re.findall(r"\b(\d{1,2})(?:st|nd|rd|th)\b", s) + re.findall(r"\bday (\d{1,2})\b", s):
        if 1 <= int(number) <= 31 and int(number) not in monthdays:
            monthdays.append(int(number))
    if freq is None:
        if monthdays or any(d[:1] in "-12345" for d in byday):
            freq = "MONTHLY"
        elif byday:
            freq = "WEEKLY"
        else:
            raise ToolError(f"Could not understand the recurrence '{raw}'. Write e.g. 'daily', 'every 2 weeks', "
                            "'weekly on Mon,Wed until 2027-01-31', 'monthly on the 15th', 'monthly on the first "
                            "Monday', 'every weekday', '10 times', or an RRULE like 'FREQ=WEEKLY;BYDAY=MO,WE'.")
    parts = {"FREQ": freq, **({"INTERVAL": str(interval)} if interval > 1 else {}), **parts}
    if freq == "YEARLY" and (monthdays or byday):
        parts["BYMONTH"] = str(start.month)
    if monthdays:
        parts["BYMONTHDAY"] = ",".join(str(d) for d in monthdays)
    if byday:
        parts["BYDAY"] = ",".join(byday)
    if span:
        if "UNTIL" in parts or "COUNT" in parts:
            raise ToolError("Give either a span ('for 3 months'), an end date or a count, not several.")
        parts["UNTIL"] = _add_units(start, int(span.group(1)), span.group(2)) - timedelta(days=1)
    return parts


def explain_rrule(parts: Dict[str, Any], zone: Optional[tzinfo] = None) -> str:
    freq = parts.get("FREQ", "")
    unit = FREQ_UNITS.get(freq, freq.lower())
    interval = int(parts.get("INTERVAL") or 1)
    text = f"every {unit}" if interval == 1 else f"every other {unit}" if interval == 2 else \
        f"every {interval} {unit}s"
    days = [d for d in str(parts.get("BYDAY", "")).split(",") if d]
    if days:
        if set(days) == {"MO", "TU", "WE", "TH", "FR"}:
            text += " on weekdays"
        elif set(days) == {"SA", "SU"}:
            text += " on weekends"
        else:
            names = []
            for code in days:
                match = re.fullmatch(r"([+-]?\d{1,2})?([A-Z]{2})", code)
                if match:
                    name = DAY_NAMES[match.group(2)]
                    names.append(f"the {_ordinal_word(int(match.group(1)))} {name}" if match.group(1) else name)
            text += " on " + _join(names) if names else ""
    if parts.get("BYMONTHDAY"):
        numbers = [int(n) for n in str(parts["BYMONTHDAY"]).split(",") if n.lstrip("-").isdigit()]
        labels = [_ordinal(n) if n > 0 else ("last day" if n == -1 else f"{_ordinal_word(n)} day") for n in numbers]
        text += " on the " + _join(labels)
    if parts.get("BYMONTH"):
        months = [date(2000, int(m), 1).strftime("%B") for m in str(parts["BYMONTH"]).split(",") if m.isdigit()]
        text += " in " + _join(months) if months else ""
    if parts.get("BYSETPOS"):
        text += f" (only the {_join([_ordinal_word(int(p)) for p in str(parts['BYSETPOS']).split(',')])} of these)"
    if parts.get("BYHOUR"):
        text += f" at hour {parts['BYHOUR']}" + (f", minute {parts['BYMINUTE']}" if parts.get("BYMINUTE") else "")
    if parts.get("COUNT"):
        count = int(parts["COUNT"])
        text += ", once" if count == 1 else f", {count} times"
    until = parts.get("UNTIL")
    if isinstance(until, str):
        until = _parse_when(until)[0]
    if isinstance(until, datetime) and until.tzinfo:
        local = until.astimezone(zone) if zone else until
        text += f", until {_human_date(local.replace(tzinfo=None))}" + ("" if zone or local.time() == dtime(
            23, 59, 59) else " UTC")
    elif until:
        text += f", until {_human_date(until)}"
    return text[0].upper() + text[1:] + "."


def _format_rrule(parts: Dict[str, Any], mode: str, zone: Optional[tzinfo]) -> str:
    out = []
    for key in RRULE_KEYS:
        if key not in parts or (key == "INTERVAL" and str(parts[key]) == "1"):
            continue
        value = parts[key]
        if key == "UNTIL":
            if mode == "date":
                value = (value.date() if isinstance(value, datetime) else value).strftime("%Y%m%d")
            else:
                moment = value if isinstance(value, datetime) else datetime.combine(value, dtime(23, 59, 59))
                if mode == "floating":
                    value = moment.replace(tzinfo=None).strftime("%Y%m%dT%H%M%S")
                else:
                    moment = moment if moment.tzinfo else moment.replace(tzinfo=zone or timezone.utc)
                    value = moment.astimezone(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
        out.append(f"{key}={value}")
    return ";".join(out)


def _person(value: Any, what: str) -> Tuple[str, str, Dict[str, Any]]:
    extra: Dict[str, Any] = {}
    if isinstance(value, dict):
        lower = {str(k).lower(): v for k, v in value.items()}
        name, email = str(lower.get("name") or lower.get("cn") or ""), str(lower.get("email") or lower.get("mail")
                                                                            or "")
        extra = lower
    else:
        text = str(value).strip()
        match = re.fullmatch(r"\"?([^\"<]*?)\"?\s*<([^>]+)>", text)
        name, email = (match.group(1), match.group(2)) if match else ("", text)
    email = re.sub(r"^mailto:", "", email.strip(), flags=re.I)
    if not EMAIL_RE.fullmatch(email):
        raise ToolError(f"The {what} '{value}' has no valid email address; write 'Name <name@example.com>'.")
    return name.strip(), email, extra


def _pick(raw: Dict[str, Any], *names: str) -> Any:
    lower = {str(k).lower().replace("-", "_"): v for k, v in raw.items()}
    for name in names:
        if lower.get(name) not in (None, ""):
            return lower[name]
    return None


# --------------------------------------------------------------------------- #
# ICS_Calendar_Tool
# --------------------------------------------------------------------------- #
class ICS_Calendar_Tool(BaseTool):
    tool_category = "General"
    load_with_all = False

    def __init__(self) -> None:
        super().__init__(
            tool_name="ICS_Calendar_Tool",
            tool_description=(
                "Creates iCalendar (.ics, RFC 5545) files that calendar apps import: timed events in IANA time "
                "zones (TZID + VTIMEZONE), all-day events, recurrence in plain words or RRULE ('weekly on Mon,Wed "
                "until 2027-01-31', 'every 2 weeks', 'monthly on the 15th'), reminders, location, organizer and "
                "attendees. Also parses .ics text or a public .ics URL into events, with recurrence explained in "
                "words. It does not send invitations or access anyone's calendar account."),
            tool_version="1.0.0",
            input_types={
                "action": "str - 'create' (default) or 'parse'.",
                "events": "list - For create: [{'summary': 'Standup', 'start': '2027-01-04 09:30', 'duration': "
                          "'15m', 'timezone': 'Europe/Berlin', 'recurrence': 'every weekday', 'reminders': [10]}]. "
                          "Fields: summary, start, end or duration, all_day, timezone, location, description, url, "
                          "organizer, attendees, recurrence, count, until, reminders (minutes before), status, uid. "
                          "All-day 'end' is the last day (inclusive).",
                "calendar_name": "str - Calendar name (create, optional).",
                "timezone": "str - Default IANA time zone for events without one, e.g. 'America/New_York' "
                            "(create). Without any, times are floating (local wherever opened).",
                "filename": "str - File name stem (create, optional).",
                "ics_text": "str - .ics text to parse (parse).",
                "url": "str - Public http(s) or webcal URL of an .ics file to parse instead (parse).",
                "query": "str - Keep only events whose summary, location or description contains this (parse).",
                "limit": "int - Most events returned (parse; default 50, at most 200).",
            },
            output_type=("dict - create: {'path': .ics file, 'files': [path], 'events': [{summary, start, end, "
                         "timezone, recurrence, rrule, reminders, uid}], 'ics': file text, 'notes'}; parse: "
                         "{'calendar': {...}, 'event_count', 'events': [{summary, start, end, all_day, timezone, "
                         "location, recurrence, rrule, reminders, attendees, ...}]}; {'error': ...} on failure."),
            demo_commands=[
                {"command": "execution = tool.execute(action='create', events=[{'summary': 'Team sync', 'start': "
                            "'2027-01-04 10:00', 'duration': '45 minutes', 'timezone': 'Europe/Berlin', "
                            "'recurrence': 'weekly on Mon,Wed until 2027-03-31', 'reminders': [15], 'location': "
                            "'Room 4, 2nd floor'}], calendar_name='Team')",
                 "description": "A recurring meeting with a reminder."},
                {"command": "execution = tool.execute(action='create', events=[{'summary': 'Conference', 'start': "
                            "'2027-05-10', 'end': '2027-05-12', 'all_day': True}])",
                 "description": "A three-day all-day event."},
                {"command": "execution = tool.execute(action='parse', ics_text=ics)",
                 "description": "List the events of an .ics file with their recurrence in words."},
            ],
            user_metadata={
                "limitation": "Recurrence words cover daily/weekly/monthly/yearly, intervals, weekdays, nth weekday, "
                              "month days, until, count and 'for N weeks'; anything else needs an RRULE. Parsing "
                              "does not expand recurrences into dates. VTIMEZONE blocks need zone data on the "
                              "server; without it only TZID is written.",
                "best_practice": "Give start as 'YYYY-MM-DD HH:MM' plus an IANA timezone; check the returned "
                                 "'recurrence' explanation matches the intent. Return the .ics path to the user.",
            },
        )

    def execute(self, action: str = "create", events: Any = None, calendar_name: str = "", timezone: str = "",
                filename: str = "", ics_text: str = "", url: str = "", query: str = "",
                limit: int = 50) -> Dict[str, Any]:
        action = (action or "").strip().lower() or ("parse" if ics_text or url else "create")
        if action == "create" and not events and ((ics_text or "").strip() or (url or "").strip()):
            action = "parse"  # only .ics text or a URL was given
        try:
            if action in ("parse", "read"):
                return self._parse(ics_text, url, query, _as_int(limit, 50, 1, 200))
            if action not in ("create", "write", "make"):
                return error_result("action must be 'create' or 'parse'.")
            return self._create(events, calendar_name, timezone, filename)
        except ToolError as exc:
            return error_result(str(exc))

    # ------------------------------------------------------------------ #
    def _create(self, events: Any, calendar_name: str, default_tz: str, filename: str) -> Dict[str, Any]:
        events = _load_json(events)
        items = [events] if isinstance(events, dict) else events if isinstance(events, list) else []
        if not items:
            raise ToolError("Give events as a list of dicts, e.g. [{'summary': 'Lunch', 'start': '2027-01-10 12:00'}].")
        if len(items) > 500:
            raise ToolError("At most 500 events per calendar.")
        notes: List[str] = []
        prepared = [self._prepare(raw, i + 1, (default_tz or "").strip(), notes) for i, raw in enumerate(items)]
        stamp = _utcnow().strftime("%Y%m%dT%H%M%SZ")
        lines = ["BEGIN:VCALENDAR", "VERSION:2.0", f"PRODID:{PRODID}", "CALSCALE:GREGORIAN"]
        if not any(ev["attendees"] for ev in prepared):
            lines.append("METHOD:PUBLISH")
        if calendar_name:
            lines.append(f"X-WR-CALNAME:{ics_escape(calendar_name.strip()[:200])}")
        zones: Dict[str, Tuple[tzinfo, List[int]]] = {}
        for ev in prepared:
            if ev["mode"] == "tzid":
                years = [ev["start"].year, ev["end"].year]
                until = ev["rule_parts"].get("UNTIL")
                if until is not None:
                    years.append(until.year)
                zones.setdefault(ev["tzid"], (ev["zone"], []))[1].extend(years)
        for tzid, (zone, years) in zones.items():
            lines += build_vtimezone(tzid, zone, min(years) - 1, min(max(years) + 1, min(years) + 12))
        uids: Counter = Counter()
        summaries = []
        for ev in prepared:
            uid = ev["uid"] or hashlib.sha1(f"{ev['summary']}|{ev['start']}|{ev['end']}|{ev['rrule']}".encode()
                                            ).hexdigest()[:24] + "@tooler-call"
            uids[uid] += 1
            if uids[uid] > 1:
                uid = f"{uid.split('@')[0]}-{uids[uid]}@tooler-call"
            lines += ["BEGIN:VEVENT", f"UID:{uid}", f"DTSTAMP:{stamp}", self._dt("DTSTART", ev["start"], ev),
                      self._dt("DTEND", ev["end"], ev)]
            if ev["rrule"]:
                lines.append(f"RRULE:{ev['rrule']}")
            lines.append(f"SUMMARY:{ics_escape(ev['summary'])}")
            for prop, key in (("LOCATION", "location"), ("DESCRIPTION", "description")):
                if ev[key]:
                    lines.append(f"{prop}:{ics_escape(ev[key])}")
            if ev["url"]:
                lines.append(f"URL:{ev['url']}")
            if ev["status"]:
                lines.append(f"STATUS:{ev['status']}")
            if ev["organizer"]:
                name, email, _ = ev["organizer"]
                lines.append("ORGANIZER" + (f";CN={_param(name)}" if name else "") + f":mailto:{email}")
            for name, email, extra in ev["attendees"]:
                role = "OPT-PARTICIPANT" if _as_bool(extra.get("optional")) else "REQ-PARTICIPANT"
                rsvp = "TRUE" if _as_bool(extra.get("rsvp"), True) else "FALSE"
                lines.append("ATTENDEE" + (f";CN={_param(name)}" if name else "") +
                             f";ROLE={role};PARTSTAT=NEEDS-ACTION;RSVP={rsvp}:mailto:{email}")
            for alarm in ev["alarms"]:
                lines += ["BEGIN:VALARM", "ACTION:DISPLAY", f"DESCRIPTION:{ics_escape(ev['summary'])}",
                          f"TRIGGER:{_format_duration(-alarm)}", "END:VALARM"]
            lines.append("END:VEVENT")
            summaries.append({k: v for k, v in {
                "summary": ev["summary"], "start": _text(ev["start"]),
                "last_day" if ev["mode"] == "date" else "end": _text(ev["end"] - timedelta(days=1))
                if ev["mode"] == "date" else _text(ev["end"]),
                "timezone": ev["tzid"] or {"utc": "UTC", "floating": "floating", "date": None}[ev["mode"]],
                "recurrence": ev["explained"], "rrule": ev["rrule"],
                "reminders": [f"{_human_duration(a)} before" if a else "at start" for a in ev["alarms"]],
                "uid": uid}.items() if v})
        lines.append("END:VCALENDAR")
        text = "\r\n".join(fold_line(line) for line in lines) + "\r\n"
        stem = filename or calendar_name or prepared[0]["summary"]
        path = _save(self.ensure_output_dir(), re.sub(r"\.ics$", "", stem, flags=re.I), "ics", text.encode("utf-8"))
        result: Dict[str, Any] = {"path": path, "files": [path], "event_count": len(prepared),
                                  "events": summaries[:20], "ics": clip(text, 4000)}
        if len(summaries) > 20:
            notes.append(f"'events' lists 20 of {len(summaries)}; all are in the file.")
        if len(text) > 4000:
            notes.append("'ics' is cut; the complete calendar is in the file at 'path'.")
        if notes:
            result["notes"] = list(dict.fromkeys(notes))
        return result

    @staticmethod
    def _dt(name: str, value: Any, ev: Dict[str, Any]) -> str:
        if ev["mode"] == "date":
            return f"{name};VALUE=DATE:{value.strftime('%Y%m%d')}"
        if ev["mode"] == "utc":
            return f"{name}:{value.astimezone(timezone.utc).strftime('%Y%m%dT%H%M%SZ')}"
        if ev["mode"] == "tzid":
            return f"{name};TZID={_param(ev['tzid'])}:{value.strftime('%Y%m%dT%H%M%S')}"
        return f"{name}:{value.strftime('%Y%m%dT%H%M%S')}"

    @staticmethod
    def _prepare(raw: Any, index: int, default_tz: str, notes: List[str]) -> Dict[str, Any]:
        if not isinstance(raw, dict):
            raise ToolError(f"Event {index}: give a dict with at least 'summary' and 'start'.")
        summary = str(_pick(raw, "summary", "title", "name", "subject") or "").strip()[:500]
        if not summary:
            raise ToolError(f"Event {index}: 'summary' (the title) is missing.")
        label = f"Event {index} ('{summary}')"
        start_raw = _pick(raw, "start", "start_time", "starts", "begin", "dtstart", "date", "when")
        if start_raw is None:
            raise ToolError(f"{label}: 'start' is missing.")
        start, has_time = _parse_when(start_raw)
        all_day = _as_bool(_pick(raw, "all_day", "allday", "full_day"), not has_time)
        end_raw, duration_raw = _pick(raw, "end", "end_time", "ends", "dtend"), _pick(raw, "duration", "length")
        duration = _parse_duration(duration_raw) if duration_raw is not None else None
        if duration is not None and duration <= timedelta():
            raise ToolError(f"{label}: the duration must be positive.")
        tz_name = str(_pick(raw, "timezone", "tz", "tzid", "time_zone") or default_tz or "").strip()
        zone, tzid, mode = None, None, "date"
        if all_day:
            start = start.date() if isinstance(start, datetime) else start
            if end_raw is not None:
                last, _ = _parse_when(end_raw)
                last = last.date() if isinstance(last, datetime) else last
                if last < start:
                    raise ToolError(f"{label}: the end date is before the start date.")
                end = last + timedelta(days=1)
            else:
                end = start + timedelta(days=max(1, math.ceil(duration / timedelta(days=1))) if duration else 1)
        else:
            if not isinstance(start, datetime):
                raise ToolError(f"{label}: start '{start_raw}' has no time; add one ('2027-01-10 14:00') or set "
                                "all_day=true.")
            kind = ""
            if tz_name:
                zone, kind = _load_zone(tz_name)
            if kind == "iana-nodb":
                if start.tzinfo:
                    mode, zone = "utc", timezone.utc
                else:
                    mode, tzid = "tzid-nodb", tz_name
                    notes.append(f"No time zone data on this server: TZID={tz_name} is written without a "
                                 "VTIMEZONE block (most calendar apps know IANA names).")
            elif kind == "iana":
                mode, tzid = "tzid", tz_name
            elif kind in ("utc", "offset") or start.tzinfo:
                mode, zone = "utc", zone or timezone.utc
                if kind == "offset":
                    notes.append(f"The fixed offset {tz_name} is written as UTC; pass an IANA name to keep DST.")
            else:
                mode = "floating"
                notes.append("Times without a time zone are 'floating' (same clock time wherever the file is "
                             "opened); pass timezone='Area/City' to pin them.")

            def place(moment: datetime) -> datetime:
                if mode == "tzid":
                    return moment.astimezone(zone) if moment.tzinfo else moment.replace(tzinfo=zone)
                if mode == "utc":
                    return (moment if moment.tzinfo else moment.replace(tzinfo=zone)).astimezone(timezone.utc)
                return moment.replace(tzinfo=None)

            start = place(start)
            if end_raw is not None:
                end, end_has_time = _parse_when(end_raw)
                if not end_has_time:
                    raise ToolError(f"{label}: end '{end_raw}' has no time.")
                end = place(end)
            else:
                if duration is None:
                    notes.append("Events without an end or duration last 1 hour.")
                delta = duration or timedelta(hours=1)
                end = place((start.astimezone(timezone.utc) + delta)) if start.tzinfo else start + delta
            if end <= start:
                raise ToolError(f"{label}: the end must be after the start.")
        rule_parts: Dict[str, Any] = {}
        recurrence = _pick(raw, "recurrence", "rrule", "repeat", "repeats", "recur", "recurring")
        if isinstance(recurrence, dict):
            recurrence = ";".join(f"{str(k).upper()}={','.join(map(str, v)) if isinstance(v, list) else v}"
                                  for k, v in recurrence.items())
        if recurrence not in (None, "", False):
            rule_parts = parse_recurrence(str(recurrence), start if not isinstance(start, datetime) else start.date())
        count, until = _pick(raw, "count", "occurrences", "times"), _pick(raw, "until", "repeat_until")
        if (count or until) and not rule_parts:
            raise ToolError(f"{label}: 'count' and 'until' need a 'recurrence' such as 'weekly'.")
        if count:
            rule_parts["COUNT"] = str(_as_int(count, 1, 1, 10_000))
        if until:
            rule_parts["UNTIL"] = _parse_when(until)[0]
        if "COUNT" in rule_parts and "UNTIL" in rule_parts:
            raise ToolError(f"{label}: give the recurrence either a count or an end date, not both.")
        start_day = start if not isinstance(start, datetime) else start.date()
        days = [d for d in str(rule_parts.get("BYDAY", "")).split(",") if re.fullmatch(r"[A-Z]{2}", d)]
        if rule_parts.get("FREQ") == "WEEKLY" and days and DAY_CODES[start_day.weekday()] not in days:
            notes.append(f"{label} starts on a {DAY_NAMES[DAY_CODES[start_day.weekday()]]}, which is not one of "
                         "its repeat days; apps differ on whether that first date shows.")
        mode_for_rule = "utc" if mode == "tzid-nodb" else mode
        rrule = _format_rrule(rule_parts, mode_for_rule, zone) if rule_parts else ""
        if mode == "tzid-nodb":
            mode = "tzid"
        alarms: List[timedelta] = []
        reminders = _pick(raw, "reminders", "reminder", "alarms", "alarm", "alerts", "alert")
        for item in (reminders if isinstance(reminders, list) else [reminders] if reminders not in (None, "") else
                     [])[:5]:
            if isinstance(item, dict):
                item = next((f"{item[k]} {k}" for k in ("minutes", "hours", "days") if k in item),
                            item.get("before", ""))
            if isinstance(item, str):  # "15 minutes before", "1 day prior", "at start"
                item = re.sub(r"\b(?:before|prior|ahead|earlier|in advance|early)\b", " ", item, flags=re.I).strip()
                item = "0" if re.fullmatch(r"(?i)at (?:the )?(?:start|begin(?:ning)?)|on time", item) else item
            delta = _parse_duration(item)
            if delta < timedelta():
                delta = -delta
            alarms.append(delta)
        url = str(_pick(raw, "url", "link") or "").strip()
        if url and "://" not in url and not url.startswith("mailto:"):
            url = "https://" + url
        status = str(_pick(raw, "status") or "").strip().upper().replace("CANCELED", "CANCELLED")
        if status and status not in ("CONFIRMED", "TENTATIVE", "CANCELLED"):
            raise ToolError(f"{label}: status must be confirmed, tentative or cancelled.")
        organizer = _pick(raw, "organizer", "organiser", "host")
        attendees = _pick(raw, "attendees", "guests", "invitees", "participants")
        return {
            "summary": summary, "start": start, "end": end, "mode": mode, "zone": zone, "tzid": tzid,
            "rrule": rrule, "rule_parts": rule_parts,
            "explained": explain_rrule(_parse_rrule_text(rrule), zone if mode == "tzid" else None) if rrule else "",
            "alarms": alarms, "url": re.sub(r"[\r\n\s]", "", url)[:2000], "status": status,
            "location": str(_pick(raw, "location", "place", "where") or "").strip()[:500],
            "description": str(_pick(raw, "description", "notes", "details", "body") or "").strip()[:10_000],
            "organizer": _person(organizer, "organizer") if organizer else None,
            "attendees": [_person(a, "attendee") for a in _as_list(attendees)][:100],
            "uid": re.sub(r"[\r\n]", "", str(_pick(raw, "uid", "id") or "")).strip()[:200],
        }

    # ------------------------------------------------------------------ #
    def _parse(self, ics_text: str, url: str, query: str, limit: int) -> Dict[str, Any]:
        text, source = ics_text or "", "ics_text"
        if not text.strip() and (url or "").strip():
            address = re.sub(r"^webcals?://", "https://", url.strip(), flags=re.I)
            fetched = fetch_public_url(address, max_bytes=2_000_000)
            if fetched.status != 200:
                raise ToolError(f"The URL answered HTTP {fetched.status}.")
            text, source = fetched.text(), fetched.url
        if "BEGIN:VCALENDAR" not in text.upper() and "BEGIN:VEVENT" not in text.upper():
            raise ToolError("Give iCalendar text (it starts with BEGIN:VCALENDAR) in ics_text, or a public .ics url.")
        if len(text) > 2_000_000:
            raise ToolError("The .ics text is over 2 MB.")
        text = re.sub(r"\r?\n[ \t]", "", text.replace("\r\n", "\n").replace("\r", "\n"))
        stack: List[str] = []
        calendar: Dict[str, Any] = {}
        raw_events: List[Dict[str, Any]] = []
        tzids: List[str] = []
        current: Optional[Dict[str, Any]] = None
        alarm: Optional[Dict[str, Any]] = None
        todos = 0
        for line in text.split("\n"):
            if not line.strip():
                continue
            name, params, value = _content_line(line)
            if name == "BEGIN":
                stack.append(value.strip().upper())
                if stack[-1] == "VEVENT":
                    current = {"props": [], "alarms": []}
                elif stack[-1] == "VALARM":
                    alarm = {}
                todos += stack[-1] == "VTODO"
                continue
            if name == "END":
                block = stack.pop() if stack else ""
                if block == "VEVENT" and current is not None:
                    raw_events.append(current)
                    current = None
                elif block == "VALARM" and current is not None and alarm is not None:
                    current["alarms"].append(alarm)
                    alarm = None
                continue
            top = stack[-1] if stack else ""
            if top == "VEVENT" and current is not None:
                current["props"].append((name, params, value))
            elif top == "VALARM" and alarm is not None:
                alarm[name] = (params, value)
            elif top == "VCALENDAR" and name in ("X-WR-CALNAME", "PRODID", "METHOD", "X-WR-TIMEZONE", "VERSION"):
                calendar[name.lower().replace("x-wr-", "")] = ics_unescape(value)[:200]
            elif top == "VTIMEZONE" and name == "TZID":
                tzids.append(value)
        events = [self._event(ev) for ev in raw_events]
        needle = (query or "").strip().casefold()
        if needle:
            events = [e for e in events if any(needle in str(e.get(k, "")).casefold()
                                               for k in ("summary", "location", "description"))]
        events.sort(key=lambda e: e.pop("_key"))
        if tzids:
            calendar["timezones"] = tzids[:10]
        result: Dict[str, Any] = {"source": source, "calendar": calendar, "event_count": len(events)}
        if todos:
            result["todo_count"] = todos
        shown = events[:limit]
        result["events"] = shown
        for size in (300, 120, 0):
            if _fits(result):
                break
            for event in shown:
                if size:
                    event["description"] = clip(event.get("description", ""), size) or None
                else:
                    for key in ("description", "attendees", "url", "uid"):
                        event.pop(key, None)
            shown[:] = [{k: v for k, v in e.items() if v not in (None, "", [])} for e in shown]
        while not _fits(result) and len(shown) > 1:
            del shown[max(1, len(shown) * 2 // 3):]
        if len(shown) < len(events):
            result["notes"] = [f"Showing {len(shown)} of {len(events)} events; use query=... or a smaller limit."]
        return result

    @staticmethod
    def _event(raw: Dict[str, Any]) -> Dict[str, Any]:
        props: Dict[str, Tuple[Dict[str, str], str]] = {}
        attendees, exdates = [], []
        for name, params, value in raw["props"]:
            if name == "ATTENDEE":
                attendees.append({"name": params.get("CN", ""), "email": re.sub(r"^mailto:", "", value, flags=re.I),
                                  "status": params.get("PARTSTAT", "").lower() or None})
            elif name == "EXDATE":
                exdates += value.split(",")
            else:
                props.setdefault(name, (params, value))
        event: Dict[str, Any] = {"summary": ics_unescape(props.get("SUMMARY", ({}, ""))[1])}
        sort_key: Any = datetime.max
        start = end = None
        zone = None
        if "DTSTART" in props:
            start, all_day, label, zone = _ics_time(*props["DTSTART"])
            event.update(start=_iso(start), all_day=all_day, timezone=label)
            sort_key = _sort_key(start)[1]
        if "DTEND" in props:
            end = _ics_time(*props["DTEND"])[0]
        elif "DURATION" in props and start is not None:
            delta = _iso_duration(props["DURATION"][1])
            if delta is not None:
                end = start + delta
                event["duration"] = _human_duration(delta)
        if end is not None:
            event["end"] = _iso(end)
            if event.get("all_day") and isinstance(end, date) and start is not None:
                event["days"] = (end - start).days
        for prop in ("LOCATION", "DESCRIPTION", "URL", "STATUS", "UID", "CATEGORIES"):
            if prop in props and props[prop][1]:
                value = ics_unescape(props[prop][1])
                event[prop.lower()] = clip(value, 500) if prop == "DESCRIPTION" else value[:300]
        if "RRULE" in props:
            rule = props["RRULE"][1]
            event["rrule"] = rule
            try:
                event["recurrence"] = explain_rrule(_parse_rrule_text(rule), zone)
            except ToolError:
                event["recurrence"] = "Custom rule (could not be explained)."
            if exdates:
                event["excluded_dates"] = len(exdates)
        if "ORGANIZER" in props:
            params, value = props["ORGANIZER"]
            event["organizer"] = (params.get("CN", "") + " <" + re.sub(r"^mailto:", "", value, flags=re.I) +
                                  ">").strip()
        if attendees:
            event["attendee_count"] = len(attendees)
            event["attendees"] = attendees[:10]
        reminders = []
        for alarm in raw["alarms"]:
            params, value = alarm.get("TRIGGER", ({}, ""))
            delta = _iso_duration(value)
            if delta is None:
                reminders.append(f"at {value}")
            else:
                anchor = "end" if params.get("RELATED", "").upper() == "END" else "start"
                reminders.append(f"at {anchor}" if not delta else
                                 f"{_human_duration(delta)} {'before' if delta < timedelta() else 'after'} {anchor}")
        if reminders:
            event["reminders"] = reminders
        event["_key"] = sort_key
        return event


def _content_line(line: str) -> Tuple[str, Dict[str, str], str]:
    """(NAME, {PARAM: value}, value) of an unfolded content line; quoted parameter values may hold ':' and ';'."""
    i, n = 0, len(line)
    while i < n and line[i] not in ";:":
        i += 1
    name, params = line[:i].strip().upper(), {}
    while i < n and line[i] == ";":
        i += 1
        start = i
        while i < n and line[i] not in "=;:":
            i += 1
        key, chunks = line[start:i].upper(), []
        if i < n and line[i] == "=":
            i += 1
            while i < n and line[i] not in ";:":
                if line[i] == '"':
                    close = line.find('"', i + 1)
                    close = n if close == -1 else close
                    chunks.append(line[i + 1:close])
                    i = close + 1
                else:
                    j = i
                    while j < n and line[j] not in ';:"':
                        j += 1
                    chunks.append(line[i:j])
                    i = j
        params[key] = "".join(chunks)
    return name, params, line[i + 1:] if i < n else ""


def _ics_time(params: Dict[str, str], value: str) -> Tuple[Any, bool, Optional[str], Optional[tzinfo]]:
    """(date or datetime, all_day, time zone label, tzinfo) of a DTSTART/DTEND value."""
    text = value.strip().upper()
    try:
        if params.get("VALUE", "").upper() == "DATE" or re.fullmatch(r"\d{8}", text):
            return datetime.strptime(text[:8], "%Y%m%d").date(), True, None, None
        match = re.fullmatch(r"(\d{8}T\d{4}(?:\d{2})?)(Z?)", text)
        if not match:
            raise ValueError(text)
        moment = datetime.strptime(match.group(1), "%Y%m%dT%H%M%S" if len(match.group(1)) == 15 else "%Y%m%dT%H%M")
    except ValueError:
        return value, False, None, None
    if match.group(2):
        return moment.replace(tzinfo=timezone.utc), False, "UTC", timezone.utc
    tzid = params.get("TZID")
    if tzid:
        zone = _zone_for_tzid(tzid)
        return (moment.replace(tzinfo=zone) if zone else moment), False, tzid + ("" if zone else " (unknown)"), zone
    return moment, False, "floating", None


def _iso(value: Any) -> str:
    if isinstance(value, datetime):
        text = value.isoformat()
        return text[:-6] + "Z" if text.endswith("+00:00") else text
    return value.isoformat() if isinstance(value, date) else str(value)


__all__ = ["CSV_Analyzer_Tool", "Chart_Generator_Tool", "ICS_Calendar_Tool", "fold_line", "ics_escape",
           "parse_recurrence", "explain_rrule", "build_vtimezone"]
