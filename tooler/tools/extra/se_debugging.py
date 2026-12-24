"""Debugging helpers that work on pasted text, offline: log analysis, stack-trace parsing and secret scanning.

* Log_Analyzer_Tool: detects the log format (JSON lines, Docker/Kubernetes, Apache/nginx access logs, syslog,
  Python logging, klog, generic "LEVEL message"), counts levels, groups warnings and errors into signatures, and
  summarizes access logs and bursts. At most 1 MB of text is read.
* Stack_Trace_Parser_Tool: parses Python, JVM (Java/Kotlin/Scala), JavaScript, Go, .NET, Ruby and PHP traces into
  exception chains and frames, picks the most relevant user-code frame and builds a search query.
* Secret_Scanner_Tool: finds credentials with the rules of GitHub_Tool's audit (``tooler/tools/github_audit.py``)
  plus a few extra rules and a Shannon-entropy check; only masked values are returned.

No network access and no keys are needed.
"""

from __future__ import annotations

import json
import math
import re
from collections import Counter
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional, Tuple

from ..base import BaseTool
from ..github_audit import (DOCS_RE, ENV_FILE, ENV_TEMPLATE, GENERIC_SECRET, LOCAL_HOSTS, PLACEHOLDER, SECRET_RULES,
                            is_test, mask)
from ._common import clip, error_result

MAX_LOG_CHARS = 1_000_000
MAX_TRACE_CHARS = 200_000
MAX_SCAN_CHARS = 1_000_000
MAX_LINE = 10_000


def _int(value: Any, default: int, low: int, high: int) -> int:
    try:
        return max(low, min(high, int(float(value))))
    except (TypeError, ValueError):
        return default


def _bool(value: Any, default: bool = True) -> bool:
    if isinstance(value, str):
        return value.strip().lower() not in ("false", "no", "0", "off", "")
    return default if value is None else bool(value)


# =========================================================================== #
# Log analysis
# =========================================================================== #
RANKS = {"TRACE": 0, "DEBUG": 1, "INFO": 2, "NOTICE": 3, "WARNING": 4, "ERROR": 5, "CRITICAL": 6, "UNKNOWN": -1}
_ALIASES = {
    "TRACE": "trace trce verbose finest finer", "DEBUG": "debug dbug dbg fine", "INFO": "info information "
    "informational inf config", "NOTICE": "notice", "WARNING": "warn warning wrn", "ERROR": "error err eror severe "
    "fail", "CRITICAL": "critical crit fatal panic dpanic emerg emergency alert"}
LEVELS = {alias: level for level, words in _ALIASES.items() for alias in words.split()}
LEVEL_WORDS = "|".join(sorted(LEVELS, key=len, reverse=True))
SYSLOG_SEVERITY = ["CRITICAL", "CRITICAL", "CRITICAL", "ERROR", "WARNING", "NOTICE", "INFO", "DEBUG"]
MONTHS = {m: i for i, m in enumerate("jan feb mar apr may jun jul aug sep oct nov dec".split(), 1)}

TS = (r"\d{4}[-/]\d{2}[-/]\d{2}[T ]\d{2}:\d{2}:\d{2}(?:[.,]\d+)?(?:Z|[+-]\d{2}:?\d{2})?|"
      r"\d{2}/[A-Za-z]{3}/\d{4}:\d{2}:\d{2}:\d{2}(?: [+-]\d{4})?|[A-Z][a-z]{2}\s+\d{1,2} \d{2}:\d{2}:\d{2}(?:\.\d+)?|"
      r"\d{2}:\d{2}:\d{2}(?:[.,]\d+)?")
TS_START = re.compile(rf"^\[?({TS})\]?\s*")
LEVEL_KV = re.compile(r"""(?i)(?:\blevel|"level"|\blvl|\bseverity)["']?\s*[=:]\s*["']?([a-z]+)""")
LEVEL_BRACKET = re.compile(rf"(?i)[\[(<]\s*(?:\w+:)?({LEVEL_WORDS})\s*[\])>]")
LEVEL_UPPER = re.compile(rf"(?<![\w-])({LEVEL_WORDS.upper()})(?![\w-])")
LEVEL_START = re.compile(rf"(?i)^\s*({LEVEL_WORDS})\s*[:|\-\]]")
CONTINUATION = re.compile(r"^(?:\s+\S|Traceback \(most recent|Caused by:|During handling|The above exception|"
                          r"\.\.\. \d+ |[\w.$]+(?:Error|Exception|Exit|Interrupt)(?::|$)|[}\]]|goroutine \d+ |panic:|"
                          r"Stack trace:|#\d+ )")
EXC_LINE = re.compile(r"^(?:Caused by:\s*|Exception in thread \"[^\"]*\"\s*)?([A-Za-z_][\w.$]*(?:Error|Exception|Exit|"
                      r"Interrupt|Fault|Failure|Timeout))\b(?::\s*(.*))?|^(panic): (.*)")
INFER_ERROR = re.compile(r"(?i)\b(error|failed|failure|fatal|exception|panic|segfault|traceback)\b")
INFER_WARN = re.compile(r"(?i)\b(warn(ing)?|denied|refused|time[ds]? ?out|deprecated|retry(ing)?|unable|cannot|"
                        r"could not)\b")

JSON_LEVEL = ("level", "lvl", "severity", "levelname", "loglevel", "log.level", "@l", "status")
JSON_MSG = ("msg", "message", "@m", "@mt", "event", "text", "log", "textPayload")
JSON_TIME = ("time", "timestamp", "ts", "@timestamp", "@t", "datetime", "date", "asctime", "t")
JSON_ERR = ("error", "err", "exception", "exc_info", "stack", "stack_trace", "stacktrace", "error.message")

ACCESS = re.compile(r'^(?:(\S+)\s+)?(\S+)\s+(\S+)\s+(\S+)\s+\[([^\]]+)\]\s+"([^"]*)"\s+(\d{3})\s+(\d+|-)'
                    r'(?:\s+"((?:[^"\\]|\\.)*)"\s+"((?:[^"\\]|\\.)*)")?(.*)$')
DUR_KV = re.compile(r'(?i)\b(request_time|rt|upstream_response_time|urt|rtime|response_time|duration_ms|ms|us|usec|'
                    r'duration|took|time_taken|elapsed)[=:]"?(\d+(?:\.\d+)?)(ms|us|µs|s)?\b')
DUR_BARE = re.compile(r'^\s+"?(\d+(?:\.\d+)?)"?(?:\s|$)')
RFC5424 = re.compile(r'^<(\d{1,3})>\d{1,2} (\S+) (\S+) (\S+) (\S+) (\S+) '
                     r'(-|(?:\[(?:[^\]\\"]|\\.|"(?:[^"\\]|\\.)*")*\])+)\s?(.*)$')
RFC3164 = re.compile(r"^(?:<(\d{1,3})>)?([A-Z][a-z]{2}\s+\d{1,2} \d{2}:\d{2}:\d{2}|\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}"
                     r"(?:\.\d+)?(?:Z|[+-]\d{2}:\d{2})?) (\S+) ([^\s:\[]+)(?:\[(\d+)\])?: ?(.*)$")
PY_DEFAULT = re.compile(r"^(CRITICAL|ERROR|WARNING|INFO|DEBUG|NOTSET|FATAL|WARN):([^:\s]*):(.*)$")
PY_ASCTIME = re.compile(r"^\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2},\d{3}\b")
KLOG = re.compile(r"^([IWEF])(\d{2})(\d{2}) (\d{2}:\d{2}:\d{2})\.\d+\s+\d+ ([^\]\s]+)\] (.*)$")
CRI = re.compile(r"^(\d{4}-\d{2}-\d{2}T\S+) (stdout|stderr) ([FP]) ?(.*)$")
FORMATS = ["docker_json", "json_lines", "kubernetes_cri", "apache_combined", "apache_common", "syslog_rfc5424",
           "syslog_rfc3164", "python_logging", "klog", "generic"]

# Normalization of messages into signatures (order matters).
NORMALIZE = [
    (re.compile(r"\b[a-z][\w+.-]*://\S+"), "<url>"),
    (re.compile(r"\b[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}\b"), "<uuid>"),
    (re.compile(r"\b[\w.+-]+@[\w-]+\.[\w.-]+\b"), "<email>"),
    (re.compile(r"\b\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}:\d{2}(?:[.,]\d+)?(?:Z|[+-]\d{2}:?\d{2})?"), "<time>"),
    (re.compile(r"\b(?:\d{1,3}\.){3}\d{1,3}(?::\d+)?\b|\b(?:[0-9a-fA-F]{1,4}:){3,7}[0-9a-fA-F]{1,4}\b"), "<ip>"),
    (re.compile(r"\b0x[0-9a-fA-F]+\b|\b(?=[0-9a-f]*\d)(?=[0-9a-f]*[a-f])[0-9a-f]{8,}\b"), "<hex>"),
    (re.compile(r"(?:[A-Za-z]:)?(?:[\\/][\w.@~+-]+){2,}[\\/]?"), "<path>"),
    (re.compile(r'"[^"\n]*"'), '"<str>"'),
    (re.compile(r"(?<![\w])'[^'\n]*'"), "'<str>'"),
    (re.compile(r"(?i)\b([\w.-]*(?:id|uuid|token|session|trace|span|key))([=:])\s*[^\s,;)\]}]+"), r"\1\2<id>"),
    (re.compile(r"(?i)\b\d+(?:[.:]\d+)*(?:ms|us|µs|ns|s|m|h|kb|mb|gb|b|%)?\b"), "<n>"),
]


def normalize_message(text: str) -> str:
    text = text[:600]
    for pattern, repl in NORMALIZE:
        text = pattern.sub(repl, text)
    return clip(re.sub(r"\s+", " ", text).strip(), 200)


def _level(value: Any) -> Optional[str]:
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, (int, float)):
        number = int(value)
        if number in (10, 20, 30, 40, 50, 60):  # pino / bunyan
            return ["TRACE", "DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"][number // 10 - 1]
        return SYSLOG_SEVERITY[number] if 0 <= number <= 7 else None
    return LEVELS.get(str(value).strip().lower())


def norm_time(raw: Any) -> Optional[str]:
    """``raw`` as 'YYYY-MM-DD HH:MM:SS' (or a shorter form without a year); None if not a time."""
    if raw is None or isinstance(raw, bool):
        return None
    if isinstance(raw, (int, float)) or re.fullmatch(r"\d{9,19}(\.\d+)?", str(raw).strip()):
        number = float(raw)
        for scale in (1, 1e3, 1e6, 1e9):
            if 1e9 <= number / scale < 1e10:
                return datetime.fromtimestamp(number / scale, tz=timezone.utc).strftime("%Y-%m-%d %H:%M:%S")
        return None
    text = str(raw)
    m = re.search(r"(\d{4})[-/](\d{2})[-/](\d{2})[T ](\d{2}:\d{2}:\d{2})", text)
    if m:
        return f"{m[1]}-{m[2]}-{m[3]} {m[4]}"
    m = re.search(r"(\d{2})/([A-Za-z]{3})/(\d{4}):(\d{2}:\d{2}:\d{2})", text)
    if m and m[2].lower() in MONTHS:
        return f"{m[3]}-{MONTHS[m[2].lower()]:02d}-{m[1]} {m[4]}"
    m = re.search(r"([A-Z][a-z]{2})\s+(\d{1,2}) (\d{2}:\d{2}:\d{2})", text)
    if m and m[1].lower() in MONTHS:
        return f"{m[1]} {int(m[2]):02d} {m[3]}"
    m = re.search(r"\b(\d{2}:\d{2}:\d{2})\b", text)
    return m[1] if m else None


def _get(obj: Dict[str, Any], keys: Tuple[str, ...]) -> Any:
    for key in keys:
        value: Any = obj
        for part in [key] if key in obj else key.split("."):
            value = value.get(part) if isinstance(value, dict) else None
        if value not in (None, ""):
            return value
    return None


def _exception_of(text: str) -> Optional[str]:
    """The first unindented exception line of a traceback or error text."""
    for line in text.splitlines()[:200]:
        m = EXC_LINE.match(line)
        if m:
            return clip(line.strip(), 200)
    return None


def _generic(text: str) -> Dict[str, Any]:
    """Level, time and message of a free-form log line."""
    entry: Dict[str, Any] = {"time": None, "level": None}
    rest = text
    m = TS_START.match(text)
    if m:
        entry["time"] = m[1]
        rest = text[m.end():]
    head = rest[:160]
    for pattern in (LEVEL_START, LEVEL_BRACKET, LEVEL_KV, LEVEL_UPPER):
        lm = pattern.search(head)
        if lm and LEVELS.get(lm[1].lower()):
            entry["level"] = LEVELS[lm[1].lower()]
            if pattern is not LEVEL_KV:
                rest = (rest[:lm.start()] + " " + rest[lm.end():])
            break
    entry["message"] = rest.strip(" -:|]\t")
    entry["new"] = bool(m) or entry["level"] is not None
    return entry


def _parse_json(text: str) -> Optional[Dict[str, Any]]:
    if not text.startswith("{"):
        return None
    try:
        obj = json.loads(text)
    except ValueError:
        return None
    if not isinstance(obj, dict):
        return None
    level = _level(_get(obj, JSON_LEVEL))
    message = _get(obj, JSON_MSG)
    if not isinstance(message, str):
        message = json.dumps({k: v for k, v in obj.items() if k not in JSON_TIME + JSON_LEVEL}, default=str)[:300]
    err = _get(obj, JSON_ERR)
    exception = None
    if isinstance(err, dict):
        err = err.get("message") or err.get("msg") or err.get("type") or json.dumps(err, default=str)[:200]
    if isinstance(err, str) and err.strip():
        exception = _exception_of(err)
        first = err.strip().splitlines()[0][:200]
        if first not in message:
            message = f"{message} (error: {first})"
    return {"time": _get(obj, JSON_TIME), "level": level, "message": message.strip(), "exception": exception}


def _parse_access(text: str) -> Optional[Dict[str, Any]]:
    m = ACCESS.match(text)
    if not m:
        return None
    request = m[6].split()
    status = int(m[7])
    entry = {"time": m[5], "ip": m[2], "status": status, "method": request[0] if request else "-",
             "path": request[1] if len(request) > 1 else (m[6] or "-"), "combined": m[9] is not None,
             "level": "ERROR" if status >= 500 else "WARNING" if status >= 400 else "INFO"}
    rest = m[11] or ""
    kv = DUR_KV.search(rest)
    if kv:
        value, unit, key = float(kv[2]), (kv[3] or "").lower(), kv[1].lower()
        if not unit:
            unit = ("s" if key in ("request_time", "rt", "upstream_response_time", "urt", "rtime", "response_time")
                    else "ms" if key in ("duration_ms", "ms") else "us" if key in ("us", "usec")
                    else "s" if "." in kv[2] else "ms")
        entry["duration_ms"] = value * {"s": 1000, "ms": 1, "us": 0.001, "µs": 0.001}[unit]
    else:
        bare = DUR_BARE.match(rest)
        if bare:  # nginx $request_time (seconds, with a dot) or Apache %D (microseconds)
            entry["duration_ms"] = float(bare[1]) * (1000 if "." in bare[1] else 0.001)
    entry["message"] = entry["signature"] = f"{status} {entry['method']} {route(entry['path'])}"
    return entry


def route(path: str) -> str:
    path = path.split("?", 1)[0]
    segments = []
    for seg in path.split("/"):
        if re.fullmatch(r"\d+", seg):
            seg = "{n}"
        elif re.fullmatch(r"[0-9a-fA-F-]{32,36}|(?=.*\d)[0-9a-f]{8,}|(?=.*\d)(?=.*[A-Za-z])[\w-]{16,}", seg):
            seg = "{id}"
        segments.append(seg)
    return clip("/".join(segments), 120)


def _parse_line(fmt: str, text: str) -> Optional[Dict[str, Any]]:
    """An entry dict if ``text`` is a new entry in format ``fmt``, else None."""
    if fmt in ("json_lines", "docker_json", "kubernetes_cri"):
        return _parse_json(text)
    if fmt.startswith("apache"):
        return _parse_access(text)
    if fmt == "syslog_rfc5424":
        m = RFC5424.match(text)
        if m:
            g = _generic(m[8])
            return {"time": m[2], "level": SYSLOG_SEVERITY[int(m[1]) % 8], "message": f"{m[4]}: {g['message']}"}
        return None
    if fmt == "syslog_rfc3164":
        m = RFC3164.match(text)
        if m:
            g = _generic(m[6])
            level = SYSLOG_SEVERITY[int(m[1]) % 8] if m[1] else g["level"]
            return {"time": m[2], "level": level, "message": f"{m[4]}: {g['message']}"}
        return None
    if fmt == "python_logging":
        m = PY_DEFAULT.match(text)
        if m:
            return {"time": None, "level": LEVELS.get(m[1].lower(), "INFO"), "message": f"{m[2]}: {m[3]}"}
        if PY_ASCTIME.match(text):
            g = _generic(text)
            return g if g["level"] else None
        return None
    if fmt == "klog":
        m = KLOG.match(text)
        if m:
            level = {"I": "INFO", "W": "WARNING", "E": "ERROR", "F": "CRITICAL"}[m[1]]
            return {"time": f"{m[2]}-{m[3]} {m[4]}", "level": level, "message": f"{m[5]}] {m[6]}"}
        return None
    g = _generic(text)
    return g if g["new"] else None


def detect_format(lines: List[str]) -> Tuple[str, float]:
    sample = [line for line in lines[:400] if line.strip()][:300]
    if not sample:
        return "generic", 0.0
    scores: Dict[str, float] = {}
    for fmt in FORMATS:
        hits = 0
        for line in sample:
            if fmt == "docker_json":
                try:
                    obj = json.loads(line) if line.startswith("{") else None
                except ValueError:
                    obj = None
                hits += isinstance(obj, dict) and isinstance(obj.get("log"), str) and ("stream" in obj or "time" in obj)
            elif fmt == "kubernetes_cri":
                hits += bool(CRI.match(line))
            elif fmt == "apache_combined":
                entry = _parse_access(line)
                hits += bool(entry and entry["combined"])
            else:
                hits += _parse_line(fmt, line) is not None
        scores[fmt] = hits / len(sample) * (0.8 if fmt == "generic" else 1.0)
    best = max(FORMATS, key=lambda f: (scores[f], -FORMATS.index(f)))
    if scores["apache_common"] > 0 and best in ("apache_common", "apache_combined"):
        best = "apache_combined" if scores["apache_combined"] >= scores["apache_common"] * 0.5 else "apache_common"
    if scores[best] < 0.3 and best != "generic":
        best = "generic"
    return best, round(scores[best] / (0.8 if best == "generic" else 1.0), 2)


def _inner_lines(fmt: str, lines: List[str]) -> List[Tuple[int, str, Optional[str]]]:
    """(line number, text, outer time): Docker and CRI wrappers removed; CRI partial lines joined."""
    out: List[Tuple[int, str, Optional[str]]] = []
    partial = ""
    for number, line in enumerate(lines, 1):
        if fmt == "docker_json" and line.startswith("{"):
            try:
                obj = json.loads(line)
            except ValueError:
                obj = None
            if isinstance(obj, dict) and isinstance(obj.get("log"), str):
                for piece in obj["log"].rstrip("\n").splitlines() or [""]:
                    out.append((number, piece, obj.get("time")))
                continue
        if fmt == "kubernetes_cri":
            m = CRI.match(line)
            if m:
                if m[3] == "P":
                    partial += m[4]
                    continue
                out.append((number, partial + m[4], m[1]))
                partial = ""
                continue
        out.append((number, line, None))
    return out


class Log_Analyzer_Tool(BaseTool):
    tool_category = "Software engineering"
    load_with_all = False

    def __init__(self) -> None:
        super().__init__(
            tool_name="Log_Analyzer_Tool",
            tool_description=(
                "Analyzes pasted log text (up to 1 MB) offline: detects the format (JSON lines, Docker/Kubernetes, "
                "Apache/nginx access logs, syslog RFC 3164/5424, Python logging, klog, generic 'LEVEL message'), "
                "counts entries per level, groups warnings and errors into normalized signatures (numbers, ids, IPs, "
                "paths and quoted values masked) with counts, first/last times and an example, summarizes access "
                "logs (status codes, top paths and IPs, slowest requests) and finds the busiest minutes. Use it "
                "before reading a long log by eye; parse a single traceback with Stack_Trace_Parser_Tool."),
            tool_version="1.0.0",
            input_types={
                "log_text": "str - The log lines as pasted text (at most 1 MB is read).",
                "format": "str - 'auto' (default) or one of: " + ", ".join(FORMATS) + ".",
                "top": "int - Number of signatures and top paths/IPs to return (default 10, at most 30).",
                "min_level": "str - Lowest level grouped into signatures: 'warning' (default), 'error', 'info' or "
                             "'debug'.",
            },
            output_type=("dict - {'summary', 'format', 'format_confidence', 'lines', 'entries', 'levels': {level: "
                         "count}, 'time_range', 'top_signatures': [{'signature', 'level', 'count', 'first', 'last', "
                         "'first_line', 'example', 'exception'}], 'exceptions', 'access' (access logs: "
                         "'status_codes', 'status_classes', 'top_paths' (query dropped, ids as {n}/{id}), 'top_ips', "
                         "'slowest'), 'bursts': {'busiest_minutes': [...]}, 'notes'}; {'error': ...} on failure."),
            demo_commands=[
                {"command": 'execution = tool.execute(log_text="2024-05-01 12:00:01,123 ERROR app.db: Connection to '
                            '10.0.0.5:5432 failed after 3 retries\\n2024-05-01 12:00:09,456 INFO app: started")',
                 "description": "Summarize a Python application log."},
                {"command": "execution = tool.execute(log_text=access_log_text, top=5)",
                 "description": "Status codes, top paths/IPs and slowest requests of an nginx access log."},
                {"command": 'execution = tool.execute(log_text=log_text, min_level="error")',
                 "description": "Group only errors and critical entries."},
            ],
            user_metadata={
                "limitation": "Format detection uses the first 300 lines; mixed logs fall back to 'generic'. Entries "
                              "without a level are counted as UNKNOWN unless words like 'failed' or 'timeout' imply "
                              "one (counted in 'inferred_levels'). Access-log durations without a unit are assumed "
                              "seconds with a dot (nginx) or microseconds without (Apache %D).",
                "best_practice": "Paste the raw log, not a summary. Take a top signature's 'exception' or example to "
                                 "Stack_Trace_Parser_Tool or StackOverflow_Search_Tool.",
            },
        )

    def execute(self, log_text: str = "", format: str = "auto", top: Any = 10, min_level: str = "warning",
                **kwargs: Any) -> Dict[str, Any]:
        text = log_text or kwargs.get("text") or kwargs.get("log") or ""
        if not isinstance(text, str):
            text = str(text)
        if not text.strip():
            return error_result("Give the log text to analyze, e.g. log_text='2024-05-01 12:00:01 ERROR ...'.")
        notes: List[str] = []
        if len(text) > MAX_LOG_CHARS:
            text = text[:MAX_LOG_CHARS]
            notes.append(f"Only the first {MAX_LOG_CHARS:,} characters were analyzed.")
        top_n = _int(top, 10, 1, 30)
        threshold = LEVELS.get(str(min_level or "warning").strip().lower(), "WARNING")
        fmt = (format or "auto").strip().lower().replace("-", "_")
        lines = [line[:MAX_LINE] for line in text.splitlines()]
        if fmt in ("", "auto"):
            fmt, confidence = detect_format(lines)
        elif fmt not in FORMATS:
            return error_result(f"Unknown format '{format}'. Use 'auto' or one of: {', '.join(FORMATS)}.")
        else:
            confidence = None
        inner_fmt = "json_lines" if fmt in ("docker_json", "kubernetes_cri") else fmt

        entries: List[Dict[str, Any]] = []
        off_format = 0
        for number, line, outer_time in _inner_lines(fmt, lines):
            if not line.strip():
                continue
            entry = _parse_line(inner_fmt, line)
            if entry is None:
                if entries and CONTINUATION.match(line):
                    last = entries[-1]
                    last["continuation"] = last.get("continuation", 0) + 1
                    if not last.get("exception") and EXC_LINE.match(line.strip()):
                        last["exception"] = clip(line.strip(), 200)
                    continue
                if fmt not in ("generic", "docker_json", "kubernetes_cri"):
                    off_format += 1
                entry = _generic(line)
            entry["line_no"] = number
            entry["raw"] = line
            if outer_time and not entry.get("time"):
                entry["time"] = outer_time
            entries.append(entry)
        if not entries:
            return error_result("No log entries were found in the text.")
        return self._report(fmt, confidence, lines, entries, off_format, top_n, threshold, notes)

    def _report(self, fmt: str, confidence: Optional[float], lines: List[str], entries: List[Dict[str, Any]],
                off_format: int, top_n: int, threshold: str, notes: List[str]) -> Dict[str, Any]:
        levels: Counter = Counter()
        inferred = 0
        signatures: Dict[str, Dict[str, Any]] = {}
        exceptions: Counter = Counter()
        minutes: Counter = Counter()
        error_minutes: Counter = Counter()
        times: List[str] = []
        for entry in entries:
            level = entry.get("level")
            if not level:
                message = entry.get("message") or ""
                level = "ERROR" if INFER_ERROR.search(message) else "WARNING" if INFER_WARN.search(message) else None
                inferred += level is not None
                level = level or "UNKNOWN"
            levels[level] += 1
            when = norm_time(entry.get("time"))
            if when:
                times.append(when)
                minutes[when[:-3]] += 1
                if RANKS[level] >= RANKS["ERROR"]:
                    error_minutes[when[:-3]] += 1
            exc = entry.get("exception")
            if exc:
                m = EXC_LINE.match(exc)
                if m:
                    exceptions[m[1] or m[3]] += 1
            if RANKS[level] < RANKS[threshold]:
                continue
            key = entry.get("signature") or normalize_message(entry.get("message") or entry["raw"]) or "(empty)"
            sig = signatures.get(key)
            if sig is None:
                sig = signatures[key] = {"signature": key, "level": level, "count": 0, "first": when,
                                         "first_line": entry["line_no"], "example": clip(entry["raw"].strip(), 300)}
                if exc:
                    sig["exception"] = exc
            sig["count"] += 1
            if when:
                sig["last"] = when
            if RANKS[level] > RANKS[sig["level"]]:
                sig["level"] = level
        top_sigs = sorted(signatures.values(), key=lambda s: (-s["count"], -RANKS[s["level"]]))[:top_n]
        for sig in top_sigs:
            if not sig["first"]:
                sig.pop("first")
                sig.pop("last", None)
        order = sorted(levels, key=lambda name: -RANKS[name])
        errors = sum(levels[name] for name in ("ERROR", "CRITICAL"))
        result: Dict[str, Any] = {
            "format": fmt, "lines": len(lines), "entries": len(entries),
            "levels": {name: levels[name] for name in order},
            "error_rate": round(errors / len(entries), 4),
        }
        if confidence is not None:
            result["format_confidence"] = confidence
        if off_format:
            result["lines_not_in_format"] = off_format
        if inferred:
            result["inferred_levels"] = inferred
        if times:
            result["time_range"] = {"first": times[0], "last": times[-1]}
        result["top_signatures"] = top_sigs
        if len(signatures) > len(top_sigs):
            result["other_signatures"] = len(signatures) - len(top_sigs)
        if exceptions:
            result["exceptions"] = dict(exceptions.most_common(top_n))
        if fmt.startswith("apache"):
            result["access"] = self._access(entries, top_n, notes)
        if len(minutes) > 1:
            result["bursts"] = {
                "busiest_minutes": [{"minute": m, "lines": c, "errors": error_minutes.get(m, 0)}
                                    for m, c in minutes.most_common(5)],
                "active_minutes": len(minutes),
                "avg_lines_per_active_minute": round(sum(minutes.values()) / len(minutes), 1),
            }
            if error_minutes:
                result["bursts"]["peak_error_minutes"] = [{"minute": m, "errors": c}
                                                          for m, c in error_minutes.most_common(3)]
        headline = f"{len(entries):,} entries ({fmt}): " + ", ".join(f"{levels[n]} {n}" for n in order[:4])
        if top_sigs:
            headline += f". Most frequent {top_sigs[0]['level']}: '{clip(top_sigs[0]['signature'], 100)}' " \
                        f"x{top_sigs[0]['count']}"
        result = {"summary": headline + ".", **result}
        if notes:
            result["notes"] = notes
        while len(json.dumps(result, default=str)) > 8000 and len(result["top_signatures"]) > 3:
            result["top_signatures"] = result["top_signatures"][:-1]
            for sig in result["top_signatures"]:
                sig["example"] = clip(sig["example"], 160)
        return result

    @staticmethod
    def _access(entries: List[Dict[str, Any]], top_n: int, notes: List[str]) -> Dict[str, Any]:
        requests_ = [e for e in entries if "status" in e]
        statuses = Counter(str(e["status"]) for e in requests_)
        classes = Counter(f"{e['status'] // 100}xx" for e in requests_)
        paths: Dict[str, List[int]] = {}
        for e in requests_:
            counts = paths.setdefault(route(e["path"]), [0, 0])
            counts[0] += 1
            counts[1] += e["status"] >= 400
        ips = Counter(e["ip"] for e in requests_)
        out: Dict[str, Any] = {
            "requests": len(requests_),
            "status_codes": dict(statuses.most_common(15)),
            "status_classes": dict(sorted(classes.items())),
            "methods": dict(Counter(e["method"] for e in requests_).most_common(8)),
            "top_paths": [{"path": p, "count": c[0], "errors": c[1]}
                          for p, c in sorted(paths.items(), key=lambda kv: -kv[1][0])[:top_n]],
            "top_ips": [{"ip": ip, "count": c} for ip, c in ips.most_common(top_n)],
        }
        timed = [e for e in requests_ if "duration_ms" in e]
        if timed:
            slowest = sorted(timed, key=lambda e: -e["duration_ms"])[:5]
            out["slowest"] = [{"duration_ms": round(e["duration_ms"], 3), "method": e["method"],
                               "path": clip(e["path"], 120), "status": e["status"], "time": e["time"],
                               "line": e["line_no"]} for e in slowest]
            values = sorted(e["duration_ms"] for e in timed)
            out["duration_ms"] = {"median": round(values[len(values) // 2], 3),
                                  "p95": round(values[min(len(values) - 1, int(len(values) * 0.95))], 3)}
            notes.append("Durations without a unit were read as seconds if they have a dot (nginx $request_time), "
                         "else as microseconds (Apache %D).")
        return out


# =========================================================================== #
# Stack traces
# =========================================================================== #
PY_HEAD = re.compile(r"^\s*(?:\+ )?(?:Exception Group )?Traceback \(most recent call last\):\s*$")
PY_FRAME = re.compile(r'^\s*File "(?P<file>[^"]+)", line (?P<line>\d+)(?:, in (?P<func>.+?))?\s*$')
PY_CHAIN = {"During handling of the above exception, another exception occurred:": "during_handling",
            "The above exception was the direct cause of the following exception:": "direct_cause"}
PY_EXC = re.compile(r"^(?P<type>[A-Za-z_][\w.]*)(?::\s?(?P<msg>.*))?$")
JAVA_FRAME = re.compile(r"^\s*at\s+(?P<sym>[^\s(]+)\((?P<loc>[^)]*)\)\s*(?:~?\[[^\]]*\])?\s*$")
JAVA_LOC = re.compile(r"^(?:[\w$.\-]+(?::\d+)?|Native Method|Unknown Source|Compiled Code|<generated>)$")
JAVA_MORE = re.compile(r"^\s*\.\.\. (\d+) (?:more|common frames omitted)\s*$")
JAVA_EXC = re.compile(r"^\s*(?P<prefix>Caused by:|Suppressed:|Wrapped by:)?\s*(?:Exception in thread \"[^\"]*\"\s+)?"
                      r"(?P<type>[A-Za-z_$][\w$]*(?:\.[A-Za-z_$][\w$]*)+|[A-Z][\w$]*(?:Exception|Error|Throwable))"
                      r"(?::\s?(?P<msg>.*))?$")
V8_FRAME = re.compile(r"^\s*at\s+(?:(?P<func>.*?)\s+\((?P<loc>.*)\)|(?P<loc2>\S.*?))\s*\{?\s*$")
GECKO_FRAME = re.compile(r"^\s*(?P<func>[^@\s]*)@(?P<loc>\S+:\d+(?::\d+)?)\s*$")
JS_LOC = re.compile(r"^(?P<file>.*?):(?P<line>\d+)(?::(?P<col>\d+))?$")
JS_EXC = re.compile(r"^\s*(?:Uncaught\s+(?:\(in promise\)\s+)?)?(?:\[cause\]:\s*)?(?P<type>[A-Z][\w$]*(?:Error|Exception)"
                    r"|Error|DOMException)(?:\s*\[(?P<code>[\w-]+)\])?(?::\s?(?P<msg>.*))?$")
GO_PANIC = re.compile(r"^\s*(?P<kind>panic|fatal error): (?P<msg>.*?)(?: \[recovered\])?\s*$")
GO_GOROUTINE = re.compile(r"^goroutine \d+ \[[^\]]+\]:\s*$")
GO_FILE = re.compile(r"^\s+(?P<file>\S.*?\.(?:go|s)):(?P<line>\d+)(?: \+0x[0-9a-f]+)?\s*$")
NET_FRAME = re.compile(r"^\s*at\s+(?P<func>[^\s(][^(]*\(.*?\))(?:\s+in\s+(?P<file>.+?):line\s+(?P<line>\d+))?\s*$")
NET_EXC = re.compile(r"^\s*(?:Unhandled [Ee]xception[.:]\s*)?(?:--->\s*)?(?P<type>[A-Za-z_][\w`]*(?:\.[A-Za-z_][\w`]*)+"
                     r"|[A-Z]\w*Exception)(?::\s?(?P<msg>.*?))?\s*$")
RB_FIRST = re.compile(r"^(?P<file>(?:[A-Za-z]:)?[^:\s][^:]*?):(?P<line>\d+):in [`'](?P<func>[^']*)': (?P<msg>.*?)"
                      r"(?: \((?P<type>[A-Z][\w:]*)\))?\s*$")
RB_FRAME = re.compile(r"^\s*(?:from\s+)?(?P<file>(?:[A-Za-z]:)?[^:\s][^:]*?):(?P<line>\d+):in [`'](?P<func>[^']*)'\s*$")
RB_RAILS = re.compile(r"^(?P<type>[A-Z]\w*(?:::[A-Z]\w*)+|[A-Z]\w*(?:Error|Exception|NotFound|Invalid))"
                      r"(?: \((?P<msg>.*)\)|: (?P<msg2>.*))?:?\s*$")
PHP_EXC = re.compile(r"^(?:\[[^\]]*\]\s*)?(?:PHP )?(?:(?P<level>Fatal error|Parse error|Warning|Notice|Deprecated):\s+)?"
                     r"(?:Uncaught |Next )?(?P<body>.*?) in (?P<file>\S+?)(?::(?P<line>\d+)| on line (?P<line2>\d+))\s*$")
PHP_FRAME = re.compile(r"^\s*#(?P<n>\d+)\s+(?:(?P<file>[^(]+?)\((?P<line>\d+)\)|(?P<special>\[internal function\]|"
                       r"\{main\}))(?::\s*(?P<call>.*))?\s*$")

LIB_PATH = re.compile(
    r"(?i)site-packages|dist-packages|node_modules|<frozen |[\\/]lib[\\/]python\d|[\\/]python\d+[\\/]lib[\\/]|"
    r"^/usr/(?:local/)?lib/|[\\/]vendor[\\/]|[\\/]gems[\\/]|[\\/]lib[\\/]ruby[\\/]|<internal:|^node:|^internal[\\/]|"
    r"[\\/]pkg[\\/]mod[\\/]|/usr/local/go/|/usr/lib/go|[\\/]libexec[\\/]src[\\/]|[\\/]go[\\/]src[\\/]"
    r"(?:runtime|net|sync|reflect|testing|os|io|fmt|encoding|internal|syscall|context|database)[\\/]|"
    r"webpack[\\/]bootstrap|^\[internal function\]$|^native$|^<anonymous>$|^index \d+$|vendors?~|chunk-vendors|unpkg\.com|"
    r"cdn\.jsdelivr|cdnjs\.")
JVM_LIB = re.compile(r"^(?:java|javax|jdk|sun|com\.sun|kotlin|kotlinx|scala|jakarta|org\.(?:springframework|apache|"
                     r"hibernate|junit|gradle|jetbrains|eclipse|slf4j|codehaus|glassfish|jboss|mockito|testng|aspectj)|"
                     r"io\.(?:netty|reactivex|grpc|micronaut|quarkus)|com\.(?:fasterxml|google|zaxxer|mysql|amazonaws|"
                     r"android)|ch\.qos|junit|reactor|okhttp3|okio|retrofit2|android|androidx|dalvik|groovy|akka|"
                     r"net\.bytebuddy|software\.amazon|feign)\.|\$\$(?:Lambda|EnhancerBySpringCGLIB)")
NET_LIB = re.compile(r"^(?:System|Microsoft|MS|Newtonsoft|NUnit|Xunit|Castle|Autofac|Npgsql|Serilog|StackExchange|"
                     r"Polly|MediatR|AutoMapper|Dapper|Grpc|Amazon|Swashbuckle)\.")
GO_LIB = re.compile(r"^(?:runtime|testing|reflect|sync|net/http|internal/|syscall)[./]")
FRAMEWORKS = [("django", r"django"), ("flask", r"[\\/]flask[\\/]"), ("fastapi", r"fastapi"), ("pandas", r"pandas"),
              ("sqlalchemy", r"sqlalchemy"), ("spring-boot", r"org\.springframework"), ("hibernate", r"hibernate"),
              ("android", r"^androidx?\."), ("reactjs", r"react-dom"), ("next.js", r"[\\/]next[\\/]dist"),
              ("express", r"[\\/]express[\\/]"), ("angular", r"@angular"), ("ruby-on-rails", r"actionpack|"
              r"activerecord|railties"), ("laravel", r"laravel|Illuminate"), ("symfony", r"symfony"),
              ("asp.net-core", r"Microsoft\.AspNetCore"), ("entity-framework-core", r"EntityFrameworkCore"),
              ("go-gin", r"gin-gonic")]
LANG_TAGS = {"python": "python", "java": "java", "kotlin": "kotlin", "scala": "scala", "javascript": "javascript",
             "node": "node.js", "go": "go", "dotnet": "c#", "ruby": "ruby", "php": "php"}
LANG_ALIASES = {"py": "python", "python3": "python", "js": "javascript", "node": "javascript", "nodejs": "javascript",
                "typescript": "javascript", "ts": "javascript", "browser": "javascript", "golang": "go",
                "csharp": "dotnet", "c#": "dotnet", ".net": "dotnet", "net": "dotnet", "rb": "ruby", "jvm": "java"}
ORDER_LAST = "most recent call last"
ORDER_FIRST = "most recent call first"

QUERY_NOISE = [
    re.compile(r'File "[^"]+"'), re.compile(r"\b[a-z][\w+.-]*://\S+"),
    re.compile(r"\b[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}\b"),
    re.compile(r"\b0x[0-9a-fA-F]+\b|\b(?=[0-9a-f]*\d)[0-9a-f]{10,}\b"),
    re.compile(r"(?:[A-Za-z]:)?(?:[\\/][\w.@~+\-]+){2,}[\\/]?(?::\d+)*"), re.compile(r"\b[\w.+-]+@[\w-]+\.[\w.-]+\b"),
    re.compile(r"\b(?:\d{1,3}\.){3}\d{1,3}(?::\d+)?\b"), re.compile(r"\b\d{4,}\b"),
    re.compile(r"(['\"`])[^'\"`]{31,}\1"), re.compile(r"\(\s*\)|\[\s*\]|''|\"\"|``"),
]


def _frame(file: Optional[str], line: Any, func: Optional[str], col: Any = None, lang: str = "") -> Dict[str, Any]:
    frame: Dict[str, Any] = {}
    if file:
        frame["file"] = file.strip()
    if line not in (None, ""):
        frame["line"] = int(line)
    if col not in (None, ""):
        frame["column"] = int(col)
    if func:
        frame["function"] = clip(func.strip(), 160)
    name, path = frame.get("function", ""), frame.get("file", "")
    library = bool(path and LIB_PATH.search(path))
    if lang == "java":
        library = library or bool(JVM_LIB.search(name)) or path in ("Native Method", "Unknown Source", "<generated>")
    elif lang == "dotnet":
        library = library or bool(NET_LIB.search(name))
    elif lang == "go":
        library = library or bool(GO_LIB.search(name.replace("created by ", "")))
    elif not path:
        library = True
    frame["library"] = library
    return frame


def _new_exc(etype: str, message: Optional[str], relation: Optional[str] = None) -> Dict[str, Any]:
    exc: Dict[str, Any] = {"type": etype.strip(), "message": (message or "").strip(), "frames": []}
    if relation:
        exc["relation"] = relation
    return exc


def _parse_python(lines: List[str]) -> List[List[Dict[str, Any]]]:
    chains: List[List[Dict[str, Any]]] = []
    current: Optional[Dict[str, Any]] = None
    relation: Optional[str] = None
    state = "idle"
    for raw in lines:
        if re.match(r"^\s*\+[-+]", raw):
            continue
        line = re.sub(r"^(\s*)\| ?", r"\1", raw).rstrip()
        stripped = line.strip()
        if stripped in PY_CHAIN:
            relation, state = PY_CHAIN[stripped], "idle"
            continue
        frame = PY_FRAME.match(line)
        if PY_HEAD.match(line) or (frame and state != "frames"):
            current = _new_exc("", "", relation)
            if relation and chains:
                chains[-1].append(current)
            else:
                chains.append([current])
            relation, state = None, "frames"
            if not frame:
                continue
        if state == "frames" and current is not None:
            if frame:
                current["frames"].append(_frame(frame["file"], frame["line"], frame["func"]))
            elif not stripped or re.fullmatch(r"[\^~\s]+", stripped) or stripped.startswith("[Previous line"):
                continue
            elif line[:1].isspace():
                if current["frames"] and "code" not in current["frames"][-1]:
                    current["frames"][-1]["code"] = clip(stripped, 120)
            else:
                m = PY_EXC.match(stripped)
                current["type"], current["message"] = (m["type"], m["msg"] or "") if m else (stripped, "")
                state = "exc"
            continue
        if state == "exc" and current is not None:
            if not stripped:
                state = "idle"
            elif re.match(r"^[A-Za-z_][\w.]*(?:Error|Exception|Warning|Exit|Interrupt|Group)(?::|$)", stripped) \
                    and chains:
                current = _new_exc(*(PY_EXC.match(stripped).group("type", "msg")), "sub-exception of the group")
                chains[-1].append(current)
            elif current["message"].count("\n") < 4:
                current["message"] += "\n" + stripped
    return [[e for e in chain if e["type"]] for chain in chains if any(e["type"] for e in chain)]


def _parse_java(lines: List[str]) -> List[List[Dict[str, Any]]]:
    chains: List[List[Dict[str, Any]]] = []
    current: Optional[Dict[str, Any]] = None
    for line in lines:
        frame = JAVA_FRAME.match(line)
        if frame and current is not None and JAVA_LOC.match(frame["loc"]):
            sym = frame["sym"].rsplit("/", 1)[-1]
            loc = frame["loc"].split(":")
            current["frames"].append(_frame(loc[0], loc[1] if len(loc) > 1 else None, sym, lang="java"))
            continue
        more = JAVA_MORE.match(line)
        if more and current is not None:
            current["omitted_frames"] = int(more[1])
            continue
        m = JAVA_EXC.match(line)
        if m and (m["prefix"] or current is None or current["frames"]):
            relation = {"Caused by:": "cause of the previous exception", "Suppressed:": "suppressed",
                        "Wrapped by:": "wraps the previous exception"}.get(m["prefix"] or "")
            current = _new_exc(m["type"], m["msg"], relation)
            if relation and chains:
                chains[-1].append(current)
            else:
                chains.append([current])
        elif current is not None and not current["frames"] and line.strip() and current["message"].count("\n") < 4:
            current["message"] += "\n" + line.strip()
    return chains


def _parse_js(lines: List[str]) -> List[List[Dict[str, Any]]]:
    chains: List[List[Dict[str, Any]]] = []
    current: Optional[Dict[str, Any]] = None
    for line in lines:
        v8 = V8_FRAME.match(line)
        gecko = None if v8 else GECKO_FRAME.match(line)
        if (v8 or gecko) and current is None:
            current = _new_exc("Error", "")
            chains.append([current])
        if v8 or gecko:
            func = (v8["func"] if v8 else gecko["func"]) or None
            loc = (v8["loc"] or v8["loc2"]) if v8 else gecko["loc"]
            parts = JS_LOC.match(loc.strip())
            if parts:
                current["frames"].append(_frame(parts["file"], parts["line"], func, parts["col"]))
            else:
                current["frames"].append(_frame(loc.strip(), None, func))
            continue
        code = re.match(r"^\s*code: '([\w-]+)'", line)
        if code and current is not None:
            current["code"] = code[1]
            continue
        m = JS_EXC.match(line)
        if m:
            cause = "[cause]:" in line
            current = _new_exc(m["type"], m["msg"], "cause of the previous error" if cause and chains else None)
            if m["code"]:
                current["code"] = m["code"]
            if cause and chains:
                chains[-1].append(current)
            else:
                chains.append([current])
    return chains


def _go_func(line: str) -> str:
    """'main.(*Server).handle(0xc0, {0x1})' -> 'main.(*Server).handle'."""
    line = re.sub(r" in goroutine \d+$", "", line)
    if line.endswith(")"):
        depth = 0
        for index in range(len(line) - 1, -1, -1):
            depth += {")": 1, "(": -1}.get(line[index], 0)
            if depth == 0:
                return line[:index] or line
    return line


def _parse_go(lines: List[str]) -> List[List[Dict[str, Any]]]:
    chain: List[Dict[str, Any]] = []
    goroutines = 0
    func: Optional[str] = None
    for line in lines:
        panic = GO_PANIC.match(line)
        if panic and goroutines == 0:
            msg = panic["msg"]
            etype = "fatal error" if panic["kind"] == "fatal error" else "panic"
            if msg.startswith("runtime error: "):
                etype, msg = "runtime error", msg[len("runtime error: "):]
            chain.append(_new_exc(etype, msg, "panicked again while recovering" if chain else None))
            continue
        if line.startswith("[signal ") and chain:
            chain[-1]["signal"] = line.strip("[] ")
            continue
        if GO_GOROUTINE.match(line):
            goroutines += 1
            if not chain:
                chain.append(_new_exc("goroutine dump", ""))
            continue
        if goroutines != 1 or not chain:
            continue
        where = GO_FILE.match(line)
        if where:
            chain[-1]["frames"].append(_frame(where["file"], where["line"], func, lang="go"))
            func = None
            continue
        if line.strip() and not line[:1].isspace():
            func = _go_func(line.strip())
    if chain and goroutines > 1:
        chain[-1]["other_goroutines"] = goroutines - 1
    return [chain] if chain else []


def _parse_dotnet(lines: List[str]) -> List[List[Dict[str, Any]]]:
    chain: List[Dict[str, Any]] = []
    target = -1
    for line in lines:
        if "--- End of inner exception stack trace ---" in line:
            target = max(0, target - 1)
            continue
        frame = NET_FRAME.match(line)
        if frame and chain:
            chain[target]["frames"].append(_frame(frame["file"], frame["line"], frame["func"], lang="dotnet"))
            continue
        if line.strip().startswith("---") and "--->" not in line:
            continue
        if any(e["frames"] for e in chain) and not line.strip().startswith("--->"):
            continue
        for part in re.split(r"\s*--->\s*", line):
            m = NET_EXC.match(part)
            if m and part.strip():
                chain.append(_new_exc(m["type"], m["msg"], "inner exception of the previous" if chain else None))
                target = len(chain) - 1
    return [chain] if chain else []


def _parse_ruby(lines: List[str]) -> List[List[Dict[str, Any]]]:
    chain: List[Dict[str, Any]] = []
    for line in lines:
        first = RB_FIRST.match(line)
        if first and not line.lstrip().startswith("from "):
            exc = _new_exc(first["type"] or "RuntimeError", first["msg"])
            exc["frames"].append(_frame(first["file"], first["line"], first["func"]))
            chain.append(exc)
            continue
        frame = RB_FRAME.match(line)
        if frame:
            if not chain:
                chain.append(_new_exc("Error", ""))
            chain[-1]["frames"].append(_frame(frame["file"], frame["line"], frame["func"]))
            continue
        rails = RB_RAILS.match(line.strip())
        if rails and not chain:
            chain.append(_new_exc(rails["type"], rails["msg"] or rails["msg2"]))
    return [chain[:1]] if chain else []


def _parse_php(lines: List[str]) -> List[List[Dict[str, Any]]]:
    chain: List[Dict[str, Any]] = []
    for line in lines:
        frame = PHP_FRAME.match(line)
        if frame and chain:
            call = (frame["call"] or "").split("(", 1)[0] or frame["special"]
            file = frame["file"] or (frame["special"] if frame["special"] != "{main}" else None)
            chain[-1]["frames"].append(_frame(file, frame["line"], call))
            continue
        if line.strip().startswith("thrown in"):
            continue
        m = PHP_EXC.match(line.strip())
        if m:
            body = m["body"]
            typed = re.match(r"^([A-Z][\w\\]*)(?:\(code: \d+\))?: (.*)$", body)
            etype, msg = (typed[1], typed[2]) if typed else (m["level"] or "Error", body)
            exc = _new_exc(etype, msg, "raised after the previous one (Next)" if line.strip().startswith("Next ")
                           and chain else None)
            exc["frames"].append(_frame(m["file"], m["line"] or m["line2"], "(thrown here)"))
            chain.append(exc)
    return [chain] if chain else []


PARSERS = {"python": (_parse_python, ORDER_LAST), "java": (_parse_java, ORDER_FIRST),
           "javascript": (_parse_js, ORDER_FIRST), "go": (_parse_go, ORDER_FIRST),
           "dotnet": (_parse_dotnet, ORDER_FIRST), "ruby": (_parse_ruby, ORDER_FIRST),
           "php": (_parse_php, ORDER_FIRST)}


def detect_language(lines: List[str]) -> Optional[str]:
    scores: Counter = Counter()
    for line in lines[:3000]:
        if PY_HEAD.match(line):
            scores["python"] += 3
        elif PY_FRAME.match(line):
            scores["python"] += 1
        elif (m := JAVA_FRAME.match(line)) and JAVA_LOC.match(m["loc"]):
            scores["java"] += 1
        elif V8_FRAME.match(line) and re.search(r":\d+:\d+\)?\s*\{?\s*$|\((?:native|<anonymous>)\)", line):
            scores["javascript"] += 1
        elif (m := NET_FRAME.match(line)) and (m["file"] or "()" in line or re.search(r"\(\w[\w.`\[\]<>]* \w", line)):
            scores["dotnet"] += 1
        elif GECKO_FRAME.match(line):
            scores["javascript"] += 1
        elif GO_GOROUTINE.match(line) or GO_PANIC.match(line):
            scores["go"] += 3
        elif GO_FILE.match(line):
            scores["go"] += 1
        elif RB_FIRST.match(line) or RB_FRAME.match(line):
            scores["ruby"] += 1
        elif PHP_FRAME.match(line) or re.match(r"^(?:PHP )?(?:Fatal error|Parse error)", line):
            scores["php"] += 1
        if "--->" in line or "--- End of inner exception" in line:
            scores["dotnet"] += 2
        if line.startswith("Caused by:"):
            scores["java"] += 2
    return scores.most_common(1)[0][0] if scores else None


def clean_search_query(etype: str, message: str) -> str:
    text = (message or "").splitlines()[0] if message else ""
    for pattern in QUERY_NOISE:
        text = pattern.sub(" ", text)
    text = re.sub(r"\s+", " ", text).strip(" :;,.-")
    words = text.split(" ")
    text = " ".join(words[:25])[:180].strip(" :;,.-")
    return f"{etype}: {text}" if text else etype


def _short_type(etype: str, lang: str) -> str:
    if lang in ("java", "kotlin", "scala", "dotnet"):
        return etype.rsplit(".", 1)[-1]
    if lang == "php":
        return etype.rsplit("\\", 1)[-1]
    return etype[len("__main__."):] if etype.startswith("__main__.") else etype


class Stack_Trace_Parser_Tool(BaseTool):
    tool_category = "Software engineering"
    load_with_all = False

    def __init__(self) -> None:
        super().__init__(
            tool_name="Stack_Trace_Parser_Tool",
            tool_description=(
                "Parses a pasted stack trace offline (Python with chained exceptions, Java/Kotlin/Scala with 'Caused "
                "by', JavaScript from Node and browsers, Go panics, .NET with inner exceptions, Ruby, PHP) into the "
                "exception chain (type, message, frames with file, line, function and column), marks library frames, "
                "picks the most relevant frame in user code, and returns a cleaned search query. Use it before "
                "StackOverflow_Search_Tool; for whole logs use Log_Analyzer_Tool."),
            tool_version="1.0.0",
            input_types={
                "trace": "str - The stack trace or error output as pasted text.",
                "language": "str - 'auto' (default) or python, java, kotlin, scala, javascript, go, dotnet, ruby, php.",
                "max_frames": "int - Frames kept per exception (default 20, at most 60); the relevant frame is "
                              "always returned.",
            },
            output_type=("dict - {'summary', 'language', 'order', 'exceptions': [{'type', 'message', 'relation', "
                         "'frames': [{'file', 'line', 'function', 'column', 'library', 'code'}]}], 'final_exception', "
                         "'root_cause', 'relevant_frame', 'search_query', 'stackoverflow_tags', 'other_traces'}; "
                         "{'error': ...} on failure."),
            demo_commands=[
                {"command": "execution = tool.execute(trace='Traceback (most recent call last):\\n  File "
                            "\"/app/main.py\", line 6, in main\\n    return int(value)\\nValueError: invalid literal "
                            "for int() with base 10: \\'abc\\'')",
                 "description": "Parse a Python traceback."},
                {"command": "execution = tool.execute(trace=java_stack_trace, language='java', max_frames=10)",
                 "description": "Find the root cause and the first application frame of a Java trace."},
            ],
            user_metadata={
                "limitation": "Library code is recognized by paths and package names (site-packages, node_modules, "
                              "java.*, System.*, GOROOT, vendor, gems ...); a project vendored under such a path is "
                              "treated as a library. Only the first trace is detailed; others are listed briefly.",
                "best_practice": "Pass 'search_query' (and 'stackoverflow_tags') to StackOverflow_Search_Tool; read "
                                 "the code around 'relevant_frame' first.",
            },
        )

    def execute(self, trace: str = "", language: str = "auto", max_frames: Any = 20, **kwargs: Any) -> Dict[str, Any]:
        text = trace or kwargs.get("text") or kwargs.get("stack_trace") or ""
        if not isinstance(text, str):
            text = str(text)
        if not text.strip():
            return error_result("Give the stack trace to parse, e.g. trace='Traceback (most recent call last): ...'.")
        notes: List[str] = []
        if len(text) > MAX_TRACE_CHARS:
            text = text[:MAX_TRACE_CHARS]
            notes.append(f"Only the first {MAX_TRACE_CHARS:,} characters were parsed.")
        limit = _int(max_frames, 20, 2, 60)
        wanted = (language or "auto").strip().lower()
        wanted = LANG_ALIASES.get(wanted, wanted)
        jvm = wanted if wanted in ("kotlin", "scala") else None
        if jvm:
            wanted = "java"
        lines = [line[:MAX_LINE].rstrip("\r") for line in text.splitlines()]
        if wanted in ("", "auto"):
            wanted = detect_language(lines) or ""
        elif wanted not in PARSERS:
            return error_result(f"Unknown language '{language}'. Use auto, python, java, kotlin, scala, javascript, "
                                "go, dotnet, ruby or php.")
        chains = PARSERS[wanted][0](lines) if wanted else []
        if not chains or not chains[0]:
            return self._no_frames(lines, notes)
        chain = chains[0]
        order = PARSERS[wanted][1]
        lang = wanted
        if lang == "java":
            exts = Counter(f.get("file", "").rsplit(".", 1)[-1] for e in chain for f in e["frames"]
                           if not f["library"])
            lang = jvm or {"kt": "kotlin", "scala": "scala"}.get(exts.most_common(1)[0][0] if exts else "", "java")
        if lang == "javascript" and any(f.get("file", "").startswith(("node:", "/", "file://")) or
                                        re.match(r"^[A-Za-z]:\\", f.get("file", ""))
                                        for e in chain for f in e["frames"]):
            tag_lang = "node"
        else:
            tag_lang = lang
        final, root = (chain[-1], chain[0]) if order == ORDER_LAST else (chain[0], chain[-1])
        if lang in ("php", "go"):
            final, root = chain[-1], chain[0]
        if lang == "python":
            final = [e for e in chain if e.get("relation") != "sub-exception of the group"][-1]
        relevant = self._relevant(chain, root, order)
        short = _short_type(root["type"], lang)
        query = clean_search_query(short, root["message"])
        haystack = "\n".join(f"{f.get('file', '')} {f.get('function', '')}" for e in chain for f in e["frames"])
        frameworks = [tag for tag, pattern in FRAMEWORKS if re.search(pattern, haystack, re.M)]
        result: Dict[str, Any] = {"language": lang, "order": order, "exceptions": []}
        for exc in chain:
            item = {k: v for k, v in exc.items() if k != "frames" and v not in ("", None)}
            item["message"] = clip(exc["message"], 600)
            item["frame_count"] = len(exc["frames"])
            item["frames"] = exc["frames"]
            result["exceptions"].append(item)
        result["final_exception"] = {"type": final["type"], "message": clip(final["message"], 300)}
        if root is not final:
            result["root_cause"] = {"type": root["type"], "message": clip(root["message"], 300)}
        if relevant:
            result["relevant_frame"] = relevant
        result["search_query"] = query
        if final is not root:
            alt = clean_search_query(_short_type(final["type"], lang), final["message"])
            if alt != query:
                result["search_query_final"] = alt
        result["stackoverflow_tags"] = ",".join([LANG_TAGS.get(tag_lang, lang)] + frameworks[:1])
        if frameworks:
            result["frameworks"] = frameworks
        if len(chains) > 1:
            result["other_traces"] = [{"type": c[-1 if order == ORDER_LAST else 0]["type"],
                                       "message": clip(c[-1 if order == ORDER_LAST else 0]["message"], 120)}
                                      for c in chains[1:6]]
        summary = f"{lang} {final['type']}"
        if final["message"]:
            summary += ": " + final["message"].splitlines()[0]
        if relevant:
            summary += f" — look at {relevant.get('file', '?')}:{relevant.get('line', '?')}"
            summary += f" in {relevant['function']}" if relevant.get("function") else ""
        if root is not final:
            summary += f" (root cause: {root['type']})"
        summary += f"; {len(chain)} exception(s) in the chain."
        result = {"summary": clip(summary, 400), **result}
        if notes:
            result["notes"] = notes
        return self._fit(result, limit, order)

    @staticmethod
    def _relevant(chain: List[Dict[str, Any]], root: Dict[str, Any], order: str) -> Optional[Dict[str, Any]]:
        position = {id(e): i for i, e in enumerate(chain)}
        ordered = [root] + [e for e in reversed(chain) if e is not root]
        for exc in ordered:
            frames = exc["frames"][::-1] if order == ORDER_LAST else exc["frames"]
            for frame in frames:
                if not frame["library"] and frame.get("file"):
                    return {**frame, "exception": position[id(exc)], "reason": "innermost frame in user code"}
        frames = root["frames"][::-1] if order == ORDER_LAST else root["frames"]
        if frames:
            return {**frames[0], "exception": position[id(root)],
                    "reason": "all frames look like library code; this is where the error was raised"}
        return None

    @staticmethod
    def _fit(result: Dict[str, Any], limit: int, order: str) -> Dict[str, Any]:
        def trim(frames: List[Dict[str, Any]], keep: int) -> List[Dict[str, Any]]:
            if len(frames) <= keep:
                return frames
            head = keep // 3 if order == ORDER_LAST else keep - keep // 3
            return frames[:head] + [{"omitted": len(frames) - keep}] + frames[len(frames) - (keep - head):]

        originals = [exc["frames"] for exc in result["exceptions"]]
        for keep in (limit, 10, 6, 3):
            for exc, frames in zip(result["exceptions"], originals, strict=True):
                exc["frames"] = trim(frames, keep)
            if len(json.dumps(result, default=str)) <= 8000:
                return result
            for exc in result["exceptions"]:
                for frame in exc["frames"]:
                    frame.pop("code", None)
            if len(json.dumps(result, default=str)) <= 8000:
                return result
        result["exceptions"] = result["exceptions"][:4]
        return result

    @staticmethod
    def _no_frames(lines: List[str], notes: List[str]) -> Dict[str, Any]:
        for line in lines:
            m = re.match(r"^\s*(?:Uncaught\s+|Caused by:\s*|Exception in thread \"[^\"]*\"\s+)?([A-Za-z_][\w.$\\:]*"
                         r"(?:Error|Exception|Exit|Interrupt|Warning|Fault))\b:?\s*(.*)$", line)
            if m:
                etype, message = m[1], m[2]
                return {"summary": f"{etype}: {clip(message, 200)} (no stack frames recognized)",
                        "language": "unknown", "exceptions": [{"type": etype, "message": clip(message, 600),
                                                               "frames": []}],
                        "final_exception": {"type": etype, "message": clip(message, 300)},
                        "search_query": clean_search_query(_short_type(etype, "java" if "." in etype else ""),
                                                           message),
                        "notes": notes + ["No stack frames were recognized; only the error line was parsed. "
                                          "Paste the whole trace for frames."]}
        return error_result("No stack trace or error line was recognized. Paste the full trace, e.g. from "
                            "'Traceback (most recent call last):' or 'Exception in thread ...' to the last frame.")


# =========================================================================== #
# Secret scanning
# =========================================================================== #
EXTRA_RULES: List[Tuple[str, str, re.Pattern]] = [(n, s, re.compile(p)) for n, s, p in [
    ("JSON Web Token", "medium", r"\beyJ[A-Za-z0-9_-]{10,}\.eyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}"),
    ("AWS secret access key", "critical",
     r"(?i)aws_?secret_?access_?key[\"']?\s*[:=]\s*[\"']?([A-Za-z0-9/+]{40})(?![A-Za-z0-9/+])"),
    ("Authorization header", "high",
     r"(?i)\bauthorization[\"']?\s*[:=]\s*[\"']?(?:bearer|basic|token)\s+([A-Za-z0-9._~+/=-]{16,})"),
    ("URL with credentials", "high", r"\bhttps?://[^\s:/@'\"`]+:([^\s@/'\"`]{3,})@([^\s/:'\"`]+)"),
    ("GitLab token", "critical", r"\bglpat-[A-Za-z0-9_-]{20,}\b"),
    ("Azure storage account key", "critical", r"(?i)AccountKey=([A-Za-z0-9+/=]{80,})"),
]]
RULES = SECRET_RULES + EXTRA_RULES
URL_RULES = ("Database URL with a password", "URL with credentials")
GROUP_RULES = URL_RULES + ("AWS secret access key", "Authorization header", "Azure storage account key")
ASSIGN = re.compile(r"(?i)^\s*(?:export\s+)?([\w.-]*(?:password|passwd|pwd|secret|token|api[_-]?key|access[_-]?key|"
                    r"private[_-]?key|client[_-]?secret|auth)[\w.-]*)\s*[=:]\s*[\"']?([^\"'\s#]{6,})[\"']?\s*(?:#.*)?$")
ASSIGN_SKIP_KEY = re.compile(r"(?i)(?:_|-|\.)(?:name|file|path|url|arn|id|length|ttl|expiry|expires|timeout|header|"
                             r"type|algorithm|field|prefix|enabled|required|min|max)$")
TOKEN = re.compile(r"(?<![A-Za-z0-9+/=_\-])([A-Za-z0-9+/_\-]{20,}={0,2})(?![A-Za-z0-9+/=_\-])")
HINT = re.compile(r"(?i)pass(?:word|wd)?|pwd|secret|api[_-]?key|token|private[_-]?key|auth|credential|bearer|"
                  r"access[_-]?key|signing|\bkey\b")
HASH_CONTEXT = re.compile(r"(?i)sha\d*|md5|hash|checksum|digest|integrity|commit|etag|revision|nonce")
SEVERITY_ORDER = ("critical", "high", "medium", "low")
REVOKE = {
    "GitHub token": "Revoke it at github.com/settings/tokens (or the app's settings) and check the audit log.",
    "OpenAI API key": "Revoke it at platform.openai.com/api-keys and create a new key.",
    "Anthropic API key": "Revoke it in the Anthropic Console (API keys) and create a new key.",
    "AWS access key ID": "Deactivate and delete the access key in IAM, create a new one, and review CloudTrail.",
    "AWS secret access key": "Deactivate and delete the access key in IAM, create a new one, and review CloudTrail.",
    "Google API key": "Regenerate or delete the key in Google Cloud Console > Credentials and add API restrictions.",
    "Stripe live key": "Roll the key in the Stripe Dashboard (Developers > API keys).",
    "Private key": "Generate a new key pair, replace the public key wherever it is trusted, and revoke the old one.",
    "Database URL with a password": "Change the database user's password and restrict network access to the DB.",
    "Slack webhook URL": "Regenerate the webhook URL in the Slack app settings.",
    "npm token": "Revoke it with 'npm token revoke' or at npmjs.com > Access Tokens.",
    "PyPI token": "Remove the token at pypi.org/manage/account/token and create a scoped one.",
}


def shannon_entropy(text: str) -> float:
    counts = Counter(text)
    return -sum(c / len(text) * math.log2(c / len(text)) for c in counts.values()) if text else 0.0


def entropy_threshold(token: str, is_hex: bool, context: bool) -> float:
    """Bits per character needed to call ``token`` random: 3.0 for hex, up to 4.5 for base64 (lower for short
    tokens, whose entropy is bounded by log2(length), and a little lower next to a word like 'token')."""
    if is_hex:
        return 3.0
    return min(4.5, (0.85 if context else 0.92) * math.log2(len(token)))


def _entropy_hit(token: str, line: str, start: int) -> Optional[Tuple[float, bool]]:
    if len(token) > 256 or PLACEHOLDER.search(token) or re.match(r"(?i)sha\d+-", token):
        return None
    if "base64," in line[max(0, start - 8):start]:
        return None
    if token.count("/") >= 2 and sum(bool(re.fullmatch(r"[A-Za-z]{3,}", s)) for s in token.split("/")) >= 2:
        return None  # a path
    context = bool(HINT.search(line[:start]))
    is_hex = bool(re.fullmatch(r"[0-9a-fA-F]+", token))
    if is_hex:
        if not (re.search(r"\d", token) and re.search(r"[a-fA-F]", token)):
            return None
        if not context and (len(token) < 32 or len(token) == 40 or HASH_CONTEXT.search(line)):
            return None
    elif not (re.search(r"\d", token) and re.search(r"[a-z]", token) and re.search(r"[A-Z]", token)):
        return None
    value = shannon_entropy(token)
    return (value, context) if value >= entropy_threshold(token, is_hex, context) else None


def _masked_url(match: re.Match) -> str:
    whole, password = match.group(0), match.group(1)
    return whole.replace(":" + password + "@", ":" + mask(password) + "@")


class Secret_Scanner_Tool(BaseTool):
    tool_category = "Security"
    load_with_all = False

    def __init__(self) -> None:
        super().__init__(
            tool_name="Secret_Scanner_Tool",
            tool_description=(
                "Scans pasted text, code, logs or config (.env, YAML, JSON) for leaked secrets offline: API keys and "
                "tokens (GitHub, OpenAI, Anthropic, AWS, Google, Stripe, Slack, npm, PyPI, ...), private keys, "
                "passwords in URLs and assignments, JWTs and high-entropy strings. Reports line, rule, severity, a "
                "masked value (never the full secret) and how to remediate. To audit a whole GitHub repository use "
                "GitHub_Tool (mode='audit') instead."),
            tool_version="1.0.0",
            input_types={
                "text": "str - The text, code or configuration to scan (at most 1 MB is read).",
                "filename": "str - Optional file name, e.g. '.env' or 'tests/fixtures.py'; test and example files "
                            "get lower severities.",
                "entropy": "bool - Also report high-entropy strings without a known format (default True).",
                "max_findings": "int - Most findings to return (default 30, at most 100).",
            },
            output_type=("dict - {'summary', 'counts': {severity: n}, 'findings': [{'line', 'rule', 'severity', "
                         "'masked', 'length', 'context' (the line with secrets masked), 'remediation', "
                         "'also_on_lines', 'likely_placeholder', 'entropy'}], 'remediation': [general steps], "
                         "'see_also', 'notes'}; {'error': ...} on failure."),
            demo_commands=[
                {"command": "execution = tool.execute(text='aws_access_key_id = AKIAIOSFODNN7EXAMPLE\\n"
                            "DB_URL=postgres://app:Xk9pQ2mLw7@db.internal.example.org/app')",
                 "description": "Scan a config snippet."},
                {"command": "execution = tool.execute(text=env_file_text, filename='.env', entropy=False)",
                 "description": "Scan a .env file with the known-format and assignment rules only."},
            ],
            user_metadata={
                "limitation": "Pattern and entropy checks miss secrets in unusual formats and can flag random-looking "
                              "ids or hashes; values that look like placeholders are downgraded or skipped. It cannot "
                              "tell whether a key is still valid.",
                "best_practice": "Treat every real finding as compromised: revoke or rotate it first, then remove it "
                                 "from the code and the git history. Use GitHub_Tool (mode='audit') for whole "
                                 "repositories.",
            },
        )

    def execute(self, text: str = "", filename: str = "", entropy: Any = True, max_findings: Any = 30,
                **kwargs: Any) -> Dict[str, Any]:
        text = text or kwargs.get("code") or kwargs.get("content") or ""
        if not isinstance(text, str):
            text = str(text)
        if not text.strip():
            return error_result("Give the text, code or config to scan, e.g. text='API_KEY=...'.")
        notes: List[str] = []
        if len(text) > MAX_SCAN_CHARS:
            text = text[:MAX_SCAN_CHARS]
            notes.append(f"Only the first {MAX_SCAN_CHARS:,} characters were scanned.")
        use_entropy = _bool(entropy, True)
        limit = _int(max_findings, 30, 1, 100)
        filename = (filename or "").strip()
        downgrade = bool(filename and (is_test(filename) or DOCS_RE.search(filename)))
        if downgrade:
            notes.append("The file is a test or example file: findings are reported as 'low' (likely fixtures).")
        if filename and ENV_FILE.search(filename) and not ENV_TEMPLATE.search(filename):
            notes.append("This is a .env file: keep it out of version control (.gitignore) and commit a .env.example "
                         "with placeholders instead.")
        findings: List[Dict[str, Any]] = []
        seen: Dict[str, Dict[str, Any]] = {}
        dropped = 0
        lines = text.splitlines()
        in_block = False
        for number, line in enumerate(lines, 1):
            if in_block:
                if "-----END" in line:
                    in_block = False
                continue
            if re.search(r"-----BEGIN [A-Z ]+-----", line) and "-----END" not in line:
                in_block = True
            hits = self._scan_line(line, use_entropy)
            for hit in hits[:5]:
                hit["line"] = number
                if downgrade:
                    hit["severity"] = "low"
                if hit["value"] in seen:
                    first = seen[hit["value"]]
                    first.setdefault("also_on_lines", [])
                    if len(first["also_on_lines"]) < 10:
                        first["also_on_lines"].append(number)
                    continue
                seen[hit["value"]] = hit
                findings.append(hit)
        if '"private_key"' in text and '"client_email"' in text and '"service_account"' in text:
            notes.append("This looks like a Google service-account JSON key: disable and delete the key in Google "
                         "Cloud Console > IAM > Service accounts.")
        findings.sort(key=lambda f: (SEVERITY_ORDER.index(f["severity"]), f["line"]))
        counts = Counter(f["severity"] for f in findings)  # all findings, also those cut below
        if len(findings) > limit:
            dropped = len(findings) - limit
            findings = findings[:limit]
        out_findings = []
        for f in findings:
            f.pop("value")
            out_findings.append(f)
        result: Dict[str, Any] = {
            "summary": (f"{sum(counts.values())} possible secret(s): "
                        + ", ".join(f"{counts[s]} {s}" for s in SEVERITY_ORDER if counts[s])
                        + (f"; the first {len(findings)} are listed." if dropped else ".")
                        if findings else "No secrets found."),
            "lines_scanned": len(lines),
            "counts": {s: counts[s] for s in SEVERITY_ORDER if counts[s]},
            "findings": out_findings,
        }
        if dropped:
            result["more_findings_not_shown"] = dropped
        if findings:
            result["remediation"] = [
                "Revoke or rotate each real secret first: assume anything that was pasted, committed or logged is "
                "compromised.",
                "Remove it from the code and from the git history (git filter-repo or BFG, then force-push); deleting "
                "the line is not enough.",
                "Load secrets from environment variables or a secret manager (GitHub Actions secrets, AWS Secrets "
                "Manager, Vault, ...); keep .env files in .gitignore.",
                "Add a pre-commit secret scanner (gitleaks, detect-secrets) and enable GitHub secret scanning with "
                "push protection.",
            ]
        if use_entropy:
            result["entropy_thresholds"] = {"base64": "≥ min(4.5, 0.92·log2(length)) bits/char (0.85 next to a "
                                                      "secret-like word), mixed case and a digit",
                                            "hex": "≥ 3.0 bits/char; ≥ 32 chars unless next to a secret-like word",
                                            "min_length": 20}
        result["see_also"] = "GitHub_Tool (mode='audit') scans a whole GitHub repository for secrets and other flaws."
        if notes:
            result["notes"] = notes
        return result

    @staticmethod
    def _scan_line(line: str, use_entropy: bool) -> List[Dict[str, Any]]:
        hits: List[Dict[str, Any]] = []
        spans: List[Tuple[int, int]] = []
        to_mask: List[Tuple[int, int]] = []

        def overlaps(start: int, end: int) -> bool:
            return any(start < e and s < end for s, e in spans)

        def add(rule: str, severity: str, value: str, masked: str, start: int, end: int, **extra: Any) -> None:
            spans.append((start, end))
            hit = {"line": 0, "rule": rule, "severity": severity, "masked": masked, "length": len(value),
                   "value": value, **extra}
            hit["remediation"] = REVOKE.get(rule, "If it is real, revoke or rotate it with its provider, then move it "
                                                  "to an environment variable or secret manager.")
            hits.append(hit)

        for name, severity, pattern in RULES:
            for match in pattern.finditer(line):
                group = 1 if name in GROUP_RULES else 0
                value, start, end = match.group(group), match.start(group), match.end(group)
                if name != "Private key":
                    to_mask.append((start, end))
                if overlaps(start, end):
                    continue
                extra: Dict[str, Any] = {}
                if name in URL_RULES:
                    if PLACEHOLDER.search(value):
                        continue
                    masked = _masked_url(match)
                    if LOCAL_HOSTS.match(match.group(2)):
                        severity, extra = "low", {"note": "local host: likely development credentials"}
                elif name == "Private key":
                    masked = match.group(0) + " (key body hidden)"
                else:
                    masked = mask(value)
                    if PLACEHOLDER.search(value[4:]):
                        if len(set(value)) < 8:
                            continue
                        severity, extra = "low", {"likely_placeholder": True}
                add(name, severity, value, masked, start, end, **extra)
        for match in GENERIC_SECRET.finditer(line):
            value, start, end = match.group(2), match.start(2), match.end(2)
            to_mask.append((start, end))
            if overlaps(start, end) or PLACEHOLDER.search(value) or len(set(value)) < 6:
                continue
            add(f"Possible hard-coded {match.group(1).lower()}", "medium", value, mask(value), start, end,
                needs_review=True)
        assign = ASSIGN.match(line)
        if assign:
            value, start, end = assign.group(2), assign.start(2), assign.end(2)
            to_mask.append((start, end))
            if not (overlaps(start, end) or PLACEHOLDER.search(value) or len(set(value)) < 5 or value.isdigit()
                    or ASSIGN_SKIP_KEY.search(assign.group(1)) or value.lower() in ("true", "false")
                    or "(" in value or value.startswith("$")):
                add(f"Possible hard-coded {assign.group(1)}", "medium", value, mask(value), start, end,
                    needs_review=True)
        if not re.search(r"\bssh-(?:rsa|ed25519|dss)\b|ecdsa-sha2-", line) and \
                not any(h["rule"] == "Private key" for h in hits):
            for count, match in enumerate(TOKEN.finditer(line)):
                if count >= 50:
                    break
                token, start, end = match.group(1), match.start(1), match.end(1)
                if len(set(token)) >= 8:
                    to_mask.append((start, end))
                if not use_entropy or overlaps(start, end):
                    continue
                found = _entropy_hit(token, line, start)
                if found:
                    add("High-entropy string", "medium" if found[1] else "low", token, mask(token), start, end,
                        entropy=round(found[0], 2), needs_review=True)
        if hits:
            merged: List[List[int]] = []
            for start, end in sorted(to_mask):
                if merged and start < merged[-1][1]:
                    merged[-1][1] = max(merged[-1][1], end)
                else:
                    merged.append([start, end])
            context = line
            for start, end in reversed(merged):
                context = context[:start] + mask(line[start:end]) + context[end:]
            context = context.strip()
            context = context if len(context) <= 160 else context[:160] + "…"
            for hit in hits:
                hit["context"] = context
        return hits
