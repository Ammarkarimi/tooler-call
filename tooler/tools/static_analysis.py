"""Static_Analysis_Tool: Ruff's bug, security (Bandit's rules) and style checks on Python code.

Ruff only reads the code; nothing is executed, so it is safe to run on the server. It runs with
``--isolated``: configuration files in the analyzed repository are ignored, so a repository cannot change
what is checked or point the analyzer elsewhere.

Hosts that drop installed executables from the deployment (Vercel keeps the ``ruff`` package but not its
``bin/ruff``) get the binary on first use: the same Ruff version's static (musl) build is downloaded from its
PyPI wheel into the temp folder, checked against PyPI's SHA-256, and reused while the instance lives.
``TOOLER_RUFF_DOWNLOAD=0`` turns that off.
"""

from __future__ import annotations

import glob
import hashlib
import io
import json
import os
import platform
import shutil
import stat
import subprocess
import sys
import tempfile
import threading
import time
import zipfile
from collections import Counter
from typing import Any, Dict, List, Optional, Tuple

import requests

from .base import BaseTool, time_left
from .github_api import SNAPSHOTS, GitHubClient, GitHubError, list_matching, parse_repo
from .github_audit import GENERATED_RE

BUG_RULES = ["E9", "E722", "F", "B", "PLE", "PLW0120", "PLW0127", "PLW0129", "PLW0131", "PLW0406", "PLW0602", "PLW0711",
             "PLW1508", "PLW1509", "PLW2101", "PLW3301", "ASYNC", "RUF006", "RUF012", "RUF013", "RUF016", "RUF017",
             "RUF018", "RUF019", "RUF024"]
SECURITY_RULES = ["S"]
STYLE_RULES = ["E4", "E7", "W", "I", "UP", "SIM", "C4", "C90", "PERF", "N"]
FOCUS = {"default": BUG_RULES + SECURITY_RULES, "bugs": BUG_RULES, "security": SECURITY_RULES,
         "style": STYLE_RULES, "all": BUG_RULES + SECURITY_RULES + STYLE_RULES}
# assert statements; random for non-cryptographic use; calls in defaults (FastAPI's Depends() and similar)
IGNORE = ["S101", "S311", "B008"]
TEST_IGNORES = 'lint.per-file-ignores = {"**/tests/**" = ["S", "B011"], "**/test_*.py" = ["S"], ' \
               '"**/*_test.py" = ["S"], "**/conftest.py" = ["S"]}'
HIGH = {"E999", "F821", "F822", "F823", "F701", "F702", "F704", "F706", "F707", "B012", "S102", "S307", "S506",
        "S602", "S605", "S501", "S323", "S413", "S701", "S604", "PLE0101", "PLE0116", "PLE1142"}
MEDIUM = {"F811", "F632", "F601", "F602", "B006", "B015", "B020", "B023", "B026", "B904", "S301", "S302", "S324",
          "S105", "S106", "S107", "S113", "S608", "S310", "S314", "S318", "S320", "S403", "S502", "S503", "S504",
          "S507", "S508", "S509", "S606", "S612", "RUF006", "RUF013", "ASYNC"}
LOW_PREFIXES = ("E722", "RUF012", "S603", "F401", "F841", "F541", "F403", "F405", "B007", "B009", "B010", "B017",
                "B018", "B905", "S104", "S108", "S110", "S112", "S607")
STYLE_PREFIXES = tuple(STYLE_RULES)
MAX_FILES = 3000
MAX_BYTES = 30 * 1024 * 1024
MAX_SHOWN = 60
MAX_PER_RULE = 8


def _find_ruff() -> Optional[str]:
    try:
        from ruff import find_ruff_bin

        return find_ruff_bin()
    except Exception:  # not installed, or the binary is not where pip puts it
        pass
    found = shutil.which("ruff")
    if found:
        return found
    # Hosts that install packages into a bundle folder: <dir>/bin/ruff or the wheel's data folder.
    for entry in sys.path:
        for candidate in [os.path.join(entry, "bin", "ruff"), os.path.join(entry, "..", "bin", "ruff")] + \
                sorted(glob.glob(os.path.join(entry, "ruff-*.data", "scripts", "ruff"))):
            if os.path.isfile(candidate):
                return os.path.normpath(candidate)
    return None


RUFF_VERSION_FALLBACK = "0.17.7"
PYPI = "https://pypi.org/pypi"
MAX_WHEEL = 40 * 1024 * 1024
_download_lock = threading.Lock()
_download_error = ""


def _make_executable(path: str) -> Optional[str]:
    if os.access(path, os.X_OK):
        return path
    copy = os.path.join(tempfile.gettempdir(), "tooler-ruff")
    try:
        if not os.path.exists(copy):
            shutil.copyfile(path, copy)
        os.chmod(copy, os.stat(copy).st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
        return copy
    except OSError:
        return None


def _ruff_version() -> str:
    try:
        from importlib.metadata import version

        return version("ruff")
    except Exception:
        return RUFF_VERSION_FALLBACK


def _wheel_arch() -> Optional[str]:
    if not sys.platform.startswith("linux"):
        return None
    return {"x86_64": "x86_64", "amd64": "x86_64", "aarch64": "aarch64", "arm64": "aarch64"}.get(
        platform.machine().lower())


def download_allowed() -> bool:
    off = os.getenv("TOOLER_RUFF_DOWNLOAD", "1").strip().lower() in ("0", "false", "no", "off")
    return not off and _wheel_arch() is not None


def download_ruff(timeout: float = 30.0, session: Any = None) -> Optional[str]:
    """Ruff's static binary from its PyPI wheel, cached in the temp folder; None (see _download_error) on failure."""
    global _download_error
    version, arch = _ruff_version(), _wheel_arch()
    target = os.path.join(tempfile.gettempdir(), f"tooler-ruff-{version}")
    if os.path.isfile(target) and os.access(target, os.X_OK):
        return target
    if not arch:
        _download_error = "no Ruff build for this platform"
        return None
    http = session or requests
    with _download_lock:
        if os.path.isfile(target) and os.access(target, os.X_OK):
            return target
        try:
            meta = http.get(f"{PYPI}/ruff/{version}/json", timeout=min(10.0, timeout)).json()
            wheel = next(u for u in meta.get("urls") or []
                         if u.get("filename", "").endswith(f"musllinux_1_2_{arch}.whl"))
            if int(wheel.get("size") or 0) > MAX_WHEEL:
                raise ValueError("the wheel is unexpectedly large")
            response = http.get(wheel["url"], timeout=timeout)
            response.raise_for_status()
            data = response.content
            if hashlib.sha256(data).hexdigest() != (wheel.get("digests") or {}).get("sha256"):
                raise ValueError("the download does not match PyPI's SHA-256")
            with zipfile.ZipFile(io.BytesIO(data)) as wheel_zip:
                binary = wheel_zip.read(f"ruff-{version}.data/scripts/ruff")
            partial = f"{target}.{os.getpid()}.part"
            with open(partial, "wb") as handle:
                handle.write(binary)
            os.chmod(partial, 0o755)
            os.replace(partial, target)
            _download_error = ""
            return target
        except (requests.RequestException, StopIteration, KeyError, ValueError, OSError, zipfile.BadZipFile) as exc:
            _download_error = f"{type(exc).__name__}: {str(exc)[:160]}" if str(exc) else type(exc).__name__
            return None


def ruff_binary(download: bool = False, timeout: float = 30.0) -> Optional[str]:
    """The Ruff executable: installed, or (with ``download``) fetched from PyPI on hosts that drop it."""
    path = _find_ruff()
    if path:
        found = _make_executable(path)
        if found:
            return found
    if download and download_allowed():
        return download_ruff(timeout)
    return None


def severity(code: str) -> str:
    if code in HIGH or code == "syntax-error" or code.startswith(("E9", "PLE")):
        return "high"
    if code in MEDIUM or code.startswith("ASYNC"):
        return "medium"
    if code.startswith(LOW_PREFIXES):
        return "low"
    if code.startswith(("B", "PLW", "RUF")):
        return "medium"
    if code.startswith(("F", "S")):
        return "low"
    return "style"


RANK = {"high": 0, "medium": 1, "low": 2, "style": 3}


def run_ruff(root: str, rules: List[str], timeout: float) -> Tuple[List[Dict[str, Any]], str]:
    binary = ruff_binary(download=True, timeout=max(5.0, min(30.0, timeout - 5)))
    if not binary:
        detail = f" (download failed: {_download_error})" if _download_error else ""
        raise RuntimeError(f"Ruff is not available on the server{detail}.")
    version = subprocess.run([binary, "--version"], capture_output=True, text=True, timeout=10).stdout.strip()
    command = [binary, "check", "--isolated", "--no-cache", "--output-format", "json", "--exit-zero",
               "--target-version", "py312", "--select", ",".join(rules), "--ignore", ",".join(IGNORE),
               "--config", TEST_IGNORES, "."]
    env = {"PATH": os.environ.get("PATH", "/usr/bin:/bin"), "HOME": root, "LANG": "C.UTF-8"}
    proc = subprocess.run(command, cwd=root, capture_output=True, text=True, timeout=max(5.0, timeout), env=env)
    if proc.returncode not in (0, 1):
        raise RuntimeError(f"Ruff failed: {proc.stderr.strip()[-500:]}")
    return json.loads(proc.stdout or "[]"), version


class Static_Analysis_Tool(BaseTool):
    tool_category = "Software engineering"
    load_with_all = False

    def __init__(self, model_string: Optional[str] = None) -> None:
        super().__init__(
            tool_name="Static_Analysis_Tool",
            tool_description=(
                "Checks Python code for bugs and security problems with Ruff, a static analyzer: undefined names, "
                "syntax errors, mutable default arguments, unreachable or wrong exception handling, likely logic "
                "errors, and Bandit's security rules (eval/exec, shell injection, SQL built from strings, unsafe "
                "pickle or YAML, disabled TLS checks, hard-coded passwords, weak hashes). It reads the code without "
                "running it and reports exact rule, file and line. Works on pasted code or a public GitHub "
                "repository."),
            tool_version="1.0.0",
            input_types={
                "code": "str - Python code to check (optional if repo is given).",
                "repo": "str - A public GitHub repository as owner/name or URL (optional).",
                "paths": "str - Comma-separated files, folders or globs in the repository to check (optional; "
                         "default: all Python files).",
                "focus": "str - 'default' (bugs and security), 'bugs', 'security', 'style' or 'all' (optional).",
            },
            output_type=("dict - {'summary': counts by severity and files checked, 'findings': [{'severity', "
                         "'rule', 'message', 'path', 'line', 'source', 'url'}] most severe first, 'rules': "
                         "count per rule}."),
            demo_commands=[
                {"command": 'execution = tool.execute(code="def f(items=[]):\\n    return eval(items)")',
                 "description": "Check a snippet for bugs and security problems."},
                {"command": 'execution = tool.execute(repo="psf/requests", paths="src", focus="security")',
                 "description": "Security scan of a repository's source folder."},
            ],
            user_metadata={
                "limitations": [
                    "Python only (.py and .pyi files).",
                    "Static analysis: it finds patterns, not every bug, and some findings need judgment "
                    "(for example eval on trusted input).",
                    f"Repositories: at most {MAX_FILES} Python files.",
                ],
                "best_practices": [
                    "Use focus='security' for a security review and 'bugs' for correctness.",
                    "Read the reported lines before acting: the tool gives the rule and its documentation link.",
                ],
            },
            model_string=model_string,
        )

    @classmethod
    def check_available(cls) -> Tuple[bool, str]:
        if ruff_binary() or download_allowed():
            return True, ""  # downloaded on first use where the host dropped the binary
        return False, "Ruff is not installed on the server (pip install ruff)."

    def execute(self, code: str = "", repo: str = "", paths: str = "", focus: str = "default") -> Dict[str, Any]:
        rules = FOCUS.get((focus or "default").strip().lower())
        if rules is None:
            return {"error": f"Unknown focus '{focus}'. Use one of: {', '.join(FOCUS)}."}
        if not (code or "").strip() and not (repo or "").strip():
            return {"error": "Give Python code in 'code' or a repository in 'repo'."}
        deadline = time.monotonic() + max(8.0, min(time_left(60.0) - 2.0, 60.0))
        remaining = lambda: deadline - time.monotonic()  # noqa: E731
        sources: Dict[str, str] = {}
        result: Dict[str, Any] = {}
        notes: List[str] = []
        snapshot = None
        if (code or "").strip():
            sources["snippet.py"] = code
        if (repo or "").strip():
            target = parse_repo(repo)
            if not target:
                return {"error": f"'{repo}' is not a GitHub repository. Use owner/name or a github.com URL."}
            try:
                github = GitHubClient(time_left=remaining)
                meta = github.repo(*target)
                snapshot = SNAPSHOTS.get(github, *meta["full_name"].split("/", 1), meta.get("default_branch") or "HEAD")
            except GitHubError as exc:
                return {"error": str(exc)}
            candidates = sorted(f.path for f in snapshot.text_files()
                                if f.path.endswith((".py", ".pyi")) and not GENERATED_RE.search(f.path))
            if paths:
                chosen: List[str] = []
                for pattern in (p.strip() for p in paths.split(",") if p.strip()):
                    chosen += [p for p in list_matching(candidates, pattern) if p not in chosen]
                candidates = chosen
            total = 0
            for path in candidates:
                text = snapshot.read(path) or ""
                if len(sources) >= MAX_FILES or total + len(text) > MAX_BYTES:
                    notes.append(f"Only the first {len(sources)} Python files were checked.")
                    break
                sources[path] = text
                total += len(text)
            result.update({"repository": snapshot.full_name, "commit": snapshot.commit})
            if snapshot.truncated:
                notes.append(f"The repository download was partial: {snapshot.reason}.")
            if not any(p != "snippet.py" for p in sources):
                return {**result, "error": "No Python files to check" + (f" match '{paths}'." if paths else ".")}
        with tempfile.TemporaryDirectory(prefix="tooler_ruff_") as root:
            for path, text in sources.items():
                full = os.path.normpath(os.path.join(root, path))
                if not full.startswith(root + os.sep):
                    continue  # a path that would leave the folder
                os.makedirs(os.path.dirname(full), exist_ok=True)
                with open(full, "w", encoding="utf-8") as handle:
                    handle.write(text)
            try:
                raw, version = run_ruff(root, rules, remaining() - 2)
            except subprocess.TimeoutExpired:
                return {**result, "error": "Ruff did not finish in time; check fewer paths."}
            except (RuntimeError, ValueError, OSError) as exc:
                return {**result, "error": str(exc)}
        findings = []
        for item in raw:
            path = os.path.relpath(item.get("filename", ""), root) if os.path.isabs(item.get("filename", "")) \
                else item.get("filename", "")
            path = path.replace(os.sep, "/")
            path = path[2:] if path.startswith("./") else path
            line = int((item.get("location") or {}).get("row") or 0)
            source_lines = (sources.get(path) or "").splitlines()
            source = source_lines[line - 1].strip()[:200] if 0 < line <= len(source_lines) else ""
            rule = item.get("code") or "E999"
            if rule in ("invalid-syntax", "E999"):
                rule = "syntax-error"
            entry = {"severity": severity(rule), "rule": rule, "message": item.get("message", ""), "path": path,
                     "line": line, "source": source}
            if snapshot is not None and path != "snippet.py":
                entry["url"] = snapshot.blob_url(path, line)
            if item.get("url"):
                entry["rule_docs"] = item["url"]
            findings.append(entry)
        findings.sort(key=lambda f: (RANK[f["severity"]], f["rule"], f["path"], f["line"]))
        per_rule: Counter = Counter(f["rule"] for f in findings)
        shown, used = [], Counter()
        for finding in findings:
            if len(shown) >= MAX_SHOWN:
                break
            if used[finding["rule"]] >= MAX_PER_RULE:
                continue
            used[finding["rule"]] += 1
            shown.append(finding)
        if len(shown) < len(findings):
            notes.append(f"{len(findings) - len(shown)} more findings are not listed (see 'rules' for counts).")
        severities = Counter(f["severity"] for f in findings)
        result.update({
            "summary": {"files_checked": len(sources), "findings": len(findings),
                        "by_severity": {k: severities.get(k, 0) for k in ("high", "medium", "low", "style")},
                        "focus": (focus or "default").lower(), "analyzer": version or "ruff"},
            "findings": shown,
            "rules": dict(per_rule.most_common(30)),
        })
        if notes:
            result["notes"] = notes
        return result


__all__ = ["Static_Analysis_Tool", "ruff_binary", "severity"]
