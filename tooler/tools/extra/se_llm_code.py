"""Code tools that call the solver's model: unit test generation, code explanation, and snippet or diff review.

* Unit_Test_Generator_Tool writes a complete test file (pytest, Jest, JUnit 5, go test, xUnit, RSpec, cargo test,
  PHPUnit, or a framework that is named) for Python, JavaScript, TypeScript, Java, Go, C#, Ruby, Rust or PHP code.
* Code_Explainer_Tool explains code for a beginner, intermediate or expert reader, step by step by line ranges.
* Code_Snippet_Review_Tool reviews a snippet or a unified diff: findings with concrete fixes, strengths, a verdict.

No external service and no key: the only call is to the solver's model, and nothing is executed. Python code is
parsed with ``ast`` first, so prompts list the real function, class and method names; generated Python tests are
checked to parse and to use only names that exist in the code (one retry if not). Code is limited to 60,000
characters.
"""

from __future__ import annotations

import ast
import builtins
import itertools
import keyword
import os
import re
import textwrap
import time
from typing import Any, Dict, Iterator, List, Literal, Optional, Set, Tuple

from pydantic import BaseModel

from ..base import BaseTool, time_left
from ._common import ask_llm, clip, error_result

MAX_CODE = 60_000
MAX_TEXT = 2_000  # focus and context strings
SCAN_LINES = 600  # the language and name heuristics read at most this many lines...
SCAN_LINE_CHARS = 400  # ...of at most this many characters each
TEST_CODE_LIMIT = 12_000
MAX_PROBLEMS = 12

LANGUAGES = ("python", "javascript", "typescript", "java", "go", "csharp", "ruby", "rust", "php")
LANGUAGE_NAMES = {"python": "Python", "javascript": "JavaScript", "typescript": "TypeScript", "java": "Java",
                  "go": "Go", "csharp": "C#", "ruby": "Ruby", "rust": "Rust", "php": "PHP", "cpp": "C++",
                  "c": "C", "kotlin": "Kotlin", "swift": "Swift", "bash": "Bash", "sql": "SQL"}
LANGUAGE_ALIASES = {
    "py": "python", "python3": "python", "py3": "python",
    "js": "javascript", "node": "javascript", "nodejs": "javascript", "node.js": "javascript", "jsx": "javascript",
    "ecmascript": "javascript", "es6": "javascript",
    "ts": "typescript", "tsx": "typescript",
    "golang": "go",
    "c#": "csharp", "cs": "csharp", "c sharp": "csharp", "dotnet": "csharp", ".net": "csharp",
    "rb": "ruby", "rs": "rust",
    "c++": "cpp", "cxx": "cpp", "cc": "cpp", "sh": "bash", "shell": "bash", "zsh": "bash", "kt": "kotlin",
}
EXTENSIONS = {
    "py": "python", "pyi": "python", "js": "javascript", "mjs": "javascript", "cjs": "javascript",
    "jsx": "javascript", "ts": "typescript", "tsx": "typescript", "mts": "typescript", "java": "java", "go": "go",
    "cs": "csharp", "rb": "ruby", "rs": "rust", "php": "php", "c": "c", "h": "c", "cpp": "cpp", "cc": "cpp",
    "cxx": "cpp", "hpp": "cpp", "kt": "kotlin", "swift": "swift", "sh": "bash", "bash": "bash", "sql": "sql",
}

DEFAULT_FRAMEWORKS = {"python": "pytest", "javascript": "jest", "typescript": "jest", "java": "JUnit 5",
                      "go": "go test", "csharp": "xUnit", "ruby": "RSpec", "rust": "cargo test", "php": "PHPUnit"}
JS_TS = ("javascript", "typescript")
FRAMEWORKS = {
    "pytest": ("python",), "unittest": ("python",),
    "jest": JS_TS, "vitest": JS_TS, "mocha": JS_TS, "jasmine": JS_TS, "node:test": JS_TS,
    "JUnit 5": ("java", "kotlin"), "JUnit 4": ("java", "kotlin"), "TestNG": ("java", "kotlin"),
    "go test": ("go",), "testify": ("go",),
    "xUnit": ("csharp",), "NUnit": ("csharp",), "MSTest": ("csharp",),
    "RSpec": ("ruby",), "Minitest": ("ruby",),
    "cargo test": ("rust",),
    "PHPUnit": ("php",), "Pest": ("php",),
}
_FRAMEWORK_KEYS = {re.sub(r"[^a-z0-9:]", "", name.lower()): name for name in FRAMEWORKS}
_FRAMEWORK_KEYS.update({"junit": "JUnit 5", "jupiter": "JUnit 5", "junitjupiter": "JUnit 5", "gotest": "go test",
                        "testing": "go test", "xunitnet": "xUnit", "cargo": "cargo test", "rusttest": "cargo test",
                        "nodetest": "node:test", "pytests": "pytest", "pyunit": "unittest", "spec": "RSpec"})
RUN_HINTS = {
    "jest": "npm install --save-dev jest, then: npx jest {file}",
    "javascript": "npx jest {file}",
    "typescript": "npm install --save-dev jest ts-jest @types/jest typescript && npx ts-jest config:init, "
                  "then: npx jest {file}",
    "java": "Add org.junit.jupiter:junit-jupiter as a test dependency, put the file under src/test/java, then: "
            "mvn test (or gradle test)",
    "go": "Put {file} next to the code in the same package, then: go test ./...",
    "csharp": "dotnet new xunit -o Tests, reference the project under test, add {file}, then: dotnet test",
    "ruby": "gem install rspec, then: rspec {file}",
    "rust": "Append the tests module to the source file (or put it in tests/), then: cargo test",
    "php": "composer require --dev phpunit/phpunit, then: vendor/bin/phpunit {file}",
}

AUDIENCES = ("beginner", "intermediate", "expert")
AUDIENCE_ALIASES = {"novice": "beginner", "newbie": "beginner", "junior": "beginner", "basic": "beginner",
                    "student": "beginner", "beginners": "beginner", "simple": "beginner", "mid": "intermediate",
                    "medium": "intermediate", "average": "intermediate", "default": "intermediate",
                    "advanced": "expert", "senior": "expert", "experts": "expert", "pro": "expert"}
AUDIENCE_GUIDE = {
    "beginner": "The reader is new to programming: use plain words, define every technical term the first time, "
                "and say what each language construct does. No unexplained jargon.",
    "intermediate": "The reader knows the language basics: focus on what the code does and why, its idioms, data "
                    "flow and design choices.",
    "expert": "The reader is an experienced engineer: be concise and focus on design, invariants, edge cases, "
              "complexity, concurrency, error handling and performance.",
}
SEVERITIES = ("critical", "high", "medium", "low")
VERDICTS = ("approve", "approve with suggestions", "request changes")
SYSTEM_PROMPT = ("You are a senior software engineer. You are precise, you never invent functions, files or "
                 "behavior that the given code does not show, and you answer in the requested structure.")

BUILTIN_NAMES: Set[str] = set(dir(builtins)) | {"__file__", "__builtins__", "__annotations__", "__path__"}
KEYWORDS: Set[str] = set(keyword.kwlist) | set(getattr(keyword, "softkwlist", []))


# --------------------------------------------------------------------------- #
# Response schemas
# --------------------------------------------------------------------------- #
class UnitTestCase(BaseModel):
    name: str
    checks: str


class UnitTestFile(BaseModel):
    test_file_name: str
    test_code: str
    test_cases: List[UnitTestCase]
    how_to_run: str
    notes: List[str]


class WalkthroughStep(BaseModel):
    start_line: int
    end_line: int
    explanation: str


class KeyConcept(BaseModel):
    name: str
    explanation: str


class Complexity(BaseModel):
    time: str
    space: str
    reasoning: str


class Pitfall(BaseModel):
    line: Optional[int]
    issue: str
    suggestion: str


class CodeExplanation(BaseModel):
    summary: str
    walkthrough: List[WalkthroughStep]
    key_concepts: List[KeyConcept]
    complexity: Complexity
    pitfalls: List[Pitfall]


class ReviewFinding(BaseModel):
    severity: Literal["critical", "high", "medium", "low"]
    category: Literal["bug", "security", "performance", "readability", "maintainability", "testing"]
    file: str
    line: Optional[int]
    issue: str
    fix: str


class CodeReview(BaseModel):
    summary: str
    findings: List[ReviewFinding]
    strengths: List[str]
    verdict: Literal["approve", "approve with suggestions", "request changes"]
    verdict_reason: str


# --------------------------------------------------------------------------- #
# Input handling
# --------------------------------------------------------------------------- #
_FENCE = re.compile(r"^\s*```[ \t]*([\w+#.-]*)[^\n]*\n(.*?)\n?```\s*$", re.S)


def strip_fences(text: str) -> Tuple[str, str]:
    """``text`` without a surrounding Markdown code fence, and the fence's language tag ('' if none)."""
    text = text or ""
    if text.lstrip().startswith("```"):
        match = _FENCE.match(text)
        if match:
            return match.group(2), match.group(1).lower()
    return text, ""


def coerce_text(value: Any) -> str:
    """Model input as a string: lists of lines are joined, None becomes ''."""
    if value is None:
        return ""
    if isinstance(value, (list, tuple)):
        return "\n".join(str(item) for item in value)
    return str(value)


def read_code(code: Any) -> Tuple[str, str, Optional[str]]:
    """(code, fence language tag, error message) for the ``code`` argument."""
    text, tag = strip_fences(coerce_text(code).replace("\r\n", "\n"))
    if not text.strip():
        return "", tag, "Give the code to work on in 'code'."
    if len(text) > MAX_CODE:
        return "", tag, (f"The code is {len(text):,} characters; at most {MAX_CODE:,} are accepted. Pass the part "
                         "that matters (for example one module or the functions in question).")
    return text.rstrip("\n"), tag, None


def normalize_language(value: str) -> str:
    """A canonical language name for ``value`` ('' if empty); unknown names come back lower-cased as given."""
    name = (value or "").strip().lower()
    name = LANGUAGE_ALIASES.get(name, name)
    if name.startswith("."):
        name = EXTENSIONS.get(name[1:], name[1:])
    return clip(name, 30) if name else ""


def language_label(language: str) -> str:
    return LANGUAGE_NAMES.get(language, language.capitalize() if language else "unknown language")


def normalize_framework(value: str) -> str:
    raw = (value or "").strip()
    if not raw:
        return ""
    return _FRAMEWORK_KEYS.get(re.sub(r"[^a-z0-9:]", "", raw.lower()), clip(raw, 40))


def _scan_text(code: str) -> str:
    return "\n".join(line[:SCAN_LINE_CHARS] for line in code.splitlines()[:SCAN_LINES])


_SIGNAL_SOURCES: Dict[str, List[Tuple[str, int]]] = {
    "python": [
        (r"^\s*(?:async\s+)?def\s+\w+\s*\(.*\)\s*(?:->\s*[^:\n]+)?:\s*(?:#.*)?$", 3),
        (r"^\s*class\s+\w+(?:\([^)\n]*\))?:\s*$", 3),
        (r"^\s*(?:from\s+[\w.]+\s+)?import\s+[\w.]+(?:\s+as\s+\w+)?(?:\s*,\s*[\w.]+)*\s*$", 1),
        (r"^\s*elif\b", 3),
        (r"__name__\s*==\s*['\"]__main__['\"]", 4),
        (r"\bself\.\w+", 1),
        (r"\"\"\"|'''", 2),
        (r"\bprint\(", 1),
        (r"^\s*except(?:\s+[\w.]+(?:\s+as\s+\w+)?)?:\s*$", 3),
    ],
    "javascript": [
        (r"^\s*(?:export\s+)?(?:async\s+)?function\s*\*?\s*[\w$]*\s*\(", 2),
        (r"^\s*(?:export\s+)?(?:const|let)\s+[\w${}\[\], ]+\s*=", 2),
        (r"^\s*var\s+[\w$]+\s*=", 1),
        (r"=>", 1),
        (r"\bconsole\.\w+\(", 3),
        (r"\brequire\(\s*['\"]", 3),
        (r"\bmodule\.exports\b|\bexports\.\w+\s*=", 3),
        (r"^\s*import\s+.+\s+from\s+['\"]", 3),
        (r"^\s*export\s+(?:default|const|function|class)\b", 2),
        (r"===|!==", 1),
        (r"\b(?:document|window)\.\w+", 2),
    ],
    "typescript_extra": [
        (r"^\s*(?:export\s+)?interface\s+\w+(?:<[^>\n]*>)?\s*(?:extends\s+[^{\n]+)?\{", 3),
        (r"^\s*(?:export\s+)?type\s+\w+(?:<[^>\n]*>)?\s*=", 3),
        (r"[(,]\s*\w+\??\s*:\s*(?:string|number|boolean|any|unknown|void|never)\b", 3),
        (r"\)\s*:\s*(?:string|number|boolean|void|any|unknown|Promise<)", 3),
        (r"\bas\s+(?:const|string|number|any|unknown)\b", 2),
        (r"\b(?:private|public|protected)\s+readonly\b", 2),
    ],
    "java": [
        (r"^\s*package\s+[\w.]+\s*;", 4),
        (r"^\s*import\s+(?:static\s+)?[\w.]+(?:\.\*)?\s*;", 3),
        (r"\bSystem\.(?:out|err)\.print", 4),
        (r"public\s+static\s+void\s+main\s*\(\s*String", 5),
        (r"^\s*(?:public|private|protected)\s+(?:static\s+)?(?:final\s+)?(?:abstract\s+)?"
         r"(?:class|interface|enum|record)\s+\w+", 2),
        (r"@Override\b|@Test\b", 2),
        (r"\bString\s+\w+\s*[=;,)]|\bString\[\]", 2),
        (r"\bnew\s+(?:ArrayList|HashMap|HashSet|LinkedList|TreeMap)\b", 3),
        (r"\bthrows\s+\w+", 3),
        (r"\bfinal\s+\w+\s+\w+\s*=", 1),
    ],
    "csharp": [
        (r"^\s*using\s+System(?:\.[\w.]+)?\s*;", 5),
        (r"^\s*using\s+[\w.]+\s*;", 2),
        (r"^\s*namespace\s+[\w.]+\s*[{;]?\s*$", 3),
        (r"\bConsole\.Write(?:Line)?\(", 4),
        (r"\{\s*get\s*;", 4),
        (r"\basync\s+Task\b|\bTask<", 3),
        (r"\bstring\s+\w+\s*[=;,)]|\bstring\[\]", 2),
        (r"\bpublic\s+(?:override|virtual|sealed|partial)\b|\binternal\s+(?:class|static|sealed)\b", 3),
        (r"^\s*\[(?:Fact|Theory|Test|TestMethod|HttpGet|HttpPost|Serializable)\b", 3),
        (r"\bvar\s+\w+\s*=\s*new\b", 2),
    ],
    "go": [
        (r"^\s*package\s+\w+\s*$", 4),
        (r"^\s*func\s+(?:\([^)\n]*\)\s*)?\w+\s*\(", 4),
        (r":=", 2),
        (r"\bfmt\.\w+\(", 4),
        (r"^\s*import\s*\(\s*$|^\s*import\s+\"[\w./-]+\"", 3),
        (r"\berr\s*!=\s*nil\b", 5),
        (r"^\s*type\s+\w+\s+(?:struct|interface)\s*\{", 4),
    ],
    "ruby": [
        (r"^\s*def\s+(?:self\.)?\w+[?!=]?(?:\s*\(.*\))?\s*$", 2),
        (r"^\s*end\s*$", 2),
        (r"\bputs\s", 3),
        (r"^\s*require(?:_relative)?\s+['\"]", 4),
        (r"\battr_(?:accessor|reader|writer)\b", 4),
        (r"\bdo\s*\|[^|\n]*\|", 4),
        (r"^\s*module\s+[A-Z]\w*\s*$", 3),
        (r"^\s*class\s+[A-Z]\w*(?:\s*<\s*[A-Z][\w:]*)?\s*$", 2),
        (r"\.each\b|\.map\s*\{", 1),
        (r"^\s*@\w+\s*=", 1),
    ],
    "rust": [
        (r"^\s*(?:pub(?:\([^)\n]*\))?\s+)?(?:async\s+)?(?:const\s+)?(?:unsafe\s+)?fn\s+\w+", 4),
        (r"\blet\s+mut\b", 4),
        (r"^\s*use\s+(?:std|crate|super|self)::", 4),
        (r"^\s*impl(?:<[^>\n]*>)?\s+\w+", 4),
        (r"#\[(?:derive|test|cfg)\b", 4),
        (r"\b(?:println|eprintln|vec|format|assert_eq|assert|panic|write|writeln)!\s*[(\[{]", 4),
        (r"->\s*(?:Self|Result<|Option<|Vec<|&?str\b|String\b|bool\b|[ui](?:8|16|32|64|128|size)\b)", 2),
        (r"&mut\s|&self\b", 3),
    ],
    "php": [
        (r"\$this->", 4),
        (r"\$\w+\s*=", 2),
        (r"^\s*(?:(?:public|private|protected)\s+)?(?:static\s+)?function\s+\w+\s*\(", 1),
        (r"\becho\s", 2),
        (r"^\s*namespace\s+[\w\\]+\\\w+\s*;", 3),
        (r"^\s*use\s+[\w\\]+\\\w+\s*;", 3),
        (r"\barray\(", 2),
    ],
}
_SIGNALS = {lang: [(re.compile(src, re.M), weight) for src, weight in sources]
            for lang, sources in _SIGNAL_SOURCES.items()}


def parse_python(code: str) -> Tuple[Optional[ast.Module], Optional[str]]:
    """The module's syntax tree (also for code indented as a whole), or the syntax error as text."""
    try:
        return ast.parse(code), None
    except SyntaxError as exc:
        first = f"line {exc.lineno}: {exc.msg}"
    except (ValueError, RecursionError, MemoryError) as exc:
        return None, f"{type(exc).__name__}: {exc}"
    try:
        return ast.parse(textwrap.dedent(code)), None
    except (SyntaxError, ValueError, RecursionError, MemoryError):
        return None, first


def detect_language(code: str) -> str:
    """The most likely of :data:`LANGUAGES` for ``code`` from simple signals, or '' if unclear."""
    text = _scan_text(code)
    if re.search(r"<\?php", text):
        return "php"
    scores: Dict[str, int] = {}
    for lang, signals in _SIGNALS.items():
        scores[lang] = sum(weight * sum(1 for _ in itertools.islice(pattern.finditer(text), 3))
                           for pattern, weight in signals)
    extra = scores.pop("typescript_extra")
    scores["typescript"] = scores["javascript"] + extra if extra else 0
    tree, _ = parse_python(code) if scores["python"] else (None, None)
    if tree is not None and any(isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef, ast.Import,
                                                   ast.ImportFrom)) for node in tree.body):
        scores["python"] += 6
    ranked = sorted(scores.items(), key=lambda item: -item[1])
    best, score = ranked[0]
    if score < 2 or score == ranked[1][1]:
        return ""
    return best


def language_from_path(path: str) -> str:
    name = os.path.basename(path or "")
    return EXTENSIONS.get(name.rsplit(".", 1)[-1].lower(), "") if "." in name else ""


def resolve_language(language: str, code: str, tag: str = "") -> str:
    """The language given (normalized), else the code fence's tag, else a guess from the code ('' if unclear)."""
    return normalize_language(language) or normalize_language(tag) or detect_language(code)


def numbered(code: str) -> str:
    lines = code.split("\n")
    width = len(str(len(lines)))
    return "\n".join(f"{number:>{width}} | {line}" for number, line in enumerate(lines, 1))


# --------------------------------------------------------------------------- #
# Python outlines and checks
# --------------------------------------------------------------------------- #
def _is_main_guard(node: ast.AST) -> bool:
    if not isinstance(node, ast.If) or not isinstance(node.test, ast.Compare):
        return False
    parts = [node.test.left, *node.test.comparators]
    return any(isinstance(p, ast.Name) and p.id == "__name__" for p in parts) and \
        any(isinstance(p, ast.Constant) and p.value == "__main__" for p in parts)


def module_statements(tree: ast.Module) -> Iterator[ast.stmt]:
    """Module-level statements, including those inside top-level if/try/with/for blocks (not the main guard)."""
    stack: List[ast.stmt] = list(reversed(tree.body))
    while stack:
        node = stack.pop()
        if _is_main_guard(node):
            continue
        yield node
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            continue
        children: List[ast.stmt] = []
        for field in ("body", "orelse", "finalbody"):
            value = getattr(node, field, None)
            if isinstance(value, list):
                children += [child for child in value if isinstance(child, ast.stmt)]
        for handler in getattr(node, "handlers", None) or []:
            children += handler.body
        stack.extend(reversed(children))


def _unparse(node: Optional[ast.AST], limit: int = 120) -> str:
    if node is None:
        return ""
    try:
        return clip(ast.unparse(node), limit)
    except Exception:  # unparse can fail on odd trees; the outline then just shows less
        return "..."


def _decorator_names(node: Any) -> List[str]:
    return [_unparse(d.func if isinstance(d, ast.Call) else d, 60) for d in node.decorator_list]


def _signature(node: Any) -> str:
    text = f"{node.name}({_unparse(node.args, 160)})"
    if node.returns is not None:
        text += f" -> {_unparse(node.returns, 60)}"
    if isinstance(node, ast.AsyncFunctionDef):
        text = "async " + text
    decorators = _decorator_names(node)
    if decorators:
        text = " ".join("@" + d for d in decorators[:3]) + " " + text
    return clip(text, 240)


def _span(node: ast.AST) -> str:
    start = getattr(node, "lineno", 0)
    end = getattr(node, "end_lineno", None) or start
    return f"{start}-{end}" if end != start else str(start)


def _target_names(target: ast.AST) -> List[str]:
    return [n.id for n in ast.walk(target) if isinstance(n, ast.Name)]


def _class_members(node: ast.ClassDef) -> Tuple[List[str], List[str]]:
    """(method names, attribute names) of a class: class-level names, nested classes and self.<x> assignments."""
    methods: List[str] = []
    attributes: List[str] = []
    for item in node.body:
        if isinstance(item, (ast.FunctionDef, ast.AsyncFunctionDef)):
            methods.append(item.name)
            for sub in ast.walk(item):
                if isinstance(sub, ast.Attribute) and isinstance(sub.ctx, ast.Store) and \
                        isinstance(sub.value, ast.Name) and sub.value.id == "self" and sub.attr not in attributes:
                    attributes.append(sub.attr)
        elif isinstance(item, ast.ClassDef):
            attributes.append(item.name)
        elif isinstance(item, (ast.Assign, ast.AnnAssign)):
            for target in (item.targets if isinstance(item, ast.Assign) else [item.target]):
                attributes += [name for name in _target_names(target) if name not in attributes]
    return methods, attributes


def python_outline(tree: ast.Module) -> Dict[str, Any]:
    """Imports, functions, classes (with methods and attributes) and variables defined at module level."""
    imports: List[str] = []
    functions: List[Dict[str, str]] = []
    classes: List[Dict[str, Any]] = []
    variables: List[str] = []
    for node in module_statements(tree):
        if isinstance(node, ast.Import):
            imports += [a.name + (f" as {a.asname}" if a.asname else "") for a in node.names]
        elif isinstance(node, ast.ImportFrom):
            names = ", ".join(a.name + (f" as {a.asname}" if a.asname else "") for a in node.names)
            imports.append(clip(f"from {'.' * node.level}{node.module or ''} import {names}", 160))
        elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            functions.append({"name": node.name, "signature": _signature(node), "lines": _span(node)})
        elif isinstance(node, ast.ClassDef):
            _, attributes = _class_members(node)
            methods = [{"name": item.name, "signature": _signature(item), "lines": _span(item)}
                       for item in node.body if isinstance(item, (ast.FunctionDef, ast.AsyncFunctionDef))]
            entry: Dict[str, Any] = {"name": node.name, "bases": [_unparse(b, 60) for b in node.bases][:5],
                                     "lines": _span(node), "methods": methods[:40], "attributes": attributes[:40]}
            decorators = _decorator_names(node)
            if decorators:
                entry["decorators"] = decorators[:3]
            classes.append(entry)
        elif isinstance(node, (ast.Assign, ast.AnnAssign, ast.AugAssign)):
            for target in (node.targets if isinstance(node, ast.Assign) else [node.target]):
                variables += [name for name in _target_names(target) if name not in variables]
    outline: Dict[str, Any] = {"imports": imports[:40], "functions": functions[:60], "classes": classes[:30],
                               "variables": variables[:40]}
    if any(_is_main_guard(node) for node in tree.body):
        outline["main_guard"] = True
    return outline


def outline_text(outline: Dict[str, Any], limit: int = 6000) -> str:
    """The outline as short lines for a prompt."""
    lines: List[str] = []
    for function in outline.get("functions", []):
        lines.append(f"- function {function['signature']}  (lines {function['lines']})")
    for cls in outline.get("classes", []):
        bases = f"({', '.join(cls['bases'])})" if cls.get("bases") else ""
        lines.append(f"- class {cls['name']}{bases}  (lines {cls['lines']})")
        for method in cls.get("methods", []):
            lines.append(f"    - method {method['signature']}  (lines {method['lines']})")
        if cls.get("attributes"):
            lines.append(f"    - attributes: {', '.join(cls['attributes'])}")
    if outline.get("variables"):
        lines.append(f"- module variables: {', '.join(outline['variables'])}")
    if outline.get("imports"):
        lines.append(f"- imports: {'; '.join(outline['imports'])}")
    if outline.get("main_guard"):
        lines.append("- has an `if __name__ == '__main__':` block (it does not run on import)")
    return clip("\n".join(lines) or "- (no functions, classes or variables at module level)", limit)


def module_info(tree: ast.Module) -> Dict[str, Any]:
    """What a test may reference: module-level names, and for each class its members (None if not checkable)."""
    names: Set[str] = set()
    definitions: Set[str] = set()
    classes: Dict[str, ast.ClassDef] = {}
    for node in module_statements(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            names.add(node.name)
            definitions.add(node.name)
            if isinstance(node, ast.ClassDef):
                classes[node.name] = node
        elif isinstance(node, (ast.Import, ast.ImportFrom)):
            names.update(a.asname or a.name.split(".")[0] for a in node.names if a.name != "*")
        else:
            for sub in ast.walk(node):
                if isinstance(sub, ast.Name) and isinstance(sub.ctx, ast.Store):
                    names.add(sub.id)

    members: Dict[str, Optional[Set[str]]] = {}

    def resolve(name: str, seen: Set[str]) -> Optional[Set[str]]:
        if name in members:
            return members[name]
        node = classes[name]
        methods, attributes = _class_members(node)
        result: Optional[Set[str]] = set(methods) | set(attributes)
        dynamic = {"__getattr__", "__getattribute__"} & set(methods) or node.keywords or \
            any(d not in ("dataclass", "dataclasses.dataclass", "total_ordering", "functools.total_ordering")
                for d in _decorator_names(node))
        if dynamic:
            result = None
        for base in node.bases:
            base_name = _unparse(base, 60)
            if base_name == "object" or result is None:
                continue
            if base_name in classes and base_name not in seen:
                inherited = resolve(base_name, seen | {name})
                result = None if inherited is None else result | inherited
            else:
                result = None  # inherits from something we cannot see (Exception, Enum, a library class...)
        members[name] = result
        return result

    for name in classes:
        resolve(name, {name})
    return {"names": names, "definitions": definitions, "classes": members}


def _bound_names(tree: ast.AST) -> Set[str]:
    bound: Set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Name) and isinstance(node.ctx, (ast.Store, ast.Del)):
            bound.add(node.id)
        elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            bound.add(node.name)
        elif isinstance(node, ast.arg):
            bound.add(node.arg)
        elif isinstance(node, (ast.Import, ast.ImportFrom)):
            bound.update(a.asname or a.name.split(".")[0] for a in node.names if a.name != "*")
        elif isinstance(node, ast.ExceptHandler) and node.name:
            bound.add(node.name)
        elif isinstance(node, (ast.Global, ast.Nonlocal)):
            bound.update(node.names)
        elif isinstance(node, (ast.MatchAs, ast.MatchStar)) and node.name:
            bound.add(node.name)
        elif isinstance(node, ast.MatchMapping) and node.rest:
            bound.add(node.rest)
    return bound


def _is_module(name: str, module: str) -> bool:
    return name == module or name.endswith("." + module)


def check_python_tests(test_code: str, module: str, info: Optional[Dict[str, Any]]) -> List[str]:
    """Problems with a generated Python test file: syntax errors and names the code under test does not define."""
    try:
        tree = ast.parse(test_code)
    except SyntaxError as exc:
        return [f"The test file does not parse: line {exc.lineno}: {exc.msg}."]
    except (ValueError, RecursionError) as exc:
        return [f"The test file does not parse: {exc}."]
    if info is None:  # the code under test did not parse, so only the syntax can be checked
        return []
    names: Set[str] = info["names"]
    classes: Dict[str, Optional[Set[str]]] = info["classes"]
    problems: List[str] = []
    imported: Dict[str, str] = {}  # local name -> name in the module under test
    module_aliases: Set[str] = set()
    star = other_star = imports_module = False
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom):
            source = node.module or ""
            if source and _is_module(source, module):
                imports_module = True
                for alias in node.names:
                    if alias.name == "*":
                        star = True
                    elif alias.name not in names:
                        problems.append(f"`from {source} import {alias.name}`: the code defines no "
                                        f"`{alias.name}`.")
                    else:
                        imported[alias.asname or alias.name] = alias.name
            elif not source and node.level:
                for alias in node.names:
                    if alias.name == module:
                        imports_module = True
                        module_aliases.add(alias.asname or alias.name)
            elif any(alias.name == "*" for alias in node.names):
                other_star = True
        elif isinstance(node, ast.Import):
            for alias in node.names:
                if _is_module(alias.name, module):
                    imports_module = True
                    if alias.asname or alias.name == module:
                        module_aliases.add(alias.asname or alias.name)

    def called_class(func: ast.AST) -> Optional[str]:
        if isinstance(func, ast.Name) and imported.get(func.id) in classes:
            return imported[func.id]
        if isinstance(func, ast.Attribute) and isinstance(func.value, ast.Name) and \
                func.value.id in module_aliases and func.attr in classes:
            return func.attr
        return None

    instances: Dict[str, Optional[str]] = {}
    for node in ast.walk(tree):
        if isinstance(node, (ast.Assign, ast.AnnAssign)) and node.value is not None:
            targets = node.targets if isinstance(node, ast.Assign) else [node.target]
            if len(targets) != 1 or not isinstance(targets[0], ast.Name):
                continue
            cls = called_class(node.value.func) if isinstance(node.value, ast.Call) else None
            var = targets[0].id
            instances[var] = cls if instances.get(var, cls) == cls else None

    for node in ast.walk(tree):
        if isinstance(node, ast.Constant) and isinstance(node.value, str) and len(node.value) < 200:
            match = re.fullmatch(rf"{re.escape(module)}\.(\w+)(?:\.[\w.]+)?", node.value)
            if match and match.group(1) not in names:
                problems.append(f"'{node.value}' refers to `{match.group(1)}`, which the code does not define.")
        if not (isinstance(node, ast.Attribute) and isinstance(node.value, ast.Name)
                and isinstance(node.ctx, ast.Load)):
            continue
        base, attr = node.value.id, node.attr
        if base in module_aliases:
            if attr not in names:
                problems.append(f"`{base}.{attr}`: the code defines no `{attr}`.")
            continue
        cls = imported[base] if imported.get(base) in classes else instances.get(base)
        if cls and not attr.startswith("__"):
            members = classes.get(cls)
            if members is not None and attr not in members:
                problems.append(f"`{base}.{attr}`: class `{cls}` has no method or attribute `{attr}`.")

    if info["definitions"] and not imports_module:
        problems.append(f"The tests never import the code under test; import it with `from {module} import ...`.")
    for node in tree.body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)) and \
                node.name in info["definitions"]:
            problems.append(f"`{node.name}` is redefined in the test file; import it from `{module}` instead of "
                            "copying it.")
    if not other_star:
        bound = _bound_names(tree) | BUILTIN_NAMES | (names if star else set())
        for node in ast.walk(tree):
            if isinstance(node, ast.Name) and isinstance(node.ctx, ast.Load) and node.id not in bound:
                if node.id in names:
                    problems.append(f"`{node.id}` is used but not imported; add `from {module} import {node.id}`.")
                else:
                    problems.append(f"`{node.id}` is used but never defined or imported.")
    return list(dict.fromkeys(problems))[:MAX_PROBLEMS]


def python_test_functions(test_code: str) -> List[Tuple[str, str]]:
    """(name, first docstring line) of each test function, with Class.method for tests in classes."""
    try:
        tree = ast.parse(test_code)
    except (SyntaxError, ValueError, RecursionError):
        return []
    found: List[Tuple[str, str]] = []

    def doc(node: Any) -> str:
        text = ast.get_docstring(node) or ""
        return text.strip().split("\n", 1)[0] if text.strip() else ""

    for node in tree.body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name.startswith("test"):
            found.append((node.name, doc(node)))
        elif isinstance(node, ast.ClassDef):
            for item in node.body:
                if isinstance(item, (ast.FunctionDef, ast.AsyncFunctionDef)) and item.name.startswith("test"):
                    found.append((f"{node.name}.{item.name}", doc(item)))
    return found


# --------------------------------------------------------------------------- #
# Other languages: a regex scan for definitions
# --------------------------------------------------------------------------- #
_DEFINITION_SOURCES: Dict[str, List[str]] = {
    "javascript": [r"\bfunction\s*\*?\s*([A-Za-z_$][\w$]*)\s*\(", r"\bclass\s+([A-Za-z_$][\w$]*)",
                   r"\b(?:const|let|var)\s+([A-Za-z_$][\w$]*)\s*=\s*(?:async\s+)?(?:function\b|\([^)]*\)\s*=>|"
                   r"[A-Za-z_$][\w$]*\s*=>)",
                   r"^\s*(?:static\s+)?(?:async\s+)?([A-Za-z_$][\w$]*)\s*\([^)]*\)\s*\{"],
    "java": [r"\b(?:class|interface|enum|record)\s+(\w+)",
             r"^\s*(?:(?:public|private|protected|static|final|abstract|synchronized|default)\s+)+"
             r"(?:<[^>]+>\s+)?[\w<>\[\],.?]+\s+(\w+)\s*\("],
    "csharp": [r"\b(?:class|interface|enum|struct|record)\s+(\w+)",
               r"^\s*(?:(?:public|private|protected|internal|static|virtual|override|async|sealed|abstract)\s+)+"
               r"[\w<>\[\],.?]+\s+(\w+)\s*[(<]"],
    "go": [r"^func\s+(?:\([^)]*\)\s*)?(\w+)", r"^type\s+(\w+)\s"],
    "ruby": [r"^\s*def\s+(?:self\.)?(\w+[?!=]?)", r"^\s*(?:class|module)\s+([A-Z]\w*)"],
    "rust": [r"\bfn\s+(\w+)", r"\b(?:struct|enum|trait|type)\s+([A-Z]\w*)", r"^\s*impl(?:<[^>]*>)?\s+(\w+)"],
    "php": [r"\bfunction\s+(\w+)\s*\(", r"\b(?:class|interface|trait|enum)\s+(\w+)"],
}
_DEFINITION_SOURCES["typescript"] = _DEFINITION_SOURCES["javascript"] + [
    r"\b(?:interface|type|enum)\s+([A-Za-z_$][\w$]*)"]
_DEFINITIONS = {lang: [re.compile(src, re.M) for src in sources] for lang, sources in _DEFINITION_SOURCES.items()}
_NOT_NAMES = {"if", "for", "while", "switch", "catch", "return", "function", "new", "else", "do", "try", "main"}


def regex_definitions(code: str, language: str, limit: int = 80) -> List[str]:
    """Function, class and type names found by a regex scan (other languages than Python; may be incomplete)."""
    found: List[str] = []
    text = _scan_text(code)
    for pattern in _DEFINITIONS.get(language, []):
        for match in pattern.finditer(text):
            name = match.group(1)
            if name and name not in found and name not in _NOT_NAMES:
                found.append(name)
            if len(found) >= limit:
                return found
    return found


# --------------------------------------------------------------------------- #
# Diffs
# --------------------------------------------------------------------------- #
_HUNK = re.compile(r"^@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@")


def looks_like_diff(text: str) -> bool:
    return any(_HUNK.match(line) for line in text.split("\n")[:SCAN_LINES * 10])


def _diff_path(raw: str) -> str:
    path = raw.strip().split("\t", 1)[0].strip()
    if path.startswith(("a/", "b/")):
        path = path[2:]
    return path


def parse_diff(text: str) -> List[Dict[str, Any]]:
    """Files of a unified diff: {'file', 'lines': [(new line number or None, marker, text)]}."""
    files: List[Dict[str, Any]] = []
    current: Optional[Dict[str, Any]] = None
    old_left = new_left = 0
    number = 0
    old_path = ""
    for line in text.split("\n"):
        if old_left > 0 or new_left > 0:
            marker = line[:1]
            if marker == "\\":
                continue
            if marker == "-":
                old_left -= 1
                current["lines"].append((None, "-", line[1:]))
                continue
            if marker == "+":
                new_left -= 1
                current["lines"].append((number, "+", line[1:]))
                number += 1
                continue
            if marker in (" ", ""):
                old_left -= 1
                new_left -= 1
                current["lines"].append((number, " ", line[1:]))
                number += 1
                continue
            old_left = new_left = 0  # malformed hunk: fall through to header parsing
        if line.startswith("diff --git "):
            parts = line.split(" b/", 1)
            current = {"file": parts[1].strip() if len(parts) == 2 else "", "lines": []}
            files.append(current)
            old_path = ""
        elif line.startswith("--- "):
            old_path = _diff_path(line[4:])
        elif line.startswith("+++ "):
            new_path = _diff_path(line[4:])
            path = old_path if new_path == "/dev/null" else new_path
            if current is None or current["lines"]:
                current = {"file": path, "lines": []}
                files.append(current)
            else:
                current["file"] = path
        else:
            match = _HUNK.match(line)
            if match:
                if current is None:
                    current = {"file": "", "lines": []}
                    files.append(current)
                old_left = int(match.group(2)) if match.group(2) is not None else 1
                new_left = int(match.group(4)) if match.group(4) is not None else 1
                number = int(match.group(3))
                if current["lines"]:
                    current["lines"].append((None, "@", "..."))
    for entry in files:
        if entry["file"] == "/dev/null":
            entry["file"] = ""
    return [entry for entry in files if entry["lines"]]


def diff_listing(files: List[Dict[str, Any]]) -> str:
    out: List[str] = []
    for entry in files:
        out.append(f"File: {entry['file'] or '(unnamed)'}")
        for number, marker, text in entry["lines"]:
            if marker == "@":
                out.append("       ...")
                continue
            label = f"{number:>6}" if number is not None else "      "
            out.append(f"{label} {marker} | {text}")
        out.append("")
    return "\n".join(out).rstrip()


# --------------------------------------------------------------------------- #
# Shared helpers for the model calls
# --------------------------------------------------------------------------- #
def call_model(model_string: Optional[str], prompt: str, schema: Any, max_tokens: int) -> Tuple[Any, Optional[str]]:
    """(parsed response, None) or (None, error message)."""
    try:
        answer = ask_llm(model_string, prompt, schema=schema, system_prompt=SYSTEM_PROMPT, max_tokens=max_tokens)
    except Exception as exc:  # network errors, API errors, missing key: report them instead of raising
        return None, clip(f"The model call failed: {type(exc).__name__}: {exc}", 400)
    if isinstance(answer, schema):
        return answer, None
    text = str(answer or "").strip()
    return None, clip("The model did not return a structured answer" + (f": {text}" if text else "."), 400)


def _text_arg(value: Any, limit: int = MAX_TEXT) -> str:
    return clip(coerce_text(value).strip(), limit)


def _code_block(code: str, language: str) -> str:
    fence = "````" if "```" in code else "```"
    return f"{fence}{language if language in LANGUAGES else ''}\n{code}\n{fence}"


def _sanitize_module(value: Any) -> str:
    name = coerce_text(value).strip().replace("\\", "/").rsplit("/", 1)[-1]
    if "." in name:
        name = name.rsplit(".", 1)[0] if name.rsplit(".", 1)[1].lower() in EXTENSIONS else name.replace(".", "_")
    name = re.sub(r"[^A-Za-z0-9_]", "_", name).strip("_")
    if not name:
        return "main"
    return ("m_" + name if name[0].isdigit() else name)[:60]


# --------------------------------------------------------------------------- #
class Unit_Test_Generator_Tool(BaseTool):
    tool_category = "Software engineering"
    require_llm_engine = True
    load_with_all = False

    def __init__(self, model_string: Optional[str] = None) -> None:
        super().__init__(
            tool_name="Unit_Test_Generator_Tool",
            tool_description=(
                "Writes a complete unit test file for given code: happy paths, edge cases and error handling, in "
                "Python (pytest), JavaScript/TypeScript (Jest), Java (JUnit 5), Go (go test), C# (xUnit), Ruby "
                "(RSpec), Rust (cargo test) or PHP (PHPUnit), or another framework that is named. Python tests are "
                "checked to parse and to use only functions, classes and methods that exist in the code. It writes "
                "tests but does not run them: use Code_Runner_Tool to execute them."),
            tool_version="1.0.0",
            input_types={
                "code": "str - The code to test (at most 60,000 characters).",
                "language": "str - python, javascript, typescript, java, go, csharp, ruby, rust or php (optional; "
                            "detected from the code).",
                "framework": "str - Test framework, e.g. 'pytest', 'unittest', 'jest', 'vitest', 'JUnit 5', "
                             "'xUnit', 'RSpec' (optional; default per language).",
                "focus": "str - What to concentrate on, e.g. 'edge cases', 'error handling', 'the parse() "
                         "function' (optional).",
                "module_name": "str - Name of the file the code lives in, without extension, used in the tests' "
                               "imports (optional; default 'main', the name Code_Runner_Tool saves code under).",
            },
            output_type=("dict - {'language', 'framework', 'test_file_name', 'test_code': the whole test file, "
                         "'test_file': saved path, 'test_cases': [{'name', 'checks'}], 'how_to_run', "
                         "'verification': {'status': 'passed' | 'problems' | 'not checked', ...}, 'notes'}; "
                         "{'error': ...} on failure."),
            demo_commands=[
                {"command": 'execution = tool.execute(code="def divide(a, b):\\n    if b == 0:\\n        raise '
                            'ValueError(\'b must not be zero\')\\n    return a / b")',
                 "description": "pytest tests for a Python function, including the error case."},
                {"command": 'execution = tool.execute(code="export function slugify(s) { return s.trim()'
                            '.toLowerCase().replace(/[^a-z0-9]+/g, \'-\'); }", language="javascript", '
                            'focus="edge cases: empty strings, unicode, repeated separators")',
                 "description": "Jest tests for a JavaScript function, focused on edge cases."},
                {"command": 'execution = tool.execute(code=java_source, language="java", framework="JUnit 5")',
                 "description": "JUnit 5 tests for a Java class."},
            ],
            user_metadata={
                "limitations": [
                    "It does not run the tests; generated expectations can be wrong where the code's intent is "
                    "unclear. Run them with Code_Runner_Tool before trusting them.",
                    "Only Python test files are checked automatically (syntax and names); other languages are "
                    "returned as written by the model.",
                    "The code must be given as text (at most 60,000 characters); it does not read repositories "
                    "(fetch files with GitHub_Tool first).",
                ],
                "best_practices": [
                    "Pass the real code, plus 'focus' for what matters most.",
                    "Then call Code_Runner_Tool with the code and the returned test_code (task: save the tests "
                    "as test_file_name next to the code and run them) to see which tests pass.",
                    "Set module_name to the real file name when the tests will run in an existing project.",
                ],
            },
            model_string=model_string,
        )

    def execute(self, code: str = "", language: str = "", framework: str = "", focus: str = "",
                module_name: str = "main") -> Dict[str, Any]:
        started = time.monotonic()
        budget = min(time_left(60.0), 60.0)
        code, tag, problem = read_code(code)
        if problem:
            return error_result(problem)
        framework = normalize_framework(coerce_text(framework))
        language = resolve_language(coerce_text(language), code, tag)
        if not language and framework in FRAMEWORKS:
            language = FRAMEWORKS[framework][0]
        if not language:
            return error_result("Could not tell the code's language. Pass language= one of: "
                                f"{', '.join(LANGUAGES)} (or name the framework).")
        if not framework:
            framework = DEFAULT_FRAMEWORKS.get(language, "")
            if not framework:
                return error_result(f"There is no default test framework for {language_label(language)}; pass "
                                    "framework=..., e.g. framework='Kotest'.")
        allowed = FRAMEWORKS.get(framework)
        if allowed and language not in allowed:
            suggestion = DEFAULT_FRAMEWORKS.get(language)
            return error_result(f"{framework} is a test framework for {', '.join(language_label(x) for x in allowed)}"
                                f", not {language_label(language)}."
                                + (f" Use framework='{suggestion}'." if suggestion else ""))
        module = _sanitize_module(module_name)
        focus = _text_arg(focus, 500)
        notes: List[str] = []

        info: Optional[Dict[str, Any]] = None
        if language == "python":
            tree, syntax_error = parse_python(code)
            if tree is None:
                notes.append(f"The Python code does not parse ({syntax_error}); the tests were written from its "
                             "text and their names could not be checked against it.")
                names_block = ""
            else:
                info = module_info(tree)
                names_block = (f"Names defined at module level in {module}.py (from Python's parser; the tests may "
                               f"use only these and their listed methods and attributes):\n"
                               f"{outline_text(python_outline(tree))}")
        else:
            definitions = regex_definitions(code, language)
            names_block = (f"Functions, classes and types found in the code (a quick scan, may be incomplete): "
                           f"{', '.join(definitions)}" if definitions else "")

        prompt = self._prompt(code, language, framework, module, focus, names_block)
        answer, problem = call_model(self.model_string, prompt, UnitTestFile, max_tokens=6000)
        if answer is None:
            return error_result(problem)
        test_code = strip_fences(answer.test_code)[0].strip("\n")
        verification: Dict[str, Any]
        if language == "python":
            problems = check_python_tests(test_code, module, info)
            remaining = budget - (time.monotonic() - started)
            if problems and remaining > 25:
                retry_prompt = (f"{prompt}\n\nYour previous test file:\n{_code_block(clip(test_code, 20000), 'python')}"
                                "\n\nParsing it found these problems:\n" + "\n".join(f"- {p}" for p in problems) +
                                "\n\nReturn the complete corrected test file (fix every problem; use only names "
                                "that exist in the code).")
                second, _ = call_model(self.model_string, retry_prompt, UnitTestFile, max_tokens=6000)
                if second is not None:
                    second_code = strip_fences(second.test_code)[0].strip("\n")
                    second_problems = check_python_tests(second_code, module, info)
                    if len(second_problems) <= len(problems):
                        answer, test_code, problems = second, second_code, second_problems
                notes.append("The first test file had problems and was regenerated once.")
            elif problems:
                notes.append("There was not enough time left to regenerate the test file.")
            verification = ({"status": "problems", "problems": problems} if problems else
                            {"status": "passed",
                             "checked": "The file parses" + (", imports the code under test and uses only names, "
                                                             "methods and attributes the code defines."
                                                             if info is not None else ".")})
            test_cases = self._python_cases(test_code, answer.test_cases)
            file_name = f"test_{module}.py"
            how_to_run = (f"Save the code as {module}.py and the tests as {file_name} in one folder, then run: "
                          + (f"python -m unittest -v test_{module}" if framework == "unittest"
                             else f"python -m pytest -q {file_name}"))
        else:
            file_name = self._file_name(answer.test_file_name, language, module)
            test_cases = [{"name": clip(case.name, 160), "checks": clip(case.checks, 300)}
                          for case in answer.test_cases[:40] if case.name.strip()]
            how_to_run = clip(answer.how_to_run.strip(), 600) or \
                RUN_HINTS.get(framework.lower() if framework == "jest" and language == "javascript" else language,
                              "Run it with the framework's test runner.").format(file=file_name)
            definitions = regex_definitions(code, language)
            verification = {"status": "not checked",
                            "note": "Only Python tests are checked automatically; run these with Code_Runner_Tool."}
            if definitions and not any(re.search(rf"\b{re.escape(d)}\b", test_code) for d in definitions):
                verification["warning"] = "The tests do not mention any function or class found in the code."
        if not test_code.strip():
            return error_result("The model returned an empty test file. Try again, perhaps with a smaller piece "
                                "of code.")

        notes += [clip(note, 300) for note in answer.notes[:8] if note.strip()]
        result: Dict[str, Any] = {
            "language": language, "framework": framework, "test_file_name": file_name,
            "test_code": clip(test_code, TEST_CODE_LIMIT),
        }
        path = self._save(file_name, test_code)
        if path:
            result["test_file"] = path
        if len(test_code) > TEST_CODE_LIMIT:
            notes.append(f"test_code is shortened here; the whole file is at {path or 'the test file'}.")
        result.update({"test_cases": test_cases, "how_to_run": how_to_run, "verification": verification,
                       "next_step": "Run the tests with Code_Runner_Tool: give it the code and this test file."})
        if notes:
            result["notes"] = list(dict.fromkeys(notes))
        return result

    # ------------------------------------------------------------------ #
    @staticmethod
    def _prompt(code: str, language: str, framework: str, module: str, focus: str, names_block: str) -> str:
        label = language_label(language)
        location = {
            "python": f"the file `{module}.py`. Import what you test from it, e.g. `from {module} import name` "
                      "(do not copy the code into the test file).",
            "javascript": f"the file `{module}.js` next to the test file. Import it with `require('./{module}')` or "
                          f"`import ... from './{module}'` to match how the code exports; if it exports nothing, "
                          "say in notes which exports the tests assume.",
            "typescript": f"the file `{module}.ts` next to the test file. Import from './{module}'; if the code "
                          "exports nothing, say in notes which exports the tests assume.",
            "java": "its own source file in the same package as the test class. Name the test class after the "
                    "class under test plus 'Test'.",
            "go": "a .go file in the same package. Write a _test.go file in that package using the testing "
                  "package (table-driven tests where they fit).",
            "csharp": "a separate project. Reference its namespace and public types directly.",
            "ruby": f"the file `{module}.rb`. Load it with `require_relative '{module}'`.",
            "rust": "the same crate. Write a `#[cfg(test)] mod tests { use super::*; ... }` module to append to "
                    "the source file.",
            "php": f"the file `{module}.php`. Load it with `require_once __DIR__ . '/{module}.php';`.",
        }.get(language, f"a file named `{module}`; import it the usual way for {label}.")
        parts = [
            f"Write a complete, runnable {framework} unit test file for the {label} code below.",
            f"The code under test is in {location}",
            "Rules:\n"
            "- Cover the happy paths, edge cases (empty input, zero, negative numbers, boundaries, None/null, "
            "large values, unicode where relevant) and error handling (the exceptions or error values the code "
            "really raises or returns).\n"
            "- Test the intended, correct behavior that the code's names, docstrings and comments describe. If "
            "the code looks buggy, still test the correct behavior and say so in notes.\n"
            "- Use only functions, classes, methods and attributes that exist in the code. Never invent APIs.\n"
            "- One behavior per test, with a descriptive name; use parametrized/table-driven tests where they "
            "shorten the file.\n"
            "- No network, real files, sleeps or randomness; mock external calls with the framework's usual tools.\n"
            "- Keep the file under about 7,000 characters (roughly 8 to 25 tests).\n"
            "- test_code is the whole file with no Markdown fences. test_cases lists every test with its exact "
            "name and one sentence on what it checks. how_to_run gives setup and the command. notes: assumptions "
            "and suspected bugs (may be empty).",
        ]
        if language == "python" and framework == "unittest":
            parts.append("Use unittest.TestCase classes (no pytest).")
        if focus:
            parts.append(f"Focus especially on: {focus}")
        if names_block:
            parts.append(names_block)
        parts.append(f"Code:\n{_code_block(code, language)}")
        return "\n\n".join(parts)

    @staticmethod
    def _python_cases(test_code: str, cases: List[UnitTestCase]) -> List[Dict[str, str]]:
        """The test cases that really are in the file, with the model's descriptions where they match."""
        described: Dict[str, str] = {}
        for case in cases:
            name = case.name.strip().replace("::", ".")
            if name:
                described.setdefault(name, case.checks)
                described.setdefault(name.rsplit(".", 1)[-1], case.checks)
        found = python_test_functions(test_code)
        if not found:
            return [{"name": clip(c.name, 160), "checks": clip(c.checks, 300)} for c in cases[:40]]
        return [{"name": name, "checks": clip(described.get(name) or described.get(name.rsplit(".", 1)[-1]) or doc,
                                              300)}
                for name, doc in found[:60]]

    @staticmethod
    def _file_name(name: str, language: str, module: str) -> str:
        name = os.path.basename((name or "").strip().replace("\\", "/"))
        if re.fullmatch(r"[\w.-]{1,80}\.\w{1,6}", name):
            return name
        return {"javascript": f"{module}.test.js", "typescript": f"{module}.test.ts", "java": "MainTest.java",
                "go": f"{module}_test.go", "csharp": "MainTests.cs", "ruby": f"{module}_spec.rb",
                "rust": "tests.rs", "php": "MainTest.php"}.get(language, f"test_{module}.txt")

    def _save(self, file_name: str, test_code: str) -> Optional[str]:
        try:
            folder = self.ensure_output_dir()
            stem, _, extension = file_name.rpartition(".")
            path = os.path.join(folder, file_name)
            counter = 2
            while os.path.exists(path):
                path = os.path.join(folder, f"{stem}_{counter}.{extension}")
                counter += 1
            with open(path, "w", encoding="utf-8") as handle:
                handle.write(test_code + "\n")
            return path
        except OSError:
            return None


# --------------------------------------------------------------------------- #
_BACKTICKED = re.compile(r"`([^`\n]{1,80})`")
_IDENTIFIER = re.compile(r"[A-Za-z_$][\w$]*(?:\.[A-Za-z_$][\w$]*)*(?:\(\))?")


def unknown_names(texts: List[str], code: str, language: str, limit: int = 10) -> List[str]:
    """Identifiers in `backticks` that do not occur in the code (nor are Python builtins or keywords)."""
    words = set(re.findall(r"[A-Za-z_$][\w$]*", code))
    known = words | KEYWORDS | (BUILTIN_NAMES if language == "python" else set())
    unknown: List[str] = []
    for text in texts:
        for match in _BACKTICKED.finditer(text or ""):
            token = match.group(1).strip()
            if not _IDENTIFIER.fullmatch(token):
                continue
            parts = token[:-2].split(".") if token.endswith("()") else token.split(".")
            if any(part not in known for part in parts) and token not in unknown:
                unknown.append(token)
                if len(unknown) >= limit:
                    return unknown
    return unknown


class Code_Explainer_Tool(BaseTool):
    tool_category = "Software engineering"
    require_llm_engine = True
    load_with_all = False

    def __init__(self, model_string: Optional[str] = None) -> None:
        super().__init__(
            tool_name="Code_Explainer_Tool",
            tool_description=(
                "Explains a piece of code for a beginner, intermediate or expert reader: a summary, a step-by-step "
                "walkthrough by line ranges, the key concepts it uses, its time and space complexity, and possible "
                "bugs or pitfalls. Any language; for Python an outline of its real functions, classes and imports "
                "is extracted first and returned too. For a review with a verdict use Code_Snippet_Review_Tool."),
            tool_version="1.0.0",
            input_types={
                "code": "str - The code to explain (at most 60,000 characters).",
                "audience": "str - 'beginner', 'intermediate' (default) or 'expert'.",
                "language": "str - The programming language (optional; detected from the code).",
                "focus": "str - A question or part to concentrate on, e.g. 'how the retry loop works' (optional).",
            },
            output_type=("dict - {'language', 'audience', 'summary', 'walkthrough': [{'start_line', 'end_line', "
                         "'explanation'}], 'key_concepts': [{'name', 'explanation'}], 'complexity': {'time', "
                         "'space', 'reasoning'}, 'pitfalls': [{'line', 'issue', 'suggestion'}], 'outline' (Python: "
                         "functions, classes, imports; other languages: definitions found)}; {'error': ...} on "
                         "failure."),
            demo_commands=[
                {"command": 'execution = tool.execute(code="def fib(n, memo={}):\\n    if n < 2:\\n        return n'
                            '\\n    if n not in memo:\\n        memo[n] = fib(n - 1) + fib(n - 2)\\n    return '
                            'memo[n]", audience="beginner")',
                 "description": "Explain a memoized Python function to a beginner."},
                {"command": 'execution = tool.execute(code=go_source, audience="expert", focus="the goroutine '
                            'and channel handling")',
                 "description": "An expert-level explanation of Go concurrency code."},
            ],
            user_metadata={
                "limitations": [
                    "It reads the code; it does not run it, so behavior that depends on data or libraries is "
                    "explained from the code alone.",
                    "The code must be given as text (at most 60,000 characters); fetch files with GitHub_Tool.",
                    "The outline is exact only for Python; other languages get a quick scan for definitions.",
                ],
                "best_practices": [
                    "Set audience to match the reader; add 'focus' for the part that is unclear.",
                    "Use Code_Snippet_Review_Tool for a review with a verdict, and Code_Runner_Tool to see what the "
                    "code really outputs.",
                ],
            },
            model_string=model_string,
        )

    def execute(self, code: str = "", audience: str = "intermediate", language: str = "",
                focus: str = "") -> Dict[str, Any]:
        code, tag, problem = read_code(code)
        if problem:
            return error_result(problem)
        notes: List[str] = []
        wanted = coerce_text(audience).strip().lower() or "intermediate"
        audience = AUDIENCE_ALIASES.get(wanted, wanted)
        if audience not in AUDIENCES:
            notes.append(f"Unknown audience '{clip(wanted, 30)}'; explained for an intermediate reader.")
            audience = "intermediate"
        language = resolve_language(coerce_text(language), code, tag)
        focus = _text_arg(focus, 500)
        lines = code.split("\n")

        outline: Optional[Dict[str, Any]] = None
        outline_block = ""
        if language == "python":
            tree, syntax_error = parse_python(code)
            if tree is not None:
                outline = python_outline(tree)
                outline_block = ("Outline from Python's parser (the real names; mention no other functions, "
                                 f"classes or variables of this code):\n{outline_text(outline)}")
            else:
                notes.append(f"The Python code does not parse ({syntax_error}).")
                outline_block = f"Python's parser reports a syntax error: {syntax_error}."
        elif language:
            definitions = regex_definitions(code, language)
            if definitions:
                outline = {"definitions": definitions[:60], "method": "regex scan (may be incomplete)"}
                outline_block = f"Definitions found in the code: {', '.join(definitions)}"

        parts = [
            f"Explain this {language_label(language) if language else ''} code.".replace("  ", " "),
            f"Audience: {audience}. {AUDIENCE_GUIDE[audience]}",
            "Rules:\n"
            f"- The code is shown with line numbers (1 to {len(lines)}). walkthrough: the code's parts in order, "
            "each step covering a line range (start_line to end_line) of the numbered code; at most 12 steps; "
            "together they cover the important lines.\n"
            "- Mention only names that appear in the code. Describe imported or library functions only by their "
            "common, documented behavior.\n"
            "- key_concepts: the language features, algorithms, data structures, patterns or library APIs the code "
            "relies on (at most 8), each explained at the audience's level.\n"
            "- complexity: time and space in big-O for the main operation(s), saying what the variables mean (e.g. "
            "n = number of items), with one or two sentences of reasoning. If it does not apply (e.g. "
            "configuration), say 'not applicable' and why.\n"
            "- pitfalls: real bugs, inputs that break it, or risky patterns, each with its line number (null if "
            "it applies to the whole code) and a suggestion; an empty list is fine.\n"
            "- summary: two to four sentences on what the code does and how.",
        ]
        if focus:
            parts.append(f"The reader especially wants to understand: {focus}")
        if outline_block:
            parts.append(outline_block)
        parts.append(f"Code ({len(lines)} lines):\n{numbered(code)}")
        answer, problem = call_model(self.model_string, "\n\n".join(parts), CodeExplanation, max_tokens=3500)
        if answer is None:
            return error_result(problem)

        total = len(lines)
        steps: List[Dict[str, Any]] = []
        for step in answer.walkthrough[:14]:
            start, end = sorted((step.start_line, step.end_line))
            start, end = max(1, start), min(total, end)
            if start > total or not step.explanation.strip():
                continue
            steps.append({"start_line": start, "end_line": max(start, end),
                          "explanation": clip(step.explanation.strip(), 700)})
        steps.sort(key=lambda s: (s["start_line"], s["end_line"]))
        pitfalls = [{"line": p.line if p.line is not None and 1 <= p.line <= total else None,
                     "issue": clip(p.issue, 500), "suggestion": clip(p.suggestion, 500)}
                    for p in answer.pitfalls[:8] if p.issue.strip()]
        result: Dict[str, Any] = {
            "language": language or "unknown",
            "audience": audience,
            "summary": clip(answer.summary.strip(), 1500),
            "walkthrough": steps,
            "key_concepts": [{"name": clip(c.name, 100), "explanation": clip(c.explanation, 400)}
                             for c in answer.key_concepts[:8] if c.name.strip()],
            "complexity": {"time": clip(answer.complexity.time, 200), "space": clip(answer.complexity.space, 200),
                           "reasoning": clip(answer.complexity.reasoning, 500)},
            "pitfalls": pitfalls,
            "lines": total,
        }
        if outline is not None:
            result["outline"] = outline
        texts = [answer.summary] + [s["explanation"] for s in steps] + [p["issue"] for p in pitfalls]
        strange = unknown_names(texts, code, language)
        if strange:
            notes.append("The explanation mentions names that do not occur in the code (check them): "
                         + ", ".join(strange))
        if notes:
            result["notes"] = notes
        return result


# --------------------------------------------------------------------------- #
class Code_Snippet_Review_Tool(BaseTool):
    tool_category = "Software engineering"
    require_llm_engine = True
    load_with_all = False

    def __init__(self, model_string: Optional[str] = None) -> None:
        super().__init__(
            tool_name="Code_Snippet_Review_Tool",
            tool_description=(
                "Reviews a code snippet or a unified diff (any language) like a senior engineer: findings with "
                "severity (critical/high/medium/low), category (bug, security, performance, readability, "
                "maintainability, testing), line, the issue and a concrete fix, plus strengths and a verdict "
                "(approve / approve with suggestions / request changes). For a whole GitHub pull request use "
                "GitHub_Tool with mode='review'; for rule-based Python lint and security checks use "
                "Static_Analysis_Tool."),
            tool_version="1.0.0",
            input_types={
                "code": "str - The code, or a unified diff (git diff output), to review (at most 60,000 "
                        "characters).",
                "language": "str - The programming language (optional; detected from the code or the diff's "
                            "file names).",
                "context": "str - What the code is supposed to do or what changed and why (optional, but it "
                           "makes the review sharper).",
            },
            output_type=("dict - {'kind': 'snippet' | 'diff', 'language', 'verdict', 'verdict_reason', 'summary', "
                         "'counts': findings per severity, 'findings': [{'severity', 'category', 'file', 'line', "
                         "'issue', 'fix'}] most severe first, 'strengths', 'notes'}; {'error': ...} on failure."),
            demo_commands=[
                {"command": 'execution = tool.execute(code="def get_user(db, name):\\n    return db.execute('
                            'f\\"SELECT * FROM users WHERE name = \'{name}\'\\").fetchone()", '
                            'context="Looks up a user by the name typed in a login form")',
                 "description": "Review a snippet (finds the SQL injection)."},
                {"command": 'execution = tool.execute(code=git_diff_text, context="Adds retry with backoff to '
                            'the HTTP client")',
                 "description": "Review a unified diff; lines refer to the new file."},
            ],
            user_metadata={
                "limitations": [
                    "It sees only the code given: problems that depend on other files or the runtime can be "
                    "missed, and some findings may need judgment.",
                    "At most 60,000 characters of code or diff.",
                ],
                "best_practices": [
                    "Give 'context' (what the code should do) so it can spot logic errors.",
                    "For pull requests on GitHub use GitHub_Tool (mode='review'); for lint findings use "
                    "Static_Analysis_Tool; to confirm a suspected bug run the code with Code_Runner_Tool.",
                ],
            },
            model_string=model_string,
        )

    def execute(self, code: str = "", language: str = "", context: str = "") -> Dict[str, Any]:
        code, tag, problem = read_code(code)
        if problem:
            return error_result(problem)
        context = _text_arg(context)
        notes: List[str] = []
        files: List[Dict[str, Any]] = parse_diff(code) if looks_like_diff(code) else []
        is_diff = bool(files)
        if is_diff:
            language = normalize_language(coerce_text(language)) or normalize_language(tag)
            if not language:
                found = {language_from_path(entry["file"]) for entry in files} - {""}
                language = found.pop() if len(found) == 1 else ("mixed" if found else "")
            if not language:
                added = "\n".join(text for entry in files for _, marker, text in entry["lines"] if marker != "-")
                language = detect_language(added)
            valid = {entry["file"]: {n for n, marker, _ in entry["lines"] if n is not None and marker != "@"}
                     for entry in files}
            listing = diff_listing(files)
            kind = "unified diff"
        else:
            language = resolve_language(coerce_text(language), code, tag)
            total = len(code.split("\n"))
            valid = {"": set(range(1, total + 1))}
            listing = numbered(code)
            kind = "code snippet"

        parts = [f"Review this {language_label(language) + ' ' if language and language != 'mixed' else ''}{kind}."]
        if context:
            parts.append(f"What it is supposed to do (from the author): {context}")
        parts.append(
            "Report only real problems: bugs, security holes, performance traps, and readability, maintainability "
            "or testing issues that matter. No style nits, personal preferences or speculation. If the code is "
            "fine, return no findings: that is a good answer.\n"
            "Each finding:\n"
            "- severity: critical (exploitable security hole, data loss, or crash on normal input), high (wrong "
            "result or likely failure in realistic use), medium (edge-case bug, notable performance or "
            "maintainability problem), low (minor improvement).\n"
            "- category: bug, security, performance, readability, maintainability or testing.\n"
            "- file: the file path for a diff, '' for a snippet. line: the line number from the listing (null if "
            "it applies to the whole code).\n"
            "- issue: what is wrong and when it matters. fix: the concrete change, with a short code example when "
            "it helps.\n"
            "At most 12 findings, the most important first. strengths: up to 4 things done well (may be empty). "
            "summary: one or two sentences.\n"
            "verdict: 'approve' (no problems), 'approve with suggestions' (only medium or low findings) or "
            "'request changes' (any critical or high finding); verdict_reason: one sentence.")
        if is_diff:
            parts.append("The diff is listed with new-file line numbers; '+' lines were added, '-' lines removed "
                         "(no number), ' ' lines are unchanged context. Review the change (the + and - lines) in "
                         "the light of the context, and give new-file line numbers.")
        elif language == "python":
            tree, syntax_error = parse_python(code)
            if tree is None:
                parts.append(f"Python's parser reports a syntax error at {syntax_error} (if this is only an "
                             "excerpt, judge whether it is real).")
                notes.append(f"Python's parser reports a syntax error: {syntax_error}.")
        parts.append(f"{'Diff' if is_diff else 'Code'}:\n{listing}")
        answer, problem = call_model(self.model_string, "\n\n".join(parts), CodeReview, max_tokens=3500)
        if answer is None:
            return error_result(problem)

        findings: List[Dict[str, Any]] = []
        dropped_lines = 0
        for finding in answer.findings[:20]:
            if not finding.issue.strip():
                continue
            path = self._match_file(finding.file, list(valid)) if is_diff else ""
            line = finding.line
            if line is not None and line not in valid.get(path, set()):
                dropped_lines += 1
                line = None
            entry = {"severity": finding.severity, "category": finding.category, "line": line,
                     "issue": clip(finding.issue.strip(), 400), "fix": clip(finding.fix.strip(), 600)}
            if is_diff:
                entry = {"severity": finding.severity, "category": finding.category, "file": path, **entry}
            if entry not in findings:
                findings.append(entry)
        findings.sort(key=lambda f: SEVERITIES.index(f["severity"]))
        findings = findings[:15]
        if dropped_lines:
            notes.append(f"{dropped_lines} finding(s) named a line outside the "
                         f"{'changed hunks' if is_diff else 'code'}; their line was cleared.")
        counts = {severity: sum(1 for f in findings if f["severity"] == severity) for severity in SEVERITIES}

        verdict, reason = answer.verdict, clip(answer.verdict_reason.strip(), 300)
        if counts["critical"] or counts["high"]:
            expected = "request changes"
        elif findings:
            expected = "approve with suggestions" if verdict == "approve" else verdict
        else:
            expected = verdict if verdict != "request changes" else "approve"
        if expected != verdict:
            notes.append(f"The verdict was changed from '{verdict}' to '{expected}' to match the findings.")
            verdict = expected
            if expected == "request changes":
                reason = f"There are {counts['critical']} critical and {counts['high']} high severity findings."
            elif expected == "approve":
                reason = "No problems were found."
            else:
                reason = reason or "Only medium or low severity findings."

        result: Dict[str, Any] = {
            "kind": "diff" if is_diff else "snippet",
            "language": language or "unknown",
            "verdict": verdict,
            "verdict_reason": reason,
            "summary": clip(answer.summary.strip(), 600),
            "counts": counts,
            "findings": findings,
            "strengths": [clip(s.strip(), 250) for s in answer.strengths[:4] if s.strip()],
        }
        if is_diff:
            result["files"] = [entry["file"] for entry in files][:50]
        if notes:
            result["notes"] = notes
        return result

    @staticmethod
    def _match_file(name: str, paths: List[str]) -> str:
        """The diff's file that ``name`` refers to (exact, path suffix or base name); the only file if one."""
        name = (name or "").strip().lstrip("./")
        if name.startswith(("a/", "b/")):
            name = name[2:]
        if name in paths:
            return name
        for path in paths:
            if name and (path.endswith("/" + name) or os.path.basename(path) == os.path.basename(name)):
                return path
        return paths[0] if len(paths) == 1 else name
