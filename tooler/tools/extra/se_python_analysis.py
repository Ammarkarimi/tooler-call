"""Static analysis of Python source with the standard library's ``ast`` module: complexity, docstrings, imports.

The three tools read Python code without running it (no ``exec``, no imports of the analysed code, no network):

* :class:`Python_Complexity_Tool` - McCabe cyclomatic complexity per function and method with radon-style grades,
  nesting depth, length, parameters and returns, plus refactoring hints for the worst offenders.
* :class:`Docstring_Coverage_Tool` - docstring coverage of modules, classes, functions and methods, missing type
  annotations, the docstring style used (Google, NumPy, reST/Sphinx, Epytext, plain) and parameter-name mismatches.
* :class:`Python_Import_Graph_Tool` - imports per file classified as standard library, third-party or local,
  circular imports between the given files, unused imports, required third-party packages and a Mermaid graph.

Input is a code string (``code``) and/or several files (``files``: a dict of path -> source, or that dict as a JSON
string). The total is capped at about 500 KB; files that do not parse are reported with their line numbers and the
rest are still analysed.
"""

from __future__ import annotations

import ast
import json
import posixpath
import re
import sys
import warnings
from collections import Counter, deque
from typing import Any, Dict, Iterator, List, Optional, Set, Tuple

from ..base import BaseTool
from ._common import clip, error_result

MAX_TOTAL_BYTES = 500_000
MAX_FILES = 300
MAX_RESULT_CHARS = 8000
PY_EXTENSIONS = (".py", ".pyi", ".pyw")

_DEFS = (ast.FunctionDef, ast.AsyncFunctionDef)
_SCOPES = _DEFS + (ast.ClassDef,)
_TRY_TYPES = tuple(t for t in (getattr(ast, "Try", None), getattr(ast, "TryStar", None)) if t is not None)
_MATCH = getattr(ast, "Match", None)
_BLOCKS = (ast.If, ast.For, ast.AsyncFor, ast.While, ast.With, ast.AsyncWith) + _TRY_TYPES + \
    ((_MATCH,) if _MATCH is not None else ())

STDLIB_MODULES: Set[str] = set(getattr(sys, "stdlib_module_names", ())) | set(sys.builtin_module_names) | {
    "__future__", "os", "sys", "re", "json", "typing", "collections", "itertools", "functools", "pathlib",
    "subprocess", "logging", "datetime", "time", "math", "random", "unittest", "dataclasses", "asyncio", "abc"}


# --------------------------------------------------------------------------- #
# Shared input handling
# --------------------------------------------------------------------------- #
class _InputError(Exception):
    """Bad input; the message is shown to the model."""


def _as_bool(value: Any, default: bool) -> bool:
    if value is None or value == "":
        return default
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return bool(value)
    text = str(value).strip().lower()
    if text in ("1", "true", "yes", "y", "on"):
        return True
    if text in ("0", "false", "no", "n", "off", "none"):
        return False
    return default


def _as_int(value: Any, default: int, low: int, high: int) -> int:
    try:
        number = int(float(str(value).strip())) if value not in (None, "") else default
    except (TypeError, ValueError):
        number = default
    return max(low, min(number, high))


def _normalize_path(name: Any, index: int) -> str:
    path = str(name or "").strip().replace("\\", "/")
    path = posixpath.normpath(path) if path else ""
    while path.startswith(("../", "./", "/")):
        path = path.split("/", 1)[1] if "/" in path else ""
    if path in ("", ".", ".."):
        path = f"file_{index}.py"
    if not path.lower().endswith(PY_EXTENSIONS) and "." not in posixpath.basename(path):
        path += ".py"
    return path


def _file_entries(files: Any) -> List[Tuple[Any, Any]]:
    """``files`` as (name, source) pairs; accepts a dict, a list of dicts/pairs, or either as a JSON string."""
    if files is None or files == "" or files == {} or files == []:
        return []
    if isinstance(files, (bytes, bytearray)):
        files = files.decode("utf-8", errors="replace")
    if isinstance(files, str):
        text = files.strip()
        try:
            files = json.loads(text)
        except ValueError:
            raise _InputError("'files' must be a dict of filename -> source code, or that dict as a JSON string. "
                              "Pass a single file's source in 'code' instead.") from None
    if isinstance(files, dict):
        return list(files.items())
    if isinstance(files, list):
        pairs: List[Tuple[Any, Any]] = []
        for index, item in enumerate(files):
            if isinstance(item, dict):
                name = item.get("path") or item.get("name") or item.get("filename") or item.get("file")
                source = next((item[k] for k in ("content", "code", "source", "text") if k in item), None)
                pairs.append((name or f"file_{index}.py", source))
            elif isinstance(item, (list, tuple)) and len(item) == 2:
                pairs.append((item[0], item[1]))
            elif isinstance(item, str):
                pairs.append((f"file_{index}.py", item))
            else:
                raise _InputError("Each entry of 'files' must be {'path': ..., 'content': ...}.")
        return pairs
    raise _InputError("'files' must be a dict of filename -> source code (or a JSON string of it).")


def _load_sources(code: Any, files: Any) -> Tuple[Dict[str, str], List[str]]:
    """Validated {path: source} plus notes about skipped entries; raises :class:`_InputError`."""
    notes: List[str] = []
    sources: Dict[str, str] = {}
    entries = _file_entries(files)
    if isinstance(code, (bytes, bytearray)):
        code = code.decode("utf-8", errors="replace")
    if code is not None and not isinstance(code, str):
        code = str(code)
    if code and code.strip():
        entries = [("snippet.py", code)] + entries
    if not entries:
        raise _InputError("Give Python source in 'code' (a string) or 'files' (a dict of filename -> source).")
    if len(entries) > MAX_FILES:
        raise _InputError(f"Too many files ({len(entries)}); give at most {MAX_FILES}.")
    total = 0
    for index, (name, source) in enumerate(entries):
        path = _normalize_path(name, index)
        if not path.lower().endswith(PY_EXTENSIONS):
            notes.append(f"Skipped {path}: not a Python file.")
            continue
        if isinstance(source, (bytes, bytearray)):
            source = source.decode("utf-8", errors="replace")
        if source is None:
            source = ""
        if not isinstance(source, str):
            notes.append(f"Skipped {path}: its content is not a string.")
            continue
        total += len(source.encode("utf-8", errors="replace"))
        if total > MAX_TOTAL_BYTES:
            raise _InputError(f"The code is too large (over {MAX_TOTAL_BYTES // 1000} KB in total). "
                              "Analyse fewer or smaller files per call.")
        if path in sources:
            notes.append(f"{path} was given twice; the last copy was used.")
        sources[path] = source
    if not sources:
        raise _InputError("None of the given files is a Python file (.py, .pyi or .pyw).")
    return sources, notes


def _parse_sources(sources: Dict[str, str]) -> Tuple[Dict[str, ast.Module], List[Dict[str, Any]]]:
    trees: Dict[str, ast.Module] = {}
    errors: List[Dict[str, Any]] = []
    for path, source in sources.items():
        try:
            with warnings.catch_warnings():
                warnings.simplefilter("ignore")
                trees[path] = ast.parse(source, filename=path)
        except SyntaxError as exc:
            errors.append({"file": path, "line": exc.lineno, "column": exc.offset, "message": exc.msg,
                           "text": clip((exc.text or "").strip(), 120)})
        except (ValueError, RecursionError, MemoryError) as exc:
            errors.append({"file": path, "line": None, "column": None,
                           "message": clip(f"{type(exc).__name__}: {exc}", 200)})
    return trees, errors


def _prepare(code: Any, files: Any) -> Tuple[Dict[str, str], Dict[str, ast.Module], List[Dict[str, Any]], List[str]]:
    sources, notes = _load_sources(code, files)
    trees, errors = _parse_sources(sources)
    if not trees:
        raise _InputError("No file could be parsed as Python; fix the syntax errors listed in 'syntax_errors'.")
    return sources, trees, errors, notes


def _fit(result: Dict[str, Any], paths: List[Tuple[str, ...]], limit: int = MAX_RESULT_CHARS) -> Dict[str, Any]:
    """Shorten the given lists in ``result`` (largest first) until its JSON is about ``limit`` characters."""
    def size(value: Any) -> int:
        return len(json.dumps(value, default=str))

    original: Dict[Tuple[str, ...], int] = {}
    for _ in range(200):
        if size(result) <= limit:
            break
        best: Optional[Tuple[Dict[str, Any], Tuple[str, ...], int]] = None
        for path in paths:
            holder: Any = result
            for key in path[:-1]:
                holder = holder.get(key) if isinstance(holder, dict) else None
            items = holder.get(path[-1]) if isinstance(holder, dict) else None
            if isinstance(items, list) and len(items) > 1:
                weight = size(items)
                if best is None or weight > best[2]:
                    best = (holder, path, weight)
        if best is None:
            break
        holder, path, _ = best
        items = holder[path[-1]]
        original.setdefault(path, len(items))
        holder[path[-1]] = items[: max(1, (len(items) * 2) // 3)]
    if original:
        notes = result.setdefault("notes", [])
        for path, count in original.items():
            holder = result
            for key in path[:-1]:
                holder = holder[key]
            notes.append(f"'{'.'.join(path)}' shortened to {len(holder[path[-1]])} of {count} entries to keep "
                         "the result small; analyse fewer files or raise the filters to see the rest.")
    return result


def _decorator_names(node: ast.AST) -> Set[str]:
    names: Set[str] = set()
    for decorator in getattr(node, "decorator_list", []):
        target = decorator.func if isinstance(decorator, ast.Call) else decorator
        if isinstance(target, ast.Name):
            names.add(target.id)
        elif isinstance(target, ast.Attribute):
            names.add(target.attr)
    return names


def _direct_defs(statements: List[ast.stmt]) -> List[ast.AST]:
    """Functions and classes defined in ``statements``, also inside if/try/with/for blocks, but not nested defs."""
    found: List[ast.AST] = []
    stack: List[ast.AST] = list(reversed(statements))
    while stack:
        node = stack.pop()
        if isinstance(node, _SCOPES):
            found.append(node)
            continue
        if isinstance(node, ast.stmt):
            children = [c for c in ast.iter_child_nodes(node) if isinstance(c, (ast.stmt, ast.excepthandler))
                        or type(c).__name__ == "match_case"]
            expanded: List[ast.AST] = []
            for child in children:
                if isinstance(child, ast.stmt):
                    expanded.append(child)
                else:
                    expanded.extend(getattr(child, "body", []))
            stack.extend(reversed(expanded))
    found.sort(key=lambda n: (n.lineno, n.col_offset))
    return found


def _walk_defs(tree: ast.Module) -> Iterator[Tuple[ast.AST, str, str, Optional[ast.ClassDef], List[ast.AST]]]:
    """(node, qualified name, kind, enclosing class for methods, ancestor defs) for every def/class, in order."""
    stack: List[Tuple[ast.AST, str, ast.AST, List[ast.AST]]] = [
        (node, "", tree, []) for node in reversed(_direct_defs(tree.body))]
    while stack:
        node, prefix, parent, ancestors = stack.pop()
        name = getattr(node, "name", "?")
        qualname = f"{prefix}.{name}" if prefix else name
        is_async = isinstance(node, ast.AsyncFunctionDef)
        if isinstance(node, ast.ClassDef):
            kind = "nested class" if isinstance(parent, _DEFS) else "class"
        elif isinstance(parent, ast.ClassDef):
            kind = "async method" if is_async else "method"
        elif isinstance(parent, _DEFS):
            kind = "nested async function" if is_async else "nested function"
        else:
            kind = "async function" if is_async else "function"
        owner = parent if isinstance(parent, ast.ClassDef) and not isinstance(node, ast.ClassDef) else None
        yield node, qualname, kind, owner, ancestors
        children = _direct_defs(node.body)
        stack.extend((child, qualname, node, ancestors + [node]) for child in reversed(children))


def _signature_params(node: ast.AST, is_method: bool) -> List[Tuple[str, Optional[ast.expr], str]]:
    """(name, annotation, kind) of each parameter; the implicit self/cls of a method is left out."""
    args: ast.arguments = node.args  # type: ignore[attr-defined]
    positional = list(getattr(args, "posonlyargs", [])) + list(args.args)
    decorators = _decorator_names(node)
    if is_method and positional and "staticmethod" not in decorators:
        positional = positional[1:]
    params = [(a.arg, a.annotation, "positional") for a in positional]
    if args.vararg:
        params.append((args.vararg.arg, args.vararg.annotation, "*args"))
    params.extend((a.arg, a.annotation, "keyword-only") for a in args.kwonlyargs)
    if args.kwarg:
        params.append((args.kwarg.arg, args.kwarg.annotation, "**kwargs"))
    return params


def _walk_body(node: ast.AST) -> Iterator[ast.AST]:
    """Every node in a function's body, not descending into nested functions or classes (lambdas included)."""
    stack: List[ast.AST] = [s for s in reversed(getattr(node, "body", [])) if not isinstance(s, _SCOPES)]
    while stack:
        current = stack.pop()
        yield current
        stack.extend(c for c in ast.iter_child_nodes(current) if not isinstance(c, _SCOPES))


# --------------------------------------------------------------------------- #
# Complexity
# --------------------------------------------------------------------------- #
GRADES = [(5, "A"), (10, "B"), (20, "C"), (30, "D"), (40, "E")]
GRADE_MEANING = {"A": "1-5 simple", "B": "6-10 well structured", "C": "11-20 complex", "D": "21-30 more than complex",
                 "E": "31-40 alarming", "F": "41+ error-prone, unstable"}


def _grade(complexity: float) -> str:
    for bound, letter in GRADES:
        if complexity <= bound:
            return letter
    return "F"


def _decisions(nodes: Iterator[ast.AST]) -> Tuple[int, Counter, int]:
    """Decision points (McCabe, counted like radon), a breakdown by construct, and the number of returns."""
    total = 0
    breakdown: Counter = Counter()
    returns = 0
    for node in nodes:
        if isinstance(node, ast.If):
            total += 1
            breakdown["if/elif"] += 1
        elif isinstance(node, ast.IfExp):
            total += 1
            breakdown["ternary"] += 1
        elif isinstance(node, (ast.For, ast.AsyncFor, ast.While)):
            total += 1 + bool(node.orelse)
            breakdown["loop"] += 1 + bool(node.orelse)
        elif _TRY_TYPES and isinstance(node, _TRY_TYPES):
            total += len(node.handlers) + bool(node.orelse)
            breakdown["except"] += len(node.handlers) + bool(node.orelse)
        elif isinstance(node, (ast.With, ast.AsyncWith)):
            total += 1
            breakdown["with"] += 1
        elif isinstance(node, ast.Assert):
            total += 1
            breakdown["assert"] += 1
        elif isinstance(node, ast.BoolOp):
            total += len(node.values) - 1
            breakdown["boolean operator"] += len(node.values) - 1
        elif isinstance(node, ast.comprehension):
            total += 1 + len(node.ifs)
            breakdown["comprehension"] += 1 + len(node.ifs)
        elif _MATCH is not None and isinstance(node, _MATCH):
            wildcard = sum(1 for case in node.cases
                           if type(case.pattern).__name__ == "MatchAs" and getattr(case.pattern, "pattern", 1) is None
                           and case.guard is None)
            count = max(0, len(node.cases) - wildcard)
            total += count
            breakdown["match case"] += count
        elif isinstance(node, ast.Return):
            returns += 1
    return total, breakdown, returns


def _is_elif(parent: ast.If, child: ast.AST) -> bool:
    return isinstance(child, ast.If) and child.col_offset == parent.col_offset and child.lineno > parent.lineno


def _max_nesting(statements: List[ast.stmt]) -> int:
    """Deepest nesting of compound statements (if/for/while/with/try/match); an elif does not add a level."""
    best = 0
    stack: List[Tuple[ast.AST, int]] = [(s, 0) for s in statements]
    while stack:
        node, depth = stack.pop()
        if isinstance(node, _SCOPES) or not isinstance(node, _BLOCKS):
            continue
        inner = depth + 1
        best = max(best, inner)
        if isinstance(node, ast.If):
            stack.extend((s, inner) for s in node.body)
            if len(node.orelse) == 1 and _is_elif(node, node.orelse[0]):
                stack.append((node.orelse[0], depth))
            else:
                stack.extend((s, inner) for s in node.orelse)
            continue
        for field in ("body", "orelse", "finalbody"):
            stack.extend((s, inner) for s in getattr(node, field, []) or [])
        for handler in getattr(node, "handlers", []) or []:
            stack.extend((s, inner) for s in handler.body)
        for case in getattr(node, "cases", []) or []:
            stack.extend((s, inner) for s in case.body)
    return best


def _module_level_nodes(tree: ast.Module) -> Iterator[ast.AST]:
    stack: List[ast.AST] = [s for s in reversed(tree.body) if not isinstance(s, _SCOPES)]
    while stack:
        current = stack.pop()
        yield current
        stack.extend(c for c in ast.iter_child_nodes(current) if not isinstance(c, _SCOPES))


def _function_flags(entry: Dict[str, Any]) -> List[str]:
    flags: List[str] = []
    if entry["complexity"] > 10:
        flags.append(f"high complexity ({entry['complexity']}, grade {entry['grade']})")
    if entry["nesting"] >= 4:
        flags.append(f"deep nesting ({entry['nesting']} levels)")
    if entry["lines"] > 60:
        flags.append(f"long ({entry['lines']} lines)")
    if entry["params"] > 6:
        flags.append(f"many parameters ({entry['params']})")
    if entry["returns"] > 5:
        flags.append(f"many returns ({entry['returns']})")
    return flags


def _hints(entry: Dict[str, Any], breakdown: Counter) -> List[str]:
    hints: List[str] = []
    if breakdown["if/elif"] >= 5 or breakdown["match case"] >= 6:
        hints.append("Replace long if/elif or match chains with a dict that maps keys to handlers (dispatch "
                     "table) or with polymorphism.")
    if entry["nesting"] >= 3:
        hints.append(f"Flatten the {entry['nesting']} nesting levels with guard clauses (return/continue early) "
                     "and move inner blocks into helper functions.")
    if breakdown["boolean operator"] >= 3:
        hints.append("Name the compound conditions: move long and/or expressions into well-named variables or "
                     "predicate functions.")
    if breakdown["loop"] >= 3:
        hints.append("Extract loop bodies into functions, or use comprehensions, any()/all() or itertools.")
    if breakdown["except"] >= 3:
        hints.append("Consolidate exception handling: catch at one level, use a context manager, or group "
                     "exception types in one except clause.")
    if breakdown["comprehension"] + breakdown["ternary"] >= 4:
        hints.append("Unpack dense comprehensions and conditional expressions into named steps or helpers.")
    if entry["lines"] > 50:
        hints.append(f"Split the {entry['lines']}-line body into smaller functions that each do one thing.")
    if entry["params"] > 5:
        hints.append(f"Group the {entry['params']} parameters into a dataclass or options object; make optional "
                     "ones keyword-only.")
    if entry["returns"] > 4:
        hints.append(f"{entry['returns']} return statements make the flow hard to follow; return from one place "
                     "or split the cases into separate functions.")
    if not hints and entry["complexity"] > 10:
        hints.append("Break the function into smaller steps; each extracted helper removes its branches from "
                     "this function's complexity.")
    return hints


class Python_Complexity_Tool(BaseTool):
    tool_category = "Software engineering"
    load_with_all = False

    def __init__(self) -> None:
        super().__init__(
            tool_name="Python_Complexity_Tool",
            tool_description=(
                "Measures how complex Python code is, per function and method (nested and async included), from "
                "pasted code or several files, without running it: McCabe cyclomatic complexity counted like "
                "radon (if/elif, loops and their else, except, with, assert, and/or, comprehensions, ternaries, "
                "match cases) with letter grades A-F, maximum nesting depth, length in lines, parameters and "
                "return statements. Sorts the worst first, flags them, and gives refactoring hints. For bugs and "
                "security issues use Static_Analysis_Tool; for docstrings use Docstring_Coverage_Tool."),
            tool_version="1.0.0",
            input_types={
                "code": "str - Python source code to analyse (optional if files is given).",
                "files": "dict - {filename: source} for several files, or that dict as a JSON string (optional).",
                "limit": "int - Maximum functions to list, most complex first (default 25, at most 100).",
                "min_complexity": "int - Only list functions with at least this complexity (default 1).",
                "sort_by": "str - 'complexity' (default), 'nesting', 'lines', 'params', 'returns' or 'line'.",
                "top": "int - How many of the worst functions get refactoring hints (default 5, at most 15).",
            },
            output_type=(
                "dict - {'summary': {'files', 'functions', 'average_complexity', 'average_grade', "
                "'total_complexity', 'max_complexity', 'grades': {A..F: count}, 'flagged'}, 'files': [{'file', "
                "'lines', 'functions', 'average_complexity', 'max_complexity', 'module_level_complexity'}], "
                "'functions': [{'name', 'kind', 'file', 'line', 'complexity', 'grade', 'nesting', 'lines', "
                "'params', 'returns', 'flags'}], 'refactoring_hints': [{'name', 'file', 'line', 'complexity', "
                "'grade', 'breakdown', 'hints'}], 'syntax_errors': [{'file', 'line', 'message'}]}; "
                "{'error': ...} on failure."),
            demo_commands=[
                {"command": 'execution = tool.execute(code="def grade(score):\\n    if score > 90:\\n        '
                            'return \'A\'\\n    elif score > 80:\\n        return \'B\'\\n    return \'C\'")',
                 "description": "Complexity of a pasted function."},
                {"command": 'execution = tool.execute(files={"app/models.py": "...", "app/views.py": "..."}, '
                            'min_complexity=6, top=3)',
                 "description": "Find the most complex functions across two files and get refactoring hints."},
            ],
            user_metadata={
                "limitation": (
                    "Python only, static: it parses with ast and never runs the code. Complexity follows radon's "
                    "rules (a lambda adds nothing by itself; nested functions are measured on their own and not "
                    "added to the enclosing function; match guards are not counted). Parameter counts leave out "
                    "self/cls. At most about 500 KB of code per call; files with syntax errors are reported and "
                    "skipped."),
                "best_practice": (
                    "Pass a whole module or package with files={...} to see which functions to refactor first; "
                    "use min_complexity=11 to list only grade C and worse. Pair with Static_Analysis_Tool for bugs "
                    "and Docstring_Coverage_Tool for documentation gaps."),
            },
        )

    def execute(self, code: str = "", files: Any = None, limit: int = 25, min_complexity: int = 1,
                sort_by: str = "complexity", top: int = 5) -> Dict[str, Any]:
        limit = _as_int(limit, 25, 1, 100)
        min_complexity = _as_int(min_complexity, 1, 1, 1000)
        top = _as_int(top, 5, 0, 15)
        sort_key = (sort_by or "complexity").strip().lower().replace("length", "lines").replace("parameters",
                                                                                                  "params")
        if sort_key not in ("complexity", "nesting", "lines", "params", "returns", "line", "name"):
            return error_result(f"Unknown sort_by '{sort_by}'. Use complexity, nesting, lines, params, returns or "
                                "line.")
        try:
            sources, trees, errors, notes = _prepare(code, files)
        except _InputError as exc:
            return error_result(str(exc), **({"syntax_errors": _parse_sources(_safe_sources(code, files))[1]}
                                              if "syntax errors" in str(exc) else {}))
        try:
            return self._analyse(sources, trees, errors, notes, limit, min_complexity, sort_key, top)
        except RecursionError:
            return error_result("The code is nested too deeply to analyse.")

    def _analyse(self, sources: Dict[str, str], trees: Dict[str, ast.Module], errors: List[Dict[str, Any]],
                 notes: List[str], limit: int, min_complexity: int, sort_key: str, top: int) -> Dict[str, Any]:
        functions: List[Dict[str, Any]] = []
        breakdowns: Dict[int, Counter] = {}
        file_rows: List[Dict[str, Any]] = []
        for path, tree in trees.items():
            source = sources[path]
            per_file: List[int] = []
            for node, qualname, kind, owner, _ in _walk_defs(tree):
                if isinstance(node, ast.ClassDef):
                    continue
                decisions, breakdown, returns = _decisions(_walk_body(node))
                complexity = 1 + decisions
                entry = {
                    "name": qualname, "kind": kind, "file": path, "line": node.lineno,
                    "complexity": complexity, "grade": _grade(complexity),
                    "nesting": _max_nesting(node.body),
                    "lines": (getattr(node, "end_lineno", None) or node.lineno) - node.lineno + 1,
                    "params": len(_signature_params(node, owner is not None)),
                    "returns": returns,
                }
                entry["flags"] = _function_flags(entry)
                breakdowns[id(entry)] = breakdown
                functions.append(entry)
                per_file.append(complexity)
            module_decisions = _decisions(_module_level_nodes(tree))[0]
            file_rows.append({
                "file": path,
                "lines": source.count("\n") + (0 if source.endswith("\n") or not source else 1),
                "code_lines": sum(1 for line in source.splitlines()
                                  if line.strip() and not line.strip().startswith("#")),
                "functions": len(per_file),
                "average_complexity": round(sum(per_file) / len(per_file), 2) if per_file else 0,
                "max_complexity": max(per_file) if per_file else 0,
                "module_level_complexity": 1 + module_decisions,
            })

        total = sum(f["complexity"] for f in functions)
        average = round(total / len(functions), 2) if functions else 0.0
        grades = Counter(f["grade"] for f in functions)
        ranked = sorted(functions, key=lambda f: (-f["complexity"], -f["nesting"], -f["lines"], f["file"], f["line"]))
        worst = ranked[0] if ranked else None
        summary: Dict[str, Any] = {
            "files": len(trees),
            "functions": len(functions),
            "average_complexity": average,
            "average_grade": _grade(average) if functions else None,
            "total_complexity": total,
            "max_complexity": worst["complexity"] if worst else 0,
            "most_complex": f"{worst['name']} ({worst['file']}:{worst['line']})" if worst else None,
            "grades": {letter: grades.get(letter, 0) for letter in "ABCDEF"},
            "grade_scale": GRADE_MEANING,
            "flagged": sum(1 for f in functions if f["flags"]),
        }
        if not functions:
            notes.append("No functions or methods were found; see module_level_complexity per file.")

        listed = [f for f in functions if f["complexity"] >= min_complexity]
        if sort_key == "line":
            listed.sort(key=lambda f: (f["file"], f["line"]))
        elif sort_key == "name":
            listed.sort(key=lambda f: (f["name"], f["file"]))
        elif sort_key == "complexity":
            listed.sort(key=lambda f: (-f["complexity"], -f["nesting"], -f["lines"], f["file"], f["line"]))
        else:
            listed.sort(key=lambda f: (-f[sort_key], -f["complexity"], f["file"], f["line"]))
        if len(listed) > limit:
            notes.append(f"Listed {limit} of {len(listed)} functions; raise limit or min_complexity to see others.")

        hints: List[Dict[str, Any]] = []
        for entry in ranked[:top]:
            if entry["complexity"] <= 5 and not entry["flags"]:
                continue
            breakdown = breakdowns[id(entry)]
            hints.append({
                "name": entry["name"], "file": entry["file"], "line": entry["line"],
                "complexity": entry["complexity"], "grade": entry["grade"],
                "breakdown": {k: v for k, v in breakdown.most_common() if v},
                "hints": _hints(entry, breakdown),
            })

        result: Dict[str, Any] = {
            "summary": summary,
            "files": file_rows,
            "functions": [{k: v for k, v in f.items() if v or k in ("returns", "nesting")} for f in listed[:limit]],
            "refactoring_hints": hints,
        }
        if errors:
            result["syntax_errors"] = errors
        if notes:
            result["notes"] = notes
        return _fit(result, [("functions",), ("files",), ("refactoring_hints",), ("syntax_errors",)])


def _safe_sources(code: Any, files: Any) -> Dict[str, str]:
    try:
        return _load_sources(code, files)[0]
    except _InputError:
        return {}


# --------------------------------------------------------------------------- #
# Docstrings
# --------------------------------------------------------------------------- #
_NUMPY_HEADER = re.compile(
    r"^[ \t]*(Parameters|Other Parameters|Returns|Yields|Receives|Raises|Warns|Attributes|Methods|Examples|"
    r"Notes|See Also|References|Warnings)[ \t]*\n[ \t]*-{3,}[ \t]*$", re.MULTILINE)
_REST_FIELD = re.compile(
    r"^[ \t]*:(param|parameter|arg|argument|key|keyword|type|returns?|rtype|raises?|except|exception|ivar|cvar|"
    r"var|vartype|yields?|ytype)\b[^:\n]*:", re.MULTILINE)
_GOOGLE_HEADER = re.compile(
    r"^[ \t]*(Args|Arguments|Parameters|Params|Keyword Args|Keyword Arguments|Other Parameters|Returns|Return|"
    r"Yields|Yield|Raises|Attributes|Example|Examples|Note|Notes|Todo|Warning|Warnings|See Also|References|"
    r"Methods)[ \t]*:[ \t]*$", re.MULTILINE)
_EPYTEXT_FIELD = re.compile(r"^[ \t]*@(param|type|return|rtype|raise|keyword|ivar)\b", re.MULTILINE)
_GOOGLE_PARAM_SECTIONS = ("args", "arguments", "parameters", "params")
_REST_PARAM = re.compile(
    r"^[ \t]*:(?:param|parameter|arg|argument)[ \t]+(?:[^:\n]*?[ \t])?(\*{0,2}[A-Za-z_]\w*)[ \t]*:", re.MULTILINE)
_EPY_PARAM = re.compile(r"^[ \t]*@param[ \t]+(\*{0,2}[A-Za-z_]\w*)[ \t]*:", re.MULTILINE)
_REST_RETURNS = re.compile(r"^[ \t]*:(returns?|rtype)\b", re.MULTILINE)
_GOOGLE_ENTRY = re.compile(r"^(\*{0,2}[A-Za-z_]\w*)[ \t]*(\([^)\n]*\))?[ \t]*:")
_NUMPY_ENTRY = re.compile(r"^(\*{0,2}[A-Za-z_]\w*(?:[ \t]*,[ \t]*\*{0,2}[A-Za-z_]\w*)*)[ \t]*(?::.*)?$")
MAX_DOCSTRING_SCAN = 20_000


def _indent(line: str) -> int:
    return len(line) - len(line.lstrip())


def _docstring_style(doc: str) -> str:
    doc = doc[:MAX_DOCSTRING_SCAN]
    found = []
    if _NUMPY_HEADER.search(doc):
        found.append("numpy")
    if _REST_FIELD.search(doc):
        found.append("rest")
    if _GOOGLE_HEADER.search(doc) and "numpy" not in found:
        found.append("google")
    if _EPYTEXT_FIELD.search(doc):
        found.append("epytext")
    if not found:
        return "plain"
    return found[0] if len(found) == 1 else "mixed"


def _google_params(doc: str) -> Optional[List[str]]:
    lines = doc.splitlines()
    names: Optional[List[str]] = None
    index = 0
    while index < len(lines):
        line = lines[index]
        header = line.strip().rstrip(":").strip().lower()
        if line.strip().endswith(":") and header in _GOOGLE_PARAM_SECTIONS:
            base = _indent(line)
            names = names if names is not None else []
            entry_indent: Optional[int] = None
            index += 1
            while index < len(lines):
                current = lines[index]
                if current.strip():
                    if _indent(current) <= base:
                        break
                    if entry_indent is None:
                        entry_indent = _indent(current)
                    if _indent(current) == entry_indent:
                        match = _GOOGLE_ENTRY.match(current.strip())
                        if match:
                            names.append(match.group(1))
                index += 1
            continue
        index += 1
    return names


def _numpy_params(doc: str) -> Optional[List[str]]:
    lines = doc.splitlines()
    names: Optional[List[str]] = None
    index = 0
    while index < len(lines) - 1:
        if lines[index].strip() == "Parameters" and re.fullmatch(r"[ \t]*-{3,}[ \t]*", lines[index + 1]):
            base = _indent(lines[index])
            names = names if names is not None else []
            index += 2
            while index < len(lines):
                current = lines[index]
                if index + 1 < len(lines) and current.strip() and \
                        re.fullmatch(r"[ \t]*-{3,}[ \t]*", lines[index + 1]):
                    break  # the next section's header
                if current.strip() and _indent(current) == base:
                    match = _NUMPY_ENTRY.match(current.strip())
                    if match:
                        names.extend(part.strip() for part in match.group(1).split(","))
                index += 1
            continue
        index += 1
    return names


def _documented_params(doc: str, style: str) -> Optional[List[str]]:
    """Parameter names a docstring documents, or None when it has no parameter section."""
    doc = doc[:MAX_DOCSTRING_SCAN]
    found: Optional[List[str]] = None
    if style in ("numpy", "mixed"):
        found = _numpy_params(doc)
    if style in ("rest", "mixed"):
        rest = _REST_PARAM.findall(doc)
        if rest:
            found = (found or []) + rest
    if style in ("epytext", "mixed"):
        epy = _EPY_PARAM.findall(doc)
        if epy:
            found = (found or []) + epy
    if style in ("google", "mixed"):
        google = _google_params(doc)
        if google is not None:
            found = (found or []) + google
    return found


def _documents_returns(doc: str, style: str) -> bool:
    doc = doc[:MAX_DOCSTRING_SCAN]
    if style in ("numpy", "mixed") and re.search(r"^[ \t]*Returns[ \t]*\n[ \t]*-{3,}", doc, re.MULTILINE):
        return True
    if style in ("rest", "mixed") and _REST_RETURNS.search(doc):
        return True
    if style in ("epytext", "mixed") and re.search(r"^[ \t]*@(return|rtype)\b", doc, re.MULTILINE):
        return True
    return style in ("google", "mixed") and bool(re.search(r"^[ \t]*Returns?[ \t]*:", doc, re.MULTILINE))


def _returns_value(node: ast.AST) -> Tuple[bool, bool]:
    """(returns a value, is a generator) for a function body, ignoring nested defs and lambdas."""
    value = generator = False
    for child in _walk_body(node):
        if isinstance(child, ast.Return) and child.value is not None and \
                not (isinstance(child.value, ast.Constant) and child.value.value is None):
            value = True
        elif isinstance(child, (ast.Yield, ast.YieldFrom)):
            generator = True
    return value, generator


def _is_stub(node: ast.AST) -> bool:
    """A body that only has a docstring, pass, ..., or raise NotImplementedError (abstract or protocol methods)."""
    body = list(getattr(node, "body", []))
    if body and isinstance(body[0], ast.Expr) and isinstance(body[0].value, ast.Constant) and \
            isinstance(body[0].value.value, str):
        body = body[1:]
    for statement in body:
        if isinstance(statement, ast.Pass):
            continue
        if isinstance(statement, ast.Expr) and isinstance(statement.value, ast.Constant) and \
                statement.value.value is Ellipsis:
            continue
        if isinstance(statement, ast.Raise):
            continue
        return False
    return True


def _is_test_file(path: str) -> bool:
    base = posixpath.basename(path)
    parts = path.split("/")[:-1]
    return base.startswith("test_") or base.endswith(("_test.py", "_tests.py")) or base == "conftest.py" or \
        any(p in ("tests", "test", "testing") for p in parts)


def _is_dunder(name: str) -> bool:
    return len(name) > 4 and name.startswith("__") and name.endswith("__")


def _is_private(name: str) -> bool:
    return name.startswith("_") and not _is_dunder(name)


def _percent(done: int, total: int) -> Optional[float]:
    return round(100.0 * done / total, 1) if total else None


def _only_comments(source: str) -> bool:
    return all(not line.strip() or line.strip().startswith("#") for line in source.splitlines())


class Docstring_Coverage_Tool(BaseTool):
    tool_category = "Software engineering"
    load_with_all = False

    def __init__(self) -> None:
        super().__init__(
            tool_name="Docstring_Coverage_Tool",
            tool_description=(
                "Checks Python documentation quality without running the code: the percentage of modules, "
                "classes, functions and methods that have docstrings (like interrogate), what is missing with line "
                "numbers, parameters and returns without type annotations, the docstring style used (Google, "
                "NumPy, reST/Sphinx, Epytext or plain) with functions that use another style, and docstrings that "
                "document parameters missing from the signature (or miss real ones). For complexity use "
                "Python_Complexity_Tool; for bugs use Static_Analysis_Tool."),
            tool_version="1.0.0",
            input_types={
                "code": "str - Python source code to check (optional if files is given).",
                "files": "dict - {filename: source} for several files, or that dict as a JSON string (optional).",
                "skip_private": "bool - Leave out _private names and everything inside them (default False).",
                "skip_dunder": "bool - Leave out dunder methods such as __init__ and __repr__ (default True).",
                "skip_tests": "bool - Leave out test files (test_*.py, *_test.py, tests/), test_* functions and "
                              "Test* classes (default False).",
                "skip_nested": "bool - Leave out functions and classes defined inside functions (default False).",
                "limit": "int - Maximum entries per list in the result (default 30, at most 100).",
            },
            output_type=(
                "dict - {'summary': {'overall_percent', 'documented', 'total', 'files', 'dominant_style'}, "
                "'coverage': {'modules'|'classes'|'functions'|'methods': {'documented', 'total', 'percent'}}, "
                "'missing_docstrings': [{'file', 'line', 'kind', 'name'}], 'type_annotations': {'parameters': "
                "{...}, 'returns': {...}, 'missing': [{'file', 'line', 'name', 'params', 'return'}]}, "
                "'docstring_styles': {'counts', 'dominant', 'other_style': [...]}, 'docstring_issues': [{'file', "
                "'line', 'name', 'documented_not_in_signature', 'undocumented_params', 'returns'}], "
                "'syntax_errors': [...]}; {'error': ...} on failure."),
            demo_commands=[
                {"command": 'execution = tool.execute(code="def add(a, b):\\n    \\"\\"\\"Add numbers.\\n\\n    '
                            'Args:\\n        a: first\\n        c: second\\n    \\"\\"\\"\\n    return a + b")',
                 "description": "Coverage, style and a stale parameter name in a pasted function."},
                {"command": 'execution = tool.execute(files={"pkg/__init__.py": "...", "pkg/core.py": "..."}, '
                            'skip_private=True, skip_tests=True)',
                 "description": "Public-API docstring and annotation coverage of a package."},
            ],
            user_metadata={
                "limitation": (
                    "Static (ast only); docstrings are read as written, not rendered. Style detection uses section "
                    "headers and field markers, so short one-line docstrings count as 'plain'. The return "
                    "annotation of __init__ is not required, and implicit self/cls is not counted. Empty "
                    "__init__.py files are not counted as modules. @overload stubs are ignored."),
                "best_practice": (
                    "Use skip_private=True and skip_tests=True to measure the public API. Fix the "
                    "'docstring_issues' first: they are docs that are wrong, not only missing. Pair with "
                    "Python_Complexity_Tool to document the most complex functions first."),
            },
        )

    def execute(self, code: str = "", files: Any = None, skip_private: bool = False, skip_dunder: bool = True,
                skip_tests: bool = False, skip_nested: bool = False, limit: int = 30) -> Dict[str, Any]:
        options = {"skip_private": _as_bool(skip_private, False), "skip_dunder": _as_bool(skip_dunder, True),
                   "skip_tests": _as_bool(skip_tests, False), "skip_nested": _as_bool(skip_nested, False)}
        limit = _as_int(limit, 30, 1, 100)
        try:
            sources, trees, errors, notes = _prepare(code, files)
        except _InputError as exc:
            return error_result(str(exc), **({"syntax_errors": _parse_sources(_safe_sources(code, files))[1]}
                                              if "syntax errors" in str(exc) else {}))
        try:
            return self._analyse(sources, trees, errors, notes, options, limit)
        except RecursionError:
            return error_result("The code is nested too deeply to analyse.")

    def _skip(self, node: ast.AST, kind: str, path: str, options: Dict[str, bool]) -> bool:
        name = getattr(node, "name", "")
        if options["skip_private"] and _is_private(name):
            return True
        if options["skip_dunder"] and _is_dunder(name):
            return True
        if options["skip_nested"] and kind.startswith("nested"):
            return True
        if options["skip_tests"] and ((isinstance(node, _DEFS) and name.startswith("test")) or
                                      (isinstance(node, ast.ClassDef) and name.startswith("Test"))):
            return True
        return "overload" in _decorator_names(node)

    def _analyse(self, sources: Dict[str, str], trees: Dict[str, ast.Module], errors: List[Dict[str, Any]],
                 notes: List[str], options: Dict[str, bool], limit: int) -> Dict[str, Any]:
        counts = {kind: [0, 0] for kind in ("modules", "classes", "functions", "methods")}  # [documented, total]
        missing: List[Dict[str, Any]] = []
        per_file: List[Dict[str, Any]] = []
        params_total = params_annotated = returns_total = returns_annotated = 0
        missing_annotations: List[Dict[str, Any]] = []
        styles: Counter = Counter()
        styled: List[Dict[str, Any]] = []
        issues: List[Dict[str, Any]] = []
        skipped_tests = 0
        for path, tree in trees.items():
            if options["skip_tests"] and _is_test_file(path):
                skipped_tests += 1
                continue
            file_done = file_total = 0
            if not _only_comments(sources[path]):
                counts["modules"][1] += 1
                file_total += 1
                module_doc = ast.get_docstring(tree)
                if module_doc and module_doc.strip():
                    counts["modules"][0] += 1
                    file_done += 1
                    styles[_docstring_style(module_doc)] += 1
                else:
                    missing.append({"file": path, "line": 1, "kind": "module", "name": _module_name(path)})
            skipped: Set[int] = set()
            init_of: Dict[int, ast.AST] = {}
            for node, qualname, kind, owner, ancestors in _walk_defs(tree):
                if owner is not None and node.name == "__init__":
                    init_of[id(owner)] = node
                if any(id(a) in skipped for a in ancestors) or self._skip(node, kind, path, options):
                    skipped.add(id(node))
                    continue
                if isinstance(node, ast.ClassDef):
                    bucket = "classes"
                elif "method" in kind:
                    bucket = "methods"
                else:
                    bucket = "functions"
                counts[bucket][1] += 1
                file_total += 1
                doc = ast.get_docstring(node)
                if doc and doc.strip():
                    counts[bucket][0] += 1
                    file_done += 1
                    style = _docstring_style(doc)
                    styles[style] += 1
                    styled.append({"name": qualname, "file": path, "line": node.lineno, "style": style})
                    if isinstance(node, _DEFS):
                        issue = self._check_doc(node, doc, style, owner is not None)
                    else:
                        issue = None  # classes are checked against __init__ below
                    if issue:
                        issues.append({"name": qualname, "file": path, "line": node.lineno, **issue})
                else:
                    missing.append({"file": path, "line": node.lineno, "kind": kind, "name": qualname})
                if isinstance(node, _DEFS):
                    params = _signature_params(node, owner is not None)
                    bare = [name for name, annotation, _ in params if annotation is None]
                    params_total += len(params)
                    params_annotated += len(params) - len(bare)
                    needs_return = not (owner is not None and node.name == "__init__")
                    no_return = needs_return and node.returns is None
                    if needs_return:
                        returns_total += 1
                        returns_annotated += 0 if no_return else 1
                    if bare or no_return:
                        row: Dict[str, Any] = {"file": path, "line": node.lineno, "name": qualname}
                        if bare:
                            row["params"] = bare
                        if no_return:
                            row["return"] = True
                        missing_annotations.append(row)
            # Class docstrings that document constructor arguments are checked against __init__'s signature.
            for node, qualname, _kind, _owner, _ancestors in _walk_defs(tree):
                if not isinstance(node, ast.ClassDef) or id(node) in skipped or id(node) not in init_of:
                    continue
                class_doc = ast.get_docstring(node)
                init = init_of[id(node)]
                if not class_doc or (ast.get_docstring(init) and
                                     _documented_params(ast.get_docstring(init) or "", _docstring_style(
                                         ast.get_docstring(init) or "")) is not None):
                    continue
                issue = self._check_doc(init, class_doc, _docstring_style(class_doc), True, check_returns=False)
                if issue:
                    issues.append({"name": qualname, "file": path, "line": node.lineno,
                                   "against": "__init__", **issue})
            if file_total:
                per_file.append({"file": path, "documented": file_done, "total": file_total,
                                 "percent": _percent(file_done, file_total)})

        documented = sum(v[0] for v in counts.values())
        total = sum(v[1] for v in counts.values())
        structured = {k: v for k, v in styles.items() if k not in ("plain",)}
        dominant = max(sorted(structured), key=lambda k: structured[k]) if structured else ("plain" if styles else None)
        other_style = [s for s in styled if s["style"] not in ("plain", dominant)] if structured else []
        if skipped_tests:
            notes.append(f"Skipped {skipped_tests} test file(s).")
        missing.sort(key=lambda m: (m["file"], m["line"]))
        result: Dict[str, Any] = {
            "summary": {
                "overall_percent": _percent(documented, total), "documented": documented, "total": total,
                "files": len(trees), "dominant_style": dominant, "options": options,
            },
            "coverage": {kind: {"documented": v[0], "total": v[1], "percent": _percent(v[0], v[1])}
                         for kind, v in counts.items()},
            "missing_docstrings": missing[:limit],
            "type_annotations": {
                "parameters": {"annotated": params_annotated, "total": params_total,
                               "percent": _percent(params_annotated, params_total)},
                "returns": {"annotated": returns_annotated, "total": returns_total,
                            "percent": _percent(returns_annotated, returns_total)},
                "missing": missing_annotations[:limit],
            },
            "docstring_styles": {"counts": dict(styles.most_common()), "dominant": dominant,
                                 "other_style": other_style[:limit]},
            "docstring_issues": issues[:limit],
        }
        if len(per_file) > 1:
            result["per_file"] = sorted(per_file, key=lambda f: (f["percent"] or 0, f["file"]))[:limit]
        for label, items in (("missing docstrings", missing), ("functions missing annotations", missing_annotations),
                             ("docstrings in another style", other_style), ("docstring issues", issues)):
            if len(items) > limit:
                notes.append(f"Listed {limit} of {len(items)} {label}; raise limit to see more.")
        if total == 0:
            notes.append("Nothing to measure: no modules, classes or functions were left after the skip options.")
        if errors:
            result["syntax_errors"] = errors
        if notes:
            result["notes"] = notes
        return _fit(result, [("missing_docstrings",), ("type_annotations", "missing"),
                             ("docstring_styles", "other_style"), ("docstring_issues",), ("per_file",),
                             ("syntax_errors",)])

    @staticmethod
    def _check_doc(node: ast.AST, doc: str, style: str, is_method: bool,
                   check_returns: bool = True) -> Optional[Dict[str, Any]]:
        issue: Dict[str, Any] = {}
        params = _signature_params(node, is_method)
        signature = [name for name, _, _ in params]
        has_kwargs = any(kind == "**kwargs" for _, _, kind in params)
        documented = _documented_params(doc, style) if style != "plain" else None
        if documented is not None:
            names = [d.lstrip("*") for d in documented]
            stale = [n for n in dict.fromkeys(names) if n not in signature]
            undocumented = [n for n in signature if n not in names]
            if stale:
                issue["documented_not_in_signature"] = stale
                if has_kwargs:
                    issue["note"] = "the function takes **kwargs, so these may be keyword arguments"
            if undocumented and names:
                issue["undocumented_params"] = undocumented
            duplicates = [n for n, c in Counter(names).items() if c > 1]
            if duplicates:
                issue["documented_twice"] = duplicates
        if check_returns and style != "plain" and isinstance(node, _DEFS):
            returns_value, generator = _returns_value(node)
            documents = _documents_returns(doc, style)
            if documents and not returns_value and not generator and not _is_stub(node):
                issue["returns"] = "documents a return value but never returns one"
            elif returns_value and not documents and documented:
                issue["returns"] = "returns a value but the docstring has no Returns section"
        return issue or None


def _module_name(path: str) -> str:
    stem = re.sub(r"\.(py|pyi|pyw)$", "", path)
    if stem.startswith("src/"):
        stem = stem[4:]
    parts = [p for p in stem.split("/") if p]
    if parts and parts[-1] == "__init__":
        parts = parts[:-1] or ["__init__"]
    return ".".join(parts) or stem


# --------------------------------------------------------------------------- #
# Imports
# --------------------------------------------------------------------------- #
PYPI_NAMES = {
    "yaml": "PyYAML", "cv2": "opencv-python", "PIL": "Pillow", "sklearn": "scikit-learn",
    "skimage": "scikit-image", "bs4": "beautifulsoup4", "dateutil": "python-dateutil", "dotenv": "python-dotenv",
    "jwt": "PyJWT", "Crypto": "pycryptodome", "Cryptodome": "pycryptodomex", "OpenSSL": "pyOpenSSL",
    "serial": "pyserial", "usb": "pyusb", "magic": "python-magic", "docx": "python-docx", "pptx": "python-pptx",
    "attr": "attrs", "MySQLdb": "mysqlclient", "mysql": "mysql-connector-python", "pymysql": "PyMySQL",
    "psycopg2": "psycopg2-binary", "zmq": "pyzmq", "gi": "PyGObject", "wx": "wxPython", "win32api": "pywin32",
    "win32con": "pywin32", "win32com": "pywin32", "pythoncom": "pywin32", "pywintypes": "pywin32",
    "git": "GitPython", "github": "PyGithub", "slugify": "python-slugify", "multipart": "python-multipart",
    "jose": "python-jose", "ldap": "python-ldap", "fitz": "PyMuPDF", "socks": "PySocks", "nacl": "PyNaCl",
    "OpenGL": "PyOpenGL", "Bio": "biopython", "kafka": "kafka-python", "mpl_toolkits": "matplotlib",
    "pkg_resources": "setuptools", "jinja2": "Jinja2", "markdown": "Markdown", "telegram": "python-telegram-bot",
    "discord": "discord.py", "googleapiclient": "google-api-python-client", "grpc": "grpcio",
    "dns": "dnspython", "absl": "absl-py", "IPython": "ipython", "Levenshtein": "python-Levenshtein",
    "websocket": "websocket-client", "sentry_sdk": "sentry-sdk", "rest_framework": "djangorestframework",
    "django": "Django", "flask": "Flask", "flask_cors": "Flask-Cors", "flask_sqlalchemy": "Flask-SQLAlchemy",
    "sqlalchemy": "SQLAlchemy", "werkzeug": "Werkzeug", "speech_recognition": "SpeechRecognition",
    "Xlib": "python-xlib", "cairo": "pycairo", "pyaudio": "PyAudio", "ffmpeg": "ffmpeg-python",
    "snappy": "python-snappy", "memcache": "python-memcached", "faiss": "faiss-cpu", "ruamel": "ruamel.yaml",
    "pythonjsonlogger": "python-json-logger", "_pytest": "pytest", "xdist": "pytest-xdist",
    "lxml": "lxml", "typing_extensions": "typing-extensions", "tomli": "tomli", "toml": "toml",
}


def _pypi_name(module: str) -> Tuple[str, bool]:
    """(PyPI distribution name, whether it differs from the import name) for a third-party import."""
    parts = module.split(".")
    top = parts[0]
    if top == "google":
        if len(parts) > 1 and parts[1] == "protobuf":
            return "protobuf", True
        if len(parts) > 2 and parts[1] == "cloud":
            return f"google-cloud-{parts[2].replace('_', '-')}", True
        if len(parts) > 1 and parts[1] == "generativeai":
            return "google-generativeai", True
        return "google-* (namespace package: check which google distribution provides it)", True
    if top in PYPI_NAMES:
        return PYPI_NAMES[top], PYPI_NAMES[top].lower() != top.lower()
    return top, False


def _statement_text(node: ast.AST, alias: ast.alias) -> str:
    alias_part = f"{alias.name} as {alias.asname}" if alias.asname else alias.name
    if isinstance(node, ast.ImportFrom):
        return f"from {'.' * (node.level or 0)}{node.module or ''} import {alias_part}"
    return f"import {alias_part}"


def _is_type_checking(test: ast.expr) -> bool:
    return (isinstance(test, ast.Name) and test.id == "TYPE_CHECKING") or \
        (isinstance(test, ast.Attribute) and test.attr == "TYPE_CHECKING")


_IMPORT_ERRORS = {"ImportError", "ModuleNotFoundError", "Exception", "BaseException"}


def _catches_import_error(handler: ast.excepthandler) -> bool:
    kind = getattr(handler, "type", None)
    if kind is None:
        return True
    nodes = kind.elts if isinstance(kind, ast.Tuple) else [kind]
    return any((isinstance(n, ast.Name) and n.id in _IMPORT_ERRORS) or
               (isinstance(n, ast.Attribute) and n.attr in _IMPORT_ERRORS) for n in nodes)


def _collect_imports(tree: ast.Module) -> List[Dict[str, Any]]:
    """Every import statement with its context: inside a function (deferred), TYPE_CHECKING, or try/ImportError."""
    found: List[Dict[str, Any]] = []
    stack: List[Tuple[ast.AST, bool, bool, bool]] = [(tree, False, False, False)]
    while stack:
        node, in_function, type_checking, optional = stack.pop()
        if isinstance(node, (ast.Import, ast.ImportFrom)):
            found.append({"node": node, "deferred": in_function, "type_checking": type_checking,
                          "optional": optional})
            continue
        if isinstance(node, ast.If) and _is_type_checking(node.test):
            stack.extend((c, in_function, True, optional) for c in node.body)
            stack.extend((c, in_function, type_checking, optional) for c in node.orelse)
            continue
        if _TRY_TYPES and isinstance(node, _TRY_TYPES):
            guarded = any(_catches_import_error(h) for h in node.handlers)
            stack.extend((c, in_function, type_checking, optional or guarded) for c in node.body)
            for handler in node.handlers:
                stack.extend((c, in_function, type_checking, optional or guarded) for c in handler.body)
            for field in ("orelse", "finalbody"):
                stack.extend((c, in_function, type_checking, optional) for c in getattr(node, field, []))
            continue
        inside = in_function or isinstance(node, _DEFS + (ast.Lambda,))
        stack.extend((c, inside, type_checking, optional) for c in ast.iter_child_nodes(node)
                     if isinstance(c, (ast.stmt, ast.excepthandler)) or type(c).__name__ == "match_case")
    found.sort(key=lambda item: (item["node"].lineno, item["node"].col_offset))
    return found


def _names_in_annotation_strings(tree: ast.Module) -> Set[str]:
    names: Set[str] = set()
    annotations: List[ast.AST] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.arg) and node.annotation is not None:
            annotations.append(node.annotation)
        elif isinstance(node, _DEFS) and node.returns is not None:
            annotations.append(node.returns)
        elif isinstance(node, ast.AnnAssign):
            annotations.append(node.annotation)
    for annotation in annotations:
        for part in ast.walk(annotation):
            if isinstance(part, ast.Constant) and isinstance(part.value, str) and len(part.value) <= 500:
                try:
                    parsed = ast.parse(part.value.strip(), mode="eval")
                except (SyntaxError, ValueError, RecursionError):
                    continue
                names.update(n.id for n in ast.walk(parsed) if isinstance(n, ast.Name))
    return names


def _dunder_all(tree: ast.Module) -> Set[str]:
    names: Set[str] = set()
    for node in tree.body:
        value = None
        if isinstance(node, ast.Assign) and any(isinstance(t, ast.Name) and t.id == "__all__" for t in node.targets):
            value = node.value
        elif isinstance(node, (ast.AugAssign, ast.AnnAssign)) and isinstance(node.target, ast.Name) and \
                node.target.id == "__all__":
            value = node.value
        elif isinstance(node, ast.Expr) and isinstance(node.value, ast.Call) and \
                isinstance(node.value.func, ast.Attribute) and isinstance(node.value.func.value, ast.Name) and \
                node.value.func.value.id == "__all__" and node.value.args:
            value = node.value.args[0]
        if isinstance(value, (ast.List, ast.Tuple, ast.Set)):
            names.update(e.value for e in value.elts if isinstance(e, ast.Constant) and isinstance(e.value, str))
    return names


class _Resolver:
    """Maps import names to the given files, the way Python would find them from a few likely sys.path roots."""

    def __init__(self, paths: List[str]) -> None:
        self.paths = set(paths)
        self.dirs: Set[str] = set()
        for path in paths:
            parts = path.split("/")[:-1]
            for i in range(len(parts) + 1):
                self.dirs.add("/".join(parts[:i]))
        self.packages = {d for d in self.dirs if any((f"{d}/__init__{ext}" if d else f"__init__{ext}") in self.paths
                                                     for ext in (".py", ".pyi"))}
        # Any directory that is not itself a package may be a sys.path entry (the project root, src/, scripts/).
        self.roots = sorted((d for d in self.dirs if d not in self.packages), key=lambda d: (d.count("/"), d))

    def find(self, base: str) -> Optional[str]:
        """The file for module path ``base`` ('a/b' -> a/b.py or a/b/__init__.py), or 'dir/' for a namespace dir."""
        for candidate in (f"{base}.py", f"{base}.pyi", f"{base}/__init__.py", f"{base}/__init__.pyi"):
            if candidate in self.paths:
                return candidate
        if base in self.dirs and base:
            return base + "/"
        return None

    def roots_for(self, path: str, stdlib: bool) -> List[str]:
        own = posixpath.dirname(path)
        first = [own] if own not in self.packages else []
        if stdlib:  # a local file shadows the standard library only from the script's directory or the root
            return list(dict.fromkeys(first + ([""] if "" in self.dirs and "" not in self.packages else [])))
        return list(dict.fromkeys(first + self.roots))

    def absolute(self, path: str, module: str, stdlib: bool) -> Tuple[Optional[str], bool]:
        """(resolved file or namespace dir, fully resolved) for an absolute module name."""
        parts = module.split(".")
        for root in self.roots_for(path, stdlib):
            for size in range(len(parts), 0, -1):
                rel = "/".join(parts[:size])
                hit = self.find(f"{root}/{rel}" if root else rel)
                if hit:
                    return hit, size == len(parts)
        return None, False

    def relative(self, path: str, level: int, module: Optional[str]) -> Tuple[Optional[str], Optional[str]]:
        """(package directory the import is relative to, resolved file or None); dir None = beyond the top."""
        parts = path.split("/")[:-1]
        if level - 1 > len(parts):
            return None, None
        base_parts = parts[: len(parts) - (level - 1)]
        base = "/".join(base_parts)
        if module:
            target = "/".join(base_parts + module.split("."))
            return base, self.find(target)
        return base, self.find(base) if base else (
            "__init__.py" if "__init__.py" in self.paths else None)


def _tarjan(nodes: List[str], edges: Dict[str, Set[str]]) -> List[List[str]]:
    index: Dict[str, int] = {}
    low: Dict[str, int] = {}
    on_stack: Set[str] = set()
    stack: List[str] = []
    components: List[List[str]] = []
    counter = 0
    for start in nodes:
        if start in index:
            continue
        work: List[Tuple[str, Iterator[str]]] = [(start, iter(sorted(edges.get(start, ()))))]
        index[start] = low[start] = counter
        counter += 1
        stack.append(start)
        on_stack.add(start)
        while work:
            node, children = work[-1]
            advanced = False
            for child in children:
                if child not in index:
                    index[child] = low[child] = counter
                    counter += 1
                    stack.append(child)
                    on_stack.add(child)
                    work.append((child, iter(sorted(edges.get(child, ())))))
                    advanced = True
                    break
                if child in on_stack:
                    low[node] = min(low[node], index[child])
            if advanced:
                continue
            work.pop()
            if work:
                low[work[-1][0]] = min(low[work[-1][0]], low[node])
            if low[node] == index[node]:
                component = []
                while True:
                    member = stack.pop()
                    on_stack.discard(member)
                    component.append(member)
                    if member == node:
                        break
                components.append(sorted(component))
    return components


def _shortest_cycle(start: str, members: Set[str], edges: Dict[str, Set[str]]) -> Optional[List[str]]:
    parents: Dict[str, Optional[str]] = {start: None}
    queue = deque([start])
    while queue:
        node = queue.popleft()
        for child in sorted(edges.get(node, ())):
            if child not in members:
                continue
            if child == start:
                path = [node]
                while parents[path[-1]] is not None:
                    path.append(parents[path[-1]])  # type: ignore[arg-type]
                path.reverse()
                return path + [start]
            if child not in parents:
                parents[child] = node
                queue.append(child)
    return None


class Python_Import_Graph_Tool(BaseTool):
    tool_category = "Software engineering"
    load_with_all = False

    def __init__(self) -> None:
        super().__init__(
            tool_name="Python_Import_Graph_Tool",
            tool_description=(
                "Analyses the imports of Python code or of several files without running it: lists each file's "
                "imports as standard library, third-party or local (absolute and relative imports between the "
                "given files, packages via __init__.py), finds circular imports with the path of each cycle, "
                "finds unused imports (honoring __all__, 'as' aliases and string annotations), lists the "
                "third-party packages needed with their PyPI names (e.g. yaml -> PyYAML, cv2 -> opencv-python), "
                "and draws the local import graph as Mermaid 'graph LR' text. For package versions or "
                "vulnerabilities use Package_Intelligence_Tool."),
            tool_version="1.0.0",
            input_types={
                "code": "str - Python source code (optional if files is given).",
                "files": "dict - {path: source} for the files of a project, with their folders (e.g. "
                         "'pkg/__init__.py'), or that dict as a JSON string (optional).",
                "include_mermaid": "bool - Include the Mermaid graph of local imports (default True).",
            },
            output_type=(
                "dict - {'summary': {...}, 'files': [{'file', 'module', 'stdlib', 'third_party', 'local', "
                "'unresolved'}], 'third_party_packages': [{'import', 'pypi', 'files', 'optional'}], "
                "'requirements': [...], 'cycles': [{'path': [modules], 'lines': [...], 'import_time': bool}], "
                "'unused_imports': [{'file', 'line', 'name', 'statement'}], 'mermaid': 'graph LR ...', "
                "'syntax_errors': [...]}; {'error': ...} on failure."),
            demo_commands=[
                {"command": 'execution = tool.execute(code="import os\\nimport yaml\\nimport cv2\\n'
                            'from typing import List\\nprint(os.getcwd(), yaml)")',
                 "description": "Classify a snippet's imports, find the unused ones and the PyPI names to install."},
                {"command": 'execution = tool.execute(files={"pkg/__init__.py": "", "pkg/a.py": "from . import b'
                            '\\n", "pkg/b.py": "from pkg import a\\n"})',
                 "description": "Detect a circular import between two modules of a package and draw the graph."},
            ],
            user_metadata={
                "limitation": (
                    "Static (ast only): dynamic imports (importlib, __import__) and sys.path changes are not seen. "
                    "Imports that do not resolve to a given file and are not in the standard library are counted "
                    "as third-party, so a local module that was not provided looks third-party. Edges point to the "
                    "imported module only, not to its parent packages' __init__.py. Unused-import detection is "
                    "per file (not per scope) and does not know side-effect imports. PyPI names come from a small "
                    "mapping; other packages are assumed to share the import name."),
                "best_practice": (
                    "Pass all files of the package with their relative paths so local and relative imports "
                    "resolve. Cycles with import_time=False only involve imports inside functions or under "
                    "TYPE_CHECKING and are usually harmless. Check 'requirements' against requirements.txt or "
                    "pyproject.toml, and use Package_Intelligence_Tool for versions and vulnerabilities."),
            },
        )

    def execute(self, code: str = "", files: Any = None, include_mermaid: bool = True) -> Dict[str, Any]:
        include_mermaid = _as_bool(include_mermaid, True)
        try:
            sources, trees, errors, notes = _prepare(code, files)
        except _InputError as exc:
            return error_result(str(exc), **({"syntax_errors": _parse_sources(_safe_sources(code, files))[1]}
                                              if "syntax errors" in str(exc) else {}))
        try:
            return self._analyse(sources, trees, errors, notes, include_mermaid)
        except RecursionError:
            return error_result("The code is nested too deeply to analyse.")

    def _analyse(self, sources: Dict[str, str], trees: Dict[str, ast.Module], errors: List[Dict[str, Any]],
                 notes: List[str], include_mermaid: bool) -> Dict[str, Any]:
        resolver = _Resolver(list(sources))
        names = {path: _module_name(path) for path in sources}
        if len(set(names.values())) < len(names):  # e.g. a.py and a.pyi: keep labels unique
            names = {path: path for path in sources}
        edges: Dict[str, Dict[str, Dict[str, Any]]] = {}
        file_rows: List[Dict[str, Any]] = []
        third_party: Dict[str, Dict[str, Any]] = {}
        unused: List[Dict[str, Any]] = []
        stdlib_all: Set[str] = set()
        statements = 0
        shadowing: List[str] = []

        for path, tree in trees.items():
            row: Dict[str, Any] = {"file": path, "module": names[path], "stdlib": [], "third_party": [],
                                   "local": [], "unresolved": []}
            for item in _collect_imports(tree):
                node = item["node"]
                statements += 1
                deferred = item["deferred"] or item["type_checking"]
                targets: List[Tuple[str, Optional[str], str]] = []  # (kind, resolved file, module name)
                if isinstance(node, ast.ImportFrom) and node.level:
                    base, found = resolver.relative(path, node.level, node.module)
                    label = "." * node.level + (node.module or "")
                    if base is None:
                        row["unresolved"].append(f"{label} (beyond the top-level package)")
                        continue
                    resolved_any = False
                    if found and not found.endswith("/") and node.module:
                        targets.append(("local", found, label))
                        resolved_any = True
                    package_dir = "/".join(p for p in (base, (node.module or "").replace(".", "/")) if p)
                    for alias in node.names:
                        if alias.name == "*":
                            continue
                        sub = resolver.find(f"{package_dir}/{alias.name}" if package_dir else alias.name)
                        if sub and not sub.endswith("/"):
                            targets.append(("local", sub, f"{label}.{alias.name}".replace("..", ".")))
                            resolved_any = True
                    if not resolved_any and found and not found.endswith("/"):
                        targets.append(("local", found, label))
                        resolved_any = True
                    if not resolved_any:
                        if found:  # a namespace directory
                            targets.append(("local", None, label))
                        else:
                            row["unresolved"].append(label)
                else:
                    modules = [a.name for a in node.names] if isinstance(node, ast.Import) else [node.module or ""]
                    for module in modules:
                        top = module.split(".")[0]
                        stdlib = top in STDLIB_MODULES
                        hit, _ = resolver.absolute(path, module, stdlib)
                        submodules = 0
                        if hit and isinstance(node, ast.ImportFrom):
                            for alias in node.names:
                                rel = "/".join(module.split(".") + [alias.name])
                                for root in resolver.roots_for(path, stdlib):
                                    sub = resolver.find(f"{root}/{rel}" if root else rel)
                                    if sub and not sub.endswith("/"):
                                        targets.append(("local", sub, f"{module}.{alias.name}"))
                                        submodules += 1
                                        break
                        if hit:
                            if stdlib:
                                shadowing.append(f"{hit} shadows the standard library module '{top}' "
                                                 f"(imported in {path}).")
                            if not (isinstance(node, ast.ImportFrom) and submodules == len(node.names)):
                                targets.append(("local", None if hit.endswith("/") else hit, module))
                        elif stdlib:
                            targets.append(("stdlib", None, module))
                        else:
                            targets.append(("third_party", None, module))
                            if module and not item["type_checking"]:
                                info = third_party.setdefault(top, {"import": top, "files": [], "optional": True,
                                                                    "modules": set()})
                                if path not in info["files"]:
                                    info["files"].append(path)
                                info["optional"] = info["optional"] and item["optional"]
                                info["modules"].add(module)
                for kind, resolved, module in targets:
                    if kind == "local":
                        label = names.get(resolved, module) if resolved else module
                        if label not in row["local"]:
                            row["local"].append(label)
                        if resolved and resolved != path:
                            edge = edges.setdefault(path, {}).setdefault(resolved, {"line": node.lineno,
                                                                                   "deferred": True})
                            if not deferred and edge["deferred"]:
                                edge.update(line=node.lineno, deferred=False)
                    elif kind == "stdlib":
                        if module and module not in row["stdlib"]:
                            row["stdlib"].append(module)
                        stdlib_all.add(module.split(".")[0])
                    elif module not in row["third_party"]:
                        row["third_party"].append(module)
            unused.extend(self._unused(path, tree))
            file_rows.append({k: v for k, v in row.items() if v or k in ("file", "module")})

        # Circular imports among the given files.
        graph = {src: set(targets) for src, targets in edges.items()}
        cycles: List[Dict[str, Any]] = []
        seen: Set[Tuple[str, ...]] = set()
        in_cycle: Set[str] = set()
        for component in _tarjan(sorted(sources), graph):
            members = set(component)
            if len(component) == 1 and component[0] not in graph.get(component[0], set()):
                continue
            in_cycle.update(members)
            for start in component:
                path_nodes = _shortest_cycle(start, members, graph)
                if not path_nodes:
                    continue
                ring = path_nodes[:-1]
                pivot = ring.index(min(ring))
                canonical = tuple(ring[pivot:] + ring[:pivot])
                if canonical in seen:
                    continue
                seen.add(canonical)
                hops = [(path_nodes[i], path_nodes[i + 1]) for i in range(len(path_nodes) - 1)]
                cycles.append({
                    "path": [names[p] for p in path_nodes],
                    "lines": [f"{a}:{edges[a][b]['line']}" for a, b in hops],
                    "import_time": not any(edges[a][b]["deferred"] for a, b in hops),
                })
                if len(cycles) >= 20:
                    break
            if len(cycles) >= 20:
                notes.append("Showing the first 20 import cycles.")
                break
        cycles.sort(key=lambda c: (not c["import_time"], len(c["path"])))

        packages = []
        for top in sorted(third_party, key=str.lower):
            info = third_party[top]
            pypi, differs = _pypi_name(sorted(info["modules"])[0] if top == "google" else top)
            entry = {"import": top, "pypi": pypi, "files": info["files"][:10]}
            if differs:
                entry["name_differs"] = True
            if info["optional"]:
                entry["optional"] = True
            packages.append(entry)
        requirements = sorted({p["pypi"] for p in packages if not p["pypi"].startswith("google-*")}, key=str.lower)

        edge_count = sum(len(t) for t in edges.values())
        result: Dict[str, Any] = {
            "summary": {
                "files": len(trees), "import_statements": statements, "stdlib_modules": len(stdlib_all),
                "third_party_packages": len(packages), "local_edges": edge_count, "cycles": len(cycles),
                "import_time_cycles": sum(1 for c in cycles if c["import_time"]), "unused_imports": len(unused),
            },
            "files": file_rows,
            "third_party_packages": packages,
            "requirements": requirements,
            "cycles": cycles,
            "unused_imports": unused,
        }
        if packages:
            notes.append("Import names can differ from PyPI names (yaml -> PyYAML, cv2 -> opencv-python, PIL -> "
                         "Pillow, sklearn -> scikit-learn); names without a known mapping are assumed to match. "
                         "An unresolved import may also be a local module that was not provided.")
        if any(u.get("in_init") for u in unused):
            notes.append("Unused imports in __init__.py are often re-exports: list them in __all__ or write "
                         "'import x as x' to make that explicit.")
        notes.extend(dict.fromkeys(shadowing))
        if include_mermaid:
            result["mermaid"] = self._mermaid(sorted(trees), names, edges, in_cycle)
        if errors:
            result["syntax_errors"] = errors
        if notes:
            result["notes"] = notes
        return _fit(result, [("files",), ("unused_imports",), ("cycles",), ("third_party_packages",),
                             ("syntax_errors",)])

    @staticmethod
    def _unused(path: str, tree: ast.Module) -> List[Dict[str, Any]]:
        used = {n.id for n in ast.walk(tree) if isinstance(n, ast.Name) and not isinstance(n.ctx, ast.Store)}
        used |= _dunder_all(tree) | _names_in_annotation_strings(tree)
        in_init = posixpath.basename(path).startswith("__init__.")
        found: List[Dict[str, Any]] = []
        for node in ast.walk(tree):
            if not isinstance(node, (ast.Import, ast.ImportFrom)):
                continue
            if isinstance(node, ast.ImportFrom) and node.module == "__future__":
                continue
            for alias in node.names:
                if alias.name == "*":
                    continue
                if alias.asname and alias.asname == alias.name.split(".")[-1] and "." not in alias.name:
                    continue  # 'import x as x' / 'from m import x as x' is an explicit re-export
                binding = alias.asname or (alias.name.split(".")[0] if isinstance(node, ast.Import) else alias.name)
                if binding in used:
                    continue
                entry: Dict[str, Any] = {"file": path, "line": node.lineno, "name": binding,
                                         "statement": _statement_text(node, alias)}
                if in_init:
                    entry["in_init"] = True
                found.append(entry)
        found.sort(key=lambda e: e["line"])
        return found

    @staticmethod
    def _mermaid(paths: List[str], names: Dict[str, str], edges: Dict[str, Dict[str, Dict[str, Any]]],
                 in_cycle: Set[str]) -> str:
        connected = {p for p in edges} | {t for targets in edges.values() for t in targets}
        nodes = [p for p in paths if p in connected] + [p for p in paths if p not in connected]
        nodes = nodes[:80]
        ids = {p: f"n{i}" for i, p in enumerate(nodes)}
        lines = ["graph LR"]
        for p in nodes:
            label = names[p].replace('"', "'")
            lines.append(f'  {ids[p]}["{label}"]')
        count = 0
        for src in sorted(edges):
            for dst in sorted(edges[src]):
                if src in ids and dst in ids:
                    arrow = "-.->" if edges[src][dst]["deferred"] else "-->"
                    lines.append(f"  {ids[src]} {arrow} {ids[dst]}")
                    count += 1
                    if count >= 150:
                        break
            if count >= 150:
                lines.append("  %% more edges left out")
                break
        cycle_ids = [ids[p] for p in nodes if p in in_cycle]
        if cycle_ids:
            lines.append("  classDef cycle stroke:#d33,stroke-width:2px")
            lines.append(f"  class {','.join(cycle_ids)} cycle")
        if len(paths) > len(nodes):
            lines.append(f"  %% {len(paths) - len(nodes)} more files left out")
        return clip("\n".join(lines), 3000)
