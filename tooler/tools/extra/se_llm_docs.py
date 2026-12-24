"""LLM software-engineering writers that check their own output: API documentation, regular expressions, and code
translation.

* API_Docs_Writer_Tool: for Python, the routes, signatures, defaults, type hints and docstrings are extracted with
  ``ast`` first and given to the model; every documented endpoint or function is then checked against that
  extraction and dropped if it does not exist. Other languages get a best-effort regex extraction and are only flagged.
* Regex_Writer_Tool: the pattern is tested with Python's ``re`` against the examples (common JavaScript/PCRE/Java/Go
  syntax is translated first) and rewritten once if an example fails.
* Code_Translator_Tool: translates between 12 languages; Python output is checked with ``ast.parse``.

They use the solver's OpenAI model (no other service). Inputs are capped at 60,000 characters.
"""

from __future__ import annotations

import ast
import hashlib
import json
import os
import re
import time
import warnings
from typing import Any, Dict, List, Literal, Optional, Tuple

from pydantic import BaseModel, Field

from ..base import BaseTool, time_left
from ._common import ask_llm, clip, error_result

MAX_INPUT = 60_000
MAX_EXAMPLES = 40
MAX_EXAMPLE_LEN = 2_000
OUTPUT_LIMIT = 5_500


def _coerce_list(value: Any) -> List[str]:
    """A list from a list, a JSON list, lines, or a comma-separated string."""
    if value is None:
        return []
    if isinstance(value, (list, tuple, set)):
        return [str(v) for v in value if v is not None]
    text = str(value)
    if text.strip().startswith("["):
        try:
            parsed = json.loads(text)
            if isinstance(parsed, list):
                return [str(v) for v in parsed]
        except ValueError:
            pass
    if "\n" in text:
        return [line for line in text.split("\n") if line.strip()]
    return [part.strip() for part in text.split(",") if part.strip()]


def _strip_fences(code: str) -> str:
    match = re.match(r"^\s*```[\w+#.-]*\n(.*?)\n?```\s*$", code or "", re.S)
    return match.group(1) if match else (code or "").strip("\n")


def _save_long(tool: BaseTool, text: str, prefix: str, ext: str) -> str:
    name = f"{prefix}_{hashlib.sha1(text.encode('utf-8')).hexdigest()[:10]}.{ext}"
    path = os.path.join(tool.ensure_output_dir(), name)
    with open(path, "w", encoding="utf-8") as handle:
        handle.write(text)
    return path


# =========================================================================== #
# API_Docs_Writer_Tool
# =========================================================================== #
HTTP_METHODS = ("get", "post", "put", "delete", "patch", "options", "head")
VIEWSET_ACTIONS = {"list": ("GET", ""), "create": ("POST", ""), "retrieve": ("GET", "{pk}"),
                   "update": ("PUT", "{pk}"), "partial_update": ("PATCH", "{pk}"), "destroy": ("DELETE", "{pk}")}


def _unparse(node: Optional[ast.AST]) -> str:
    if node is None:
        return ""
    try:
        return ast.unparse(node)
    except Exception:  # pragma: no cover - ast.unparse handles all parsed nodes
        return ""


def _const_str(node: Optional[ast.AST]) -> Optional[str]:
    return node.value if isinstance(node, ast.Constant) and isinstance(node.value, str) else None


def _kw(call: ast.Call, *names: str) -> Optional[ast.AST]:
    for keyword in call.keywords:
        if keyword.arg in names:
            return keyword.value
    return None


def _methods(node: Optional[ast.AST], default: List[str]) -> List[str]:
    if isinstance(node, (ast.List, ast.Tuple, ast.Set)):
        found = [s.upper() for s in (_const_str(e) for e in node.elts) if s]
        return found or default
    return default


def _path_params(path: str) -> List[str]:
    return [a or b or c for a, b, c in re.findall(r"\{(\w+)[^}]*\}|<(?:\w+:)?(\w+)>|:(\w+)", path or "")]


def _norm_path(path: str) -> str:
    path = re.sub(r"^\^|\$$", "", (path or "").strip())
    path = re.sub(r"\(\?P<\w+>[^)]*\)|\{[^}/]*\}|<[^>/]*>|:\w+", "{}", path)
    return ("/" + path.strip("/")).lower()


def _join(prefix: str, path: str) -> str:
    if not prefix:
        return path if path.startswith("/") or not path else "/" + path
    return "/" + "/".join(p.strip("/") for p in (prefix, path) if p.strip("/"))


def _function_info(fn: Any, qualname: str) -> Dict[str, Any]:
    args = fn.args
    params: List[Dict[str, str]] = []
    positional = args.posonlyargs + args.args
    defaults = [None] * (len(positional) - len(args.defaults)) + list(args.defaults)
    entries = [(a, d, "") for a, d in zip(positional, defaults, strict=False)]
    if args.vararg:
        entries.append((args.vararg, None, "*"))
    entries += [(a, d, "") for a, d in zip(args.kwonlyargs, args.kw_defaults, strict=False)]
    if args.kwarg:
        entries.append((args.kwarg, None, "**"))
    for arg, default, star in entries:
        if arg.arg in ("self", "cls"):
            continue
        item = {"name": star + arg.arg, "annotation": _unparse(arg.annotation)}
        if default is not None:
            item["default"] = clip(_unparse(default), 120)
            call = default if isinstance(default, ast.Call) else None
            if call is not None:
                func = _unparse(call.func).split(".")[-1]
                if func in ("Query", "Path", "Body", "Header", "Cookie", "Form", "File", "Depends", "Security"):
                    item["location_hint"] = func.lower()
        params.append(item)
    signature = f"{qualname.split('.')[-1]}({', '.join(_param_text(p) for p in params)})"
    if fn.returns is not None:
        signature += f" -> {_unparse(fn.returns)}"
    raises, request_fields = set(), set()
    for node in ast.walk(fn):
        if isinstance(node, ast.Raise) and node.exc is not None:
            exc = node.exc
            if isinstance(exc, ast.Call):
                status = _kw(exc, "status_code") or (exc.args[0] if exc.args else None)
                name = _unparse(exc.func)
                raises.add(f"{name}({_unparse(status)})" if "HTTP" in name and status is not None else name)
            else:
                raises.add(_unparse(exc))
        elif isinstance(node, ast.Call):
            func = _unparse(node.func)
            if func.split(".")[-1] == "abort" and node.args:
                raises.add(f"abort({_unparse(node.args[0])})")
            if "request." in func and node.args and _const_str(node.args[0]):
                request_fields.add(_const_str(node.args[0]))
        elif isinstance(node, ast.Subscript) and "request." in _unparse(node.value) + "." \
                and _const_str(node.slice):
            request_fields.add(_const_str(node.slice))
    info: Dict[str, Any] = {"name": qualname, "line": fn.lineno, "signature": signature, "params": params,
                            "decorators": [clip(_unparse(d), 160) for d in fn.decorator_list],
                            "doc": clip(ast.get_docstring(fn) or "", 300)}
    if isinstance(fn, ast.AsyncFunctionDef):
        info["async"] = True
    if raises:
        info["raises"] = sorted(raises)[:10]
    if request_fields:
        info["request_fields"] = sorted(request_fields)[:20]
    return info


def _param_text(param: Dict[str, str]) -> str:
    text = param["name"] + (f": {param['annotation']}" if param.get("annotation") else "")
    return text + (f" = {param['default']}" if "default" in param else "")


def extract_python(code: str) -> Dict[str, Any]:
    """Functions, classes and HTTP routes of Python source (raises SyntaxError)."""
    tree = ast.parse(code)
    functions: List[Dict[str, Any]] = []
    classes: List[Dict[str, Any]] = []
    endpoints: List[Dict[str, Any]] = []
    prefixes: Dict[str, str] = {}
    url_map: Dict[str, str] = {}
    for node in ast.walk(tree):  # router prefixes and URL configuration
        if isinstance(node, ast.Assign) and isinstance(node.value, ast.Call) and len(node.targets) == 1:
            prefix = _const_str(_kw(node.value, "prefix", "url_prefix"))
            if prefix is not None:
                prefixes[_unparse(node.targets[0])] = prefix
        if not isinstance(node, ast.Call):
            continue
        func = _unparse(node.func)
        short = func.split(".")[-1]
        first = _const_str(node.args[0]) if node.args else None
        if short in ("include_router", "register_blueprint") and node.args:
            outer = _const_str(_kw(node, "prefix", "url_prefix"))
            if outer:
                name = _unparse(node.args[0])
                prefixes[name] = _join(outer, prefixes.get(name, ""))
        elif short in ("path", "re_path", "url") and first is not None and len(node.args) > 1:
            target = node.args[1]
            if isinstance(target, ast.Call):  # View.as_view()
                target = target.func.value if isinstance(target.func, ast.Attribute) else target.func
            url_map[_unparse(target).split(".")[-1]] = "/" + first.lstrip("^/").rstrip("$")
        elif short == "register" and first is not None and len(node.args) > 1:  # DRF router.register
            url_map[_unparse(node.args[1]).split(".")[-1]] = "/" + first.lstrip("^/").rstrip("/")
        elif short in ("add_api_route", "add_url_rule", "Route", "WebSocketRoute") and first is not None:
            handler = _kw(node, "endpoint", "view_func")
            if handler is None and len(node.args) > 1:
                handler = node.args[2] if short == "add_url_rule" and len(node.args) > 2 else node.args[1]
            owner = _unparse(node.func.value) if isinstance(node.func, ast.Attribute) else ""
            for method in _methods(_kw(node, "methods"), ["WEBSOCKET" if short == "WebSocketRoute" else "GET"]):
                endpoints.append({"method": method, "path": _join(prefixes.get(owner, ""), first),
                                  "handler": _unparse(handler).split(".")[-1], "line": node.lineno})

    def visit(body: List[ast.stmt], owner: Optional[Dict[str, Any]]) -> None:
        for node in body:
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                qual = f"{owner['name']}.{node.name}" if owner else node.name
                info = _function_info(node, qual)
                functions.append(info)
                if owner:
                    owner["methods"].append(node.name)
                for dec in node.decorator_list:
                    _route_from_decorator(dec, info, prefixes, url_map, endpoints)
            elif isinstance(node, ast.ClassDef) and owner is None:
                cls: Dict[str, Any] = {"name": node.name, "line": node.lineno,
                                       "bases": [_unparse(b) for b in node.bases],
                                       "doc": clip(ast.get_docstring(node) or "", 300), "fields": [], "methods": []}
                for stmt in node.body:
                    if isinstance(stmt, ast.AnnAssign) and isinstance(stmt.target, ast.Name):
                        field = {"name": stmt.target.id, "annotation": _unparse(stmt.annotation)}
                        if stmt.value is not None:
                            field["default"] = clip(_unparse(stmt.value), 80)
                        cls["fields"].append(field)
                    elif isinstance(stmt, ast.Assign) and _unparse(stmt.targets[0]) in (
                            "permission_classes", "authentication_classes"):
                        cls["auth"] = _unparse(stmt.value)
                classes.append(cls)
                visit(node.body, cls)
                _class_routes(cls, url_map, endpoints)

    visit(tree.body, None)
    for ep in endpoints:
        ep["path_params"] = _path_params(ep["path"])
    return {"functions": functions[:200], "classes": classes[:100], "endpoints": endpoints[:200]}


def _route_from_decorator(dec: ast.AST, info: Dict[str, Any], prefixes: Dict[str, str], url_map: Dict[str, str],
                          endpoints: List[Dict[str, Any]]) -> None:
    if not isinstance(dec, ast.Call):
        return
    attr = dec.func.attr if isinstance(dec.func, ast.Attribute) else _unparse(dec.func)
    attr = attr.lower()
    owner = _unparse(dec.func.value) if isinstance(dec.func, ast.Attribute) else ""
    path = _const_str(dec.args[0]) if dec.args else _const_str(_kw(dec, "path", "rule", "url"))
    handler = info["name"].split(".")[-1]
    if attr in HTTP_METHODS and path is not None:
        methods = [attr.upper()]
    elif attr in ("route", "api_route") and path is not None:
        methods = _methods(_kw(dec, "methods"), ["GET"])
    elif attr in ("websocket", "ws") and path is not None:
        methods = ["WEBSOCKET"]
    elif attr == "api_view":  # Django REST framework function view; the path is in urls.py
        methods = _methods(dec.args[0] if dec.args else _kw(dec, "http_method_names"), ["GET"])
        path = url_map.get(handler, "")
        owner = ""
    else:
        return
    extra = {k.arg: clip(_unparse(k.value), 80) for k in dec.keywords
             if k.arg in ("status_code", "response_model", "dependencies", "summary")}
    for method in methods:
        endpoints.append({"method": method, "path": _join(prefixes.get(owner, ""), path) if path else "",
                          "handler": info["name"], "line": info["line"], **extra})


def _class_routes(cls: Dict[str, Any], url_map: Dict[str, str], endpoints: List[Dict[str, Any]]) -> None:
    path = url_map.get(cls["name"])
    bases = " ".join(cls["bases"])
    methods = set(cls["methods"])
    if "ModelViewSet" in bases:
        methods |= {"list", "retrieve"} if "ReadOnly" in bases else set(VIEWSET_ACTIONS)
    for name in sorted(methods):
        if name in HTTP_METHODS and path is not None:
            endpoints.append({"method": name.upper(), "path": path, "handler": f"{cls['name']}.{name}",
                              "line": cls["line"]})
        elif name in VIEWSET_ACTIONS:
            method, suffix = VIEWSET_ACTIONS[name]
            endpoints.append({"method": method, "path": _join(path, suffix) if path is not None else "",
                              "handler": f"{cls['name']}.{name}", "line": cls["line"]})


_ROUTE_PATTERNS = [  # (regex, method group or fixed method, path group); applied per line
    (re.compile(r"\.(get|post|put|delete|patch|options|head|all)\(\s*['\"`](/[^'\"`\s]*)['\"`]\s*,", re.I), 1, 2),
    (re.compile(r"@(Get|Post|Put|Delete|Patch)Mapping\(\s*(?:(?:value|path)\s*=\s*)?\{?\s*\"([^\"]*)\""), 1, 2),
    (re.compile(r"\.(HandleFunc|Handle|Any)\(\s*\"([^\"]+)\""), 1, 2),
]
_FUNC_PATTERNS = [
    re.compile(r"\bfunction\s*\*?\s*([A-Za-z_$][\w$]*)\s*\("),
    re.compile(r"\b(?:const|let|var)\s+([A-Za-z_$][\w$]*)\s*=\s*(?:async\s+)?(?:function\b|\([^()]*\)\s*(?::[^=]*)?=>|"
               r"[A-Za-z_$][\w$]*\s*=>)"),
    re.compile(r"\bclass\s+([A-Za-z_$][\w$]*)"),
    re.compile(r"\bfunc\s+(?:\([^()]*\)\s*)?([A-Za-z_]\w*)\s*\("),
    re.compile(r"\b(?:fun|fn|def)\s+([A-Za-z_]\w*[?!]?)"),
    re.compile(r"^\s*(?:public|private|protected|static|async|override|virtual|final|\s)+[\w<>\[\],.? ]{1,80}?\s+"
               r"([A-Za-z_]\w*)\s*\([^;]*$"),
]


def extract_by_regex(code: str) -> Dict[str, Any]:
    """Best-effort routes and function/class names for non-Python code."""
    endpoints: List[Dict[str, Any]] = []
    names: List[str] = []
    for number, line in enumerate(code.splitlines()[:5000], 1):
        line = line[:500]
        for pattern, mgroup, pgroup in _ROUTE_PATTERNS:
            for match in pattern.finditer(line):
                method, path = match.group(mgroup).upper(), match.group(pgroup)
                if method in ("HANDLEFUNC", "HANDLE", "ANY"):
                    parts = path.split(" ", 1)
                    method, path = (parts[0].upper(), parts[1]) if len(parts) == 2 else ("ANY", path)
                endpoints.append({"method": "ANY" if method == "ALL" else method, "path": path, "line": number})
        for pattern in _FUNC_PATTERNS:
            for match in pattern.finditer(line):
                if match.group(1) not in ("if", "for", "while", "switch", "catch", "return", "new") \
                        and match.group(1) not in names:
                    names.append(match.group(1))
    return {"functions": [{"name": n} for n in names[:200]], "classes": [], "endpoints": endpoints[:200]}


class DocParameter(BaseModel):
    name: str
    location: str = Field(description="path, query, body, header, cookie, form, argument or field")
    type: str
    required: bool
    default: str = Field(description="Default value from the code, or '' if none")
    description: str


class DocError(BaseModel):
    code: str = Field(description="HTTP status or exception class raised in the code")
    when: str


class DocItem(BaseModel):
    kind: Literal["endpoint", "function", "class", "method"]
    name: str = Field(description="Handler, function, class or Class.method name exactly as in the code")
    http_method: str = Field(description="HTTP method for endpoints, else ''")
    path: str = Field(description="Route path for endpoints, else ''")
    summary: str
    parameters: List[DocParameter]
    returns: str
    request_example: str = Field(description="curl command for endpoints, a call example for functions")
    response_example: str
    errors: List[DocError]
    auth: str


class ApiDocumentation(BaseModel):
    title: str
    overview: str
    auth_notes: str
    items: List[DocItem]


STYLES = {"markdown": "a Markdown API reference (a section per endpoint/function with parameter tables)",
          "readme": "a concise README 'API' section (short bullets, one example each)",
          "openapi": "an OpenAPI-like summary table (method, path, parameters, responses) with short details"}


def _style(value: str) -> str:
    value = (value or "").lower()
    if "readme" in value:
        return "readme"
    if any(w in value for w in ("openapi", "swagger", "table")):
        return "openapi"
    return "markdown"


def _detect_language(code: str) -> str:
    try:
        ast.parse(code)
        return "python"
    except (SyntaxError, ValueError):
        pass
    checks = [("typescript", r":\s*(string|number|boolean)\b|\binterface\s+\w+\s*\{"),
              ("javascript", r"\b(const|let|var|function|require)\b|=>"), ("java", r"\b(public|private) [\w<>]+ \w+\("),
              ("go", r"^package \w+|\bfunc \w+\("), ("csharp", r"\busing System|\bnamespace \w+"),
              ("kotlin", r"\bfun \w+\("), ("rust", r"\bfn \w+\("), ("php", r"<\?php|\$\w+"), ("ruby", r"^\s*def \w+")]
    for name, pattern in checks:
        if re.search(pattern, code, re.M):
            return name
    return "unknown"


def _cell(text: Any) -> str:
    return str(text or "").replace("|", "\\|").replace("\n", "<br>").strip() or "—"


class API_Docs_Writer_Tool(BaseTool):
    tool_category = "Software engineering"
    require_llm_engine = True
    load_with_all = False

    def __init__(self, model_string: Optional[str] = None) -> None:
        super().__init__(
            tool_name="API_Docs_Writer_Tool",
            tool_description=(
                "Writes API documentation from source code: HTTP endpoints (FastAPI, Flask, Django REST, Starlette, "
                "Express, Spring, Go) or a library's functions and classes, with parameters (types, defaults), "
                "curl/call examples, errors and auth notes, as a Markdown reference, a README section or an "
                "OpenAPI-like table. For Python, routes and signatures are extracted with ast first and anything "
                "the model documents that is not in the code is dropped. It documents code you pass in; to fetch "
                "code from a repository first use GitHub_Tool."),
            tool_version="1.0.0",
            input_types={
                "code": "str - The source code (routes, a module or classes), at most 60,000 characters.",
                "style": "str - 'markdown' (reference, default), 'readme' (README section) or 'openapi' "
                         "(OpenAPI-like table).",
                "language": "str - Source language (optional; detected: python, javascript, typescript, java, go...).",
                "base_url": "str - Base URL used in curl examples (default 'http://localhost:8000').",
            },
            output_type=("dict - {'documentation': Markdown text, 'items': [{'kind', 'name', 'method', 'path', "
                         "'verified'}], 'dropped': [...], 'undocumented': [...], 'notes': [...], 'file': full text "
                         "path if clipped}; {'error': ...} on failure."),
            demo_commands=[
                {"command": 'execution = tool.execute(code="from fastapi import FastAPI\\napp = FastAPI()\\n\\n'
                            '@app.get(\\"/items/{item_id}\\")\\ndef read_item(item_id: int, q: str = None):\\n'
                            '    return {\\"item_id\\": item_id}", style="markdown")',
                 "description": "Document a FastAPI endpoint as a Markdown reference."},
                {"command": 'execution = tool.execute(code=module_source, style="readme")',
                 "description": "Write a README API section for a Python library module."},
                {"command": 'execution = tool.execute(code="app.get(\'/users/:id\', (req, res) => {...})", '
                            'style="openapi", language="javascript", base_url="https://api.example.com")',
                 "description": "An OpenAPI-like table for Express routes."},
            ],
            user_metadata={
                "limitation": ("Only documents the code given (one file or a few concatenated); router prefixes "
                               "or URL configuration in files not included are unknown. Non-Python code is checked "
                               "with regexes only, so unmatched items are flagged rather than dropped. Response "
                               "examples are illustrative."),
                "best_practice": ("Pass the route modules together with their Pydantic/serializer models and "
                                  "urls.py so request bodies and paths are right. Use GitHub_Tool to read files "
                                  "first; for docstrings inside the code use a code-writing tool instead."),
            },
            model_string=model_string,
        )

    def execute(self, code: str = "", style: str = "markdown", language: str = "",
                base_url: str = "http://localhost:8000") -> Dict[str, Any]:
        code = code if isinstance(code, str) else str(code or "")
        if not code.strip():
            return error_result("Give the source code to document in 'code'.")
        notes: List[str] = []
        if len(code) > MAX_INPUT:
            code = code[:MAX_INPUT]
            notes.append(f"The code was cut to the first {MAX_INPUT:,} characters.")
        style = _style(style)
        language = (language or "").strip().lower() or _detect_language(code)
        base_url = (base_url or "http://localhost:8000").strip().rstrip("/")
        strict = False
        if language in ("python", "py"):
            language = "python"
            try:
                extracted = extract_python(code)
                strict = True
            except SyntaxError as exc:
                notes.append(f"The Python code does not parse (line {exc.lineno}: {exc.msg}); used a regex scan.")
                extracted = extract_by_regex(code)
        else:
            extracted = extract_by_regex(code)
        prompt = (
            f"Write {STYLES[style]} for this {language} code.\n\nRules:\n"
            "- Document ONLY endpoints, functions, classes and methods listed in EXTRACTED (or, if EXTRACTED is "
            "empty, clearly present in the code). Use their exact names, HTTP methods and full paths (with router "
            "prefixes as given). Never invent endpoints, parameters or status codes.\n"
            "- Parameters: real types, defaults and whether required; location path/query/body/header/form for "
            "HTTP, argument for functions, field for class fields. Request bodies: list the body model's fields.\n"
            f"- Endpoints: request_example is a curl command against {base_url}; response_example a realistic "
            "JSON body. Functions: a short call example and its result.\n"
            "- errors: only what the code raises or returns (HTTPException, abort, raise, error responses).\n"
            "- auth: what the code shows (Depends(get_current_user), login_required, permission_classes, headers, "
            "tokens) or 'none found in the code'.\n"
            "- Skip private helpers (leading underscore) unless they are the public API.\n\n"
            f"EXTRACTED:\n{clip(json.dumps(extracted, separators=(',', ':')), 20000)}\n\nCODE:\n{code}")
        reply = ask_llm(self.model_string, prompt, schema=ApiDocumentation, max_tokens=6000)
        if not isinstance(reply, ApiDocumentation):
            return error_result(f"The model did not return documentation: {clip(reply, 300)}")
        items, dropped = self._verify(reply.items, extracted, strict)
        if not items:
            return error_result("Nothing in the model's documentation matched the code.", dropped=dropped[:20])
        documentation = self._render(reply, items, style, language)
        documented = {(i.get("method"), _norm_path(i.get("path", ""))) for i in items} | {i["name"] for i in items}
        undocumented = [f"{e['method']} {e['path'] or e.get('handler', '')}" for e in extracted["endpoints"]
                        if (e["method"], _norm_path(e["path"])) not in documented and e.get("handler") not in documented]
        handlers = {e.get("handler") for e in extracted["endpoints"]}
        undocumented += [f["name"] for f in extracted["functions"]
                         if f["name"] not in documented and f["name"] not in handlers
                         and not f["name"].split(".")[-1].startswith("_") and "." not in f["name"]]
        result: Dict[str, Any] = {
            "documentation": clip(documentation, OUTPUT_LIMIT), "style": style, "language": language,
            "items": [{k: i[k] for k in ("kind", "name", "method", "path", "verified") if i.get(k) not in (None, "")}
                      for i in items][:40],
            "extracted": {k: len(v) for k, v in extracted.items()},
            "dropped": dropped[:20], "undocumented": undocumented[:30], "notes": notes,
        }
        if len(documentation) > OUTPUT_LIMIT:
            result["file"] = _save_long(self, documentation, "api_docs", "md")
            notes.append("The documentation was clipped; the full text is in 'file'.")
        return result

    # ------------------------------------------------------------------ #
    @staticmethod
    def _verify(items: List[DocItem], extracted: Dict[str, Any], strict: bool
                ) -> Tuple[List[Dict[str, Any]], List[Dict[str, str]]]:
        functions = {f["name"]: f for f in extracted["functions"]}
        by_short: Dict[str, Dict[str, Any]] = {}
        for f in extracted["functions"]:
            by_short.setdefault(f["name"].split(".")[-1], f)
        class_names = {c["name"] for c in extracted["classes"]}
        known_fields = {fd["name"] for c in extracted["classes"] for fd in c["fields"]}
        endpoints = extracted["endpoints"]
        nothing = not (functions or endpoints or class_names)
        kept: List[Dict[str, Any]] = []
        dropped: List[Dict[str, str]] = []
        seen = set()
        for item in items:
            data = item.model_dump()
            data["method"] = (data.pop("http_method") or "").upper().strip()
            name = re.sub(r"\(.*", "", data["name"]).strip()
            data["name"] = name
            label = f"{data['method']} {data['path']}".strip() if data["kind"] == "endpoint" else name
            match: Optional[Dict[str, Any]] = None
            if data["kind"] == "endpoint":
                norm = _norm_path(data["path"])
                for ep in endpoints:
                    same_method = ep["method"] in (data["method"], "ANY")
                    ep_norm = _norm_path(ep["path"])
                    if same_method and ep["path"] and (norm == ep_norm or (ep_norm != "/" and (
                            norm.endswith(ep_norm) or ep_norm.endswith(norm) and norm != "/"))):
                        match = ep
                        break
                    if same_method and not ep["path"] and ep.get("handler", "").split(".")[-1] == name.split(".")[-1]:
                        match = ep
                        break
                if match is not None:
                    data["name"] = match.get("handler") or name
                    if match["path"] and _norm_path(match["path"]) != norm:
                        data["notes"] = [f"path in code: {match['path']}"]
                    elif not match["path"]:
                        data["notes"] = ["route path not in this code (see the URL configuration)"]
            elif data["kind"] == "class":
                match = {"name": name} if name in class_names or name.split(".")[-1] in class_names else None
            else:
                match = functions.get(name) or functions.get(".".join(name.split(".")[-2:])) \
                    or by_short.get(name.split(".")[-1])
                if match is not None:
                    data["name"] = match["name"]
                    data["signature"] = match.get("signature", "")
            if match is None and (strict or not nothing):
                if strict:
                    dropped.append({"item": label, "reason": "not found in the code"})
                    continue
                data["verified"] = False
            else:
                data["verified"] = match is not None
            handler = functions.get(data["name"]) if strict else None
            if handler is not None:
                known = {p["name"].lstrip("*") for p in handler["params"]} | set(handler.get("request_fields", []))
                known |= set(_path_params(data.get("path", ""))) | known_fields
                unknown = [p["name"] for p in data["parameters"]
                           if p["location"] in ("argument", "path", "query") and p["name"] not in known]
                if unknown:
                    data.setdefault("notes", []).append("not found in the code: " + ", ".join(unknown))
                    data["verified"] = "partly"
            key = (data["kind"], data["method"], _norm_path(data["path"]), data["name"])
            if key not in seen:
                seen.add(key)
                kept.append(data)
        return kept, dropped

    @staticmethod
    def _render(doc: ApiDocumentation, items: List[Dict[str, Any]], style: str, language: str) -> str:
        fence = language if language not in ("unknown", "") else ""
        endpoints = [i for i in items if i["kind"] == "endpoint"]
        others = [i for i in items if i["kind"] != "endpoint"]

        def heading(i: Dict[str, Any]) -> str:
            return f"{i['method']} {i['path']}" if i["kind"] == "endpoint" else (i.get("signature") or i["name"])

        def flags(i: Dict[str, Any]) -> str:
            return "".join(f"\n> Note: {n}" for n in i.get("notes", [])) + (
                "\n> Not verified against the code." if i.get("verified") is False else "")

        def param_line(p: Dict[str, Any]) -> str:
            default = f", default `{p['default']}`" if p["default"] else ""
            return f"`{p['name']}` ({p['type']}, {p['location']}, {'required' if p['required'] else 'optional'}" \
                   f"{default}) — {p['description']}"

        lines = [f"# {doc.title}" if style != "readme" else f"## {doc.title or 'API'}", "", doc.overview, ""]
        if doc.auth_notes:
            lines += [f"**Authentication:** {doc.auth_notes}", ""]
        if style == "readme":
            for i in items:
                lines.append(f"- **`{heading(i)}`** — {i['summary']}{flags(i)}")
                lines += [f"  - {param_line(p)}" for p in i["parameters"]]
                if i["request_example"]:
                    lang = "bash" if i["kind"] == "endpoint" else fence
                    lines += [f"  ```{lang}", "  " + i["request_example"].replace("\n", "\n  "), "  ```"]
            return "\n".join(lines).strip() + "\n"
        if style == "openapi":
            if endpoints:
                lines += ["| Method | Path | Summary | Parameters | Responses | Auth |", "|---|---|---|---|---|---|"]
                for i in endpoints:
                    params = "<br>".join(f"`{p['name']}` {p['location']} {p['type']}"
                                         f"{' (required)' if p['required'] else ''}" for p in i["parameters"])
                    responses = "<br>".join([f"200: {i['returns']}"] + [f"{e['code']}: {e['when']}"
                                                                       for e in i["errors"]])
                    lines.append(f"| {i['method']} | `{_cell(i['path'])}` | {_cell(i['summary'])} | {_cell(params)} "
                                 f"| {_cell(responses)} | {_cell(i['auth'])} |")
                lines.append("")
            if others:
                lines += ["| Name | Signature | Description | Returns | Raises |", "|---|---|---|---|---|"]
                for i in others:
                    raises = ", ".join(e["code"] for e in i["errors"])
                    lines.append(f"| `{i['name']}` | `{_cell(i.get('signature') or i['name'])}` | "
                                 f"{_cell(i['summary'])} | {_cell(i['returns'])} | {_cell(raises)} |")
                lines.append("")
            for i in endpoints:
                lines += [f"#### {heading(i)}{flags(i)}", "", "```bash", i["request_example"], "```"]
                if i["response_example"]:
                    lines += ["```json", i["response_example"], "```"]
                lines.append("")
            return "\n".join(lines).strip() + "\n"
        for title, group in (("Endpoints", endpoints), ("Functions and classes", others)):
            if not group:
                continue
            lines += [f"## {title}", ""]
            for i in group:
                lines += [f"### `{heading(i)}`", "", i["summary"] + flags(i), ""]
                if i["kind"] == "endpoint" and i["name"]:
                    lines += [f"Handler: `{i['name']}`" + (f" · Auth: {i['auth']}" if i["auth"] else ""), ""]
                if i["parameters"]:
                    lines += ["| Name | In | Type | Required | Default | Description |", "|---|---|---|---|---|---|"]
                    lines += [f"| `{_cell(p['name'])}` | {_cell(p['location'])} | {_cell(p['type'])} | "
                              f"{'yes' if p['required'] else 'no'} | {_cell(p['default'])} | {_cell(p['description'])} |"
                              for p in i["parameters"]]
                    lines.append("")
                if i["returns"]:
                    lines += [f"**Returns:** {i['returns']}", ""]
                if i["request_example"]:
                    lines += ["**Example**", "", f"```{'bash' if i['kind'] == 'endpoint' else fence}",
                              i["request_example"], "```", ""]
                if i["response_example"]:
                    lines += ["**Response**" if i["kind"] == "endpoint" else "**Result**", "",
                              f"```{'json' if i['kind'] == 'endpoint' else ''}", i["response_example"], "```", ""]
                if i["errors"]:
                    lines += ["**Errors:** " + "; ".join(f"`{e['code']}` — {e['when']}" for e in i["errors"]), ""]
        return "\n".join(lines).strip() + "\n"


# =========================================================================== #
# Regex_Writer_Tool
# =========================================================================== #
FLAVORS = ("python", "javascript", "pcre", "java", "go")
FLAVOR_NOTES = {
    "python": "Python `re` syntax: named groups (?P<name>...), \\A and \\Z anchors; flags letters i, m, s, x, a.",
    "javascript": "ECMAScript RegExp syntax for new RegExp(pattern, flags): named groups (?<name>...); no "
                  "possessive quantifiers, atomic groups, \\A/\\Z/\\z or inline flags like (?i); flags from "
                  "g, i, m, s, u, y.",
    "pcre": "PCRE2 syntax as used by PHP preg_* WITHOUT delimiters; flags letters i, m, s, x, u.",
    "java": "java.util.regex syntax as the raw regex (not escaped as a Java string literal); flags letters "
            "i (CASE_INSENSITIVE), m (MULTILINE), s (DOTALL), x (COMMENTS), u (UNICODE_CASE).",
    "go": "Go regexp (RE2) syntax: NO lookahead/lookbehind, NO backreferences, NO possessive or atomic groups; "
          "put flags inline at the start, e.g. (?i), and return flags as [].",
}
_FLAG_NAMES = {"i": re.I, "ignorecase": re.I, "case_insensitive": re.I, "m": re.M, "multiline": re.M,
               "s": re.S, "dotall": re.S, "singleline": re.S, "x": re.X, "verbose": re.X, "comments": re.X,
               "extended": re.X, "a": re.A, "ascii": re.A, "u": 0, "unicode": 0, "unicode_case": 0, "g": 0,
               "global": 0, "d": 0, "y": 0, "sticky": 0}
_STRUCTURAL = ("missing )", "unbalanced parenthesis", "nothing to repeat", "multiple repeat",
               "unterminated character set", "bad character range", "unterminated subpattern")

try:  # Python 3.11+
    from re import _constants as _sre_c
    from re import _parser as _sre_p
except ImportError:  # pragma: no cover - Python 3.10
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        import sre_constants as _sre_c  # type: ignore[no-redef]
        import sre_parse as _sre_p  # type: ignore[no-redef]


def to_python_regex(pattern: str, flavor: str, multiline: bool = False) -> Tuple[str, List[str], List[str]]:
    """Translate common syntax of ``flavor`` to Python ``re``: (pattern, untestable features, flavor errors)."""
    out: List[str] = []
    untestable: List[str] = []
    errors: List[str] = []
    other = flavor != "python"
    i, n, in_class = 0, len(pattern), False
    while i < n:
        c = pattern[i]
        rest = pattern[i:]
        if c == "\\" and i + 1 < n:
            d = pattern[i + 1]
            if other and d == "k" and i + 2 < n and pattern[i + 2] in "<'{":
                end = pattern.find({"<": ">", "'": "'", "{": "}"}[pattern[i + 2]], i + 3)
                if end > 0:
                    if flavor == "go":
                        errors.append("Go (RE2) does not support backreferences")
                    out.append(f"(?P={pattern[i + 3:end]})")
                    i = end + 1
                    continue
            if other and d in "pP":
                untestable.append("Unicode property escapes (\\p{...}) are not supported by Python's re")
            elif d.isdigit() and d != "0" and flavor == "go":
                errors.append("Go (RE2) does not support backreferences")
            elif d in "AZz" and flavor == "javascript":
                errors.append(f"\\{d} is not an anchor in JavaScript (use ^ and $)")
            elif d == "z" and other:
                out.append("\\Z")
                i += 2
                continue
            elif d == "Z" and flavor in ("pcre", "java") and not in_class:
                out.append("(?=\\n?\\Z)")
                i += 2
                continue
            elif d == "Z" and flavor == "go":
                errors.append("Go (RE2) has no \\Z (use \\z)")
            elif d == "Q" and flavor in ("pcre", "java", "go"):
                end = pattern.find("\\E", i + 2)
                literal = pattern[i + 2:] if end < 0 else pattern[i + 2:end]
                out.append(re.escape(literal))
                i = n if end < 0 else end + 2
                continue
            elif d == "x" and other and i + 2 < n and pattern[i + 2] == "{" or (
                    d == "u" and flavor == "javascript" and i + 2 < n and pattern[i + 2] == "{"):
                end = pattern.find("}", i + 3)
                try:
                    out.append("\\U%08x" % int(pattern[i + 3:end], 16))
                    i = end + 1
                    continue
                except ValueError:
                    pass
            elif d == "e" and flavor in ("pcre", "java"):
                out.append("\\x1b")
                i += 2
                continue
            elif d == "c" and other and i + 2 < n and pattern[i + 2].isalpha():
                out.append("\\x%02x" % (ord(pattern[i + 2].upper()) % 32))
                i += 3
                continue
            elif d in "hR" and flavor in ("pcre", "java"):
                text = {"h": " \\t\\xa0\\u2000-\\u200a\\u3000", "R": ""}[d]
                out.append(text if in_class else ("[" + text + "]" if d == "h" else "(?:\\r\\n|[\\n\\x0b\\f\\r\\x85])"))
                i += 2
                continue
            elif d in "GKXC" and other:
                (errors if flavor in ("go", "javascript") else untestable).append(f"\\{d} cannot be tested in Python")
            out.append(c + d)
            i += 2
            continue
        if in_class:
            if c == "]":
                in_class = False
            elif rest.startswith("[:") and flavor in ("pcre", "go"):
                end = pattern.find(":]", i + 2)
                posix = {"alpha": "a-zA-Z", "digit": "0-9", "alnum": "a-zA-Z0-9", "upper": "A-Z", "lower": "a-z",
                         "space": " \\t\\n\\r\\f\\v", "xdigit": "0-9A-Fa-f", "word": "\\w", "blank": " \\t",
                         "punct": re.escape("!\"#$%&'()*+,-./:;<=>?@[\\]^_`{|}~")}
                name = pattern[i + 2:end] if end > 0 else ""
                if name in posix:
                    out.append(posix[name])
                    i = end + 2
                    continue
                untestable.append(f"POSIX class [:{name}:]")
            elif flavor == "java" and (c == "[" or rest.startswith("&&")):
                untestable.append("Java character class union/intersection")
            elif c == "[":
                out.append("\\[")
                i += 1
                continue
            out.append(c)
            i += 1
            continue
        if c == "[":
            if flavor == "javascript" and rest.startswith("[^]"):
                out.append("[\\s\\S]")
                i += 3
                continue
            in_class = True
            out.append(c)
            i += 1
            if pattern[i:i + 1] == "^":
                out.append("^")
                i += 1
            if pattern[i:i + 1] == "]" and flavor != "javascript":
                out.append("\\]")
                i += 1
            continue
        if c == "(" and other:
            if re.match(r"\(\?<[A-Za-z_]", rest):
                out.append("(?P<")
                i += 3
                continue
            if flavor == "pcre" and re.match(r"\(\?'\w+'", rest):
                end = pattern.find("'", i + 3)
                out.append(f"(?P<{pattern[i + 3:end]}>")
                i = end + 1
                continue
            if rest.startswith("(?P") and flavor in ("javascript", "java"):
                errors.append(f"{flavor} uses (?<name>...), not (?P<name>...)")
            elif re.match(r"\(\?(?:R|[+-]?\d+|&\w+|P>\w+)\)|\(\*[A-Z]|\(\?\|", rest):
                (untestable if flavor == "pcre" else errors).append("recursion, subroutine or backtracking verbs")
            elif flavor == "go" and re.match(r"\(\?(?:=|!|<=|<!|>)", rest):
                errors.append("Go (RE2) does not support lookaround or atomic groups")
            elif flavor == "javascript" and rest.startswith("(?>"):
                errors.append("JavaScript has no atomic groups")
            elif flavor == "javascript" and re.match(r"\(\?[a-zA-Z]+\)", rest):
                errors.append("JavaScript does not support inline flags like (?i)")
            elif re.match(r"\(\?[a-zA-Z-]+\)", rest):
                letters = rest[2:rest.index(")")]
                if i > 0 or not set(letters) <= set("imsx"):
                    untestable.append(f"inline flags {rest[:rest.index(')') + 1]} here")
        if c in "*+?}" and pattern[i + 1:i + 2] == "+" and flavor in ("go", "javascript"):
            errors.append(f"{flavor} does not support possessive quantifiers")
        if c == "$" and flavor in ("javascript", "go") and not multiline and "(?m" not in pattern:
            out.append("\\Z")
            i += 1
            continue
        out.append(c)
        i += 1
    return "".join(out), sorted(set(untestable)), sorted(set(errors))


_SAMPLE = [chr(c) for c in range(128)] + list("éßΩ中٣\u00a0\u2028")


def _char_set(item: Tuple[Any, Any], flags: int) -> Optional[frozenset]:
    """The sample characters a one-character node matches, or None if it is not a one-character node."""
    op, av = item
    fold = bool(flags & re.I)
    ascii_only = bool(flags & re.A)

    def category(cat: Any, ch: str) -> bool:
        name = str(cat)
        if ascii_only and ord(ch) > 127:
            base = False
        elif "DIGIT" in name:
            base = ch.isdecimal()
        elif "SPACE" in name:
            base = ch.isspace()
        elif "WORD" in name:
            base = ch.isalnum() or ch == "_"
        else:
            return True
        return base != ("NOT" in name)

    def one(sub_op: Any, sub_av: Any, ch: str) -> bool:
        if sub_op is _sre_c.LITERAL:
            return ch == chr(sub_av) or fold and ch.lower() == chr(sub_av).lower()
        if sub_op is _sre_c.RANGE:
            return sub_av[0] <= ord(ch) <= sub_av[1] or fold and any(
                sub_av[0] <= ord(v) <= sub_av[1] for v in (ch.lower(), ch.upper()) if len(v) == 1)
        if sub_op is _sre_c.CATEGORY:
            return category(sub_av, ch)
        return True

    if op is _sre_c.LITERAL or op is _sre_c.NOT_LITERAL:
        hit = frozenset(ch for ch in _SAMPLE if one(_sre_c.LITERAL, av, ch))
        return hit if op is _sre_c.LITERAL else frozenset(_SAMPLE) - hit
    if op is _sre_c.ANY:
        return frozenset(ch for ch in _SAMPLE if ch != "\n" or flags & re.S)
    if op is _sre_c.IN:
        negate = any(o is _sre_c.NEGATE for o, _ in av)
        return frozenset(ch for ch in _SAMPLE
                         if any(one(o, a, ch) for o, a in av if o is not _sre_c.NEGATE) != negate)
    return None


def backtracking_risk(py_pattern: str, flags: int) -> Optional[str]:
    """A reason if a quantified group can match the same text in many ways (catastrophic backtracking)."""
    try:
        tree = _sre_p.parse(py_pattern, flags)
    except Exception:
        return None
    repeats = (_sre_c.MAX_REPEAT, _sre_c.MIN_REPEAT)

    def flatten(items: Any) -> List[Tuple[Any, Any]]:
        flat: List[Tuple[Any, Any]] = []
        for op, av in items:
            if op is _sre_c.SUBPATTERN:
                flat += flatten(av[-1])
            else:
                flat.append((op, av))
        return flat

    def chars(items: Any) -> frozenset:
        found: frozenset = frozenset()
        for op, av in flatten(items):
            if op in repeats:
                found |= chars(av[2])
            elif op is _sre_c.BRANCH:
                for alt in av[1]:
                    found |= chars(alt)
            else:
                found |= _char_set((op, av), flags) or frozenset()
        return found

    def ambiguous(body: Any) -> bool:
        sequences = [flatten(body)]
        if len(sequences[0]) == 1 and sequences[0][0][0] is _sre_c.BRANCH:
            sequences = [flatten(alt) for alt in sequences[0][0][1][1]]
        for seq in sequences:
            for index, (op, av) in enumerate(seq):
                if op not in repeats or av[1] == av[0]:
                    continue
                inner = chars(av[2])
                separated = False
                for other_index, (o2, a2) in enumerate(seq):
                    if other_index == index:
                        continue
                    sep = _char_set((o2, a2), flags) if o2 not in repeats else (
                        _char_set(a2[2][0], flags) if a2[0] >= 1 and len(a2[2]) == 1 else None)
                    if sep is not None and not (sep & inner):
                        separated = True
                        break
                if not separated:
                    return True
        return False

    def walk(items: Any) -> Optional[str]:
        for op, av in items:
            if op in repeats:
                low, high, body = av
                if (high == _sre_c.MAXREPEAT or high > 3) and ambiguous(body):
                    return "a quantified group contains a variable-length repeat that is not separated by a " \
                           "required character it cannot match (nested quantifier such as (a+)+ or (\\w+\\s?)*)"
                found = walk(body)
            elif op is _sre_c.SUBPATTERN:
                found = walk(av[-1])
            elif op is _sre_c.BRANCH:
                found = next((r for r in (walk(alt) for alt in av[1]) if r), None)
            elif op in (_sre_c.ASSERT, _sre_c.ASSERT_NOT):
                found = walk(av[1])
            else:
                found = None
            if found:
                return found
        return None

    try:
        return walk(tree)
    except Exception:  # an unexpected parse-tree shape must not break the tool
        return None


class _Found:
    """The parts of a match the checks below read, returned from the child process."""

    def __init__(self, start: int, end: int, text: str) -> None:
        self._start, self._end, self._text = start, end, text

    def start(self) -> int:
        return self._start

    def end(self) -> int:
        return self._end

    def group(self, index: int = 0) -> str:
        return self._text


def _search_all(regex: "re.Pattern[str]", texts: List[str], timeout: float) -> List[Tuple[str, Optional[_Found]]]:
    """re.search on each text. CPython's re holds the GIL while it backtracks, so a thread cannot stop a runaway
    match; the searches run in a forked child (Regex_Tester_Tool's runner) that is killed when a text takes longer
    than its limit. Where fork is unavailable they run in a thread, after backtracking_risk has rejected risky
    patterns. Texts after a timeout are not searched."""
    from .se_text_utils import _fork_supported, _run_forked, _run_threaded

    def job(i: int) -> Dict[str, Any]:
        match = regex.search(texts[i])
        return {"span": [match.start(), match.end(), match.group(0)] if match else None}

    deadline = time.monotonic() + timeout * max(1, len(texts))
    stopped: Optional[int] = None
    try:
        if not _fork_supported():
            raise OSError("fork unavailable")
        results, stopped, _ = _run_forked(job, 0, len(texts), deadline)
    except OSError:
        results, stopped = _run_threaded(job, len(texts), deadline)
    out: List[Tuple[str, Optional[_Found]]] = []
    for i in range(len(texts)):
        record = results.get(i)
        if record is None:
            out.append(("timeout" if stopped is None or i >= stopped else "error", None))
            break
        if "error" in record:
            out.append(("error", None))
            break
        span = record.get("span")
        out.append(("ok", _Found(*span) if span else None))
    return out


class RegexPart(BaseModel):
    part: str
    meaning: str


class RegexDraft(BaseModel):
    pattern: str = Field(description="The raw pattern, without delimiters or string quoting")
    flags: List[str] = Field(description="Flag letters, e.g. ['i']")
    match_mode: Literal["full", "search"] = Field(description="full: the pattern must match whole examples "
                                                              "(anchor it); search: it finds matches inside text")
    explanation: List[RegexPart]
    usage: str = Field(description="One line of code using the pattern in the flavor's language")
    caveats: List[str]


class Regex_Writer_Tool(BaseTool):
    tool_category = "Software engineering"
    require_llm_engine = True
    load_with_all = False

    def __init__(self, model_string: Optional[str] = None) -> None:
        super().__init__(
            tool_name="Regex_Writer_Tool",
            tool_description=(
                "Writes a regular expression for Python, JavaScript, PCRE (PHP), Java or Go from a description "
                "and example strings that should and should not match, explains each part, and tests it with "
                "Python's re against the examples (rewriting it once if any fails). Use it to create a regex; to "
                "search text with a regex you already have, run code instead."),
            tool_version="1.0.0",
            input_types={
                "description": "str - What the regex must match, e.g. 'ISO dates like 2024-01-31'.",
                "should_match": "list[str] - Strings the regex must match (a list, JSON list or one per line).",
                "should_not_match": "list[str] - Strings it must not match.",
                "flavor": "str - python (default), javascript, pcre, java or go.",
                "match_mode": "str - 'full' (whole string, validation), 'search' (find inside text) or '' to let "
                              "the model choose.",
            },
            output_type=("dict - {'pattern', 'flags', 'flavor', 'match_mode', 'explanation': [{'part', 'meaning'}], "
                         "'usage', 'results': [{'text', 'expected', 'result', 'passed'}], 'all_passed', 'tested', "
                         "'notes'}; {'error': ...} on failure."),
            demo_commands=[
                {"command": 'execution = tool.execute(description="US ZIP code, 5 digits or ZIP+4", '
                            'should_match=["12345", "12345-6789"], should_not_match=["1234", "123456", "12345-67"])',
                 "description": "A validation regex for Python."},
                {"command": 'execution = tool.execute(description="hex colors like #fff or #a1b2c3", '
                            'should_match=["#fff", "#A1B2C3"], should_not_match=["#ffff", "fff"], '
                            'flavor="javascript")',
                 "description": "A JavaScript regex, tested against the examples."},
                {"command": 'execution = tool.execute(description="find semantic versions in text", '
                            'should_match=["release v1.2.3 is out"], should_not_match=["version 1.2"], '
                            'flavor="go", match_mode="search")',
                 "description": "A Go (RE2) regex that finds matches inside text."},
            ],
            user_metadata={
                "limitation": ("Tests run in Python's re: JavaScript/PCRE/Java/Go syntax is translated for common "
                               "differences, but features Python lacks (\\p{...}, recursion, some flags) cannot be "
                               "tested and are reported in 'notes'. Patterns that risk catastrophic backtracking "
                               "are rejected before testing; a regex cannot validate everything (e.g. real dates)."),
                "best_practice": ("Give several should_match and tricky should_not_match examples (edge cases, "
                                  "near misses); say 'full' for validation and 'search' for extraction."),
            },
            model_string=model_string,
        )

    def execute(self, description: str = "", should_match: Any = None, should_not_match: Any = None,
                flavor: str = "python", match_mode: str = "") -> Dict[str, Any]:
        description = (description or "").strip()
        positives, negatives = _coerce_list(should_match), _coerce_list(should_not_match)
        if not description and not positives:
            return error_result("Describe what the regex should match in 'description' and give examples in "
                                "'should_match'.")
        if len(description) > 4000:
            return error_result("Keep the description under 4,000 characters.")
        if len(positives) + len(negatives) > 2 * MAX_EXAMPLES:
            return error_result(f"Give at most {MAX_EXAMPLES} examples in each list.")
        if any(len(s) > MAX_EXAMPLE_LEN for s in positives + negatives):
            return error_result(f"Each example must be at most {MAX_EXAMPLE_LEN} characters.")
        flavor = (flavor or "python").strip().lower()
        flavor = {"js": "javascript", "node": "javascript", "typescript": "javascript", "ts": "javascript",
                  "php": "pcre", "pcre2": "pcre", "perl": "pcre", "golang": "go", "re2": "go", "py": "python",
                  "kotlin": "java"}.get(flavor, flavor)
        if flavor not in FLAVORS:
            return error_result(f"flavor must be one of {', '.join(FLAVORS)}.")
        mode = (match_mode or "").strip().lower()
        mode = mode if mode in ("full", "search") else ""
        prompt = (
            f"Write a {flavor} regular expression. {FLAVOR_NOTES[flavor]}\n"
            f"Task: {description or 'match the examples below'}\n"
            f"Must match: {json.dumps([clip(s, 300) for s in positives])}\n"
            f"Must not match: {json.dumps([clip(s, 300) for s in negatives])}\n"
            + (f"Match mode: {mode}.\n" if mode else "Choose match_mode: 'full' for validating whole strings, "
                                                    "'search' for finding matches inside text.\n")
            + "The pattern is tested with a search (like JS test(), Go MatchString, PHP preg_match, Python "
              "re.search); in 'full' mode the match must cover the whole example, so anchor it with ^ and $. "
              "Avoid nested quantifiers that can backtrack catastrophically. Explain each part in order.")
        draft = ask_llm(self.model_string, prompt, schema=RegexDraft, max_tokens=1500)
        if not isinstance(draft, RegexDraft):
            return error_result(f"The model did not return a regex: {clip(draft, 300)}")
        best = self._evaluate(draft, positives, negatives, flavor, mode)
        attempts = 1
        if best["failures"] and time_left(60.0) > 20:
            retry = ask_llm(self.model_string, prompt + "\n\nYour previous pattern " + json.dumps(draft.pattern)
                            + " failed:\n- " + "\n- ".join(best["failures"][:15]) + "\nFix it.",
                            schema=RegexDraft, max_tokens=1500)
            attempts = 2
            if isinstance(retry, RegexDraft):
                second = self._evaluate(retry, positives, negatives, flavor, mode)
                if second["score"] >= best["score"]:
                    best = second
        result = best["result"]
        result["attempts"] = attempts
        return result

    @staticmethod
    def _evaluate(draft: RegexDraft, positives: List[str], negatives: List[str], flavor: str,
                  mode: str) -> Dict[str, Any]:
        mode = mode or draft.match_mode
        pattern = draft.pattern
        notes: List[str] = []
        failures: List[str] = []
        py_flags = 0
        flags = []
        for flag in draft.flags:
            key = str(flag).strip().lower().replace("re.", "").replace("pattern.", "")
            if not key:
                continue
            if key not in _FLAG_NAMES:
                notes.append(f"Flag {flag!r} cannot be tested in Python and was ignored.")
            flags.append(str(flag).strip())
            py_flags |= _FLAG_NAMES.get(key, 0)
        if flavor == "go" and flags:
            inline = "".join(f for f in flags if f in "imsU")
            if inline:
                pattern = f"(?{inline}){pattern}"
                notes.append(f"Go has no flags argument; the flags were put inline as (?{inline}).")
            flags = []
        if flavor != "python":
            py_flags |= re.A
            notes.append(f"\\d, \\w and \\b are ASCII-only in {flavor}, so the tests used re.ASCII.")
        py_pattern, untestable, flavor_errors = to_python_regex(pattern, flavor, bool(py_flags & re.M))
        failures += [f"not valid {flavor}: {e}" for e in flavor_errors]
        result: Dict[str, Any] = {"pattern": pattern, "flags": flags, "flavor": flavor, "match_mode": mode,
                                  "explanation": [p.model_dump() for p in draft.explanation][:30],
                                  "usage": clip(draft.usage, 400), "caveats": [clip(c, 300) for c in draft.caveats][:8]}
        if py_pattern != pattern:
            result["tested_as"] = py_pattern
        tested, results, passed = False, [], 0
        regex = None
        if untestable:
            notes.append("Not tested: " + "; ".join(untestable) + ".")
        else:
            try:
                with warnings.catch_warnings():
                    warnings.simplefilter("ignore")
                    regex = re.compile(py_pattern, py_flags)
            except re.error as exc:
                message = str(exc)
                if flavor == "python" or any(s in message for s in _STRUCTURAL):
                    failures.append(f"does not compile: {message}")
                else:
                    notes.append(f"Not tested: Python cannot compile the translated pattern ({message}).")
        if regex is not None:
            risk = backtracking_risk(py_pattern, py_flags)
            if risk:
                failures.append(f"risks catastrophic backtracking: {risk}")
                regex = None
        if regex is not None:
            tested = True
            cases = [(s, True) for s in positives] + [(s, False) for s in negatives]
            searched = _search_all(regex, [text for text, _ in cases], 1.0)
            for (text, expected), (status, match) in zip(cases, searched, strict=False):
                if status != "ok":
                    results.append({"text": clip(text, 80), "expected": "match" if expected else "no match",
                                    "result": status, "passed": False})
                    failures.append(f"{text!r}: {status}")
                    break
                full = match is not None and match.start() == 0 and match.end() == len(text)
                if match is None:
                    outcome = "no match"
                else:
                    outcome = "match" if full or mode == "search" else f"partial match {match.group(0)!r}"
                ok = (outcome == "match") if expected else match is None
                passed += ok
                results.append({"text": clip(text, 80), "expected": "match" if expected else "no match",
                                "result": clip(outcome, 120), "passed": ok})
                if not ok:
                    failures.append(f"{text!r} should {'match' if expected else 'not match'} but gave {outcome}")
        result.update({"results": results[:2 * MAX_EXAMPLES], "tested": tested,
                       "all_passed": tested and not failures and len(results) == len(positives) + len(negatives),
                       "notes": notes})
        if failures:
            result["failures"] = [clip(f, 200) for f in failures[:10]]
        return {"result": result, "failures": failures, "score": (passed - 100 * bool(flavor_errors))}


# =========================================================================== #
# Code_Translator_Tool
# =========================================================================== #
TARGETS = ("python", "javascript", "typescript", "java", "go", "csharp", "rust", "kotlin", "ruby", "php", "c", "cpp")
_ALIASES = {"py": "python", "python3": "python", "js": "javascript", "node": "javascript", "nodejs": "javascript",
            "ts": "typescript", "c#": "csharp", "cs": "csharp", "dotnet": "csharp", "c++": "cpp", "cxx": "cpp",
            "golang": "go", "rs": "rust", "kt": "kotlin", "rb": "ruby"}
_RUNNABLE = ("python", "javascript", "go", "java", "c", "cpp")
_EXTENSIONS = {"python": "py", "javascript": "js", "typescript": "ts", "java": "java", "go": "go", "csharp": "cs",
               "rust": "rs", "kotlin": "kt", "ruby": "rb", "php": "php", "c": "c", "cpp": "cpp"}
_SOURCE_HINTS = [
    ("python", r"^\s*def \w+\(.*\)\s*(->.*)?:\s*$|^\s*(from [\w.]+ )?import \w+|\bself\.|^\s*elif\b"),
    ("typescript", r":\s*(string|number|boolean)\b|\binterface \w+ \{|\btype \w+ = "),
    ("javascript", r"\bconsole\.log|\bfunction \w+\(|\b(const|let) \w+ =|=>|module\.exports|require\("),
    ("java", r"System\.out\.print|\bpublic (static |final )*(class|void|int|String)\b|import java\."),
    ("csharp", r"\busing System|Console\.Write|\bnamespace \w+"),
    ("go", r"^package \w+|\bfunc \w+\(|:=|fmt\.Print"),
    ("rust", r"\bfn \w+\(|\blet mut\b|println!\(|\bimpl\b"),
    ("kotlin", r"\bfun \w+\(|\bval \w+|\bprintln\("),
    ("php", r"<\?php|\$\w+\s*=|\becho\b"),
    ("ruby", r"^\s*end\s*$|\bputs\b|\.each do\b"),
    ("cpp", r"#include <iostream>|\bstd::|\bcout\s*<<|\btemplate\s*<"),
    ("c", r"#include <stdio\.h>|\bprintf\(|\bmalloc\("),
]


def normalize_language(value: str) -> str:
    value = (value or "").strip().lower()
    return _ALIASES.get(value, value)


def detect_language(code: str) -> str:
    scores = {name: len(re.findall(pattern, code[:20000], re.M)) for name, pattern in _SOURCE_HINTS}
    if scores["typescript"] and scores["javascript"]:
        scores["typescript"] += scores["javascript"]
    if scores["cpp"]:
        scores["cpp"] += scores["c"]
    name, score = max(scores.items(), key=lambda kv: kv[1])
    return name if score else ""


class ApiMapping(BaseModel):
    source: str
    target: str
    note: str


class Translation(BaseModel):
    source_language: str
    translated_code: str = Field(description="The complete translated program, no markdown fences")
    dependencies: List[str] = Field(description="Packages or imports the target needs beyond the standard library")
    api_mappings: List[ApiMapping]
    behavior_differences: List[str]
    caveats: List[str]
    run_instructions: str


class Code_Translator_Tool(BaseTool):
    tool_category = "Software engineering"
    require_llm_engine = True
    load_with_all = False

    def __init__(self, model_string: Optional[str] = None) -> None:
        super().__init__(
            tool_name="Code_Translator_Tool",
            tool_description=(
                "Translates code from one programming language to another (python, javascript, typescript, java, "
                "go, csharp, rust, kotlin, ruby, php, c, cpp), preserving behavior and writing idiomatic target "
                "code, with library/API mappings and behavior differences (integer division, overflow, null "
                "handling, async). Python output is syntax-checked. To run or test the result, pass it to "
                "Code_Runner_Tool."),
            tool_version="1.0.0",
            input_types={
                "code": "str - The code to translate (at most 60,000 characters; best under ~300 lines).",
                "target_language": "str - python, javascript, typescript, java, go, csharp, rust, kotlin, ruby, "
                                   "php, c or cpp.",
                "source_language": "str - The source language (optional; detected if empty).",
                "instructions": "str - Extra requirements (optional), e.g. 'Java 17, no external libraries'.",
            },
            output_type=("dict - {'translated_code', 'source_language', 'target_language', 'dependencies', "
                         "'api_mappings': [{'source', 'target', 'note'}], 'behavior_differences', 'caveats', "
                         "'run_instructions', 'syntax_check', 'next_step'}; {'error': ...} on failure."),
            demo_commands=[
                {"command": 'execution = tool.execute(code="def mean(xs):\\n    return sum(xs) // len(xs)", '
                            'target_language="go")',
                 "description": "Translate a Python function to Go."},
                {"command": 'execution = tool.execute(code="const total = items.reduce((s, x) => s + x.price, 0);", '
                            'target_language="python", source_language="javascript")',
                 "description": "Translate JavaScript to Python (syntax-checked)."},
                {"command": 'execution = tool.execute(code=java_source, target_language="kotlin", '
                            'instructions="use data classes")',
                 "description": "Translate Java to idiomatic Kotlin."},
            ],
            user_metadata={
                "limitation": ("It does not run the code: behavior is preserved by the model's reading, and only "
                               "Python output is syntax-checked. Very long inputs may be cut off; third-party "
                               "libraries are mapped to the closest equivalents, which can differ."),
                "best_practice": ("Translate one module or function at a time, then run the result with "
                                  "Code_Runner_Tool (python, javascript, go, java, c, cpp) and compare outputs; read "
                                  "behavior_differences before relying on it."),
            },
            model_string=model_string,
        )

    def execute(self, code: str = "", target_language: str = "", source_language: str = "",
                instructions: str = "") -> Dict[str, Any]:
        code = code if isinstance(code, str) else str(code or "")
        if not code.strip():
            return error_result("Give the code to translate in 'code'.")
        if len(code) > MAX_INPUT:
            return error_result(f"The code is {len(code):,} characters; translate at most {MAX_INPUT:,} at a time.")
        target = normalize_language(target_language)
        if target not in TARGETS:
            return error_result(f"target_language must be one of {', '.join(TARGETS)}.")
        source = normalize_language(source_language) or detect_language(code)
        if source == target:
            return error_result(f"The code already looks like {target}; give source_language if it is not.")
        prompt = (
            f"Translate this {source or 'code (detect the language)'} code to {target}.\n"
            "- Preserve behavior exactly (outputs, edge cases, error handling), but write idiomatic "
            f"{target} with its standard library; keep names recognizable and comments where useful.\n"
            "- Watch integer division and overflow, null/None/undefined handling, string/char encoding, "
            "collections ordering, exceptions vs error returns, and async/concurrency semantics.\n"
            "- Return the complete code (no fences), every library/API mapping you used, behavior differences that "
            "remain, caveats, dependencies and how to run it.\n"
            + (f"- Extra requirements: {clip(instructions, 2000)}\n" if (instructions or "").strip() else "")
            + f"\nCODE:\n{code}")
        reply = ask_llm(self.model_string, prompt, schema=Translation, max_tokens=6000)
        if not isinstance(reply, Translation):
            return error_result("The model did not return a translation (the output may have been cut off; "
                                f"translate a smaller part): {clip(reply, 200)}")
        translated = _strip_fences(reply.translated_code)
        check: Dict[str, Any] = {"checked": False, "note": f"No syntax check for {target}; run it with "
                                                          "Code_Runner_Tool." if target in _RUNNABLE else
                                 f"No syntax check for {target}."}
        attempts = 1
        if target == "python":
            error = _python_syntax_error(translated)
            if error and time_left(60.0) > 20:
                attempts = 2
                fix = ask_llm(self.model_string, prompt + f"\n\nYour previous translation has a syntax error "
                              f"({error}):\n{clip(translated, 20000)}\nReturn the corrected translation.",
                              schema=Translation, max_tokens=6000)
                if isinstance(fix, Translation) and not _python_syntax_error(_strip_fences(fix.translated_code)):
                    reply, translated, error = fix, _strip_fences(fix.translated_code), None
            check = {"checked": True, "ok": error is None} | ({"error": error} if error else {})
        result: Dict[str, Any] = {
            "translated_code": clip(translated, OUTPUT_LIMIT),
            "source_language": normalize_language(reply.source_language) or source, "target_language": target,
            "dependencies": [clip(d, 120) for d in reply.dependencies][:15],
            "api_mappings": [m.model_dump() for m in reply.api_mappings][:25],
            "behavior_differences": [clip(d, 300) for d in reply.behavior_differences][:12],
            "caveats": [clip(c, 300) for c in reply.caveats][:10],
            "run_instructions": clip(reply.run_instructions, 500), "syntax_check": check, "attempts": attempts,
        }
        if target in _RUNNABLE:
            result["next_step"] = f"Run or test it with Code_Runner_Tool (language='{target}')."
        if len(translated) > OUTPUT_LIMIT:
            result["file"] = _save_long(self, translated, "translation", _EXTENSIONS[target])
            result["note"] = "The code was clipped here; the full translation is in 'file'."
        return result


def _python_syntax_error(code: str) -> Optional[str]:
    try:
        with warnings.catch_warnings():
            warnings.simplefilter("ignore")
            ast.parse(code)
        return None
    except SyntaxError as exc:
        return f"line {exc.lineno}: {exc.msg}"
    except ValueError as exc:
        return str(exc)


__all__ = ["API_Docs_Writer_Tool", "Regex_Writer_Tool", "Code_Translator_Tool", "extract_python",
           "to_python_regex", "backtracking_risk"]
