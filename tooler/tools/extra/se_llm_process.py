"""Software process writing tools that call the solver's model: commit messages, user stories and test designs.

* ``Commit_Message_Writer_Tool``: a Conventional Commits 1.0.0 message from a unified diff and/or a description. The
  diff is summarized locally first (files, status, lines added/removed, public definitions removed or re-signed), the
  header and line lengths are checked locally, small slips are fixed locally and the rest goes back to the model once.
* ``User_Story_Writer_Tool``: a backlog from requirements text: user stories grouped by epic and role, Given/When/Then
  acceptance criteria, MoSCoW priority, Fibonacci story points and dependencies, plus non-functional requirements and
  open questions. Every story is checked locally against the template; broken stories go back to the model once.
* ``Test_Case_Designer_Tool``: black-box test cases (equivalence partitioning, boundary values, decision tables, state
  transitions, pairwise) with the partitions and boundaries that justify them and a Markdown table. Boundary values,
  partition coverage, decision-table completeness, transition coverage and pairwise coverage are computed locally and
  the gaps go back to the model once for extra cases.

No service besides the solver's own model is used and no key is needed. Inputs are bounded: a diff is summarized up
to 1,000,000 characters and the model sees its first 60,000; requirements up to 30,000 characters; a spec up to
20,000. A second model call happens only when the tool call still has time for it (the server allows 60 s).
"""

from __future__ import annotations

import json
import re
import textwrap
import time
from collections import OrderedDict
from itertools import combinations, product
from typing import Any, Dict, List, Literal, Optional, Sequence, Set, Tuple, Type, get_args

from pydantic import BaseModel, Field

from ..base import BaseTool, time_left
from ._common import ToolError, ask_llm, clip, error_result

CALL_BUDGET = 55.0  # seconds this module plans with per tool call (the server allows 60)


# --------------------------------------------------------------------------- #
# Shared helpers
# --------------------------------------------------------------------------- #
def _as_list(value: Any, limit: int = 20) -> List[str]:
    """A list of non-empty, distinct strings from a list or a comma/semicolon/newline-separated string."""
    if value is None:
        return []
    if isinstance(value, str):
        items: List[Any] = re.split(r"[,;\n]", value)
    elif isinstance(value, (list, tuple, set)):
        items = [v for v in value if v is not None]
    else:
        items = [value]
    out: List[str] = []
    for item in items:
        text = " ".join(str(item).split())
        if text and text not in out:
            out.append(text)
    return out[:limit]


def _as_int(value: Any, default: int, low: int, high: int) -> int:
    try:
        number = default if value is None or str(value).strip() == "" else int(float(str(value).strip()))
    except (TypeError, ValueError):
        number = default
    return max(low, min(number, high))


def _text(value: Any) -> str:
    """``value`` as a string with Windows newlines normalized (models sometimes pass lists or numbers)."""
    if value is None:
        return ""
    if isinstance(value, (list, tuple)):
        value = "\n".join(str(v) for v in value)
    return str(value).replace("\r\n", "\n").replace("\r", "\n")


def _one_line(value: Any) -> str:
    return " ".join(str(value or "").split())


def _remaining(started: float) -> float:
    """Seconds this tool call still has: the executor's deadline, else what is left of ``CALL_BUDGET``."""
    return time_left(CALL_BUDGET - (time.monotonic() - started))


def _call_model(model_string: Optional[str], prompt: str, schema: Type[BaseModel], max_tokens: int,
                hint: str = "") -> Any:
    """One structured model call; failures and unstructured answers become :class:`ToolError`."""
    try:
        result = ask_llm(model_string, prompt, schema=schema, max_tokens=max_tokens)
    except ToolError:
        raise
    except Exception as exc:  # API errors, a missing key, network trouble
        raise ToolError(f"The model call failed ({type(exc).__name__}: {clip(exc, 200)}).") from None
    if not isinstance(result, schema):
        detail = f" It answered: {clip(result, 300)}" if str(result or "").strip() else ""
        raise ToolError(f"The model did not return a structured answer.{detail} {hint}".strip())
    return result


def _norm(text: Any) -> str:
    return re.sub(r"[^a-z0-9]", "", str(text or "").lower())


def _id_tokens(values: Sequence[str]) -> Set[str]:
    """Normalized ids mentioned in ``covers`` entries ('EP1 (valid age)' -> {'ep1', 'ep1validage'})."""
    tokens: Set[str] = set()
    for value in values:
        text = str(value)[:200]
        tokens.add(_norm(text))
        tokens.update(_norm(t) for t in re.findall(r"[A-Za-z]+[-_]?\d+", text))
    return tokens


# --------------------------------------------------------------------------- #
# Commit messages
# --------------------------------------------------------------------------- #
CommitType = Literal["feat", "fix", "docs", "style", "refactor", "perf", "test", "build", "ci", "chore", "revert"]
COMMIT_TYPES: Tuple[str, ...] = get_args(CommitType)
HEADER_RE = re.compile(r"^(?P<type>[a-z]+)(?:\((?P<scope>[a-z0-9][a-z0-9._/-]*)\))?(?P<bang>!)?: (?P<subject>\S(?:.*\S)?)$")
LOOSE_HEADER_RE = re.compile(r"^(?P<type>[A-Za-z]+)(?:\((?P<scope>[^)]*)\))?(?P<bang>!)?\s*:\s*(?P<subject>.+)$")
MAX_HEADER = 72
MAX_LINE = 72
MAX_DIFF_PROMPT = 60_000
MAX_DIFF_INPUT = 1_000_000
MAX_DESCRIPTION = 5_000
HUNK_RE = re.compile(r"^@@ -\d+(?:,(\d+))? \+\d+(?:,(\d+))? @@")
GIT_HEADER_RE = re.compile(r'^diff --git "?a/(.+?)"? "?b/(.+?)"?$')
FOOTER_LINE_RE = re.compile(r"^(BREAKING[ -]CHANGE|Refs?|Closes?|Fix(es)?|Resolves?|See-also|Reviewed-by|"
                            r"Signed-off-by|Co-authored-by)\s*(:|\s#)", re.I)
BULLET_RE = re.compile(r"^([-*\u2022]|\d{1,2}[.)])\s+")
CLOSING_RE = re.compile(r"^(close[sd]?|fix(?:e[sd])?|resolve[sd]?)\b\s*:?\s*(.+)$", re.I)
REF_RE = re.compile(r"^(#\d{1,9}|[A-Za-z][A-Za-z0-9_]{0,19}-\d{1,9}|[\w.-]{1,100}/[\w.-]{1,100}#\d{1,9}|https?://\S{1,200})$")
DESCRIPTION_REF_RE = re.compile(r"(?:\b(close[sd]?|fix(?:e[sd])?|resolve[sd]?)\s+)?(?<![\w/&])(#\d{1,7})\b", re.I)
SCOPE_NONE = {"", "none", "n/a", "na", "null", "all", "*", "global", "repo", "misc", "general"}
GENERIC_DIRS = {"src", "lib", "app", "apps", "pkg", "internal", "packages", "source", "main", "java", "com", "org",
                "python", "js", "ts", "code", "cmd"}
STOP_WORDS = {"and", "or", "to", "the", "a", "an", "for", "of", "with", "in", "on", "by", "from", "when", "so"}
NON_IMPERATIVE = {
    "added": "add", "adds": "add", "adding": "add", "fixed": "fix", "fixes": "fix", "fixing": "fix",
    "updated": "update", "updates": "update", "updating": "update", "removed": "remove", "removes": "remove",
    "removing": "remove", "changed": "change", "changes": "change", "changing": "change",
    "refactored": "refactor", "refactors": "refactor", "refactoring": "refactor", "implemented": "implement",
    "implements": "implement", "implementing": "implement", "improved": "improve", "improves": "improve",
    "improving": "improve", "renamed": "rename", "renames": "rename", "renaming": "rename", "moved": "move",
    "moves": "move", "moving": "move", "created": "create", "creates": "create", "creating": "create",
    "deleted": "delete", "deletes": "delete", "deleting": "delete", "bumped": "bump", "bumps": "bump",
    "bumping": "bump", "upgraded": "upgrade", "upgrades": "upgrade", "upgrading": "upgrade",
    "introduced": "introduce", "introduces": "introduce", "introducing": "introduce", "replaced": "replace",
    "replaces": "replace", "replacing": "replace", "corrected": "correct", "corrects": "correct",
    "cleaned": "clean", "cleans": "clean", "documented": "document", "converted": "convert", "converts": "convert",
    "enabled": "enable", "enables": "enable", "disabled": "disable", "disables": "disable", "handled": "handle",
    "handles": "handle", "handling": "handle", "supported": "support", "supports": "support", "allowed": "allow",
    "allows": "allow", "made": "make", "makes": "make", "making": "make", "used": "use", "uses": "use",
    "simplified": "simplify", "simplifies": "simplify", "optimized": "optimize", "optimizes": "optimize",
    "reverted": "revert", "reverts": "revert", "dropped": "drop", "drops": "drop", "extracted": "extract",
    "extracts": "extract", "merged": "merge", "merges": "merge", "prevented": "prevent", "prevents": "prevent",
    "ensured": "ensure", "ensures": "ensure", "wrote": "write", "writes": "write", "built": "build",
    "exposed": "expose", "exposes": "expose", "migrated": "migrate", "migrates": "migrate",
    "validated": "validate", "validates": "validate", "configured": "configure", "configures": "configure",
}
NOT_PARTICIPLES = {"embed", "proceed", "succeed", "exceed", "speed", "shred", "bring", "string", "spring"}
BUILD_FILES = {"package.json", "package-lock.json", "yarn.lock", "pnpm-lock.yaml", "pyproject.toml", "setup.py",
               "setup.cfg", "poetry.lock", "pipfile", "pipfile.lock", "cargo.toml", "cargo.lock", "go.mod", "go.sum",
               "pom.xml", "build.gradle", "build.gradle.kts", "settings.gradle", "makefile", "dockerfile",
               "docker-compose.yml", "docker-compose.yaml", "cmakelists.txt", "gemfile", "gemfile.lock",
               "composer.json", "composer.lock", "uv.lock", "requirements.txt"}
DEF_PATTERNS = [
    re.compile(r"^\s*(?:async\s+)?def\s+([A-Za-z]\w*)\s*\("),  # Python methods and functions
    re.compile(r"^class\s+([A-Za-z]\w*)"),  # top-level classes
    re.compile(r"^\s*export\s+(?:default\s+)?(?:declare\s+)?(?:abstract\s+)?(?:async\s+)?"
               r"(?:function\*?|class|const|let|var|interface|type|enum)\s+([A-Za-z_$][\w$]*)"),  # JS/TS exports
    re.compile(r"^func\s+(?:\([^)]{0,80}\)\s*)?([A-Z]\w*)\s*[\[(]"),  # exported Go functions and methods
    re.compile(r"^\s*pub(?:\([^)]{0,20}\))?\s+(?:async\s+)?(?:fn|struct|enum|trait|type|const|mod)\s+([A-Za-z_]\w*)"),
    re.compile(r"^\s*public\s+(?:(?:static|final|abstract|async|virtual|override|sealed|readonly)\s+)*"
               r"(?:[\w<>\[\],.?]+\s+)?([A-Za-z_]\w*)\s*[({]"),  # Java/C#/TS public members
]


def _clean_diff_path(raw: str) -> str:
    path = raw.split("\t", 1)[0].strip().strip('"')
    if path.startswith(("a/", "b/")):
        path = path[2:]
    return path


def _path_kind(path: str) -> str:
    low = path.lower()
    base = low.rsplit("/", 1)[-1]
    if low.startswith((".github/workflows", ".circleci", ".gitlab")) or base in (".gitlab-ci.yml", "jenkinsfile",
                                                                               "azure-pipelines.yml", ".travis.yml"):
        return "ci"
    if base in BUILD_FILES or re.match(r"requirements[\w.-]*\.txt$", base):
        return "build"
    if re.search(r"(^|/)(tests?|__tests__|spec|specs)/", low) or base.startswith("test_") or \
            re.search(r"(_test\.\w+|\.test\.\w+|\.spec\.\w+|tests?\.py)$", base):
        return "test"
    if low.endswith((".md", ".rst", ".adoc", ".txt")) or low.startswith("docs/") or "/docs/" in low:
        return "docs"
    return "src"


def _guess_type(paths: Sequence[str]) -> str:
    kinds = {_path_kind(p) for p in paths}
    if len(kinds) == 1 and kinds != {"src"}:
        return next(iter(kinds))
    if kinds and kinds <= {"test", "src"} and "src" not in kinds:
        return "test"
    return ""


def _guess_scope(paths: Sequence[str]) -> str:
    candidates = []
    for path in paths:
        parts = [p for p in path.split("/")[:-1] if p and p.lower() not in GENERIC_DIRS and not p.startswith(".")]
        candidates.append(parts[0].lower() if parts else "")
    if candidates and all(c and c == candidates[0] for c in candidates):
        return normalize_scope(candidates[0])
    return ""


def summarize_diff(diff: str) -> Dict[str, Any]:
    """Files, change status and line counts of a unified (git) diff, plus public definitions that disappear or change
    signature. Hunk line counts are honoured, so removed lines that start with '--' are not taken for file headers."""
    files: List[Dict[str, Any]] = []
    cur: Optional[Dict[str, Any]] = None
    old_left = new_left = 0
    loose = False  # a hunk header without line counts: read until the next header
    removed_defs: List[Tuple[str, str, str]] = []
    added_defs: Dict[str, Set[str]] = {}
    lines = diff.split("\n")

    def start(path: str, git: bool = False) -> Dict[str, Any]:
        entry = {"path": path, "status": "modified", "added": 0, "removed": 0, "_git": git, "_minus": False,
                 "_hunk": False}
        files.append(entry)
        return entry

    def record(text: str, entry: Dict[str, Any], added: bool) -> None:
        if len(text) > 300 or _path_kind(entry["path"]) == "test":
            return
        for pattern in DEF_PATTERNS:
            match = pattern.match(text)
            if match:
                name = match.group(1)
                if name.startswith("_") or name.lower().startswith("test"):
                    return
                signature = " ".join(text.split())
                if added:
                    added_defs.setdefault(name, set()).add(signature)
                else:
                    removed_defs.append((name, entry["path"], signature))
                return

    def is_header(i: int) -> bool:
        line = lines[i]
        return line.startswith(("diff --git ", "@@")) or (
            line.startswith("--- ") and i + 1 < len(lines) and lines[i + 1].startswith("+++ "))

    for i, line in enumerate(lines):
        if line[:1] not in ("", " ", "+", "-", "\\"):  # no hunk line starts otherwise: wrong counts end here
            old_left = new_left = 0
            loose = False
        if (old_left > 0 or new_left > 0 or loose) and not (loose and is_header(i)):
            if cur is None:
                continue
            tag = line[:1]
            if tag == "+":
                cur["added"] += 1
                new_left -= 1
                record(line[1:], cur, True)
            elif tag == "-":
                cur["removed"] += 1
                old_left -= 1
                record(line[1:], cur, False)
            elif tag != "\\":
                old_left -= 1
                new_left -= 1
            continue
        loose = False
        if line.startswith("diff --git "):
            match = GIT_HEADER_RE.match(line)
            cur = start(match.group(2) if match else _clean_diff_path(line[11:].split(" b/")[-1]), git=True)
        elif cur is not None and line.startswith("new file mode"):
            cur["status"] = "added"
        elif cur is not None and line.startswith("deleted file mode"):
            cur["status"] = "deleted"
        elif cur is not None and line.startswith("rename from "):
            cur["status"], cur["old_path"] = "renamed", line[12:].strip()
        elif cur is not None and line.startswith("rename to "):
            cur["path"] = line[10:].strip()
        elif cur is not None and (line.startswith("Binary files ") or line.startswith("GIT binary patch")):
            cur["binary"] = True
        elif line.startswith("--- "):
            if cur is None or not cur["_git"] or cur["_minus"] or cur["_hunk"]:
                cur = start(_clean_diff_path(line[4:]))
            cur["_minus"] = True
            if line[4:].strip().startswith("/dev/null"):
                cur["status"] = "added"
        elif line.startswith("+++ "):
            if cur is None:
                cur = start(_clean_diff_path(line[4:]))
            target = line[4:].strip()
            if target.startswith("/dev/null"):
                cur["status"] = "deleted"
            else:
                cur["path"] = _clean_diff_path(target)
        elif line.startswith("@@"):
            if cur is None:
                cur = start("(unnamed file)")
            cur["_hunk"] = True
            match = HUNK_RE.match(line)
            if match:
                old_left = int(match.group(1)) if match.group(1) is not None else 1
                new_left = int(match.group(2)) if match.group(2) is not None else 1
            else:
                loose = True
        elif cur is not None and cur["_hunk"] and line[:1] in ("+", "-") and line[:4] not in ("+++ ", "--- "):
            # Hunk counts were wrong (hand-written diffs): still count the change.
            cur["added" if line[0] == "+" else "removed"] += 1
            record(line[1:], cur, line[0] == "+")

    removed_public: List[str] = []
    changed: List[str] = []
    for name, path, signature in removed_defs:
        label = f"{name} ({path})"
        if name not in added_defs:
            if label not in removed_public:
                removed_public.append(label)
        elif signature not in added_defs[name] and label not in changed:
            changed.append(label)
    deleted_sources = [f["path"] for f in files if f["status"] == "deleted" and _path_kind(f["path"]) == "src"]
    paths = [f["path"] for f in files]
    summary: Dict[str, Any] = {
        "files_changed": len(files),
        "lines_added": sum(f["added"] for f in files),
        "lines_removed": sum(f["removed"] for f in files),
        "files": [{k: v for k, v in f.items() if not k.startswith("_")} for f in files[:40]],
        "removed_public_definitions": removed_public[:15],
        "changed_signatures": changed[:15],
        "deleted_source_files": deleted_sources[:10],
        "suggested_type": _guess_type(paths),
        "suggested_scope": _guess_scope(paths),
    }
    if len(files) > 40:
        summary["files_omitted"] = len(files) - 40
    return summary


def _summary_text(summary: Dict[str, Any]) -> str:
    lines = [f"{summary['files_changed']} file(s) changed, +{summary['lines_added']} / -{summary['lines_removed']} "
             "lines"]
    for entry in summary["files"]:
        status = entry["status"] + (f" from {entry['old_path']}" if entry.get("old_path") else "")
        extra = ", binary" if entry.get("binary") else ""
        lines.append(f"- {entry['path']} ({status}, +{entry['added']}/-{entry['removed']}{extra})")
    if summary.get("files_omitted"):
        lines.append(f"- ... and {summary['files_omitted']} more files")
    if summary["removed_public_definitions"]:
        lines.append("Public definitions removed or renamed (callers break unless they are re-exported elsewhere): "
                     + ", ".join(summary["removed_public_definitions"]))
    if summary["changed_signatures"]:
        lines.append("Public signatures changed (check whether existing callers break): "
                     + ", ".join(summary["changed_signatures"]))
    if summary["deleted_source_files"]:
        lines.append("Source files deleted: " + ", ".join(summary["deleted_source_files"]))
    if summary["suggested_type"]:
        lines.append(f"Only {summary['suggested_type']} files changed, so the type is probably "
                     f"'{summary['suggested_type']}'.")
    if summary["suggested_scope"]:
        lines.append(f"All changed files are under '{summary['suggested_scope']}' (a likely scope).")
    return "\n".join(lines)


def normalize_scope(scope: Any) -> str:
    text = str(scope or "").strip().strip("()").lower()
    text = re.sub(r"\s+", "-", text)
    text = re.sub(r"[^a-z0-9._/-]", "", text).strip("-./_")
    return "" if text in SCOPE_NONE else text[:24].rstrip("-./_")


def _is_non_imperative(word: str) -> bool:
    word = word.lower().strip("`'\"")
    if word in NON_IMPERATIVE:
        return True
    if word in NOT_PARTICIPLES or not word.isalpha():
        return False
    return len(word) > 5 and (word.endswith("ing") or word.endswith("ed"))


def normalize_subject(subject: Any) -> str:
    """Imperative, lowercase first word (unless it is an acronym or identifier), no trailing period."""
    text = _one_line(subject)
    match = LOOSE_HEADER_RE.match(text)
    if match and match.group("type").lower() in COMMIT_TYPES:  # the model repeated the header
        text = match.group("subject").strip()
    text = text.strip("`\"' ").rstrip(" .;,:")
    if not text:
        return ""
    first, _, rest = text.partition(" ")
    fixed = NON_IMPERATIVE.get(first.lower())
    if fixed:
        first = fixed
    elif len(first) == 1 or (first[:1].isupper() and first[1:].islower() and first[1:].isalpha()):
        first = first[:1].lower() + first[1:]
    return f"{first} {rest}".strip()


def make_header(commit_type: str, scope: str, breaking: bool, subject: str) -> str:
    return f"{commit_type}{f'({scope})' if scope else ''}{'!' if breaking else ''}: {subject}"


def _shorten(subject: str, room: int) -> str:
    if len(subject) <= room:
        return subject
    cut = subject[: room + 1]
    words = cut.rsplit(" ", 1)[0].split() if " " in cut else [subject[:room]]
    while len(words) > 1 and words[-1].lower() in STOP_WORDS:
        words.pop()
    return " ".join(words)[:room].rstrip(" ,;:.")


def wrap_body(body: Any, width: int = MAX_LINE) -> str:
    """Paragraphs and '- ' bullets wrapped at ``width``; footer-like lines are dropped (the tool adds footers)."""
    lines = [ln.rstrip() for ln in _text(body).split("\n")]
    paragraphs: List[List[str]] = []
    current: List[str] = []
    for line in lines:
        if FOOTER_LINE_RE.match(line.strip()):
            continue
        if not line.strip():
            if current:
                paragraphs.append(current)
                current = []
        else:
            current.append(line.strip())
    if current:
        paragraphs.append(current)
    blocks: List[str] = []
    for paragraph in paragraphs:
        items: List[List[str]] = []
        for line in paragraph:
            if BULLET_RE.match(line) or not items:
                items.append([line])
            else:
                items[-1].append(line)
        wrapped = []
        for item in items:
            text = " ".join(item)
            bullet = BULLET_RE.match(text)
            indent = " " * len(bullet.group(0)) if bullet else ""
            wrapped.append(textwrap.fill(text, width=width, subsequent_indent=indent, break_long_words=False,
                                         break_on_hyphens=False))
        blocks.append("\n".join(wrapped))
    return "\n\n".join(blocks)


def issue_footers(issues: Sequence[str]) -> Tuple[List[str], List[str]]:
    """Footer lines for issue references ('Closes #12', 'Refs: #3, PROJ-7') and the items that were not references."""
    closing: List[str] = []
    refs: List[str] = []
    rejected: List[str] = []
    for item in issues:
        text = _one_line(item)[:200]
        keyword = ""
        match = CLOSING_RE.match(text)
        if match:
            keyword = {"c": "Closes", "f": "Fixes", "r": "Resolves"}[match.group(1)[0].lower()]
            text = match.group(2).strip()
        if re.fullmatch(r"\d{1,9}", text):
            text = "#" + text
        if not REF_RE.match(text):
            rejected.append(_one_line(item)[:80])
            continue
        if keyword:
            line = f"{keyword} {text}" if text.startswith("#") else f"{keyword}: {text}"
            if line not in closing:
                closing.append(line)
        elif text not in refs:
            refs.append(text)
    return closing + ([f"Refs: {', '.join(refs)}"] if refs else []), rejected


def _refs_from_description(description: str) -> List[str]:
    found: List[str] = []
    for keyword, ref in DESCRIPTION_REF_RE.findall(description[:MAX_DESCRIPTION]):
        item = f"{keyword} {ref}".strip()
        if item not in found:
            found.append(item)
    return found[:5]


def check_message(message: str) -> List[str]:
    """Problems with a commit message against Conventional Commits and the 72-column rule (empty when it is fine)."""
    problems: List[str] = []
    lines = message.split("\n")
    header = lines[0]
    match = HEADER_RE.match(header)
    if not match:
        problems.append("The header does not match 'type(scope)!: subject' (lowercase type and scope, one space "
                        "after the colon).")
    else:
        if match.group("type") not in COMMIT_TYPES:
            problems.append(f"'{match.group('type')}' is not a Conventional Commits type ({', '.join(COMMIT_TYPES)}).")
        subject = match.group("subject")
        if subject.endswith("."):
            problems.append("The subject ends with a period.")
        first = subject.split()[0]
        if _is_non_imperative(first):
            problems.append(f"The subject starts with '{first}', which is not the imperative mood (write 'add', not "
                            "'added' or 'adding').")
    if len(header) > MAX_HEADER:
        problems.append(f"The header has {len(header)} characters; at most {MAX_HEADER} are allowed.")
    if len(lines) > 1 and lines[1] != "":
        problems.append("A blank line must follow the header.")
    for number, line in enumerate(lines[1:], 2):
        if len(line) > MAX_LINE and " " in line.strip():
            problems.append(f"Line {number} has {len(line)} characters; wrap at {MAX_LINE}.")
    return problems


class CommitDraft(BaseModel):
    type: CommitType
    scope: str = Field(description="One short lowercase noun for the area changed, or an empty string for none.")
    subject: str = Field(description="Imperative summary ('add', not 'added'), lowercase first word, no trailing "
                                     "period; the whole header must fit in 72 characters.")
    body: str = Field(description="What changed and why, wrapped prose or '- ' bullets; no footers. Empty only for "
                                  "trivial changes.")
    breaking: bool = Field(description="True only if users of a public API, CLI, config or data format must change "
                                       "something.")
    breaking_description: str = Field(description="When breaking: what breaks and how to migrate, one or two "
                                                  "sentences. Otherwise an empty string.")
    alternative_headers: List[str] = Field(description="Two other complete headers 'type(scope): subject' that would "
                                                       "also fit.")


COMMIT_PROMPT = """You write git commit messages that follow Conventional Commits 1.0.0.

{context}

Rules:
- type: feat (new capability for users), fix (bug fix), docs, style (formatting only), refactor (no behaviour change),
  perf, test, build (build system or dependencies), ci, chore (maintenance), revert.{type_rule}
- scope: one short lowercase noun for the area changed (module, package, component), or "" when the change is
  cross-cutting.{scope_rule}
- subject: imperative mood ("add", not "added" or "adds"), lowercase first word, no trailing period, specific
  ("validate email before signup", not "update code"). The whole header "type(scope): subject" has at most 72
  characters; aim for 50.
- body: what changed and why: the motivation, the previous behaviour and side effects, not a line-by-line tour. Short
  paragraphs or "- " bullets. Use only what the diff and description show; do not invent reasons. Empty only for a
  trivial change. No footers in the body.
- breaking: true only if users of a public API, CLI, config or data format must change something (removed or
  renamed public functions, classes, endpoints or options; changed signatures or defaults that break callers).{breaking_rule}
  Then breaking_description says what breaks and how to migrate.
- alternative_headers: two other complete headers that would also fit (another scope, type or wording)."""


class Commit_Message_Writer_Tool(BaseTool):
    tool_category = "Software engineering"
    load_with_all = False
    require_llm_engine = True

    def __init__(self, model_string: Optional[str] = None) -> None:
        super().__init__(
            tool_name="Commit_Message_Writer_Tool",
            tool_description="Writes a Conventional Commits 1.0.0 commit message (type(scope)!: subject, a body "
                             "wrapped at 72 columns explaining what and why, a BREAKING CHANGE footer when public API "
                             "is removed or renamed, issue references) from a unified diff and/or a description of "
                             "the change. The diff is summarized locally (files, lines added/removed, removed public "
                             "definitions) and the header format and line lengths are checked locally. Use it to word "
                             "a commit; to review code changes for bugs use a code review tool instead.",
            tool_version="1.0.0",
            input_types={
                "diff": "str - Unified diff, e.g. the output of 'git diff --staged' (the model sees the first 60,000 "
                        "characters; all of it is summarized).",
                "description": "str - What the change does and why, in plain words (optional with a diff; needed "
                               "without one).",
                "issues": "list[str] - Issue references, e.g. ['closes #42', 'PROJ-7'] or '#42, #43' (optional; "
                          "'#123' references in the description are used when this is empty).",
                "scope": "str - Force this scope, e.g. 'auth' (optional).",
                "commit_type": "str - Force this type: feat, fix, docs, style, refactor, perf, test, build, ci, "
                               "chore or revert (optional).",
                "breaking": "str - 'auto' (default: decided from the diff), 'yes' or 'no'.",
            },
            output_type="dict - {'message': full commit message, 'header', 'type', 'scope', 'breaking', "
                        "'alternative_headers': [2 headers], 'diff_summary': {'files_changed', 'lines_added', "
                        "'lines_removed', 'files', 'removed_public_definitions', ...}, 'checks': {...}, "
                        "'warnings': [...]}; {'error': ...} on failure.",
            demo_commands=[
                {"command": 'execution = tool.execute(diff="diff --git a/src/auth/login.py b/src/auth/login.py\\n'
                            '--- a/src/auth/login.py\\n+++ b/src/auth/login.py\\n@@ -10,2 +10,3 @@\\n def login(user):'
                            '\\n-    return check(user)\\n+    if not user.active:\\n+        raise Inactive()\\n'
                            '+    return check(user)\\n", issues="closes #42")',
                 "description": "Write a commit message for a staged diff that closes issue #42."},
                {"command": 'execution = tool.execute(description="Remove the deprecated v1 /orders endpoint; '
                            'clients must call /v2/orders", breaking="yes", scope="api")',
                 "description": "Write a breaking-change message from a description alone."},
            ],
            user_metadata={
                "limitation": "The model infers the motivation from the diff and description; give the 'why' in "
                              "description when it is not obvious from the code. Removed-API detection is a line "
                              "heuristic for Python, JS/TS, Go, Rust, Java and C# definitions.",
                "best_practice": "Pass the staged diff ('git diff --staged') plus one sentence of intent. Use "
                                 "breaking='yes' or 'no' when you know better than the heuristic. Commit with "
                                 "'git commit -F <file>' so the blank lines and wrapping survive.",
            },
            model_string=model_string,
        )

    def execute(self, diff: str = "", description: str = "", issues: Any = None, scope: str = "",
                commit_type: str = "", breaking: Any = "auto") -> Dict[str, Any]:
        started = time.monotonic()
        diff = _text(diff)
        description = _text(description).strip()
        if not diff.strip() and not description:
            return error_result("Give a unified diff (diff='...', e.g. from 'git diff --staged') and/or a "
                                "description of the change.")
        if len(diff) > MAX_DIFF_INPUT:
            return error_result(f"The diff has {len(diff):,} characters; at most {MAX_DIFF_INPUT:,} are accepted. "
                                "Pass the diff of fewer files or 'git diff --stat' plus a description.")
        type_hint = str(commit_type or "").strip().lower()
        if type_hint and type_hint not in COMMIT_TYPES:
            return error_result(f"commit_type must be one of {', '.join(COMMIT_TYPES)}, not '{commit_type}'.")
        breaking_mode = self._breaking_mode(breaking)
        if breaking_mode is None:
            return error_result("breaking must be 'auto', 'yes' or 'no'.")
        scope_hint = normalize_scope(scope)
        warnings: List[str] = []
        if len(description) > MAX_DESCRIPTION:
            description = clip(description, MAX_DESCRIPTION)
            warnings.append(f"The description was cut to {MAX_DESCRIPTION} characters.")

        summary = summarize_diff(diff) if diff.strip() else None
        if summary is not None and summary["files_changed"] == 0:
            warnings.append("The diff has no file headers or hunks; it was passed to the model as plain text.")
        issue_items = _as_list(issues, limit=10) or _refs_from_description(description)
        issue_lines, rejected = issue_footers(issue_items)
        if rejected:
            warnings.append("Not issue references, left out: " + ", ".join(rejected))

        context: List[str] = []
        if summary is not None and summary["files_changed"]:
            context.append("Change summary (computed from the diff):\n" + _summary_text(summary))
        if description:
            context.append(f'Author\'s description of the change:\n"""\n{description}\n"""')
        truncated = False
        if diff.strip():
            shown = diff
            if len(diff) > MAX_DIFF_PROMPT:
                shown = diff[:MAX_DIFF_PROMPT].rsplit("\n", 1)[0]
                truncated = True
            context.append("Diff" + (" (cut; the summary above covers all of it)" if truncated else "") +
                           f":\n```diff\n{shown}\n```")
        if issue_lines:
            context.append("The tool adds these footers itself: " + "; ".join(issue_lines))
        prompt = COMMIT_PROMPT.format(
            context="\n\n".join(context),
            type_rule=f"\n  The author fixed the type to '{type_hint}'." if type_hint else "",
            scope_rule=f"\n  The author fixed the scope to '{scope_hint}'." if scope_hint else "",
            breaking_rule={"yes": "\n  The author says this change IS breaking.",
                           "no": "\n  The author says this change is NOT breaking."}.get(breaking_mode, ""),
        )

        try:
            draft = _call_model(self.model_string, prompt, CommitDraft, 1500)
        except ToolError as exc:
            return error_result(str(exc))
        first_seconds = time.monotonic() - started
        result = self._assemble(draft, summary, type_hint, scope_hint, breaking_mode, issue_lines)
        retried = False
        if result["problems"]:
            if _remaining(started) > 10 + first_seconds:
                retry = (prompt + "\n\nYour previous draft:\n" + result["message"] + "\n\nIt has these problems; "
                         "answer again in full with them fixed:\n- " + "\n- ".join(result["problems"]))
                try:
                    second = _call_model(self.model_string, retry, CommitDraft, 1500)
                except ToolError as exc:
                    warnings.append(f"The fix-up call failed: {exc}")
                else:
                    retried = True
                    again = self._assemble(second, summary, type_hint, scope_hint, breaking_mode, issue_lines)
                    if len(again["problems"]) <= len(result["problems"]):
                        result = again
            else:
                warnings.append("No time was left to send the problems back to the model.")
        if len(result["header"]) > MAX_HEADER:
            result = self._shorten_header(result)
            warnings.append("The header was still too long, so the subject was shortened locally.")
        problems = check_message(result["message"])
        if summary and summary["removed_public_definitions"] and not result["breaking"] and breaking_mode == "auto":
            warnings.append("The diff removes public definitions (" + ", ".join(summary["removed_public_definitions"][:5])
                            + ") but the message is not marked breaking; check whether callers depend on them.")
        warnings.extend(result["warnings"])

        output: Dict[str, Any] = {
            "message": result["message"],
            "header": result["header"],
            "type": result["type"],
            "scope": result["scope"],
            "breaking": result["breaking"],
            "alternative_headers": result["alternatives"],
            "checks": {"header_valid": not any("header" in p.lower() or "subject" in p.lower() for p in problems),
                       "header_length": len(result["header"]),
                       "longest_line": max(len(line) for line in result["message"].split("\n")),
                       "problems": problems, "retried": retried},
        }
        if summary is not None:
            output["diff_summary"] = summary
            if truncated:
                output["diff_truncated_for_model"] = True
        if warnings:
            output["warnings"] = warnings
        return output

    @staticmethod
    def _breaking_mode(value: Any) -> Optional[str]:
        if isinstance(value, bool):
            return "yes" if value else "no"
        text = str(value if value is not None else "auto").strip().lower()
        if text in ("", "auto", "detect", "default"):
            return "auto"
        if text in ("yes", "y", "true", "1", "breaking"):
            return "yes"
        if text in ("no", "n", "false", "0", "none"):
            return "no"
        return None

    def _assemble(self, draft: CommitDraft, summary: Optional[Dict[str, Any]], type_hint: str, scope_hint: str,
                  breaking_mode: str, issue_lines: List[str]) -> Dict[str, Any]:
        warnings: List[str] = []
        commit_type = type_hint or draft.type
        scope = scope_hint or normalize_scope(draft.scope)
        subject = normalize_subject(draft.subject)
        problems: List[str] = []
        if not subject:
            problems.append("The subject is empty.")
            subject = "update " + (scope or "code")
        breaking = draft.breaking if breaking_mode == "auto" else breaking_mode == "yes"
        breaking_text = re.sub(r"^BREAKING[ -]CHANGE\s*:?\s*", "", _one_line(draft.breaking_description), flags=re.I)
        if breaking and not breaking_text:
            removed = (summary or {}).get("removed_public_definitions") or []
            if removed:
                breaking_text = "removes " + ", ".join(removed[:5]) + "."
            else:
                problems.append("breaking is true but breaking_description is empty; say what breaks and how to "
                                "migrate.")
        header = make_header(commit_type, scope, breaking, subject)
        body = wrap_body(draft.body)
        footers = []
        if breaking and breaking_text:
            footers.append(textwrap.fill("BREAKING CHANGE: " + breaking_text, width=MAX_LINE, break_long_words=False,
                                         break_on_hyphens=False))
        footers.extend(issue_lines)
        message = "\n\n".join(part for part in (header, body, "\n".join(footers)) if part)
        problems.extend(check_message(message))
        if not draft.body.strip() and summary and summary["lines_added"] + summary["lines_removed"] > 20:
            warnings.append("The message has no body although the change is not trivial.")
        alternatives = self._alternatives(draft.alternative_headers, header, breaking, commit_type, scope, subject,
                                          (summary or {}).get("suggested_scope", ""))
        return {"message": message, "header": header, "type": commit_type, "scope": scope, "subject": subject,
                "breaking": breaking, "body": body, "footers": footers, "alternatives": alternatives,
                "problems": problems, "warnings": warnings}

    @staticmethod
    def _alternatives(candidates: Sequence[str], header: str, breaking: bool, commit_type: str, scope: str,
                      subject: str, suggested_scope: str) -> List[str]:
        found: List[str] = []
        for candidate in list(candidates or [])[:6]:
            match = LOOSE_HEADER_RE.match(_one_line(candidate).strip("`\"'"))
            if not match or match.group("type").lower() not in COMMIT_TYPES:
                continue
            alt = make_header(match.group("type").lower(), normalize_scope(match.group("scope")),
                              breaking or bool(match.group("bang")), normalize_subject(match.group("subject")))
            if HEADER_RE.match(alt) and len(alt) <= MAX_HEADER and alt != header and alt not in found:
                found.append(alt)
        fallbacks = []
        if scope:
            fallbacks.append(make_header(commit_type, "", breaking, subject))
        if suggested_scope and suggested_scope != scope:
            fallbacks.append(make_header(commit_type, suggested_scope, breaking, subject))
        for alt in fallbacks:
            if len(found) >= 2:
                break
            if len(alt) <= MAX_HEADER and alt != header and alt not in found:
                found.append(alt)
        return found[:2]

    @staticmethod
    def _shorten_header(result: Dict[str, Any]) -> Dict[str, Any]:
        scope = result["scope"]
        room = MAX_HEADER - len(make_header(result["type"], scope, result["breaking"], ""))
        if room < 20 and scope:
            scope = ""
            room = MAX_HEADER - len(make_header(result["type"], scope, result["breaking"], ""))
        subject = _shorten(result["subject"], room)
        header = make_header(result["type"], scope, result["breaking"], subject)
        message = "\n\n".join(part for part in (header, result["body"], "\n".join(result["footers"])) if part)
        return {**result, "header": header, "scope": scope, "subject": subject, "message": message}


# --------------------------------------------------------------------------- #
# User stories
# --------------------------------------------------------------------------- #
MOSCOW = ("Must", "Should", "Could", "Won't")
FIBONACCI = (1, 2, 3, 5, 8, 13, 21)
REQUIRED_NFR = ("security", "performance", "usability", "privacy")
MAX_REQUIREMENTS = 30_000
STORY_RE = re.compile(r"^As an? [^,]{1,80}, I want .{3,}?, so that .{3,}\.$", re.S)
COMMON_VERBS = {"view", "see", "mark", "record", "receive", "generate", "export", "edit", "create", "add", "update",
                "delete", "remove", "manage", "track", "log", "sign", "reset", "search", "filter", "download",
                "upload", "approve", "reject", "submit", "get", "be", "set", "enter", "check", "select", "send",
                "notify", "access", "configure", "assign", "import", "print", "review", "monitor", "register",
                "change", "cancel", "book", "pay", "share", "compare", "schedule", "know", "find", "save", "correct",
                "request", "invite", "archive", "restore", "define", "customize", "close", "open"}
NfrCategory = Literal["security", "performance", "usability", "privacy", "reliability", "accessibility",
                      "compliance", "maintainability", "scalability"]


class AcceptanceCriterion(BaseModel):
    given: str = Field(description="The context or precondition, without the word 'Given'.")
    when: str = Field(description="The action or event, without the word 'When'.")
    then: str = Field(description="The observable outcome, without the word 'Then'.")


class StoryDraft(BaseModel):
    id: str = Field(description="US-01, US-02, ... in order.")
    epic: str = Field(description="Short name of the feature area; related stories share it.")
    role: str = Field(description="The user role, singular, without an article, e.g. 'teacher'.")
    goal: str = Field(description="What the role wants, phrased to follow 'I want', e.g. 'to mark attendance for my "
                                  "class from my phone'.")
    benefit: str = Field(description="Why, phrased to follow 'so that', e.g. 'absences are recorded the same day'.")
    acceptance_criteria: List[AcceptanceCriterion] = Field(description="2 to 4 criteria, at least one negative or "
                                                                       "edge case where it matters.")
    priority: Literal["Must", "Should", "Could", "Won't"]
    story_points: int = Field(description="Relative size on the Fibonacci scale: 1, 2, 3, 5, 8 or 13.")
    dependencies: List[str] = Field(description="Ids of stories that must be done first; empty if none.")


class NonFunctionalRequirement(BaseModel):
    category: NfrCategory
    requirement: str
    measure: str = Field(description="A measurable target or how it is verified, e.g. '95% of pages load in under "
                                     "2 s on 4G'.")


class OpenQuestion(BaseModel):
    question: str = Field(description="A question for a stakeholder; quote the unclear phrase.")
    why_it_matters: str
    related_stories: List[str] = Field(description="Ids of affected stories; empty if none.")


class Backlog(BaseModel):
    stories: List[StoryDraft]
    non_functional_requirements: List[NonFunctionalRequirement]
    open_questions: List[OpenQuestion]
    assumptions: List[str]


class BacklogRepair(BaseModel):
    stories: List[StoryDraft] = Field(description="The corrected stories, keeping their ids.")
    non_functional_requirements: List[NonFunctionalRequirement] = Field(description="Requirements for the missing "
                                                                                    "categories only.")


STORY_PROMPT = """You are a product owner turning requirements into an agile backlog.
{product}
Requirements:
\"\"\"
{requirements}
\"\"\"
{roles}
Write at most {max_stories} user stories that together cover every functional requirement above.
- Each story: role (a user role named or implied by the requirements, singular), goal (follows "I want", e.g. "to mark
  attendance for my class"), benefit (follows "so that": the value to that role) and epic (the feature area; related
  stories share an epic). Write for the users, not the developers.
- Stories are small, independent and testable (INVEST); split anything bigger than 13 points.
- acceptance_criteria: 2 to 4 per story in Given (context) / When (action) / Then (observable outcome) form, with at
  least one negative or edge case where it matters (invalid input, missing permission, duplicates, offline).
- priority (MoSCoW): Must = unusable or non-compliant without it; Should = important, a workaround exists; Could = nice
  to have; Won't = explicitly deferred by the requirements (rare).
- story_points: relative size on the Fibonacci scale 1, 2, 3, 5, 8, 13.
- dependencies: ids of stories that must be done first (e.g. signing in before marking attendance).
- non_functional_requirements: at least one each for security, performance, usability and privacy (and reliability,
  accessibility or compliance when the requirements imply them), each with a measurable target.
- open_questions: ambiguities, gaps or contradictions a stakeholder must resolve; quote the unclear phrase and say why
  it matters.
- assumptions: what you assumed to write the stories.
Do not invent features the requirements neither ask for nor imply; raise uncertain ones as open questions."""


def _article(role: str) -> str:
    low = role.lower()
    if low.startswith(("user", "uni", "use", "eu", "one ", "once")):
        return "a"
    if low.startswith(("hour", "honest", "heir")) or low[:1] in "aeiou":
        return "an"
    return "a"


def _strip_prefix(text: str, prefixes: Sequence[str]) -> str:
    changed = True
    while changed:
        changed = False
        for prefix in prefixes:
            if text.lower().startswith(prefix):
                text = text[len(prefix):].lstrip(" ,:")
                changed = True
    return text


def _clean_role(role: Any) -> str:
    text = _strip_prefix(_one_line(role).strip(" .,"), ("as an ", "as a ", "as ", "an ", "a ", "the "))
    words = [w[:1].lower() + w[1:] if w[:1].isupper() and w[1:].islower() else w for w in text.split()]
    return " ".join(words)


def _clean_goal(goal: Any) -> str:
    text = _strip_prefix(_one_line(goal).rstrip(" .,;"), ("i want to ", "i want ", "i would like to ",
                                                           "i would like ", "i need to ", "i need ", "want to "))
    if text and not text.lower().startswith("to ") and text.split()[0].lower() in COMMON_VERBS:
        text = "to " + text
    return text


def _clean_benefit(benefit: Any) -> str:
    text = _strip_prefix(_one_line(benefit).rstrip(" .,;"), ("so that ", "so "))
    for prefix in ("in order to ", "to "):
        if text.lower().startswith(prefix):
            text = "I can " + text[len(prefix):]
    return text


def _clean_criterion(part: Any, word: str) -> str:
    return _strip_prefix(_one_line(part).rstrip(" .,;"), (word + " ", "and ")).strip()


def story_text(role: str, goal: str, benefit: str) -> str:
    return f"As {_article(role)} {role}, I want {goal}, so that {benefit}."


def _snap_points(points: Any) -> int:
    value = _as_int(points, 3, 1, 100)
    return min(FIBONACCI, key=lambda f: (abs(f - value), -f))


def normalize_story(draft: StoryDraft) -> Dict[str, Any]:
    """A story dict in the template with rendered criteria, plus the problems the template check found."""
    role, goal, benefit = _clean_role(draft.role), _clean_goal(draft.goal), _clean_benefit(draft.benefit)
    problems: List[str] = []
    for name, value in (("role", role), ("goal", goal), ("benefit", benefit)):
        if not value:
            problems.append(f"missing {name}")
    if goal and benefit and _norm(goal.removeprefix("to ")) == _norm(benefit):
        problems.append("the benefit only repeats the goal")
    criteria = []
    for criterion in draft.acceptance_criteria[:6]:
        given = _clean_criterion(criterion.given, "given")
        when = _clean_criterion(criterion.when, "when")
        then = _clean_criterion(criterion.then, "then")
        if given and when and then:
            criteria.append(f"Given {given}, when {when}, then {then}")
    if not criteria:
        problems.append("no complete Given/When/Then acceptance criterion")
    text = story_text(role or "user", goal or "...", benefit or "...")
    if not problems and not STORY_RE.match(text):
        problems.append("does not follow 'As a <role>, I want <goal>, so that <benefit>'")
    return {"id": _one_line(draft.id), "epic": _one_line(draft.epic) or "General", "role": role or "user",
            "story": text, "acceptance_criteria": criteria, "priority": draft.priority,
            "points": _snap_points(draft.story_points), "raw_points": draft.story_points,
            "depends_on": _as_list(draft.dependencies, limit=10), "problems": problems}


def _find_cycles(graph: Dict[str, List[str]]) -> List[str]:
    cycles: List[str] = []
    state: Dict[str, int] = {}

    def visit(node: str, path: List[str]) -> None:
        state[node] = 1
        for nxt in graph.get(node, []):
            if state.get(nxt) == 1:
                cycle = path[path.index(nxt):] + [nxt]
                text = " -> ".join(cycle)
                if text not in cycles:
                    cycles.append(text)
            elif nxt not in state:
                visit(nxt, path + [nxt])
        state[node] = 2

    for node in graph:
        if node not in state:
            visit(node, [node])
    return cycles[:5]


class User_Story_Writer_Tool(BaseTool):
    tool_category = "Software engineering"
    load_with_all = False
    require_llm_engine = True

    def __init__(self, model_string: Optional[str] = None) -> None:
        super().__init__(
            tool_name="User_Story_Writer_Tool",
            tool_description="Turns requirements text (a problem statement, feature request or specification, e.g. "
                             "a Student Attendance Management System) into an agile backlog: user stories 'As a "
                             "<role>, I want <goal>, so that <benefit>' grouped by epic and role, each with "
                             "Given/When/Then acceptance criteria, a MoSCoW priority, Fibonacci story points and "
                             "dependencies, plus non-functional requirements (security, performance, usability, "
                             "privacy) and open questions about ambiguities. Every story is checked locally against "
                             "the template. For test cases from a spec use Test_Case_Designer_Tool.",
            tool_version="1.0.0",
            input_types={
                "requirements": "str - The requirements or problem statement (at most 30,000 characters).",
                "product": "str - Product name or one line of context, e.g. 'Student Attendance Management System' "
                           "(optional).",
                "roles": "list[str] - Roles to write for, e.g. ['teacher', 'student', 'administrator'] or a "
                         "comma-separated string (optional; otherwise taken from the requirements).",
                "max_stories": "int - Maximum number of stories (default 10, at most 20; fewer answer faster).",
            },
            output_type="dict - {'summary': {'stories', 'epics', 'total_points', 'by_priority'}, 'epics': [{'epic', "
                        "'stories': [{'id', 'story', 'priority', 'points', 'acceptance_criteria', 'depends_on'}]}], "
                        "'roles': {role: [ids]}, 'non_functional_requirements': {category: [...]}, "
                        "'open_questions': [...], 'assumptions': [...], 'checks': {...}}; {'error': ...} on failure.",
            demo_commands=[
                {"command": 'execution = tool.execute(requirements="Build a Student Attendance Management System. '
                            'Teachers mark students present, absent or late for each class session. Students see '
                            'their attendance percentage. Parents are notified when a child is absent. '
                            'Administrators manage classes and export monthly reports.", '
                            'product="Student Attendance Management System")',
                 "description": "Write a backlog for an attendance system."},
                {"command": 'execution = tool.execute(requirements="Customers can reset a forgotten password by '
                            'email; links expire after 30 minutes.", roles="customer, support agent", '
                            'max_stories=4)',
                 "description": "Write a few stories for one feature and two roles."},
            ],
            user_metadata={
                "limitation": "Story points are relative guesses without team velocity; priorities follow what the "
                              "requirements say and should be confirmed with stakeholders. Very long requirement "
                              "documents give shallower stories.",
                "best_practice": "Call once per module or epic for large systems (max_stories 10 or less answers "
                                 "fastest). Answer the open_questions, then call again with the answers added. Pair "
                                 "with Test_Case_Designer_Tool to derive test cases from the acceptance criteria.",
            },
            model_string=model_string,
        )

    def execute(self, requirements: str = "", product: str = "", roles: Any = None,
                max_stories: int = 10) -> Dict[str, Any]:
        started = time.monotonic()
        requirements = _text(requirements).strip()
        if not requirements:
            return error_result("Give the requirements text, e.g. requirements='Teachers mark attendance for each "
                                "class...'.")
        if len(requirements) > MAX_REQUIREMENTS:
            return error_result(f"The requirements have {len(requirements):,} characters; at most "
                                f"{MAX_REQUIREMENTS:,} are accepted. Split them by module and call once per module.")
        if len(requirements.split()) < 4:
            return error_result("The requirements are too short to write stories from; describe who uses the "
                                "system and what they need to do.")
        max_stories = _as_int(max_stories, 10, 1, 20)
        role_list = [_clean_role(r) for r in _as_list(roles, limit=10)]
        product = clip(_one_line(product), 200)
        prompt = STORY_PROMPT.format(
            product=f"Product: {product}\n" if product else "",
            requirements=requirements,
            roles=f"Write the stories for these roles: {', '.join(role_list)}.\n" if role_list else "",
            max_stories=max_stories,
        )
        try:
            backlog = _call_model(self.model_string, prompt, Backlog, min(8000, 1500 + 320 * max_stories),
                                  hint="Try a smaller max_stories or shorter requirements.")
        except ToolError as exc:
            return error_result(str(exc))
        first_seconds = time.monotonic() - started
        stories = [normalize_story(s) for s in backlog.stories[: max_stories + 5]]
        nfrs = list(backlog.non_functional_requirements[:20])
        if not stories:
            return error_result("The model returned no stories; describe the users and what they need in more "
                                "detail.")
        warnings: List[str] = []
        repaired = False
        broken = [s for s in stories if s["problems"]]
        missing_nfr = [c for c in REQUIRED_NFR if c not in {n.category for n in nfrs}]
        if broken or missing_nfr:
            if _remaining(started) > 12 + 0.4 * first_seconds:
                drafts = {_one_line(d.id): d for d in backlog.stories}
                lines = [f"- {s['id']}: {', '.join(s['problems'])}. Draft: "
                         f"{clip(drafts[s['id']].model_dump_json() if s['id'] in drafts else s['story'], 900)}"
                         for s in broken[:8]]
                repair_prompt = (
                    STORY_PROMPT.format(product=f"Product: {product}\n" if product else "",
                                        requirements=clip(requirements, 12_000), roles="", max_stories=max_stories)
                    + "\n\nA local check of your backlog found problems. Return only the corrected stories (same "
                      "ids) and the missing non-functional requirements."
                    + ("\nStories to fix:\n" + "\n".join(lines) if lines else "\nNo story needs fixing: return [].")
                    + (f"\nMissing non-functional categories: {', '.join(missing_nfr)}." if missing_nfr else
                       "\nNo non-functional category is missing: return [].")
                )
                try:
                    repair = _call_model(self.model_string, repair_prompt, BacklogRepair, 2500)
                except ToolError as exc:
                    warnings.append(f"The repair call failed: {exc}")
                else:
                    repaired = True
                    fixed = {}
                    for draft in repair.stories:
                        story = normalize_story(draft)
                        if not story["problems"]:
                            fixed[story["id"]] = story
                    stories = [fixed.get(s["id"], s) if s["problems"] else s for s in stories]
                    nfrs.extend(n for n in repair.non_functional_requirements if n.category in missing_nfr)
            else:
                warnings.append("No time was left to send the failed checks back to the model.")
        return self._format(stories, nfrs, backlog, product, repaired, warnings, max_stories)

    def _format(self, stories: List[Dict[str, Any]], nfrs: List[NonFunctionalRequirement], backlog: Backlog,
                product: str, repaired: bool, warnings: List[str], max_stories: int) -> Dict[str, Any]:
        fixes: List[str] = []
        if len(stories) > max_stories:
            fixes.append(f"Kept the first {max_stories} of {len(stories)} stories.")
            stories = stories[:max_stories]
        # Ids: unique US-NN, with a map for dependencies written against the model's ids.
        id_map: Dict[str, str] = {}
        used: Set[str] = set()
        for number, story in enumerate(stories, 1):
            original = story["id"]
            new_id = original if re.fullmatch(r"[A-Za-z]{1,6}-?\d{1,4}", original or "") and original not in used \
                else f"US-{number:02d}"
            if new_id in used:
                new_id = f"US-{number:02d}x"
            if original and original != new_id:
                fixes.append(f"Renamed story id '{original}' to {new_id}.")
            id_map.setdefault(_norm(original), new_id)
            used.add(new_id)
            story["id"] = new_id
        graph: Dict[str, List[str]] = {}
        for story in stories:
            deps = []
            for dep in story["depends_on"]:
                target = id_map.get(_norm(dep))
                if target is None:
                    fixes.append(f"{story['id']}: dropped the unknown dependency '{dep}'.")
                elif target == story["id"]:
                    fixes.append(f"{story['id']}: dropped a dependency on itself.")
                elif target not in deps:
                    deps.append(target)
            story["depends_on"] = deps
            graph[story["id"]] = deps
            if story["raw_points"] != story["points"]:
                fixes.append(f"{story['id']}: {story['raw_points']} points snapped to {story['points']} (Fibonacci).")
            if story["points"] > 13:
                warnings.append(f"{story['id']} is {story['points']} points; split it into smaller stories.")
        for cycle in _find_cycles(graph):
            warnings.append(f"Circular dependency: {cycle}.")

        epics: "OrderedDict[str, List[Dict[str, Any]]]" = OrderedDict()
        role_map: "OrderedDict[str, List[str]]" = OrderedDict()
        for story in stories:
            entry = {"id": story["id"], "story": story["story"], "priority": story["priority"],
                     "points": story["points"], "acceptance_criteria": story["acceptance_criteria"][:4]}
            if story["depends_on"]:
                entry["depends_on"] = story["depends_on"]
            if story["problems"]:
                entry["problems"] = story["problems"]
            epics.setdefault(story["epic"], []).append(entry)
            role_map.setdefault(story["role"], []).append(story["id"])
        nfr_map: "OrderedDict[str, List[str]]" = OrderedDict()
        for nfr in nfrs:
            text = _one_line(nfr.requirement).rstrip(".")
            measure = _one_line(nfr.measure).rstrip(".")
            item = f"{text} (target: {measure})" if measure and _norm(measure) not in _norm(text) else text
            if item and item not in nfr_map.get(nfr.category, []):
                nfr_map.setdefault(nfr.category, []).append(clip(item, 300))
        missing_nfr = [c for c in REQUIRED_NFR if c not in nfr_map]
        if missing_nfr:
            warnings.append("No non-functional requirement for: " + ", ".join(missing_nfr) + ".")
        valid_ids = set(id_map.values())
        questions = []
        for question in backlog.open_questions[:10]:
            item: Dict[str, Any] = {"question": clip(_one_line(question.question), 300),
                                    "why_it_matters": clip(_one_line(question.why_it_matters), 200)}
            related = [id_map[_norm(r)] for r in question.related_stories if _norm(r) in id_map]
            if related:
                item["stories"] = [r for r in related if r in valid_ids][:6]
            questions.append(item)
        by_priority = {p: sum(1 for s in stories if s["priority"] == p) for p in MOSCOW}
        invalid = [{"id": s["id"], "problems": s["problems"]} for s in stories if s["problems"]]
        result: Dict[str, Any] = {
            "summary": {"stories": len(stories), "epics": len(epics), "total_points": sum(s["points"] for s in stories),
                        "by_priority": {k: v for k, v in by_priority.items() if v}},
            "epics": [{"epic": name, "stories": items} for name, items in epics.items()],
            "roles": dict(role_map),
            "non_functional_requirements": dict(nfr_map),
            "open_questions": questions,
            "assumptions": [clip(_one_line(a), 300) for a in backlog.assumptions[:8] if _one_line(a)],
            "checks": {"template_ok": len(stories) - len(invalid), "invalid_stories": invalid, "repaired": repaired,
                       "fixes": fixes[:15]},
        }
        if product:
            result["product"] = product
        if warnings:
            result["warnings"] = warnings
        if len(json.dumps(result)) > 12_000:  # keep the observation readable for the planner
            for group in result["epics"]:
                for entry in group["stories"]:
                    entry["acceptance_criteria"] = entry["acceptance_criteria"][:2]
            result["assumptions"] = result["assumptions"][:3]
            result.setdefault("warnings", []).append("Long backlog: only two acceptance criteria per story are shown; "
                                                     "call with a smaller max_stories for all of them.")
        return result


# --------------------------------------------------------------------------- #
# Test case design
# --------------------------------------------------------------------------- #
Technique = Literal["equivalence_partitioning", "boundary_value", "decision_table", "state_transition", "pairwise"]
TECHNIQUES: Tuple[str, ...] = get_args(Technique)
TECHNIQUE_ALIASES = {
    "ep": "equivalence_partitioning", "ecp": "equivalence_partitioning", "equivalence": "equivalence_partitioning",
    "equivalence_class": "equivalence_partitioning", "equivalence_classes": "equivalence_partitioning",
    "equivalence_class_partitioning": "equivalence_partitioning", "partitioning": "equivalence_partitioning",
    "bva": "boundary_value", "boundary": "boundary_value", "boundaries": "boundary_value",
    "boundary_values": "boundary_value", "boundary_value_analysis": "boundary_value",
    "decision": "decision_table", "decision_tables": "decision_table", "cause_effect": "decision_table",
    "state": "state_transition", "state_machine": "state_transition", "fsm": "state_transition",
    "state_transitions": "state_transition", "state_transition_testing": "state_transition",
    "all_pairs": "pairwise", "allpairs": "pairwise", "pair_wise": "pairwise", "combinatorial": "pairwise",
    "orthogonal_array": "pairwise",
}
TECHNIQUE_RULES = {
    "equivalence_partitioning": "Equivalence partitioning: split every input into valid and invalid classes and test "
                                "one representative of each; one invalid class per negative case.",
    "boundary_value": "Boundary value analysis: for every ordered range (numbers, lengths, dates, sizes, counts) test "
                      "each bound and its nearest invalid neighbour (17, 18, 65, 66 for 18..65); list the partitions "
                      "the boundaries separate.",
    "decision_table": "Decision table: list the conditions and their values, write rules R1, R2, ... that cover every "
                      "combination (use '-' for don't care), and test every rule.",
    "state_transition": "State transition testing: list the states, the initial state and every valid transition T1, "
                        "T2, ...; test every transition at least once and add negative cases for events that are not "
                        "allowed in a state.",
    "pairwise": "Pairwise (all-pairs) testing: list the factors and their levels and choose combinations so that every "
                "pair of levels of any two factors appears in at least one test case, with far fewer cases than all "
                "combinations.",
}
MAX_SPEC = 20_000


class InputValue(BaseModel):
    name: str = Field(description="Parameter, field or event name, exactly as in 'parameters' or the spec.")
    value: str = Field(description="The concrete value, e.g. '17', 'ana@example.com', '\"\"', 'null'.")


class TestCaseDraft(BaseModel):
    id: str = Field(description="TC-01, TC-02, ...")
    title: str
    technique: Technique
    covers: List[str] = Field(description="Ids of the partitions (EP1), rules (R1) or transitions (T1) exercised.")
    preconditions: str = Field(description="State before the test; empty string if none.")
    inputs: List[InputValue]
    expected_result: str = Field(description="Specific, observable outcome that follows from the spec; start with "
                                             "'Unspecified:' when the spec is silent.")
    priority: Literal["high", "medium", "low"]
    negative: bool = Field(description="True when the case checks the rejection of invalid input or an invalid "
                                       "transition.")


class TestParameter(BaseModel):
    name: str
    type: Literal["integer", "number", "string", "boolean", "enum", "date", "list", "object", "other"]
    constraints: str = Field(description="The rules for valid values, in words.")
    minimum: Optional[float] = Field(description="Smallest VALID value (inclusive), or null.")
    maximum: Optional[float] = Field(description="Largest VALID value (inclusive), or null.")
    step: Optional[float] = Field(description="Smallest meaningful increment (1 for integers, 0.01 for money), or "
                                              "null.")
    range_applies_to: Literal["value", "length", "none"] = Field(description="'length' when minimum/maximum limit "
                                                                             "the length of a string or list.")


class Partition(BaseModel):
    id: str = Field(description="EP1, EP2, ...")
    parameter: str
    valid: bool
    description: str
    representative: str


class DecisionCondition(BaseModel):
    name: str
    values: List[str] = Field(description="The possible values, e.g. ['Y', 'N'].")


class DecisionRule(BaseModel):
    id: str = Field(description="R1, R2, ...")
    condition_values: List[str] = Field(description="One value per condition, in order; '-' for don't care.")
    action: str


class StateTransition(BaseModel):
    id: str = Field(description="T1, T2, ...")
    from_state: str
    event: str
    to_state: str


class PairwiseFactor(BaseModel):
    name: str
    levels: List[str]


class TestDesign(BaseModel):
    techniques_used: List[Technique]
    parameters: List[TestParameter]
    partitions: List[Partition]
    decision_conditions: List[DecisionCondition]
    decision_rules: List[DecisionRule]
    states: List[str]
    initial_state: str
    transitions: List[StateTransition]
    pairwise_factors: List[PairwiseFactor]
    test_cases: List[TestCaseDraft]
    assumptions: List[str]


class ExtraCases(BaseModel):
    test_cases: List[TestCaseDraft]


TEST_PROMPT = """You are a test analyst designing black-box test cases from a specification; you do not see the
implementation.

Specification:
\"\"\"
{spec}
\"\"\"

Technique: {technique_rule}

Work in this order:
1. parameters: every input (argument, field, configuration, environment condition) with its type and constraints. For
   an ordered range set minimum and maximum to the smallest and largest VALID values, inclusive ('age > 17' for an
   integer gives minimum 18) and step to the smallest meaningful increment (1 for integers, 0.01 for money). For a
   length limit (a password of 8 to 64 characters) set range_applies_to to 'length'. Use null where there is no bound.
2. partitions: the valid and invalid equivalence classes of each parameter, ids EP1, EP2, ..., each with a
   representative value.
3. Fill decision_conditions and decision_rules only for a decision table, states, initial_state and transitions only
   for a state model, pairwise_factors only for pairwise testing; leave the others empty.
4. test_cases (at most {max_cases}, ids TC-01, TC-02, ...): concrete inputs with exact values ('ana@example.com', not
   'a valid email'), named exactly like the parameters; one invalid class per negative case so a failure points at
   one cause; an expected result that is specific and observable (return value, error type or message, state change)
   and follows from the spec. When the spec does not say what happens, start the expected result with
   'Unspecified:' and say what you assume. covers lists the partition, rule or transition ids the case exercises.
- priority: high for core behaviour and likely defects (boundaries, invalid input at entry points), medium for other
  rules, low for rare combinations.
- assumptions: what you assumed where the spec is silent."""


def _first_number(text: str) -> Optional[float]:
    match = re.search(r"-?\d+(?:\.\d+)?(?:[eE][-+]?\d+)?", str(text)[:200].replace(",", ""))
    return float(match.group(0)) if match else None


def _length_of(text: str) -> Optional[float]:
    value = str(text)[:2000].strip()
    match = re.search(r"(\d+)\s*(?:chars?|characters|letters|digits|items|elements|bytes)\b", value, re.I) or \
        re.search(r"['\"][^'\"]{0,5}['\"]\s*\*\s*(\d+)", value)
    if match:
        return float(match.group(1))
    if value.lower() in ("empty", "empty string", "''", '""'):
        return 0.0
    if len(value) >= 2 and value[0] == value[-1] and value[0] in "'\"":
        value = value[1:-1]
    return float(len(value))


def _fmt_number(value: float) -> Any:
    value = round(value, 9)
    return int(value) if float(value).is_integer() else value


def _matching_values(case: TestCaseDraft, name: str) -> List[str]:
    key = _norm(name)
    exact = [i.value for i in case.inputs if _norm(i.name) == key]
    if exact or not key:
        return exact
    return [i.value for i in case.inputs if key in _norm(i.name) or (_norm(i.name) and _norm(i.name) in key)]


def boundary_report(parameters: Sequence[TestParameter], cases: Sequence[TestCaseDraft]) -> List[Dict[str, Any]]:
    """For each parameter with a numeric range: the 2-value boundary set (each bound and its nearest invalid
    neighbour) and which of those values no test case uses."""
    report = []
    for param in parameters:
        low, high = param.minimum, param.maximum
        if (low is None and high is None) or param.range_applies_to == "none" and param.type not in ("integer",
                                                                                                    "number", "date"):
            continue
        if low is not None and high is not None and high < low:
            report.append({"parameter": param.name, "problem": f"maximum {high} is below minimum {low}"})
            continue
        step = param.step if param.step and param.step > 0 else (
            1.0 if param.type == "integer" or param.range_applies_to == "length" else None)
        values: List[float] = []
        if low is not None:
            values += ([low - step] if step else []) + [low]
        if high is not None:
            values += [high] + ([high + step] if step else [])
        if param.range_applies_to == "length":
            values = [v for v in values if v >= 0]
        values = list(dict.fromkeys(round(v, 9) for v in values))
        used: List[float] = []
        for case in cases:
            for raw in _matching_values(case, param.name):
                number = _length_of(raw) if param.range_applies_to == "length" else _first_number(raw)
                if number is not None:
                    used.append(number)
        missing = [v for v in values if not any(abs(v - u) <= 1e-9 * max(1.0, abs(v)) for u in used)]
        bounds = f"{_fmt_number(low) if low is not None else '-inf'}..{_fmt_number(high) if high is not None else 'inf'}"
        entry: Dict[str, Any] = {"parameter": param.name, "valid_range": bounds,
                                 "test_values": [_fmt_number(v) for v in values],
                                 "missing": [_fmt_number(v) for v in missing]}
        if param.range_applies_to == "length":
            entry["of"] = "length"
        if step is None:
            entry["note"] = "no step given, so only the bounds themselves are required"
        report.append(entry)
    return report


def decision_table_report(conditions: Sequence[DecisionCondition], rules: Sequence[DecisionRule],
                          covered: Set[str]) -> Dict[str, Any]:
    """Completeness (missing combinations), conflicts (one combination, two actions) and rule coverage."""
    domains = [list(dict.fromkeys(v.strip() for v in c.values if v.strip())) or ["Y", "N"] for c in conditions]
    total = 1
    for domain in domains:
        total *= len(domain)
    seen: Dict[Tuple[str, ...], Tuple[str, str]] = {}
    conflicts: List[str] = []
    malformed: List[str] = []
    for rule in rules:
        if len(rule.condition_values) != len(conditions):
            malformed.append(f"{rule.id} has {len(rule.condition_values)} values for {len(conditions)} conditions")
            continue
        options = []
        for value, domain in zip(rule.condition_values, domains, strict=False):
            value = value.strip()
            if value.lower() in ("-", "*", "any", "", "n/a", "\u2014", "don't care", "dont care"):
                options.append(domain)
            else:
                options.append([d for d in domain if _norm(d) == _norm(value)] or [value])
        size = 1
        for option in options:
            size *= len(option)
        if size > 4096:
            continue
        for combo in product(*options):
            key = tuple(_norm(x) for x in combo)
            if key in seen and _norm(seen[key][1]) != _norm(rule.action):
                conflict = f"{seen[key][0]} and {rule.id} give different actions for the same conditions"
                if conflict not in conflicts:
                    conflicts.append(conflict)
            seen.setdefault(key, (rule.id, rule.action))
    report: Dict[str, Any] = {"combinations": total, "rules": len(rules)}
    if total <= 4096:
        missing = [", ".join(f"{c.name}={v}" for c, v in zip(conditions, combo, strict=False)) for combo in product(*domains)
                   if tuple(_norm(x) for x in combo) not in seen]
        report["missing_combinations"] = missing[:10]
        report["missing_count"] = len(missing)
    report["conflicts"] = conflicts[:10]
    if malformed:
        report["malformed_rules"] = malformed[:10]
    report["uncovered_rules"] = [r.id for r in rules if _norm(r.id) not in covered]
    return report


def state_model_report(states: Sequence[str], initial: str, transitions: Sequence[StateTransition],
                       cases: Sequence[TestCaseDraft], covered: Set[str]) -> Dict[str, Any]:
    """Undeclared and unreachable states, ambiguous transitions and transitions no test case exercises."""
    declared = [s.strip() for s in states if s.strip()]
    known = {_norm(s) for s in declared}
    undeclared = []
    for t in transitions:
        for state in (t.from_state, t.to_state):
            if state.strip() and _norm(state) not in known:
                known.add(_norm(state))
                undeclared.append(state.strip())
    start = _norm(initial) if initial.strip() else (_norm(declared[0]) if declared else "")
    reached = {start} if start else set()
    frontier = [start] if start else []
    while frontier:
        node = frontier.pop()
        for t in transitions:
            if _norm(t.from_state) == node and _norm(t.to_state) not in reached:
                reached.add(_norm(t.to_state))
                frontier.append(_norm(t.to_state))
    targets: Dict[Tuple[str, str], Set[str]] = {}
    for t in transitions:
        targets.setdefault((_norm(t.from_state), _norm(t.event)), set()).add(_norm(t.to_state))
    report: Dict[str, Any] = {
        "states": len(known), "transitions": len(transitions),
        "unreachable_states": [s for s in declared + undeclared if _norm(s) not in reached] if start else [],
        "uncovered_transitions": [f"{t.id} ({t.from_state} --{t.event}--> {t.to_state})" for t in transitions
                                  if _norm(t.id) not in covered],
        "negative_cases": sum(1 for c in cases if c.negative and c.technique == "state_transition"),
    }
    if undeclared:
        report["undeclared_states"] = undeclared[:10]
    ambiguous = [f"{t.from_state} + {t.event}" for t in transitions
                 if len(targets.get((_norm(t.from_state), _norm(t.event)), ())) > 1]
    if ambiguous:
        report["ambiguous"] = list(dict.fromkeys(ambiguous))[:5]
    return report


def pairwise_report(factors: Sequence[PairwiseFactor], cases: Sequence[TestCaseDraft]) -> Dict[str, Any]:
    """How many pairs of factor levels the test cases cover, and which are missing."""
    usable = []
    for factor in factors:
        levels = OrderedDict((_norm(level), level.strip()) for level in factor.levels if _norm(level))
        if len(levels) >= 2:
            usable.append((factor.name, levels))
    if len(usable) < 2:
        return {}
    all_pairs: Set[Tuple[int, str, int, str]] = set()
    for (i, (_, left)), (j, (_, right)) in combinations(enumerate(usable), 2):
        for a in left:
            for b in right:
                all_pairs.add((i, a, j, b))
    exhaustive = 1
    for _, levels in usable:
        exhaustive *= len(levels)
    if len(all_pairs) > 5000:
        return {"factors": len(usable), "pairs": len(all_pairs), "note": "too many pairs to check"}
    covered: Set[Tuple[int, str, int, str]] = set()
    for case in cases:
        assignment: Dict[int, str] = {}
        for i, (name, levels) in enumerate(usable):
            for value in _matching_values(case, name):
                if _norm(value) in levels:
                    assignment[i] = _norm(value)
                    break
        for i, j in combinations(sorted(assignment), 2):
            covered.add((i, assignment[i], j, assignment[j]))
    missing = sorted(all_pairs - covered)
    return {
        "factors": len(usable), "pairs": len(all_pairs), "covered_pairs": len(all_pairs) - len(missing),
        "coverage_percent": round(100.0 * (len(all_pairs) - len(missing)) / len(all_pairs), 1),
        "exhaustive_combinations": exhaustive,
        "missing_pairs": [f"{usable[i][0]}={usable[i][1][a]} + {usable[j][0]}={usable[j][1][b]}"
                          for i, a, j, b in missing[:15]],
        "missing_count": len(missing),
    }


def _cell(text: Any, limit: int) -> str:
    return clip(_one_line(text), limit).replace("|", "\\|")


def markdown_table(cases: Sequence[Dict[str, Any]]) -> str:
    rows = ["| ID | Technique | Preconditions | Inputs | Expected result | Priority |",
            "|---|---|---|---|---|---|"]
    for case in cases:
        inputs = "; ".join(f"{k}={v}" for k, v in case["inputs"].items())
        rows.append(f"| {case['id']} | {case['technique'].replace('_', ' ')} | {_cell(case.get('preconditions'), 60)} "
                    f"| {_cell(inputs, 100)} | {_cell(case['expected_result'], 110)} | {case['priority']} |")
    return "\n".join(rows)


class Test_Case_Designer_Tool(BaseTool):
    tool_category = "Software engineering"
    load_with_all = False
    require_llm_engine = True

    def __init__(self, model_string: Optional[str] = None) -> None:
        super().__init__(
            tool_name="Test_Case_Designer_Tool",
            tool_description="Designs black-box test cases from a specification, function signature with its rules, "
                             "or requirements, using equivalence partitioning, boundary value analysis, decision "
                             "tables, state transitions or pairwise testing. Returns the partitions, boundaries, rules "
                             "or states behind the cases, each case (id, technique, preconditions, inputs, expected "
                             "result, priority) and a Markdown table; boundary values, decision-table completeness, "
                             "transition and pairwise coverage are checked locally. It designs cases, it does not "
                             "write test code: pass the cases to Unit_Test_Generator_Tool for that.",
            tool_version="1.0.0",
            input_types={
                "spec": "str - The specification, e.g. a function signature with its rules, a form's validation "
                        "rules or a requirement (at most 20,000 characters).",
                "technique": "str - auto (default), equivalence_partitioning, boundary_value, decision_table, "
                             "state_transition or pairwise.",
                "max_cases": "int - Target number of test cases (default 12, at most 30); the local check may add "
                             "up to 8 more to close gaps.",
            },
            output_type="dict - {'techniques_used', 'analysis': {'parameters', 'partitions', 'boundaries', "
                        "'decision_table', 'state_model', 'pairwise'}, 'test_cases': [{'id', 'title', 'technique', "
                        "'preconditions', 'inputs': {name: value}, 'expected_result', 'priority', 'covers'}], "
                        "'coverage': {...}, 'markdown_table': str, 'assumptions'}; {'error': ...} on failure.",
            demo_commands=[
                {"command": 'execution = tool.execute(spec="def ticket_price(age: int) -> float: children 0-12 pay '
                            '5.00, adults 13-64 pay 12.50, seniors 65-120 pay 7.00; other ages raise ValueError.", '
                            'technique="boundary_value")',
                 "description": "Boundary-value test cases for an age-based price function."},
                {"command": 'execution = tool.execute(spec="An account locks after 3 consecutive failed logins; a '
                            'successful login resets the counter; an administrator can unlock a locked account.", '
                            'technique="state_transition", max_cases=10)',
                 "description": "State-transition test cases for login lockout."},
                {"command": 'execution = tool.execute(spec="The checkout page must work on Chrome, Firefox and '
                            'Safari, on Windows, macOS and Linux, with card or PayPal payment, in English or '
                            'German.", technique="pairwise")',
                 "description": "Pairwise configuration test cases."},
            ],
            user_metadata={
                "limitation": "Expected results are only as precise as the spec; cases where the spec is silent "
                              "start with 'Unspecified:' and need a decision. Coverage checks match input names to "
                              "parameter and factor names, so they can miss cases that name inputs differently.",
                "best_practice": "Give exact rules (ranges, formats, error behaviour) and say inclusive or "
                                 "exclusive. Use technique='auto' for mixed specs. Pair with Unit_Test_Generator_Tool "
                                 "to turn the cases into code, and with User_Story_Writer_Tool to get specs from "
                                 "requirements first.",
            },
            model_string=model_string,
        )

    @staticmethod
    def _technique(value: Any) -> Optional[str]:
        text = re.sub(r"[\s-]+", "_", str(value or "").strip().lower())
        if text in ("", "auto", "any", "default", "all", "mixed"):
            return "auto"
        if text in TECHNIQUES:
            return text
        return TECHNIQUE_ALIASES.get(text) or TECHNIQUE_ALIASES.get(text.replace("_testing", "").replace("_analysis",
                                                                                                         ""))

    def execute(self, spec: str = "", technique: str = "auto", max_cases: int = 12) -> Dict[str, Any]:
        started = time.monotonic()
        spec = _text(spec).strip()
        if not spec:
            return error_result("Give the specification to test, e.g. spec='def ticket_price(age: int) -> float: "
                                "ages 0-12 pay 5.00 ...'.")
        if len(spec) > MAX_SPEC:
            return error_result(f"The spec has {len(spec):,} characters; at most {MAX_SPEC:,} are accepted. Pass one "
                                "function, form or feature at a time.")
        chosen = self._technique(technique)
        if chosen is None:
            return error_result(f"technique must be auto or one of {', '.join(TECHNIQUES)}, not '{technique}'.")
        max_cases = _as_int(max_cases, 12, 1, 30)
        if chosen == "auto":
            rule = ("choose the techniques that fit and list them in techniques_used:\n- " +
                    "\n- ".join(TECHNIQUE_RULES.values()) +
                    "\nEquivalence partitioning and boundary values suit most inputs; add a decision table when the "
                    "outcome depends on combinations of conditions, a state model when behaviour depends on history, "
                    "pairwise when three or more independent parameters each have several values.")
        else:
            rule = TECHNIQUE_RULES[chosen] + f" List '{chosen}' in techniques_used; equivalence partitions may support it."
        prompt = TEST_PROMPT.format(spec=spec, technique_rule=rule, max_cases=max_cases)
        try:
            design = _call_model(self.model_string, prompt, TestDesign, min(9000, 2000 + 260 * max_cases),
                                 hint="Try a smaller max_cases or a shorter spec.")
        except ToolError as exc:
            return error_result(str(exc))
        first_seconds = time.monotonic() - started
        cases = list(design.test_cases[: max_cases + 5])
        if not cases:
            return error_result("The model designed no test cases; give a spec with inputs and expected behaviour.")
        warnings: List[str] = []
        techniques = list(dict.fromkeys(list(design.techniques_used) + [c.technique for c in cases]))
        if chosen != "auto" and chosen not in techniques:
            warnings.append(f"The model did not use {chosen}; the spec may not suit it.")
        coverage = self._coverage(design, cases, techniques, chosen)
        gaps = self._gaps(coverage, cases)
        extended = 0
        if gaps:
            if _remaining(started) > 12 + 0.4 * first_seconds:
                listing = "\n".join(f"- {c.id}: {c.title} | " + "; ".join(f"{i.name}={i.value}" for i in c.inputs)
                                    for c in cases)
                repair_prompt = (prompt + "\n\nYou already designed these test cases:\n" + clip(listing, 6000) +
                                 "\n\nA local coverage check found these gaps:\n- " + "\n- ".join(gaps) +
                                 f"\n\nWrite only the additional test cases (at most 8, ids from TC-{len(cases) + 1:02d})"
                                 " that close the gaps, using the same parameter names.")
                try:
                    extra = _call_model(self.model_string, repair_prompt, ExtraCases, 2500)
                except ToolError as exc:
                    warnings.append(f"The gap-closing call failed: {exc}")
                else:
                    cases.extend(extra.test_cases[:8])
                    extended = len(extra.test_cases[:8])
                    techniques = list(dict.fromkeys(techniques + [c.technique for c in extra.test_cases[:8]]))
                    coverage = self._coverage(design, cases, techniques, chosen)
                    gaps = self._gaps(coverage, cases)
            else:
                warnings.append("No time was left to send the coverage gaps back to the model.")
        return self._format(design, cases, techniques, chosen, coverage, gaps, extended, warnings)

    @staticmethod
    def _coverage(design: TestDesign, cases: Sequence[TestCaseDraft], techniques: Sequence[str],
                  chosen: str) -> Dict[str, Any]:
        covered = set()
        for case in cases:
            covered |= _id_tokens(case.covers)
        coverage: Dict[str, Any] = {}
        if design.partitions:
            invalid = {_norm(p.id) for p in design.partitions if not p.valid}
            mixed = [c.id for c in cases if len(_id_tokens(c.covers) & invalid) > 1]
            coverage["partitions"] = {
                "total": len(design.partitions),
                "uncovered": [p.id for p in design.partitions if _norm(p.id) not in covered],
            }
            if mixed:
                coverage["partitions"]["cases_with_several_invalid_classes"] = mixed[:10]
        wants = set(techniques) | ({chosen} if chosen != "auto" else set())
        if "boundary_value" in wants:
            coverage["boundaries"] = boundary_report(design.parameters, cases)
        if design.decision_conditions and design.decision_rules:
            coverage["decision_table"] = decision_table_report(design.decision_conditions, design.decision_rules,
                                                               covered)
        if design.transitions:
            coverage["state_model"] = state_model_report(design.states, design.initial_state, design.transitions,
                                                         cases, covered)
        if design.pairwise_factors:
            pairwise = pairwise_report(design.pairwise_factors, cases)
            if pairwise:
                coverage["pairwise"] = pairwise
        return coverage

    @staticmethod
    def _gaps(coverage: Dict[str, Any], cases: Sequence[TestCaseDraft]) -> List[str]:
        gaps: List[str] = []
        partitions = coverage.get("partitions", {})
        if partitions.get("uncovered"):
            gaps.append("Partitions no test case covers: " + ", ".join(partitions["uncovered"][:15]))
        missing_values = [f"{b['parameter']}{' length' if b.get('of') == 'length' else ''}={v}"
                          for b in coverage.get("boundaries", []) for v in b.get("missing", [])]
        if missing_values:
            gaps.append("Boundary values no test case uses: " + ", ".join(missing_values[:20]))
        table = coverage.get("decision_table", {})
        if table.get("missing_combinations"):
            gaps.append("Condition combinations no rule covers: " + "; ".join(table["missing_combinations"][:8]))
        if table.get("uncovered_rules"):
            gaps.append("Decision rules no test case exercises: " + ", ".join(table["uncovered_rules"][:15]))
        state = coverage.get("state_model", {})
        if state.get("uncovered_transitions"):
            gaps.append("Transitions no test case exercises: " + ", ".join(state["uncovered_transitions"][:10]))
        if state and not state.get("negative_cases"):
            gaps.append("No negative case for an event that is not allowed in a state.")
        pairwise = coverage.get("pairwise", {})
        if pairwise.get("missing_pairs"):
            gaps.append("Factor-level pairs no test case covers: " + "; ".join(pairwise["missing_pairs"]))
        empty = [c.id for c in cases if not _one_line(c.expected_result)]
        if empty:
            gaps.append("Test cases without an expected result: " + ", ".join(empty[:10]))
        return gaps

    @staticmethod
    def _format(design: TestDesign, cases: Sequence[TestCaseDraft], techniques: Sequence[str], chosen: str,
                coverage: Dict[str, Any], gaps: List[str], extended: int, warnings: List[str]) -> Dict[str, Any]:
        formatted: List[Dict[str, Any]] = []
        used: Set[str] = set()
        for number, case in enumerate(cases, 1):
            case_id = _one_line(case.id)
            if not case_id or case_id in used:
                case_id = f"TC-{number:02d}"
            used.add(case_id)
            entry: Dict[str, Any] = {"id": case_id, "title": clip(_one_line(case.title), 120),
                                     "technique": case.technique,
                                     "inputs": {clip(_one_line(i.name), 40): clip(_one_line(i.value), 200)
                                                for i in case.inputs[:12]},
                                     "expected_result": clip(_one_line(case.expected_result), 400),
                                     "priority": case.priority}
            if _one_line(case.preconditions) and _norm(case.preconditions) not in ("none", "na"):
                entry["preconditions"] = clip(_one_line(case.preconditions), 200)
            if case.covers:
                entry["covers"] = [clip(_one_line(c), 40) for c in case.covers[:8]]
            if case.negative:
                entry["negative"] = True
            formatted.append(entry)
        analysis: Dict[str, Any] = {}
        if design.parameters:
            params = []
            for p in design.parameters[:15]:
                item: Dict[str, Any] = {"name": p.name, "type": p.type, "constraints": clip(_one_line(p.constraints),
                                                                                            160)}
                params.append(item)
            analysis["parameters"] = params
        if design.partitions:
            analysis["partitions"] = [{"id": p.id, "parameter": p.parameter, "valid": p.valid,
                                       "description": clip(_one_line(p.description), 120),
                                       "representative": clip(_one_line(p.representative), 60)}
                                      for p in design.partitions[:30]]
        if coverage.get("boundaries"):
            analysis["boundaries"] = coverage["boundaries"]
        if design.decision_conditions and design.decision_rules:
            analysis["decision_table"] = {
                "conditions": {c.name: c.values for c in design.decision_conditions[:8]},
                "rules": [{"id": r.id, "values": r.condition_values, "action": clip(_one_line(r.action), 120)}
                          for r in design.decision_rules[:20]],
            }
        if design.transitions:
            analysis["state_model"] = {
                "states": design.states[:20], "initial_state": design.initial_state,
                "transitions": [f"{t.id}: {t.from_state} --{t.event}--> {t.to_state}" for t in design.transitions[:25]],
            }
        if design.pairwise_factors:
            analysis["pairwise_factors"] = {f.name: f.levels for f in design.pairwise_factors[:10]}
        unspecified = [c["id"] for c in formatted if c["expected_result"].lower().startswith("unspecified")]
        if unspecified:
            warnings.append("The spec does not say what happens in " + ", ".join(unspecified) +
                            "; confirm those expected results.")
        result: Dict[str, Any] = {
            "technique": chosen,
            "techniques_used": list(techniques),
            "analysis": analysis,
            "test_cases": formatted,
            "coverage": {**coverage, "gaps_remaining": gaps, "cases_added_to_close_gaps": extended},
            "markdown_table": clip(markdown_table(formatted), 5000),
            "assumptions": [clip(_one_line(a), 200) for a in design.assumptions[:6] if _one_line(a)],
            "next_step": "Pass test_cases to Unit_Test_Generator_Tool to turn them into test code.",
        }
        if warnings:
            result["warnings"] = warnings
        return result
