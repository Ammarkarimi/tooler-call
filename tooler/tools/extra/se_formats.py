"""Structured-data tools for software engineering: query JSON, validate config files, convert between formats.

* ``JSON_Query_Tool`` validates, pretty-prints, minifies and summarizes JSON (also JSON Lines) and runs a small JSONPath
  subset over it (``$``, ``.key``, ``['key']``, ``[0]``, ``[-1]``, ``[*]``, ``..key``, slices, unions and filters
  such as ``[?(@.price < 10)]``). Filters are parsed by hand; nothing is evaluated as code.
* ``Config_Validator_Tool`` checks YAML (multi-document, duplicate keys, tab indentation, YAML 1.1 surprises such as
  ``no`` becoming false), TOML (``tomllib``), INI (``configparser`` rules), JSON and ``.env`` files, with line numbers.
* ``Data_Format_Converter_Tool`` converts between JSON, YAML, TOML, CSV/TSV, XML and URL query strings, and says what
  the conversion lost (comments, types, nulls in TOML, XML mixed content...).

Everything runs locally with the standard library and PyYAML: no network, no keys. Inputs are capped at
1,000,000 characters (2,000,000 for JSON); results are clipped to about 8,000 characters, and long converted or
formatted output is also written in full to a file whose path is returned. XML with a DOCTYPE or ENTITY declaration is
refused, so entity expansion attacks cannot run.
"""

from __future__ import annotations

import base64
import configparser
import csv
import datetime as _dt
import hashlib
import io
import json
import math
import os
import re
import tomllib
import xml.etree.ElementTree as ET
from collections import Counter
from typing import Any, Dict, Iterator, List, Optional, Tuple
from urllib.parse import parse_qsl, urlencode, urlsplit

import yaml

from ..base import BaseTool
from ._common import ToolError, clip, error_result

MAX_INPUT_CHARS = 1_000_000
MAX_JSON_CHARS = 2_000_000
OUTPUT_CHARS = 6000          # inline output kept in a result; longer output also goes to a file
MAX_MATCHES = 200
MATCH_VALUE_CHARS = 1500     # one match's value, serialized
MATCH_BUDGET_CHARS = 4000    # all match values together
MATCH_TOTAL_CHARS = 6500     # the whole match list
MAX_NODES = 100_000          # nodes a JSONPath step may produce
MAX_PLAIN_NODES = 300_000    # nodes when normalizing parsed data (guards YAML alias bombs)
MAX_ISSUES = 50
MAX_CSV_ROWS = 20_000

_MISSING = object()


# --------------------------------------------------------------------------- #
# Shared helpers
# --------------------------------------------------------------------------- #
FORMAT_ALIASES = {
    "json": "json", "jsonc": "json", "geojson": "json", "ndjson": "json", "jsonl": "json",
    "yaml": "yaml", "yml": "yaml",
    "toml": "toml",
    "ini": "ini", "cfg": "ini", "conf": "ini", "config": "ini", "configparser": "ini", "properties": "ini",
    "env": "env", ".env": "env", "dotenv": "env", "envfile": "env", "env_file": "env",
    "csv": "csv", "tsv": "tsv",
    "xml": "xml", "html": "xml", "svg": "xml",
    "querystring": "querystring", "query_string": "querystring", "query-string": "querystring", "qs": "querystring",
    "query": "querystring", "urlencoded": "querystring", "form": "querystring", "url": "querystring",
    "x-www-form-urlencoded": "querystring", "application/x-www-form-urlencoded": "querystring",
    "auto": "auto", "": "auto", "detect": "auto", "guess": "auto",
}

_FENCE_RE = re.compile(r"\A\s*```[ \t]*([\w.+-]*)[^\n]*\n(.*?)\n?[ \t]*```\s*\Z", re.S)


def _norm_format(value: Any) -> Optional[str]:
    key = str(value or "").strip().lower().lstrip("*").strip()
    if key.startswith(".") and key != ".env":
        key = key[1:]
    return FORMAT_ALIASES.get(key)


def _as_text(value: Any) -> str:
    """Text input, accepting a parsed object (the model sometimes passes one) by serializing it as JSON."""
    if value is None:
        return ""
    if isinstance(value, (dict, list)):
        return json.dumps(value, ensure_ascii=False, default=str)
    if isinstance(value, (bytes, bytearray)):
        return bytes(value).decode("utf-8", errors="replace")
    return str(value)


def _strip_fence(text: str) -> Tuple[str, str]:
    """Remove a surrounding Markdown code fence; returns (text, fence language)."""
    match = _FENCE_RE.match(text)
    if match:
        return match.group(2), match.group(1).lower()
    return text, ""


def _to_int(value: Any, default: int, low: int, high: int) -> int:
    try:
        number = int(float(str(value).strip())) if value not in (None, "") else default
    except (TypeError, ValueError):
        number = default
    return max(low, min(number, high))


def _to_bool(value: Any, default: bool) -> bool:
    if isinstance(value, bool):
        return value
    if value is None or value == "":
        return default
    if isinstance(value, (int, float)):
        return bool(value)
    text = str(value).strip().lower()
    if text in ("1", "true", "yes", "y", "on", "t"):
        return True
    if text in ("0", "false", "no", "n", "off", "f", "none", "null"):
        return False
    return default


def _line_snippet(text: str, line: int, column: Optional[int] = None) -> str:
    lines = text.splitlines()
    if not 1 <= line <= len(lines):
        return ""
    raw = lines[line - 1]
    if column is None or len(raw) <= 160:
        snippet = clip(raw, 160)
        if column is not None and 1 <= column <= len(raw) + 1:
            snippet += "\n" + " " * (column - 1) + "^"
        return snippet
    start = max(0, column - 80)
    piece = raw[start:start + 160]
    return ("…" if start else "") + piece + "\n" + " " * (column - 1 - start + (1 if start else 0)) + "^"


def _issue(message: str, line: Optional[int] = None, column: Optional[int] = None, **extra: Any) -> Dict[str, Any]:
    item: Dict[str, Any] = {}
    if line is not None:
        item["line"] = line
    if column is not None:
        item["column"] = column
    item["message"] = message
    item.update({k: v for k, v in extra.items() if v not in (None, "")})
    return item


def _save_output(tool: BaseTool, content: str, extension: str) -> str:
    folder = tool.ensure_output_dir()
    digest = hashlib.sha1(content.encode("utf-8", errors="replace")).hexdigest()[:12]
    path = os.path.join(folder, f"{tool.tool_name.lower()}_{digest}.{extension}")
    with open(path, "w", encoding="utf-8") as handle:
        handle.write(content)
    return os.path.abspath(path)


def _attach_output(tool: BaseTool, result: Dict[str, Any], output: str, extension: str) -> Dict[str, Any]:
    """Put ``output`` in the result, clipped; when clipped, also save it in full and return the file path."""
    result["output_chars"] = len(output)
    if len(output) <= OUTPUT_CHARS:
        result["output"] = output
        result["truncated"] = False
        return result
    result["output"] = clip(output, OUTPUT_CHARS)
    result["truncated"] = True
    try:
        result["file"] = _save_output(tool, output, extension)
    except OSError as exc:
        result["file_error"] = f"Could not save the full output: {exc.strerror or exc}."
    return result


class _Notes:
    """Ordered, de-duplicated notes about a conversion."""

    def __init__(self) -> None:
        self.items: List[str] = []
        self.lossy = False

    def add(self, text: str, lossy: bool = False) -> None:
        if text not in self.items and len(self.items) < 40:
            self.items.append(text)
        self.lossy = self.lossy or lossy


def _plain(data: Any, notes: Optional[_Notes] = None) -> Any:
    """``data`` as a tree of dict/list/str/int/float/bool/None/date/datetime/time: keys made strings, cycles cut,
    bytes base64-encoded. Raises ToolError when the tree is huge (e.g. a YAML alias bomb)."""
    budget = [MAX_PLAIN_NODES]
    active: set = set()

    def note(text: str, lossy: bool = True) -> None:
        if notes is not None:
            notes.add(text, lossy)

    def walk(value: Any) -> Any:
        budget[0] -= 1
        if budget[0] < 0:
            raise ToolError(f"The data has more than {MAX_PLAIN_NODES:,} values once aliases are expanded; "
                            "it is too large to process here.")
        if value is None or isinstance(value, (str, bool, int, float, _dt.date, _dt.time)):
            return value
        if isinstance(value, (bytes, bytearray)):
            note("Binary values were base64-encoded as text.")
            return base64.b64encode(bytes(value)).decode("ascii")
        if isinstance(value, dict):
            if id(value) in active:
                note("A recursive reference (YAML alias to itself) was replaced by a placeholder.")
                return "<recursive reference>"
            active.add(id(value))
            out: Dict[str, Any] = {}
            for key, item in value.items():
                if not isinstance(key, str):
                    note("Non-string keys (numbers, booleans, null, dates) became strings.")
                    key = _key_text(key)
                out[key] = walk(item)
            active.discard(id(value))
            return out
        if isinstance(value, (list, tuple, set, frozenset)):
            if id(value) in active:
                note("A recursive reference (YAML alias to itself) was replaced by a placeholder.")
                return "<recursive reference>"
            active.add(id(value))
            items = sorted(value, key=str) if isinstance(value, (set, frozenset)) else value
            out_list = [walk(item) for item in items]
            active.discard(id(value))
            return out_list
        note(f"Values of type {type(value).__name__} were written as text.")
        return str(value)

    return walk(data)


def _key_text(key: Any) -> str:
    if key is None:
        return "null"
    if isinstance(key, bool):
        return "true" if key else "false"
    if isinstance(key, (_dt.date, _dt.time)):
        return key.isoformat()
    if isinstance(key, tuple):
        return json.dumps(list(key), default=str)
    return str(key)


def _jsonable(data: Any, notes: Optional[_Notes] = None) -> Any:
    """A plain tree (see :func:`_plain`) made JSON-safe: dates as ISO strings, NaN/Infinity as strings."""
    def note(text: str) -> None:
        if notes is not None:
            notes.add(text, True)

    def walk(value: Any) -> Any:
        if isinstance(value, dict):
            return {key: walk(item) for key, item in value.items()}
        if isinstance(value, list):
            return [walk(item) for item in value]
        if isinstance(value, (_dt.date, _dt.time)):
            note("Dates and times became ISO 8601 strings (JSON has no date type).")
            return value.isoformat()
        if isinstance(value, float) and not math.isfinite(value):
            note("NaN/Infinity became strings (JSON has no such numbers).")
            return "NaN" if math.isnan(value) else ("Infinity" if value > 0 else "-Infinity")
        return value

    return walk(data)


def _json_view(data: Any, limit: int = 3000) -> str:
    try:
        return clip(json.dumps(_jsonable(_plain(data)), ensure_ascii=False, indent=2), limit)
    except ToolError as exc:
        return str(exc)


def _summary(data: Any) -> Dict[str, Any]:
    if isinstance(data, dict):
        keys = [str(k) for k in data.keys()]
        return {"type": "object", "keys": len(keys), "top_level_keys": keys[:40]}
    if isinstance(data, list):
        return {"type": "array", "length": len(data)}
    return {"type": _type_name(data)}


def _type_name(value: Any) -> str:
    if value is None:
        return "null"
    if isinstance(value, bool):
        return "boolean"
    if isinstance(value, (int, float)):
        return "number"
    if isinstance(value, str):
        return "string"
    if isinstance(value, dict):
        return "object"
    if isinstance(value, list):
        return "array"
    if isinstance(value, _dt.datetime):
        return "datetime"
    if isinstance(value, _dt.date):
        return "date"
    if isinstance(value, _dt.time):
        return "time"
    return type(value).__name__


# --------------------------------------------------------------------------- #
# Format detection
# --------------------------------------------------------------------------- #
_SECTION_RE = re.compile(r"^\s*\[\[?\s*[^\[\]=]+?\s*\]\]?\s*(?:[#;].*)?$")
_ENV_LINE_RE = re.compile(r"^\s*(?:export\s+)?[A-Za-z_][A-Za-z0-9_.-]*[ \t]*=")
_TOML_KV_RE = re.compile(r"""^\s*(?:[A-Za-z0-9_-]+|"[^"]*"|'[^']*')(?:\s*\.\s*(?:[A-Za-z0-9_-]+|"[^"]*"|'[^']*'))*"""
                         r"""\s*=\s*\S""")
_YAML_LINE_RE = re.compile(r"^\s*(?:- |-$|---|\.\.\.$|[^\s=#,][^=]*?:(?:\s|$))")
_QS_RE = re.compile(r"^\??[^=&\s]+=[^&\s]*(?:&[^=&\s]+(?:=[^&\s]*)?)*&?$")
_NUMBER_RE = re.compile(r"^-?(?:0|[1-9]\d*)(?:\.\d+)?(?:[eE][+-]?\d+)?$")


def _toml_ok(text: str) -> bool:
    try:
        tomllib.loads(text)
        return True
    except (tomllib.TOMLDecodeError, ValueError):
        return False


def _ini_ok(text: str) -> bool:
    parser = configparser.ConfigParser(interpolation=None, strict=False, default_section="\x00")
    try:
        parser.read_string(text)
        return True
    except configparser.Error:
        return False


def _csv_delimiter(lines: List[str]) -> Optional[str]:
    sample = lines[:20]
    if len(sample) < 2:
        return None
    best = None
    for delimiter in (",", "\t", ";", "|"):
        if not any(delimiter in line for line in sample):
            continue
        try:
            counts = {len(row) for row in csv.reader(sample, delimiter=delimiter)}
        except csv.Error:
            continue
        if len(counts) == 1 and counts.pop() >= 2:
            best = best or delimiter
    return best


def _detect_format(text: str, allowed: Tuple[str, ...]) -> Tuple[str, str]:
    """Best guess of the format of ``text`` among ``allowed``; returns (format, reason)."""
    stripped = text.strip()
    if not stripped:
        return (allowed[0], "the text is empty")
    first = stripped[0]
    if "xml" in allowed and first == "<":
        return "xml", "it starts with '<'"
    if "json" in allowed and (first in "{[\"" or _NUMBER_RE.match(stripped) or stripped in ("true", "false", "null")):
        try:
            json.loads(stripped)
            return "json", "it parses as JSON"
        except (ValueError, RecursionError):
            if first == "{":
                return "json", "it starts with '{'"
    lines = [line for line in stripped.splitlines() if line.strip() and not line.lstrip().startswith(("#", ";"))]
    if "querystring" in allowed and len(lines) == 1 and (_QS_RE.match(stripped) or (
            "://" in stripped and "?" in stripped and "=" in stripped and " " not in stripped)):
        return "querystring", "it is a single line of key=value pairs joined by '&'"
    if not lines:
        return ("yaml" if "yaml" in allowed else allowed[0]), "the text holds only comments"
    if any(_SECTION_RE.match(line) for line in lines) and ("toml" in allowed or "ini" in allowed):
        if "toml" in allowed and _toml_ok(stripped):
            return "toml", "it has [table] headers and parses as TOML"
        quoted = sum(1 for line in lines if re.search(r"=\s*[\"'\[{]", line))
        if "toml" in allowed and (quoted * 2 >= len(lines) - sum(1 for line in lines if _SECTION_RE.match(line))
                                  or "[[" in stripped or "ini" not in allowed):
            return "toml", "it has [table] headers and quoted values"
        if "ini" in allowed and _ini_ok(stripped):
            return "ini", "it has [section] headers and parses as INI"
        if "ini" in allowed:
            return "ini", "it has [section] headers"
    env_like = sum(1 for line in lines if _ENV_LINE_RE.match(line) or line[:1].isspace()) * 4 >= len(lines) * 3
    if "env" in allowed and env_like:
        exported = any(re.match(r"^\s*export\s", line) for line in lines)
        keys = [line.split("=", 1)[0].replace("export ", "").strip() for line in lines if "=" in line]
        if exported or all(key.upper() == key for key in keys) or not _toml_ok(stripped):
            return "env", "every line is KEY=value"
    yaml_lines = sum(1 for line in lines if _YAML_LINE_RE.match(line))
    if "yaml" in allowed and (lines[0].startswith("---") or yaml_lines * 2 > len(lines)):
        return "yaml", "it has 'key: value' or '- item' lines"
    if "csv" in allowed or "tsv" in allowed:
        delimiter = _csv_delimiter(stripped.splitlines())
        if delimiter:
            if delimiter == "\t" and "tsv" in allowed:
                return "tsv", "its lines have the same number of tab-separated fields"
            if "csv" in allowed:
                return "csv", f"its lines have the same number of {delimiter!r}-separated fields"
    if "toml" in allowed and all(_TOML_KV_RE.match(line) or line[:1].isspace() for line in lines) \
            and _toml_ok(stripped):
        return "toml", "every line is key = value and it parses as TOML"
    if "env" in allowed and env_like:
        return "env", "every line is KEY=value"
    if "yaml" in allowed:
        return "yaml", "no other format matched; YAML accepts most text"
    return allowed[0], "no format matched clearly"


# --------------------------------------------------------------------------- #
# JSON parsing with positions, duplicate keys and JSON Lines
# --------------------------------------------------------------------------- #
class _JsonParse:
    def __init__(self) -> None:
        self.data: Any = None
        self.ok = False
        self.json_lines = 0
        self.error: Optional[Dict[str, Any]] = None
        self.hints: List[str] = []
        self.warnings: List[Dict[str, Any]] = []


def _dup_key_lines(text: str, key: str) -> List[int]:
    pattern = re.compile(re.escape(json.dumps(key)) + r"\s*:")
    lines = []
    for match in pattern.finditer(text):
        lines.append(text.count("\n", 0, match.start()) + 1)
        if len(lines) >= 5:
            break
    return lines


def _json_hints(text: str, message: str, line: int) -> List[str]:
    hints = []
    row = text.splitlines()[line - 1] if 0 < line <= len(text.splitlines()) else ""
    if "trailing comma" in message.lower():
        hints.append("Remove the comma before the closing bracket or brace: JSON does not allow trailing commas.")
    if re.search(r"(^|\s)//|/\*", row) or re.search(r"(?m)^\s*(//|/\*)", text):
        hints.append("JSON does not allow comments (// or /* */); remove them, or use JSON5/JSONC tooling.")
    if "property name enclosed in double quotes" in message or ("'" in row and '"' not in row):
        hints.append("JSON needs double quotes around keys and strings; single quotes and bare keys are invalid.")
    if re.search(r"\b(True|False|None)\b", row):
        hints.append("Use true, false and null: True/False/None are Python, not JSON.")
    if message.startswith("Extra data"):
        hints.append("There is more than one top-level value: wrap them in an array, or send one JSON value per "
                     "line (JSON Lines).")
    if message.startswith("Expecting value") and line == 1 and not text.strip():
        hints.append("The text is empty.")
    if message.startswith("Unterminated string") or message.startswith("Invalid control character"):
        hints.append("A string is not closed on its line; newlines inside strings must be written as \\n.")
    return hints


def _parse_json(text: str, allow_lines: bool = True) -> _JsonParse:
    result = _JsonParse()
    if text.startswith("\ufeff"):
        text = text[1:]
        result.warnings.append(_issue("The text starts with a byte order mark (BOM), which was ignored; some "
                                      "parsers reject it.", 1, 1))
    duplicates: List[str] = []
    constants: List[str] = []

    def pairs_hook(pairs: List[Tuple[str, Any]]) -> Dict[str, Any]:
        out: Dict[str, Any] = {}
        for key, value in pairs:
            if key in out and len(duplicates) < MAX_ISSUES:
                duplicates.append(key)
            out[key] = value
        return out

    def constant_hook(name: str) -> float:
        constants.append(name)
        return {"NaN": math.nan, "Infinity": math.inf, "-Infinity": -math.inf}[name]

    def loads(chunk: str) -> Any:
        return json.loads(chunk, object_pairs_hook=pairs_hook, parse_constant=constant_hook)

    try:
        result.data = loads(text)
        result.ok = True
    except RecursionError:
        result.error = _issue("The JSON is nested too deeply to parse.")
        return result
    except json.JSONDecodeError as exc:
        if allow_lines and exc.msg.startswith("Extra data"):
            records = []
            try:
                for row in text.splitlines():
                    if row.strip():
                        records.append(loads(row))
            except (json.JSONDecodeError, RecursionError):
                records = []
            if len(records) >= 2:
                result.data, result.ok, result.json_lines = records, True, len(records)
        if not result.ok:
            duplicates.clear()
            result.error = _issue(exc.msg, exc.lineno, exc.colno, context=_line_snippet(text, exc.lineno, exc.colno))
            result.hints = _json_hints(text, exc.msg, exc.lineno)
            return result
    for key in dict.fromkeys(duplicates):
        lines = _dup_key_lines(text, key)
        result.warnings.append(_issue(f"Duplicate key {key!r} in one object: most parsers keep the last value.",
                                      lines[-1] if lines else None, lines=lines or None))
    for name in dict.fromkeys(constants):
        result.warnings.append(_issue(f"{name} is not valid JSON (Python accepts it; most parsers do not)."))
    return result


# --------------------------------------------------------------------------- #
# JSONPath subset
# --------------------------------------------------------------------------- #
class _PathSyntaxError(ValueError):
    pass


_NAME_RE = re.compile(r"[^.\[\]\s()'\"=<>!&|,*?@:]+")
_INT_RE = re.compile(r"-?\d+")
_FILTER_NUMBER_RE = re.compile(r"-?(?:\d+\.?\d*|\.\d+)(?:[eE][+-]?\d+)?")
_IDENT_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")


class _PathParser:
    """Parses the supported JSONPath subset into segments: (``"child"`` | ``"descendant"``, [selectors])."""

    def __init__(self, path: str) -> None:
        path = path.strip()
        if not path:
            raise _PathSyntaxError("The query is empty; start it with $, e.g. $.store.book[0].title.")
        if path[0] != "$":
            path = ("$" + path) if path[0] in ".[" else ("$." + path)
        self.text = path
        self.i = 1

    # -- helpers --
    def error(self, message: str) -> _PathSyntaxError:
        return _PathSyntaxError(f"{message} at position {self.i} of {self.text!r}.")

    def peek(self, count: int = 1) -> str:
        return self.text[self.i:self.i + count]

    def skip_ws(self) -> None:
        while self.i < len(self.text) and self.text[self.i].isspace():
            self.i += 1

    def expect(self, token: str) -> None:
        self.skip_ws()
        if not self.text.startswith(token, self.i):
            raise self.error(f"Expected {token!r}")
        self.i += len(token)

    # -- path --
    def parse(self) -> List[Tuple[str, List[Tuple[Any, ...]]]]:
        segments: List[Tuple[str, List[Tuple[Any, ...]]]] = []
        while True:
            self.skip_ws()
            if self.i >= len(self.text):
                return segments
            if self.peek(2) == "..":
                self.i += 2
                if self.peek() == "[":
                    segments.append(("descendant", self.bracket()))
                elif self.peek() == "*":
                    self.i += 1
                    segments.append(("descendant", [("wildcard",)]))
                else:
                    segments.append(("descendant", [("name", self.name())]))
            elif self.peek() == ".":
                self.i += 1
                if self.peek() == "*":
                    self.i += 1
                    segments.append(("child", [("wildcard",)]))
                else:
                    segments.append(("child", [("name", self.name())]))
            elif self.peek() == "[":
                segments.append(("child", self.bracket()))
            else:
                raise self.error(f"Unexpected {self.peek()!r}")

    def name(self) -> str:
        match = _NAME_RE.match(self.text, self.i)
        if not match:
            raise self.error("Expected a member name (quote unusual names: ['my key'])")
        self.i = match.end()
        return match.group(0)

    def string(self) -> str:
        quote = self.text[self.i]
        self.i += 1
        out = []
        escapes = {"n": "\n", "t": "\t", "r": "\r", "b": "\b", "f": "\f", "/": "/", "\\": "\\", "'": "'", '"': '"'}
        while self.i < len(self.text):
            ch = self.text[self.i]
            if ch == "\\" and self.i + 1 < len(self.text):
                nxt = self.text[self.i + 1]
                if nxt == "u" and re.fullmatch(r"[0-9a-fA-F]{4}", self.text[self.i + 2:self.i + 6] or ""):
                    out.append(chr(int(self.text[self.i + 2:self.i + 6], 16)))
                    self.i += 6
                    continue
                out.append(escapes.get(nxt, nxt))
                self.i += 2
                continue
            if ch == quote:
                self.i += 1
                return "".join(out)
            out.append(ch)
            self.i += 1
        raise self.error("Unterminated string")

    def bracket(self) -> List[Tuple[Any, ...]]:
        self.i += 1  # '['
        self.skip_ws()
        if self.peek() == "?":
            self.i += 1
            expression = self.or_expr()
            self.expect("]")
            return [("filter", expression)]
        selectors: List[Tuple[Any, ...]] = []
        while True:
            self.skip_ws()
            ch = self.peek()
            if ch in ("'", '"'):
                selectors.append(("name", self.string()))
            elif ch == "*":
                self.i += 1
                selectors.append(("wildcard",))
            elif ch == ":" or _INT_RE.match(self.text, self.i):
                selectors.append(self.index_or_slice())
            elif ch == "]":
                raise self.error("Empty brackets")
            else:
                raise self.error("Expected 'name', an index, a slice, * or ?(filter) inside brackets "
                                 "(quote names: ['key'])")
            self.skip_ws()
            if self.peek() == ",":
                self.i += 1
                continue
            self.expect("]")
            return selectors

    def int_or_none(self) -> Optional[int]:
        self.skip_ws()
        match = _INT_RE.match(self.text, self.i)
        if not match:
            return None
        self.i = match.end()
        return int(match.group(0))

    def index_or_slice(self) -> Tuple[Any, ...]:
        start = self.int_or_none()
        self.skip_ws()
        if self.peek() != ":":
            if start is None:
                raise self.error("Expected an index")
            return ("index", start)
        self.i += 1
        end = self.int_or_none()
        step = None
        self.skip_ws()
        if self.peek() == ":":
            self.i += 1
            step = self.int_or_none()
        if step == 0:
            raise self.error("A slice step cannot be 0")
        return ("slice", start, end, step)

    # -- filter expressions --
    def or_expr(self) -> Tuple[Any, ...]:
        left = self.and_expr()
        while True:
            self.skip_ws()
            if self.peek(2) == "||":
                self.i += 2
                left = ("or", left, self.and_expr())
            else:
                return left

    def and_expr(self) -> Tuple[Any, ...]:
        left = self.not_expr()
        while True:
            self.skip_ws()
            if self.peek(2) == "&&":
                self.i += 2
                left = ("and", left, self.not_expr())
            else:
                return left

    def not_expr(self) -> Tuple[Any, ...]:
        self.skip_ws()
        if self.peek() == "!" and self.peek(2) != "!=":
            self.i += 1
            return ("not", self.not_expr())
        if self.peek() == "(":
            self.i += 1
            inner = self.or_expr()
            self.expect(")")
            return inner
        return self.comparison()

    def comparison(self) -> Tuple[Any, ...]:
        left = self.operand()
        self.skip_ws()
        for op in ("==", "!=", "<=", ">=", "<", ">", "="):
            if self.text.startswith(op, self.i):
                self.i += len(op)
                if op == "=":
                    if self.peek() == "~":
                        raise self.error("Regular-expression filters (=~) are not supported")
                    op = "=="
                return ("cmp", op, left, self.operand())
        if left[0] == "path":
            return ("exists", left)
        return ("truthy", left)

    def operand(self) -> Tuple[Any, ...]:
        self.skip_ws()
        ch = self.peek()
        if ch in ("@", "$"):
            self.i += 1
            steps: List[Any] = []
            while True:
                if self.peek() == "." and self.peek(2) != "..":
                    self.i += 1
                    steps.append(self.name())
                elif self.peek() == "[":
                    self.i += 1
                    self.skip_ws()
                    if self.peek() in ("'", '"'):
                        steps.append(self.string())
                    else:
                        value = self.int_or_none()
                        if value is None:
                            raise self.error("Inside a filter only ['name'] and [index] steps are supported")
                        steps.append(value)
                    self.expect("]")
                else:
                    break
            return ("path", ch, tuple(steps))
        if ch in ("'", '"'):
            return ("literal", self.string())
        for word, value in (("true", True), ("false", False), ("null", None)):
            if self.text.startswith(word, self.i) and not self.text[self.i + len(word):self.i + len(word) + 1].isalnum():
                self.i += len(word)
                return ("literal", value)
        match = _FILTER_NUMBER_RE.match(self.text, self.i)
        if match:
            self.i = match.end()
            number = float(match.group(0))
            return ("literal", int(number) if number.is_integer() and re.fullmatch(r"-?\d+", match.group(0))
                    else number)
        raise self.error("Expected @.member, a number, a 'string', true, false or null in the filter")


def _is_number(value: Any) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def _json_equal(a: Any, b: Any) -> bool:
    if isinstance(a, bool) or isinstance(b, bool):
        return isinstance(a, bool) and isinstance(b, bool) and a == b
    if _is_number(a) and _is_number(b):
        return a == b
    if type(a) is not type(b):
        return False
    return a == b


def _resolve_operand(operand: Tuple[Any, ...], current: Any, root: Any) -> Any:
    if operand[0] == "literal":
        return operand[1]
    value = current if operand[1] == "@" else root
    for step in operand[2]:
        if isinstance(step, str) and isinstance(value, dict) and step in value:
            value = value[step]
        elif isinstance(step, int) and isinstance(value, list) and -len(value) <= step < len(value):
            value = value[step]
        elif isinstance(step, str) and step == "length" and isinstance(value, (list, str, dict)):
            value = len(value)
        else:
            return _MISSING
    return value


def _evaluate(expression: Tuple[Any, ...], current: Any, root: Any) -> bool:
    kind = expression[0]
    if kind == "or":
        return _evaluate(expression[1], current, root) or _evaluate(expression[2], current, root)
    if kind == "and":
        return _evaluate(expression[1], current, root) and _evaluate(expression[2], current, root)
    if kind == "not":
        return not _evaluate(expression[1], current, root)
    if kind == "exists":
        return _resolve_operand(expression[1], current, root) is not _MISSING
    if kind == "truthy":
        return bool(_resolve_operand(expression[1], current, root))
    _, op, left_op, right_op = expression
    left = _resolve_operand(left_op, current, root)
    right = _resolve_operand(right_op, current, root)
    if left is _MISSING or right is _MISSING:
        if op == "==":
            return left is right
        if op == "!=":
            return left is not right
        return False
    if op == "==":
        return _json_equal(left, right)
    if op == "!=":
        return not _json_equal(left, right)
    if not ((_is_number(left) and _is_number(right)) or (isinstance(left, str) and isinstance(right, str))):
        return False
    if op == "<":
        return left < right
    if op == "<=":
        return left <= right
    if op == ">":
        return left > right
    return left >= right


Node = Tuple[Tuple[Any, ...], Any]


def _children(path: Tuple[Any, ...], value: Any) -> Iterator[Node]:
    if isinstance(value, dict):
        for key, item in value.items():
            yield path + (key,), item
    elif isinstance(value, list):
        for index, item in enumerate(value):
            yield path + (index,), item


def _descendants(path: Tuple[Any, ...], value: Any) -> Iterator[Node]:
    """The node and all nodes below it, in document order."""
    stack = [(path, value)]
    while stack:
        node = stack.pop()
        yield node
        stack.extend(reversed(list(_children(*node))))


def _select(selector: Tuple[Any, ...], path: Tuple[Any, ...], value: Any, root: Any) -> Iterator[Node]:
    kind = selector[0]
    if kind == "name":
        if isinstance(value, dict) and selector[1] in value:
            yield path + (selector[1],), value[selector[1]]
    elif kind == "wildcard":
        yield from _children(path, value)
    elif kind == "index":
        if isinstance(value, list):
            index = selector[1]
            if index < 0:
                index += len(value)
            if 0 <= index < len(value):
                yield path + (index,), value[index]
    elif kind == "slice":
        if isinstance(value, list):
            for index in range(*slice(selector[1], selector[2], selector[3]).indices(len(value))):
                yield path + (index,), value[index]
    elif kind == "filter":
        for child_path, child in _children(path, value):
            if _evaluate(selector[1], child, root):
                yield child_path, child


def run_jsonpath(data: Any, query: str, max_nodes: int = MAX_NODES) -> Tuple[List[Node], bool]:
    """Evaluate ``query`` on ``data``; returns (matches as (path tuple, value), whether results were capped)."""
    segments = _PathParser(query).parse()
    nodes: List[Node] = [((), data)]
    capped = False
    for kind, selectors in segments:
        out: List[Node] = []
        sources = (node for start in nodes for node in _descendants(*start)) if kind == "descendant" else iter(nodes)
        for path, value in sources:
            for selector in selectors:
                for match in _select(selector, path, value, data):
                    out.append(match)
                    if len(out) >= max_nodes:
                        capped = True
                        break
                if capped:
                    break
            if capped:
                break
        nodes = out
        if not nodes:
            break
    return nodes, capped


def format_path(path: Tuple[Any, ...]) -> str:
    parts = ["$"]
    for step in path:
        if isinstance(step, int):
            parts.append(f"[{step}]")
        elif _IDENT_RE.match(step):
            parts.append(f".{step}")
        else:
            parts.append("['" + step.replace("\\", "\\\\").replace("'", "\\'") + "']")
    return "".join(parts)


def _json_stats(data: Any) -> Dict[str, Any]:
    counts = {"objects": 0, "arrays": 0, "keys": 0, "strings": 0, "numbers": 0, "booleans": 0, "nulls": 0}
    key_names: Counter = Counter()
    max_depth = 0
    longest_array = 0
    stack: List[Tuple[Any, int]] = [(data, 1)]
    while stack:
        value, depth = stack.pop()
        if isinstance(value, dict):
            counts["objects"] += 1
            counts["keys"] += len(value)
            key_names.update(value.keys())
            max_depth = max(max_depth, depth)
            stack.extend((item, depth + 1) for item in value.values())
        elif isinstance(value, list):
            counts["arrays"] += 1
            longest_array = max(longest_array, len(value))
            max_depth = max(max_depth, depth)
            stack.extend((item, depth + 1) for item in value)
        elif value is None:
            counts["nulls"] += 1
        elif isinstance(value, bool):
            counts["booleans"] += 1
        elif isinstance(value, (int, float)):
            counts["numbers"] += 1
        else:
            counts["strings"] += 1
    stats: Dict[str, Any] = {"top_level_type": _type_name(data), "depth": max_depth, **counts,
                             "values": counts["strings"] + counts["numbers"] + counts["booleans"] + counts["nulls"],
                             "distinct_key_names": len(key_names), "longest_array": longest_array}
    if isinstance(data, dict):
        stats["top_level_keys"] = [str(k) for k in list(data.keys())[:50]]
    elif isinstance(data, list):
        stats["top_level_length"] = len(data)
        types = Counter(_type_name(item) for item in data)
        stats["item_types"] = dict(types.most_common())
    if key_names:
        stats["common_keys"] = [{"key": key, "count": count} for key, count in key_names.most_common(10)]
    return stats


# --------------------------------------------------------------------------- #
# JSON_Query_Tool
# --------------------------------------------------------------------------- #
class JSON_Query_Tool(BaseTool):
    tool_category = "Software engineering"
    load_with_all = False

    def __init__(self) -> None:
        super().__init__(
            tool_name="JSON_Query_Tool",
            tool_description="Validates, pretty-prints, minifies and summarizes JSON text (also JSON Lines), and "
                             "extracts values with a JSONPath subset: $.a.b, ['key'], [0], [-1], [*], ..key "
                             "(recursive), slices [0:3], unions [0,2] and filters like [?(@.price < 10)], "
                             "[?(@.tags)], [?(@.name == 'x' && @.age >= 18)]. Use it to find fields in an API "
                             "response or a big JSON document, or to locate a syntax error by line and column. For "
                             "YAML/TOML/INI/.env use Config_Validator_Tool; to convert formats use "
                             "Data_Format_Converter_Tool.",
            tool_version="1.0.0",
            input_types={
                "json_text": "str - The JSON document (or JSON Lines: one value per line). A Markdown code fence "
                             "around it is ignored. At most 2,000,000 characters.",
                "query": "str - JSONPath, e.g. \"$.store.book[?(@.price < 10)].title\" or \"$..id\". Optional.",
                "action": "str - One of 'validate', 'format', 'minify', 'query', 'stats'. Default: 'query' when a "
                          "query is given, else 'validate'.",
                "indent": "int - Indentation for 'format' (default 2, 0-8).",
                "sort_keys": "bool - Sort object keys when formatting (default False).",
                "limit": "int - Maximum matches returned for 'query' (default 200, at most 200).",
            },
            output_type="dict - validate: {'valid', 'error': {'line', 'column', 'message', 'context'}, 'hints', "
                        "'warnings'}; query: {'count', 'matches': [{'path', 'value'}], 'truncated'}; format/minify: "
                        "{'output', 'output_chars', 'file' when long}; stats: {'depth', 'objects', 'arrays', 'keys', "
                        "'values', 'top_level_keys', ...}. {'error': ...} on bad input.",
            demo_commands=[
                {"command": 'execution = tool.execute(json_text=\'{"store": {"book": [{"title": "A", "price": 8}, '
                            '{"title": "B", "price": 12}]}}\', query="$.store.book[?(@.price < 10)].title")',
                 "description": "Titles of the books cheaper than 10."},
                {"command": 'execution = tool.execute(json_text=api_response_text, query="$..id")',
                 "description": "Every 'id' anywhere in the document, with its path."},
                {"command": 'execution = tool.execute(json_text=\'{"a": 1,}\', action="validate")',
                 "description": "Find where the JSON is invalid (line, column, hint)."},
                {"command": 'execution = tool.execute(json_text=big_json, action="stats")',
                 "description": "Depth, counts and top-level keys of a large document."},
            ],
            user_metadata={
                "limitation": "JSONPath subset only: no functions (length(), match()), no regex filters, no script "
                              "expressions; inside filters only @.name, @['name'], @[index] and $... paths. "
                              "[?(@.x)] tests that the member exists (even if null or empty). Comparisons with < > "
                              "only match numbers with numbers and strings with strings. At most 200 matches are "
                              "returned and long values are previewed.",
                "best_practice": "Run action='stats' first on an unknown document to see its keys, then query. Use "
                                 "$..key to find a field whose location you do not know. Paths in the results can be "
                                 "reused as queries.",
            },
        )

    def execute(self, json_text: Any = "", query: str = "", action: str = "", indent: Any = 2,
                sort_keys: Any = False, limit: Any = MAX_MATCHES) -> Dict[str, Any]:
        text, _ = _strip_fence(_as_text(json_text))
        query = str(query or "").strip()
        action = str(action or "").strip().lower() or ("query" if query else "validate")
        action = {"pretty": "format", "prettify": "format", "beautify": "format", "compact": "minify",
                  "check": "validate", "lint": "validate", "summary": "stats", "summarize": "stats",
                  "jsonpath": "query", "extract": "query", "select": "query"}.get(action, action)
        if action not in ("validate", "format", "minify", "query", "stats"):
            return error_result(f"Unknown action {action!r}: use validate, format, minify, query or stats.")
        if not text.strip():
            return error_result("Give the JSON document in json_text.")
        if len(text) > MAX_JSON_CHARS:
            return error_result(f"The JSON is {len(text):,} characters; the limit is {MAX_JSON_CHARS:,}.")
        if action == "query" and not query:
            return error_result("Give a JSONPath query, e.g. query=\"$.items[*].name\".")

        parsed = _parse_json(text)
        extra: Dict[str, Any] = {}
        if parsed.json_lines:
            extra["note"] = f"Parsed as JSON Lines: {parsed.json_lines} values, one per line, queried as an array."
        if parsed.warnings:
            extra["warnings"] = parsed.warnings[:MAX_ISSUES]

        if action == "validate":
            if not parsed.ok:
                return {"valid": False, "error": parsed.error, "hints": parsed.hints, **extra}
            return {"valid": True, "format": "json_lines" if parsed.json_lines else "json",
                    "size_chars": len(text), **_summary(parsed.data), **extra}

        if not parsed.ok:
            error = parsed.error or {}
            where = f" at line {error.get('line')}, column {error.get('column')}" if error.get("line") else ""
            return error_result(f"Invalid JSON{where}: {error.get('message')}.", line=error.get("line"),
                                column=error.get("column"), context=error.get("context"), hints=parsed.hints)

        if action == "stats":
            return {**_json_stats(parsed.data), "size_chars": len(text), **extra}

        if action in ("format", "minify"):
            indent_value = _to_int(indent, 2, 0, 8)
            try:
                if action == "minify":
                    output = json.dumps(parsed.data, ensure_ascii=False, separators=(",", ":"),
                                        sort_keys=_to_bool(sort_keys, False))
                else:
                    output = json.dumps(parsed.data, ensure_ascii=False, indent=indent_value or None,
                                        sort_keys=_to_bool(sort_keys, False))
            except (TypeError, ValueError, RecursionError) as exc:
                return error_result(f"Could not serialize the JSON: {exc}.")
            result: Dict[str, Any] = {"action": action, "input_chars": len(text)}
            if parsed.json_lines and action == "minify":
                output = "\n".join(json.dumps(item, ensure_ascii=False, separators=(",", ":"))
                                   for item in parsed.data)
                extra["note"] = f"Minified as JSON Lines: {parsed.json_lines} lines."
            return {**_attach_output(self, result, output, "json"), **extra}

        # query
        limit_value = _to_int(limit, MAX_MATCHES, 1, MAX_MATCHES)
        try:
            matches, capped = run_jsonpath(parsed.data, query)
        except _PathSyntaxError as exc:
            return error_result(f"Invalid JSONPath: {exc}", supported="$, .key, ['key'], [0], [-1], [*], ..key, "
                                "[0:3], [0,2], [?(@.price < 10)], [?(@.tags)], [?(@.name == 'x')], && || !")
        except RecursionError:
            return error_result("The filter expression is nested too deeply.")
        result = {"query": query, "count": len(matches), "returned": 0, "matches": []}
        budget = MATCH_BUDGET_CHARS
        total = 0
        for path, value in matches[:limit_value]:
            if total > MATCH_TOTAL_CHARS:
                budget = 0
                break
            item: Dict[str, Any] = {"path": format_path(path)}
            if budget > 0:
                try:
                    encoded = json.dumps(value, ensure_ascii=False)
                except (TypeError, ValueError):
                    encoded = json.dumps(_jsonable(_plain(value)), ensure_ascii=False)
                if len(encoded) <= MATCH_VALUE_CHARS and len(encoded) <= budget:
                    item["value"] = value
                    budget -= len(encoded)
                else:
                    preview = clip(encoded, min(MATCH_VALUE_CHARS, max(200, budget)))
                    item.update({"value_preview": preview, "value_type": _type_name(value), "value_chars": len(encoded)})
                    budget -= len(preview)
            else:
                item["value_type"] = _type_name(value)
            total += len(json.dumps(item, ensure_ascii=False, default=str)) + 2
            result["matches"].append(item)
        result["returned"] = len(result["matches"])
        result["truncated"] = capped or len(matches) > limit_value or budget <= 0
        if capped:
            result["note"] = f"Stopped after {MAX_NODES:,} intermediate nodes; narrow the query."
        elif budget <= 0:
            result["note"] = ("Match values exceeded the size budget: later matches list only their path and type, "
                              "and the list stops once the result is full. Query a narrower path to see them.")
        if not matches:
            result["hint"] = self._no_match_hint(parsed.data, query)
        return {**result, **extra}

    @staticmethod
    def _no_match_hint(data: Any, query: str) -> str:
        if isinstance(data, dict):
            keys = ", ".join(list(map(str, data.keys()))[:20])
            return f"Nothing matched. The top level is an object with keys: {keys}. Try $..name to search deeper."
        if isinstance(data, list):
            return (f"Nothing matched. The top level is an array of {len(data)} items; start the query with "
                    "$[*] or $[0].")
        return f"Nothing matched: the document is a single {_type_name(data)}."


# --------------------------------------------------------------------------- #
# Config validation
# --------------------------------------------------------------------------- #
class _CheckingLoader(yaml.SafeLoader):
    """SafeLoader that records duplicate keys and YAML 1.1 surprises with their line numbers."""

    def __init__(self, stream: str) -> None:
        super().__init__(stream)
        self.issues: List[Dict[str, Any]] = []
        self.surprises: List[Dict[str, Any]] = []

    def construct_mapping(self, node: yaml.Node, deep: bool = False) -> Dict[Any, Any]:
        if isinstance(node, yaml.MappingNode):
            seen: Dict[Any, int] = {}
            for key_node, _ in node.value:
                if key_node.tag == "tag:yaml.org,2002:merge":
                    continue
                if isinstance(key_node, yaml.ScalarNode):
                    key: Any = (key_node.tag, key_node.value)
                    label = key_node.value
                else:
                    continue
                line = key_node.start_mark.line + 1
                if key in seen and len(self.issues) < MAX_ISSUES:
                    self.issues.append(_issue(f"Duplicate key {label!r} (first defined on line {seen[key]}); "
                                              "YAML requires unique keys and PyYAML silently keeps the last value.",
                                              line, key_node.start_mark.column + 1))
                seen.setdefault(key, line)
        return super().construct_mapping(node, deep=deep)


def _surprise(loader: _CheckingLoader, node: yaml.Node, message: str) -> None:
    if node.style is None and len(loader.surprises) < MAX_ISSUES:  # plain (unquoted) scalars only
        loader.surprises.append(_issue(message, node.start_mark.line + 1, node.start_mark.column + 1))


def _construct_bool(loader: _CheckingLoader, node: yaml.Node) -> bool:
    value = loader.construct_scalar(node)
    result = yaml.SafeLoader.construct_yaml_bool(loader, node)
    if str(value).lower() not in ("true", "false"):
        _surprise(loader, node, f"Unquoted {value!r} is read as the boolean {str(result).lower()} (YAML 1.1); "
                                f"quote it if you meant the string.")
    return result


def _construct_int(loader: _CheckingLoader, node: yaml.Node) -> int:
    value = str(loader.construct_scalar(node))
    result = yaml.SafeLoader.construct_yaml_int(loader, node)
    digits = value.lstrip("+-").replace("_", "")
    if ":" in value:
        _surprise(loader, node, f"Unquoted {value!r} is read as the base-60 number {result} (YAML 1.1); quote it.")
    elif len(digits) > 1 and digits.startswith("0") and digits[1:2].isdigit():
        _surprise(loader, node, f"Unquoted {value!r} is read as the octal number {result} (YAML 1.1); quote it if "
                                "it is an identifier or a zip code.")
    return result


def _construct_float(loader: _CheckingLoader, node: yaml.Node) -> float:
    value = str(loader.construct_scalar(node))
    result = yaml.SafeLoader.construct_yaml_float(loader, node)
    if ":" in value:
        _surprise(loader, node, f"Unquoted {value!r} is read as the base-60 number {result} (YAML 1.1); quote it.")
    return result


_CheckingLoader.add_constructor("tag:yaml.org,2002:bool", _construct_bool)
_CheckingLoader.add_constructor("tag:yaml.org,2002:int", _construct_int)
_CheckingLoader.add_constructor("tag:yaml.org,2002:float", _construct_float)


def _yaml_error(exc: yaml.YAMLError) -> Dict[str, Any]:
    if isinstance(exc, yaml.MarkedYAMLError):
        mark = exc.problem_mark or exc.context_mark
        problem = exc.problem or "invalid YAML"
        message = f"{exc.context}: {problem}" if exc.context else problem
        if mark is not None:
            return _issue(message, mark.line + 1, mark.column + 1)
        return _issue(message)
    return _issue(str(exc))


def _tab_lines(text: str) -> List[int]:
    return [number for number, line in enumerate(text.splitlines(), 1)
            if re.match(r"^ *\t", line) and line.strip()][:MAX_ISSUES]


def load_yaml(text: str) -> Tuple[List[Any], List[Dict[str, Any]], List[Dict[str, Any]]]:
    """Parse every YAML document; returns (documents, errors, warnings)."""
    errors: List[Dict[str, Any]] = []
    warnings: List[Dict[str, Any]] = []
    documents: List[Any] = []
    loader = _CheckingLoader(text)
    try:
        while loader.check_data():
            documents.append(loader.get_data())
    except yaml.YAMLError as exc:
        errors.append(_yaml_error(exc))
    except (RecursionError, ValueError, TypeError, OverflowError) as exc:
        errors.append(_issue(f"Could not build the data: {type(exc).__name__}: {clip(exc, 200)}"))
    finally:
        loader.dispose()
    errors[:0] = loader.issues
    warnings.extend(loader.surprises)
    tabs = _tab_lines(text)
    if tabs:
        message = "Tab character in the indentation: YAML allows only spaces for indentation."
        target = errors if any("line" not in e or e.get("line") in tabs or "\\t" in e["message"]
                               or "'\\t'" in e["message"] for e in errors if "Duplicate" not in e["message"]) \
            else warnings
        for line in tabs[:10]:
            target.append(_issue(message, line, 1))
    return documents, errors, warnings


_TOML_POS_RE = re.compile(r"\(at line (\d+), column (\d+)\)")


def _toml_error(exc: Exception) -> Dict[str, Any]:
    message = str(exc)
    line = getattr(exc, "lineno", None)
    column = getattr(exc, "colno", None)
    match = _TOML_POS_RE.search(message)
    if match:
        line, column = int(match.group(1)), int(match.group(2))
        message = _TOML_POS_RE.sub("", message).strip()
    elif message.endswith("(at end of document)"):
        message = message.replace("(at end of document)", "at the end of the document").strip()
    message = getattr(exc, "msg", None) or message
    return _issue(message, line, column)


def _validate_toml(text: str) -> Tuple[Any, List[Dict[str, Any]], List[Dict[str, Any]]]:
    warnings: List[Dict[str, Any]] = []
    try:
        data = tomllib.loads(text)
    except tomllib.TOMLDecodeError as exc:
        error = _toml_error(exc)
        if error.get("line"):
            error["context"] = _line_snippet(text, error["line"], error.get("column"))
            row = text.splitlines()[error["line"] - 1] if error["line"] <= len(text.splitlines()) else ""
            if re.search(r"=\s*[A-Za-z][\w ./-]*\s*$", row) and not re.search(r"=\s*(true|false|inf|nan)\s*$", row):
                error["hint"] = "TOML strings must be quoted: key = \"value\"."
        return None, [error], warnings
    return data, [], warnings


def _ini_scan(text: str) -> List[Dict[str, Any]]:
    """Duplicate sections and options, with line numbers (configparser stops at the first one)."""
    issues: List[Dict[str, Any]] = []
    sections: Dict[str, int] = {}
    options: Dict[str, int] = {}
    section = None
    for number, raw in enumerate(text.splitlines(), 1):
        if not raw.strip() or raw.lstrip().startswith(("#", ";")) or raw[:1].isspace():
            continue
        line = raw.strip()
        header = re.match(r"^\[(.+)\]", line)
        if header:
            section = header.group(1)
            if section in sections:
                issues.append(_issue(f"Duplicate section [{section}] (first on line {sections[section]}).", number))
            sections.setdefault(section, number)
            options = {}
            continue
        match = re.match(r"^(.*?)\s*[=:]", line)
        if match and section is not None:
            option = match.group(1).strip()
            if option in options:
                issues.append(_issue(f"Duplicate option {option!r} in [{section}] (first on line {options[option]}).",
                                     number))
            options.setdefault(option, number)
        if len(issues) >= MAX_ISSUES:
            break
    return issues


def _validate_ini(text: str) -> Tuple[Any, List[Dict[str, Any]], List[Dict[str, Any]]]:
    errors: List[Dict[str, Any]] = []
    warnings: List[Dict[str, Any]] = []
    parser = configparser.ConfigParser(interpolation=None, strict=False, default_section="\x00default")
    parser.optionxform = str  # type: ignore[assignment,method-assign]  # keep the case of keys
    try:
        parser.read_string(text)
    except configparser.MissingSectionHeaderError as exc:
        errors.append(_issue("A key appears before any [section] header: INI files need sections (for KEY=value "
                             "files without sections, use format='env').", exc.lineno,
                             context=clip(str(exc.line).strip(), 160)))
        return None, errors, warnings
    except configparser.ParsingError as exc:
        for item in getattr(exc, "errors", [])[:MAX_ISSUES]:
            number, line = item[0], item[1]
            errors.append(_issue("Not a [section], key = value, key: value, comment or indented continuation line.",
                                 number, context=clip(str(line).strip("'\" "), 160)))
        if not errors:
            errors.append(_issue(clip(exc, 300)))
    except configparser.Error as exc:
        errors.append(_issue(clip(exc.message if hasattr(exc, "message") else exc, 300),
                             getattr(exc, "lineno", None)))
    errors.extend(_ini_scan(text))
    data: Dict[str, Dict[str, Any]] = {}
    for section in parser.sections():
        data[section] = dict(parser.items(section, raw=True))
        for key, value in data[section].items():
            if value and re.search(r"\s[;#]", value) and len(warnings) < MAX_ISSUES:
                warnings.append(_issue(f"[{section}] {key}: the value contains ' ;' or ' #'. configparser keeps "
                                       "inline comments as part of the value.", _find_line(text, key)))
            if value and "%" in value and re.search(r"%\(\w+\)s|%[^%(]", value) and len(warnings) < MAX_ISSUES:
                warnings.append(_issue(f"[{section}] {key}: contains '%'. With configparser's default "
                                       "interpolation, write %% for a literal percent sign.", _find_line(text, key)))
    if not data and not errors:
        warnings.append(_issue("No sections were found."))
    return data, errors, warnings


def _find_line(text: str, key: str) -> Optional[int]:
    match = re.search(r"(?m)^\s*" + re.escape(key) + r"\s*[=:]", text)
    return text.count("\n", 0, match.start()) + 1 if match else None


_ENV_KEY_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
_ENV_ESCAPES = {"n": "\n", "t": "\t", "r": "\r", '"': '"', "\\": "\\", "$": "$"}


def parse_env(text: str) -> Tuple[Dict[str, str], List[Dict[str, Any]], List[Dict[str, Any]]]:
    """Parse a .env file; returns (data, errors, warnings)."""
    data: Dict[str, str] = {}
    first_seen: Dict[str, int] = {}
    errors: List[Dict[str, Any]] = []
    warnings: List[Dict[str, Any]] = []
    lines = text.splitlines()
    index = 0
    while index < len(lines):
        number = index + 1
        raw = lines[index]
        index += 1
        stripped = raw.strip()
        if not stripped or stripped.startswith("#"):
            continue
        body = re.sub(r"^export\s+", "", stripped)
        if "=" not in body:
            errors.append(_issue("Expected KEY=value.", number, context=clip(stripped, 160)))
            continue
        key, rest = body.split("=", 1)
        if key != key.rstrip() or rest[:1] in (" ", "\t"):
            warnings.append(_issue("Spaces around '=' are rejected by shells and some loaders: write KEY=value.",
                                   number))
        key = key.strip()
        rest = rest.lstrip()
        if not key:
            errors.append(_issue("The key before '=' is empty.", number))
            continue
        if not _ENV_KEY_RE.match(key):
            if re.match(r"^[A-Za-z_][A-Za-z0-9_.-]*$", key):
                warnings.append(_issue(f"Key {key!r} contains '.' or '-': not a valid shell variable name.", number))
            else:
                errors.append(_issue(f"Invalid key {key!r}: use letters, digits and underscores, not starting "
                                     "with a digit.", number))
                continue
        value: Optional[str]
        if rest[:1] in ('"', "'"):
            quote = rest[0]
            content = rest[1:]
            collected: List[str] = []
            value = None
            start_line = number
            while True:
                end = _closing_quote(content, quote)
                if end >= 0:
                    collected.append(content[:end])
                    trailing = content[end + 1:].strip()
                    if trailing and not trailing.startswith("#"):
                        warnings.append(_issue(f"Text after the closing quote is ignored: {clip(trailing, 40)!r}.",
                                               index))
                    value = "\n".join(collected)
                    break
                collected.append(content)
                if index >= len(lines):
                    break
                content = lines[index]
                index += 1
            if value is None:
                errors.append(_issue(f"Unterminated {quote} quote starting here.", start_line))
                continue
            if quote == '"':
                value = re.sub(r"\\(.)", lambda m: _ENV_ESCAPES.get(m.group(1), "\\" + m.group(1)), value)
            if index > start_line:
                warnings.append(_issue(f"Multi-line value for {key} (lines {start_line}-{index}); not every "
                                       "loader supports it.", start_line))
        else:
            value = re.split(r"\s+#", rest, maxsplit=1)[0].strip()
            if re.search(r"\s", value):
                warnings.append(_issue(f"Unquoted value of {key} contains spaces; quote it (\"...\") so shells and "
                                       "all loaders read it the same way.", number))
        if key in first_seen:
            warnings.append(_issue(f"Duplicate key {key} (first on line {first_seen[key]}); most loaders keep the "
                                   "later value, some the first.", number))
        first_seen.setdefault(key, number)
        data[key] = value
        if len(errors) >= MAX_ISSUES:
            break
    return data, errors, warnings


def _closing_quote(text: str, quote: str) -> int:
    position = 0
    while position < len(text):
        ch = text[position]
        if ch == "\\" and quote == '"':
            position += 2
            continue
        if ch == quote:
            return position
        position += 1
    return -1


CONFIG_FORMATS = ("yaml", "toml", "ini", "json", "env")


class Config_Validator_Tool(BaseTool):
    tool_category = "Software engineering"
    load_with_all = False

    def __init__(self) -> None:
        super().__init__(
            tool_name="Config_Validator_Tool",
            tool_description="Validates and parses a configuration file's text as YAML (multi-document), TOML, INI, "
                             "JSON or .env, auto-detecting the format, and reports errors and warnings with line "
                             "numbers: syntax errors, duplicate keys, tabs in YAML indentation, YAML 1.1 surprises "
                             "(unquoted no/on/0755 becoming booleans/octals), unquoted .env values with spaces. "
                             "Returns a normalized JSON view of the data. Use it to check docker-compose, CI, "
                             "pyproject, setup.cfg or .env files; for JSONPath queries use JSON_Query_Tool, to "
                             "convert formats use Data_Format_Converter_Tool.",
            tool_version="1.0.0",
            input_types={
                "text": "str - The file's content (at most 1,000,000 characters). A Markdown code fence is ignored.",
                "format": "str - 'auto' (default), 'yaml', 'toml', 'ini', 'json' or 'env'. Give it when known, e.g. "
                          "from the file name (.yml -> yaml, pyproject.toml -> toml, setup.cfg -> ini).",
            },
            output_type="dict - {'format', 'detected_by', 'valid': bool, 'errors': [{'line', 'column', 'message'}], "
                        "'warnings': [...], 'summary': {'type', 'top_level_keys'}, 'documents' (YAML), "
                        "'normalized_json': str (clipped)}; {'error': ...} on bad input.",
            demo_commands=[
                {"command": 'execution = tool.execute(text="services:\\n  web:\\n    image: nginx\\n    image: '
                            'httpd\\n", format="yaml")',
                 "description": "Find the duplicate key in a docker-compose file."},
                {"command": 'execution = tool.execute(text=\'[tool.poetry]\\nname = "app"\\nversion = 1.0.0\\n\')',
                 "description": "Auto-detect TOML and locate the invalid value."},
                {"command": 'execution = tool.execute(text="export API_URL=https://x.org\\nDEBUG = true\\n", '
                            'format="env")',
                 "description": "Check a .env file."},
            ],
            user_metadata={
                "limitation": "Checks syntax and structure only, not a schema (it does not know which keys a "
                              "program expects). YAML is parsed as YAML 1.1 by PyYAML with safe types only (custom "
                              "!tags fail). INI follows Python configparser rules; .env follows common dotenv rules, "
                              "which differ slightly between loaders.",
                "best_practice": "Pass format explicitly when you know the file name. Fix errors from the top: a "
                                 "later error is often caused by an earlier one. Use the normalized_json view to "
                                 "confirm values parsed as intended (e.g. strings vs booleans).",
            },
        )

    def execute(self, text: Any = "", format: str = "auto") -> Dict[str, Any]:  # noqa: A002 - card argument name
        text, fence = _strip_fence(_as_text(text))
        if len(text) > MAX_INPUT_CHARS:
            return error_result(f"The text is {len(text):,} characters; the limit is {MAX_INPUT_CHARS:,}.")
        if not text.strip():
            return error_result("Give the configuration file's content in text.")
        wanted = _norm_format(format)
        if wanted is None or wanted not in CONFIG_FORMATS + ("auto",):
            return error_result(f"Unknown format {format!r}: use auto, yaml, toml, ini, json or env "
                                "(for XML or CSV use Data_Format_Converter_Tool).")
        detected_by = "given"
        if wanted == "auto":
            hint = _norm_format(fence)
            if hint in CONFIG_FORMATS:
                wanted, detected_by = hint, f"the code fence says {fence}"
            else:
                wanted, reason = _detect_format(text, CONFIG_FORMATS)
                detected_by = f"auto-detected: {reason}"
        if text.startswith("\ufeff"):
            text = text[1:]

        documents = None
        data: Any = None
        errors: List[Dict[str, Any]]
        warnings: List[Dict[str, Any]]
        try:
            if wanted == "yaml":
                docs, errors, warnings = load_yaml(text)
                documents = len(docs)
                data = docs[0] if len(docs) == 1 else (docs or None)
            elif wanted == "toml":
                data, errors, warnings = _validate_toml(text)
            elif wanted == "ini":
                data, errors, warnings = _validate_ini(text)
            elif wanted == "env":
                data, errors, warnings = parse_env(text)
            else:
                parsed = _parse_json(text, allow_lines=False)
                data = parsed.data
                errors = [dict(parsed.error, hint=" ".join(parsed.hints)) if parsed.hints else parsed.error] \
                    if parsed.error else []
                warnings = parsed.warnings
        except RecursionError:
            return error_result("The data is nested too deeply to parse.")

        for issue in errors:
            if issue.get("line") and "context" not in issue:
                snippet = _line_snippet(text, issue["line"], issue.get("column"))
                if snippet:
                    issue["context"] = snippet
        result: Dict[str, Any] = {"format": wanted, "detected_by": detected_by, "valid": not errors,
                                  "errors": errors[:MAX_ISSUES], "warnings": warnings[:MAX_ISSUES]}
        if len(errors) > MAX_ISSUES or len(warnings) > MAX_ISSUES:
            result["note"] = f"Only the first {MAX_ISSUES} errors and warnings are listed."
        if documents is not None:
            result["documents"] = documents
        if data is not None and (not errors or wanted in ("ini", "env", "yaml")):
            if errors:
                result["partial_data"] = True
            result["summary"] = _summary(data)
            result["normalized_json"] = _json_view(data)
        if detected_by.startswith("auto") and errors:
            result["hint"] = "If this is not " + wanted.upper() + ", call again with format set explicitly."
        return result


# --------------------------------------------------------------------------- #
# Conversion: readers
# --------------------------------------------------------------------------- #
_XML_DTD_RE = re.compile(r"<!\s*(DOCTYPE|ENTITY)", re.I)
_XML_DECL_RE = re.compile(r"\A\s*<\?xml[^>]*\?>")
_XML_BAD_CHARS = re.compile("[\x00-\x08\x0b\x0c\x0e-\x1f\ufffe\uffff]")
_XML_NAME_RE = re.compile(r"^[^\W\d][\w.\-]*(?::[^\W\d][\w.\-]*)?$")
_CSV_INT_RE = re.compile(r"^-?(?:0|[1-9]\d{0,17})$")
_CSV_FLOAT_RE = re.compile(r"^-?(?:0|[1-9]\d*)(?:\.\d+(?:[eE][+-]?\d+)?|[eE][+-]?\d+)$|^-?0?\.\d+$")


def _has_comments(text: str, fmt: str) -> bool:
    if fmt == "xml":
        return "<!--" in text
    if fmt in ("yaml", "toml", "ini", "env"):
        return bool(re.search(r"(?m)(^\s*[#;]|\s#\s)", text)) if fmt == "ini" else \
            bool(re.search(r"(?m)(^\s*#|\s#)", text))
    return False


def _read_yaml(text: str, notes: _Notes) -> Any:
    documents, errors, _ = load_yaml(text)
    errors = [e for e in errors if not e["message"].startswith("Duplicate key")] or errors
    if errors and not documents:
        raise ToolError(_issue_text("YAML", errors[0]))
    if errors and any(not e["message"].startswith("Duplicate key") for e in errors):
        raise ToolError(_issue_text("YAML", errors[0]))
    if any(e["message"].startswith("Duplicate key") for e in errors):
        notes.add("The YAML has duplicate keys; the last value of each was kept.", True)
    try:
        if any(isinstance(event, yaml.AliasEvent) for event in yaml.parse(text, Loader=yaml.SafeLoader)):
            notes.add("YAML anchors and aliases (&name / *name) were expanded into copies.", True)
    except yaml.YAMLError:
        pass
    if len(documents) > 1:
        notes.add(f"The {len(documents)} YAML documents were combined into one list.", True)
        return documents
    return documents[0] if documents else None


def _issue_text(name: str, issue: Dict[str, Any]) -> str:
    where = f" (line {issue['line']}" + (f", column {issue['column']})" if issue.get("column") else ")") \
        if issue.get("line") else ""
    return f"The {name} is invalid{where}: {issue['message']}"


def _infer_cell(cell: str, notes: _Notes) -> Any:
    value = cell.strip()
    if value != cell or not value:
        return cell
    if _CSV_INT_RE.match(value):
        return int(value)
    if _CSV_FLOAT_RE.match(value):
        return float(value)
    lowered = value.lower()
    if lowered in ("true", "false"):
        return lowered == "true"
    if value[0] in "[{" and value[-1] in "]}":
        try:
            decoded = json.loads(value)
            notes.add("Cells holding JSON objects or arrays were decoded.")
            return decoded
        except ValueError:
            return cell
    return cell


def _read_csv(text: str, delimiter: Optional[str], infer: bool, notes: _Notes) -> List[Any]:
    lines = text.splitlines()
    delimiter = delimiter or _csv_delimiter([line for line in lines if line.strip()]) or ","
    try:
        rows = []
        for row in csv.reader(io.StringIO(text), delimiter=delimiter):
            if not row or not any(cell.strip() for cell in row):
                continue
            rows.append(row)
            if len(rows) > MAX_CSV_ROWS:
                raise ToolError(f"The CSV has more than {MAX_CSV_ROWS:,} rows; convert a smaller part.")
    except csv.Error as exc:
        raise ToolError(f"The CSV could not be read: {exc}.") from None
    if not rows:
        raise ToolError("The CSV has no rows.")
    header = []
    seen: Counter = Counter()
    for number, name in enumerate(rows[0], 1):
        name = name.strip() or f"column_{number}"
        seen[name] += 1
        if seen[name] > 1:
            notes.add("Repeated column names were made unique (name_2, name_3...).", True)
            name = f"{name}_{seen[name]}"
        header.append(name)
    records = []
    for row in rows[1:]:
        values = [_infer_cell(cell, notes) if infer else cell for cell in row]
        record: Dict[str, Any] = dict(zip(header, values, strict=False))
        for name in header[len(values):]:
            record[name] = ""
        if len(values) > len(header):
            record["_extra"] = values[len(header):]
            notes.add("Rows with more fields than the header keep the surplus under '_extra'.", True)
        records.append(record)
    if infer:
        notes.add("CSV values were type-inferred (integers, decimals, true/false); pass infer_types=false to keep "
                  "every value as a string.")
    else:
        notes.add("CSV values are all strings.")
    if delimiter != ",":
        notes.add(f"The CSV delimiter is {delimiter!r}.")
    return records


def _split_qs_key(key: str) -> List[str]:
    match = re.match(r"^([^\[\]]+)((?:\[[^\[\]]*\])+)$", key)
    if not match:
        return [key]
    return [match.group(1)] + re.findall(r"\[([^\[\]]*)\]", match.group(2))


def _read_querystring(text: str, notes: _Notes) -> Dict[str, Any]:
    value = text.strip()
    if "://" in value or value.startswith("/"):
        value = urlsplit(value).query
        if not value:
            raise ToolError("The URL has no query string (nothing after '?').")
        notes.add("Only the query part of the URL was converted.")
    value = value.lstrip("?").split("#", 1)[0]
    try:
        pairs = parse_qsl(value, keep_blank_values=True, max_num_fields=10_000)
    except ValueError as exc:
        raise ToolError(f"The query string could not be parsed: {exc}.") from None
    if not pairs:
        raise ToolError("The query string has no key=value pairs.")
    data: Dict[str, Any] = {}
    for key, item in pairs:
        parts = _split_qs_key(key)
        append = len(parts) > 1 and parts[-1] == ""
        if append:
            parts = parts[:-1]
        current = data
        for part in parts[:-1]:
            nxt = current.get(part)
            if not isinstance(nxt, dict):
                if nxt is not None:
                    notes.add(f"Key {part!r} was used both as a value and with [brackets]; the bracketed form won.",
                              True)
                nxt = current[part] = {}
            current = nxt
        leaf = parts[-1]
        existing = current.get(leaf, _MISSING)
        if existing is _MISSING:
            current[leaf] = [item] if append else item
        elif isinstance(existing, list):
            existing.append(item)
        elif isinstance(existing, dict):
            notes.add(f"Key {leaf!r} was used both with [brackets] and as a value; the plain value was dropped.",
                      True)
        else:
            current[leaf] = [existing, item]
    notes.add("Query-string values are strings; repeated keys and key[] became lists, key[sub] became nested "
              "objects.")
    return data


def _xml_name(tag: str, namespaces: Dict[str, str]) -> str:
    if tag.startswith("{"):
        uri, local = tag[1:].split("}", 1)
        if uri == "http://www.w3.org/XML/1998/namespace":
            return f"xml:{local}"
        prefix = namespaces.get(uri, "")
        return f"{prefix}:{local}" if prefix else local
    return tag


def _read_xml(text: str, notes: _Notes) -> Dict[str, Any]:
    if _XML_DTD_RE.search(text):
        raise ToolError("XML with a <!DOCTYPE> or <!ENTITY> declaration is refused, because entity expansion is "
                        "unsafe. Remove the declaration and try again.")
    body = _XML_DECL_RE.sub("", text, count=1)
    parser = ET.XMLPullParser(events=("start-ns", "end"))
    try:
        parser.feed(body)
        parser.close()
    except ET.ParseError as first:
        error = first
        try:  # the pull parser's line numbers can be off by one; the plain parser's are exact
            ET.fromstring(body)
        except ET.ParseError as plain:
            error = plain
        line, column = getattr(error, "position", (None, None))
        offset = text[:len(text) - len(body)].count("\n") if line else 0
        where = f" (line {line + offset}, column {column + 1})" if line else ""
        raise ToolError(f"The XML is invalid{where}: {str(error).split(':')[0]}.") from None
    namespaces: Dict[str, str] = {}
    root = None
    for event, item in parser.read_events():
        if event == "start-ns":
            prefix, uri = item
            namespaces.setdefault(uri, prefix)
        else:
            root = item
    if root is None:
        raise ToolError("The XML has no root element.")
    mixed = [False]

    def convert(element: ET.Element) -> Any:
        attributes = {"@" + _xml_name(k, namespaces): v for k, v in element.attrib.items()}
        children = list(element)
        if not attributes and not children:
            text_value = (element.text or "").strip()
            return text_value if text_value else None
        out: Dict[str, Any] = dict(attributes)
        for child in children:
            key = _xml_name(child.tag, namespaces)
            value = convert(child)
            if key in out:
                if not isinstance(out[key], list):
                    out[key] = [out[key]]
                out[key].append(value)
            else:
                out[key] = value
        pieces = [element.text or ""] + [child.tail or "" for child in children]
        if children and any(piece.strip() for piece in pieces[1:]):
            mixed[0] = True
        joined = " ".join(piece.strip() for piece in pieces if piece.strip())
        if joined:
            out["#text"] = joined
        return out

    try:
        value = convert(root)
    except RecursionError:
        raise ToolError("The XML is nested too deeply.") from None
    if namespaces:
        if not isinstance(value, dict):
            value = {} if value is None else {"#text": value}
        declarations = {("@xmlns:" + prefix if prefix else "@xmlns"): uri for uri, prefix in namespaces.items()}
        value = {**declarations, **value}
        notes.add("Namespace prefixes were kept in names (prefix:name) and every xmlns declaration was moved to the "
                  "root element.", True)
    if mixed[0]:
        notes.add("Mixed content (text between child elements) was merged into '#text'; its position was lost.", True)
    notes.add("XML mapping: attributes became '@name' keys, element text '#text' (or the value itself when the "
              "element has no attributes or children), repeated elements lists, empty elements null; text was "
              "trimmed and every value is a string.")
    if "<!--" in text or "<?" in body:
        notes.add("XML comments and processing instructions were dropped.", True)
    return {_xml_name(root.tag, namespaces): value}


def read_data(text: str, fmt: str, notes: _Notes, infer_types: bool = True) -> Any:
    if fmt == "json":
        parsed = _parse_json(text)
        if not parsed.ok:
            raise ToolError(_issue_text("JSON", parsed.error or {"message": "invalid"}) +
                            (" " + " ".join(parsed.hints) if parsed.hints else ""))
        if parsed.json_lines:
            notes.add(f"JSON Lines input: {parsed.json_lines} values were read as one array.")
        if any("Duplicate key" in w["message"] for w in parsed.warnings):
            notes.add("The JSON has duplicate keys; the last value of each was kept.", True)
        return parsed.data
    if fmt == "yaml":
        return _read_yaml(text, notes)
    if fmt == "toml":
        data, errors, _ = _validate_toml(text)
        if errors:
            raise ToolError(_issue_text("TOML", errors[0]))
        return data
    if fmt in ("csv", "tsv"):
        return _read_csv(text, "\t" if fmt == "tsv" else None, infer_types, notes)
    if fmt == "xml":
        return _read_xml(text, notes)
    if fmt == "querystring":
        return _read_querystring(text, notes)
    raise ToolError(f"Unsupported source format {fmt}.")


# --------------------------------------------------------------------------- #
# Conversion: writers
# --------------------------------------------------------------------------- #
_TOML_BARE_KEY = re.compile(r"^[A-Za-z0-9_-]+$")
_TOML_ESCAPES = {'"': '\\"', "\\": "\\\\", "\b": "\\b", "\t": "\\t", "\n": "\\n", "\f": "\\f", "\r": "\\r"}
_TOML_NEEDS_ESCAPE = re.compile(r'["\\\x00-\x1f\x7f]')


def _toml_string(value: str) -> str:
    return '"' + _TOML_NEEDS_ESCAPE.sub(lambda m: _TOML_ESCAPES.get(m.group(0), f"\\u{ord(m.group(0)):04x}"),
                                        value) + '"'


def _toml_key(key: str) -> str:
    return key if _TOML_BARE_KEY.match(key) else _toml_string(key)


def _toml_value(value: Any, notes: _Notes) -> str:
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, int):
        if -(2 ** 63) <= value < 2 ** 63:
            return str(value)
        notes.add("Integers outside TOML's 64-bit range were written as strings.", True)
        return _toml_string(str(value))
    if isinstance(value, float):
        if math.isnan(value):
            return "nan"
        if math.isinf(value):
            return "inf" if value > 0 else "-inf"
        return repr(value)
    if isinstance(value, str):
        return _toml_string(value)
    if isinstance(value, (_dt.datetime, _dt.date)):
        return value.isoformat()
    if isinstance(value, _dt.time):
        if value.tzinfo is not None:
            notes.add("Time-of-day values lost their UTC offset (TOML local times have none).", True)
            value = value.replace(tzinfo=None)
        return value.isoformat()
    if isinstance(value, list):
        return "[" + ", ".join(_toml_value(item, notes) for item in value) + "]"
    if isinstance(value, dict):
        if not value:
            return "{}"
        return "{ " + ", ".join(f"{_toml_key(k)} = {_toml_value(v, notes)}" for k, v in value.items()) + " }"
    return _toml_string(str(value))


def _drop_nulls(value: Any, path: str, dropped: List[str]) -> Any:
    if isinstance(value, dict):
        out = {}
        for key, item in value.items():
            child = f"{path}.{key}" if _IDENT_RE.match(key) else f"{path}[{json.dumps(key)}]"
            if item is None:
                dropped.append(child)
                continue
            out[key] = _drop_nulls(item, child, dropped)
        return out
    if isinstance(value, list):
        out_list = []
        for index, item in enumerate(value):
            if item is None:
                dropped.append(f"{path}[{index}]")
                continue
            out_list.append(_drop_nulls(item, f"{path}[{index}]", dropped))
        return out_list
    return value


def _is_array_of_tables(value: Any) -> bool:
    return isinstance(value, list) and bool(value) and all(isinstance(item, dict) for item in value)


def _toml_table(lines: List[str], table: Dict[str, Any], path: List[str], notes: _Notes,
                array_item: bool = False) -> None:
    simple = [(k, v) for k, v in table.items() if not isinstance(v, dict) and not _is_array_of_tables(v)]
    tables = [(k, v) for k, v in table.items() if isinstance(v, dict)]
    arrays = [(k, v) for k, v in table.items() if _is_array_of_tables(v)]
    if path:
        dotted = ".".join(_toml_key(part) for part in path)
        header = f"[[{dotted}]]" if array_item else (f"[{dotted}]" if simple or not (tables or arrays) else None)
        if header:
            if lines:
                lines.append("")
            lines.append(header)
    for key, value in simple:
        lines.append(f"{_toml_key(key)} = {_toml_value(value, notes)}")
    for key, value in tables:
        _toml_table(lines, value, path + [key], notes)
    for key, items in arrays:
        for item in items:
            _toml_table(lines, item, path + [key], notes, array_item=True)


def write_toml(data: Any, notes: _Notes) -> str:
    """Serialize plain data as TOML (tomllib cannot write): tables, arrays of tables, inline tables in arrays."""
    if not isinstance(data, dict):
        key = "items" if isinstance(data, list) else "value"
        notes.add(f"TOML needs a table at the top level, so the data was put under the key {key!r}.", True)
        data = {key: data}
    dropped: List[str] = []
    data = _drop_nulls(data, "$", dropped)
    if dropped:
        shown = ", ".join(dropped[:5]) + (f" and {len(dropped) - 5} more" if len(dropped) > 5 else "")
        notes.add(f"TOML has no null: {len(dropped)} null value(s) were left out ({shown}).", True)
    lines: List[str] = []
    _toml_table(lines, data, [], notes)
    return "\n".join(lines) + "\n"


def _scalar_text(value: Any, notes: _Notes, target: str) -> str:
    if value is None:
        notes.add(f"Null values became empty strings ({target} has no null).", True)
        return ""
    if isinstance(value, bool):
        notes.add(f"{target} has no data types: numbers and booleans were written as text.", True)
        return "true" if value else "false"
    if isinstance(value, (int, float)):
        notes.add(f"{target} has no data types: numbers and booleans were written as text.", True)
        return repr(value) if isinstance(value, float) else str(value)
    if isinstance(value, (_dt.date, _dt.time)):
        notes.add(f"Dates and times were written as ISO 8601 text in {target}.", True)
        return value.isoformat()
    if isinstance(value, (dict, list)):
        notes.add(f"Nested objects and arrays were JSON-encoded into single {target} values.", True)
        return json.dumps(_jsonable(value), ensure_ascii=False)
    return str(value)


def _table_rows(data: Any, notes: _Notes) -> List[Any]:
    if isinstance(data, list):
        return data
    if isinstance(data, dict):
        arrays = [(k, v) for k, v in data.items() if isinstance(v, list) and v and all(isinstance(i, dict) for i in v)]
        if len(arrays) == 1 and len(data) <= 3:
            others = [k for k in data if k != arrays[0][0]]
            notes.add(f"Wrote the rows of the {arrays[0][0]!r} array" + (f"; the other keys ({', '.join(others)}) "
                      "were dropped." if others else "."), bool(others))
            return arrays[0][1]
        notes.add("The data is a single object, written as one row.")
        return [data]
    return [data]


def write_csv(data: Any, notes: _Notes, delimiter: str = ",") -> str:
    rows = _table_rows(data, notes)
    target = "TSV" if delimiter == "\t" else "CSV"
    buffer = io.StringIO()
    writer = csv.writer(buffer, delimiter=delimiter, lineterminator="\n")
    if rows and all(isinstance(row, dict) for row in rows):
        columns: Dict[str, None] = {}
        for row in rows:
            for key in row:
                columns.setdefault(key, None)
        writer.writerow(list(columns))
        missing = False
        for row in rows:
            missing = missing or len(row) < len(columns)
            writer.writerow([_scalar_text(row[c], notes, target) if c in row else "" for c in columns])
        if missing:
            notes.add("Rows without some columns got empty cells.")
        notes.add(f"{target} columns are the union of all keys, in order of first appearance.")
    elif rows and all(isinstance(row, list) for row in rows):
        notes.add("The data is a list of lists: rows were written as given, with no header row added.")
        for row in rows:
            writer.writerow([_scalar_text(cell, notes, target) for cell in row])
    else:
        writer.writerow(["value"])
        for row in rows:
            writer.writerow([_scalar_text(row, notes, target)])
        notes.add("The data is not a list of objects, so it was written as a single 'value' column.")
    return buffer.getvalue()


def _xml_safe_name(name: str, notes: _Notes) -> str:
    if _XML_NAME_RE.match(name):
        return name
    fixed = re.sub(r"[^\w.\-:]", "_", name) or "_"
    if not re.match(r"[^\W\d]", fixed):
        fixed = "_" + fixed
    if not _XML_NAME_RE.match(fixed):
        fixed = re.sub(r":", "_", fixed)
    notes.add(f"Keys that are not valid XML names were renamed (e.g. {name!r} -> {fixed!r}).", True)
    return fixed


def _xml_text(value: Any, notes: _Notes) -> str:
    text = _scalar_text(value, notes, "XML") if not isinstance(value, str) else value
    if _XML_BAD_CHARS.search(text):
        notes.add("Control characters that XML 1.0 cannot hold were removed.", True)
        text = _XML_BAD_CHARS.sub("", text)
    return text


def _xml_fill(element: ET.Element, value: Any, notes: _Notes) -> None:
    if isinstance(value, dict):
        for key, item in value.items():
            key = str(key)
            if key.startswith("@") and len(key) > 1:
                if isinstance(item, (dict, list)):
                    item = json.dumps(_jsonable(item), ensure_ascii=False)
                    notes.add("Nested values under '@attribute' keys were JSON-encoded.", True)
                element.set(_xml_safe_name(key[1:], notes), _xml_text("" if item is None else item, notes))
            elif key == "#text":
                element.text = _xml_text("" if item is None else item, notes)
            else:
                name = _xml_safe_name(key, notes)
                items = item if isinstance(item, list) else [item]
                if isinstance(item, list) and not item:
                    notes.add("Empty arrays have no XML form and were left out.", True)
                for entry in items:
                    child = ET.SubElement(element, name)
                    if isinstance(entry, list):
                        notes.add("Arrays inside arrays were written as nested <item> elements.")
                        for sub in entry:
                            _xml_fill(ET.SubElement(child, "item"), sub, notes)
                    else:
                        _xml_fill(child, entry, notes)
    elif isinstance(value, list):
        notes.add("Array items were written as <item> elements.")
        for entry in value:
            _xml_fill(ET.SubElement(element, "item"), entry, notes)
    elif value is not None:
        element.text = _xml_text(value, notes)


def write_xml(data: Any, root_tag: str, indent: int, notes: _Notes) -> str:
    root_tag = (root_tag or "root").strip() or "root"
    if isinstance(data, dict) and len(data) == 1:
        (key, value), = data.items()
        if not isinstance(value, list) and not str(key).startswith(("@", "#")) and _XML_NAME_RE.match(str(key)):
            root_name, root_value = str(key), value
        else:
            root_name, root_value = root_tag, data
    else:
        root_name, root_value = root_tag, data
        notes.add(f"The data was wrapped in a <{root_tag}> root element (XML needs exactly one root).")
    root = ET.Element(_xml_safe_name(root_name, notes))
    _xml_fill(root, root_value, notes)
    if indent > 0:
        ET.indent(root, " " * indent)
    return '<?xml version="1.0" encoding="UTF-8"?>\n' + ET.tostring(root, encoding="unicode") + "\n"


def write_querystring(data: Any, notes: _Notes) -> str:
    if not isinstance(data, dict):
        if isinstance(data, list) and len(data) == 1 and isinstance(data[0], dict):
            data = data[0]
            notes.add("The one-item list was unwrapped.")
        else:
            raise ToolError("A query string needs an object (key/value pairs) at the top level, not "
                            f"{_type_name(data)}.")
    pairs: List[Tuple[str, str]] = []

    def emit(key: str, value: Any) -> None:
        if isinstance(value, dict):
            if not value:
                notes.add("Empty objects have no query-string form and were left out.", True)
            for sub, item in value.items():
                emit(f"{key}[{sub}]", item)
        elif isinstance(value, list):
            if not value:
                notes.add("Empty arrays have no query-string form and were left out.", True)
            if len(value) == 1:
                notes.add("One-item arrays become a single key=value pair (read back as a plain value).", True)
            for item in value:
                pairs.append((key, _scalar_text(item, notes, "a query string")))
        else:
            pairs.append((key, _scalar_text(value, notes, "a query string")))

    for key, value in data.items():
        emit(str(key), value)
    notes.add("Arrays became repeated keys and nested objects key[sub]=value.")
    return urlencode(pairs, safe="[]")


def _prepare_yaml(value: Any, notes: _Notes) -> Any:
    if isinstance(value, dict):
        return {k: _prepare_yaml(v, notes) for k, v in value.items()}
    if isinstance(value, list):
        return [_prepare_yaml(v, notes) for v in value]
    if isinstance(value, _dt.time):
        notes.add("Times of day became strings (YAML has no time-only type).", True)
        return value.isoformat()
    return value


def write_data(data: Any, fmt: str, notes: _Notes, indent: int, root_tag: str) -> str:
    if fmt == "json":
        return json.dumps(_jsonable(data, notes), ensure_ascii=False, indent=indent or None)
    if fmt == "yaml":
        return yaml.safe_dump(_prepare_yaml(data, notes), sort_keys=False, allow_unicode=True,
                              default_flow_style=False, indent=max(2, indent or 2), width=120)
    if fmt == "toml":
        output = write_toml(data, notes)
        try:
            tomllib.loads(output)
        except tomllib.TOMLDecodeError as exc:  # pragma: no cover - a bug in the writer
            notes.add(f"Warning: the TOML self-check failed ({exc}); review the output.", True)
        return output
    if fmt in ("csv", "tsv"):
        return write_csv(data, notes, "\t" if fmt == "tsv" else ",")
    if fmt == "xml":
        return write_xml(data, root_tag, indent, notes)
    if fmt == "querystring":
        return write_querystring(data, notes)
    raise ToolError(f"Unsupported target format {fmt}.")


CONVERT_FORMATS = ("json", "yaml", "toml", "csv", "tsv", "xml", "querystring")
EXTENSIONS = {"json": "json", "yaml": "yaml", "toml": "toml", "csv": "csv", "tsv": "tsv", "xml": "xml",
              "querystring": "txt"}


class Data_Format_Converter_Tool(BaseTool):
    tool_category = "Software engineering"
    load_with_all = False

    def __init__(self) -> None:
        super().__init__(
            tool_name="Data_Format_Converter_Tool",
            tool_description="Converts structured data text between JSON, YAML, TOML, CSV/TSV, XML and URL query "
                             "strings (auto-detecting the source format), and lists what the conversion lost: "
                             "comments, data types (CSV/XML/query strings hold only text), nulls (TOML has none), "
                             "XML mixed content. Use it to turn an API's JSON into a config file, a CSV export into "
                             "JSON records, or XML into JSON. To only check a file use Config_Validator_Tool; to "
                             "extract fields use JSON_Query_Tool.",
            tool_version="1.0.0",
            input_types={
                "text": "str - The data to convert (at most 1,000,000 characters). A Markdown code fence is ignored.",
                "target_format": "str - 'json', 'yaml', 'toml', 'csv', 'tsv', 'xml' or 'querystring'.",
                "source_format": "str - The same choices, or 'auto' (default) to detect it.",
                "indent": "int - Indentation for JSON, YAML and XML output (default 2; 0 = compact JSON/XML).",
                "root_tag": "str - Root element name for XML output when the data has no single top-level key "
                            "(default 'root').",
                "infer_types": "bool - For CSV/TSV input: turn numeric and true/false cells into numbers and "
                               "booleans (default True).",
            },
            output_type="dict - {'source_format', 'target_format', 'output': str (clipped), 'output_chars', "
                        "'truncated', 'file' (full output, when clipped), 'lossy': bool, 'notes': [...]}; "
                        "{'error': ...} on invalid input.",
            demo_commands=[
                {"command": 'execution = tool.execute(text=\'{"name": "app", "deps": [{"name": "x", "version": '
                            '"1.0"}]}\', target_format="toml")',
                 "description": "JSON to TOML, with [[deps]] as an array of tables."},
                {"command": 'execution = tool.execute(text="id,name,active\\n1,Ada,true\\n2,Bob,false", '
                            'target_format="json")',
                 "description": "CSV rows to JSON records with numbers and booleans."},
                {"command": 'execution = tool.execute(text=\'<book id="7"><title>Dune</title></book>\', '
                            'target_format="yaml")',
                 "description": "XML to YAML ('@id' for the attribute)."},
                {"command": 'execution = tool.execute(text="q=tooler&page=2&tag=a&tag=b", source_format="querystring",'
                            ' target_format="json")',
                 "description": "Decode a query string."},
            ],
            user_metadata={
                "limitation": "Comments are always dropped. XML uses a simple mapping ('@attr' for attributes, "
                              "'#text' for text, repeated elements as lists, values as strings) and refuses "
                              "DOCTYPE/ENTITY declarations; namespaces are kept only as prefixes. CSV output needs "
                              "a list of flat objects (nested values are JSON-encoded). TOML output drops nulls. "
                              "YAML is read as YAML 1.1 (unquoted yes/no become booleans).",
                "best_practice": "Give source_format when you know it. Read 'notes' before using the output: they say "
                                 "what changed. For long output, use the saved 'file'. Validate a config first with "
                                 "Config_Validator_Tool to get line-numbered errors.",
            },
        )

    def execute(self, text: Any = "", target_format: str = "", source_format: str = "auto", indent: Any = 2,
                root_tag: str = "root", infer_types: Any = True) -> Dict[str, Any]:
        given_object = isinstance(text, (dict, list))
        raw, fence = _strip_fence(_as_text(text))
        if not raw.strip():
            return error_result("Give the data to convert in text.")
        if len(raw) > MAX_INPUT_CHARS:
            return error_result(f"The text is {len(raw):,} characters; the limit is {MAX_INPUT_CHARS:,}.")
        target = _norm_format(target_format)
        if target in (None, "auto") or target not in CONVERT_FORMATS:
            return error_result(f"Unknown target_format {target_format!r}: use json, yaml, toml, csv, tsv, xml or "
                                "querystring.")
        source = "json" if given_object else _norm_format(source_format)
        if source is None or source not in CONVERT_FORMATS + ("auto",):
            return error_result(f"Unknown source_format {source_format!r}: use auto, json, yaml, toml, csv, tsv, "
                                "xml or querystring.")
        detected_by = "given"
        if source == "auto":
            hint = _norm_format(fence)
            if hint in CONVERT_FORMATS:
                source, detected_by = hint, f"the code fence says {fence}"
            else:
                source, reason = _detect_format(raw, CONVERT_FORMATS)
                detected_by = f"auto-detected: {reason}"
        indent_value = _to_int(indent, 2, 0, 8)
        notes = _Notes()
        try:
            data = read_data(raw.lstrip("\ufeff"), source, notes, _to_bool(infer_types, True))
            data = _plain(data, notes)
            if source == target:
                notes.add("The source and target formats are the same: the data was re-serialized (normalized).")
            if _has_comments(raw, source):
                notes.add("Comments in the source were dropped.", True)
            output = write_data(data, target, notes, indent_value, str(root_tag or "root"))
        except ToolError as exc:
            message = str(exc)
            if detected_by.startswith("auto"):
                message += f" (The source was {detected_by}; set source_format if that is wrong.)"
            return error_result(message, source_format=source)
        except RecursionError:
            return error_result("The data is nested too deeply to convert.")
        except (yaml.YAMLError, ValueError, TypeError) as exc:
            return error_result(f"Could not write {target}: {type(exc).__name__}: {clip(exc, 300)}")
        if source in ("csv", "tsv", "xml", "querystring") and target in ("json", "yaml", "toml"):
            pass  # their notes already describe the typing
        result: Dict[str, Any] = {"source_format": source, "target_format": target, "detected_by": detected_by}
        _attach_output(self, result, output, EXTENSIONS[target])
        result["lossy"] = notes.lossy
        result["notes"] = notes.items
        return result
