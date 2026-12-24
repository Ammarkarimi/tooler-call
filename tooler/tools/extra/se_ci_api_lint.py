"""Offline linters for a pasted CI workflow, API spec or environment file.

* GitHub_Actions_Linter_Tool: one GitHub Actions workflow (YAML): unpinned or outdated actions, "pwn requests",
  script injection, token permissions, leaked secrets, self-hosted runners on pull requests, deprecated commands,
  missing timeouts. It reuses the workflow regexes of GitHub_Tool's repository audit (``tooler/tools/github_audit.py``).
* OpenAPI_Spec_Linter_Tool: an OpenAPI 3.0/3.1 or Swagger 2.0 document (YAML or JSON): structure, path parameters,
  operationIds, responses, local ``$ref`` targets, unused components, security schemes, servers; plus an endpoint table.
* Env_File_Checker_Tool: a ``.env`` text, optionally against ``.env.example``: syntax, missing/extra keys, and values
  that look like real secrets. Values are never returned; secrets are shown masked.

No network and no API keys: everything runs on the text. YAML is read with PyYAML's safe loader, inputs are size
capped and tree walks are bounded, so aliases cannot blow up a run. Pattern rules can be wrong: every finding has a
rule id, severity, line (where known), message and fix.
"""

from __future__ import annotations

import json
import math
import re
from collections import Counter
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import unquote

import yaml

from ..base import BaseTool
from ..github_audit import (GENERIC_SECRET, LOCAL_HOSTS, PIPE_TO_SHELL, PLACEHOLDER, PR_HEAD_CHECKOUT, RANK,
                            SECRET_RULES, SEVERITIES, UNTRUSTED_EXPR, USES, mask, snippet)
from ._common import clip, error_result

RESULT_CHARS = 7800
PER_RULE = 8
NODE_BUDGET = 400_000
_MISSING = object()


# --------------------------------------------------------------------------- #
# Shared helpers
# --------------------------------------------------------------------------- #
def _finding(rule: str, severity: str, message: str, fix: str, line: Optional[int] = None,
             **extra: Any) -> Dict[str, Any]:
    item: Dict[str, Any] = {"rule": rule, "severity": severity, "line": line, "message": message, "fix": fix}
    item.update({k: v for k, v in extra.items() if v not in (None, "", [])})
    return item


def _as_text(value: Any, env: bool = False) -> Tuple[str, int]:
    """Input as text (dicts are dumped), without a surrounding Markdown code fence; also the lines removed on top."""
    if value is None:
        return "", 0
    if isinstance(value, bytes):
        value = value.decode("utf-8", errors="replace")
    if isinstance(value, (dict, list)):
        if env and isinstance(value, dict):
            return "\n".join(f"{k}={v}" for k, v in value.items()), 0
        try:
            value = yaml.safe_dump(value, sort_keys=False, allow_unicode=True)
        except yaml.YAMLError:
            value = json.dumps(value, indent=2, default=str)
    text = str(value)
    fence = re.match(r"\A\s*```[\w.+-]*[ \t]*\r?\n", text[:200])
    if not fence:
        return text, 0
    body = text[fence.end():].rstrip()
    return (body[:-3] if body.endswith("```") else body), text[:fence.end()].count("\n")


def _finish(result: Dict[str, Any], findings: List[Dict[str, Any]], offset: int = 0,
            lists: Tuple[str, ...] = ("findings",)) -> Dict[str, Any]:
    """Sort, count, cap per rule and fit the result into about 8,000 characters."""
    for item in findings:
        if offset and item.get("line"):
            item["line"] += offset
    findings.sort(key=lambda f: (RANK.get(f["severity"], 9), f.get("line") or 10 ** 9, f["rule"]))
    counts = Counter(f["severity"] for f in findings)
    result["summary"] = {**{s: counts.get(s, 0) for s in SEVERITIES}, "total": len(findings)}
    kept, per, omitted = [], Counter(), Counter()
    for item in findings:
        per[item["rule"]] += 1
        if per[item["rule"]] > PER_RULE:
            omitted[item["rule"]] += 1
        else:
            kept.append(item)
    result["findings"] = kept
    if omitted:
        result["more_findings_by_rule"] = dict(omitted)
    dropped: Counter = Counter()
    while len(json.dumps(result, default=str)) > RESULT_CHARS:
        names = [n for n in lists if result.get(n)]
        if not names:
            break
        name = max(names, key=lambda n: len(result[n]))
        result[name].pop()
        dropped[name] += 1
    if dropped:
        result["not_shown"] = dict(dropped)
    return result


class _StrKeyLoader(getattr(yaml, "CSafeLoader", yaml.SafeLoader)):  # type: ignore[misc]
    """Safe loader that keeps mapping keys as written: 'on' stays 'on' (not True), 200 stays '200'."""

    def construct_mapping(self, node: Any, deep: bool = False) -> Dict[str, Any]:
        if not isinstance(node, yaml.MappingNode):
            raise yaml.constructor.ConstructorError(None, None, f"expected a mapping, found {node.id}",
                                                    node.start_mark)
        self.flatten_mapping(node)
        mapping: Dict[str, Any] = {}
        for key_node, value_node in node.value:
            key = key_node.value if isinstance(key_node, yaml.ScalarNode) else \
                json.dumps(self.construct_object(key_node, deep=True), default=str)
            mapping[key] = self.construct_object(value_node, deep=deep)
        return mapping


def _load_yaml(text: str) -> Tuple[Any, Dict[tuple, int], Optional[str], Optional[int]]:
    """(data, {path: line}, error, error line). Paths are tuples of keys and list indexes."""
    loader = _StrKeyLoader(text)
    try:
        node = loader.get_single_node()
        data = loader.construct_document(node) if node is not None else None
    except yaml.MarkedYAMLError as exc:
        mark = exc.problem_mark or exc.context_mark
        return None, {}, str(exc.problem or exc.context or "invalid YAML"), (mark.line + 1) if mark else None
    except (yaml.YAMLError, RecursionError, ValueError, TypeError) as exc:
        return None, {}, clip(str(exc) or type(exc).__name__, 200), None
    finally:
        loader.dispose()
    lines: Dict[tuple, int] = {}
    stack, budget = ([(node, ())] if node is not None else []), NODE_BUDGET
    while stack and budget > 0:
        current, path = stack.pop()
        if isinstance(current, yaml.MappingNode):
            pairs = [(k.value, k, v) for k, v in current.value if isinstance(k, yaml.ScalarNode)]
        elif isinstance(current, yaml.SequenceNode):
            pairs = [(i, item, item) for i, item in enumerate(current.value)]
        else:
            continue
        budget -= len(pairs) + 1
        for key, mark_node, child in pairs:
            lines.setdefault(path + (key,), mark_node.start_mark.line + 1)
            if isinstance(child, (yaml.MappingNode, yaml.SequenceNode)):
                stack.append((child, path + (key,)))
    return data, lines, None, None


def _line_of(lines: Dict[tuple, int], *path: Any) -> Optional[int]:
    """Line of ``path``, or of its nearest ancestor that has one."""
    while path:
        if path in lines:
            return lines[path]
        path = path[:-1]
    return None


def _redact(line: str) -> str:
    for _, _, pattern in SECRET_RULES:
        line = pattern.sub(lambda m: _mask(m.group(0)), line)
    return line


def _mask(value: str) -> str:
    return mask(value) if len(value.strip()) >= 16 else "…"


def _evidence(line: str) -> str:
    return snippet(_redact(line), 140)


# --------------------------------------------------------------------------- #
# GitHub Actions
# --------------------------------------------------------------------------- #
PRIVILEGED_TRIGGERS = {"pull_request_target", "workflow_run", "issue_comment", "issues", "discussion",
                       "discussion_comment"}
BRANCH_REFS = {"main", "master", "dev", "develop", "development", "latest", "head", "trunk", "stable", "nightly"}
FIRST_PARTY = {"actions", "github"}
_NODE_OLD = "run on Node 12/16, which GitHub-hosted runners no longer provide"
# action -> (first major on a supported Node version, severity for older majors, why, majors that run on Node 20)
OUTDATED: Dict[str, Tuple[int, str, str, Tuple[int, ...]]] = {
    "actions/checkout": (4, "medium", _NODE_OLD, (4,)),
    "actions/setup-node": (4, "medium", _NODE_OLD, (4,)),
    "actions/setup-python": (5, "medium", _NODE_OLD, (5,)),
    "actions/setup-java": (4, "medium", _NODE_OLD, (4,)),
    "actions/setup-go": (5, "medium", _NODE_OLD, (5,)),
    "actions/setup-dotnet": (4, "medium", _NODE_OLD, (4,)),
    "actions/cache": (4, "medium", _NODE_OLD + "; v1–v2 stopped working when the legacy cache service was retired "
                                              "in 2025", (4,)),
    "actions/upload-artifact": (4, "high", "are deprecated: jobs that use them fail since January 30, 2025", (4,)),
    "actions/download-artifact": (4, "high", "are deprecated: jobs that use them fail since January 30, 2025", (4,)),
    "actions/github-script": (7, "medium", _NODE_OLD, (7,)),
    "docker/build-push-action": (5, "medium", _NODE_OLD, (5, 6)),
    "docker/login-action": (3, "medium", _NODE_OLD, (3,)),
    "docker/setup-buildx-action": (3, "medium", _NODE_OLD, (3,)),
    "docker/setup-qemu-action": (3, "medium", _NODE_OLD, (3,)),
    "aws-actions/configure-aws-credentials": (4, "medium", _NODE_OLD, (4,)),
    "github/codeql-action": (3, "medium", "are deprecated and no longer updated", (3,)),
}
ARCHIVED = {"actions/create-release": "softprops/action-gh-release or `gh release create`",
            "actions/upload-release-asset": "softprops/action-gh-release or `gh release upload`",
            "actions-rs/toolchain": "dtolnay/rust-toolchain", "actions-rs/cargo": "plain `cargo` commands"}
OTHER_EXPR = re.compile(r"\$\{\{\s*((?:github\.event|inputs)\.[A-Za-z0-9_.\-\[\]'\"*]+)\s*\}\}")
SAFE_EVENT = re.compile(r"\.(number|id|node_id|sha|run_id|run_number|run_attempt|merged|draft)$")
TEST_HINT = re.compile(r"(?i)\b(tests?|pytest|unittest|jest|vitest|mocha|cypress|playwright|rspec|phpunit|tox|nox|"
                       r"go\s+test|cargo\s+test|mvn\b.*\b(test|verify)|gradlew?\b.*\b(test|check)|"
                       r"(npm|yarn|pnpm)\s+(run\s+)?(test|lint|check)|lint|eslint|ruff|flake8|pylint|mypy)\b")
_SCRIPT_KEY = re.compile(r"^(\s*(?:-\s+)?)(run|script)\s*:")
_PIN_FIX = "Pin it to the full 40-character commit SHA of the release you trust, keeping the tag as a comment " \
           "(`uses: {action}@<sha> # {ref}`), and let Dependabot or Renovate update it."


def _script_lines(lines: List[str]) -> List[int]:
    """Line numbers that belong to ``run:``/``script:`` values (shell comments included: they are interpolated too)."""
    numbers, block = [], None
    for number, line in enumerate(lines, 1):
        stripped = line.strip()
        if not stripped:
            continue
        indent = len(line) - len(line.lstrip())
        if block is not None and indent <= block:
            block = None
        if block is not None:
            numbers.append(number)
            continue
        key = _SCRIPT_KEY.match(line)
        if key and not stripped.startswith("#"):
            block = len(key.group(1))
            numbers.append(number)
    return numbers


def _is_branch(ref: str) -> bool:
    return ref.lower() in BRANCH_REFS or not re.search(r"\d", ref)


def _check_uses(action: str, ref: str, line: str, number: int, findings: List[Dict[str, Any]]) -> None:
    if action.startswith("."):
        return
    owner = action.split("/")[0].lower()
    key = "/".join(action.lower().split("/")[:2])
    evidence = _evidence(line)
    sha = bool(re.fullmatch(r"[0-9a-f]{40}", ref))
    fix = _PIN_FIX.format(action=action, ref=ref)
    if re.fullmatch(r"[0-9a-f]{7,39}", ref):
        findings.append(_finding("GHA001", "medium", f"{action} is pinned to a short SHA ({ref}), which can be "
                                 "ambiguous.", "Use the full 40-character commit SHA.", number, evidence=evidence))
    elif not sha and owner in FIRST_PARTY:
        if _is_branch(ref):
            findings.append(_finding("GHA001", "low", f"First-party {action} follows the branch '{ref}'.",
                                     fix, number, evidence=evidence))
        else:
            findings.append(_finding("GHA001", "info", f"First-party {action} is pinned to the tag {ref}; common "
                                     "practice, but tags can move.", "Optional: " + fix, number, evidence=evidence))
    elif not sha:
        branch = _is_branch(ref)
        findings.append(_finding(
            "GHA001", "high" if branch else "medium",
            f"Third-party {action} is not pinned to a commit: it runs whatever its authors (or an attacker who takes "
            f"over the {'branch' if branch else 'tag'} '{ref}') publish, as in the tj-actions/changed-files incident.",
            fix, number, evidence=evidence))
    if key in ARCHIVED:
        findings.append(_finding("GHA009", "medium", f"{key} is archived and unmaintained (it runs on Node 12).",
                                 f"Replace it with {ARCHIVED[key]}.", number, evidence=evidence))
    major_match = re.search(r"#\s*v?(\d+)", line) if sha else re.match(r"v?(\d+)(?:\.|$|-)", ref)
    if key not in OUTDATED or not major_match:
        return
    minimum, severity, why, node20 = OUTDATED[key]
    major = int(major_match.group(1))
    if major < minimum:
        if key == "actions/cache" and major <= 2:
            severity = "high"
        findings.append(_finding("GHA009", severity, f"{key}@v{major} is outdated: majors below v{minimum} {why}.",
                                 f"Upgrade to {key}@v{minimum} or newer (check its release notes for input changes).",
                                 number, evidence=evidence))
    elif major in node20:
        findings.append(_finding("GHA009", "info", f"{key}@v{major} runs on Node 20, which reached end of life in "
                                 "April 2026; runners are moving JavaScript actions to Node 24.",
                                 f"Move to a newer major of {key} when one is available.", number, evidence=evidence))


def _workflow_line_checks(raw_lines: List[str], triggers: List[str], findings: List[Dict[str, Any]]) -> None:
    privileged = sorted(set(triggers) & PRIVILEGED_TRIGGERS)
    script = set(_script_lines(raw_lines))
    for number, line in enumerate(raw_lines, 1):
        if len(line) > 5000 or (line.strip().startswith("#") and number not in script):
            continue
        uses = USES.match(line)
        if uses:
            _check_uses(uses.group(1), uses.group(2), line, number, findings)
        elif re.match(r"^\s*(?:-\s*)?uses:\s*['\"]?docker://", line) and "@sha256:" not in line:
            findings.append(_finding("GHA001", "low", "Docker image action is not pinned by digest.",
                                     "Use `docker://image@sha256:<digest>`.", number, evidence=_evidence(line)))
        elif re.match(r"^\s*(?:-\s*)?uses:\s*['\"]?(?!\.)[\w.-]+/[^\s@'\"#]+['\"]?\s*(#.*)?$", line):
            findings.append(_finding("GHA020", "high", "`uses:` has no @ref, so the workflow is invalid.",
                                     "Add a ref, ideally a full commit SHA: `uses: owner/repo@<sha>`.", number,
                                     evidence=_evidence(line)))
        if number in script:
            match = UNTRUSTED_EXPR.search(line)
            other = OTHER_EXPR.search(line)
            if match:
                findings.append(_finding(
                    "GHA003", "critical" if privileged else "high",
                    f"Script injection: `{match.group(0)} }}}}` is text anyone can choose (a title, body, branch name "
                    "or commit message) and is pasted into the script before it runs"
                    + (f"; with the {privileged[0]} trigger it runs with secrets and a write token." if privileged
                       else "."),
                    "Pass it through an environment variable and quote it: `env: VALUE: ${{ ... }}`, then use "
                    "\"$VALUE\" in the script.", number, evidence=_evidence(line)))
            elif other and not SAFE_EVENT.search(other.group(1)):
                findings.append(_finding("GHA004", "low", f"`${{{{ {other.group(1)} }}}}` is interpolated straight "
                                         "into a script.", "Prefer passing it through `env:` and quoting \"$VAR\".",
                                         number, evidence=_evidence(line)))
            if PIPE_TO_SHELL.search(line):
                findings.append(_finding("GHA011", "medium", "A downloaded script is piped into a shell; if the URL "
                                         "or its host is compromised the job runs whatever it serves.",
                                         "Download a pinned release, verify its checksum, then run it.", number,
                                         evidence=_evidence(line)))
            if re.search(r"\b(echo|printf)\b.*\$\{\{\s*secrets\.", line):
                findings.append(_finding("GHA006", "medium", "A secret is printed; log masking misses transformed "
                                         "values (base64, split strings).", "Never print secrets; pass them via env "
                                         "to the command that needs them.", number, evidence=_evidence(line)))
        if re.search(r"::(set-env|add-path)\b", line):
            findings.append(_finding("GHA008", "high", "`::set-env`/`::add-path` are disabled (an injection vector).",
                                     "Append to \"$GITHUB_ENV\" / \"$GITHUB_PATH\" instead.", number,
                                     evidence=_evidence(line)))
        elif re.search(r"::(set-output|save-state)\b", line):
            findings.append(_finding("GHA008", "medium", "`::set-output`/`::save-state` are deprecated workflow "
                                     "commands.", "Use `echo \"name=value\" >> \"$GITHUB_OUTPUT\"` (or "
                                     "\"$GITHUB_STATE\").", number, evidence=_evidence(line)))
        if re.search(r"ACTIONS_ALLOW_UNSECURE_COMMANDS\s*:\s*['\"]?true", line, re.I):
            findings.append(_finding("GHA013", "high", "ACTIONS_ALLOW_UNSECURE_COMMANDS re-enables set-env/add-path, "
                                     "a known injection vector.", "Remove it and use $GITHUB_ENV / $GITHUB_PATH.",
                                     number))
        if re.search(r"toJSON\(\s*secrets\s*\)", line, re.I):
            findings.append(_finding("GHA006", "high", "toJSON(secrets) hands every repository secret to this step.",
                                     "Pass only the secrets the step needs.", number, evidence=_evidence(line)))
        for name, severity, pattern in SECRET_RULES:
            found = pattern.search(line)
            if not found or (name == "Database URL with a password" and (PLACEHOLDER.search(found.group(1))
                                                                         or LOCAL_HOSTS.match(found.group(2)))):
                continue
            if name != "Private key" and PLACEHOLDER.search(found.group(0)[4:]) and len(set(found.group(0))) < 8:
                continue
            findings.append(_finding("GHA017", severity, f"Hard-coded {name} ({_mask(found.group(0))}) in the "
                                     "workflow.", "Revoke/rotate it, then store it as an Actions secret and use "
                                     "${{ secrets.NAME }}.", number, evidence=_evidence(line)))
            break
        else:
            generic = GENERIC_SECRET.search(line)
            if generic and not PLACEHOLDER.search(generic.group(2)) and len(set(generic.group(2))) >= 6:
                findings.append(_finding("GHA017", "medium", f"Possible hard-coded {generic.group(1).lower()}.",
                                         "Move it to an Actions secret and rotate it if real.", number,
                                         evidence=snippet(line.replace(generic.group(2), _mask(generic.group(2))))))


def _labels(runs_on: Any) -> List[str]:
    if isinstance(runs_on, str):
        return [runs_on]
    if isinstance(runs_on, list):
        return [str(x) for x in runs_on]
    if isinstance(runs_on, dict):
        return _labels(runs_on.get("labels")) + ([f"group:{runs_on['group']}"] if runs_on.get("group") else [])
    return []


def _is_true(value: Any) -> bool:
    return value is True or str(value).strip().lower() == "true"


def _workflow_structure(data: Dict[str, Any], lines: Dict[tuple, int], triggers: List[str], public: bool,
                        findings: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    privileged = bool(set(triggers) & PRIVILEGED_TRIGGERS)
    if "on" not in data:
        findings.append(_finding("GHA020", "high", "The workflow has no `on:` trigger, so it never runs.",
                                 "Add triggers, e.g. `on: [push, pull_request]`.", 1))
    jobs = data.get("jobs")
    if not isinstance(jobs, dict) or not jobs:
        findings.append(_finding("GHA020", "high", "The workflow has no `jobs:` mapping.",
                                 "Add `jobs:` with at least one job.", _line_of(lines, "jobs") or 1))
        jobs = {}
    perm_fix = "Add `permissions: contents: read` at the top and grant more per job only where needed."
    top = data.get("permissions", _MISSING)
    if isinstance(top, str) and top.strip().lower() == "write-all":
        findings.append(_finding("GHA005", "high" if privileged else "medium", "`permissions: write-all` gives every "
                                 "step write access to everything.", perm_fix, _line_of(lines, "permissions")))
    elif top is _MISSING:
        bare = [jid for jid, job in jobs.items() if isinstance(job, dict) and "permissions" not in job]
        if bare:
            findings.append(_finding("GHA005", "medium" if privileged else "low", "No top-level `permissions`: jobs "
                                     f"{', '.join(bare[:6])} get the repository's default token permissions (often "
                                     "read and write).", perm_fix, _line_of(lines, "jobs")))
    env = data.get("env")
    for name, value in (env.items() if isinstance(env, dict) else []):
        if "secrets." in str(value):
            findings.append(_finding("GHA006", "low", f"Workflow-level env {name} holds a secret, which exposes it "
                                     "to every step and action of every job.", "Set it on the step that needs it.",
                                     _line_of(lines, "env", name)))
    pr_triggers = set(triggers) & {"pull_request", "pull_request_target"}
    summary: List[Dict[str, Any]] = []
    for job_id, job in jobs.items():
        jline = _line_of(lines, "jobs", job_id)
        if not isinstance(job, dict):
            findings.append(_finding("GHA020", "high", f"Job {job_id} is not a mapping.", "Define the job's keys "
                                     "(runs-on, steps, ...).", jline))
            continue
        if isinstance(job.get("permissions"), str) and job["permissions"].strip().lower() == "write-all":
            findings.append(_finding("GHA005", "high" if privileged else "medium", f"Job {job_id} uses "
                                     "`permissions: write-all`.", perm_fix, _line_of(lines, "jobs", job_id,
                                                                                    "permissions")))
        if isinstance(job.get("uses"), str):  # a reusable workflow call: no steps, no timeout-minutes
            if job.get("secrets") == "inherit" and not job["uses"].startswith("./"):
                findings.append(_finding("GHA006", "low", f"Job {job_id} passes all secrets (`secrets: inherit`) "
                                         f"to {job['uses']}.", "Pass only the secrets the called workflow needs.",
                                         _line_of(lines, "jobs", job_id, "secrets")))
            summary.append({"id": job_id, "uses": job["uses"]})
            continue
        labels = _labels(job.get("runs-on"))
        if "runs-on" not in job:
            findings.append(_finding("GHA020", "high", f"Job {job_id} has no `runs-on`.", "Add e.g. "
                                     "`runs-on: ubuntu-latest`.", jline))
        if any(label.lower() == "self-hosted" for label in labels) and pr_triggers:
            findings.append(_finding(
                "GHA007", "high" if public else "low",
                f"Job {job_id} runs pull-request code on a self-hosted runner"
                + (": in a public repository anyone can fork and run code on your machine." if public
                   else " (fork pull requests are off by default in private repositories)."),
                "Use GitHub-hosted (or ephemeral, isolated) runners for pull requests.",
                _line_of(lines, "jobs", job_id, "runs-on")))
        if "timeout-minutes" not in job:
            findings.append(_finding("GHA010", "low", f"Job {job_id} has no timeout-minutes, so a hung step can run "
                                     "for 6 hours.", "Add `timeout-minutes:` (e.g. 15) to the job.", jline))
        if _is_true(job.get("continue-on-error")) and TEST_HINT.search(f"{job_id} {job.get('name', '')}"):
            findings.append(_finding("GHA012", "medium", f"Test job {job_id} has continue-on-error: true, so "
                                     "failures never fail the workflow.", "Remove it (or limit it to experimental "
                                     "matrix entries).", _line_of(lines, "jobs", job_id, "continue-on-error")))
        steps = job.get("steps")
        if not isinstance(steps, list) or not steps:
            findings.append(_finding("GHA020", "high", f"Job {job_id} has no steps.", "Add `steps:`.", jline))
            steps = []
        for index, step in enumerate(steps):
            sline = _line_of(lines, "jobs", job_id, "steps", index)
            if not isinstance(step, dict):
                continue
            uses, run = step.get("uses"), step.get("run")
            if (uses is None) == (run is None):
                findings.append(_finding("GHA020", "high", f"A step of job {job_id} must have exactly one of `uses` "
                                         "and `run`.", "Split it into two steps or add the missing key.", sline))
            if _is_true(step.get("continue-on-error")) and TEST_HINT.search(f"{step.get('name', '')} {run or ''}"):
                findings.append(_finding("GHA012", "medium", "A test or lint step has continue-on-error: true, so "
                                         "its failures are ignored.", "Remove continue-on-error from the step.",
                                         _line_of(lines, "jobs", job_id, "steps", index, "continue-on-error")))
            if isinstance(uses, str) and "@" in uses and not uses.startswith((".", "docker://")):
                action, ref = uses.split("@", 1)
                if action.split("/")[0].lower() not in FIRST_PARTY and not re.fullmatch(r"[0-9a-f]{40}", ref):
                    for section in ("with", "env"):
                        values = step.get(section)
                        for name, value in (values.items() if isinstance(values, dict) else []):
                            if "secrets." in str(value):
                                findings.append(_finding(
                                    "GHA006", "medium", f"Secret passed to the unpinned third-party action {uses} "
                                    f"({section}.{name}); a moved tag could exfiltrate it.",
                                    "Pin the action to a full commit SHA before handing it secrets.",
                                    _line_of(lines, "jobs", job_id, "steps", index, section, name)))
        summary.append({"id": job_id, "runs_on": ", ".join(labels)[:60], "steps": len(steps),
                        "timeout_minutes": job.get("timeout-minutes")})
    return summary[:20]


class GitHub_Actions_Linter_Tool(BaseTool):
    tool_category = "Software engineering"
    load_with_all = False

    def __init__(self) -> None:
        super().__init__(
            tool_name="GitHub_Actions_Linter_Tool",
            tool_description="Lints ONE pasted GitHub Actions workflow file (YAML text) offline for security and "
                             "reliability problems: third-party actions not pinned to a commit SHA, "
                             "pull_request_target/workflow_run 'pwn requests', script injection from "
                             "${{ github.event.* }} in run:, missing or write-all permissions, secrets echoed or "
                             "handed to unpinned actions, self-hosted runners on pull requests, deprecated "
                             "::set-output and outdated action majors, missing timeouts, curl | sh, continue-on-error "
                             "on tests. To audit every workflow of a GitHub repository use GitHub_Tool instead.",
            tool_version="1.0.0",
            input_types={
                "workflow": "str - The workflow YAML (contents of .github/workflows/<name>.yml).",
                "repo_visibility": "str - 'public' (default) or 'private'; affects the self-hosted runner rule.",
            },
            output_type="dict - {'workflow', 'triggers', 'jobs': [...], 'summary': {severity: count}, 'findings': "
                        "[{'rule', 'severity', 'line', 'message', 'fix', 'evidence'}]}; {'error': ...} on bad input.",
            demo_commands=[
                {"command": 'execution = tool.execute(workflow="on: pull_request_target\\njobs:\\n  build:\\n'
                            '    runs-on: ubuntu-latest\\n    steps:\\n      - uses: actions/checkout@v3\\n'
                            '        with:\\n          ref: ${{ github.event.pull_request.head.sha }}\\n'
                            '      - run: echo \\"${{ github.event.pull_request.title }}\\"")',
                 "description": "Lint a workflow with a pwn request, an outdated checkout and script injection."},
                {"command": 'execution = tool.execute(workflow=open_workflow_text, repo_visibility="private")',
                 "description": "Lint a private repository's workflow."},
            ],
            user_metadata={
                "limitation": "Pattern rules on one file: it cannot see composite actions, called reusable workflows, "
                              "repository settings or branch protection, and cannot tell whether a tag still points "
                              "to the reviewed code. Outdated-version rules cover common first-party and Docker "
                              "actions only.",
                "best_practice": "Paste the whole file so line numbers match. Fix critical/high findings first. For a "
                                 "repository-wide audit (all workflows, secrets, dependencies) use GitHub_Tool.",
            },
        )

    def execute(self, workflow: str = "", repo_visibility: str = "public") -> Dict[str, Any]:
        text, offset = _as_text(workflow)
        if not text.strip():
            return error_result("Give the workflow YAML text in `workflow` (the contents of "
                                ".github/workflows/<name>.yml).")
        if len(text) > 200_000:
            return error_result("The workflow is longer than 200,000 characters; paste a single workflow file.")
        public = str(repo_visibility or "public").strip().lower() not in ("private", "internal", "false")
        findings: List[Dict[str, Any]] = []
        data, lines, error, error_line = _load_yaml(text)
        if error:
            findings.append(_finding("GHA000", "high", f"YAML syntax error: {error}. The workflow will not run; "
                                     "only line-based checks ran.", "Fix the indentation, ':' or quotes near this "
                                     "line.", error_line))
        elif not isinstance(data, dict):
            return error_result("This is not a workflow: the YAML is not a mapping with `on:` and `jobs:`.")
        raw_lines = text.splitlines()
        on = data.get("on") if isinstance(data, dict) else None
        if isinstance(on, str):
            triggers = [on]
        elif isinstance(on, (list, dict)):
            triggers = [str(t) for t in on]
        else:
            triggers = sorted(set(re.findall(r"\b(pull_request_target|pull_request|workflow_run|issue_comment|push|"
                                             r"workflow_dispatch|workflow_call|schedule)\b", text))) if error else []
        head = next((n for n, line in enumerate(raw_lines, 1) if len(line) < 5000 and PR_HEAD_CHECKOUT.search(line)),
                    0)
        risky = [t for t in ("pull_request_target", "workflow_run", "issue_comment") if t in triggers]
        if risky and head:
            findings.append(_finding(
                "GHA002", "critical", f"Pwn request: the {risky[0]} trigger runs with secrets and a write token, and "
                "this job checks out the pull request's code, so anyone who opens a pull request can run code with "
                "those privileges.", "Use the pull_request trigger to build untrusted code, or never build/run the "
                "checked-out code in this workflow (split into an unprivileged build and a privileged follow-up).",
                head, evidence=_evidence(raw_lines[head - 1])))
        elif "pull_request_target" in triggers:
            line = _line_of(lines, "on", "pull_request_target") or next(
                (n for n, item in enumerate(raw_lines, 1) if "pull_request_target" in item), None)
            findings.append(_finding("GHA002", "medium", "pull_request_target runs with secrets and a write token on "
                                     "pull requests from forks; safe only if no step uses the pull request's code "
                                     "or text.", "Prefer pull_request; otherwise keep the job free of PR code and "
                                     "PR-controlled strings.", line))
        _workflow_line_checks(raw_lines, triggers, findings)
        jobs = _workflow_structure(data, lines, triggers, public, findings) if isinstance(data, dict) else []
        result: Dict[str, Any] = {
            "workflow": clip(data.get("name"), 100) if isinstance(data, dict) and data.get("name") else None,
            "triggers": triggers[:20], "jobs": jobs, "summary": {}, "findings": [],
            "note": "Single-file lint; GitHub_Tool audits whole repositories."}
        return _finish(result, findings, offset, ("findings", "jobs"))


# --------------------------------------------------------------------------- #
# OpenAPI / Swagger
# --------------------------------------------------------------------------- #
HTTP_METHODS = ("get", "put", "post", "delete", "options", "head", "patch", "trace")
PATH_ITEM_KEYS = set(HTTP_METHODS) | {"parameters", "summary", "description", "servers", "$ref", "query",
                                      "additionalOperations"}
STATUS_CODE = re.compile(r"^([1-5]\d\d|[1-5]XX|default)$", re.I)
LOCAL_URL = re.compile(r"(?i)^http://(localhost|127\.0\.0\.1|0\.0\.0\.0|\[::1\]|[\w.-]+\.(local|localhost|test|"
                       r"internal))(:\d+)?(/|$)")


def _pointer(doc: Any, ref: str) -> Any:
    if not ref.startswith("#/"):
        return doc if ref == "#" else _MISSING
    current = doc
    for token in unquote(ref[2:]).split("/"):
        token = token.replace("~1", "/").replace("~0", "~")
        if isinstance(current, dict) and token in current:
            current = current[token]
        elif isinstance(current, list) and token.isdigit() and int(token) < len(current):
            current = current[int(token)]
        else:
            return _MISSING
    return current


def _deref(doc: Any, obj: Any) -> Any:
    for _ in range(10):
        if not (isinstance(obj, dict) and isinstance(obj.get("$ref"), str)):
            return obj
        obj = _pointer(doc, obj["$ref"])
        if obj is _MISSING:
            return None
    return None


def _walk_spec(doc: Any) -> Tuple[List[Tuple[str, tuple]], List[tuple], List[tuple], List[str]]:
    """$refs with their paths, 'nullable' paths, list-valued 'type' paths, discriminator mapping values."""
    refs, nullable, type_lists, mapped = [], [], [], []
    stack, seen, budget = [(doc, ())], set(), NODE_BUDGET
    while stack and budget > 0:
        node, path = stack.pop()
        if id(node) in seen:
            continue
        seen.add(id(node))
        items = node.items() if isinstance(node, dict) else enumerate(node)
        budget -= len(node) + 1
        if isinstance(node, dict):
            if isinstance(node.get("$ref"), str):
                refs.append((node["$ref"], path + ("$ref",)))
            if "nullable" in node:
                nullable.append(path + ("nullable",))
            if isinstance(node.get("type"), list):
                type_lists.append(path + ("type",))
            disc = node.get("discriminator")
            if isinstance(disc, dict) and isinstance(disc.get("mapping"), dict):
                mapped.extend(str(v) for v in disc["mapping"].values())
        for key, value in items:
            if isinstance(value, (dict, list)):
                stack.append((value, path + (key,)))
    return refs, nullable, type_lists, mapped


def _lint_spec(doc: Dict[str, Any], lines: Dict[tuple, int], max_endpoints: int) -> Dict[str, Any]:
    findings: List[Dict[str, Any]] = []
    add = findings.append
    loc = lambda *path: _line_of(lines, *path)  # noqa: E731
    v2 = "swagger" in doc
    version = str(doc.get("swagger") if v2 else doc.get("openapi", ""))
    if v2 and version != "2.0":
        add(_finding("OAS001", "medium", f"swagger is '{version}', expected '2.0'.", "Set `swagger: \"2.0\"`.",
                     loc("swagger")))
    elif not v2 and "openapi" not in doc:
        add(_finding("OAS001", "critical", "No `openapi` or `swagger` field: this is not an OpenAPI document.",
                     "Start with `openapi: 3.1.0` (or 3.0.3).", 1))
    elif not v2 and not re.fullmatch(r"3\.[0-2]\.\d+(-[\w.]+)?", version):
        add(_finding("OAS001", "medium", f"openapi is '{version}', not a full version like 3.0.3 or 3.1.0.",
                     "Use a quoted full version string, e.g. `openapi: \"3.1.0\"`.", loc("openapi")))
    is31 = not v2 and version[:3] in ("3.1", "3.2")
    info = doc.get("info")
    if not isinstance(info, dict):
        add(_finding("OAS001", "high", "`info` is missing.", "Add `info: {title: ..., version: ...}`.", 1))
        info = {}
    else:
        for field in ("title", "version"):
            if not info.get(field):
                add(_finding("OAS001", "high", f"info.{field} is required.", f"Add `info.{field}`.", loc("info")))
        if not info.get("description"):
            add(_finding("OAS010", "low", "info.description is missing.", "Describe the API in info.description.",
                         loc("info")))
    paths = doc.get("paths")
    if paths is None:
        if not is31 or not (doc.get("components") or doc.get("webhooks")):
            add(_finding("OAS001", "high", "`paths` is missing.", "Add `paths:` (it may be empty: `paths: {}`).", 1))
        paths = {}
    elif not isinstance(paths, dict):
        add(_finding("OAS001", "high", "`paths` must be a mapping.", "Map each path to its operations.",
                     loc("paths")))
        paths = {}

    if v2:
        kinds = {"schemas": ("definitions",), "parameters": ("parameters",), "responses": ("responses",)}
        schemes, scheme_path = doc.get("securityDefinitions"), ("securityDefinitions",)
    else:
        kinds = {k: ("components", k) for k in ("schemas", "parameters", "responses", "requestBodies", "headers")}
        schemes, scheme_path = (doc.get("components") or {}).get("securitySchemes") \
            if isinstance(doc.get("components"), dict) else None, ("components", "securitySchemes")
    schemes = schemes if isinstance(schemes, dict) else {}

    # $refs and unused components
    refs, nullable, type_lists, mapped = _walk_spec(doc)
    used: Dict[str, set] = {kind: set() for kind in kinds}
    external = 0
    for ref, path in sorted(refs, key=lambda r: lines.get(r[1], 0)):
        if not ref.startswith("#"):
            external += 1
            continue
        if _pointer(doc, ref) is _MISSING:
            add(_finding("OAS006", "high", f"$ref '{clip(ref, 120)}' points to nothing in this document.",
                         "Fix the reference or add the missing component.", loc(*path)))
    for ref in [r for r, _ in refs] + mapped:
        for kind, kpath in kinds.items():
            prefix = "#/" + "/".join(kpath) + "/"
            if ref.startswith(prefix):
                used[kind].add(unquote(ref[len(prefix):]).split("/")[0].replace("~1", "/").replace("~0", "~"))
            elif kind == "schemas" and "/" not in ref:
                used[kind].add(ref)
    if external:
        add(_finding("OAS006", "info", f"{external} external $ref(s) to other files were not checked.",
                     "Bundle the spec (e.g. `redocly bundle`) to lint it as one file.", None))
    for kind, kpath in kinds.items():
        entries = _pointer(doc, "#/" + "/".join(kpath))
        for name in (entries if isinstance(entries, dict) else {}):
            if name not in used[kind] and not name.startswith("x-"):
                add(_finding("OAS007", "low", f"{'/'.join(kpath)}/{name} is never referenced.",
                             "Remove it or reference it where it is used.", loc(*kpath, name)))
    if is31 and nullable:
        add(_finding("OAS015", "low", f"`nullable` is not part of OpenAPI 3.1 ({len(nullable)} use(s)).",
                     "Use `type: [string, 'null']` (or `oneOf` with `type: 'null'`).", loc(*nullable[0])))
    if not is31 and type_lists:
        add(_finding("OAS015", "medium", f"`type` lists are only valid from OpenAPI 3.1 ({len(type_lists)} use(s)).",
                     "Use a single type with `nullable: true` (3.0), or upgrade to 3.1.", loc(*type_lists[0])))

    # Security
    used_schemes: set = set()

    def check_security(requirements: Any, path: tuple) -> None:
        if not isinstance(requirements, list):
            add(_finding("OAS008", "medium", "`security` must be a list of requirement objects.",
                         "Write `security: [{schemeName: []}]`.", loc(*path)))
            return
        for requirement in requirements:
            for name in (requirement if isinstance(requirement, dict) else []):
                used_schemes.add(name)
                if name not in schemes:
                    add(_finding("OAS008", "high", f"Security requirement uses the undefined scheme '{name}'.",
                                 f"Define it under {'/'.join(scheme_path)}.", loc(*path)))

    for name, raw in schemes.items():
        scheme = _deref(doc, raw)
        if not isinstance(scheme, dict):
            continue
        kind, sline = scheme.get("type"), loc(*scheme_path, name)
        needed = {"apiKey": ("name", "in"), "http": ("scheme",), "oauth2": ("flow",) if v2 else ("flows",),
                  "openIdConnect": ("openIdConnectUrl",), "basic": (), "mutualTLS": ()}.get(kind)
        if needed is None:
            add(_finding("OAS008", "medium", f"Security scheme '{name}' has an invalid type '{kind}'.",
                         "Use apiKey, http, oauth2, openIdConnect" + (" or basic." if v2 else " or mutualTLS."), sline))
            continue
        missing = [field for field in needed if not scheme.get(field)]
        if missing:
            add(_finding("OAS008", "medium", f"Security scheme '{name}' ({kind}) lacks {', '.join(missing)}.",
                         "Add the required fields.", sline))
        if kind == "apiKey" and scheme.get("in") == "query":
            add(_finding("OAS008", "low", f"API key '{name}' is sent in the query string, where it leaks into logs "
                         "and browser history.", "Send it in a header.", sline))
        if kind == "basic" or (kind == "http" and str(scheme.get("scheme", "")).lower() == "basic"):
            add(_finding("OAS008", "low", f"'{name}' is HTTP Basic auth: credentials go with every request.",
                         "Use it only over HTTPS; prefer tokens (bearer/OAuth2).", sline))
    if "security" in doc:
        check_security(doc["security"], ("security",))

    # Servers
    if v2:
        schemes_list = doc.get("schemes") if isinstance(doc.get("schemes"), list) else []
        if "http" in schemes_list and not re.match(r"(?i)(localhost|127\.0\.0\.1)", str(doc.get("host"))):
            add(_finding("OAS009", "medium", "`schemes` includes plain http.", "Serve the API over https only.",
                         loc("schemes")))
    elif not doc.get("servers"):
        add(_finding("OAS009", "info", "No `servers`: clients assume the server is '/'.",
                     "Add `servers: [{url: https://api.example.com}]`.", None))

    def check_servers(servers: Any, path: tuple) -> None:
        for index, server in enumerate(servers if isinstance(servers, list) else []):
            url = server.get("url") if isinstance(server, dict) else None
            if not isinstance(url, str) or not url:
                add(_finding("OAS009", "medium", "A server has no url.", "Give each server a `url`.",
                             loc(*path, index)))
            elif url.lower().startswith("http://") and not LOCAL_URL.match(url):
                add(_finding("OAS009", "medium", f"Server {clip(url, 80)} uses plain http://.",
                             "Use https:// so tokens and data are encrypted.", loc(*path, index)))

    if not v2:
        check_servers(doc.get("servers"), ("servers",))

    # Paths and operations
    param_places = {"path", "query", "header", "body", "formData"} if v2 else {"path", "query", "header", "cookie"}

    def collect_params(raw: Any, path: tuple) -> List[Dict[str, Any]]:
        if raw is None:
            return []
        if not isinstance(raw, list):
            add(_finding("OAS011", "medium", "`parameters` must be a list.", "Write parameters as a list.", loc(*path)))
            return []
        result, seen = [], set()
        for index, item in enumerate(raw):
            param, pline = _deref(doc, item), loc(*path, index)
            if not isinstance(param, dict):
                continue
            name, place = param.get("name"), param.get("in")
            if not name or not place:
                add(_finding("OAS011", "high", "A parameter lacks `name` or `in`.", "Give every parameter both.",
                             pline))
                continue
            if place not in param_places:
                add(_finding("OAS011", "high", f"Parameter '{name}' has invalid in: {place}.",
                             f"Use one of {', '.join(sorted(param_places))}.", pline))
            if (name, place) in seen:
                add(_finding("OAS011", "medium", f"Parameter '{name}' (in: {place}) is declared twice.",
                             "Remove the duplicate.", pline))
            seen.add((name, place))
            if place == "path" and param.get("required") is not True:
                add(_finding("OAS003", "high", f"Path parameter '{name}' must have `required: true`.",
                             "Add `required: true`.", pline))
            if v2 and place == "body" and "schema" not in param:
                add(_finding("OAS011", "medium", f"Body parameter '{name}' has no schema.", "Add `schema:`.", pline))
            elif v2 and place != "body" and "type" not in param:
                add(_finding("OAS011", "medium", f"Parameter '{name}' has no type.", "Add `type:`.", pline))
            elif not v2 and "schema" not in param and "content" not in param:
                add(_finding("OAS011", "medium", f"Parameter '{name}' has no schema.", "Add `schema: {type: ...}`.",
                             pline))
            result.append(param)
        return result

    endpoints: List[Dict[str, Any]] = []
    operation_ids: Dict[str, str] = {}
    shapes: Dict[str, str] = {}
    operations = 0
    for path, item in paths.items():
        if str(path).startswith("x-"):
            continue
        ppath, pline = ("paths", path), loc("paths", path)
        if not str(path).startswith("/"):
            add(_finding("OAS002", "high", f"Path '{clip(path, 80)}' does not start with '/'.",
                         f"Write it as '/{str(path).lstrip('/')}'.", pline))
        template = re.findall(r"\{([^{}/]+)\}", str(path))
        shape = re.sub(r"\{[^{}/]+\}", "{}", str(path))
        if shape in shapes:
            add(_finding("OAS014", "high", f"'{path}' and '{shapes[shape]}' are the same templated path.",
                         "Merge them into one path with one parameter name.", pline))
        shapes.setdefault(shape, str(path))
        if len(set(template)) < len(template):
            add(_finding("OAS003", "high", f"'{path}' repeats a template parameter.", "Use unique names.", pline))
        item = _deref(doc, item) if isinstance(item, dict) else item
        if not isinstance(item, dict):
            continue
        for key in item:
            if key not in PATH_ITEM_KEYS and not str(key).startswith("x-"):
                add(_finding("OAS013", "medium", f"Unknown key '{key}' in path '{path}' (a misspelled method?).",
                             "Use get, put, post, delete, options, head, patch or trace.", loc(*ppath, key)))
        path_params = collect_params(item.get("parameters"), ppath + ("parameters",))
        methods = [m for m in HTTP_METHODS if isinstance(item.get(m), dict)]
        if not methods:
            add(_finding("OAS005", "low", f"Path '{path}' has no operations.", "Add an operation or remove the path.",
                         pline))
        if not v2:
            check_servers(item.get("servers"), ppath + ("servers",))
        for method in methods:
            op, opath = item[method], ppath + (method,)
            oline, label = loc(*opath), f"{method.upper()} {path}"
            operations += 1
            params = {(p["name"], p["in"]): p for p in path_params}
            params.update({(p["name"], p["in"]): p for p in collect_params(op.get("parameters"),
                                                                            opath + ("parameters",))})
            declared = {name for name, place in params if place == "path"}
            for name in template:
                if name not in declared:
                    add(_finding("OAS003", "high", f"{label}: path parameter '{name}' is not declared.",
                                 f"Add `- {{name: {name}, in: path, required: true, schema: {{type: string}}}}`.",
                                 oline))
            for name in sorted(declared - set(template)):
                add(_finding("OAS003", "high", f"{label} declares path parameter '{name}', which is not in the path.",
                             "Remove it or add {" + name + "} to the path.", oline))
            op_id = op.get("operationId")
            if op_id and op_id in operation_ids:
                add(_finding("OAS004", "high", f"operationId '{op_id}' is used by {operation_ids[op_id]} and {label}.",
                             "Make every operationId unique.", loc(*opath, "operationId")))
            elif op_id:
                operation_ids[op_id] = label
            else:
                add(_finding("OAS004", "low", f"{label} has no operationId (code generators need one).",
                             "Add a unique camelCase operationId.", oline))
            responses = op.get("responses")
            if not isinstance(responses, dict) or not responses:
                add(_finding("OAS005", "high", f"{label} has no responses.", "Add at least a 2xx response.", oline))
            else:
                codes = [str(c) for c in responses if not str(c).startswith("x-")]
                for code in codes:
                    if not STATUS_CODE.match(code) or (v2 and "X" in code.upper()):
                        add(_finding("OAS005", "medium", f"{label}: '{code}' is not a valid response code.",
                                     "Use a 3-digit status, " + ("" if v2 else "a range like 2XX, ") + "or default.",
                                     loc(*opath, "responses", code)))
                    resp = _deref(doc, responses[code])
                    if isinstance(resp, dict) and not resp.get("description") and version[:3] != "3.2":
                        add(_finding("OAS005", "medium", f"{label}: response {code} has no description (required).",
                                     "Add `description:`.", loc(*opath, "responses", code)))
                if not any(c[:1] in "23" for c in codes if c.lower() != "default"):
                    only_default = "default" in [c.lower() for c in codes]
                    add(_finding("OAS005", "low" if only_default else "medium", f"{label} has no 2xx/3xx success "
                                 "response" + (" (only default)." if only_default else "."),
                                 "Document the success response (e.g. 200 or 201).", loc(*opath, "responses")))
            missing = [name for name, ok in (("summary or description", op.get("summary") or op.get("description")),
                                             ("tags", op.get("tags"))) if not ok]
            if missing:
                add(_finding("OAS010", "low", f"{label} has no {' and no '.join(missing)}.",
                             "Add a one-line summary and tags so docs and SDKs group it well.", oline))
            if not v2 and method in ("get", "head", "delete") and "requestBody" in op:
                add(_finding("OAS012", "low", f"{label} has a requestBody; bodies on {method.upper()} have no "
                             "defined semantics and many proxies drop them.", "Use query parameters or POST.",
                             loc(*opath, "requestBody")))
            if v2:
                bodies = [p for (n, place), p in params.items() if place == "body"]
                if len(bodies) > 1 or (bodies and any(place == "formData" for _, place in params)):
                    add(_finding("OAS012", "high", f"{label} mixes several body/formData parameters.",
                                 "Use one body parameter, or only formData parameters.", oline))
            if "security" in op:
                check_security(op["security"], opath + ("security",))
            if len(endpoints) < max_endpoints:
                endpoints.append({"method": method.upper(), "path": str(path), "operationId": op_id,
                                  "summary": clip(op.get("summary") or op.get("description") or "", 80) or None})
    for name in schemes:
        if name not in used_schemes:
            add(_finding("OAS008", "low", f"Security scheme '{name}' is defined but never required.",
                         "Reference it in `security` or remove it.", loc(*scheme_path, name)))
    if not used_schemes and operations:
        add(_finding("OAS008", "low", "No security requirements: the API is documented as fully public.",
                     "Define a security scheme and a top-level `security` requirement if it is not public.", None))
    schemas = _pointer(doc, "#/" + "/".join(kinds["schemas"]))
    result: Dict[str, Any] = {
        "format": "Swagger 2.0" if v2 else f"OpenAPI {version or '?'}", "title": clip(info.get("title"), 100) or None,
        "api_version": str(info.get("version")) if info.get("version") is not None else None,
        "paths": len([p for p in paths if not str(p).startswith("x-")]), "operations": operations,
        "schemas": len(schemas) if isinstance(schemas, dict) else 0, "summary": {}, "findings": [],
        "endpoints": endpoints}
    if operations > len(endpoints):
        result["endpoints_note"] = f"First {len(endpoints)} of {operations} operations shown."
    return {"result": result, "findings": findings}


class OpenAPI_Spec_Linter_Tool(BaseTool):
    tool_category = "Software engineering"
    load_with_all = False

    def __init__(self) -> None:
        super().__init__(
            tool_name="OpenAPI_Spec_Linter_Tool",
            tool_description="Validates a pasted OpenAPI 3.0/3.1 or Swagger 2.0 document (YAML or JSON) offline and "
                             "lists its endpoints: required fields, paths starting with '/', path parameters declared "
                             "and required, unique operationIds, responses with a 2xx/3xx, broken local $refs, unused "
                             "components, undefined or unused security schemes, http:// servers, and missing "
                             "summaries/tags. Use it to review or debug an API description; it does not call the API.",
            tool_version="1.0.0",
            input_types={
                "spec": "str - The OpenAPI/Swagger document as YAML or JSON text.",
                "max_endpoints": "int - Endpoints to list in the table (default 50, at most 100).",
            },
            output_type="dict - {'format', 'title', 'api_version', 'paths', 'operations', 'schemas', 'summary', "
                        "'findings': [{'rule', 'severity', 'line', 'message', 'fix'}], 'endpoints': [{'method', "
                        "'path', 'operationId', 'summary'}]}; {'error': ...} if it cannot be parsed.",
            demo_commands=[
                {"command": 'execution = tool.execute(spec="openapi: 3.0.3\\ninfo: {title: Pets, version: 1.0.0}\\n'
                            'paths:\\n  /pets/{id}:\\n    get:\\n      responses:\\n        \'404\': '
                            '{description: Not found}")',
                 "description": "Lint a small spec with an undeclared path parameter and no success response."},
                {"command": 'execution = tool.execute(spec=openapi_json_text, max_endpoints=20)',
                 "description": "Lint a JSON spec and list its first 20 endpoints."},
            ],
            user_metadata={
                "limitation": "Checks structure and common mistakes, not full JSON Schema validation of every keyword; "
                              "external $refs to other files are not followed. Line numbers are approximate for JSON "
                              "that YAML cannot read.",
                "best_practice": "Paste the whole bundled spec so $refs resolve. Fix high findings first; low ones are "
                                 "documentation quality.",
            },
        )

    def execute(self, spec: str = "", max_endpoints: int = 50) -> Dict[str, Any]:
        text, offset = _as_text(spec)
        if not text.strip():
            return error_result("Give the OpenAPI or Swagger document as YAML or JSON text in `spec`.")
        if len(text) > 1_500_000:
            return error_result("The spec is longer than 1,500,000 characters; paste a smaller or partial spec.")
        try:
            max_endpoints = max(1, min(int(max_endpoints or 50), 100))
        except (TypeError, ValueError):
            max_endpoints = 50
        doc, lines, error, error_line = _load_yaml(text)
        if error and text.lstrip().startswith(("{", "[")):
            try:
                doc, lines, error = json.loads(text), {}, None
            except ValueError as exc:
                error = f"invalid JSON: {exc}"
        if error:
            return error_result(f"Could not parse the spec: {error}" + (f" (line {error_line + offset})."
                                                                        if error_line else "."))
        if not isinstance(doc, dict):
            return error_result("The spec must be a mapping with `openapi` (or `swagger`), `info` and `paths`.")
        linted = _lint_spec(doc, lines, max_endpoints)
        return _finish(linted["result"], linted["findings"], offset, ("findings", "endpoints"))


# --------------------------------------------------------------------------- #
# .env files
# --------------------------------------------------------------------------- #
KEY_NAME = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
SECRET_NAME = re.compile(r"(?i)pass(word|wd|phrase)?|pwd|secret|token|api_?key|apikey|private_?key|access_?key|"
                         r"credential|client_?secret|signing_?key|encryption_?key|session_?key|salt|webhook|dsn")
QUOTES = ("'", '"', "`")
NEW_ASSIGNMENT = re.compile(r"^\s*(export\s+)?[A-Za-z_][A-Za-z0-9_]*[ \t]*=[^=]")


def _close_quote(text: str, quote: str, start: int) -> Optional[int]:
    index = start
    while index < len(text):
        if text[index] == "\\" and quote != "'":
            index += 2
            continue
        if text[index] == quote:
            return index
        index += 1
    return None


def _entropy(text: str) -> float:
    counts = Counter(text)
    return -sum(c / len(text) * math.log2(c / len(text)) for c in counts.values()) if text else 0.0


def _secret_kind(key: str, value: str) -> Optional[Tuple[str, str]]:
    """(label, severity) when ``value`` looks like a real secret."""
    if len(value) < 8:
        return None
    for name, severity, pattern in SECRET_RULES:
        found = pattern.search(value)
        if not found:
            continue
        if name == "Database URL with a password" and (PLACEHOLDER.search(found.group(1))
                                                       or LOCAL_HOSTS.match(found.group(2))):
            return None
        if name != "Private key" and PLACEHOLDER.search(found.group(0)[4:]) and len(set(found.group(0))) < 8:
            continue
        return name, severity
    if PLACEHOLDER.search(value) or value.startswith(("/", "./", "../", "~/")) or value.isdigit():
        return None
    url = "://" in value
    random_like = len(value) >= 20 and _entropy(value) >= 4.0 and re.search(r"\d", value) \
        and re.search(r"[A-Za-z]", value) and not re.search(r"\s", value)
    if SECRET_NAME.search(key) and len(set(value)) >= 5 and (not url or "@" in value):
        return "credential", "high" if random_like else "medium"
    if random_like and not url and len(value) >= 24:
        return "high-entropy value", "low"
    return None


def _parse_env(text: str, file: str, findings: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    def add(rule: str, severity: str, message: str, fix: str, line: Optional[int], key: str = "") -> None:
        findings.append(_finding(rule, severity, message, fix, line, file=file, key=key or None))

    if text.startswith("\ufeff"):
        text = text[1:]
        add("ENV013", "low", "The file starts with a byte-order mark; some loaders make it part of the first key.",
            "Save the file as UTF-8 without BOM.", 1)
    if "\r\n" in text:
        add("ENV013", "low", "Windows (CRLF) line endings: some loaders keep the \\r in values.",
            "Convert the file to LF line endings.", None)
    lines = text.split("\n")
    entries: List[Dict[str, Any]] = []
    exports: List[int] = []
    index = 0
    while index < len(lines) and len(entries) < 3000:
        number, raw = index + 1, lines[index].rstrip("\r")
        index += 1
        stripped = raw.strip()
        if not stripped or stripped.startswith("#"):
            continue
        if len(raw) > 20_000:
            add("ENV009", "medium", "Line is too long to check.", "Split or shorten it.", number)
            continue
        eq = raw.find("=")
        if eq < 0:
            if re.match(r"^\s*export\s+[A-Za-z_]\w*\s*$", raw):
                add("ENV009", "low", "`export NAME` without a value works only when a shell sources the file.",
                    "Write NAME=value.", number)
            elif re.match(r"^\s*(export\s+)?[A-Za-z_][\w.-]*\s*:(\s|$)", raw):
                add("ENV009", "high", "`NAME: value` is YAML style; only Node's dotenv accepts it.",
                    "Write NAME=value.", number)
            else:
                add("ENV009", "high", "The line is not NAME=value (or a # comment).",
                    "Fix or comment out the line.", number)
            continue
        left, right = raw[:eq], raw[eq + 1:]
        key = left.strip()
        export = bool(re.match(r"export[ \t]+\S", key))
        if export:
            key = key[6:].strip()
            exports.append(number)
        if not key:
            add("ENV005", "high", "There is no variable name before '='.", "Write NAME=value.", number)
            continue
        if not KEY_NAME.match(key):
            why = "contains whitespace" if re.search(r"\s", key) else "starts with a digit" if key[0].isdigit() \
                else "contains characters other than letters, digits and _"
            add("ENV005", "high", f"'{clip(key, 60)}' is not a valid variable name: it {why}.",
                "Use UPPER_SNAKE_CASE: letters, digits and underscores, not starting with a digit.", number, key)
        if left != left.rstrip() or right != right.lstrip(" \t"):
            add("ENV001", "medium", f"Spaces around '=' for {key}: `source .env` and `docker --env-file` break or "
                "keep the spaces.", f"Write {key}=value with no spaces around '='.", number, key)
        rest = right.lstrip(" \t")
        quote = rest[:1] if rest[:1] in QUOTES else None
        if quote:
            close = _close_quote(rest, quote, 1)
            if close is not None:
                value = rest[1:close]
                tail = rest[close + 1:].strip()
                if tail and not tail.startswith("#"):
                    add("ENV007", "medium", f"Text after the closing quote of {key} is dropped or breaks parsing.",
                        "Put the whole value inside the quotes.", number, key)
            else:
                parts, end = [rest[1:]], None
                for ahead in range(index, min(len(lines), index + 500)):
                    position = _close_quote(lines[ahead].rstrip("\r"), quote, 0)
                    if position is None and NEW_ASSIGNMENT.match(lines[ahead]):
                        break  # the next variable starts: the quote was left open
                    parts.append(lines[ahead].rstrip("\r")[:position] if position is not None else lines[ahead])
                    if position is not None:
                        end = ahead
                        break
                if end is None:
                    add("ENV007", "high", f"The {quote} quote of {key} is never closed.", "Close the quote.",
                        number, key)
                    value = rest[1:]
                else:
                    add("ENV007", "info", f"{key} is a multi-line value (lines {number}–{end + 1}); python-dotenv and "
                        "Node dotenv accept it, `docker --env-file` does not.", "Use \\n escapes inside double "
                        "quotes if the file must work everywhere.", number, key)
                    value, index = "\n".join(parts), end + 1
        else:
            value = rest
            comment = re.search(r"(^|[ \t])#", value)
            if comment:
                add("ENV003", "low", f"Inline comment after {key}: Compose and python-dotenv drop it, "
                    "`docker --env-file` keeps it in the value.", "Move the comment to its own line.", number, key)
                value = value[:comment.start()]
            elif "#" in value:
                add("ENV003", "medium", f"The unquoted value of {key} contains '#'; Node dotenv cuts the value "
                    "there.", f"Quote it: {key}=\"...\" (single quotes if it also contains $).", number, key)
            elif value != value.rstrip():
                add("ENV013", "low", f"Trailing whitespace after {key}; some loaders keep it in the value.",
                    "Remove the trailing spaces.", number, key)
            value = value.strip()
            if re.search(r"\s", value):
                add("ENV002", "medium", f"The unquoted value of {key} contains spaces; `source .env` runs the rest "
                    "as a command.", f"Quote it: {key}=\"...\".", number, key)
        refs = re.findall(r"\$\{?([A-Za-z_][A-Za-z0-9_]*)", value.replace("$$", "")) if quote != "'" else []
        entries.append({"key": key, "value": value, "line": number, "quote": quote, "refs": refs})
    if exports:
        add("ENV006", "info", f"{len(exports)} line(s) use the `export` prefix: fine for `source` and dotenv "
            "libraries, but `docker --env-file` does not accept it.", "Drop `export` unless a shell sources the "
            "file.", exports[0])
    return entries


class Env_File_Checker_Tool(BaseTool):
    tool_category = "Security"
    load_with_all = False

    def __init__(self) -> None:
        super().__init__(
            tool_name="Env_File_Checker_Tool",
            tool_description="Checks a pasted .env file offline, optionally against its .env.example: missing and "
                             "extra keys, syntax problems (spaces around '=', unquoted spaces or '#', duplicate or "
                             "invalid keys, unmatched quotes, `export`), empty values, and values that look like real "
                             "secrets (known token formats plus an entropy check). It never returns values: secrets "
                             "are shown masked. Gives .gitignore and secret-manager advice.",
            tool_version="1.0.0",
            input_types={
                "env": "str - The .env text (NAME=value lines).",
                "example": "str - Optional .env.example text to compare keys with (default '').",
            },
            output_type="dict - {'variables', 'keys', 'missing_keys', 'extra_keys', 'summary', 'findings': [{'rule', "
                        "'severity', 'line', 'file', 'key', 'message', 'fix'}], 'advice': [...]}; {'error': ...}.",
            demo_commands=[
                {"command": 'execution = tool.execute(env="DB_HOST = localhost\\nAPI_KEY=ghp_xxx\\nDEBUG=true\\n'
                            'DEBUG=false")',
                 "description": "Check syntax, duplicates and secrets of a .env file."},
                {"command": 'execution = tool.execute(env="PORT=3000\\nSECRET_KEY=\'s3cr3t-Value-91x\'", '
                            'example="PORT=\\nSECRET_KEY=\\nREDIS_URL=")',
                 "description": "Compare a .env with .env.example to find missing keys (REDIS_URL)."},
            ],
            user_metadata={
                "limitation": "Loaders differ (python-dotenv, Node dotenv, Docker, Compose, shells); rules flag what "
                              "is not portable. Secret detection is heuristic: it can miss custom tokens and flag "
                              "random non-secret ids.",
                "best_practice": "Pass the .env.example too, to catch missing keys. Values are masked in the result, "
                                 "but avoid pasting production secrets anywhere; rotate any that were shared.",
            },
        )

    def execute(self, env: str = "", example: str = "") -> Dict[str, Any]:
        text, offset = _as_text(env, env=True)
        example_text, example_offset = _as_text(example, env=True)
        if not text.strip():
            return error_result("Give the .env text in `env` (NAME=value lines); `example` is optional.")
        if len(text) > 200_000 or len(example_text) > 200_000:
            return error_result("The .env text is longer than 200,000 characters; paste one file.")
        findings: List[Dict[str, Any]] = []
        entries = _parse_env(text, "env", findings)
        keys = list(dict.fromkeys(entry["key"] for entry in entries))
        first: Dict[str, int] = {}
        secrets = 0
        for entry in entries:
            key, value, line = entry["key"], entry["value"], entry["line"]
            if key in first:
                findings.append(_finding("ENV004", "medium", f"{key} is set again (first on line {first[key]}); "
                                         "which value wins depends on the loader.", "Keep one definition.", line,
                                         file="env", key=key))
            first.setdefault(key, line)
            if value == "" and entry["quote"] is None:
                findings.append(_finding("ENV008", "low", f"{key} is empty: most loaders set an empty string, not "
                                         "'unset'.", f"Fill it in, or remove {key} to leave it unset.", line,
                                         file="env", key=key))
            unknown = [ref for ref in entry["refs"] if ref not in first and ref not in keys]
            if unknown:
                findings.append(_finding("ENV014", "low", f"The value of {key} contains ${unknown[0]}, which Compose "
                                         "and shells expand (to '' if unset).", "If the $ is literal (e.g. in a "
                                         "password), use single quotes; in Compose write $$.", line, file="env",
                                         key=key))
            kind = _secret_kind(key, value)
            if kind:
                secrets += 1
                findings.append(_finding("ENV010", kind[1], f"{key} holds what looks like a real {kind[0]} "
                                         f"({_mask(value)}, {len(value)} chars). Fine in a local, git-ignored .env; "
                                         "never commit or share it.", "Keep .env in .gitignore, load production "
                                         "secrets from a secret manager, and rotate this value if the file was ever "
                                         "committed or shared.", line, file="env", key=key))
        lowercase = [k for k in keys if KEY_NAME.match(k) and k != k.upper()]
        if lowercase:
            findings.append(_finding("ENV005", "info", f"Lower-case names ({', '.join(lowercase[:6])}): the "
                                     "convention is UPPER_SNAKE_CASE, and names are case-sensitive on Linux.",
                                     "Rename them in upper case (and in the code that reads them).",
                                     first[lowercase[0]], file="env"))
        result: Dict[str, Any] = {"variables": len(keys), "keys": keys[:80], "compared_with_example": False}
        if example_text.strip():
            example_findings: List[Dict[str, Any]] = []
            example_entries = _parse_env(example_text, "example", example_findings)
            for item in example_findings:
                if example_offset and item.get("line"):
                    item["line"] += example_offset - offset  # _finish adds the env offset to every line
            findings.extend(example_findings)
            example_keys = {e["key"]: e for e in example_entries}
            missing = [k for k in example_keys if k not in first]
            extra = [k for k in keys if k not in example_keys]
            for key in missing:
                findings.append(_finding("ENV011", "medium", f"{key} is in .env.example but not in .env; the app may "
                                         "fail or fall back to a default.", f"Add {key}=... to .env.",
                                         example_keys[key]["line"] + example_offset - offset, file="example", key=key))
            for key in extra:
                findings.append(_finding("ENV012", "low", f"{key} is not in .env.example, so others will not know "
                                         "it is needed.", f"Add {key}= with a placeholder to .env.example, or drop "
                                         "it if unused.", first[key], file="env", key=key))
            for entry in example_entries:
                kind = _secret_kind(entry["key"], entry["value"])
                if kind and kind[1] != "low":
                    findings.append(_finding("ENV015", "critical" if kind[1] == "critical" else "high",
                                             f"The example file has a real-looking {kind[0]} for {entry['key']} "
                                             f"({_mask(entry['value'])}); example files are committed and shared.",
                                             f"Replace it with a placeholder ({entry['key']}=) and rotate the value.",
                                             entry["line"] + example_offset - offset, file="example",
                                             key=entry["key"]))
                    secrets += 1
            result.update(compared_with_example=True, missing_keys=missing[:60], extra_keys=extra[:60])
        advice = ["Keep .env out of version control: add `.env` and `.env.*` to .gitignore with `!.env.example`, "
                  "and check `git log --all -- .env` to be sure it was never committed.",
                  "Commit a .env.example listing every key with placeholder values only.",
                  "In production, inject secrets from a secret manager (AWS Secrets Manager, Google Secret Manager, "
                  "Azure Key Vault, Vault, Doppler, 1Password) or the platform's encrypted settings, not a .env file."]
        if secrets:
            advice.append("Rotate any secret that was ever committed or shared: deleting it from the file does not "
                          "remove it from git history or chat logs.")
        if not example_text.strip():
            advice.append("Pass the .env.example text as `example` to find missing and extra keys.")
        result.update(summary={}, findings=[], advice=advice,
                      note="Values are never returned; secret-looking values are masked.")
        return _finish(result, findings, offset, ("findings", "keys"))
