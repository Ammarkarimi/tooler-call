"""SQL tools: run SQL in a sandboxed in-memory SQLite database, lint SQL text, and write SQL from a question.

* SQL_Runner_Tool: a fresh in-memory SQLite database per call (standard library ``sqlite3``; no files, no network).
  An authorizer refuses ATTACH/DETACH/VACUUM INTO, extension loading and PRAGMAs other than a read-mostly list; a
  progress handler stops the call after ~5 s of work; the database is capped at 64 MB and values at 5 MB.
* SQL_Query_Linter_Tool: static heuristics on SQL text or pasted application code (nothing is executed), plus a
  simple formatter. String literals and comments are masked before matching.
* SQL_Query_Writer_Tool: the solver's model writes the query; when the schema loads in SQLite it is checked there
  (EXPLAIN, then a run on the sample data), with one retry on a SQLite error.

No service or API key is used.
"""

from __future__ import annotations

import bisect
import json
import math
import re
import sqlite3
import time
from typing import Any, Dict, List, Optional, Tuple

from pydantic import BaseModel, Field

from ..base import BaseTool, time_left
from ._common import ask_llm, clip, error_result

TIME_BUDGET_S = 5.0
MAX_SETUP_BYTES = 1_000_000
MAX_QUERY_BYTES = 100_000
MAX_LINT_CHARS = 100_000
MAX_DB_PAGES = 16384  # x 4 KiB pages = 64 MiB
MAX_VALUE_BYTES = 5_000_000
CELL_CHARS = 200
OUTPUT_BUDGET = 8000
SQLITE_NOTES = ("SQLite dialect: dynamic typing (type affinity, no strict types unless STRICT tables); no '::' casts "
                "(use CAST); no ILIKE (LIKE is case-insensitive for ASCII); dates are text/numbers handled with date(), "
                "datetime(), strftime() and modifiers like date(d, '-7 days') instead of NOW()/INTERVAL/DATE_TRUNC; "
                "INTEGER PRIMARY KEY instead of SERIAL/AUTO_INCREMENT; booleans are 0/1; LIMIT/OFFSET, not TOP or "
                "FETCH FIRST; no stored procedures, DISTINCT ON or LATERAL; limited ALTER TABLE.")


def _as_int(value: Any, default: int, low: int, high: int) -> int:
    try:
        number = default if value in (None, "") else int(float(str(value).strip()))
    except (TypeError, ValueError, OverflowError):
        number = default
    return max(low, min(number, high))


def _as_bool(value: Any, default: bool = False) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return bool(value)
    text = str(value or "").strip().lower()
    if text in ("1", "true", "yes", "y", "on"):
        return True
    if text in ("0", "false", "no", "n", "off"):
        return False
    return default


# --------------------------------------------------------------------------- #
# Masking: string contents -> '_', quoted identifiers -> '_', comments -> spaces (same length, newlines kept)
# --------------------------------------------------------------------------- #
_MASK_PARTS = [
    r"--[^\n]*",
    r"/\*.*?(?:\*/|\Z)",
    r"(?<![\w$])[Ee]'[^'\\]*(?:(?:\\.|'')[^'\\]*)*(?:'|\Z)",
    r"'[^']*(?:''[^']*)*(?:'|\Z)",
    r'"[^"]*(?:""[^"]*)*(?:"|\Z)',
    r"`[^`]*(?:`|\Z)",
    r"(?<![\w$])\$((?:[A-Za-z_]\w*)?)\$.*?(?:\$\1\$|\Z)",
]
_MASK_RE = re.compile("|".join(_MASK_PARTS), re.S)
_MASK_RE_MYSQL = re.compile("|".join([r"#[^\n]*", _MASK_PARTS[0], _MASK_PARTS[1],
                                      r"'[^'\\]*(?:(?:\\.|'')[^'\\]*)*(?:'|\Z)",
                                      r'"[^"\\]*(?:(?:\\.|"")[^"\\]*)*(?:"|\Z)', _MASK_PARTS[5]]), re.S)


def mask_sql(sql: str, mysql: bool = False) -> Tuple[str, Dict[int, str]]:
    """``sql`` with literal contents and comments blanked (offsets kept), and {quote offset: string content}."""
    literals: Dict[int, str] = {}

    def repl(m: "re.Match[str]") -> str:
        text = m.group(0)
        if text.startswith(("--", "/*", "#")):
            return re.sub(r"[^\n]", " ", text)
        if text[0] == "$":
            opener = text[: text.index("$", 1) + 1]
            close = len(opener) if len(text) >= 2 * len(opener) and text.endswith(opener) else 0
        else:
            opener = text[:2] if text[0] in "Ee" else text[0]
            close = 1 if len(text) > len(opener) and text.endswith(opener[-1]) else 0
        inner = text[len(opener): len(text) - close]
        if opener[-1] in "'$":
            literals[m.start() + len(opener) - 1] = inner
        return opener + re.sub(r"[^\n]", "_", inner) + text[len(text) - close:]

    return (_MASK_RE_MYSQL if mysql else _MASK_RE).sub(repl, sql), literals


def split_statements(sql: str) -> List[str]:
    """Split a script into statements with SQLite's own completeness check (handles strings, comments, triggers)."""
    out: List[str] = []
    start = 0
    for m in re.finditer(";", sql):
        chunk = sql[start: m.end()]
        if sqlite3.complete_statement(chunk):
            if mask_sql(chunk)[0].strip(" \t\r\n;"):
                out.append(chunk.strip())
            start = m.end()
    rest = sql[start:]
    if mask_sql(rest)[0].strip():
        out.append(rest.strip())
    return out


# --------------------------------------------------------------------------- #
# The sandbox
# --------------------------------------------------------------------------- #
_PRAGMA_WITH_ARG = {"table_info", "table_xinfo", "table_list", "index_list", "index_info", "index_xinfo",
                    "foreign_key_list", "foreign_key_check", "integrity_check", "quick_check"}
_PRAGMA_READ = {"database_list", "collation_list", "function_list", "module_list", "pragma_list", "compile_options",
                "encoding", "page_size", "page_count", "freelist_count", "max_page_count", "schema_version",
                "data_version", "journal_mode", "cache_size", "auto_vacuum"}
_PRAGMA_WRITE_OK = {"foreign_keys", "recursive_triggers", "defer_foreign_keys", "case_sensitive_like",
                    "reverse_unordered_selects", "user_version", "application_id", "ignore_check_constraints"}
_BLOCKED_FUNCTIONS = {"load_extension", "readfile", "writefile", "edit", "fts3_tokenizer"}


class _Sandbox:
    """One in-memory SQLite connection with an authorizer, a time budget and size limits."""

    def __init__(self, budget_s: float = TIME_BUDGET_S) -> None:
        self.budget_s = budget_s
        self.deadline = time.monotonic() + budget_s
        self.denied = ""
        conn = sqlite3.connect(":memory:", isolation_level=None, check_same_thread=False)
        try:
            conn.enable_load_extension(False)
        except (AttributeError, sqlite3.Error):
            pass
        for name, value in (("SQLITE_DBCONFIG_DEFENSIVE", True), ("SQLITE_DBCONFIG_ENABLE_LOAD_EXTENSION", False),
                            ("SQLITE_DBCONFIG_TRUSTED_SCHEMA", False)):
            flag = getattr(sqlite3, name, None)
            if flag is not None and hasattr(conn, "setconfig"):
                try:
                    conn.setconfig(flag, value)
                except sqlite3.Error:
                    pass
        for name, value in (("SQLITE_LIMIT_ATTACHED", 0), ("SQLITE_LIMIT_LENGTH", MAX_VALUE_BYTES),
                            ("SQLITE_LIMIT_SQL_LENGTH", 4 * MAX_SETUP_BYTES + 1000)):
            flag = getattr(sqlite3, name, None)
            if flag is not None and hasattr(conn, "setlimit"):
                conn.setlimit(flag, value)
        conn.execute(f"PRAGMA max_page_count = {MAX_DB_PAGES}")
        conn.execute("PRAGMA temp_store = MEMORY")
        conn.execute(f"PRAGMA temp.max_page_count = {MAX_DB_PAGES}")
        conn.set_authorizer(self._authorize)
        conn.set_progress_handler(lambda: 1 if time.monotonic() > self.deadline else 0, 2000)
        self.conn = conn

    def _authorize(self, action: int, arg1: Optional[str], arg2: Optional[str], db: Optional[str],
                   trigger: Optional[str]) -> int:
        if action in (sqlite3.SQLITE_ATTACH, sqlite3.SQLITE_DETACH):
            self.denied = ("ATTACH, DETACH and VACUUM INTO are disabled: the sandbox is one in-memory database "
                           "without file access.")
            return sqlite3.SQLITE_DENY
        if action == sqlite3.SQLITE_PRAGMA:
            name = (arg1 or "").lower()
            if name in _PRAGMA_WITH_ARG or name in _PRAGMA_WRITE_OK or (name in _PRAGMA_READ and arg2 is None):
                return sqlite3.SQLITE_OK
            self.denied = (f"PRAGMA {name}{' = ' + arg2 if arg2 else ''} is not allowed in the sandbox (allowed: "
                           "table_info, index_list, foreign_keys, foreign_key_check, integrity_check and similar).")
            return sqlite3.SQLITE_DENY
        if action == sqlite3.SQLITE_FUNCTION and (arg2 or "").lower() in _BLOCKED_FUNCTIONS:
            self.denied = f"The function {arg2}() is disabled in the sandbox."
            return sqlite3.SQLITE_DENY
        return sqlite3.SQLITE_OK

    def describe(self, exc: BaseException) -> str:
        msg = str(exc)
        low = msg.lower()
        if "interrupted" in low:
            return (f"Stopped after {self.budget_s:.0f} s (the sandbox time limit). Add LIMIT, simplify the query, "
                    "or give recursive CTEs a stop condition.")
        if "not authorized" in low or "authorization denied" in low:
            return self.denied or "Not authorized in the sandbox."
        if "database or disk is full" in low:
            return "The database reached the sandbox cap of 64 MB; use fewer or smaller rows."
        if "too big" in low:
            return f"{msg} (strings and blobs are capped at {MAX_VALUE_BYTES // 1_000_000} MB)."
        return msg

    def close(self) -> None:
        try:
            self.conn.close()
        except sqlite3.Error:
            pass


def _cell(value: Any) -> Any:
    if isinstance(value, bytes):
        return "x'" + clip(value.hex(), CELL_CHARS) + "'"
    if isinstance(value, float) and (math.isinf(value) or math.isnan(value)):
        return str(value)
    if isinstance(value, str):
        return clip(value, CELL_CHARS)
    return value


def _first_word(statement: str) -> str:
    m = re.match(r"\s*([A-Za-z]+)", mask_sql(statement)[0])
    return m.group(1).upper() if m else ""


def _run_statement(box: _Sandbox, statement: str, max_rows: int) -> Dict[str, Any]:
    """Execute one statement; results of row-returning statements are fetched (capped) and counted (to 10,000)."""
    started = time.monotonic()
    cur = box.conn.execute(statement)
    entry: Dict[str, Any] = {"type": _first_word(statement)}
    if cur.description:
        rows = cur.fetchmany(max_rows + 1)
        total = len(rows)
        if total > max_rows:
            for _ in cur:
                total += 1
                if total >= 10_000:
                    break
        entry.update({"columns": [d[0] for d in cur.description],
                      "rows": [[_cell(v) for v in row] for row in rows[:max_rows]],
                      "row_count": total if total < 10_000 else "10000+", "truncated": total > max_rows})
    if cur.rowcount is not None and cur.rowcount >= 0 and entry["type"] in ("INSERT", "UPDATE", "DELETE", "REPLACE"):
        entry["rows_affected"] = cur.rowcount
    entry["elapsed_ms"] = round((time.monotonic() - started) * 1000, 2)
    return entry


def _query_plan(box: _Sandbox, statement: str) -> Optional[List[str]]:
    try:
        rows = box.conn.execute("EXPLAIN QUERY PLAN " + statement).fetchall()
    except sqlite3.Error:
        return None
    depth: Dict[int, int] = {}
    lines = []
    for row in rows[:40]:
        node, parent, detail = row[0], row[1], row[-1]
        depth[node] = depth.get(parent, -1) + 1
        lines.append("  " * depth[node] + str(detail))
    return lines


_HINTS = [
    (r"::\s*[A-Za-z]", "SQLite has no '::' casts; use CAST(x AS type)."),
    (r"\bILIKE\b", "SQLite has no ILIKE; LIKE is already case-insensitive for ASCII text."),
    (r"\bNOW\s*\(", "Use datetime('now') or CURRENT_TIMESTAMP instead of NOW()."),
    (r"\b(AUTO_INCREMENT|SERIAL|BIGSERIAL|IDENTITY)\b", "Use INTEGER PRIMARY KEY for auto-numbered ids."),
    (r"\b(DATE_TRUNC|DATE_FORMAT|DATE_ADD|DATE_SUB|EXTRACT)\s*\(|\bINTERVAL\b",
     "Use date(), datetime(), strftime() and modifiers like date(d, '-7 days') for date math."),
    (r"\bTOP\s+\(?\d", "Use LIMIT n instead of TOP n."),
    (r"\bFETCH\s+(FIRST|NEXT)\b", "Use LIMIT n OFFSET m instead of FETCH FIRST."),
    (r"\bENUM\s*\(", "SQLite has no ENUM; use TEXT with CHECK (col IN (...))."),
    (r"\b(GREATEST|LEAST)\s*\(", "Use max(a, b, ...) / min(a, b, ...) with several arguments."),
    (r"\bDISTINCT\s+ON\b", "SQLite has no DISTINCT ON; use ROW_NUMBER() OVER (PARTITION BY ...)."),
    (r"\bARRAY_AGG\s*\(", "SQLite has no arrays; use group_concat() or json_group_array()."),
    (r"\bIF\s*\(", "Use CASE WHEN ... or iif() instead of IF()."),
]


def dialect_hints(sql: str) -> List[str]:
    masked = mask_sql(sql)[0]
    return [hint for pattern, hint in _HINTS if re.search(pattern, masked, re.I)]


def _fit(result: Dict[str, Any], budget: int = OUTPUT_BUDGET) -> Dict[str, Any]:
    """Trim rows (largest result first) until the JSON is under ``budget`` characters."""
    def size() -> int:
        return len(json.dumps(result, default=str))

    if size() <= budget:
        return result
    entries = [e for e in result.get("results", []) if e.get("rows")]
    while size() > budget:
        candidates = [e for e in entries if len(e["rows"]) > 1]
        if not candidates:
            break
        biggest = max(candidates, key=lambda e: len(json.dumps(e["rows"], default=str)))
        biggest["rows"] = biggest["rows"][: len(biggest["rows"]) // 2]
        biggest["truncated"] = True
    for entry in result.get("results", []):
        if size() <= budget:
            break
        entry["statement"] = clip(entry.get("statement", ""), 80)
        entry.pop("plan", None)
    while size() > budget and len(result.get("results", [])) > 1:
        result["results"].pop()
        result["results_omitted"] = result.get("results_omitted", 0) + 1
    result["note"] = ("Output trimmed to stay under ~8,000 characters; aggregate, filter or LIMIT the query to see "
                      "specific rows.")
    return result


class SQL_Runner_Tool(BaseTool):
    tool_category = "Data"
    load_with_all = False

    def __init__(self) -> None:
        super().__init__(
            tool_name="SQL_Runner_Tool",
            tool_description="Runs SQL on a fresh, sandboxed in-memory SQLite database: optional setup_sql (CREATE "
                             "TABLE / INSERT script) then one or more query statements, returning columns and rows "
                             "of each SELECT, rows affected and timings, optionally the EXPLAIN QUERY PLAN. Use it to "
                             "check, demonstrate or teach queries on small example data; it cannot reach any real "
                             "database. For static review without running, use SQL_Query_Linter_Tool; to write a "
                             "query from a question, use SQL_Query_Writer_Tool.",
            tool_version="1.0.0",
            input_types={
                "query": "str - One or more SQL statements separated by ';'. Results of every SELECT are returned.",
                "setup_sql": "str - Optional script run first (CREATE TABLE, INSERT, CREATE INDEX ...), up to 1 MB.",
                "explain": "bool - Also return SQLite's EXPLAIN QUERY PLAN for each statement (default False).",
                "max_rows": "int - Rows returned per SELECT (default 50, at most 500).",
            },
            output_type="dict - {'results': [{'index', 'statement', 'type', 'columns', 'rows', 'row_count', "
                        "'truncated', 'rows_affected', 'elapsed_ms', 'plan'}], 'tables': [{'name', 'type', 'rows'}], "
                        "'sqlite_version', 'elapsed_ms'}; {'error': ..., 'results': [earlier results], 'hints': "
                        "[...]} when a statement fails.",
            demo_commands=[
                {"command": 'execution = tool.execute(setup_sql="CREATE TABLE emp(id INTEGER PRIMARY KEY, name TEXT, '
                            "dept TEXT, salary REAL); INSERT INTO emp(name, dept, salary) VALUES ('Ann','IT',5200),"
                            "('Bob','IT',4100),('Cy','HR',3900);\", query=\"SELECT dept, AVG(salary) AS avg_salary "
                            'FROM emp GROUP BY dept ORDER BY avg_salary DESC")',
                 "description": "Create a small table and check an aggregate query."},
                {"command": 'execution = tool.execute(setup_sql="CREATE TABLE t(a INT, b INT); CREATE INDEX ix_a ON '
                            't(a);", query="SELECT * FROM t WHERE a = 3", explain=True)',
                 "description": "See whether SQLite uses the index."},
            ],
            user_metadata={
                "limitation": "SQLite only (" + SQLITE_NOTES + ") Each call starts from an empty database; nothing "
                              "persists between calls. ATTACH, file access, extensions and most PRAGMAs are refused; "
                              "work stops after ~5 s and the database is capped at 64 MB.",
                "best_practice": "Put the schema and sample rows in setup_sql and the statements to check in query; "
                                 "pass explain=True to compare plans before and after adding an index. Write "
                                 "portable SQL when the target is PostgreSQL or MySQL, and read 'hints' on errors.",
            },
        )

    def execute(self, query: str = "", setup_sql: str = "", explain: bool = False,
                max_rows: int = 50) -> Dict[str, Any]:
        query, setup_sql = str(query or ""), str(setup_sql or "")
        if not query.strip() and not setup_sql.strip():
            return error_result("Give SQL in query (and optionally a CREATE TABLE / INSERT script in setup_sql).")
        if len(setup_sql.encode("utf-8", "replace")) > MAX_SETUP_BYTES:
            return error_result("setup_sql is larger than 1 MB; use fewer sample rows.")
        if len(query.encode("utf-8", "replace")) > MAX_QUERY_BYTES:
            return error_result("query is larger than 100 KB; send fewer statements per call.")
        max_rows = _as_int(max_rows, 50, 1, 500)
        explain = _as_bool(explain)
        started = time.monotonic()
        box = _Sandbox(max(0.5, min(TIME_BUDGET_S, time_left(30) - 3)))
        result: Dict[str, Any] = {"sqlite_version": sqlite3.sqlite_version, "results": []}
        try:
            if setup_sql.strip():
                try:
                    box.conn.executescript(setup_sql)
                except sqlite3.Error as exc:
                    return error_result(f"setup_sql failed: {box.describe(exc)}", hints=dialect_hints(setup_sql),
                                        sqlite_version=sqlite3.sqlite_version)
            statements = split_statements(query)
            if len(statements) > 100:
                return error_result("More than 100 statements in query; send fewer per call.")
            for index, statement in enumerate(statements, 1):
                plan = _query_plan(box, statement) if explain else None
                try:
                    entry = _run_statement(box, statement, max_rows)
                except (sqlite3.Error, sqlite3.Warning) as exc:
                    return _fit(error_result(f"Statement {index} failed: {box.describe(exc)}",
                                             failed_statement=clip(statement, 500), hints=dialect_hints(statement),
                                             results=result["results"], sqlite_version=sqlite3.sqlite_version))
                entry = {"index": index, "statement": clip(statement, 300), **entry}
                if plan:
                    entry["plan"] = plan
                result["results"].append(entry)
            result["tables"] = self._tables(box)
        except Exception as exc:  # anything unexpected from sqlite3 must not reach the executor
            return error_result(f"SQLite error: {type(exc).__name__}: {clip(exc, 300)}")
        finally:
            box.close()
        result["elapsed_ms"] = round((time.monotonic() - started) * 1000, 2)
        return _fit(result)

    @staticmethod
    def _tables(box: _Sandbox) -> List[Dict[str, Any]]:
        out: List[Dict[str, Any]] = []
        try:
            rows = box.conn.execute("SELECT type, name FROM sqlite_master WHERE type IN ('table', 'view') AND name "
                                    "NOT LIKE 'sqlite_%' ORDER BY rowid LIMIT 30").fetchall()
            for kind, name in rows:
                item: Dict[str, Any] = {"name": name, "type": kind}
                if kind == "table":
                    quoted = '"' + name.replace('"', '""') + '"'
                    item["rows"] = box.conn.execute(f"SELECT COUNT(*) FROM {quoted}").fetchone()[0]
                out.append(item)
        except sqlite3.Error:
            pass
        return out


# --------------------------------------------------------------------------- #
# Linter
# --------------------------------------------------------------------------- #
_SEVERITY_ORDER = {"error": 0, "warning": 1, "info": 2}
_NON_ALIAS = {"WHERE", "JOIN", "LEFT", "RIGHT", "FULL", "INNER", "OUTER", "CROSS", "NATURAL", "ON", "USING", "GROUP",
              "ORDER", "HAVING", "LIMIT", "UNION", "LATERAL", "WINDOW", "OFFSET", "AS", "SET", "VALUES", "TABLESAMPLE"}
_SARGABLE_FUNCS = ("UPPER|LOWER|TRIM|LTRIM|RTRIM|DATE|DATETIME|YEAR|MONTH|DAY|HOUR|SUBSTR|SUBSTRING|LEFT|RIGHT|CAST|"
                   "CONVERT|COALESCE|IFNULL|ISNULL|NVL|DATE_FORMAT|TO_CHAR|TO_DATE|STRFTIME|DATE_TRUNC|EXTRACT|ABS|"
                   "ROUND|FLOOR|CEIL|CEILING|LENGTH|LEN|CHAR_LENGTH|CONCAT|REPLACE|JULIANDAY|UNIX_TIMESTAMP")
_AGGREGATE = re.compile(r"^\s*(COUNT|SUM|AVG|MIN|MAX|TOTAL|GROUP_CONCAT|STRING_AGG|ARRAY_AGG|JSON_AGG|"
                        r"JSON_GROUP_ARRAY|BOOL_AND|BOOL_OR|STDDEV\w*|VARIANCE|MEDIAN|LISTAGG)\s*\(", re.I)
_IDENT = r'(?:[A-Za-z_][\w$]*|"_*"|`_*`)(?:\s*\.\s*(?:[A-Za-z_][\w$]*|"_*"|`_*`))?'
_CLAUSE_RE = re.compile(r"\b(FROM|WHERE|GROUP\s+BY|HAVING|WINDOW|ORDER\s+BY|LIMIT|OFFSET|FETCH|QUALIFY)\b", re.I)
_CMP = r"(?:=|<>|!=|<=|>=|<|>|\bLIKE\b|\bIN\b|\bBETWEEN\b)"


def _parens(text: str) -> Tuple[List[int], List[int], Dict[int, int]]:
    """Depth of every character, its innermost open paren (-1 at top level) and the match of every '('."""
    depth, parent, match, stack = [0] * len(text), [-1] * len(text), {}, []
    for i, ch in enumerate(text):
        if ch == ")" and stack:
            match[stack.pop()] = i
        depth[i] = len(stack)
        parent[i] = stack[-1] if stack else -1
        if ch == "(":
            stack.append(i)
    for o in stack:
        match[o] = len(text)
    return depth, parent, match


def _at_depth(regex: "re.Pattern[str]", text: str, depth: List[int], d: int, start: int, end: int) -> List[Any]:
    return [m for m in regex.finditer(text, start, end) if depth[m.start()] == d]


def _split_depth(text: str, depth: List[int], d: int, start: int, end: int, sep: str = ",") -> List[Tuple[int, int]]:
    parts, s = [], start
    for i in range(start, end):
        if text[i] == sep and depth[i] == d:
            parts.append((s, i))
            s = i + 1
    parts.append((s, end))
    return parts


class _Statement:
    """One masked statement with its SELECT scopes."""

    def __init__(self, text: str) -> None:
        self.text = text
        self.depth, self.parent, self.match = _parens(text)
        self.scopes: List[Dict[str, Any]] = []
        for m in list(re.finditer(r"\bSELECT\b", text, re.I))[:200]:
            p, d = m.start(), self.depth[m.start()]
            end = self.match[self.parent[p]] if self.parent[p] >= 0 else len(text)
            setop = _at_depth(re.compile(r"\b(UNION|INTERSECT|EXCEPT|MINUS)\b", re.I), text, self.depth, d, m.end(),
                              end)
            end = setop[0].start() if setop else end
            clauses: Dict[str, Tuple[int, int]] = {}
            starts = []
            for c in _at_depth(_CLAUSE_RE, text, self.depth, d, m.end(), end):
                name = re.sub(r"\s+", " ", c.group(1).upper())
                if name == "FROM" and re.search(r"\bDISTINCT\s*$", text[max(0, c.start() - 12): c.start()], re.I):
                    continue
                if name not in clauses:
                    clauses[name] = (c.end(), end)
                    starts.append((c.start(), name))
            starts.sort()
            for (_, name), nxt in zip(starts, (starts[1:] + [(end, "")]) if starts else [], strict=True):
                clauses[name] = (clauses[name][0], nxt[0])
            self.scopes.append({"start": p, "end": end, "depth": d, "open": self.parent[p],
                                "list": (m.end(), starts[0][0] if starts else end), "clauses": clauses})

    def from_items(self, scope: Dict[str, Any]) -> List[set]:
        """Names (tables and aliases, lower case) of each comma-separated FROM item."""
        if "FROM" not in scope["clauses"]:
            return []
        s, e = scope["clauses"]["FROM"]
        d = scope["depth"]
        items = []
        for a, b in _split_depth(self.text, self.depth, d, s, e):
            names: set = set()
            for m in re.finditer(r"(?:^|\bJOIN\b)\s*(?:LATERAL\s+)?(\(|[A-Za-z_][\w$.]*)", self.text[a:b], re.I):
                pos = a + m.start(1)
                if self.depth[pos] != d:
                    continue
                after = self.match.get(pos, pos) + 1 if m.group(1) == "(" else a + m.end(1)
                if m.group(1) != "(":
                    names.add(m.group(1).split(".")[-1].lower())
                alias = re.match(r"\s*(?:AS\s+)?([A-Za-z_][\w$]*)", self.text[after:b], re.I)
                if alias and alias.group(1).upper() not in _NON_ALIAS:
                    names.add(alias.group(1).lower())
            items.append(names)
        return items


class _Linter:
    def __init__(self, original: str, mysql: bool = False) -> None:
        self.original = original
        self.masked, self.literals = mask_sql(original, mysql)
        self.findings: Dict[Tuple[str, int], Dict[str, Any]] = {}
        self.statements = 0

    def add(self, rule: str, severity: str, pos: int, message: str, suggestion: str) -> None:
        self.findings.setdefault((rule, pos), {"rule": rule, "severity": severity, "pos": pos, "message": message,
                                               "suggestion": suggestion})

    def run(self, skip: Tuple[str, ...] = ()) -> List[Dict[str, Any]]:
        start = 0
        for m in list(re.finditer(";", self.masked)) + [None]:
            end = m.start() if m else len(self.masked)
            if self.masked[start:end].strip():
                self.statements += 1
                self._statement(start, _Statement(self.masked[start:end]))
            start = end + 1
        return [f for f in self.findings.values() if f["rule"] not in skip]

    def _statement(self, off: int, st: _Statement) -> None:  # noqa: C901 - a list of independent checks
        t, depth = st.text, st.depth
        verbs = _at_depth(re.compile(r"\b(SELECT|INSERT|UPDATE|DELETE|MERGE|CREATE|ALTER|DROP|REPLACE|VALUES|SET|"
                                     r"EXPLAIN|PRAGMA|TRUNCATE|WITH)\b", re.I), t, depth, 0, 0, len(t))
        verbs = [v for v in verbs if v.group(1).upper() != "WITH"]
        verb = verbs[0].group(1).upper() if verbs else ""
        if verb in ("UPDATE", "DELETE") and not _at_depth(re.compile(r"\bWHERE\b", re.I), t, depth, 0,
                                                          verbs[0].end(), len(t)):
            joined = bool(re.search(r"\bJOIN\b", t, re.I))
            self.add(f"{verb.lower()}-without-where", "warning" if joined else "error", off + verbs[0].start(),
                     f"{verb} without WHERE changes every row of the table.",
                     "Add a WHERE clause (run the same condition as a SELECT first), or use TRUNCATE if emptying the "
                     "table is intended.")
        set_regions = []
        for m in re.finditer(r"\bSET\b", t, re.I):
            stop = re.compile(r"\b(WHERE|FROM|RETURNING)\b", re.I).search(t, m.end())
            set_regions.append((m.end(), stop.start() if stop else len(t)))
        for m in re.finditer(r"(?<![<>!=:])(?:=|<>|!=)\s*NULL\b|\bNULL\s*(?:=|<>|!=)(?![=>])", t, re.I):
            if not any(a <= m.start() < b for a, b in set_regions):
                self.add("null-comparison", "error", off + m.start(),
                         "Comparing with NULL using =, <> or != is never true (the result is NULL).",
                         "Use IS NULL / IS NOT NULL (or IS [NOT] DISTINCT FROM for NULL-safe comparison).")
        for m in re.finditer(r"\b(?:I?LIKE|SIMILAR\s+TO)\s+(?:CONCAT\s*\(\s*)?(?=')", t, re.I):
            if self.literals.get(off + m.end(), "").startswith("%"):
                self.add("leading-wildcard-like", "warning", off + m.start(),
                         "LIKE pattern starts with '%', so no ordinary index on the column can be used (full scan).",
                         "Use a prefix pattern ('abc%') if possible, or a full-text/trigram index (FTS5, tsvector, "
                         "pg_trgm, FULLTEXT).")
        for m in re.finditer(r"\bORDER\s+BY\s+(RAND|RANDOM|NEWID|DBMS_RANDOM\.VALUE)\b(\s*\(\s*\))?", t, re.I):
            self.add("order-by-random", "warning", off + m.start(),
                     f"ORDER BY {m.group(1).upper()}() gives every row a random key and sorts the whole table.",
                     "Pick random ids in the application or by key range, or use TABLESAMPLE where available.")
        for m in re.finditer(r"\bNOT\s+IN\s*\(\s*SELECT\b", t, re.I):
            self.add("not-in-subquery", "warning", off + m.start(),
                     "NOT IN (SELECT ...) returns no rows at all if the subquery yields a single NULL.",
                     "Use NOT EXISTS (SELECT 1 FROM ... WHERE ...) or filter NULLs in the subquery.")
        for m in re.finditer(r"\bIN\s*\(\s*SELECT\b", t, re.I):
            if not re.search(r"\bNOT\s*$", t[max(0, m.start() - 8): m.start()], re.I):
                self.add("in-subquery", "info", off + m.start(),
                         "IN (SELECT ...) subquery: often clearer and sometimes faster as EXISTS or a JOIN.",
                         "Consider WHERE EXISTS (SELECT 1 FROM ... WHERE inner.key = outer.key) or a JOIN.")
        for m in re.finditer(r"\bOFFSET\s+(\d+)|\bLIMIT\s+(\d+)\s*,\s*\d+", t, re.I):
            if int(m.group(1) or m.group(2)) >= 1000:
                self.add("large-offset", "warning", off + m.start(),
                         f"OFFSET {int(m.group(1) or m.group(2))}: the database reads and discards all skipped rows.",
                         "Use keyset pagination: WHERE (sort_key, id) > (:last_key, :last_id) ORDER BY sort_key, id "
                         "LIMIT n.")
        for m in re.finditer(r"\bOFFSET\s+(\?|%s|:\w+|\$\d+|@\w+)", t, re.I):
            self.add("offset-pagination", "info", off + m.start(),
                     "OFFSET pagination gets slower for deep pages and can skip or repeat rows when data changes.",
                     "Consider keyset pagination (WHERE sort_key > :last_seen ORDER BY sort_key LIMIT n).")
        self._scopes(off, st, verb)

    def _scopes(self, off: int, st: _Statement, verb: str) -> None:
        t, depth = st.text, st.depth
        nested = {i: sum(1 for o in st.scopes if o["start"] < s["start"] < o["end"]) for i, s in enumerate(st.scopes)}
        if nested and max(nested.values()) >= 2:
            deep = st.scopes[max(nested, key=nested.get)]
            self.add("deep-nesting", "info", off + deep["start"],
                     f"Subqueries nested {max(nested.values()) + 1} levels deep are hard to read and to optimize.",
                     "Flatten with JOINs, EXISTS or named CTEs (WITH ...).")
        for i, sc in enumerate(st.scopes):
            d, (ls, le) = sc["depth"], sc["list"]
            in_exists = sc["open"] >= 0 and re.search(r"\bEXISTS\s*$", t[max(0, sc["open"] - 10): sc["open"]], re.I)
            star = re.search(r"^\s*(?:DISTINCT\s+|ALL\s+)?\*|,\s*\*|(?:^|,)\s*[A-Za-z_][\w$]*\s*\.\s*\*", t[ls:le],
                             re.I)
            if star and not in_exists:
                self.add("select-star", "warning" if d == 0 else "info", off + sc["start"],
                         "SELECT * returns every column: fragile when the table changes and wasteful over the network.",
                         "List the columns you need.")
            items = st.from_items(sc)
            joined = len(items) > 1 or ("FROM" in sc["clauses"] and re.search(
                r"\bJOIN\b", t[slice(*sc["clauses"]["FROM"])], re.I))
            if joined and re.match(r"\s*DISTINCT\b", t[ls:le], re.I):
                self.add("distinct-with-join", "info", off + sc["start"],
                         "SELECT DISTINCT over a join often hides duplicate rows produced by a one-to-many join.",
                         "Check the join conditions; use EXISTS for 'has a matching row' or GROUP BY for totals.")
            if len(items) > 1:
                self._comma_join(off, st, sc, items)
            if "FROM" in sc["clauses"]:
                self._join_conditions(off, st, sc)
            for name in ("WHERE", "HAVING"):
                if name in sc["clauses"]:
                    self._sargable(off, t, *sc["clauses"][name])
            if "FROM" in sc["clauses"]:
                for m in re.finditer(r"\bON\b", t[slice(*sc["clauses"]["FROM"])], re.I):
                    self._sargable(off, t, sc["clauses"]["FROM"][0] + m.end(),
                                   min(sc["clauses"]["FROM"][1], sc["clauses"]["FROM"][0] + m.end() + 300))
            if sc["open"] >= 0:
                parent = next((p for p in reversed(st.scopes[:i]) if p["list"][0] <= sc["open"] < p["list"][1]), None)
                if parent:
                    outer = set().union(*st.from_items(parent)) if st.from_items(parent) else set()
                    own = set().union(*items) if items else set()
                    refs = {q.lower() for q in re.findall(r"([A-Za-z_][\w$]*)\s*\.\s*[A-Za-z_]", t[sc["start"]:sc["end"]])}
                    if refs & (outer - own):
                        self.add("correlated-scalar-subquery", "info", off + sc["start"],
                                 "Correlated subquery in the SELECT list runs once per outer row.",
                                 "Consider a JOIN with GROUP BY, or a window function.")
        top = next((s for s in st.scopes if s["depth"] == 0), None)
        if verb == "SELECT" and top and "FROM" in top["clauses"] and "GROUP BY" not in top["clauses"]:
            limited = _at_depth(re.compile(r"\b(LIMIT|FETCH\s+(?:FIRST|NEXT)|TOP)\b|\bROWNUM\b", re.I), t, depth, 0,
                                0, len(t))
            cols = [t[a:b] for a, b in _split_depth(t, depth, 0, *top["list"])]
            where = t[slice(*top["clauses"]["WHERE"])] if "WHERE" in top["clauses"] else ""
            if not limited and not all(_AGGREGATE.match(c) for c in cols) and not re.search(r"\bid\s*=", where, re.I):
                self.add("missing-limit", "info", off + top["start"],
                         "No LIMIT: fine in production code, but exploratory queries on big tables return everything.",
                         "Add LIMIT 100 (or TOP/FETCH FIRST) while exploring.")

    def _comma_join(self, off: int, st: _Statement, sc: Dict[str, Any], items: List[set]) -> None:
        t = st.text
        owner = {name: i for i, names in enumerate(items) for name in names}
        group = list(range(len(items)))

        def find(x: int) -> int:
            while group[x] != x:
                x = group[x]
            return x

        unqualified = False
        where = t[slice(*sc["clauses"]["WHERE"])] if "WHERE" in sc["clauses"] else ""
        for conj in re.split(r"\bAND\b", where, flags=re.I):
            quals = {owner[q.lower()] for q in re.findall(r"([A-Za-z_][\w$]*)\s*\.\s*[A-Za-z_\"`]", conj)
                     if q.lower() in owner}
            for a in quals:
                group[find(a)] = find(min(quals))
            if re.search(r"(?<![.\w])[A-Za-z_]\w*\s*=\s*[A-Za-z_]\w*(?![.\w(])", conj) and \
                    not re.search(r"=\s*(NULL|TRUE|FALSE)\b", conj, re.I):
                unqualified = True
        groups = {find(i) for i in range(len(items))}
        if len(groups) > 1 and not unqualified:
            self.add("implicit-cross-join", "warning", off + sc["clauses"]["FROM"][0],
                     "Comma-separated tables in FROM with no join condition between some of them: an implicit cross "
                     "join (every row paired with every row).",
                     "Write explicit JOIN ... ON a.key = b.key for each table.")
        else:
            self.add("comma-join", "info", off + sc["clauses"]["FROM"][0],
                     "Comma join (FROM a, b WHERE ...): easy to lose a join condition.",
                     "Prefer explicit JOIN ... ON syntax.")

    def _join_conditions(self, off: int, st: _Statement, sc: Dict[str, Any]) -> None:
        t, depth, d = st.text, st.depth, sc["depth"]
        s, e = sc["clauses"]["FROM"]
        joins = _at_depth(re.compile(r"\b(NATURAL\s+|CROSS\s+)?(?:(?:LEFT|RIGHT|FULL)(?:\s+OUTER)?\s+|INNER\s+)?JOIN\b",
                                     re.I), t, depth, d, s, e)
        for j, nxt in zip(joins, (joins[1:] + [None]) if joins else [], strict=True):
            seg_end = nxt.start() if nxt else e
            if j.group(1) is None and not _at_depth(re.compile(r"\b(ON|USING)\b", re.I), t, depth, d, j.end(), seg_end):
                self.add("join-without-condition", "warning", off + j.start(),
                         "JOIN without ON/USING: a cross join in MySQL/SQLite, an error in PostgreSQL.",
                         "Add ON a.key = b.key, or write CROSS JOIN if a cross product is intended.")

    def _sargable(self, off: int, t: str, start: int, end: int) -> None:
        for m in re.finditer(rf"\b({_SARGABLE_FUNCS})\s*\(", t[start:end], re.I):
            open_at = start + m.end() - 1
            close = _close(t, open_at)
            inner = t[open_at + 1: close].strip()
            func = m.group(1).upper()
            if func == "EXTRACT":
                arg = re.match(rf"\w+\s+FROM\s+({_IDENT})$", inner, re.I)
            elif func in ("CAST", "CONVERT"):
                arg = re.match(rf"({_IDENT})\s+AS\b", inner, re.I) or re.match(rf"({_IDENT})\s*(,|$)", inner)
            else:
                arg = re.match(rf"({_IDENT})\s*(,|$)", inner)
            if not arg or arg.group(1).upper() in ("NULL", "TRUE", "FALSE", "CURRENT_DATE", "CURRENT_TIMESTAMP"):
                continue
            if re.match(rf"\s*{_CMP}", t[close + 1: close + 12], re.I) or \
                    re.search(r"(?:=|<>|!=|<=|>=|<|>)\s*$", t[max(0, start + m.start() - 6): start + m.start()]):
                self.add("non-sargable", "warning", off + start + m.start(),
                         f"{func}() applied to the column {arg.group(1)} in a condition prevents using an index on it.",
                         "Compare the bare column (e.g. created_at >= '2024-01-01' AND created_at < '2025-01-01'), "
                         "or add an expression index / case-insensitive collation.")


def _close(text: str, open_idx: int) -> int:
    depth = 0
    for i in range(open_idx, len(text)):
        if text[i] == "(":
            depth += 1
        elif text[i] == ")":
            depth -= 1
            if depth == 0:
                return i
    return len(text)


# Application code -----------------------------------------------------------
_CODE_STRING_RE = re.compile(
    r"(?P<prefix>(?<![\w$])(?:[rRbBuUfF]{1,2}|\$@?|@\$?))?"
    r"(?:(?P<tq>\"\"\"|''')(?P<tbody>.*?)(?P=tq)"
    r"|`(?P<bbody>[^`\\]*(?:\\.[^`\\]*)*)`"
    r"|\"(?P<dbody>[^\"\\\n]*(?:\\.[^\"\\\n]*)*)\""
    r"|'(?P<sbody>[^'\\\n]*(?:\\.[^'\\\n]*)*)')", re.S)
_SQL_START = re.compile(r"^\s*(SELECT|INSERT\s+INTO|UPDATE\s+\S+\s+SET|DELETE\s+FROM|WITH\s+\w+\s+AS|REPLACE\s+INTO|"
                        r"MERGE\s+INTO)\b", re.I)
_SQL_FRAGMENT = re.compile(r"\b(SELECT|FROM|WHERE|AND|OR|ORDER BY|GROUP BY|LIMIT|VALUES|SET|JOIN|LIKE|IN)\b")
_CODE_HINT = re.compile(r"\bdef\s+\w+\s*\(|\bfunction\b|\bimport\s+[\w.]+|\b(const|let|var)\s+\w+\s*=|\$\w+\s*=|"
                        r"\bString\s+\w+\s*=|\.(execute|query|prepare\w*|raw|format)\s*\(|\bf[\"']|Sprintf|"
                        r"String\.format|cursor\.|console\.log|<\?php|^\s*\w+\s*\+?=\s*[\"'`]", re.M)
_PARAM_EXAMPLES = {
    "python": "cursor.execute(\"SELECT ... WHERE name = ?\", (name,))  # %s with psycopg/MySQLdb",
    "javascript": "db.query(\"SELECT ... WHERE name = $1\", [name])  # ? with mysql2/sqlite3",
    "java": "PreparedStatement ps = conn.prepareStatement(\"SELECT ... WHERE name = ?\"); ps.setString(1, name);",
    "php": "$stmt = $pdo->prepare(\"SELECT ... WHERE name = ?\"); $stmt->execute([$name]);",
    "csharp": "cmd.CommandText = \"SELECT ... WHERE name = @name\"; cmd.Parameters.AddWithValue(\"@name\", name);",
    "go": "db.Query(\"SELECT ... WHERE name = $1\", name)",
    "generic": "pass values as bound parameters (?, $1, :name) instead of splicing them into the SQL text",
}


def _language(code: str) -> str:
    for lang, pattern in (("php", r"<\?php|\$\w+\s*->|\$\w+\s*="), ("go", r"\bfmt\.Sprintf|:=|\bfunc\s"),
                          ("java", r"\bString\s+\w+\s*=|String\.format|PreparedStatement"),
                          ("csharp", r"\$\"|\bvar\s+\w+\s*=\s*\$\"|SqlCommand"),
                          ("javascript", r"`[^`]*\$\{|\b(const|let)\s+\w+\s*=|=>|require\("),
                          ("python", r"\bdef\s|\bf[\"']|\.format\(|cursor\.|\bimport\s")):
        if re.search(pattern, code):
            return lang
    return "generic"


def _lint_code(code: str) -> Tuple[List[Dict[str, Any]], int]:
    lang = _language(code)
    findings: List[Dict[str, Any]] = []
    embedded = 0
    for m in list(_CODE_STRING_RE.finditer(code))[:500]:
        body = next(b for b in (m.group("tbody"), m.group("bbody"), m.group("dbody"), m.group("sbody")) if b is not None)
        is_sql = bool(_SQL_START.match(body))
        if not (is_sql or (_SQL_FRAGMENT.search(body) and re.search(r"[='(<>]|\s$|^\s", body))):
            continue
        prefix = (m.group("prefix") or "").lower()
        quote = m.group(0)[len(prefix)]
        before, after = code[max(0, m.start() - 40): m.start()], code[m.end(): m.end() + 40]
        how = None
        if "f" in prefix and re.search(r"(?<!\{)\{(?!\{)[^}]*\}", body):
            how = "f-string interpolation"
        elif prefix.startswith("$") and "{" in body:
            how = "interpolated string"
        elif quote == "`" and "${" in body:
            how = "template literal interpolation"
        elif quote == '"' and re.search(r"#\{|\$\{?[A-Za-z_]", body) and lang in ("php", "generic"):
            how = "variable interpolation in the string"
        elif re.match(r"\s*\.\s*format\s*\(", after):
            how = ".format()"
        elif re.match(r"\s*%\s*[\w(\[{]", after) and re.search(r"%[sdr(]", body):
            how = "% formatting"
        elif re.match(r"\s*(\+(?!=)|\.(?=\s*\$)|&|\|\|)\s*[A-Za-z_$(]", after) or \
                re.search(r"([A-Za-z_\])]\s*\+|\$\w+\s*\.)\s*$", before):
            how = "string concatenation"
        elif re.search(r"(String\.format|Sprintf|sprintf|format!?)\s*\(\s*$", before) and \
                re.search(r"%[sdv]|\{\d*\}", body):
            how = "a formatting function"
        line = code.count("\n", 0, m.start()) + 1
        if how:
            findings.append({"rule": "sql-injection-risk", "severity": "error", "line": line,
                             "message": f"SQL built with {how}: values spliced into SQL text allow SQL injection.",
                             "suggestion": "Use bound parameters, e.g. " + _PARAM_EXAMPLES[lang] + ".",
                             "snippet": clip(code.splitlines()[line - 1].strip(), 160)})
        if is_sql:
            embedded += 1
            sql = re.sub(r"\$\{[^}\n]*\}|#\{[^}\n]*\}|(?<!\{)\{[^{}\n]*\}", "?", body)
            for f in _sql_findings(sql, skip=("missing-limit",))[0]:
                f["line"] = line + f["line"] - 1
                f["snippet"] = clip(code.splitlines()[f["line"] - 1].strip(), 160) if f["line"] <= code.count(
                    "\n") + 1 else f["snippet"]
                f["in"] = "embedded SQL"
                findings.append(f)
    return findings, embedded


def _sql_findings(sql: str, mysql: bool = False, skip: Tuple[str, ...] = ()) -> Tuple[List[Dict[str, Any]], int]:
    linter = _Linter(sql, mysql)
    raw = linter.run(skip)
    newlines = [i for i, ch in enumerate(sql) if ch == "\n"]
    lines = sql.splitlines() or [""]
    out = []
    for f in raw:
        line = bisect.bisect_right(newlines, f.pop("pos") - 1) + 1
        f["line"] = line
        f["snippet"] = clip(lines[min(line, len(lines)) - 1].strip(), 160)
        out.append(f)
    return out, linter.statements


# Formatter ------------------------------------------------------------------
_FMT_TOKEN = re.compile(
    r"(?P<ws>\s+)|(?P<lcomment>--[^\n]*)|(?P<bcomment>/\*.*?(?:\*/|\Z))"
    r"|(?P<string>(?<![\w$])[EeNnXxBb]?'[^']*(?:''[^']*)*(?:'|\Z)|(?<![\w$])\$(?P<tag>(?:[A-Za-z_]\w*)?)\$.*?"
    r"(?:\$(?P=tag)\$|\Z))"
    r"|(?P<qident>\"[^\"]*(?:\"\"[^\"]*)*(?:\"|\Z)|`[^`]*(?:`|\Z)|\[[^\]\n]*\])"
    r"|(?P<number>\d+(?:\.\d*)?(?:[eE][+-]?\d+)?|\.\d+)"
    r"|(?P<word>[A-Za-z_][\w$]*)"
    r"|(?P<param>\?\d*|[:@][A-Za-z_]\w*|\$\d+|%s|%\(\w+\)s)"
    r"|(?P<op><=>|<>|!=|>=|<=|\|\||::|->>|->|.)", re.S)
_KEYWORDS = set("""SELECT FROM WHERE AND OR NOT IN IS NULL AS ON JOIN LEFT RIGHT FULL INNER OUTER CROSS NATURAL USING
GROUP BY ORDER HAVING LIMIT OFFSET UNION ALL DISTINCT INTERSECT EXCEPT INSERT INTO VALUES UPDATE SET DELETE CREATE
TABLE VIEW INDEX UNIQUE PRIMARY KEY FOREIGN REFERENCES DROP ALTER ADD COLUMN CONSTRAINT DEFAULT CHECK EXISTS BETWEEN
LIKE ILIKE GLOB CASE WHEN THEN ELSE END ASC DESC WITH RECURSIVE RETURNING IF TRUE FALSE OVER PARTITION WINDOW
PRECEDING FOLLOWING UNBOUNDED CONFLICT DO NOTHING TRIGGER BEGIN COMMIT ROLLBACK EXPLAIN AUTOINCREMENT COLLATE ESCAPE
NULLS INTEGER INT BIGINT SMALLINT VARCHAR CHAR REAL FLOAT DOUBLE NUMERIC DECIMAL BOOLEAN BLOB CASCADE TEMPORARY
LATERAL ANY SOME INTERVAL""".split())
_FUNCTIONS = set("""COUNT SUM AVG MIN MAX COALESCE IFNULL NULLIF CAST UPPER LOWER TRIM LENGTH SUBSTR SUBSTRING ROUND ABS
DATE DATETIME STRFTIME NOW EXTRACT ROW_NUMBER RANK DENSE_RANK LAG LEAD GROUP_CONCAT STRING_AGG CONCAT REPLACE
JSON_EXTRACT""".split())
_TYPES = {"INTEGER", "INT", "BIGINT", "SMALLINT", "VARCHAR", "CHAR", "REAL", "FLOAT", "DOUBLE", "NUMERIC", "DECIMAL",
          "IF"}
_MAJOR = {"SELECT", "FROM", "WHERE", "GROUP BY", "HAVING", "ORDER BY", "LIMIT", "UNION", "UNION ALL", "INTERSECT",
          "EXCEPT", "WINDOW", "VALUES", "SET", "RETURNING", "INSERT INTO", "UPDATE", "DELETE FROM", "ON CONFLICT",
          "INSERT OR REPLACE INTO", "INSERT OR IGNORE INTO"}
_COMPOUNDS = sorted([("GROUP", "BY"), ("ORDER", "BY"), ("PARTITION", "BY"), ("UNION", "ALL"), ("INSERT", "INTO"),
                     ("DELETE", "FROM"), ("ON", "CONFLICT"), ("INSERT", "OR", "REPLACE", "INTO"),
                     ("INSERT", "OR", "IGNORE", "INTO")] +
                    [(side, "OUTER", "JOIN") for side in ("LEFT", "RIGHT", "FULL")] +
                    [(side, "JOIN") for side in ("LEFT", "RIGHT", "FULL", "INNER", "CROSS", "NATURAL")],
                    key=len, reverse=True)


def pretty_sql(sql: str) -> str:
    """Uppercase keywords, start major clauses on new lines, indent subqueries, CREATE TABLE columns and AND/OR."""
    toks: List[Tuple[str, str]] = []
    for m in _FMT_TOKEN.finditer(sql):
        kind = next(k for k in ("ws", "lcomment", "bcomment", "string", "qident", "number", "word", "param", "op")
                    if m.group(k) is not None)
        if kind != "ws":
            toks.append((kind, m.group(0)))
    merged: List[Tuple[str, str]] = []
    i = 0
    while i < len(toks):
        for comp in _COMPOUNDS:
            window = toks[i: i + len(comp)]
            if len(window) == len(comp) and all(k == "word" and v.upper() == c for (k, v), c in zip(window, comp, strict=True)):
                merged.append(("kw", " ".join(comp)))
                i += len(comp)
                break
        else:
            merged.append(toks[i])
            i += 1
    out: List[str] = []
    state = {"pending": None, "line_start": True}
    stack: List[Dict[str, Any]] = [{"kind": "top", "clause": None, "indent": 0}]
    indent = 0
    prev: Tuple[str, str] = ("", "")
    prev_unary = False
    seen_paren = False
    stmt_start = 0

    def brk(extra: int = 0, blank: int = 0) -> None:
        old = state["pending"]
        state["pending"] = (max(blank, old[0] if old else 0), indent + extra)

    def emit(text: str, space: bool = True) -> None:
        if state["pending"] is not None:
            if out:
                out.append("\n" * (1 + state["pending"][0]) + "  " * state["pending"][1])
                state["line_start"] = True
            state["pending"] = None
        if space and not state["line_start"] and out:
            out.append(" ")
        out.append(text)
        state["line_start"] = False

    for n, (kind, text) in enumerate(merged):
        upper = text.upper() if kind in ("word", "kw") else text
        nxt = merged[n + 1][1].upper() if n + 1 < len(merged) else ""
        if kind == "word" and (upper in _KEYWORDS or (upper in _FUNCTIONS and nxt == "(")):
            text, kind = upper, "kw"
        level = stack[-1]
        pk, pt = prev
        space = not (pt in ("(", ".", "::") or text in (",", ";", ")", ".", "::") or prev_unary
                     or (kind == "qident" and text.startswith("[") and pk in ("word", "qident", "op")))
        if text == "(" and pk == "word":
            space = n >= 2 and merged[n - 2][1].upper().endswith(("INTO", "TABLE", "JOIN", "FROM", "UPDATE", "ON"))
        elif text == "(" and pk == "kw":
            space = pt.upper() not in _FUNCTIONS and pt.upper() not in _TYPES
        unary = text in ("-", "+") and (not pk or pt in ("(", ",", "=", "<", ">", "<=", ">=", "<>", "!=", "+", "-",
                                                         "*", "/", "%", "||") or pk == "kw")
        if kind == "lcomment":
            emit(text)
            brk()
        elif kind == "kw" and (upper in _MAJOR or upper.endswith("JOIN")) and level["kind"] != "plain" and not (
                upper == "UPDATE" and pt.upper() == "DO") and not (upper == "SET" and pt.upper() == "CHARACTER"):
            brk()
            emit(text)
            level["clause"] = upper
        elif kind == "kw" and upper == "WITH" and level["kind"] != "plain" and pk in ("", "op") and pt != ")":
            brk()
            emit(text)
        elif kind == "kw" and upper in ("AND", "OR") and level["kind"] != "plain" and \
                level["clause"] in ("WHERE", "HAVING") and not level.get("between"):
            brk(extra=1)
            emit(text)
        elif text == "(":
            emit(text, space)
            if nxt in ("SELECT", "WITH"):
                stack.append({"kind": "sub", "clause": None, "indent": indent})
                indent += 1
            elif level["kind"] == "top" and not seen_paren and merged[stmt_start][1].upper() == "CREATE" and \
                    any(v.upper() == "TABLE" for _, v in merged[stmt_start:n]):
                stack.append({"kind": "ddl", "clause": None, "indent": indent})
                indent += 1
                brk()
            else:
                stack.append({"kind": "plain", "clause": None, "indent": indent})
            seen_paren = True
        elif text == ")":
            entry = stack.pop() if len(stack) > 1 else stack[0]
            if entry["kind"] in ("sub", "ddl"):
                indent = entry["indent"]
                brk()
            emit(text, False)
        elif text == ",":
            emit(text, False)
            if level["kind"] == "ddl":
                brk()
        elif text == ";":
            emit(text, False)
            stack, indent, seen_paren = [{"kind": "top", "clause": None, "indent": 0}], 0, False
            stmt_start = min(n + 1, len(merged) - 1)
            brk(blank=1)
        else:
            if kind == "kw" and upper == "BETWEEN":
                level["between"] = True
            elif kind == "kw" and upper == "AND" and level.get("between"):
                level["between"] = False
            emit(text, space)
        prev, prev_unary = (kind, text), unary
    return "".join(out).strip()


class SQL_Query_Linter_Tool(BaseTool):
    tool_category = "Data"
    load_with_all = False

    def __init__(self) -> None:
        super().__init__(
            tool_name="SQL_Query_Linter_Tool",
            tool_description="Static review of SQL text or of application code that builds SQL (nothing is run): "
                             "flags SELECT *, UPDATE/DELETE without WHERE, '= NULL', NOT IN (subquery), leading-"
                             "wildcard LIKE, functions on columns in WHERE/ON (non-sargable), implicit cross joins, "
                             "ORDER BY RAND(), large OFFSET pagination, DISTINCT over joins, subqueries that could "
                             "be JOIN/EXISTS, missing LIMIT, and SQL injection from string concatenation, f-strings "
                             "or format(); also returns the SQL formatted. To actually run SQL use SQL_Runner_Tool.",
            tool_version="1.0.0",
            input_types={
                "sql": "str - SQL statements, or pasted Python/JS/Java/PHP/C#/Go code that builds SQL (up to 100 KB).",
                "mode": "str - 'auto' (default), 'sql' or 'code' (look for SQL built in application code).",
                "dialect": "str - 'generic' (default) or 'mysql' (backslash escapes and # comments in strings).",
                "format_sql": "bool - Also return the formatted SQL (default True; SQL mode only).",
            },
            output_type="dict - {'mode', 'statements', 'counts': {'error', 'warning', 'info'}, 'findings': [{'rule', "
                        "'severity', 'line', 'message', 'suggestion', 'snippet'}], 'formatted'}; {'error': ...}.",
            demo_commands=[
                {"command": "execution = tool.execute(sql=\"SELECT * FROM orders o, customers c WHERE "
                            "UPPER(c.email) = 'A@B.COM' AND o.note = NULL ORDER BY RAND()\")",
                 "description": "Lint a query with several common problems."},
                {"command": "execution = tool.execute(sql='cur.execute(f\"SELECT id FROM users WHERE name = "
                            "\\'{name}\\'\")', mode=\"code\")",
                 "description": "Find SQL injection risk in Python code."},
            ],
            user_metadata={
                "limitation": "Heuristic, dialect-agnostic pattern checks without a schema or a full parser: it can "
                              "miss problems and flag deliberate choices (e.g. SELECT * in a one-off query). It does "
                              "not validate syntax; run the SQL with SQL_Runner_Tool for that.",
                "best_practice": "Lint before running or committing a query; treat 'error' findings as bugs, "
                                 "'warning' as likely problems and 'info' as suggestions. Paste the surrounding code "
                                 "with mode='code' to check how queries are built.",
            },
        )

    def execute(self, sql: str = "", mode: str = "auto", dialect: str = "generic",
                format_sql: bool = True) -> Dict[str, Any]:
        sql = str(sql or "")
        if not sql.strip():
            return error_result("Give the SQL (or the code that builds it) in sql.")
        if len(sql) > MAX_LINT_CHARS:
            return error_result("sql is longer than 100,000 characters; lint one file or query at a time.")
        mode = str(mode or "auto").strip().lower()
        if mode not in ("auto", "sql", "code"):
            return error_result("mode must be 'auto', 'sql' or 'code'.")
        mysql = str(dialect or "").strip().lower() in ("mysql", "mariadb")
        if mode == "auto":
            starts_sql = re.match(r"\s*(SELECT|WITH|INSERT|UPDATE|DELETE|CREATE|ALTER|DROP|EXPLAIN|REPLACE|MERGE|"
                                  r"VALUES|PRAGMA|BEGIN|TRUNCATE)\b", mask_sql(sql, mysql)[0], re.I)
            mode = "sql" if starts_sql or not _CODE_HINT.search(sql) else "code"
        try:
            result: Dict[str, Any] = {"mode": mode}
            if mode == "code":
                findings, embedded = _lint_code(sql)
                result["embedded_sql_statements"] = embedded
            else:
                findings, result["statements"] = _sql_findings(sql, mysql)
        except (re.error, RecursionError, ValueError, IndexError) as exc:
            return error_result(f"Could not analyse the text: {type(exc).__name__}.")
        findings.sort(key=lambda f: (f["line"], _SEVERITY_ORDER[f["severity"]]))
        result["counts"] = {s: sum(1 for f in findings if f["severity"] == s) for s in ("error", "warning", "info")}
        result["findings"] = findings[:40]
        if len(findings) > 40:
            result["findings_omitted"] = len(findings) - 40
        if mode == "sql" and _as_bool(format_sql, True):
            try:
                result["formatted"] = clip(pretty_sql(sql), 3000)
            except (re.error, RecursionError, StopIteration, IndexError):
                pass
        if not findings:
            result["note"] = "No issues found by these heuristics (they do not check syntax or the schema)."
        return result


# --------------------------------------------------------------------------- #
# Writer
# --------------------------------------------------------------------------- #
class _SQLDraft(BaseModel):
    sql: str = Field(description="The SQL query only, without markdown fences or commentary.")
    explanation: str = Field(description="Two to four sentences on how the query answers the question.")
    assumptions: List[str] = Field(description="Assumptions about the schema or question; empty if none.")


_DIALECTS = {"sqlite": "sqlite", "sqlite3": "sqlite", "postgresql": "postgresql", "postgres": "postgresql",
             "pg": "postgresql", "psql": "postgresql", "mysql": "mysql", "mariadb": "mysql"}
_DIALECT_NAMES = {"sqlite": "SQLite", "postgresql": "PostgreSQL", "mysql": "MySQL"}
_SCHEMA_FIXES = [
    (r"\b(?:BIG|SMALL)?SERIAL\b", "INTEGER"),
    (r"\bGENERATED\s+(?:ALWAYS|BY\s+DEFAULT)\s+AS\s+IDENTITY(?:\s*\([^)]*\))?", ""),
    (r"\b(?:BIG|SMALL|TINY|MEDIUM)?INT(?:EGER)?(?:\(\d+\))?(?=[^,\n]*\bAUTO_INCREMENT\b)", "INTEGER"),
    (r"\bAUTO_INCREMENT\b(?:\s*=\s*\d+)?|\bUNSIGNED\b|\bCOMMENT\s+'[^']*'|\bCHARACTER\s+SET\s+\w+", ""),
    (r"\bCOLLATE\s+(?!NOCASE\b|BINARY\b|RTRIM\b)\w+", ""),
    (r"\bENUM\s*\([^)]*\)", "TEXT"),
    (r"\bDEFAULT\s+(?:now|current_timestamp)\s*\(\s*\)", "DEFAULT CURRENT_TIMESTAMP"),
    (r"\bDEFAULT\s+[A-Za-z_]\w*\s*\([^()]*\)", "DEFAULT NULL"),
    (r"::\s*[A-Za-z_]\w*(?:\[\])?", ""),
    (r"\bWITH(?:OUT)?\s+TIME\s+ZONE\b", ""),
    (r"\)\s*(?:ENGINE|DEFAULT\s+CHARSET|CHARSET|AUTO_INCREMENT)\s*=[^;]*", ")"),
    (r"(?im)^\s*(?:UNIQUE\s+|FULLTEXT\s+)?(?:KEY|INDEX)\s+\S+\s*\([^)]*\)\s*,?\s*$", ""),
    (r"(?is)\bCREATE\s+(?:TYPE|EXTENSION|SCHEMA)\b[^;]*;", ""),
    (r",\s*\)", ")"),
]
_RETRYABLE = re.compile(r"no such table|no such column|ambiguous column|misuse of aggregate|GROUP BY|HAVING clause|"
                        r"wrong number of arguments|interrupted|stopped after", re.I)


def sqlite_schema(schema: str) -> str:
    """Best-effort rewrite of PostgreSQL/MySQL DDL into DDL SQLite accepts."""
    for pattern, repl in _SCHEMA_FIXES:
        schema = re.sub(pattern, repl, schema, flags=re.I)
    return schema


def _load_schema(schema: str) -> Tuple[Optional[str], str]:
    """The schema script that loads in SQLite (as given or rewritten), or None and the error."""
    if not re.search(r"\bCREATE\s+(TABLE|VIEW)\b", schema, re.I):
        return None, "the schema is a description, not CREATE TABLE statements"
    error = ""
    for candidate in (schema, sqlite_schema(schema)):
        box = _Sandbox(2.0)
        try:
            box.conn.executescript(candidate)
            return candidate, ""
        except sqlite3.Error as exc:
            error = error or box.describe(exc)
        finally:
            box.close()
    return None, f"the schema did not load in SQLite: {error}"


def _verify(schema: str, sample: str, sql: str, preview_rows: int) -> Dict[str, Any]:
    box = _Sandbox(max(0.5, min(TIME_BUDGET_S, time_left(30) - 3)))
    out: Dict[str, Any] = {"ok": False}
    try:
        box.conn.executescript(schema)
        if sample:
            try:
                box.conn.executescript(sample)
                out["sample_loaded"] = True
            except sqlite3.Error as exc:
                out["sample_error"] = box.describe(exc)
        statements = split_statements(sql)
        if not statements:
            out["error"] = "The model returned no SQL."
            return out
        preview = None
        for statement in statements[:10]:
            box.conn.execute("EXPLAIN " + statement).fetchall()
            entry = _run_statement(box, statement, preview_rows)
            if "columns" in entry or preview is None:
                preview = {k: v for k, v in entry.items() if k != "type"}
        out.update(ok=True, preview=preview)
    except (sqlite3.Error, sqlite3.Warning) as exc:
        out["error"] = box.describe(exc)
    finally:
        box.close()
    return out


def _clean_sql(sql: str) -> str:
    sql = re.sub(r"^\s*```[\w-]*\s*|\s*```\s*$", "", sql or "")
    return sql.strip()


class SQL_Query_Writer_Tool(BaseTool):
    tool_category = "Data"
    load_with_all = False
    require_llm_engine = True

    def __init__(self, model_string: Optional[str] = None) -> None:
        super().__init__(
            tool_name="SQL_Query_Writer_Tool",
            tool_description="Writes a SQL query that answers a plain-English question over a given schema (CREATE "
                             "TABLE statements or a description) for SQLite, PostgreSQL or MySQL, with an explanation "
                             "and assumptions. When the schema loads in SQLite the query is checked there (EXPLAIN, "
                             "and a run on sample_data if given) and fixed once on error. To run your own SQL use "
                             "SQL_Runner_Tool; to review existing SQL use SQL_Query_Linter_Tool.",
            tool_version="1.0.0",
            input_types={
                "question": "str - What the query should answer, e.g. 'top 5 customers by revenue in 2024'.",
                "schema": "str - CREATE TABLE statements (best: enables verification) or a description of tables.",
                "dialect": "str - 'sqlite' (default), 'postgresql' or 'mysql'.",
                "sample_data": "str - Optional INSERT statements; the query is run on them and a preview returned.",
                "preview_rows": "int - Rows of the result preview (default 10, at most 50).",
            },
            output_type="dict - {'sql', 'explanation', 'assumptions', 'dialect', 'verified', 'verification', "
                        "'verification_error', 'result_preview': {'columns', 'rows', 'row_count'}, 'attempts', "
                        "'lint'}; {'error': ...} on failure.",
            demo_commands=[
                {"command": 'execution = tool.execute(question="Total order value per customer, highest first", '
                            'schema="CREATE TABLE customers(id INTEGER PRIMARY KEY, name TEXT); CREATE TABLE '
                            'orders(id INTEGER PRIMARY KEY, customer_id INTEGER REFERENCES customers(id), amount '
                            'REAL, created_at TEXT);", sample_data="INSERT INTO customers VALUES (1,\'Ann\'),'
                            '(2,\'Bob\'); INSERT INTO orders VALUES (1,1,20.5,\'2024-01-03\'),(2,1,10,\'2024-02-01\'),'
                            '(3,2,7,\'2024-02-03\');")',
                 "description": "Write and verify an aggregate query on sample data."},
                {"command": 'execution = tool.execute(question="Users who signed up in the last 7 days", '
                            'schema="users(id serial, email text, created_at timestamptz)", dialect="postgresql")',
                 "description": "PostgreSQL query from a described schema (not verifiable)."},
            ],
            user_metadata={
                "limitation": "Verification runs on SQLite: it proves the query compiles against the schema and "
                              "shows results on the sample data, not that it is the right answer, and PostgreSQL/"
                              "MySQL-only syntax cannot be checked (verified is then False with a note). A schema "
                              "given as prose cannot be verified.",
                "best_practice": "Give real CREATE TABLE statements and a few INSERT rows so the query is verified; "
                                 "name the dialect of the target database; check 'assumptions', then run variations "
                                 "with SQL_Runner_Tool.",
            },
            model_string=model_string,
        )

    def execute(self, question: str = "", schema: str = "", dialect: str = "sqlite", sample_data: str = "",
                preview_rows: int = 10) -> Dict[str, Any]:
        question, schema, sample = str(question or "").strip(), str(schema or "").strip(), str(sample_data or "")
        if not question:
            return error_result("Give the question the query should answer.")
        if not schema:
            return error_result("Give the schema: CREATE TABLE statements or a description of the tables and columns.")
        if len(schema) > 50_000 or len(question) > 4000:
            return error_result("The schema (50,000 characters) or question (4,000) is too long.")
        if len(sample.encode("utf-8", "replace")) > MAX_SETUP_BYTES:
            return error_result("sample_data is larger than 1 MB; give fewer rows.")
        dialect_key = _DIALECTS.get(str(dialect or "sqlite").strip().lower())
        if not dialect_key:
            return error_result("dialect must be 'sqlite', 'postgresql' or 'mysql'.")
        preview_rows = _as_int(preview_rows, 10, 1, 50)
        name = _DIALECT_NAMES[dialect_key]
        loaded, schema_error = _load_schema(schema)
        prompt = (f"Write one {name} SQL query.\n\nSchema:\n{clip(schema, 12000)}\n\n"
                  + (f"Sample data (excerpt):\n{clip(sample, 3000)}\n\n" if sample.strip() else "")
                  + f"Question: {question}\n\nRules:\n- Use only tables and columns from the schema; if something "
                  "is missing, get as close as possible and say so in assumptions.\n"
                  f"- Write valid {name} syntax"
                  + (" (SQLite: date(), strftime(), ||, LIMIT; no ILIKE, '::' or INTERVAL)" if dialect_key == "sqlite"
                     else "") + ".\n- One statement. Name columns instead of SELECT *, use explicit JOIN ... ON, "
                  "alias computed columns, add ORDER BY when order matters.\n- Only read data (SELECT/WITH) unless "
                  "the question explicitly asks to change data or schema.\n")
        attempts, draft, check = 0, None, None
        while attempts < 2:
            attempts += 1
            try:
                answer = ask_llm(self.model_string, prompt, schema=_SQLDraft)
            except Exception as exc:  # the engine raises provider errors
                if draft:
                    break
                return error_result(f"The model call failed: {type(exc).__name__}: {clip(exc, 200)}")
            if not isinstance(answer, _SQLDraft) or not _clean_sql(answer.sql):
                if draft:
                    break
                return error_result("The model did not return a query: " + clip(answer, 300))
            draft = answer
            if loaded is None:
                break
            check = _verify(loaded, sample, _clean_sql(draft.sql), preview_rows)
            error = check.get("error", "")
            retry = error and (dialect_key == "sqlite" or _RETRYABLE.search(error))
            if not retry or attempts >= 2 or time_left(60) < 25:
                break
            prompt += (f"\nYour previous query:\n{_clean_sql(draft.sql)}\nfailed in SQLite with: {error}\n"
                       f"Fix it, keeping {name} syntax.\n")
        if draft is None:  # unreachable: every path without a draft returned above
            return error_result("The model did not return a query.")
        sql = _clean_sql(draft.sql)
        result: Dict[str, Any] = {"sql": sql, "explanation": clip(draft.explanation, 1500),
                                  "assumptions": [clip(a, 300) for a in draft.assumptions[:8]], "dialect": dialect_key,
                                  "verified": False, "attempts": attempts}
        if loaded is None:
            result["verification"] = f"Not verified: {schema_error}."
        elif check and check.get("ok"):
            result["verified"] = True
            ran = "run on the sample data" if check.get("sample_loaded") else "run on empty tables"
            result["verification"] = f"Compiled with EXPLAIN and {ran} in SQLite {sqlite3.sqlite_version}." + (
                f" {name} may differ in details." if dialect_key != "sqlite" else "")
            result["result_preview"] = check.get("preview")
            if check.get("sample_error"):
                result["sample_data_error"] = check["sample_error"]
        elif check:
            result["verification_error"] = check.get("error")
            result["verification"] = ("Failed in SQLite." if dialect_key == "sqlite" else
                                      f"SQLite could not check it; this may be {name}-specific syntax that SQLite "
                                      "lacks rather than a bug.")
        lint, _ = _sql_findings(sql, dialect_key == "mysql", skip=("missing-limit",))
        result["lint"] = [f"{f['severity']}: {f['message']}" for f in lint if f["severity"] != "info"][:5]
        return _fit(result)
