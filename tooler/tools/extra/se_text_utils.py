"""Offline text utilities for engineers: test a Python regex, diff two texts, hash or encode a string.

Everything runs locally with the standard library; no service or key is used.

Regex matching runs in a forked child process that is killed after ``MATCH_TIMEOUT`` seconds per test string: CPython's
``re`` engine holds the GIL while it backtracks, so a thread cannot time it out (the whole server would stall). Where
``os.fork`` is unavailable the matching runs in a thread, and patterns that look prone to catastrophic backtracking
are not run there.
"""

from __future__ import annotations

import base64
import binascii
import codecs
import difflib
import hashlib
import hmac
import html
import json
import os
import re
import select
import signal
import threading
import time
import urllib.parse
import warnings
import zlib
from typing import Any, Callable, Dict, List, Optional, Tuple

from ..base import BaseTool, time_left
from ._common import clip, error_result

try:  # the parse tree is used only for backtracking warnings
    from re import _parser as _sre_parse  # Python 3.11+
except ImportError:  # pragma: no cover
    import sre_parse as _sre_parse  # type: ignore[no-redef]

MATCH_TIMEOUT = 2.0        # seconds one test string may take
TOTAL_BUDGET = 12.0        # seconds for all test strings of one call
MAX_TIMEOUTS = 3
MAX_PATTERN = 2000
MAX_STRINGS = 50
MAX_STRING = 10_000
MAX_OUTPUT = 7500


def _flag(value: Any) -> bool:
    if isinstance(value, str):
        return value.strip().lower() in ("1", "true", "yes", "y", "on")
    return bool(value)


def _int(value: Any, default: int, low: int, high: int) -> int:
    try:
        number = int(float(value))
    except (TypeError, ValueError):
        number = default
    return max(low, min(number, high))


def _text(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, (list, tuple)):
        return "\n".join("" if v is None else str(v) for v in value)
    return value if isinstance(value, str) else str(value)


# =========================================================================== #
# Regex_Tester_Tool
# =========================================================================== #
_FLAG_NAMES = {"I": re.I, "IGNORECASE": re.I, "IGNORE_CASE": re.I, "M": re.M, "MULTILINE": re.M, "S": re.S,
               "DOTALL": re.S, "X": re.X, "VERBOSE": re.X, "A": re.A, "ASCII": re.A, "U": re.U, "UNICODE": re.U}
_JS_LETTERS = {"i": re.I, "m": re.M, "s": re.S, "x": re.X, "a": re.A, "u": 0, "g": 0, "y": 0, "d": 0}
_MODES = ("search", "match", "fullmatch", "findall", "finditer")
_HINTS = [  # (substring of re.error message, hint)
    ("unknown extension ?<", "Python writes named groups as (?P<name>...); (?<name>...) is JavaScript/.NET syntax."),
    ("unknown extension ?'", "(?'name'...) is PCRE/.NET syntax; Python uses (?P<name>...)."),
    ("unknown extension ?R", "Recursion ((?R), (?1), (?&name)) is PCRE-only; Python's re does not support it."),
    ("unknown extension ?&", "Recursion ((?R), (?1), (?&name)) is PCRE-only; Python's re does not support it."),
    ("bad escape \\p", "Python's re has no Unicode property classes (\\p{L}); use [^\\W\\d_] for letters or the "
                       "third-party 'regex' module."),
    ("bad escape \\P", "Python's re has no Unicode property classes (\\P{...}); use the third-party 'regex' module."),
    ("bad escape \\k", "Named backreferences are written (?P=name) in Python, not \\k<name>."),
    ("bad escape \\z", "Python spells the absolute end of the string \\Z (\\z is accepted only from Python 3.14)."),
    ("bad escape \\h", "\\h is PCRE-only; use [ \\t]."),
    ("bad escape \\R", "\\R is PCRE-only; use (?:\\r\\n|\\n|\\r)."),
    ("bad escape \\K", "\\K (reset match start) is PCRE-only; use a look-behind (?<=...) instead."),
    ("bad escape \\G", "\\G is PCRE-only; use mode='match' or anchor the pattern."),
    ("incomplete escape \\x", "Python writes \\x41, \\u00e9 or \\U0001F600, not \\x{...}."),
    ("bad escape (end of pattern)", "The pattern ends with a lone backslash; write \\\\ for a literal backslash."),
    ("nothing to repeat", "A quantifier (*, +, ?, {n}) has nothing before it; escape it (\\*, \\+, \\?) to match it "
                          "literally."),
    ("multiple repeat", "Two quantifiers follow each other; escape the second one to match it literally."),
    ("look-behind requires fixed-width", "Python look-behinds must have a fixed width: no *, + or alternatives of "
                                         "different lengths. Split them: (?:(?<=a)|(?<=bc))."),
    ("global flags not at the start", "Inline flags like (?i) must be at the very start in Python 3.11+; use a scoped "
                                      "group (?i:...) elsewhere."),
    ("missing ), unterminated subpattern", "A '(' is never closed; escape it as \\( to match it literally."),
    ("unbalanced parenthesis", "There is a ')' without '('; escape it as \\) to match it literally."),
    ("unterminated character set", "A '[' is never closed; escape it as \\[ to match it literally."),
    ("bad character range", "A range in [...] is reversed or uses a class (like [\\w-.]); put '-' first or last, or "
                            "escape it."),
    ("redefinition of group name", "Each group name may be used only once."),
    ("unknown group name", "The pattern or replacement refers to a group name that does not exist."),
    ("invalid group reference", "The pattern or replacement refers to a group number that does not exist."),
]


def _parse_flags(flags: Any) -> Tuple[int, List[str], List[str]]:
    """(flag bits, flag names, notes); raises ValueError with a readable message."""
    if isinstance(flags, int) and not isinstance(flags, bool):
        bits = flags & (re.I | re.M | re.S | re.X | re.A | re.U)
        return bits, [n for n in ("IGNORECASE", "MULTILINE", "DOTALL", "VERBOSE", "ASCII") if bits & _FLAG_NAMES[n]], []
    tokens = flags if isinstance(flags, (list, tuple)) else re.split(r"[\s,|+]+", str(flags or ""))
    bits, notes = 0, []
    for raw in tokens:
        token = re.sub(r"^re\.", "", str(raw).strip(), flags=re.I)
        if not token:
            continue
        if token.upper() in ("L", "LOCALE"):
            raise ValueError("LOCALE works only with bytes patterns; it cannot be used here.")
        if token.upper() in _FLAG_NAMES:
            bits |= _FLAG_NAMES[token.upper()]
        elif len(token) <= 6 and all(c in _JS_LETTERS for c in token.lower()):
            for letter in token.lower():
                bits |= _JS_LETTERS[letter]
                if letter == "g":
                    notes.append("Python has no 'g' flag: findall/finditer already return every match.")
                elif letter == "y":
                    notes.append("Python has no sticky 'y' flag: use mode='match' to anchor at the start.")
        else:
            raise ValueError(f"Unknown flag {token!r}. Use IGNORECASE, MULTILINE, DOTALL, VERBOSE, ASCII "
                             "(or I, M, S, X, A).")
    names = [n for n in ("IGNORECASE", "MULTILINE", "DOTALL", "VERBOSE", "ASCII") if bits & _FLAG_NAMES[n]]
    return bits, names, notes


def _dialect_notes(pattern: str, bits: int) -> List[str]:
    """Differences from JavaScript/PCRE for features the pattern uses (a linear scan that skips escapes)."""
    seen: List[str] = []
    i, n, in_class = 0, len(pattern), False
    while i < n:
        c = pattern[i]
        if c == "\\" and i + 1 < n:
            seen.append("\\" + pattern[i + 1])
            i += 2
            continue
        if in_class:
            if c == "]":
                in_class = False
            i += 1
            continue
        if c == "[":
            in_class, i = True, i + 1
            i += 1 if pattern[i:i + 1] == "^" else 0
            i += 1 if pattern[i:i + 1] == "]" else 0
            continue
        if pattern.startswith("(?", i):
            seen.append(pattern[i:i + 4])
            i += 2
            continue
        if c in "*+?}" and pattern[i + 1:i + 2] == "+":
            seen.append("possessive")
        if c == "$":
            seen.append("$")
        i += 1
    tokens = set(seen)
    notes = []
    if any(t.startswith(("(?P<", "(?P=")) for t in tokens):
        notes.append("(?P<name>...) and (?P=name) are Python syntax; JavaScript and .NET write (?<name>...) and "
                     "\\k<name> (PCRE accepts both).")
    if "possessive" in tokens or any(t.startswith("(?>") for t in tokens):
        notes.append("Possessive quantifiers (a++) and atomic groups (?>...) need Python 3.11+; JavaScript has "
                     "neither.")
    if "\\Z" in tokens:
        notes.append("Python's \\Z matches only at the very end (PCRE's \\z); PCRE's \\Z also allows a final "
                     "newline; JavaScript has no \\Z.")
    if "\\A" in tokens:
        notes.append("JavaScript has no \\A; use ^ without the m flag there.")
    if "$" in tokens and not bits & re.M:
        notes.append("Without MULTILINE, Python's $ also matches before a trailing newline ('abc\\n' matches 'abc$'), "
                     "as in PCRE; JavaScript's $ matches only at the very end. Use \\Z for the very end in Python.")
    if any(t.startswith(("(?<=", "(?<!")) for t in tokens):
        notes.append("Python look-behinds must be fixed-width; JavaScript (ES2018) allows variable width.")
    if tokens & {"\\d", "\\w", "\\b", "\\s", "\\D", "\\W", "\\S"} and not bits & re.A:
        notes.append("\\d, \\w and \\b are Unicode-aware for str patterns in Python (\\d matches '٣'); JavaScript "
                     "and PCRE default to ASCII. Add the ASCII flag for ASCII-only.")
    if any(t.startswith("(?(") for t in tokens):
        notes.append("Conditionals (?(1)yes|no) work in Python and PCRE, not in JavaScript.")
    if any(re.match(r"\(\?[aiLmsux]+[):]", t) for t in tokens):
        notes.append("Inline flags such as (?i) are not supported by most JavaScript engines; use the flags there.")
    if re.search(r"(?<!\\)\{,\d", pattern):
        notes.append("Python reads {,n} as {0,n}; JavaScript treats it as literal text.")
    if "[:" in pattern and ":]" in pattern:
        notes.append("Python's re has no POSIX classes like [[:alpha:]]; use [^\\W\\d_] or [a-zA-Z].")
    return notes


# --- backtracking heuristics on the parse tree ------------------------------ #
_ANY = "ANY"
_MAXREPEAT = getattr(_sre_parse, "MAXREPEAT", 2 ** 32 - 1)


def _name(op: Any) -> str:
    return str(op)


def _large(hi: int) -> bool:
    return hi == _MAXREPEAT or hi >= 32


def _union(a: Any, b: Any) -> Any:
    return _ANY if _ANY in (a, b) else a | b


def _overlap(a: Any, b: Any) -> bool:
    if a == _ANY:
        return bool(b)
    if b == _ANY:
        return bool(a)
    return bool(a & b)


def _charset(op: Any, av: Any, fold: bool) -> Any:
    name = _name(op)
    if name == "LITERAL":
        return {chr(av).lower()} if fold else {chr(av)}
    if name == "IN":
        chars: set = set()
        for sub_op, sub_av in av:
            sub = _name(sub_op)
            if sub == "LITERAL":
                chars.add(chr(sub_av).lower() if fold else chr(sub_av))
            elif sub == "RANGE" and sub_av[1] - sub_av[0] <= 512:
                chars |= {chr(c).lower() if fold else chr(c) for c in range(sub_av[0], sub_av[1] + 1)}
            else:
                return _ANY
        return chars
    return _ANY


def _nullable(items: Any) -> bool:
    for op, av in items:
        name = _name(op)
        if name in ("MAX_REPEAT", "MIN_REPEAT", "POSSESSIVE_REPEAT"):
            if av[0] > 0 and not _nullable(av[2]):
                return False
        elif name == "SUBPATTERN":
            if not _nullable(av[-1]):
                return False
        elif name == "ATOMIC_GROUP":
            if not _nullable(av):
                return False
        elif name == "BRANCH":
            if not any(_nullable(alt) for alt in av[1]):
                return False
        elif name not in ("AT", "ASSERT", "ASSERT_NOT", "GROUPREF", "GROUPREF_EXISTS"):
            return False
    return True


def _first(items: Any, fold: bool) -> Any:
    """Characters the sequence can start with (or _ANY)."""
    result: Any = set()
    for op, av in items:
        name = _name(op)
        if name in ("MAX_REPEAT", "MIN_REPEAT", "POSSESSIVE_REPEAT"):
            result = _union(result, _first(av[2], fold))
        elif name == "SUBPATTERN":
            result = _union(result, _first(av[-1], fold))
        elif name == "ATOMIC_GROUP":
            result = _union(result, _first(av, fold))
        elif name == "BRANCH":
            for alt in av[1]:
                result = _union(result, _first(alt, fold))
        elif name in ("AT", "ASSERT", "ASSERT_NOT"):
            continue
        else:
            result = _union(result, _charset(op, av, fold))
        if not _nullable([(op, av)]) or result == _ANY:
            break
    return result


def _chars(items: Any, fold: bool) -> Any:
    """Every character the sequence can consume (or _ANY)."""
    result: Any = set()
    for op, av in items:
        name = _name(op)
        if name in ("MAX_REPEAT", "MIN_REPEAT", "POSSESSIVE_REPEAT"):
            result = _union(result, _chars(av[2], fold))
        elif name == "SUBPATTERN":
            result = _union(result, _chars(av[-1], fold))
        elif name == "ATOMIC_GROUP":
            result = _union(result, _chars(av, fold))
        elif name == "BRANCH":
            for alt in av[1]:
                result = _union(result, _chars(alt, fold))
        elif name not in ("AT", "ASSERT", "ASSERT_NOT"):
            result = _union(result, _charset(op, av, fold))
        if result == _ANY:
            break
    return result


def _unwrap(items: Any) -> Any:
    while len(items) == 1 and _name(items[0][0]) == "SUBPATTERN":
        items = items[0][1][-1]
    return items


def _walk_risks(items: Any, fold: bool, risks: set) -> None:
    for op, av in items:
        name = _name(op)
        if name in ("MAX_REPEAT", "MIN_REPEAT"):
            lo, hi, sub = av
            body = _unwrap(sub)
            if _large(hi):
                body_first = _first(body, fold)
                for k, (inner_op, inner_av) in enumerate(body):
                    if _name(inner_op) in ("MAX_REPEAT", "MIN_REPEAT") and _large(inner_av[1]):
                        inner = _chars(inner_av[2], fold)
                        rest = body[k + 1:]
                        clash = _overlap(inner, body_first) if _nullable(rest) else _overlap(inner, _first(rest, fold))
                        if clash:
                            risks.add("nested")
                if len(body) == 1 and _name(body[0][0]) == "BRANCH":
                    alts = body[0][1][1]
                    firsts = [_first(alt, fold) for alt in alts]
                    singles = [len(alt) == 1 and _name(alt[0][0]) in ("LITERAL", "IN", "ANY", "NOT_LITERAL")
                               for alt in alts]
                    for x in range(len(alts)):
                        for y in range(x + 1, len(alts)):
                            if (singles[x] or singles[y]) and _overlap(firsts[x], firsts[y]):
                                risks.add("alternation")
            _walk_risks(sub, fold, risks)
        elif name == "SUBPATTERN":
            _walk_risks(av[-1], fold, risks)
        elif name == "BRANCH":
            for alt in av[1]:
                _walk_risks(alt, fold, risks)
        elif name in ("ASSERT", "ASSERT_NOT"):
            _walk_risks(av[1], fold, risks)
        elif name == "GROUPREF_EXISTS":
            for alt in av[1:]:
                if alt is not None:
                    _walk_risks(alt, fold, risks)
        # ATOMIC_GROUP and POSSESSIVE_REPEAT never give characters back, so they are not walked.


def _backtracking_warnings(pattern: str, bits: int) -> List[str]:
    try:
        with warnings.catch_warnings():
            warnings.simplefilter("ignore")
            tree = _sre_parse.parse(pattern, bits)
        risks: set = set()
        _walk_risks(tree, bool(bits & re.I), risks)
    except Exception:  # private API: never let the heuristic break the tool
        return []
    out = []
    if "nested" in risks:
        out.append("Nested quantifiers (like (a+)+ or (\\w+\\s?)*): on a string that almost matches, the engine can "
                   "try exponentially many ways to split it. Make the inner part unambiguous, or use an atomic group "
                   "(?>...) or a possessive quantifier (Python 3.11+).")
    if "alternation" in risks:
        out.append("A repeated group has alternatives that can match the same text (like (a|ab)* or (\\s|.)*), which "
                   "can backtrack exponentially. Make the alternatives mutually exclusive.")
    return out


def _compile_error(exc: re.error, pattern: str, where: str = "pattern") -> Dict[str, Any]:
    msg = getattr(exc, "msg", str(exc))
    extra: Dict[str, Any] = {}
    pos = getattr(exc, "pos", None)
    if pos is not None and where == "pattern":
        start = max(0, pos - 30)
        extra["position"] = pos
        extra["pointer"] = pattern[start:pos + 30].replace("\n", " ") + "\n" + " " * (pos - start) + "^"
        if getattr(exc, "lineno", 1) and exc.lineno > 1:
            extra["line"], extra["column"] = exc.lineno, exc.colno
    hint = next((h for key, h in _HINTS if key in msg), None)
    if hint:
        extra["hint"] = hint
    at = f" at position {pos}" if pos is not None else ""
    return error_result(f"The {where} does not compile: {msg}{at}.", **extra)


def _match_record(m: re.Match) -> Dict[str, Any]:
    record: Dict[str, Any] = {"match": clip(m.group(0), 200), "span": list(m.span())}
    if m.re.groups:
        record["groups"] = [None if g is None else clip(g, 120) for g in m.groups()]
    named = m.groupdict()
    if named:
        record["named_groups"] = {k: None if v is None else clip(v, 120) for k, v in named.items()}
    return record


def _findall_value(m: re.Match) -> Any:
    groups = m.groups()
    if not groups:
        return clip(m.group(0), 120)
    if len(groups) == 1:
        return clip(groups[0] or "", 120)
    return [clip(g or "", 120) for g in groups]


def _test_string(compiled: re.Pattern, text: str, mode: str, replacement: Optional[str], cap: int) -> Dict[str, Any]:
    out: Dict[str, Any] = {}
    if mode in ("search", "match", "fullmatch"):
        m = getattr(compiled, mode)(text)
        out.update(matched=m is not None, match_count=int(m is not None), matches=[_match_record(m)] if m else [])
        if m is None and mode in ("match", "fullmatch"):
            found = compiled.match(text) if mode == "fullmatch" else None
            if found:
                out["hint"] = (f"match() succeeds on the first {found.end()} characters; fullmatch() needs the whole "
                               "string.")
            else:
                found = compiled.search(text)
                if found:
                    out["hint"] = f"No match at the start, but search() finds {clip(found.group(0), 60)!r} at " \
                                  f"{list(found.span())}."
    else:
        matches, values, count = [], [], 0
        for m in compiled.finditer(text):
            count += 1
            if len(matches) < cap:
                matches.append(_match_record(m))
                if mode == "findall":
                    values.append(_findall_value(m))
        out.update(matched=count > 0, match_count=count, matches=matches)
        if mode == "findall":
            out["findall"] = values
    if replacement is not None:
        new, count = compiled.subn(replacement, text)
        out.update(replaced=clip(new, 600), replacements=count)
    return out


def _fork_supported() -> bool:
    return hasattr(os, "fork") and os.name == "posix"


def _run_forked(job: Callable[[int], Dict[str, Any]], start: int, count: int,
                total_deadline: float) -> Tuple[Dict[int, Dict[str, Any]], Optional[int], bool]:
    """Run job(i) for i in [start, count) in a forked child. Returns (results, index stopped at, budget ran out)."""
    read_fd, write_fd = os.pipe()
    try:
        with warnings.catch_warnings():
            warnings.simplefilter("ignore", DeprecationWarning)  # "multi-threaded, use of fork()": the child only matches
            pid = os.fork()
    except OSError:
        os.close(read_fd)
        os.close(write_fd)
        raise
    if pid == 0:  # child: match, write one JSON line per string, exit without cleanup
        status = 0
        try:
            os.close(read_fd)
            for i in range(start, count):
                try:
                    record = job(i)
                except Exception as exc:  # e.g. a replacement that fails on this string
                    record = {"error": f"{type(exc).__name__}: {exc}"}
                view = memoryview((json.dumps([i, record]) + "\n").encode())
                while view:
                    view = view[os.write(write_fd, view):]
        except BaseException:
            status = 1
        finally:
            os._exit(status)
    os.close(write_fd)
    results: Dict[int, Dict[str, Any]] = {}
    buffer, next_index, stopped, budget_out = b"", start, None, False
    string_deadline = time.monotonic() + MATCH_TIMEOUT
    try:
        while True:
            wait = min(string_deadline, total_deadline) - time.monotonic()
            ready = select.select([read_fd], [], [], wait)[0] if wait > 0 else []
            if not ready:
                stopped, budget_out = next_index, total_deadline <= string_deadline
                break
            chunk = os.read(read_fd, 65536)
            if not chunk:
                break
            buffer += chunk
            while b"\n" in buffer:
                line, buffer = buffer.split(b"\n", 1)
                index, record = json.loads(line)
                results[index] = record
                next_index = index + 1
                string_deadline = time.monotonic() + MATCH_TIMEOUT
    finally:
        os.close(read_fd)
        if stopped is not None:
            try:
                os.kill(pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
        os.waitpid(pid, 0)
    return results, stopped, budget_out


def _run_threaded(job: Callable[[int], Dict[str, Any]], count: int,
                  total_deadline: float) -> Tuple[Dict[int, Dict[str, Any]], Optional[int]]:
    results: Dict[int, Dict[str, Any]] = {}
    current = [0]
    cancel = threading.Event()

    def worker() -> None:
        for i in range(count):
            if cancel.is_set():
                return
            current[0] = i
            try:
                results[i] = job(i)
            except Exception as exc:
                results[i] = {"error": f"{type(exc).__name__}: {exc}"}

    thread = threading.Thread(target=worker, daemon=True)
    thread.start()
    thread.join(max(0.1, total_deadline - time.monotonic()))
    cancel.set()
    return dict(results), (None if not thread.is_alive() else current[0])


def _fit(result: Dict[str, Any]) -> Dict[str, Any]:
    """Trim per-string match lists until the result is small enough."""
    rows = result.get("results", [])
    cap = max([len(r.get("matches", [])) for r in rows] + [0])
    while len(json.dumps(result, ensure_ascii=False)) > MAX_OUTPUT and cap > 1:
        cap //= 2
        for row in rows:
            for key in ("matches", "findall"):
                if len(row.get(key, [])) > cap:
                    row[key] = row[key][:cap]
                    row["matches_truncated"] = True
    if len(json.dumps(result, ensure_ascii=False)) > MAX_OUTPUT:
        for row in rows:
            row["string"] = clip(row.get("string", ""), 40)
            if "replaced" in row:
                row["replaced"] = clip(row["replaced"], 120)
    return result


def _python_literal(pattern: str) -> str:
    if "\n" not in pattern and not pattern.endswith("\\"):
        for quote in ("'", '"'):
            if quote not in pattern:
                return f"r{quote}{pattern}{quote}"
    return repr(pattern)


class Regex_Tester_Tool(BaseTool):
    tool_category = "Software engineering"
    load_with_all = False

    def __init__(self) -> None:
        super().__init__(
            tool_name="Regex_Tester_Tool",
            tool_description="Tests a Python regular expression on sample strings locally: every match with its span, "
                             "groups and named groups, an optional re.sub preview, compile errors with the position "
                             "and a fix hint, catastrophic-backtracking warnings and timeouts, and notes where "
                             "JavaScript/PCRE behave differently. Use it to check or debug a regex; it does not write "
                             "one from a description.",
            tool_version="1.0.0",
            input_types={
                "pattern": "str - The Python regex, without slashes or quotes, e.g. '(?P<year>\\d{4})-(\\d{2})' "
                           "(at most 2,000 characters).",
                "test_strings": "list[str] | str - Strings to test (at most 50, each at most 10,000 characters). A "
                                "string is split into lines; pass a list for strings that contain newlines.",
                "flags": "str - Comma-separated flags: IGNORECASE, MULTILINE, DOTALL, VERBOSE, ASCII (or I, M, S, X, "
                         "A; JavaScript letters like 'gi' are accepted). Default none.",
                "mode": "str - search, match, fullmatch, findall or finditer (default finditer: every match).",
                "replacement": "str - Optional re.sub replacement, e.g. '\\g<year>/\\2', previewed on each string.",
            },
            output_type="dict - {'pattern', 'flags', 'mode', 'groups', 'results': [{'string', 'matched', "
                        "'match_count', 'matches': [{'match', 'span', 'groups', 'named_groups'}], 'replaced'?}], "
                        "'summary', 'warnings'?, 'dialect_notes'?, 'python'}; {'error', 'position', 'pointer', "
                        "'hint'} if the pattern does not compile.",
            demo_commands=[
                {"command": 'execution = tool.execute(pattern="(?P<year>\\\\d{4})-(?P<month>\\\\d{2})", '
                            'test_strings=["Released 2024-05-01", "no date here"])',
                 "description": "Find dates and show the named groups for each test string."},
                {"command": 'execution = tool.execute(pattern="^error:.*$", test_strings=["Error: disk full\\nok"], '
                            'flags="IGNORECASE,MULTILINE", mode="findall")',
                 "description": "Case-insensitive, line-by-line findall over a multi-line log."},
                {"command": 'execution = tool.execute(pattern="(\\\\w+)@(\\\\w+)\\\\.com", '
                            'test_strings="alice@example.com\\nbob@test.com", replacement="\\\\1 at \\\\2")',
                 "description": "Preview an re.sub replacement with backreferences."},
            ],
            user_metadata={
                "limitation": "Python's re module only (not JavaScript, PCRE or the 'regex' package); the "
                              "JavaScript/PCRE notes cover common differences, not all. Each string gets about 2 s; "
                              "a timeout means likely catastrophic backtracking, not certainly. Backtracking warnings "
                              "are heuristics. At most 50 strings; long matches are clipped.",
                "best_practice": "Include strings that should NOT match and near-misses as well as positives. Use "
                                 "fullmatch to validate whole inputs. Write backslashes once (as in a Python raw "
                                 "string). Pair with Text_Diff_Tool to compare a replacement's output.",
            },
        )

    def execute(self, pattern: str = "", test_strings: Any = None, flags: Any = "", mode: str = "finditer",
                replacement: Optional[str] = None) -> Dict[str, Any]:
        pattern = "" if pattern is None else str(pattern)
        if not pattern:
            return error_result("Give a regex in pattern, e.g. pattern='\\d+'.")
        if len(pattern) > MAX_PATTERN:
            return error_result(f"The pattern has {len(pattern):,} characters; the limit is {MAX_PATTERN:,}.")
        mode = re.sub(r"[\s_-]+", "", str(mode or "finditer").lower()).replace("re.", "")
        if mode in ("sub", "replace"):
            mode = "finditer"
        if mode not in _MODES:
            return error_result(f"Unknown mode {mode!r}; use one of {', '.join(_MODES)}.")
        try:
            bits, flag_names, notes = _parse_flags(flags)
        except ValueError as exc:
            return error_result(str(exc))
        strings = self._strings(test_strings)
        if isinstance(strings, dict):
            return strings
        if len(strings) > MAX_STRINGS:
            notes.append(f"Only the first {MAX_STRINGS} of {len(strings)} test strings were tested.")
            strings = strings[:MAX_STRINGS]
        too_long = next((i for i, s in enumerate(strings) if len(s) > MAX_STRING), None)
        if too_long is not None:
            return error_result(f"Test string {too_long} has {len(strings[too_long]):,} characters; the limit is "
                                f"{MAX_STRING:,}.")
        dialect = _dialect_notes(pattern, bits)
        if re.fullmatch(r"/.+/[dgimsuyv]*", pattern, re.S):
            notes.append("The pattern looks like a JavaScript literal /.../: Python takes the pattern without the "
                         "slashes, and flags go in 'flags'.")
        try:
            with warnings.catch_warnings(record=True) as caught:
                warnings.simplefilter("always")
                compiled = re.compile(pattern, bits)
            notes.extend(f"Python warns: {w.message}" for w in caught)
        except re.error as exc:
            failure = _compile_error(exc, pattern)
            if dialect:
                failure["dialect_notes"] = dialect[:6]
            return failure
        except (ValueError, OverflowError) as exc:
            return error_result(f"The pattern does not compile: {exc}.")
        if replacement is not None:
            replacement = str(replacement)
            if re.search(r"\$(\d|&|<\w+>|\{)", replacement):
                notes.append("Python replacements use \\1 or \\g<1> (\\g<0> for the whole match, \\g<name> for a "
                             "named group); $1 and $& are inserted literally.")
            try:
                compiled.sub(replacement, "")  # parses the template before any matching
            except re.error as exc:
                return _compile_error(exc, replacement, "replacement")
            except IndexError as exc:
                return error_result(f"The replacement does not compile: {exc}.",
                                    hint="Use a group number or name the pattern defines.")
        warns = _backtracking_warnings(pattern, bits)
        if mode == "findall" and compiled.groups:
            notes.append("With capturing groups, re.findall returns the groups, not the whole match; use (?:...) for "
                         "groups you do not want returned.")
        cap = max(3, min(20, 120 // max(1, len(strings))))
        rows = self._run(compiled, strings, mode, replacement, cap, warns)
        result: Dict[str, Any] = {
            "pattern": clip(pattern, 300), "flags": flag_names, "mode": mode, "groups": compiled.groups,
            "group_names": list(compiled.groupindex), "results": rows,
            "summary": {"strings": len(strings), "matched": sum(1 for r in rows if r.get("matched")),
                        "timed_out": sum(1 for r in rows if r.get("timed_out"))},
            "python": clip(f"re.{mode}({_python_literal(pattern)}, text"
                           + (", " + " | ".join(f"re.{n}" for n in flag_names) if flag_names else "") + ")", 400),
        }
        if not strings:
            notes.append("No test strings were given; the pattern compiles.")
        for key, value in (("warnings", warns), ("dialect_notes", dialect[:6]), ("notes", notes)):
            if value:
                result[key] = value
        return _fit(result)

    @staticmethod
    def _strings(value: Any) -> Any:
        if value is None or value == "":
            return []
        if isinstance(value, str):
            if value.lstrip().startswith("["):
                try:
                    parsed = json.loads(value)
                    if isinstance(parsed, list):
                        return ["" if v is None else str(v) for v in parsed]
                except ValueError:
                    pass
            return value.splitlines()
        if isinstance(value, (list, tuple)):
            return ["" if v is None else str(v) for v in value]
        return [str(value)]

    @staticmethod
    def _run(compiled: re.Pattern, strings: List[str], mode: str, replacement: Optional[str], cap: int,
             warns: List[str]) -> List[Dict[str, Any]]:
        count = len(strings)
        rows: List[Dict[str, Any]] = [{"index": i, "string": clip(s, 120), "length": len(s)}
                                      for i, s in enumerate(strings)]
        if not count:
            return rows

        def job(i: int) -> Dict[str, Any]:
            return _test_string(compiled, strings[i], mode, replacement, cap)

        total_deadline = time.monotonic() + max(1.0, min(TOTAL_BUDGET, time_left(30.0) - 3.0))
        results: Dict[int, Dict[str, Any]] = {}
        stopped_marks: Dict[int, str] = {}
        timeout_text = (f"Matching took longer than {MATCH_TIMEOUT:g} s and was stopped: possible catastrophic "
                        "backtracking. Look for nested or overlapping quantifiers.")
        forked = _fork_supported()
        if forked:
            start = 0
            try:
                while start < count and time.monotonic() < total_deadline:
                    got, stopped, budget_out = _run_forked(job, start, count, total_deadline)
                    results.update(got)
                    if stopped is None:
                        break
                    stopped_marks[stopped] = "Not finished: the time budget of this call ran out." if budget_out \
                        else timeout_text
                    start = stopped + 1
                    if budget_out or len(stopped_marks) >= MAX_TIMEOUTS:
                        break
            except OSError:
                forked = False
        if not forked:
            if warns:
                for row in rows:
                    row["error"] = ("Not run: this server cannot isolate regex matching, and the pattern may "
                                    "backtrack catastrophically (see warnings).")
                return rows
            got, busy = _run_threaded(job, count, total_deadline)
            results.update(got)
            if busy is not None:
                stopped_marks[busy] = timeout_text
        for i, row in enumerate(rows):
            if i in results:
                row.update(results[i])
            elif i in stopped_marks:
                row.update(error=stopped_marks[i], timed_out=True)
            else:
                row["error"] = "Not run: earlier strings used up the time budget."
        return rows


# =========================================================================== #
# Text_Diff_Tool
# =========================================================================== #
MAX_DIFF_CHARS = 200_000
MAX_DIFF_LINES = 5000
WORD_DIFF_LIMIT = 2000
TOKEN = re.compile(r"\w+|\s+|[^\w\s]")


def _range(start: int, length: int) -> str:
    beginning = start + 1
    if length == 1:
        return str(beginning)
    if not length:
        beginning -= 1
    return f"{beginning},{length}"


class Text_Diff_Tool(BaseTool):
    tool_category = "Software engineering"
    load_with_all = False

    def __init__(self) -> None:
        super().__init__(
            tool_name="Text_Diff_Tool",
            tool_description="Compares two texts or code snippets locally: a unified diff (like git diff), a "
                             "similarity ratio, counts of added, removed and changed lines, and a word-level diff for "
                             "short texts. Can ignore whitespace or case. Use it to see exactly what changed between "
                             "two versions; it does not fetch files or explain the change.",
            tool_version="1.0.0",
            input_types={
                "old": "str - The original text (at most 200,000 characters and 5,000 lines).",
                "new": "str - The changed text (same limits).",
                "context_lines": "int - Unchanged lines shown around each change (default 3, 0-20).",
                "ignore_whitespace": "bool - Ignore indentation, trailing spaces and runs of spaces/tabs inside lines "
                                     "(default false). Blank lines still count.",
                "ignore_case": "bool - Ignore letter case (default false).",
            },
            output_type="dict - {'identical', 'similarity': {'lines', 'characters'?}, 'stats': {'old_lines', "
                        "'new_lines', 'added', 'removed', 'changed', 'unchanged', 'hunks', 'insertions', "
                        "'deletions'}, 'unified_diff', 'word_diff'?, 'word_changes'?, 'notes'?}; {'error'} on bad "
                        "input.",
            demo_commands=[
                {"command": 'execution = tool.execute(old="def add(a, b):\\n    return a + b\\n", '
                            'new="def add(a, b, c=0):\\n    return a + b + c\\n")',
                 "description": "Diff two versions of a function."},
                {"command": 'execution = tool.execute(old="The quick brown fox", new="The quick red fox", '
                            'context_lines=0)',
                 "description": "Word-level diff of two sentences."},
                {"command": 'execution = tool.execute(old=config_v1, new=config_v2, ignore_whitespace=True)',
                 "description": "Compare two configs, ignoring indentation and spacing changes."},
            ],
            user_metadata={
                "limitation": "Line-based diff (difflib), so moved blocks show as a removal plus an addition. The "
                              "unified diff is clipped at about 5,000 characters; the word diff and character "
                              "similarity are only computed for short texts. Line endings (CRLF/LF) are not compared, "
                              "only noted.",
                "best_practice": "Pass the full texts, not summaries. Use ignore_whitespace for reformatted code. For "
                                 "a regex replacement's effect, run Regex_Tester_Tool with a replacement and diff the "
                                 "result.",
            },
        )

    def execute(self, old: Any = "", new: Any = "", context_lines: Any = 3, ignore_whitespace: Any = False,
                ignore_case: Any = False) -> Dict[str, Any]:
        old, new = _text(old), _text(new)
        if not old and not new:
            return error_result("Give the two texts to compare in old and new.")
        for label, value in (("old", old), ("new", new)):
            if len(value) > MAX_DIFF_CHARS:
                return error_result(f"{label} has {len(value):,} characters; the limit is {MAX_DIFF_CHARS:,}.")
        context = _int(context_lines, 3, 0, 20)
        ws, case = _flag(ignore_whitespace), _flag(ignore_case)
        a, b = old.splitlines(), new.splitlines()
        if max(len(a), len(b)) > MAX_DIFF_LINES:
            return error_result(f"The texts have {len(a):,} and {len(b):,} lines; the limit is {MAX_DIFF_LINES:,}.")

        def norm(line: str) -> str:
            if ws:
                line = " ".join(line.split())
            return line.casefold() if case else line

        na, nb = [norm(x) for x in a], [norm(x) for x in b]
        matcher = difflib.SequenceMatcher(None, na, nb, autojunk=max(len(a), len(b)) > 2000)
        stats = {"old_lines": len(a), "new_lines": len(b), "added": 0, "removed": 0, "changed": 0, "unchanged": 0}
        for tag, i1, i2, j1, j2 in matcher.get_opcodes():
            if tag == "equal":
                stats["unchanged"] += i2 - i1
            elif tag == "delete":
                stats["removed"] += i2 - i1
            elif tag == "insert":
                stats["added"] += j2 - j1
            else:
                pairs = min(i2 - i1, j2 - j1)
                stats["changed"] += pairs
                stats["removed"] += i2 - i1 - pairs
                stats["added"] += j2 - j1 - pairs
        stats["insertions"] = stats["added"] + stats["changed"]
        stats["deletions"] = stats["removed"] + stats["changed"]
        lines = ["--- old", "+++ new"]
        groups = list(matcher.get_grouped_opcodes(context))
        for group in groups:
            first, last = group[0], group[-1]
            lines.append(f"@@ -{_range(first[1], last[2] - first[1])} +{_range(first[3], last[4] - first[3])} @@")
            for tag, i1, i2, j1, j2 in group:
                if tag == "equal":
                    lines.extend(" " + x for x in a[i1:i2])
                    continue
                if tag in ("replace", "delete"):
                    lines.extend("-" + x for x in a[i1:i2])
                if tag in ("replace", "insert"):
                    lines.extend("+" + x for x in b[j1:j2])
        stats["hunks"] = len(groups)
        diff = "\n".join(lines) if groups else ""
        identical = not groups
        similarity: Dict[str, float] = {"lines": round(matcher.ratio(), 4)}
        joined_a, joined_b = "\n".join(na), "\n".join(nb)
        if len(joined_a) + len(joined_b) <= 20_000:
            similarity["characters"] = round(difflib.SequenceMatcher(None, joined_a, joined_b,
                                                                     autojunk=False).ratio(), 4)
        result: Dict[str, Any] = {"identical": identical, "similarity": similarity, "stats": stats,
                                  "unified_diff": clip(diff, 5000),
                                  "options": {"context_lines": context, "ignore_whitespace": ws, "ignore_case": case}}
        if len(diff) > 5000:
            result["diff_truncated"] = True
            result["diff_total_lines"] = len(lines)
        if not identical and len(old) <= WORD_DIFF_LIMIT and len(new) <= WORD_DIFF_LIMIT:
            result.update(self._word_diff(old, new, ws, case))
        result["notes"] = self._notes(old, new, identical, ws, case)
        if not result["notes"]:
            del result["notes"]
        return result

    @staticmethod
    def _word_diff(old: str, new: str, ws: bool, case: bool) -> Dict[str, Any]:
        ta, tb = TOKEN.findall(old), TOKEN.findall(new)

        def key(token: str) -> str:
            if ws and token.isspace():
                return " "
            return token.casefold() if case else token

        matcher = difflib.SequenceMatcher(None, [key(t) for t in ta], [key(t) for t in tb], autojunk=False)
        parts, changes = [], []
        for tag, i1, i2, j1, j2 in matcher.get_opcodes():
            before, after = "".join(ta[i1:i2]), "".join(tb[j1:j2])
            if tag == "equal":
                parts.append(before)
                continue
            if before:
                parts.append(f"[-{before}-]")
            if after:
                parts.append(f"{{+{after}+}}")
            if len(changes) < 40:
                change = {"op": tag, "old": clip(before, 200), "new": clip(after, 200)}
                changes.append({k: v for k, v in change.items() if v or k == "op"})
        return {"word_diff": clip("".join(parts), 3000), "word_changes": changes}

    @staticmethod
    def _notes(old: str, new: str, identical: bool, ws: bool, case: bool) -> List[str]:
        notes = []
        if identical and old != new:
            if ws or case:
                notes.append("The texts differ only in ignored whitespace/case or in line endings.")
            else:
                notes.append("The lines are identical; the texts differ only in line endings or a final newline.")
        elif not identical:
            if not ws and " ".join(old.split()) == " ".join(new.split()):
                notes.append("All differences are whitespace; set ignore_whitespace=true to hide them.")
            elif not case and old.casefold() == new.casefold():
                notes.append("All differences are letter case; set ignore_case=true to hide them.")
        if ("\r\n" in old) != ("\r\n" in new):
            notes.append("Line endings differ (CRLF vs LF); they are not part of the comparison.")
        if old and new and old.endswith(("\n", "\r")) != new.endswith(("\n", "\r")):
            which = "old" if old.endswith(("\n", "\r")) else "new"
            notes.append(f"Only {which} ends with a newline.")
        return notes


# =========================================================================== #
# Hash_Encode_Tool
# =========================================================================== #
HASHES = ["md5", "sha1", "sha224", "sha256", "sha384", "sha512", "sha3_256", "sha3_512", "blake2b", "blake2s",
          "crc32", "adler32"]
_HASH_KEYS = {h.replace("_", ""): h for h in HASHES}
CODECS = ("base64", "base64url", "base32", "hex", "url", "html")
MAX_HASH_INPUT = 1_000_000
MAX_CODEC_INPUT = 200_000
MAX_CODEC_OUTPUT = 6000
WEAK = ("MD5 and SHA-1 are broken (practical collisions): do not use them for security, signatures or passwords. "
        "For integrity use SHA-256 or better; for passwords use a slow salted KDF such as Argon2id or bcrypt "
        "(or hashlib.scrypt).")


def _hash_name(value: Any) -> Optional[str]:
    return _HASH_KEYS.get(re.sub(r"[\s_-]+", "", str(value or "").lower()))


def _operation(value: Any) -> Tuple[Optional[str], Optional[str]]:
    """(operation, algorithm from the operation name) after normalising aliases."""
    op = re.sub(r"[\s-]+", "_", str(value or "").strip().lower())
    if _hash_name(op):
        return "hash", _hash_name(op)
    if op in ("hash", "digest", "checksum", "hmac"):
        return ("hash" if op != "hmac" else "hmac"), None
    for alias, canonical in (("urlsafe_base64", "base64url"), ("base64_url", "base64url"), ("b64", "base64"),
                             ("b32", "base32"), ("percent", "url"), ("uri", "url")):
        op = op.replace(alias, canonical)
    if op in ("unquote", "url_unquote"):
        return "url_decode", None
    if op in ("quote", "url_quote", "urlencode", "url_escape"):
        return "url_encode", None
    found = re.fullmatch(r"(?:(encode|decode|escape|unescape)_?)?(base64url|base64|base32|hex|url|html)"
                         r"(?:_?(encode|decode|escape|unescape))?", op)
    if not found or not (found.group(1) or found.group(3)):
        return None, None
    codec, verb = found.group(2), found.group(1) or found.group(3)
    if codec == "html":
        verb = "escape" if verb in ("encode", "escape") else "unescape"
    else:
        verb = "encode" if verb in ("encode", "escape") else "decode"
    return f"{codec}_{verb}", None


class Hash_Encode_Tool(BaseTool):
    tool_category = "Software engineering"
    load_with_all = False

    def __init__(self) -> None:
        super().__init__(
            tool_name="Hash_Encode_Tool",
            tool_description="Hashes, HMACs, encodes or decodes a string locally: md5/sha1/sha2/sha3/blake2 digests "
                             "and crc32/adler32 checksums, HMAC with a key, base64/base64url/base32/hex/URL "
                             "encode and decode, and HTML escape/unescape. Use it for exact checksums, decoding a JWT "
                             "segment or a percent-encoded URL; it does not crack or reverse hashes.",
            tool_version="1.0.0",
            input_types={
                "operation": "str - hash, hmac, base64_encode, base64_decode, base64url_encode, base64url_decode, "
                             "base32_encode, base32_decode, hex_encode, hex_decode, url_encode, url_decode, "
                             "html_escape or html_unescape (an algorithm name like 'sha256' also means hash).",
                "text": "str - The input text (hash/hmac at most 1,000,000 characters; other operations 200,000).",
                "algorithm": "str - For hash/hmac: md5, sha1, sha224, sha256 (default), sha384, sha512, sha3_256, "
                             "sha3_512, blake2b, blake2s, crc32, adler32 (hash only), or 'all' for every hash.",
                "key": "str - The secret key for hmac (never echoed back).",
                "encoding": "str - Text encoding for the bytes (default utf-8).",
                "expected": "str - Optional digest (hex or base64) to compare with, e.g. a published checksum.",
            },
            output_type="dict - hash/hmac: {'algorithm', 'hex', 'base64', 'bytes', 'matches_expected'?, 'warning'?}; "
                        "codecs: {'operation', 'output', 'input_length', 'output_length', 'truncated'?, 'notes'?}; "
                        "{'error'} on bad input or undecodable data.",
            demo_commands=[
                {"command": 'execution = tool.execute(operation="hash", text="hello world", algorithm="sha256")',
                 "description": "SHA-256 of a string."},
                {"command": 'execution = tool.execute(operation="hmac", text="payload", key="webhook-secret", '
                            'algorithm="sha256")',
                 "description": "Compute an HMAC-SHA256 signature, e.g. to check a webhook."},
                {"command": 'execution = tool.execute(operation="base64url_decode", '
                            'text="eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9")',
                 "description": "Decode a JWT header."},
                {"command": 'execution = tool.execute(operation="url_encode", text="a b&c=d/é")',
                 "description": "Percent-encode a query value."},
            ],
            user_metadata={
                "limitation": "Hashes the text's bytes in the given encoding: a trailing newline or different "
                              "encoding changes the digest. Does not hash files or URLs, verify JWT signatures, or "
                              "hash passwords properly (use Argon2id/bcrypt in code). Long outputs are clipped at "
                              "6,000 characters.",
                "best_practice": "Use sha256 unless a specific algorithm is required; pass expected= to compare with "
                                 "a published checksum. Never put real production secrets in key.",
            },
        )

    def execute(self, operation: str = "hash", text: Any = "", algorithm: str = "", key: Optional[str] = None,
                encoding: str = "utf-8", expected: Optional[str] = None) -> Dict[str, Any]:
        op, implied = _operation(operation or "hash")
        if not op:
            return error_result(f"Unknown operation {operation!r}. Use hash, hmac, or <codec>_encode/_decode with "
                                "codec base64, base64url, base32, hex or url, or html_escape/html_unescape.")
        notes: List[str] = []
        if isinstance(text, (dict, list)):
            text = json.dumps(text, separators=(",", ":"), ensure_ascii=False)
            notes.append("text was not a string; its compact JSON form was used.")
        text = _text(text)
        encoding = str(encoding or "utf-8").strip()
        try:
            if not codecs.lookup(encoding)._is_text_encoding:
                raise LookupError
        except (LookupError, AttributeError):
            return error_result(f"Unknown text encoding {encoding!r}; use e.g. utf-8, latin-1, utf-16 or ascii.")
        if op in ("hash", "hmac"):
            if len(text) > MAX_HASH_INPUT:
                return error_result(f"text has {len(text):,} characters; the limit is {MAX_HASH_INPUT:,}.")
            try:
                data = text.encode(encoding)
            except UnicodeEncodeError as exc:
                return error_result(f"text cannot be encoded as {encoding} (character at position {exc.start}).")
            if text.endswith(("\n", "\r")):
                notes.append("The text ends with a newline, which is part of the hashed bytes.")
            result = self._hmac(data, algorithm, key, encoding) if op == "hmac" \
                else self._hash(data, implied or algorithm or "sha256")
            if "error" not in result and expected:
                result["matches_expected"] = self._matches(expected, result)
        else:
            if len(text) > MAX_CODEC_INPUT:
                return error_result(f"text has {len(text):,} characters; the limit is {MAX_CODEC_INPUT:,}.")
            result = self._codec(op, text, encoding)
        if notes and "error" not in result:
            result["notes"] = result.get("notes", []) + notes
        return result

    @staticmethod
    def _digest(name: str, data: bytes) -> Dict[str, Any]:
        if name in ("crc32", "adler32"):
            value = (zlib.crc32(data) if name == "crc32" else zlib.adler32(data)) & 0xFFFFFFFF
            return {"hex": f"{value:08x}", "int": value}
        digest = hashlib.new(name, data).digest()
        return {"hex": digest.hex(), "base64": base64.b64encode(digest).decode()}

    def _hash(self, data: bytes, algorithm: str) -> Dict[str, Any]:
        if str(algorithm).strip().lower() == "all":
            return {"algorithm": "all", "bytes": len(data), "hex": {h: self._digest(h, data)["hex"] for h in HASHES},
                    "warning": WEAK + " crc32/adler32 are error-detection checksums, not cryptographic hashes."}
        name = _hash_name(algorithm)
        if not name:
            return error_result(f"Unknown algorithm {algorithm!r}; use one of {', '.join(HASHES)} or 'all'.")
        result: Dict[str, Any] = {"operation": "hash", "algorithm": name, **self._digest(name, data),
                                  "bytes": len(data)}
        if name in ("md5", "sha1"):
            result["warning"] = WEAK
        elif name in ("crc32", "adler32"):
            result["warning"] = "crc32/adler32 detect accidental corruption only; they are not cryptographic."
        return result

    def _hmac(self, data: bytes, algorithm: str, key: Optional[str], encoding: str) -> Dict[str, Any]:
        if key is None or key == "":
            return error_result("hmac needs the secret in key.")
        name = _hash_name(algorithm or "sha256")
        if not name or name in ("crc32", "adler32"):
            return error_result(f"HMAC needs a cryptographic hash; use one of {', '.join(HASHES[:10])}.")
        try:
            key_bytes = str(key).encode(encoding)
        except UnicodeEncodeError:
            return error_result(f"The key cannot be encoded as {encoding}.")
        digest = hmac.new(key_bytes, data, name).digest()
        result: Dict[str, Any] = {"operation": "hmac", "algorithm": name, "hex": digest.hex(),
                                  "base64": base64.b64encode(digest).decode(), "bytes": len(data)}
        if name == "md5":
            result["warning"] = "HMAC-MD5 is deprecated; prefer HMAC-SHA256."
        elif name == "sha1":
            result["warning"] = "HMAC-SHA1 is still unbroken but legacy; prefer HMAC-SHA256 for new designs."
        return result

    @staticmethod
    def _matches(expected: str, result: Dict[str, Any]) -> bool:
        want = re.sub(r"[\s:]", "", str(expected)).lower()
        want = want[2:] if want.startswith("0x") else want
        if hmac.compare_digest(want, str(result["hex"]).lower()):
            return True
        try:
            raw = base64.b64decode(str(expected).strip() + "=" * (-len(str(expected).strip()) % 4), validate=True)
        except (binascii.Error, ValueError):
            return False
        return hmac.compare_digest(raw.hex(), str(result["hex"]).lower())

    @staticmethod
    def _codec(op: str, text: str, encoding: str) -> Dict[str, Any]:
        notes: List[str] = []
        output: Optional[str] = None
        raw: Optional[bytes] = None
        try:
            if op == "html_escape":
                output = html.escape(text, quote=True)
            elif op == "html_unescape":
                output = html.unescape(text)
            elif op == "url_encode":
                output = urllib.parse.quote(text, safe="", encoding=encoding)
                if " " in text:
                    notes.append("Form style (spaces as +): " + clip(urllib.parse.quote_plus(text, safe="",
                                                                                            encoding=encoding), 500))
            elif op == "url_decode":
                output = urllib.parse.unquote(text, encoding=encoding, errors="strict")
                if "+" in text:
                    notes.append("'+' was kept; in form data (application/x-www-form-urlencoded) it means a space: "
                                 + clip(urllib.parse.unquote_plus(text, encoding=encoding, errors="replace"), 500))
            elif op.endswith("_encode"):
                data = text.encode(encoding)
                if op == "base64_encode":
                    output = base64.b64encode(data).decode()
                elif op == "base64url_encode":
                    output = base64.urlsafe_b64encode(data).decode()
                    if output.endswith("="):
                        notes.append("Without padding (as in JWTs): " + clip(output.rstrip("="), 500))
                elif op == "base32_encode":
                    output = base64.b32encode(data).decode()
                else:
                    output = data.hex()
            else:
                raw = Hash_Encode_Tool._decode_bytes(op, text, notes)
        except UnicodeEncodeError as exc:
            return error_result(f"text cannot be encoded as {encoding} (character at position {exc.start}).")
        except UnicodeDecodeError:
            return error_result(f"The percent-encoded bytes are not valid {encoding} text.")
        except ValueError as exc:  # binascii.Error is a ValueError
            return error_result(str(exc))
        result: Dict[str, Any] = {"operation": op}
        if raw is not None:
            try:
                output = raw.decode(encoding)
            except UnicodeDecodeError as exc:
                result.update(output_hex=clip(raw.hex(), MAX_CODEC_OUTPUT), output_bytes=len(raw))
                notes.append(f"The decoded bytes are not valid {encoding} text (byte {exc.start}); shown as hex.")
        if output is not None:
            result.update(output=clip(output, MAX_CODEC_OUTPUT), output_length=len(output))
            if len(output) > MAX_CODEC_OUTPUT:
                result["truncated"] = True
        result["input_length"] = len(text)
        if notes:
            result["notes"] = notes
        return result

    @staticmethod
    def _decode_bytes(op: str, text: str, notes: List[str]) -> bytes:
        value = re.sub(r"\s+", "", text)
        if op == "hex_decode":
            value = re.sub(r"^0x|[:]", "", value, flags=re.I)
            bad = re.search(r"[^0-9a-fA-F]", value)
            if bad:
                raise ValueError(f"Not valid hex: {bad.group(0)!r} at position {bad.start()}.")
            if len(value) % 2:
                raise ValueError("Not valid hex: an odd number of digits.")
            return bytes.fromhex(value)
        alphabet = {"base64_decode": r"A-Za-z0-9+/", "base64url_decode": r"A-Za-z0-9_\-",
                    "base32_decode": r"A-Za-z2-7"}[op]
        bad = re.search(rf"[^{alphabet}=]", value)
        if bad:
            hint = ""
            if op == "base64_decode" and bad.group(0) in "-_":
                hint = " It looks like base64url; use base64url_decode."
            elif op == "base64url_decode" and bad.group(0) in "+/":
                hint = " It looks like standard base64; use base64_decode."
            raise ValueError(f"Not valid {op[:-7]}: {bad.group(0)!r} at position {bad.start()}.{hint}")
        block = 8 if op == "base32_decode" else 4
        if len(value.rstrip("=")) % block in ((1,) if block == 4 else (1, 3, 6)):
            raise ValueError(f"Not valid {op[:-7]}: the length does not fit the encoding (truncated input?).")
        if len(value) % block:
            notes.append("Missing '=' padding was added.")
            value = value.rstrip("=") + "=" * (-len(value.rstrip("=")) % block)
        try:
            if op == "base64_decode":
                return base64.b64decode(value, validate=True)
            if op == "base64url_decode":
                return base64.urlsafe_b64decode(value)
            return base64.b32decode(value, casefold=True)
        except binascii.Error as exc:
            raise ValueError(f"Not valid {op[:-7]}: {exc}.") from None
