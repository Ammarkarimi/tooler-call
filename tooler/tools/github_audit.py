"""Repository audit for GitHub_Tool: automated checks, known vulnerabilities, and the review prompt.

The checks read a :class:`~tooler.tools.github_api.Snapshot` (every file at one
commit) and the repository's metadata. They look for:

* leaked secrets (API keys, tokens, private keys, committed ``.env`` files);
* risky GitHub Actions workflows (untrusted input in ``run:`` scripts,
  ``pull_request_target`` with a checkout of the pull request, unpinned
  third-party actions, broad token permissions);
* Dockerfile problems (root user, unpinned base images, ``curl | sh``);
* dangerous code patterns in Python, JavaScript/TypeScript, PHP, Go, Java,
  Ruby, C/C++ and shell (SQL built from strings, ``eval``, shell commands,
  unsafe deserialization, disabled TLS checks, XSS sinks, ...);
* known vulnerabilities in pinned dependencies, from the free OSV.dev
  database (PyPI, npm, Go, crates.io, RubyGems, Packagist lockfiles);
* project hygiene (README, license, tests, CI, lockfiles, committed build
  output, large files, maintenance).

Pattern checks can be wrong. Findings marked ``needs_review`` are shown to the
LLM reviewer with the surrounding code, and it drops the false alarms.
"""

from __future__ import annotations

import json
import os
import re
import time
from collections import Counter, defaultdict
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from typing import Any, Callable, Dict, Iterable, List, Optional, Tuple

import requests

from .github_api import USER_AGENT, VENDORED_RE, Snapshot

SEVERITIES = ("critical", "high", "medium", "low", "info")
RANK = {name: index for index, name in enumerate(SEVERITIES)}
OSV_BATCH = "https://api.osv.dev/v1/querybatch"
OSV_VULN = "https://api.osv.dev/v1/vulns/"


@dataclass
class Finding:
    severity: str
    category: str          # secret | ci | docker | code | dependency | hygiene | maintenance
    title: str
    path: str = ""
    line: int = 0
    detail: str = ""
    evidence: str = ""
    needs_review: bool = False
    source: str = "check"  # check | osv | review

    def location(self) -> str:
        return f"{self.path}:{self.line}" if self.path and self.line else self.path

    def as_dict(self) -> Dict[str, Any]:
        data = {k: v for k, v in asdict(self).items() if v not in ("", 0, False, None)}
        data["severity"] = self.severity
        return data


def sort_findings(findings: Iterable[Finding]) -> List[Finding]:
    return sorted(findings, key=lambda f: (RANK.get(f.severity, 9), f.category, f.path, f.line))


# --------------------------------------------------------------------------- #
# File classification
# --------------------------------------------------------------------------- #
TEST_RE = re.compile(r"(^|/)(tests?|__tests__|spec|specs|testing|test_?data|fixtures?|e2e|__mocks__)/|"
                     r"(^|/)test_[^/]+$|_test\.[a-z]+$|\.(test|spec)\.[a-z]+$|(^|/)conftest\.py$|Test\.java$|"
                     r"_spec\.rb$")
DOCS_RE = re.compile(r"(^|/)(docs?|examples?|samples?|demos?|benchmarks?)/|\.(md|rst|txt|adoc)$", re.I)
GENERATED_RE = re.compile(r"\.min\.(js|css)$|(^|/)(dist|build|out|target|coverage|\.next|\.nuxt)/|"
                          r"\.(map|lock)$|-lock\.json$|\.pb\.go$|_pb2\.py$|\.snap$", re.I)
LANGUAGES = {
    "py": "python", "pyw": "python",
    "js": "js", "jsx": "js", "mjs": "js", "cjs": "js", "ts": "js", "tsx": "js", "vue": "js", "svelte": "js",
    "php": "php", "go": "go", "java": "java", "kt": "java", "scala": "java", "rb": "ruby", "erb": "ruby",
    "c": "c", "h": "c", "cc": "c", "cpp": "c", "cxx": "c", "hpp": "c",
    "sh": "shell", "bash": "shell", "zsh": "shell",
    "cs": "csharp", "rs": "rust", "swift": "swift", "dart": "dart",
}
SOURCE_EXTS = set(LANGUAGES)


def language(path: str) -> Optional[str]:
    return LANGUAGES.get(path.rsplit(".", 1)[-1].lower()) if "." in os.path.basename(path) else None


def is_test(path: str) -> bool:
    return bool(TEST_RE.search(path))


def is_scannable_source(path: str, text: str) -> bool:
    if VENDORED_RE.search(path) or GENERATED_RE.search(path):
        return False
    lines = text.count("\n") + 1
    return len(text) / lines < 300  # minified or data blobs


def mask(secret: str) -> str:
    secret = secret.strip()
    return secret[:4] + "…" + secret[-2:] if len(secret) >= 12 else "…"


def snippet(line: str, limit: int = 160) -> str:
    line = line.strip()
    return line if len(line) <= limit else line[:limit] + "…"


# --------------------------------------------------------------------------- #
# Secrets
# --------------------------------------------------------------------------- #
SECRET_RULES: List[Tuple[str, str, re.Pattern]] = [(name, severity, re.compile(pattern)) for name, severity, pattern in [
    ("GitHub token", "critical", r"\b(?:gh[pousr]_[A-Za-z0-9]{36,255}|github_pat_[A-Za-z0-9_]{50,255})\b"),
    ("OpenAI API key", "critical", r"\bsk-(?:proj-|svcacct-|admin-)?[A-Za-z0-9_-]{20,}T3BlbkFJ[A-Za-z0-9_-]{20,}|"
                                   r"\bsk-(?:proj|svcacct|admin)-[A-Za-z0-9_-]{40,}"),
    ("Anthropic API key", "critical", r"\bsk-ant-[a-z]{2,6}\d{0,3}-[A-Za-z0-9_-]{60,}"),
    ("AWS access key ID", "high", r"\b(?:AKIA|ASIA)[0-9A-Z]{16}\b"),
    ("Google API key", "high", r"\bAIza[0-9A-Za-z_-]{35}\b"),
    ("Stripe live key", "critical", r"\b(?:sk|rk)_live_[0-9a-zA-Z]{20,}\b"),
    ("Slack token", "high", r"\bxox[abposr]-[0-9A-Za-z-]{10,}\b"),
    ("Slack webhook URL", "high", r"https://hooks\.slack\.com/services/T[0-9A-Z]+/B[0-9A-Z]+/[0-9A-Za-z]+"),
    ("Discord webhook URL", "medium", r"https://(?:ptb\.|canary\.)?discord(?:app)?\.com/api/webhooks/\d+/[\w-]{20,}"),
    ("npm token", "high", r"\bnpm_[A-Za-z0-9]{36}\b"),
    ("PyPI token", "critical", r"\bpypi-AgEIcHlwaS5vcmc[A-Za-z0-9_-]{50,}"),
    ("Hugging Face token", "high", r"\bhf_[A-Za-z0-9]{34,}\b"),
    ("SendGrid API key", "high", r"\bSG\.[A-Za-z0-9_-]{22}\.[A-Za-z0-9_-]{43}\b"),
    ("Telegram bot token", "medium", r"\b\d{8,10}:AA[A-Za-z0-9_-]{33}\b"),
    ("Private key", "critical", r"-----BEGIN (?:RSA |EC |DSA |OPENSSH |PGP |ENCRYPTED )?PRIVATE KEY(?: BLOCK)?-----"),
    ("Database URL with a password", "high",
     r"\b(?:postgres(?:ql)?|mysql|mariadb|mongodb(?:\+srv)?|redis|amqps?)://[^\s:/@'\"`]+:([^\s@/'\"`]{3,})@"
     r"([^\s/:'\"`]+)"),
]]
GENERIC_SECRET = re.compile(r"(?i)\b(password|passwd|pwd|secret|api[_-]?key|access[_-]?token|auth[_-]?token|"
                            r"client[_-]?secret|secret[_-]?key|private[_-]?key)\b[\"']?\s*[:=]\s*[\"']([^\"'\s]{8,})[\"']")
PLACEHOLDER = re.compile(r"(?i)example|sample|dummy|placeholder|changeme|change[_-]?me|your|xxx|\*\*\*|<|>|\$\{|\{\{|"
                         r"%\(|%s|fake|redacted|replace|todo|none|null|undefined|test|password|secret|env|getenv|"
                         r"process\.|\.\.\.|^[a-z_]+$|^[A-Z_]+$|1234|abcd|^(.)\1+$")
LOCAL_HOSTS = re.compile(r"^(localhost|127\.0\.0\.1|0\.0\.0\.0|db|database|postgres|mysql|redis|mongo|mongodb|"
                         r"host|hostname|\$\{?\w+\}?)$", re.I)
ENV_FILE = re.compile(r"(^|/)\.env(\.[\w.-]+)?$")
ENV_TEMPLATE = re.compile(r"(?i)\.(example|sample|template|dist|defaults?|tpl|test|ci)$")
KEY_FILES = re.compile(r"(^|/)(id_(rsa|dsa|ecdsa|ed25519)|[^/]*\.(p12|pfx|jks|keystore|ppk))$|(^|/)\.git-credentials$|"
                       r"(^|/)\.htpasswd$", re.I)


ANY_SECRET = re.compile("|".join(f"(?:{pattern.pattern})" for _, _, pattern in SECRET_RULES))
SECRET_HINT = re.compile(r"(?i)password|passwd|pwd|secret|api[_-]?key|token|private[_-]?key")


def check_secrets(snapshot: Snapshot, findings: List[Finding], time_left: Callable[[], float] = lambda: 1e9,
                  stats: Optional[Dict[str, Any]] = None) -> None:
    for count, entry in enumerate(list(snapshot.files.values())):
        if count % 100 == 0 and time_left() < 20:
            if stats is not None:
                stats["secrets_scan_stopped"] = True
            return
        path = entry.path
        if ENV_FILE.search(path) and not ENV_TEMPLATE.search(path):
            values = [line for line in (entry.text or "").splitlines()
                      if re.match(r"\s*[A-Za-z_][A-Za-z0-9_]*\s*=\s*\S", line) and not line.strip().startswith("#")]
            if values and is_test(path):
                findings.append(Finding("low", "secret", "Environment file in the tests", path,
                                        detail=f"{len(values)} variable(s) are set in a .env file under the tests. It is "
                                               "most likely test data; check that it holds no real credentials.",
                                        needs_review=True))
            elif entry.text is None or values:
                findings.append(Finding("high", "secret", "Environment file committed", path,
                                        detail=f"{len(values)} variable(s) are set in a committed .env file. Such files "
                                               "usually hold real credentials: remove it, add it to .gitignore, and "
                                               "rotate any real secrets it contained (they stay in the git history).",
                                        needs_review=True))
        elif KEY_FILES.search(path) and not path.endswith(".pub"):
            findings.append(Finding("high", "secret", "Private key or credential file committed", path,
                                    detail="Key stores and credential files must not be in the repository; revoke the "
                                           "key and remove it from the history."))
        if entry.text is None or GENERATED_RE.search(path) or VENDORED_RE.search(path):
            continue
        if path.lower().endswith(".json") and '"private_key"' in entry.text and '"client_email"' in entry.text:
            findings.append(Finding("critical", "secret", "Google service-account key committed", path,
                                    detail="This JSON key gives access to a Google Cloud account. Revoke it now."))
            continue
        if not ANY_SECRET.search(entry.text) and not SECRET_HINT.search(entry.text):
            continue
        lines = entry.text.splitlines()
        hits = 0
        for number, line in enumerate(lines, 1):
            if len(line) > 4000 or hits >= 5:
                continue
            if not ANY_SECRET.search(line) and not SECRET_HINT.search(line):
                continue
            for name, severity, pattern in SECRET_RULES:
                match = pattern.search(line)
                if not match:
                    continue
                if name == "Database URL with a password" and (PLACEHOLDER.search(match.group(1))
                                                                or LOCAL_HOSTS.match(match.group(2))):
                    continue
                secret = match.group(0)
                if name != "Private key" and PLACEHOLDER.search(secret[4:]) and len(set(secret)) < 8:
                    continue
                hits += 1
                evidence = line.strip()[:200].replace(secret, mask(secret))
                if is_test(path) or DOCS_RE.search(path):
                    findings.append(Finding("low", "secret", f"{name} in test or example files", path, number,
                                            detail="It sits in test or example files, so it is most likely a fixture "
                                                   "made for them rather than a live credential. Check that nothing "
                                                   "real uses it.", evidence=evidence, needs_review=True))
                else:
                    findings.append(Finding(severity, "secret", f"{name} in the code", path, number,
                                            detail="Anyone who can read the repository can use it. Revoke or rotate "
                                                   "it: deleting the line is not enough, it stays in the git history.",
                                            evidence=evidence))
                break
            else:
                generic = GENERIC_SECRET.search(line)
                if generic and not PLACEHOLDER.search(generic.group(2)) and not is_test(path) \
                        and not DOCS_RE.search(path) and len(set(generic.group(2))) >= 6:
                    hits += 1
                    value = generic.group(2)
                    findings.append(Finding("medium", "secret", f"Possible hard-coded {generic.group(1).lower()}",
                                            path, number,
                                            detail="A credential-like value is written in the code. If it is real, move "
                                                   "it to an environment variable or secret store and rotate it.",
                                            evidence=snippet(line.replace(value, mask(value))), needs_review=True))


# --------------------------------------------------------------------------- #
# GitHub Actions
# --------------------------------------------------------------------------- #
UNTRUSTED_EXPR = re.compile(
    r"\$\{\{\s*(github\.event\.(issue\.(title|body)|pull_request\.(title|body|head\.ref|head\.label)|"
    r"comment\.body|review\.body|review_comment\.body|discussion\.(title|body)|pages\.[^}]*page_name|"
    r"commits\.[^}]*\.(message|author\.(email|name))|head_commit\.(message|author\.(email|name))|"
    r"workflow_run\.(head_branch|display_title|head_commit\.message))|github\.head_ref)\b")
PR_HEAD_CHECKOUT = re.compile(r"ref:\s*\$\{\{\s*(github\.event\.pull_request\.head\.(sha|ref)|github\.head_ref|"
                              r"github\.event\.workflow_run\.head_(sha|branch))|refs/pull/")
USES = re.compile(r"^\s*(?:-\s*)?uses:\s*['\"]?([^@\s'\"]+)@([^\s#'\"]+)")
PIPE_TO_SHELL = re.compile(r"\b(curl|wget)\b[^|\n]*\|\s*(sudo\s+)?(ba|z|da)?sh\b")


def _script_lines(lines: List[str]) -> Iterable[Tuple[int, str]]:
    """Lines that belong to ``run:`` or ``script:`` values (the shell / JavaScript an Action executes)."""
    block_indent: Optional[int] = None
    for number, line in enumerate(lines, 1):
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        indent = len(line) - len(line.lstrip())
        if block_indent is not None and indent <= block_indent:
            block_indent = None
        key = re.match(r"^(\s*(?:-\s+)?)(run|script)\s*:", line)
        if key:
            block_indent = len(key.group(1))
            yield number, line
        elif block_indent is not None:
            yield number, line


def check_workflows(snapshot: Snapshot, private: bool, findings: List[Finding]) -> None:
    no_permissions: List[str] = []
    for entry in snapshot.files.values():
        path = entry.path
        if not re.match(r"\.github/workflows/[^/]+\.ya?ml$", path) or entry.text is None:
            continue
        text, lines = entry.text, entry.text.splitlines()
        target = re.search(r"\bpull_request_target\b", text)
        workflow_run = re.search(r"\bworkflow_run\b", text)
        checkout_head = next((n for n, l in enumerate(lines, 1) if PR_HEAD_CHECKOUT.search(l)), 0)
        if (target or workflow_run) and checkout_head:
            findings.append(Finding(
                "critical", "ci", "Workflow runs pull-request code with repository secrets", path, checkout_head,
                detail=f"It is triggered by {'pull_request_target' if target else 'workflow_run'} (which has write "
                       "access and secrets) and checks out the pull request's code. Anyone who opens a pull request "
                       "can run code with those privileges ('pwn request'). Use the pull_request trigger, or never "
                       "build or run the checked-out code in this job.",
                evidence=snippet(lines[checkout_head - 1])))
        elif target:
            line = next(n for n, l in enumerate(lines, 1) if "pull_request_target" in l)
            findings.append(Finding("medium", "ci", "pull_request_target trigger", path, line,
                                    detail="This trigger runs with write permissions and secrets on pull requests from "
                                           "forks. It is safe only if the job never uses code or text from the pull "
                                           "request.", needs_review=True))
        for number, line in _script_lines(lines):
            match = UNTRUSTED_EXPR.search(line)
            if match:
                findings.append(Finding(
                    "high", "ci", "Script injection in a workflow", path, number,
                    detail=f"`{match.group(0)}}}}}` is text anyone can choose (an issue title, a branch name, a commit "
                           "message), and it is pasted into a script before it runs, so it can execute commands with "
                           "the workflow's token and secrets. Pass it through an environment variable instead: "
                           "env: TITLE: ${{ ... }} and use \"$TITLE\" in the script.",
                    evidence=snippet(line)))
            if PIPE_TO_SHELL.search(line):
                findings.append(Finding("low", "ci", "Workflow pipes a downloaded script into a shell", path, number,
                                        detail="If that URL or its host is compromised, the job runs whatever it "
                                               "serves. Pin a checksum or a release artifact.", evidence=snippet(line)))
            if re.search(r"\becho\b.*\$\{\{\s*secrets\.", line):
                findings.append(Finding("medium", "ci", "Secret printed in a workflow", path, number,
                                        detail="Log masking can be bypassed (for example by transforming the value); "
                                               "do not print secrets.", evidence=snippet(line)))
        if re.search(r"^\s*permissions:\s*write-all\b", text, re.M):
            findings.append(Finding("medium", "ci", "Workflow token has write access to everything", path,
                                    detail="permissions: write-all gives every step full write access. Grant only "
                                           "what the job needs (for example contents: read)."))
        elif not re.search(r"^\s*permissions\s*:", text, re.M):
            no_permissions.append(path)
        if re.search(r"ACTIONS_ALLOW_UNSECURE_COMMANDS\s*:\s*['\"]?true", text, re.I):
            findings.append(Finding("high", "ci", "Insecure workflow commands enabled", path,
                                    detail="ACTIONS_ALLOW_UNSECURE_COMMANDS lets log output set environment variables "
                                           "and paths, a known injection vector."))
        if not private and re.search(r"runs-on:\s*\[?[^\n]*self-hosted", text) and re.search(r"\bpull_request\b", text):
            findings.append(Finding("medium", "ci", "Self-hosted runner used for pull requests in a public repository",
                                    path, detail="Forked pull requests can run code on your own machine. Use "
                                                 "GitHub-hosted runners for untrusted code."))
        floating, tagged = [], []
        for line in lines:
            match = USES.match(line)
            if not match or match.group(1).startswith(("./", "docker://")):
                continue
            action, ref = match.group(1), match.group(2)
            if re.fullmatch(r"[0-9a-f]{40}", ref) or action.split("/")[0] in ("actions", "github"):
                continue
            (floating if ref in ("main", "master", "dev", "develop", "latest", "HEAD") else tagged).append(
                f"{action}@{ref}")
        if floating:
            findings.append(Finding("medium", "ci", "Third-party actions pinned to a branch", path,
                                    detail="These run whatever their authors push next: " + ", ".join(sorted(set(floating)))
                                           + ". Pin each to a full commit SHA."))
        if tagged:
            findings.append(Finding("low", "ci", "Third-party actions not pinned to a commit", path,
                                    detail="Tags can be moved to malicious code (as in the tj-actions incident): "
                                           + ", ".join(sorted(set(tagged))[:8]) + ". Pin to full commit SHAs."))
    if no_permissions:
        findings.append(Finding("low", "ci", "Workflows without a permissions block", no_permissions[0],
                                detail="The GITHUB_TOKEN then gets the repository's default permissions, often read "
                                       "and write. Add permissions: contents: read (and more only where needed) to: "
                                       + ", ".join(no_permissions[:8])))


# --------------------------------------------------------------------------- #
# Dockerfiles
# --------------------------------------------------------------------------- #
def check_dockerfiles(snapshot: Snapshot, findings: List[Finding]) -> None:
    for entry in snapshot.text_files():
        name = os.path.basename(entry.path)
        if not (name.startswith("Dockerfile") or name.endswith((".dockerfile", ".Dockerfile"))) or VENDORED_RE.search(entry.path):
            continue
        lines = entry.text.splitlines()
        has_user = False
        last_base = ""
        for number, raw in enumerate(lines, 1):
            line = raw.strip()
            upper = line.upper()
            if upper.startswith("FROM "):
                parts = [p for p in line.split()[1:] if not p.startswith("--")]
                image = parts[0] if parts else ""
                last_base = image
                if image and image.lower() != "scratch" and "$" not in image and "@sha256:" not in image:
                    tag = image.rsplit("/", 1)[-1]
                    if ":" not in tag or tag.endswith(":latest"):
                        findings.append(Finding("low", "docker", "Base image not pinned to a version", entry.path,
                                                number, detail="Builds change silently when the image's latest "
                                                               "version changes. Pin a version tag or digest.",
                                                evidence=snippet(raw)))
            elif upper.startswith("USER "):
                has_user = line.split()[1:2] not in (["root"], ["0"])
            elif upper.startswith("ADD ") and re.search(r"\bhttps?://", line):
                findings.append(Finding("low", "docker", "ADD downloads a remote file", entry.path, number,
                                        detail="Use curl with a checksum check (or COPY) so the download is verified.",
                                        evidence=snippet(raw)))
            if PIPE_TO_SHELL.search(line):
                findings.append(Finding("medium", "docker", "Dockerfile pipes a downloaded script into a shell",
                                        entry.path, number, detail="The build runs whatever that URL serves.",
                                        evidence=snippet(raw)))
            if re.match(r"(?i)(ENV|ARG)\s+\w*(PASSWORD|SECRET|TOKEN|API_KEY|PRIVATE_KEY)\w*[= ]\s*\S", line) \
                    and not re.search(r"[=\s]\$", line):
                findings.append(Finding("medium", "docker", "Secret baked into the image", entry.path, number,
                                        detail="ENV and ARG values are stored in the image layers and history. Pass "
                                               "secrets at run time or with BuildKit secrets.", needs_review=True))
        if lines and not has_user and not re.search(r"distroless|nonroot|scratch", last_base, re.I):
            findings.append(Finding("medium", "docker", "Container runs as root", entry.path,
                                    detail="There is no USER instruction, so the app runs as root inside the "
                                           "container; a bug in it gets root privileges there. Add a non-root user."))


# --------------------------------------------------------------------------- #
# Risky code patterns
# --------------------------------------------------------------------------- #
@dataclass
class CodeRule:
    languages: Tuple[str, ...]
    pattern: re.Pattern
    severity: str
    title: str
    detail: str
    path_filter: Optional[re.Pattern] = None


def _rule(languages: str, pattern: str, severity: str, title: str, detail: str, path_filter: str = "",
          flags: int = 0) -> CodeRule:
    return CodeRule(tuple(languages.split()), re.compile(pattern, flags), severity, title, detail,
                    re.compile(path_filter, re.I) if path_filter else None)


SQL = r"\b(SELECT|INSERT\s+INTO|UPDATE|DELETE\s+FROM)\b"
CODE_RULES: List[CodeRule] = [
    # Python
    _rule("python", r"\.execute(many)?\s*\(\s*f[\"']", "high", "SQL query built with an f-string",
          "Values pasted into SQL text allow SQL injection. Use parameters: execute(\"... WHERE id = %s\", (id,))."),
    _rule("python", r"\.execute(many)?\s*\(\s*[\"'][^\"']*" + SQL + r"[^\"']*[\"']\s*(%|\.format\(|\+)", "high",
          "SQL query built with string formatting",
          "Values pasted into SQL text allow SQL injection. Use query parameters.", flags=re.I),
    _rule("python", r"(?<![\w.])(eval|exec)\s*\(", "medium", "eval/exec of dynamic code",
          "If any part of the string can come from a user or a file, this runs arbitrary code."),
    _rule("python", r"subprocess\.\w+\([^)]*shell\s*=\s*True", "medium", "Shell command with shell=True",
          "If the command includes outside input, it allows command injection. Pass a list of arguments."),
    _rule("python", r"\bos\.(system|popen)\s*\(", "medium", "os.system/os.popen runs a shell command",
          "Use subprocess with a list of arguments so input cannot inject commands."),
    _rule("python", r"\b(pickle|cPickle|dill|marshal|shelve)\.(loads?|open)\s*\(|\btorch\.load\s*\((?![^)]*weights_only\s*=\s*True)",
          "medium", "Unsafe deserialization",
          "Loading pickle-based data runs code embedded in it. Never load such files from untrusted sources."),
    _rule("python", r"\byaml\.load\s*\((?![^)]*Loader\s*=\s*(yaml\.)?C?SafeLoader)(?![^)]*SafeLoader)", "medium",
          "yaml.load without SafeLoader", "yaml.load can build arbitrary Python objects. Use yaml.safe_load."),
    _rule("python", r"\bverify\s*=\s*False\b", "medium", "TLS certificate check turned off",
          "Connections can then be intercepted (man in the middle). Keep verification on."),
    _rule("python", r"\.run\([^)]*debug\s*=\s*True", "medium", "Debug server enabled",
          "The Werkzeug/Flask debugger allows running code from the browser. Never enable it where others can "
          "reach the app."),
    _rule("python", r"^\s*DEBUG\s*=\s*True\b", "medium", "DEBUG = True in settings",
          "Debug mode leaks stack traces, settings and SQL to visitors. Read it from the environment.",
          path_filter=r"settings|config"),
    _rule("python", r"jwt\.decode\([^)]*(verify\s*=\s*False|[\"']verify_signature[\"']\s*:\s*False)", "high",
          "JWT signature not verified", "Anyone can forge tokens that this code accepts."),
    _rule("python", r"(?i)(?:random\.(?:random|randint|choice|choices|randrange)\(.*(?:token|secret|password|otp|"
          r"nonce|salt)|(?:token|secret|password|otp|nonce|salt)\w*\s*=.*random\.(?:random|randint|choice|choices|"
          r"randrange)\()", "medium", "Predictable random numbers used for a secret",
          "The random module is predictable. Use the secrets module for tokens and passwords."),
    _rule("python", r"(?i)\b(md5|sha1)\s*\(.*pass", "medium", "Password hashed with MD5/SHA-1",
          "These hashes are fast to crack. Use bcrypt, scrypt or argon2."),
    _rule("python", r"allow_origins\s*=\s*\[\s*[\"']\*[\"']\s*\][^)]*allow_credentials\s*=\s*True", "medium",
          "CORS allows any site with credentials", "Any website can make authenticated requests as your users."),
    # JavaScript / TypeScript
    _rule("js", r"\b(query|execute|raw|run|all|get)\s*\(\s*`[^`]*" + SQL + r"[^`]*\$\{", "high",
          "SQL query built from a template string", "Interpolated values allow SQL injection. Use placeholders.",
          flags=re.I),
    _rule("js", r"(?<![\w.$])eval\s*\(|\bnew\s+Function\s*\(", "medium", "eval/new Function of dynamic code",
          "If the string can contain outside input, this runs arbitrary code."),
    _rule("js", r"\b(exec|execSync)\s*\(\s*(`[^`]*\$\{|[^)]*\+\s*\w)", "high", "Shell command built from variables",
          "child_process.exec runs a shell; input in the command allows command injection. Use execFile/spawn "
          "with an argument array."),
    _rule("js", r"\.(innerHTML|outerHTML)\s*\+?=(?!=)|\bdocument\.write\s*\(|\binsertAdjacentHTML\s*\(", "medium",
          "HTML inserted without escaping", "If the value contains user input, this is cross-site scripting (XSS). "
          "Use textContent or sanitize the HTML."),
    _rule("js", r"dangerouslySetInnerHTML", "medium", "dangerouslySetInnerHTML",
          "Cross-site scripting if the HTML is not sanitized (for example with DOMPurify)."),
    _rule("js", r"rejectUnauthorized\s*:\s*false|NODE_TLS_REJECT_UNAUTHORIZED\s*=\s*['\"]?0", "medium",
          "TLS certificate check turned off", "Connections can then be intercepted. Keep verification on."),
    _rule("js", r"(?i)Math\.random\(\).*(token|secret|password|otp|nonce|salt)|(token|secret|password|otp|nonce|salt)"
          r"\w*\s*=.*Math\.random\(\)", "medium", "Predictable random numbers used for a secret",
          "Math.random is predictable. Use crypto.randomUUID or crypto.getRandomValues."),
    _rule("js", r"localStorage\.setItem\(\s*['\"][^'\"]*(token|jwt|auth)", "low", "Auth token kept in localStorage",
          "Any script on the page (for example through XSS) can read it. Prefer httpOnly cookies.", flags=re.I),
    _rule("js", r"\bjwt\.decode\s*\(", "low", "jwt.decode does not verify the signature",
          "Make sure tokens are checked with jwt.verify before they are trusted."),
    # PHP
    _rule("php", r"\b(system|exec|shell_exec|passthru|popen|proc_open)\s*\([^)]*\$_(GET|POST|REQUEST|COOKIE)",
          "critical", "Command injection from request data", "Request data goes straight into a shell command."),
    _rule("php", r"\b(mysql_query|mysqli_query|->query|->exec)\s*\([^)]*\$_(GET|POST|REQUEST|COOKIE)", "critical",
          "SQL injection from request data", "Request data goes straight into SQL. Use prepared statements."),
    _rule("php", r"\b(include|require)(_once)?\s*\(?\s*\$_(GET|POST|REQUEST|COOKIE)", "critical",
          "File inclusion from request data", "Lets attackers load and run other files."),
    _rule("php", r"\becho\b[^;]*\$_(GET|POST|REQUEST|COOKIE)", "high", "Request data echoed without escaping",
          "Cross-site scripting. Escape with htmlspecialchars."),
    _rule("php", r"\bunserialize\s*\(\s*\$_", "high", "unserialize of request data", "Allows object injection."),
    _rule("php", r"\beval\s*\(\s*\$", "high", "eval of a variable", "Runs arbitrary code if the value is influenced "
          "by users."),
    # Go
    _rule("go", r"InsecureSkipVerify\s*:\s*true", "medium", "TLS certificate check turned off",
          "Connections can then be intercepted."),
    _rule("go", r"\.(Query|QueryRow|Exec)(Context)?\([^)]*fmt\.Sprintf\(", "high", "SQL query built with fmt.Sprintf",
          "Use query parameters ($1, ?) instead of formatting values into SQL."),
    _rule("go", r"exec\.Command\(\s*\"(ba)?sh\"\s*,\s*\"-c\"", "medium", "Shell command via sh -c",
          "If the command includes outside input, it allows command injection."),
    # Java / Kotlin
    _rule("java", r"\.(executeQuery|executeUpdate|execute|prepareStatement)\(\s*\"[^\"]*" + SQL + r"[^\"]*\"\s*\+",
          "high", "SQL query built by string concatenation", "Use PreparedStatement parameters.", flags=re.I),
    _rule("java", r"Runtime\.getRuntime\(\)\.exec\(", "medium", "Runtime.exec runs a command",
          "Make sure no outside input reaches the command."),
    _rule("java", r"new\s+ObjectInputStream\(", "medium", "Java deserialization",
          "Deserializing untrusted data can run code. Avoid it or use an allow-list filter."),
    # Ruby
    _rule("ruby", r"\b(find_by_sql|where|order|joins|execute)\(\s*\"[^\"]*#\{", "high",
          "SQL built with string interpolation", "Use placeholders: where(\"name = ?\", name)."),
    _rule("ruby", r"\b(system|exec|spawn)\(\s*\"[^\"]*#\{|`[^`]*#\{", "medium", "Shell command with interpolation",
          "Pass arguments separately so input cannot inject commands."),
    _rule("ruby", r"\bYAML\.load\(|\bMarshal\.load\(", "medium", "Unsafe deserialization",
          "Use YAML.safe_load; never Marshal.load untrusted data."),
    _rule("ruby", r"\.html_safe\b|\braw\(", "low", "Output marked HTML-safe", "Cross-site scripting if it contains "
          "user input."),
    # C / C++
    _rule("c", r"\b(gets|strcpy|strcat|sprintf|vsprintf)\s*\(", "medium", "Unbounded string function",
          "These can overflow the destination buffer. Use bounded versions (fgets, snprintf, strlcpy)."),
    _rule("c", r"\bsystem\s*\(", "medium", "system() runs a shell command", "Make sure no outside input reaches it."),
    # Shell
    _rule("shell", PIPE_TO_SHELL.pattern, "medium", "Pipes a downloaded script into a shell",
          "The script runs whatever that URL serves. Verify a checksum first."),
    _rule("shell", r"chmod\s+(-R\s+)?0?777\b", "low", "World-writable permissions",
          "chmod 777 lets every user modify the files."),
]
MAX_PER_RULE = 6
_PREFILTERS: Dict[str, re.Pattern] = {}


def _prefilter(lang: str) -> Optional[re.Pattern]:
    if lang not in _PREFILTERS:
        # A superset of the language's rules (case-insensitive), to skip files that cannot match.
        patterns = [re.sub(r"^\(\?i\)", "", r.pattern.pattern) for r in CODE_RULES if lang in r.languages]
        _PREFILTERS[lang] = re.compile("|".join(f"(?:{p})" for p in patterns), re.I | re.M) if patterns else None
    return _PREFILTERS[lang]


def check_code(snapshot: Snapshot, findings: List[Finding],
               time_left: Callable[[], float] = lambda: 1e9) -> Dict[str, int]:
    """Pattern rules over source files (tests, docs, vendored and generated files are skipped)."""
    per_rule: Counter = Counter()
    extra: Counter = Counter()
    stats: Counter = Counter()
    for count, entry in enumerate(list(snapshot.text_files())):
        if count % 100 == 0 and time_left() < 20:
            stats["code_scan_stopped"] = 1
            break
        lang = language(entry.path)
        if lang is None:
            continue
        stats["source_files"] += 1
        stats["source_lines"] += entry.text.count("\n") + 1
        if is_test(entry.path) or DOCS_RE.search(entry.path) or not is_scannable_source(entry.path, entry.text):
            continue
        rules = [r for r in CODE_RULES if lang in r.languages and (r.path_filter is None or r.path_filter.search(entry.path))]
        quick = _prefilter(lang)
        if quick is not None and not quick.search(entry.text) and "TODO" not in entry.text \
                and "FIXME" not in entry.text:
            continue
        lines = entry.text.splitlines()
        for number, line in enumerate(lines, 1):
            if len(line) > 1000:
                continue
            if re.search(r"\b(TODO|FIXME|HACK|XXX)\b", line):
                stats["todo"] += 1
            stripped = line.lstrip()
            if stripped.startswith(("#", "//", "*", "/*", "<!--")):
                continue
            for rule in rules:
                if rule.pattern.search(line):
                    if per_rule[rule.title] >= MAX_PER_RULE:
                        extra[rule.title] += 1
                        continue
                    per_rule[rule.title] += 1
                    findings.append(Finding(rule.severity, "code", rule.title, entry.path, number, detail=rule.detail,
                                            evidence=snippet(line), needs_review=True))
    for title, count in extra.items():
        findings.append(Finding("info", "code", f"{title}: {count} more place(s)",
                                detail="Only the first few occurrences are listed."))
    return dict(stats)


# --------------------------------------------------------------------------- #
# Project hygiene and maintenance
# --------------------------------------------------------------------------- #
JUNK = [
    (re.compile(r"(^|/)node_modules/"), "node_modules (installed packages)"),
    (re.compile(r"(^|/)(\.venv|venv|env)/(lib|bin|Scripts|pyvenv\.cfg)"), "a Python virtual environment"),
    (re.compile(r"(^|/)__pycache__/|\.py[co]$"), "Python bytecode (__pycache__, .pyc)"),
    (re.compile(r"(^|/)\.DS_Store$"), ".DS_Store files"),
    (re.compile(r"(^|/)\.idea/|\.iml$|(^|/)\.vscode/(?!(settings|extensions|launch|tasks)\.json$)"), "IDE settings"),
    (re.compile(r"\.class$"), "compiled Java classes"),
    (re.compile(r"(^|/)npm-debug\.log|\.log$"), "log files"),
]
LOCKFILES = {"package.json": ("package-lock.json", "yarn.lock", "pnpm-lock.yaml", "bun.lockb", "bun.lock",
                              "npm-shrinkwrap.json")}


def _root_has(paths: List[str], pattern: str) -> Optional[str]:
    regex = re.compile(pattern, re.I)
    return next((p for p in paths if regex.search(p)), None)


def check_hygiene(snapshot: Snapshot, meta: Optional[Dict[str, Any]], stats: Dict[str, int],
                  findings: List[Finding]) -> None:
    paths = list(snapshot.files)
    if not paths:
        findings.append(Finding("info", "hygiene", "The repository has no files"))
        return
    readme = _root_has(paths, r"^(\.github/|docs/)?readme(\.[a-z]+)?$")
    if not readme:
        findings.append(Finding("medium", "hygiene", "No README",
                                detail="Visitors cannot tell what the project does or how to use it."))
    elif len((snapshot.read(readme) or "").strip()) < 300:
        findings.append(Finding("low", "hygiene", "Very short README", readme,
                                detail="Explain what the project does, how to install and run it, and how to "
                                       "contribute."))
    license_meta = (meta or {}).get("license") or None
    if not _root_has(paths, r"^(licen[cs]e|copying|unlicense)([.-][^/]*)?$") and not license_meta:
        findings.append(Finding("medium", "hygiene", "No license",
                                detail="Without a license, nobody may legally use, change or share the code. Add a "
                                       "LICENSE file (MIT, Apache-2.0, GPL, ...)."))
    has_source = stats.get("source_files", 0) > 0
    tests = [p for p in paths if is_test(p) and language(p)]
    if has_source and not tests:
        findings.append(Finding("medium", "hygiene", "No automated tests found",
                                detail="Changes cannot be checked automatically, so regressions go unnoticed."))
    ci = _root_has(paths, r"^(\.github/workflows/[^/]+\.ya?ml|\.gitlab-ci\.yml|\.circleci/|azure-pipelines\.yml|"
                          r"jenkinsfile|\.travis\.yml|bitbucket-pipelines\.yml|\.drone\.yml)")
    if has_source and not ci:
        findings.append(Finding("low", "hygiene", "No continuous integration",
                                detail="Nothing builds or tests the code on every push. A GitHub Actions workflow "
                                       "that runs the tests is a few lines."))
    if has_source and ".gitignore" not in snapshot.files:
        findings.append(Finding("low", "hygiene", "No .gitignore",
                                detail="Build output, caches and local secrets are easy to commit by mistake."))
    stars = int((meta or {}).get("stargazers_count") or 0)
    if stars >= 100 and not _root_has(paths, r"^(\.github/|docs/)?security(\.md|\.txt)?$"):
        findings.append(Finding("low", "hygiene", "No security policy (SECURITY.md)",
                                detail="People who find a vulnerability do not know how to report it privately."))
    for manifest, locks in LOCKFILES.items():
        for path in paths:
            if os.path.basename(path) != manifest or VENDORED_RE.search(path):
                continue
            folder = os.path.dirname(path)
            text = snapshot.read(path) or ""
            if '"dependencies"' not in text and '"devDependencies"' not in text:
                continue
            if not any(os.path.join(folder, lock) in snapshot.files for lock in locks) \
                    and not any(lock in snapshot.files for lock in locks):
                findings.append(Finding("low", "hygiene", "Dependencies without a lockfile", path,
                                        detail="Each install may get different versions. Commit the lockfile your "
                                               "package manager writes."))
    for pattern, label in JUNK:
        matches = [p for p in paths if pattern.search(p)]
        if len(matches) >= 1:
            findings.append(Finding("low", "hygiene", f"Committed {label}", matches[0],
                                    detail=f"{len(matches)} file(s), e.g. {', '.join(matches[:3])}. Remove them and "
                                           "add the pattern to .gitignore."))
    large = sorted((f for f in snapshot.files.values() if f.size > 10 * 1024 * 1024), key=lambda f: -f.size)
    for entry in large[:5]:
        mb = entry.size / (1024 * 1024)
        findings.append(Finding("medium" if mb > 50 else "low", "hygiene", f"Large file in git ({mb:.0f} MB)",
                                entry.path, detail="Large files make every clone slow and GitHub rejects files over "
                                                   "100 MB. Use Git LFS or a release asset."))
    if stats.get("todo", 0) >= 20:
        findings.append(Finding("info", "code", f"{stats['todo']} TODO/FIXME/HACK markers in the code",
                                detail="Unfinished work worth tracking as issues."))
    if meta:
        if meta.get("archived"):
            findings.append(Finding("info", "maintenance", "The repository is archived (read-only)"))
        pushed = meta.get("pushed_at")
        if pushed and not meta.get("archived"):
            try:
                age = datetime.now(timezone.utc) - datetime.fromisoformat(pushed.replace("Z", "+00:00"))
                if age.days > 365:
                    findings.append(Finding("low", "maintenance", f"No pushes for {age.days // 30} months",
                                            detail="The project may be unmaintained; dependencies and fixes may be "
                                                   "out of date."))
            except ValueError:
                pass
        if not (meta.get("description") or "").strip():
            findings.append(Finding("info", "hygiene", "No repository description",
                                    detail="Add a one-line description and topics so people can find it."))


# --------------------------------------------------------------------------- #
# Dependencies and known vulnerabilities (OSV.dev)
# --------------------------------------------------------------------------- #
@dataclass(frozen=True)
class Dependency:
    ecosystem: str
    name: str
    version: str
    path: str


def _toml_packages(text: str) -> Iterable[Tuple[str, str]]:
    for block in text.split("[[package]]")[1:]:
        name = re.search(r'^name\s*=\s*"([^"]+)"', block, re.M)
        version = re.search(r'^version\s*=\s*"([^"]+)"', block, re.M)
        if name and version:
            yield name.group(1), version.group(1)


def parse_dependencies(snapshot: Snapshot, limit: int = 3000) -> List[Dependency]:
    found: Dict[Tuple[str, str, str], Dependency] = {}

    def add(ecosystem: str, name: str, version: str, path: str) -> None:
        name, version = name.strip(), version.strip().lstrip("=v") if ecosystem != "Go" else version.strip()
        if name and version and re.match(r"^[0-9]", version.lstrip("v")) and len(found) < limit:
            found.setdefault((ecosystem, name.lower(), version), Dependency(ecosystem, name, version, path))

    for entry in snapshot.text_files():
        path, text = entry.path, entry.text
        if VENDORED_RE.search(path):
            continue
        base = os.path.basename(path).lower()
        try:
            if re.fullmatch(r"(.*requirements.*|constraints)\.(txt|in)", base):
                for line in text.splitlines():
                    match = re.match(r"^\s*([A-Za-z0-9][A-Za-z0-9._-]*)(\[[^\]]*\])?\s*==\s*([A-Za-z0-9._+!-]+)", line)
                    if match:
                        add("PyPI", match.group(1), match.group(3), path)
            elif base == "pipfile.lock":
                data = json.loads(text)
                for section in ("default", "develop"):
                    for name, info in (data.get(section) or {}).items():
                        if isinstance(info, dict) and str(info.get("version", "")).startswith("=="):
                            add("PyPI", name, info["version"][2:], path)
            elif base in ("poetry.lock", "uv.lock", "pdm.lock"):
                for name, version in _toml_packages(text):
                    add("PyPI", name, version, path)
            elif base == "cargo.lock":
                for name, version in _toml_packages(text):
                    add("crates.io", name, version, path)
            elif base in ("package-lock.json", "npm-shrinkwrap.json"):
                data = json.loads(text)
                if isinstance(data.get("packages"), dict):
                    for key, info in data["packages"].items():
                        if key and isinstance(info, dict) and info.get("version") and not info.get("link"):
                            add("npm", info.get("name") or key.rsplit("node_modules/", 1)[-1], info["version"], path)
                else:
                    stack = [data.get("dependencies") or {}]
                    while stack:
                        for name, info in stack.pop().items():
                            if isinstance(info, dict):
                                add("npm", name, str(info.get("version", "")), path)
                                stack.append(info.get("dependencies") or {})
            elif base == "yarn.lock":
                name = None
                for line in text.splitlines():
                    if line and not line.startswith((" ", "#")) and line.rstrip().endswith(":"):
                        spec = line.split(",")[0].strip().strip('"').rstrip(":").strip('"')
                        spec = spec.split("@npm:")[0] if "@npm:" in spec else spec
                        name = spec[: spec.rfind("@")] if spec.rfind("@") > 0 else spec
                    else:
                        match = re.match(r'^\s+version:?\s+"?([^"\s]+)"?', line)
                        if match and name:
                            add("npm", name, match.group(1), path)
                            name = None
            elif base == "pnpm-lock.yaml":
                for match in re.finditer(r"^  '?/?((?:@[^/@\s']+/)?[^/@\s'(]+)[@/](\d[^:'\s(]*)", text, re.M):
                    add("npm", match.group(1), match.group(2), path)
            elif base == "go.mod":
                for match in re.finditer(r"^\s*(?:require\s+)?([a-zA-Z0-9.\-_~]+\.[a-zA-Z]{2,}/[^\s]+)\s+(v\d[^\s]*)",
                                         text, re.M):
                    add("Go", match.group(1), match.group(2), path)
            elif base == "gemfile.lock":
                for match in re.finditer(r"^    ([A-Za-z0-9_.-]+) \(([0-9][^)]*)\)$", text, re.M):
                    add("RubyGems", match.group(1), match.group(2).split("-")[0], path)
            elif base == "composer.lock":
                data = json.loads(text)
                for section in ("packages", "packages-dev"):
                    for info in data.get(section) or []:
                        add("Packagist", info.get("name", ""), str(info.get("version", "")), path)
        except (ValueError, AttributeError, TypeError):
            continue
    return list(found.values())


def _osv_severity(vuln: Dict[str, Any]) -> str:
    text = str((vuln.get("database_specific") or {}).get("severity") or "").upper()
    for affected in vuln.get("affected") or []:
        text = text or str((affected.get("ecosystem_specific") or {}).get("severity") or "").upper()
    return {"CRITICAL": "critical", "HIGH": "high", "MODERATE": "medium", "MEDIUM": "medium",
            "LOW": "low"}.get(text, "medium")


def _fixed_versions(vuln: Dict[str, Any], name: str) -> List[str]:
    fixed = []
    for affected in vuln.get("affected") or []:
        if str((affected.get("package") or {}).get("name", "")).lower() != name.lower():
            continue
        for item in affected.get("ranges") or []:
            for event in item.get("events") or []:
                if event.get("fixed"):
                    fixed.append(str(event["fixed"]))
    return list(dict.fromkeys(fixed))[:8]


PRERELEASE = re.compile(r"\d(a|b|rc|alpha|beta|dev|pre|preview)[.\-]?\d*|-(alpha|beta|rc|dev|pre|preview|snapshot)",
                        re.IGNORECASE)


def minimal_fix(fixed: List[str], current: str) -> Optional[str]:
    """The smallest fixed version above ``current`` (stable releases first), e.g. 4.20.0 rather than 5.0.0-beta.3."""
    above = [f for f in fixed if _version_key(f) > _version_key(current)] or list(fixed)
    stable = [f for f in above if not PRERELEASE.search(f)] or above
    return min(stable, key=_version_key) if stable else None


def upgrade_target(fixes_per_vuln: List[List[str]], current: str) -> Optional[str]:
    """The lowest version that fixes every vulnerability that has a fix."""
    picks = [p for p in (minimal_fix(f, current) for f in fixes_per_vuln if f) if p]
    return max(picks, key=_version_key) if picks else None


def check_vulnerabilities(deps: List[Dependency], time_left: Callable[[], float], findings: List[Finding],
                          session: Optional[requests.Session] = None) -> Dict[str, Any]:
    """Look up every pinned dependency in OSV.dev (free, no key) and add one finding per vulnerable package."""
    info: Dict[str, Any] = {"dependencies": len(deps), "vulnerable_packages": 0, "checked": False}
    if not deps or time_left() < 15:
        return info
    session = session or requests.Session()
    headers = {"User-Agent": USER_AGENT}
    hits: Dict[Dependency, List[str]] = {}
    try:
        for start in range(0, len(deps), 1000):
            chunk = deps[start:start + 1000]
            queries = [{"package": {"name": d.name, "ecosystem": d.ecosystem}, "version": d.version} for d in chunk]
            response = session.post(OSV_BATCH, json={"queries": queries}, headers=headers,
                                    timeout=max(3.0, min(20.0, time_left() - 10)))
            response.raise_for_status()
            for dep, result in zip(chunk, response.json().get("results") or []):
                ids = [v["id"] for v in (result or {}).get("vulns") or [] if v.get("id")]
                if ids:
                    hits[dep] = ids
    except (requests.RequestException, ValueError) as exc:
        info["error"] = f"OSV.dev lookup failed: {type(exc).__name__}"
        return info
    info["checked"] = True
    info["vulnerable_packages"] = len(hits)
    wanted = list(dict.fromkeys(i for ids in hits.values() for i in ids))[:60]
    details: Dict[str, Dict[str, Any]] = {}
    if wanted and time_left() > 12:
        def fetch(vuln_id: str) -> Tuple[str, Optional[Dict[str, Any]]]:
            try:
                reply = session.get(OSV_VULN + vuln_id, headers=headers, timeout=max(3.0, min(10.0, time_left() - 8)))
                return vuln_id, reply.json() if reply.status_code == 200 else None
            except (requests.RequestException, ValueError):
                return vuln_id, None

        with ThreadPoolExecutor(max_workers=8) as pool:
            details = {k: v for k, v in pool.map(fetch, wanted) if v}
    for dep, ids in hits.items():
        seen, lines, severities, fixes = set(), [], [], []  # fixes: one list per vulnerability
        for vuln_id in ids:
            vuln = details.get(vuln_id) or {}
            aliases = set(vuln.get("aliases") or [])
            if vuln_id in seen or aliases & seen:
                continue
            seen |= aliases | {vuln_id}
            severity = _osv_severity(vuln) if vuln else "medium"
            severities.append(severity)
            fixed = _fixed_versions(vuln, dep.name) if vuln else []
            fixes.append(fixed)
            fixed = [minimal_fix(fixed, dep.version)] if fixed else []
            cve = next((a for a in sorted(aliases) if a.startswith("CVE-")), "")
            summary = str(vuln.get("summary") or "").strip()
            lines.append(f"{vuln_id}{f' ({cve})' if cve else ''} [{severity}]"
                         f"{': ' + summary[:140] if summary else ''}{f' - fixed in {fixed[0]}' if fixed else ''}")
        worst = min(severities, key=lambda s: RANK[s]) if severities else "medium"
        count = len(lines)
        title = f"{dep.name} {dep.version} has {count} known vulnerabilit{'y' if count == 1 else 'ies'}"
        target = upgrade_target(fixes, dep.version)
        upgrade = f" Upgrade to {target} or later." if target else ""
        findings.append(Finding(worst, "dependency", title, dep.path,
                                detail="; ".join(lines[:5]) + (f"; and {count - 5} more" if count > 5 else "")
                                       + "." + upgrade, source="osv"))
    return info


def _version_key(version: str) -> Tuple:
    return tuple(int(p) if p.isdigit() else 0 for p in re.split(r"[.\-+]", version.lstrip("v"))[:4])


# --------------------------------------------------------------------------- #
# All automated checks
# --------------------------------------------------------------------------- #
def run_checks(snapshot: Snapshot, meta: Optional[Dict[str, Any]], time_left: Callable[[], float],
               osv_session: Optional[requests.Session] = None) -> Tuple[List[Finding], Dict[str, Any]]:
    started = time.monotonic()
    findings: List[Finding] = []
    flags: Dict[str, Any] = {}
    check_secrets(snapshot, findings, time_left, flags)
    check_workflows(snapshot, bool((meta or {}).get("private")), findings)
    check_dockerfiles(snapshot, findings)
    stats: Dict[str, Any] = dict(check_code(snapshot, findings, time_left))
    stats.update(flags)
    check_hygiene(snapshot, meta, stats, findings)
    deps = parse_dependencies(snapshot)
    vulns = check_vulnerabilities(deps, time_left, findings, osv_session)
    stats.update({"files": len(snapshot.files), "dependencies": vulns["dependencies"],
                  "vulnerable_packages": vulns["vulnerable_packages"], "osv_checked": vulns["checked"],
                  "seconds": round(time.monotonic() - started, 1)})
    if vulns.get("error"):
        stats["osv_error"] = vulns["error"]
    return sort_findings(findings), stats


# --------------------------------------------------------------------------- #
# Material for the LLM review
# --------------------------------------------------------------------------- #
CORE_NAME = re.compile(r"(^|/)(main|app|server|index|cli|manage|settings|config|routes?|views?|api|auth\w*|"
                       r"handlers?|controllers?|models?|db|database|security|middleware|login|session|upload\w*|"
                       r"admin|payments?|utils?|core)\.[a-z]+$", re.I)


def numbered(text: str, start: int = 1, end: Optional[int] = None) -> str:
    lines = text.splitlines()
    end = min(len(lines), end or len(lines))
    width = len(str(end))
    return "\n".join(f"{i:>{width}}| {lines[i - 1]}" for i in range(max(1, start), end + 1))


def review_material(snapshot: Snapshot, findings: List[Finding], focus: str = "", budget: int = 60000) -> str:
    """Code the reviewer reads: windows around flagged lines, then the project's central files."""
    parts: List[str] = []
    used = 0
    shown: set = set()

    def add(block: str) -> bool:
        nonlocal used
        if used + len(block) > budget:
            return False
        parts.append(block)
        used += len(block)
        return True

    flagged: Dict[str, List[int]] = defaultdict(list)
    for finding in findings:
        if finding.needs_review and finding.path and finding.line and RANK[finding.severity] <= RANK["medium"]:
            flagged[finding.path].append(finding.line)
    for path, numbers in sorted(flagged.items(), key=lambda kv: -len(kv[1]))[:20]:
        text = snapshot.read(path)
        if not text:
            continue
        shown.add(path)
        windows: List[List[int]] = []
        for n in sorted(set(numbers)):
            if windows and n - 15 <= windows[-1][1]:
                windows[-1][1] = n + 15
            else:
                windows.append([max(1, n - 15), n + 15])
        for start, end in windows[:4]:
            if not add(f"### {path} (lines {start}-{end})\n```\n{numbered(text, start, end)}\n```\n"):
                break
    words = [w for w in re.findall(r"[a-z]{4,}", focus.lower()) if w not in ("repo", "repository", "code", "find",
                                                                              "flaws", "issues", "problems", "github")]

    def score(entry: Any) -> Tuple:
        path = entry.path
        depth = path.count("/")
        focus_hit = sum(w in path.lower() for w in words)
        return (-focus_hit, 0 if CORE_NAME.search(path) else 1, depth > 3, -min(entry.size, 40000))

    candidates = [f for f in snapshot.text_files() if language(f.path) and not is_test(f.path)
                  and not DOCS_RE.search(f.path) and is_scannable_source(f.path, f.text) and f.size > 200]
    for entry in sorted(candidates, key=score)[:25]:
        if entry.path in shown:
            continue
        shown.add(entry.path)
        text = entry.text
        limit = 9000
        body = numbered(text) if len(text) <= limit else numbered(text[:limit]) + "\n... (truncated)"
        if not add(f"### {entry.path}\n```\n{body}\n```\n") and used > budget * 0.8:
            break
    return "\n".join(parts)


def tree_overview(snapshot: Snapshot, limit: int = 120) -> str:
    folders: Counter = Counter()
    for path in snapshot.files:
        if VENDORED_RE.search(path):
            continue
        folders[path.split("/", 1)[0] + ("/" if "/" in path else "")] += 1
    top = ", ".join(f"{name} ({count})" if name.endswith("/") else name
                    for name, count in sorted(folders.items())[:limit])
    return top


def format_findings_for_review(findings: List[Finding], limit: int = 60) -> str:
    rows = []
    for index, finding in enumerate(findings[:limit], 1):
        flag = " [check this]" if finding.needs_review else ""
        evidence = f" | `{finding.evidence}`" if finding.evidence else ""
        rows.append(f"{index}. [{finding.severity}] {finding.title} at {finding.location() or '(repository)'}"
                    f"{flag}{evidence}")
    return "\n".join(rows) or "(none)"
