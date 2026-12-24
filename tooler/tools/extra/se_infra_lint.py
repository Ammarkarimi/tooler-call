"""Linters for container and cluster configuration: Dockerfiles, Kubernetes manifests and Docker Compose files.

Pure local analysis: no network, Docker, kubectl or API key is needed. The text is parsed here (Dockerfile line
continuations, parser directives, heredocs and multi-stage builds; YAML with PyYAML's safe loader, keeping line
numbers) and checked against built-in rules modeled on hadolint, Docker's build checks, the Kubernetes Pod Security
Standards and the Compose specification. Every finding has a rule id, a severity (high, medium, low, info), a line
number where one can be found, a message and a concrete fix.

Limits: at most 300,000 characters of input; values set at build or deploy time (build args without defaults,
``${VAR}`` interpolation, Helm templates) are not resolved, and what a base image sets (USER, HEALTHCHECK) is unknown.
"""

from __future__ import annotations

import bisect
import difflib
import json
import re
import shlex
from typing import Any, Dict, List, Optional, Set, Tuple

import yaml

from ..base import BaseTool
from ._common import ToolError, clip, error_result

SEVERITIES = ("high", "medium", "low", "info")
_RANK = {s: i for i, s in enumerate(SEVERITIES)}
MAX_INPUT_CHARS = 300_000
OUTPUT_BUDGET = 7200
SOURCE = "Local rule-based linter (no network)"

# --------------------------------------------------------------------------- #
# Shared helpers
# --------------------------------------------------------------------------- #
_SECRET_WORDS = re.compile(r"PASSWORD|PASSWD|PASSPHRASE|SECRET|TOKEN|API_?KEY|PRIVATE_?KEY|ACCESS_?KEY|AUTH_?KEY|"
                           r"CREDENTIAL|_PWD$|_PASS$")
_NOT_SECRET = re.compile(r"_(?:FILE|PATH|DIR|LENGTH|LEN|TTL|TIMEOUT|EXPIRY|EXPIRES|EXPIRATION|LIFETIME|ENABLED|URL|"
                         r"URI|ENDPOINT|HOST|PORT|HEADER|NAME|TYPE|ALGORITHM|MODE|METHOD|FORMAT|ID|USER|USERNAME|"
                         r"ISSUER|AUDIENCE|POLICY|PROVIDER|SIZE|COUNT|LIMIT|PARALLELISM)$")
_TOKEN_PATTERNS = [
    ("an AWS access key", re.compile(r"\b(?:AKIA|ASIA)[0-9A-Z]{16}\b")),
    ("a GitHub token", re.compile(r"\b(?:gh[pousr]_[A-Za-z0-9]{30,}|github_pat_[A-Za-z0-9_]{22,})")),
    ("a GitLab token", re.compile(r"\bglpat-[A-Za-z0-9_-]{20,}")),
    ("a Slack token", re.compile(r"\bxox[abprs]-[A-Za-z0-9-]{10,}")),
    ("a Stripe live key", re.compile(r"\b[sr]k_live_[A-Za-z0-9]{16,}")),
    ("an API key (sk-...)", re.compile(r"\bsk-(?:ant-|proj-)?[A-Za-z0-9_-]{20,}")),
    ("a Google API key", re.compile(r"\bAIza[0-9A-Za-z_-]{35}")),
    ("an npm token", re.compile(r"\bnpm_[A-Za-z0-9]{36}")),
    ("a private key", re.compile(r"-----BEGIN (?:[A-Z]+ )?PRIVATE KEY-----")),
    ("a password in a URL", re.compile(r"\b[a-z][a-z0-9+.-]*://[^/\s:@'\"$]+:[^/\s@'\"$]{3,}@")),
]
_HARMLESS = {"", "yes", "no", "true", "false", "on", "off", "0", "1", "null", "none", "required", "optional"}
_VAR_REF = re.compile(r"\$(?:\{([A-Za-z_][A-Za-z0-9_]*)(?:(:?[-+?])([^}]*))?\}|([A-Za-z_][A-Za-z0-9_]*))")
_ONLY_REF = re.compile(r"^\s*\$(?:\{[^}]*\}|\([^)]*\)|[A-Za-z_][A-Za-z0-9_]*)\s*$")


def secret_name(name: Any) -> bool:
    upper = re.sub(r"[^A-Z0-9]+", "_", str(name).upper())
    return bool(_SECRET_WORDS.search(upper)) and not _NOT_SECRET.search(upper) and upper not in ("PWD", "OLDPWD")


def token_kind(value: Any) -> Optional[str]:
    text = str(value)[:4096]
    for label, pattern in _TOKEN_PATTERNS:
        if pattern.search(text):
            return label
    return None


def mask(value: Any) -> str:
    text = str(value)
    return (text[:3] + "…" if len(text) > 6 else "***") + f"({len(text)} chars)"


def substitute(text: str, variables: Dict[str, str]) -> Tuple[str, bool]:
    """Expand $VAR / ${VAR} / ${VAR:-default} with ``variables``; also says whether something stayed unknown."""
    unknown = False

    def repl(m: "re.Match[str]") -> str:
        nonlocal unknown
        name, op, arg = m.group(1) or m.group(4), m.group(2), m.group(3) or ""
        value = variables.get(name)
        if op in (":-", "-"):
            return arg if value is None or (op == ":-" and value == "") else value
        if op in (":+", "+"):
            return arg if value else ""
        if value is None:
            unknown = True
            return ""
        return value

    return _VAR_REF.sub(repl, (text or "").replace("$$", "\x00")).replace("\x00", "$"), unknown


def split_image(ref: str) -> Tuple[str, Optional[str], Optional[str]]:
    """(name, tag, digest) of an image reference such as ``registry:5000/app:1.2@sha256:...``."""
    ref, _, digest = ref.strip().partition("@")
    last = ref.rsplit("/", 1)[-1]
    tag = last.rsplit(":", 1)[1] if ":" in last else None
    if tag is not None:
        ref = ref[: -len(tag) - 1]
    return ref, tag, digest or None


def image_problem(image: str) -> Optional[str]:
    """'untagged' or 'latest' for a mutable image reference, else None."""
    _, tag, digest = split_image(image)
    if digest:
        return None
    if not tag:
        return "untagged"
    return "latest" if tag.lower() == "latest" else None


def prepare_text(value: Any, yaml_input: bool) -> str:
    if value is None:
        return ""
    if isinstance(value, bytes):
        value = value.decode("utf-8", "replace")
    if isinstance(value, (dict, list)) and yaml_input:
        value = yaml.safe_dump(value, sort_keys=False)
    elif isinstance(value, list):
        value = "\n".join(str(v) for v in value)
    text = str(value).replace("\ufeff", "").replace("\r\n", "\n").replace("\r", "\n")
    if "\n" not in text.strip() and text.count("\\n") >= 2:
        text = text.replace("\\n", "\n").replace("\\t", "\t")
    stripped = text.strip()
    if stripped.startswith("```"):
        lines = stripped.split("\n")[1:]
        if lines and lines[-1].strip().startswith("```"):
            lines = lines[:-1]
        text = "\n".join(lines)
    return text


def coerce_rules(value: Any) -> Set[str]:
    if not value:
        return set()
    items = value if isinstance(value, (list, tuple, set)) else re.split(r"[\s,;]+", str(value))
    return {str(item).strip().upper() for item in items if str(item).strip()}


class Findings:
    def __init__(self, catalog: Dict[str, str]) -> None:
        self.catalog = catalog
        self.items: List[Dict[str, Any]] = []

    def add(self, rule: str, line: Optional[int], message: str, fix: str, severity: Optional[str] = None,
            **context: Any) -> None:
        if len(self.items) >= 3000:
            return
        finding: Dict[str, Any] = {"rule": rule, "severity": severity or self.catalog[rule], "line": line}
        finding.update({k: v for k, v in context.items() if v is not None})
        finding["message"] = message
        finding["fix"] = fix
        self.items.append(finding)


def report(findings: Findings, min_severity: Any, ignore_rules: Any, max_findings: Any,
           context: Dict[str, Any]) -> Dict[str, Any]:
    """Filter, rank (most severe first, then by line) and fit the findings into the output budget."""
    floor = _RANK.get(str(min_severity or "info").strip().lower(), 3)
    ignore = coerce_rules(ignore_rules)
    try:
        limit = max(1, min(int(max_findings or 60), 200))
    except (TypeError, ValueError):
        limit = 60
    kept = [f for f in findings.items if f["rule"] not in ignore and _RANK[f["severity"]] <= floor]
    kept.sort(key=lambda f: (_RANK[f["severity"]], f.get("line") or 0, f["rule"]))
    summary: Dict[str, int] = {s: sum(1 for f in kept if f["severity"] == s) for s in SEVERITIES}
    summary["total"] = len(kept)
    shown: List[Dict[str, Any]] = []
    size = len(json.dumps(context, default=str)) + 200
    for finding in kept:
        cost = len(json.dumps(finding)) + 2
        if len(shown) >= limit or size + cost > OUTPUT_BUDGET:
            break
        shown.append(finding)
        size += cost
    result: Dict[str, Any] = {"summary": summary, "findings": shown}
    if len(shown) < len(kept):
        result["omitted"] = len(kept) - len(shown)
        result["note"] = ("Only the most severe findings fit; the summary counts all. Re-run with min_severity or "
                          "ignore_rules to see the rest.")
    result.update(context)
    result["source"] = SOURCE
    return result


def load_yaml_documents(text: str, max_docs: int = 300) -> List[Tuple[Any, Dict[Tuple[Any, ...], int],
                                                                       Dict[Tuple[Any, ...], str]]]:
    """Each YAML document as (data, line of each key path, raw text of plain scalars containing ':')."""
    loader = yaml.SafeLoader(text)
    documents = []
    try:
        while loader.check_node() and len(documents) < max_docs:
            node = loader.get_node()
            data = loader.construct_document(node)
            lines: Dict[Tuple[Any, ...], int] = {(): node.start_mark.line + 1}
            raws: Dict[Tuple[Any, ...], str] = {}
            stack: List[Tuple[Any, Tuple[Any, ...]]] = [(node, ())]
            budget = 100_000
            while stack and budget > 0:  # a budget, not a visited set: aliases (and cycles) stay bounded
                current, path = stack.pop()
                budget -= 1
                if len(path) > 40:
                    continue
                if isinstance(current, yaml.MappingNode):
                    winners = {}  # after a merge (<<: *anchor) the service's own keys come last and win
                    for key, value in current.value:
                        if isinstance(key, yaml.ScalarNode):
                            winners[key.value] = (key, value)
                    for key, value in winners.values():
                        child = path + (key.value,)
                        lines[child] = key.start_mark.line + 1
                        stack.append((value, child))
                elif isinstance(current, yaml.SequenceNode):
                    for index, item in enumerate(current.value):
                        child = path + (index,)
                        lines.setdefault(child, item.start_mark.line + 1)
                        stack.append((item, child))
                elif isinstance(current, yaml.ScalarNode) and current.style is None and ":" in current.value:
                    raws[path] = current.value
            documents.append((data, lines, raws))
    except yaml.YAMLError as exc:
        mark = getattr(exc, "problem_mark", None)
        where = f" at line {mark.line + 1}" if mark is not None else ""
        hint = " It looks like a Helm template: render it first (helm template)." if "{{" in text else ""
        raise ToolError(f"Invalid YAML{where}: {getattr(exc, 'problem', None) or exc}.{hint}") from None
    except RecursionError:
        raise ToolError("The YAML is nested too deeply to check.") from None
    finally:
        loader.dispose()
    return documents


def line_of(lines: Dict[Tuple[Any, ...], int], *path: Any) -> Optional[int]:
    key = tuple(p if isinstance(p, int) else str(p) for p in path)
    while key:
        if key in lines:
            return lines[key]
        key = key[:-1]
    return lines.get(())


def _d(value: Any) -> Dict[str, Any]:
    return value if isinstance(value, dict) else {}


def _l(value: Any) -> List[Any]:
    return value if isinstance(value, list) else []


def _read_input(value: Any, yaml_input: bool, what: str, example: str) -> str:
    text = prepare_text(value, yaml_input)
    if not text.strip():
        raise ToolError(f"Give the {what} text, e.g. {example}.")
    if len(text) > MAX_INPUT_CHARS:
        raise ToolError(f"The {what} has {len(text):,} characters; at most {MAX_INPUT_CHARS:,} can be checked.")
    return text


def _bad_severity(min_severity: Any) -> Optional[Dict[str, Any]]:
    if min_severity and str(min_severity).strip().lower() not in _RANK:
        return error_result("min_severity must be one of high, medium, low, info.")
    return None


_SENSITIVE_PATHS = {
    "/var/run/docker.sock": ("high", "the Docker socket, which is root on the host"),
    "/run/docker.sock": ("high", "the Docker socket, which is root on the host"),
    "/run/containerd/containerd.sock": ("high", "the containerd socket, which is root on the host"),
    "/var/run/containerd/containerd.sock": ("high", "the containerd socket, which is root on the host"),
    "/var/run/crio/crio.sock": ("high", "the CRI-O socket, which is root on the host"),
    "/": ("high", "the whole host filesystem"), "/etc": ("high", "the host's /etc"),
    "/proc": ("high", "the host's /proc"), "/root": ("high", "root's home directory"),
    "/var/lib/docker": ("high", "Docker's data directory"), "/var/lib/kubelet": ("high", "the kubelet's data"),
    "/var/run": ("high", "/var/run (container runtime sockets)"), "/run": ("high", "/run (runtime sockets)"),
    "/boot": ("high", "the host's /boot"), "/sys": ("medium", "the host's /sys"), "/dev": ("medium", "host devices"),
    "/home": ("medium", "users' home directories"),
}
_CAPS_HIGH = {"ALL", "SYS_ADMIN", "SYS_MODULE", "SYS_PTRACE", "SYS_RAWIO", "DAC_READ_SEARCH", "BPF", "SYS_BOOT"}
_CAPS_MEDIUM = {"NET_ADMIN", "NET_RAW", "SYS_TIME", "SYS_CHROOT", "MKNOD", "SETFCAP", "PERFMON", "SYS_RESOURCE",
                "DAC_OVERRIDE", "LINUX_IMMUTABLE", "AUDIT_CONTROL", "MAC_ADMIN", "MAC_OVERRIDE"}


def cap_severity(cap: str) -> Tuple[str, str]:
    name = str(cap).upper().replace("CAP_", "", 1)
    return name, "high" if name in _CAPS_HIGH else "medium" if name in _CAPS_MEDIUM else "low"


def _norm_path(path: Any) -> str:
    text = re.sub(r"/+", "/", str(path or "").strip())
    return text.rstrip("/") or ("/" if text.startswith("/") else text)


# --------------------------------------------------------------------------- #
# Dockerfile
# --------------------------------------------------------------------------- #
DOCKERFILE_RULES = {
    "DF001": "medium", "DF002": "medium", "DF003": "high", "DF004": "high", "DF005": "medium", "DF006": "low",
    "DF007": "low", "DF008": "low", "DF009": "low", "DF010": "low", "DF011": "low", "DF012": "low",
    "DF013": "medium", "DF014": "high", "DF015": "high", "DF016": "medium", "DF017": "medium", "DF018": "medium",
    "DF019": "medium", "DF020": "low", "DF021": "low", "DF022": "medium", "DF023": "low", "DF024": "low",
    "DF025": "low", "DF026": "info", "DF027": "info", "DF028": "high", "DF029": "medium", "DF030": "medium",
    "DF031": "medium", "DF032": "low", "DF033": "high", "DF034": "high", "DF035": "low", "DF036": "info",
    "DF037": "medium", "DF038": "info", "DF039": "medium", "DF040": "low", "DF041": "info",
}
_INSTRUCTIONS = {"FROM", "RUN", "CMD", "LABEL", "MAINTAINER", "EXPOSE", "ENV", "ADD", "COPY", "ENTRYPOINT", "VOLUME",
                 "USER", "WORKDIR", "ARG", "ONBUILD", "STOPSIGNAL", "HEALTHCHECK", "SHELL"}
_DIRECTIVE = re.compile(r"^#\s*([A-Za-z][A-Za-z0-9_-]*)\s*=\s*(.*?)\s*$")
_FLAG = re.compile(r"--([A-Za-z][\w-]*)(?:=(\S*))?(?:\s+|$)")
_HEREDOC = re.compile(r"(?<!<)<<(?!<)(-?)\s*([\"']?)([A-Za-z_][A-Za-z0-9_]*)\2")
_SEP = re.compile(r"&&|\|\||;|\||\n")
_PIPE_TO_SHELL = re.compile(
    r"\b(?:curl|wget)\b[^|;&\n]*\|\s*(?:sudo\s+(?:-\S+\s+)*)?(?:/[\w/]*/)?"
    r"(?:(?:ba|z|da|k|fi|a)?sh|python[\d.]*|perl|ruby|node|php)\b"
    r"|\b(?:ba|z)?sh\s+(?:-c\s+)?[\"']?(?:\$\(|<\()\s*(?:curl|wget)\b|\bsource\s+<\(\s*(?:curl|wget)\b")
_SUDO = re.compile(r"(?:^|[;&|(\n])\s*sudo\s")
_CHMOD = re.compile(r"\bchmod\s+(?:-{1,2}[\w-]+\s+)*(?:[0-7]?7[0-7]7|[0-7]?666|a\+rwx|a\+w|o\+w|o\+rwx|ugo\+rwx)"
                    r"(?=\s|$)")
_CD = re.compile(r"(?:^|&&|\|\||;)\s*cd\s+\S")
_TLS_OFF = re.compile(r"\bcurl\b[^;&|\n]*\s(?:-[a-zA-Z]*k[a-zA-Z]*|--insecure)\b|--no-check-certificate|"
                      r"--trusted-host|strict-ssl\s+false|sslVerify\s+false|GIT_SSL_NO_VERIFY|"
                      r"NODE_TLS_REJECT_UNAUTHORIZED\s*=\s*['\"]?0|PYTHONHTTPSVERIFY\s*=\s*['\"]?0")
_INSTALL_DEPS = re.compile(
    r"\bnpm\s+(?:ci|install|i)\b|\byarn(?:\s+install)?(?:\s+--[\w-]+)*\s*(?:$|&&|;|\|\|)|\bpnpm\s+(?:install|i)\b|"
    r"\bpip[\d.]*\s+install\s+(?:\S+\s+)*(?:-r|--requirement)\b|\bpoetry\s+install|\bpipenv\s+install|\buv\s+sync|"
    r"\bbundle\s+install|\bcomposer\s+install|\bgo\s+mod\s+download|\bcargo\s+fetch|\bdotnet\s+restore|"
    r"\bmvn\b[^&;|\n]*dependency:", re.M)
_ARCHIVE = re.compile(r"\.(?:tar|tar\.gz|tgz|tar\.bz2|tbz2?|tar\.xz|txz|tar\.zst|tzst)$", re.I)
_SECRET_FILE = re.compile(r"(?:^|/)(?:id_(?:rsa|dsa|ecdsa|ed25519)|\.env|\.npmrc|\.pypirc|\.netrc|\.git-credentials|"
                          r"\.dockercfg|credentials(?:\.json)?|kubeconfig|[^/]*\.(?:pem|key|p12|pfx|jks))$|"
                          r"(?:^|/)\.(?:ssh|aws|kube|docker)(?:/|$)", re.I)


class _Instruction:
    __slots__ = ("word", "cmd", "body", "flags", "line", "starts", "nums")

    def __init__(self, word: str, body: str, flags: Dict[str, List[str]], starts: List[int], nums: List[int]):
        self.word, self.cmd, self.body, self.flags = word, word.upper(), body, flags
        self.starts, self.nums, self.line = starts, nums, nums[0]

    def line_at(self, offset: int) -> int:
        return self.nums[max(0, bisect.bisect_right(self.starts, offset) - 1)]


def parse_dockerfile(text: str) -> Tuple[Dict[str, str], List[_Instruction]]:
    lines = text.split("\n")
    directives: Dict[str, str] = {}
    for raw in lines:
        m = _DIRECTIVE.match(raw.strip())
        if not m or m.group(1).lower() not in ("syntax", "escape", "check") or m.group(1).lower() in directives:
            break
        directives[m.group(1).lower()] = m.group(2)
    escape = directives.get("escape", "\\") if directives.get("escape") in ("\\", "`") else "\\"
    out: List[_Instruction] = []
    i, n = 0, len(lines)
    while i < n:
        if not lines[i].strip() or lines[i].lstrip().startswith("#"):
            i += 1
            continue
        logical, starts, nums = "", [], []
        while True:
            stripped = lines[i].rstrip()
            cont = stripped.endswith(escape)
            starts.append(len(logical))
            nums.append(i + 1)
            logical += stripped[:-1] if cont else lines[i]
            i += 1
            if not cont:
                break
            while i < n and (not lines[i].strip() or lines[i].lstrip().startswith("#")):
                i += 1  # comments and blank lines inside a continuation are dropped
            if i >= n:
                break
        m = re.match(r"\s*(\S+)\s*", logical)
        word, offset = m.group(1), m.end()
        flags: Dict[str, List[str]] = {}
        if word.upper() in ("FROM", "RUN", "COPY", "ADD", "HEALTHCHECK"):
            while True:
                fm = _FLAG.match(logical, offset)
                if not fm:
                    break
                flags.setdefault(fm.group(1).lower(), []).append(fm.group(2) or "")
                offset = fm.end()
        if word.upper() in ("RUN", "COPY", "ADD"):
            for hm in list(_HEREDOC.finditer(logical, offset)):
                while i < n:
                    starts.append(len(logical) + 1)
                    nums.append(i + 1)
                    logical += "\n" + lines[i]
                    i += 1
                    end = lines[i - 1].lstrip("\t") if hm.group(1) else lines[i - 1]
                    if end.rstrip() == hm.group(3):
                        break
        out.append(_Instruction(word, logical[offset:], flags, [s - offset for s in starts], nums))
    return directives, out


def _exec_form(body: str) -> Tuple[Optional[List[str]], bool]:
    """(argv, malformed): argv for a valid JSON exec form; malformed when it starts with '[' but is not JSON."""
    text = body.strip()
    if not text.startswith("["):
        return None, False
    try:
        value = json.loads(text)
    except ValueError:
        return None, True
    if isinstance(value, list) and all(isinstance(v, str) for v in value):
        return value, False
    return None, True


def _segments(text: str) -> List[Tuple[int, str]]:
    out, pos = [], 0
    for m in _SEP.finditer(text):
        out.append((pos, text[pos:m.start()]))
        pos = m.end()
    out.append((pos, text[pos:]))
    return out


def _cache_mount(ins: _Instruction, *targets: str) -> bool:
    mounts = " ".join(ins.flags.get("mount", []))
    return "type=cache" in mounts and any(t in mounts for t in targets)


def _key_values(body: str, arg: bool = False) -> Tuple[List[Tuple[str, str]], bool]:
    """ENV/ARG pairs and whether the legacy 'ENV key value' form was used."""
    try:
        tokens = shlex.split(body, posix=True)
    except ValueError:
        tokens = body.split()
    if not tokens:
        return [], False
    if "=" not in tokens[0] and not arg:
        return [(tokens[0], body.strip()[len(tokens[0]):].strip())], len(tokens) > 1
    return [(t.split("=", 1)[0], t.split("=", 1)[1] if "=" in t else "") for t in tokens], False


class _Stage:
    def __init__(self, index: int, name: str, base: str, line: int):
        self.index, self.name, self.base, self.line = index, name, base, line
        self.user: Optional[Tuple[str, int]] = None
        self.healthcheck = False
        self.cmds: Dict[str, List[int]] = {"CMD": [], "ENTRYPOINT": []}
        self.whole_copy: Optional[int] = None
        self.installed = False
        self.envs: Set[str] = set()


def lint_dockerfile(text: str) -> Tuple[Findings, Dict[str, Any]]:
    directives, instructions = parse_dockerfile(text)
    f = Findings(DOCKERFILE_RULES)
    stages: List[_Stage] = []
    global_args: Dict[str, str] = {}
    recommends_off = bool(re.search(r"Install-Recommends\W+(?:false|0)\b", text, re.I))
    before_from_reported = False
    for ins in instructions:
        cmd, body = ins.cmd, ins.body
        if cmd not in _INSTRUCTIONS:
            guess = difflib.get_close_matches(cmd, sorted(_INSTRUCTIONS), 1)
            f.add("DF033", ins.line, f"Unknown instruction '{ins.word}': the build fails here.",
                  f"Use a valid instruction{f' (did you mean {guess[0]}?)' if guess else ''}.")
            continue
        stage = stages[-1] if stages else None
        if cmd in ("ENV", "ARG"):
            pairs, legacy = _key_values(body, arg=cmd == "ARG")
            if legacy and cmd == "ENV":
                f.add("DF041", ins.line, "Legacy 'ENV key value' form.", f"Write ENV {pairs[0][0]}=<value>.")
            for name, value in pairs:
                if stage is None and cmd == "ARG":
                    global_args[name] = value
                elif stage is not None:
                    stage.envs.add(name.upper())
                kind = token_kind(value) if value else None
                if (secret_name(name) and value.strip().lower() not in _HARMLESS) or kind:
                    what = f"{name}={mask(value)}" + (f" looks like {kind}" if kind else "")
                    if cmd == "ENV":
                        f.add("DF015", ins.line, f"Secret in ENV ({what}): it is stored in the image and visible "
                              "to anyone who can pull it (docker inspect / history).",
                              "Remove it; pass secrets at run time (env var, mounted file) or at build time with "
                              "RUN --mount=type=secret,id=...")
                    elif not secret_name(name) or value:
                        f.add("DF016", ins.line, f"Hard-coded secret default in ARG ({what}).",
                              "Drop the default and use RUN --mount=type=secret instead of a build arg.",
                              severity="high")
                elif secret_name(name) and cmd == "ARG":
                    f.add("DF016", ins.line, f"Build arg {name} looks like a secret: build args are recorded in the "
                          "image history and provenance.", "Use RUN --mount=type=secret,id=" + name.lower() +
                          " and read /run/secrets/" + name.lower() + " in that RUN.")
                if cmd == "ENV" and name.upper() == "DEBIAN_FRONTEND":
                    f.add("DF036", ins.line, "ENV DEBIAN_FRONTEND persists into the running container.",
                          "Use ARG DEBIAN_FRONTEND=noninteractive or set it inline: RUN DEBIAN_FRONTEND=... apt-get")
            if cmd == "ENV" and _TLS_OFF.search(body):
                f.add("DF029", ins.line, "TLS certificate verification is turned off.",
                      "Remove the setting; install the needed CA certificate instead.")
            continue
        if cmd == "FROM":
            tokens = body.split()
            raw_image = tokens[0] if tokens else ""
            name = tokens[2] if len(tokens) >= 3 and tokens[1].lower() == "as" else ""
            image, unknown = substitute(raw_image, global_args)
            if name and any(s.name.lower() == name.lower() for s in stages):
                f.add("DF039", ins.line, f"Duplicate stage name '{name}'.", "Give every stage a unique AS name.")
            stages.append(_Stage(len(stages), name, image, ins.line))
            known = {s.name.lower() for s in stages[:-1] if s.name}
            if not raw_image or image.lower() == "scratch" or image.lower() in known:
                continue
            if unknown or not image:
                f.add("DF038", ins.line, f"Base image '{raw_image}' comes from a build arg without a default, so "
                      "its tag cannot be checked.", "Give the ARG a pinned default, e.g. ARG BASE=python:3.12-slim.")
                continue
            problem = image_problem(image)
            if problem == "untagged":
                f.add("DF001", ins.line, f"Base image '{image}' has no tag, so it means :latest and changes "
                      "without notice.", f"Pin a version, e.g. FROM {image}:<version> (ideally @sha256:<digest>).")
            elif problem == "latest":
                f.add("DF002", ins.line, f"Base image '{image}' uses :latest: builds are not reproducible.",
                      "Pin a specific version tag, ideally with @sha256:<digest>.")
            continue
        if stage is None:
            if not before_from_reported:
                f.add("DF034", ins.line, f"{cmd} before the first FROM: only ARG may come before FROM.",
                      "Start the Dockerfile with FROM <image>:<tag>.")
                before_from_reported = True
            continue
        if cmd == "RUN":
            _lint_run(ins, stage, f, recommends_off)
        elif cmd in ("COPY", "ADD"):
            _lint_copy(ins, stage, stages, f)
        elif cmd == "USER":
            stage.user = (body.strip(), ins.line)
        elif cmd == "HEALTHCHECK":
            stage.healthcheck = True
        elif cmd in ("CMD", "ENTRYPOINT"):
            stage.cmds[cmd].append(ins.line)
            if len(stage.cmds[cmd]) == 2:
                f.add("DF020", ins.line, f"More than one {cmd} in this stage: only the last one takes effect.",
                      f"Keep a single {cmd}.")
            argv, malformed = _exec_form(body)
            if malformed:
                f.add("DF022", ins.line, f"{cmd} looks like exec form but is not valid JSON (single quotes?), so "
                      "Docker runs it as a shell string.", f'Use double quotes: {cmd} ["executable", "arg"].')
            elif argv is None and body.strip():
                f.add("DF021", ins.line, f"Shell-form {cmd}: /bin/sh becomes PID 1 and does not forward SIGTERM, "
                      "so the app cannot shut down gracefully.",
                      f'Use exec form: {cmd} {json.dumps(body.strip().split()[:4])}',
                      severity="medium" if cmd == "ENTRYPOINT" else "low")
        elif cmd == "WORKDIR":
            path = body.strip().strip("\"'")
            if path and not path.startswith(("/", "$")) and not re.match(r"^[A-Za-z]:[\\/]", path):
                f.add("DF023", ins.line, f"Relative WORKDIR '{path}' depends on the previous WORKDIR.",
                      f"Use an absolute path, e.g. WORKDIR /{path.lstrip('./')}.")
        elif cmd == "EXPOSE":
            for token in body.split():
                port = token.split("/", 1)[0]
                if "$" in port:
                    continue
                numbers = [int(p) for p in port.split("-") if p.isdigit()]
                if not numbers or any(p < 1 or p > 65535 for p in numbers):
                    f.add("DF040", ins.line, f"EXPOSE {token} is not a valid port.", "Use a port from 1 to 65535.")
                elif 22 in numbers and len(numbers) == 1:
                    f.add("DF017", ins.line, "EXPOSE 22: running SSH in a container widens the attack surface.",
                          "Remove sshd; use docker exec / kubectl exec for access.")
        elif cmd == "MAINTAINER":
            f.add("DF027", ins.line, "MAINTAINER is deprecated.",
                  f'Use LABEL org.opencontainers.image.authors="{body.strip()}".')
    if not stages:
        f.add("DF034", 1, "No FROM instruction: this is not a buildable Dockerfile.", "Add FROM <image>:<tag>.")
        return f, {"stages": [], "instructions": len(instructions)}
    final = stages[-1]
    chain, seen = [final], {final.index}
    while True:  # a final stage FROM an earlier stage inherits its USER and HEALTHCHECK
        base = chain[-1].base.lower()
        parent = next((s for s in stages[: chain[-1].index] if (s.name and s.name.lower() == base)
                       or str(s.index) == base), None)
        if parent is None or parent.index in seen:
            break
        chain.append(parent)
        seen.add(parent.index)
    user = next((s.user for s in chain if s.user), None)
    if user is None:
        f.add("DF003", final.line, "The final stage sets no USER, so the container runs as root unless the base "
              "image sets a non-root user.", "Add a user and switch to it: RUN useradd -r -u 10001 app && "
              "... then USER 10001 (before CMD).")
    elif re.match(r"^(?:root|0)(?::|$)", user[0]):
        f.add("DF004", user[1], f"The final stage runs as {user[0]}.", "Switch to a non-root user (USER 10001) "
              "after the steps that need root.")
    if not any(s.healthcheck for s in chain):
        f.add("DF026", final.line, "No HEALTHCHECK in the final stage (Docker cannot tell a hung app from a healthy "
              "one; Kubernetes ignores it and uses probes).",
              "Add e.g. HEALTHCHECK CMD curl -fsS http://localhost:8080/health || exit 1")
    context = {"stages": [{"index": s.index, "name": s.name or None, "base": s.base, "line": s.line}
                          for s in stages[:20]], "instructions": len(instructions)}
    if directives:
        context["directives"] = directives
    return f, context


def _lint_run(ins: _Instruction, stage: _Stage, f: Findings, recommends_off: bool) -> None:
    argv, _ = _exec_form(ins.body)
    text = " ".join(argv) if argv is not None else ins.body

    def at(offset: int) -> int:
        return ins.line if argv is not None else ins.line_at(offset)

    if "insecure" in ins.flags.get("security", []):
        f.add("DF037", ins.line, "RUN --security=insecure runs this step without the build sandbox.",
              "Remove the flag; do the privileged work outside the image build.")
    for m in _PIPE_TO_SHELL.finditer(text):
        f.add("DF014", at(m.start()), "A remote script is piped into an interpreter: whatever the server sends runs "
              "unverified.", "Download to a file, verify its checksum (sha256sum -c) or signature, then run it.")
        break
    for rule, pattern, message, fix in (
            ("DF018", _SUDO, "sudo in RUN: build steps already run as the current USER and sudo adds a setuid "
             "binary.", "Remove sudo; put root steps before USER, or switch with USER root ... USER app."),
            ("DF019", _CHMOD, "World-writable permissions (777/666/o+w).",
             "Grant only what is needed, e.g. chown app:app <dir> && chmod 750 <dir>."),
            ("DF024", _CD, "cd in RUN: the directory change is easy to lose and hard to read.",
             "Use WORKDIR /path before the RUN."),
            ("DF029", _TLS_OFF, "TLS certificate verification is turned off.",
             "Remove the insecure flag; install the needed CA certificate instead.")):
        m = pattern.search(text)
        if m:
            f.add(rule, at(m.end() - 1), message, fix)
    kind = token_kind(text)
    if kind:
        f.add("DF028", ins.line, f"RUN contains what looks like {kind}; it stays in the image layer history.",
              "Remove it and use RUN --mount=type=secret,id=... to read it at build time.")
    if _INSTALL_DEPS.search(text):
        if stage.whole_copy is not None and not stage.installed:
            f.add("DF025", ins.line, f"Dependencies are installed after COPY of the whole build context (line "
                  f"{stage.whole_copy}): any source change re-installs everything.",
                  "COPY only the manifests first (e.g. package*.json, requirements.txt), install, then COPY . .")
            stage.installed = True
        elif stage.whole_copy is None:
            stage.installed = True
    apt_lists_clean = bool(re.search(r"\brm\s+[^;&|\n]*/var/lib/apt/lists", text)) or \
        _cache_mount(ins, "/var/lib/apt", "/var/cache/apt")
    saw_update = saw_install = False
    for start, seg in _segments(text):
        tokens = seg.split()
        if not tokens:
            continue
        line = at(start)
        names = [t.rsplit("/", 1)[-1] for t in tokens]
        if "apt-get" in names:
            rest = tokens[names.index("apt-get") + 1:]
            sub = next((t for t in rest if not t.startswith("-") and "::" not in t and "=" not in t), "")
            saw_update |= sub == "update"
            if sub in ("upgrade", "dist-upgrade", "full-upgrade"):
                f.add("DF008", line, f"apt-get {sub} in the image makes builds unreproducible.",
                      "Use a newer, pinned base image instead of upgrading packages in the build.")
            if sub == "install":
                saw_install = True
                flags = " ".join(t for t in rest if t.startswith("-") or "::" in t)
                if not re.search(r"(?:^|\s)(?:-[a-z]*y[a-z]*|-[a-z]*q[a-z]*q[a-z]*|--yes|--assume-yes)(?:\s|$)|"
                                 r"Assume-Yes=(?:true|1)", flags, re.I):
                    f.add("DF005", line, "apt-get install without -y waits for confirmation and fails the build.",
                          "Use apt-get install -y --no-install-recommends <packages>.")
                if not recommends_off and "--no-install-recommends" not in flags and \
                        not re.search(r"Install-Recommends=(?:false|0)", flags, re.I):
                    f.add("DF006", line, "apt-get install without --no-install-recommends pulls extra packages.",
                          "Add --no-install-recommends.")
                if not apt_lists_clean:
                    f.add("DF007", line, "The apt package lists are not removed in the same RUN, which adds tens of "
                          "MB to the layer.", "End the RUN with: && rm -rf /var/lib/apt/lists/*")
        elif names[0] == "apt" and len(tokens) > 1 and tokens[1] in ("install", "update", "upgrade", "remove"):
            f.add("DF035", line, "apt is meant for interactive use and has no stable CLI for scripts.",
                  f"Use apt-get {tokens[1]} instead.")
        if "apk" in names and "add" in tokens[names.index("apk"):] and "--no-cache" not in tokens and \
                not _cache_mount(ins, "/var/cache/apk") and "/var/cache/apk" not in text:
            f.add("DF010", line, "apk add without --no-cache leaves the package index in the layer.",
                  "Use apk add --no-cache <packages>.")
        pm = next((p for p in ("yum", "dnf", "tdnf", "zypper") if p in names), None)
        if pm and any(t in ("install", "in") for t in tokens[names.index(pm):]):
            if not any(t in ("-y", "--assumeyes", "-n", "--non-interactive") or re.fullmatch(r"-[a-z]*y[a-z]*", t)
                       for t in tokens):
                f.add("DF031", line, f"{pm} install without -y waits for confirmation and fails the build.",
                      f"Use {pm} install -y <packages>.")
            if not re.search(rf"\b{pm}\s+clean\b|/var/cache/{pm}", text) and not _cache_mount(ins, "/var/cache"):
                f.add("DF032", line, f"The {pm} cache is not cleaned in the same RUN.",
                      f"End the RUN with: && {pm} clean all")
        pip = re.search(r"(?:^|\s)(?:\S*/)?(?:python[\d.]*\s+-m\s+)?pip[\d.]*\s+install\b", seg)
        if pip and not re.search(r"\buv\s*$", seg[:pip.start() + 1]) and "--no-cache-dir" not in seg and \
                "PIP_NO_CACHE_DIR" not in stage.envs and not _cache_mount(ins, ".cache"):
            f.add("DF011", line, "pip install without --no-cache-dir keeps pip's download cache in the layer.",
                  "Use pip install --no-cache-dir ... (or ENV PIP_NO_CACHE_DIR=1).")
    if saw_update and not saw_install:
        f.add("DF009", ins.line, "apt-get update without an install in the same RUN: later installs can use a "
              "stale cached index.", "Combine them: RUN apt-get update && apt-get install -y ... && rm -rf "
              "/var/lib/apt/lists/*")


def _lint_copy(ins: _Instruction, stage: _Stage, stages: List[_Stage], f: Findings) -> None:
    cmd = ins.cmd
    if _HEREDOC.search(ins.body):
        return
    argv, _ = _exec_form(ins.body)
    try:
        parts = argv if argv is not None else shlex.split(ins.body)
    except ValueError:
        parts = ins.body.split()
    sources = parts[:-1]
    source_from = (ins.flags.get("from") or [""])[0]
    if source_from:
        if source_from.isdigit() and int(source_from) >= stage.index:
            f.add("DF039", ins.line, f"COPY --from={source_from} refers to this or a later stage.",
                  "Refer to an earlier stage by its AS name.")
        elif stage.name and source_from.lower() == stage.name.lower():
            f.add("DF039", ins.line, f"COPY --from={source_from} refers to its own stage.",
                  "Copy from an earlier stage.")
        return
    if any(src in (".", "./", "./.", "*") for src in sources) and stage.whole_copy is None:
        stage.whole_copy = ins.line
    secret = next((s for s in sources if _SECRET_FILE.search(s.rstrip("/"))), None)
    if secret:
        f.add("DF030", ins.line, f"{cmd} copies '{secret}', which looks like a credential file, into the image.",
              "Keep credentials out of the image (.dockerignore them); use RUN --mount=type=secret at build time "
              "or mount them at run time.")
    if cmd == "ADD":
        remote = [s for s in sources if re.match(r"^(?:https?|git)://|^git@", s)]
        local = [s for s in sources if s not in remote and not _ARCHIVE.search(s)]
        if remote and not ins.flags.get("checksum"):
            f.add("DF013", ins.line, f"ADD downloads {remote[0]} without verifying it.",
                  "Use ADD --checksum=sha256:<hash> <url>, or RUN curl -fsSLo file <url> && echo '<sha256>  file' "
                  "| sha256sum -c -")
        if local:
            f.add("DF012", ins.line, "ADD used for local files: ADD also unpacks archives and fetches URLs, which "
                  "makes intent unclear.", "Use COPY " + " ".join(parts[-2:] if len(parts) >= 2 else parts) + ".")


# --------------------------------------------------------------------------- #
# Kubernetes
# --------------------------------------------------------------------------- #
K8S_RULES = {
    "K8S001": "high", "K8S002": "medium", "K8S003": "medium", "K8S004": "high", "K8S005": "low", "K8S006": "high",
    "K8S007": "low", "K8S008": "high", "K8S009": "high", "K8S010": "high", "K8S011": "high", "K8S012": "medium",
    "K8S013": "medium", "K8S014": "medium", "K8S015": "medium", "K8S016": "low", "K8S017": "low", "K8S018": "high",
    "K8S019": "low", "K8S020": "low", "K8S021": "info", "K8S022": "high", "K8S023": "low", "K8S024": "medium",
    "K8S025": "medium", "K8S026": "high", "K8S027": "medium",
}
_POD_SPEC = {"Pod": ("spec",), "CronJob": ("spec", "jobTemplate", "spec", "template", "spec"),
             "PodTemplate": ("template", "spec")}
for _kind in ("Deployment", "StatefulSet", "DaemonSet", "ReplicaSet", "ReplicationController", "Job"):
    _POD_SPEC[_kind] = ("spec", "template", "spec")
# apiVersion -> (kind or "*", replacement, Kubernetes version that removed it)
_REMOVED_APIS = {
    "extensions/v1beta1": [("Ingress", "networking.k8s.io/v1", "1.22"), ("PodSecurityPolicy",
                           "Pod Security Admission", "1.16"), ("NetworkPolicy", "networking.k8s.io/v1", "1.16"),
                           ("*", "apps/v1", "1.16")],
    "apps/v1beta1": [("*", "apps/v1", "1.16")], "apps/v1beta2": [("*", "apps/v1", "1.16")],
    "policy/v1beta1": [("PodSecurityPolicy", "Pod Security Admission (pod-security.kubernetes.io/* namespace labels)",
                        "1.25"), ("*", "policy/v1", "1.25")],
    "batch/v1beta1": [("*", "batch/v1", "1.25")], "batch/v2alpha1": [("*", "batch/v1", "1.21")],
    "autoscaling/v2beta1": [("*", "autoscaling/v2", "1.25")], "autoscaling/v2beta2": [("*", "autoscaling/v2", "1.26")],
    "storage.k8s.io/v1beta1": [("CSIStorageCapacity", "storage.k8s.io/v1", "1.27"), ("*", "storage.k8s.io/v1",
                               "1.22")],
    "flowcontrol.apiserver.k8s.io/v1beta1": [("*", "flowcontrol.apiserver.k8s.io/v1", "1.26")],
    "flowcontrol.apiserver.k8s.io/v1beta2": [("*", "flowcontrol.apiserver.k8s.io/v1", "1.29")],
    "flowcontrol.apiserver.k8s.io/v1beta3": [("*", "flowcontrol.apiserver.k8s.io/v1", "1.32")],
}
for _group in ("networking.k8s.io", "rbac.authorization.k8s.io", "apiextensions.k8s.io", "admissionregistration.k8s.io",
               "apiregistration.k8s.io", "certificates.k8s.io", "coordination.k8s.io", "scheduling.k8s.io",
               "authentication.k8s.io", "authorization.k8s.io"):
    _REMOVED_APIS[f"{_group}/v1beta1"] = [("*", f"{_group}/v1", "1.22")]
for _group in ("discovery.k8s.io", "events.k8s.io", "node.k8s.io"):
    _REMOVED_APIS[f"{_group}/v1beta1"] = [("*", f"{_group}/v1", "1.25")]
_CLUSTER_SCOPED = {"Namespace", "Node", "PersistentVolume", "ClusterRole", "ClusterRoleBinding", "StorageClass",
                   "CustomResourceDefinition", "PriorityClass", "IngressClass", "ValidatingWebhookConfiguration",
                   "MutatingWebhookConfiguration", "APIService", "CSIDriver", "CSINode", "RuntimeClass",
                   "PodSecurityPolicy", "VolumeAttachment", "CertificateSigningRequest", "ClusterIssuer"}


def lint_kubernetes(text: str) -> Tuple[Findings, Dict[str, Any]]:
    f = Findings(K8S_RULES)
    objects: List[str] = []
    no_namespace: List[Tuple[str, Optional[int]]] = []
    for doc_index, (data, lines, _) in enumerate(load_yaml_documents(text)):
        if data is None:
            continue
        items: List[Tuple[Any, Tuple[Any, ...]]] = [(data, ())]
        if isinstance(data, dict) and str(data.get("kind", "")).endswith("List") and isinstance(data.get("items"), list):
            items = [(item, ("items", i)) for i, item in enumerate(data["items"])]
        for obj, prefix in items:
            if not isinstance(obj, dict):
                f.add("K8S027", line_of(lines, *prefix), f"Document {doc_index + 1} is not a Kubernetes object.",
                      "Each document needs apiVersion, kind and metadata.")
                continue
            kind, api = str(obj.get("kind") or ""), str(obj.get("apiVersion") or "")
            meta = _d(obj.get("metadata"))
            name = str(meta.get("name") or meta.get("generateName") or "<unnamed>")
            label = f"{kind or '?'}/{name}"
            objects.append(label)
            if not kind or not api or name == "<unnamed>":
                missing = [k for k, v in (("apiVersion", api), ("kind", kind), ("metadata.name", meta.get("name")
                                          or meta.get("generateName"))) if not v]
                f.add("K8S027", line_of(lines, *prefix), f"Object is missing {', '.join(missing)}.",
                      "Add the missing fields; kubectl rejects the object without them.", object=label)
            for removed_kind, replacement, version in _REMOVED_APIS.get(api, []):
                if removed_kind in (kind, "*"):
                    f.add("K8S022", line_of(lines, *prefix, "apiVersion"), f"{api} {kind} was removed in Kubernetes "
                          f"{version}; current clusters reject it.", f"Migrate to {replacement} (kubectl convert "
                          "can help) and review changed fields.", object=label)
                    break
            if kind and kind not in _CLUSTER_SCOPED:
                if meta.get("namespace") == "default":
                    f.add("K8S021", line_of(lines, *prefix, "metadata", "namespace"), "Object is placed in the "
                          "'default' namespace.", "Use a dedicated namespace per app or team.", severity="low",
                          object=label)
                elif not meta.get("namespace"):
                    no_namespace.append((label, line_of(lines, *prefix)))
            path = _POD_SPEC.get(kind)
            spec: Any = obj
            for key in path or ():
                spec = _d(spec).get(key)
            if path and isinstance(spec, dict):
                _lint_pod_spec(spec, kind, label, lines, prefix + path, f)
            _lint_k8s_other(obj, kind, label, lines, prefix, f)
    if no_namespace:
        names = ", ".join(label for label, _ in no_namespace[:8]) + (" …" if len(no_namespace) > 8 else "")
        f.add("K8S021", no_namespace[0][1], f"{len(no_namespace)} object(s) set no metadata.namespace and go to "
              f"whatever namespace kubectl targets (often 'default'): {names}.",
              "Set metadata.namespace (or kustomize's namespace:) explicitly.", object=no_namespace[0][0])
    return f, {"objects": objects[:30], "objects_checked": len(objects)}


def _lint_pod_spec(spec: Dict[str, Any], kind: str, label: str, lines: Dict[Tuple[Any, ...], int],
                   base: Tuple[Any, ...], f: Findings) -> None:
    def at(*path: Any) -> Optional[int]:
        return line_of(lines, *base, *path)

    for key, rule, why in (("hostNetwork", "K8S008", "shares the node's network stack (can sniff and reach "
                            "node-local services)"), ("hostPID", "K8S009", "sees and can signal every process on "
                           "the node"), ("hostIPC", "K8S010", "shares the node's IPC namespace")):
        if spec.get(key) is True:
            f.add(rule, at(key), f"{key}: true — the pod {why}.", f"Remove {key} (or set it to false).", object=label)
    for i, volume in enumerate(_l(spec.get("volumes"))):
        host = _d(_d(volume).get("hostPath"))
        if host:
            path = _norm_path(host.get("path"))
            severity, why = _SENSITIVE_PATHS.get(path, ("medium", "a host directory"))
            f.add("K8S011", at("volumes", i, "hostPath"), f"hostPath volume '{_d(volume).get('name')}' mounts "
                  f"{path} ({why}).", "Use a PersistentVolumeClaim, configMap, secret or emptyDir instead; if "
                  "unavoidable mount it readOnly.", severity=severity, object=label)
    if spec.get("automountServiceAccountToken") is not False:
        f.add("K8S019", at("automountServiceAccountToken"), "The pod gets a Kubernetes API token mounted.",
              "Set automountServiceAccountToken: false unless the app calls the Kubernetes API.", object=label)
    pod_sc = _d(spec.get("securityContext"))
    batch = kind in ("Job", "CronJob")
    for group in ("initContainers", "containers"):
        for i, container in enumerate(_l(spec.get(group))):
            if isinstance(container, dict):
                _lint_container(container, group, i, pod_sc, batch, label, at, f)


def _lint_container(c: Dict[str, Any], group: str, i: int, pod_sc: Dict[str, Any], batch: bool, label: str,
                    at: Any, f: Findings) -> None:
    cname = str(c.get("name") or f"#{i}")
    sc = _d(c.get("securityContext"))

    def add(rule: str, path: Tuple[Any, ...], message: str, fix: str, severity: Optional[str] = None) -> None:
        f.add(rule, at(group, i, *path), message, fix, severity=severity, object=label, container=cname)

    if sc.get("privileged") is True:
        add("K8S001", ("securityContext", "privileged"), "privileged: true — the container has full access to "
            "the node.", "Remove privileged; add only the specific capability needed.")
    if sc.get("allowPrivilegeEscalation") is not False:
        add("K8S002", ("securityContext",), "allowPrivilegeEscalation is not false (setuid binaries can gain "
            "privileges).", "Set securityContext.allowPrivilegeEscalation: false.")
    user = sc.get("runAsUser", pod_sc.get("runAsUser"))
    non_root = sc.get("runAsNonRoot", pod_sc.get("runAsNonRoot"))
    if str(user) == "0":
        add("K8S004", ("securityContext", "runAsUser"), "runAsUser: 0 — the container runs as root.",
            "Set runAsUser to a non-zero UID (e.g. 10001) and runAsNonRoot: true.")
    elif non_root is False:
        add("K8S004", ("securityContext", "runAsNonRoot"), "runAsNonRoot: false explicitly allows root.",
            "Set runAsNonRoot: true and a non-zero runAsUser.", severity="medium")
    elif non_root is not True and not (isinstance(user, int) and user > 0):
        add("K8S003", ("securityContext",), "runAsNonRoot is not set: the image's user (often root) is used.",
            "Set securityContext.runAsNonRoot: true and runAsUser: 10001 (pod or container level).")
    if sc.get("readOnlyRootFilesystem") is not True:
        add("K8S005", ("securityContext",), "readOnlyRootFilesystem is not true.",
            "Set readOnlyRootFilesystem: true and mount emptyDir volumes for paths the app writes to.")
    caps = _d(sc.get("capabilities"))
    for cap in _l(caps.get("add")):
        capname, severity = cap_severity(cap)
        add("K8S006", ("securityContext", "capabilities", "add"), f"Adds capability {capname}.",
            f"Remove {capname} from capabilities.add unless it is strictly needed.", severity=severity)
    if not any(str(d).upper() in ("ALL", "CAP_ALL") for d in _l(caps.get("drop"))):
        add("K8S007", ("securityContext",), "Capabilities are not dropped.",
            "Set securityContext.capabilities.drop: [ALL] and add back only what is needed.")
    if str(sc.get("procMount", "")) == "Unmasked":
        add("K8S001", ("securityContext", "procMount"), "procMount: Unmasked exposes the host's /proc paths.",
            "Remove procMount (Default).")
    seccomp = _d(sc.get("seccompProfile") or pod_sc.get("seccompProfile")).get("type")
    if seccomp == "Unconfined":
        add("K8S023", ("securityContext",), "seccompProfile is Unconfined.", "Use seccompProfile.type: "
            "RuntimeDefault.", severity="medium")
    elif seccomp not in ("RuntimeDefault", "Localhost"):
        add("K8S023", ("securityContext",), "No seccompProfile (the restricted Pod Security Standard requires one).",
            "Set securityContext.seccompProfile.type: RuntimeDefault (pod level covers all containers).")
    image = str(c.get("image") or "")
    policy = c.get("imagePullPolicy")
    problem = image_problem(image) if image and "$" not in image else None
    if not image:
        add("K8S027", (), "Container has no image.", "Set image: <registry>/<name>:<version>.")
    elif problem:
        add("K8S012", ("image",), f"Image '{image}' is {'untagged (means :latest)' if problem == 'untagged' else ':latest'}"
            " — rollouts are not reproducible.", "Pin a version tag, ideally with @sha256:<digest>.")
    if policy is not None and policy not in ("Always", "IfNotPresent", "Never"):
        add("K8S013", ("imagePullPolicy",), f"Invalid imagePullPolicy '{policy}'.", "Use Always, IfNotPresent or "
            "Never.")
    elif problem and policy in ("IfNotPresent", "Never"):
        add("K8S013", ("imagePullPolicy",), f"imagePullPolicy {policy} with a mutable tag: nodes run whichever "
            "image they cached.", "Pin the image tag/digest (or use imagePullPolicy: Always).")
    resources = _d(c.get("resources"))
    requests, limits = _d(resources.get("requests")), _d(resources.get("limits"))
    missing = [k for k in ("cpu", "memory") if k not in requests]
    if missing:
        add("K8S014", ("resources",), f"No resource requests for {' and '.join(missing)}: the scheduler cannot "
            "place the pod well.", "Set resources.requests, e.g. cpu: 100m, memory: 128Mi.")
    missing = [k for k in ("memory", "cpu") if k not in limits]
    if missing:
        add("K8S015", ("resources",), f"No {' and '.join(missing)} limit.", "Set resources.limits.memory (and cpu "
            "if you want throttling), e.g. memory: 256Mi.", severity="medium" if "memory" in missing else "low")
    if group == "containers" and not batch:
        for probe, rule, why in (("livenessProbe", "K8S016", "a hung container is never restarted"),
                                 ("readinessProbe", "K8S017", "traffic is sent before the app is ready")):
            if probe not in c:
                add(rule, (), f"No {probe}: {why}.", f"Add {probe} (httpGet, tcpSocket or exec) with sensible "
                    "periodSeconds/failureThreshold.")
    for j, env in enumerate(_l(c.get("env"))):
        env = _d(env)
        value = env.get("value")
        if not isinstance(value, str) or _ONLY_REF.match(value) or value.strip().lower() in _HARMLESS:
            continue
        kind = token_kind(value)
        if secret_name(env.get("name", "")) or kind:
            add("K8S018", ("env", j, "value"), f"Plain-text secret in env {env.get('name')}={mask(value)}"
                + (f" (looks like {kind})" if kind else "") + ".", "Store it in a Secret and use "
                "valueFrom.secretKeyRef (or an external secret manager).")
    for j, port in enumerate(_l(c.get("ports"))):
        if _d(port).get("hostPort"):
            add("K8S024", ("ports", j, "hostPort"), f"hostPort {_d(port)['hostPort']} binds a port on the node.",
                "Remove hostPort and expose the pod through a Service.")


def _lint_k8s_other(obj: Dict[str, Any], kind: str, label: str, lines: Dict[Tuple[Any, ...], int],
                    prefix: Tuple[Any, ...], f: Findings) -> None:
    spec = _d(obj.get("spec"))
    if kind == "Service":
        if spec.get("type") == "LoadBalancer" and not spec.get("loadBalancerSourceRanges"):
            f.add("K8S020", line_of(lines, *prefix, "spec", "type"), "Service type LoadBalancer without "
                  "loadBalancerSourceRanges is reachable from anywhere the load balancer is.",
                  "Add loadBalancerSourceRanges, use an internal LB annotation, or front it with an Ingress.",
                  object=label)
        elif spec.get("type") == "NodePort":
            f.add("K8S020", line_of(lines, *prefix, "spec", "type"), "Service type NodePort opens the port on every "
                  "node.", "Prefer ClusterIP behind an Ingress/LoadBalancer.", severity="info", object=label)
        if spec.get("externalIPs"):
            f.add("K8S020", line_of(lines, *prefix, "spec", "externalIPs"), "Service sets externalIPs, which can "
                  "intercept traffic to those IPs (CVE-2020-8554).", "Remove externalIPs; use a LoadBalancer.",
                  severity="medium", object=label)
    elif kind == "Secret" and (obj.get("data") or obj.get("stringData")):
        key = "stringData" if obj.get("stringData") else "data"
        f.add("K8S025", line_of(lines, *prefix, key), "Secret values are committed in the manifest (base64 is not "
              "encryption).", "Use Sealed Secrets, SOPS or External Secrets, and keep plain Secrets out of git.",
              object=label)
    elif kind in ("Role", "ClusterRole"):
        for i, rule in enumerate(_l(obj.get("rules"))):
            rule = _d(rule)
            verbs, resources = [str(v) for v in _l(rule.get("verbs"))], [str(r) for r in _l(rule.get("resources"))]
            if "*" in verbs or "*" in resources or set(verbs) & {"escalate", "bind", "impersonate"}:
                f.add("K8S026", line_of(lines, *prefix, "rules", i), f"RBAC rule grants {verbs} on {resources}: "
                      "wildcards/escalate/bind/impersonate amount to admin rights.",
                      "List the exact resources and verbs the workload needs.", object=label)
            elif "secrets" in resources and set(verbs) & {"get", "list", "watch"}:
                f.add("K8S026", line_of(lines, *prefix, "rules", i), "RBAC rule can read Secrets.",
                      "Limit it with resourceNames to the Secrets actually needed.", severity="medium", object=label)
    elif kind in ("RoleBinding", "ClusterRoleBinding"):
        if _d(obj.get("roleRef")).get("name") == "cluster-admin":
            f.add("K8S026", line_of(lines, *prefix, "roleRef"), "Binds the cluster-admin role.",
                  "Bind a narrowly scoped Role instead.", object=label)
        for i, subject in enumerate(_l(obj.get("subjects"))):
            if _d(subject).get("name") in ("system:anonymous", "system:unauthenticated"):
                f.add("K8S026", line_of(lines, *prefix, "subjects", i), "Grants rights to unauthenticated users.",
                      "Remove the anonymous/unauthenticated subject.", object=label)


# --------------------------------------------------------------------------- #
# Docker Compose
# --------------------------------------------------------------------------- #
COMPOSE_RULES = {
    "DC001": "info", "DC002": "medium", "DC003": "medium", "DC004": "high", "DC005": "medium", "DC006": "high",
    "DC007": "high", "DC008": "high", "DC009": "medium", "DC010": "high", "DC011": "low", "DC012": "info",
    "DC013": "low", "DC014": "high", "DC015": "medium", "DC016": "medium", "DC017": "high", "DC018": "high",
    "DC019": "info",
}
_TOP_LEVEL = {"version", "name", "services", "networks", "volumes", "configs", "secrets", "include", "models"}
_SERVICE_KEYS = set(
    "annotations attach blkio_config build cap_add cap_drop cgroup cgroup_parent command configs container_name "
    "cpu_count cpu_percent cpu_period cpu_quota cpu_rt_period cpu_rt_runtime cpu_shares cpus cpuset credential_spec "
    "depends_on deploy develop device_cgroup_rules devices dns dns_opt dns_search domainname entrypoint env_file "
    "environment expose extends external_links extra_hosts gpus group_add healthcheck hostname image init ipc "
    "isolation labels label_file links logging mac_address mem_limit mem_reservation mem_swappiness memswap_limit "
    "models network_mode networks oom_kill_disable oom_score_adj pid pids_limit platform ports post_start pre_stop "
    "privileged profiles provider pull_policy read_only restart runtime scale secrets security_opt shm_size "
    "stdin_open stop_grace_period stop_signal storage_opt sysctls tmpfs tty ulimits use_api_socket user userns_mode "
    "uts volumes volumes_from volume_driver working_dir".split())
_DB_PORTS = {5432: "PostgreSQL", 3306: "MySQL/MariaDB", 6379: "Redis", 6380: "Redis", 27017: "MongoDB",
             27018: "MongoDB", 9200: "Elasticsearch/OpenSearch", 9300: "Elasticsearch", 11211: "Memcached",
             9042: "Cassandra", 5984: "CouchDB", 8086: "InfluxDB", 8123: "ClickHouse", 1433: "SQL Server",
             1521: "Oracle", 26257: "CockroachDB", 7474: "Neo4j", 7687: "Neo4j", 5672: "RabbitMQ",
             15672: "RabbitMQ admin", 9092: "Kafka", 2181: "ZooKeeper", 2379: "etcd", 8529: "ArangoDB"}
_DB_IMAGE = re.compile(r"(?:^|/)(?:postgres(?:ql)?|postgis|timescaledb|mysql|mariadb|percona|redis(?:-stack)?|valkey|"
                       r"keydb|dragonfly|mongo(?:db)?|elasticsearch|opensearch|memcached|cassandra|scylla|couchdb|"
                       r"influxdb|clickhouse(?:-server)?|neo4j|rabbitmq|kafka|zookeeper|etcd|mssql|cockroach|"
                       r"arangodb)(?:[:/@]|$)", re.I)
_UNCONFINED = re.compile(r"(?:seccomp|apparmor|systempaths)[:=]unconfined|label[:=]disable", re.I)


def _compose_ports(entry: Any) -> Optional[Tuple[str, List[int], str]]:
    """(host_ip, container ports, text) of a ports entry in short or long syntax."""
    if isinstance(entry, dict):
        target, host_ip = substitute(str(entry.get("target", "")), {})[0], str(entry.get("host_ip") or "")
        text = f"{host_ip + ':' if host_ip else ''}{entry.get('published', '')}:{target}"
    elif isinstance(entry, (str, int)) and not isinstance(entry, bool):
        text = substitute(str(entry).strip().strip("\"'"), {})[0]
        spec = text.split("/", 1)[0]
        host_ip = ""
        if spec.startswith("["):
            host_ip, spec = spec[1:spec.find("]")], spec[spec.find("]") + 1:].lstrip(":")
        parts = spec.split(":")
        if len(parts) > 2:
            host_ip, parts = ":".join(parts[:-2]), parts[-2:]
        target = parts[-1]
    else:
        return None
    bounds = [int(p) for p in str(target).split("-") if p.strip().isdigit()][:2]
    ports = list(range(bounds[0], min(bounds[-1], bounds[0] + 1000) + 1)) if bounds else []
    return host_ip.strip("[]"), ports, text


def _environment(value: Any) -> List[Tuple[str, Any, Any]]:
    """(name, value or None, path key: the name for the mapping form, the index for the list form)."""
    if isinstance(value, dict):
        return [(str(k), v, str(k)) for k, v in value.items()]
    out = []
    for i, item in enumerate(_l(value)):
        name, sep, val = str(item).partition("=")
        out.append((name, val if sep else None, i))
    return out


def lint_compose(text: str) -> Tuple[Findings, Dict[str, Any]]:
    f = Findings(COMPOSE_RULES)
    docs = [d for d in load_yaml_documents(text, max_docs=5) if d[0] is not None]
    if not docs or not isinstance(docs[0][0], dict):
        raise ToolError("A Compose file must be a YAML mapping with a top-level 'services' key.")
    root, lines, raws = docs[0]
    if root.get("version") is not None:
        f.add("DC001", line_of(lines, "version"), "The top-level 'version' key is obsolete and ignored by Compose v2.",
              "Delete the version line.")
    for key in root:
        if str(key) not in _TOP_LEVEL and not str(key).startswith("x-"):
            guess = difflib.get_close_matches(str(key), sorted(_TOP_LEVEL), 1)
            f.add("DC002", line_of(lines, key), f"Unknown top-level key '{key}': Compose rejects the file.",
                  f"Remove it, rename it to x-{key} for reusable fragments" + (f", or did you mean '{guess[0]}'?"
                                                                               if guess else "."))
    services = root.get("services")
    if not isinstance(services, dict) or not services:
        f.add("DC018", line_of(lines, "services"), "No services are defined (a v1 file without 'services:' is no "
              "longer supported).", "Put the containers under a top-level services: mapping.")
        return f, {"services": {}}
    healthchecked = {str(n) for n, s in services.items() if isinstance(s, dict) and s.get("healthcheck")
                     and not _d(s.get("healthcheck")).get("disable")}
    for name, svc in services.items():
        name = str(name)
        if not isinstance(svc, dict):
            f.add("DC018", line_of(lines, "services", name), f"Service '{name}' is not a mapping.",
                  "Give it image: or build:.", service=name)
            continue
        _lint_service(name, svc, set(map(str, services)), healthchecked, lines, raws, f)
    per_service: Dict[str, Dict[str, int]] = {}
    for item in f.items:
        if item.get("service"):
            counts = per_service.setdefault(item["service"], {})
            counts[item["severity"]] = counts.get(item["severity"], 0) + 1
    return f, {"services": {n: per_service.get(str(n), {}) for n in list(services)[:40]}}


def _lint_service(name: str, svc: Dict[str, Any], names: Set[str], healthchecked: Set[str],
                  lines: Dict[Tuple[Any, ...], int], raws: Dict[Tuple[Any, ...], str], f: Findings) -> None:
    def add(rule: str, path: Tuple[Any, ...], message: str, fix: str, severity: Optional[str] = None) -> None:
        f.add(rule, line_of(lines, "services", name, *path), message, fix, severity=severity, service=name)

    for key in svc:
        if str(key) not in _SERVICE_KEYS and not str(key).startswith("x-"):
            guess = difflib.get_close_matches(str(key), sorted(_SERVICE_KEYS), 1)
            add("DC003", (key,), f"Unknown service key '{key}': Compose rejects it.",
                f"Did you mean '{guess[0]}'?" if guess else "Remove it or prefix it with x-.")
    image = str(svc.get("image") or "")
    if not image and "build" not in svc and "extends" not in svc and "provider" not in svc:
        add("DC018", (), "Service has neither image nor build.", "Add image: <name>:<tag> or build: <dir>.")
    resolved, unknown = substitute(image, {})
    if image and "build" not in svc and not unknown and image_problem(resolved):
        add("DC009", ("image",), f"Image '{image}' is {image_problem(resolved)}: each pull may run different code.",
            f"Pin a version, e.g. {split_image(resolved)[0]}:<version> (or @sha256:<digest>).")
    if svc.get("privileged") is True:
        add("DC004", ("privileged",), "privileged: true gives the container full access to the host.",
            "Remove it; grant a specific cap_add or device instead.")
    if svc.get("network_mode") == "host":
        add("DC005", ("network_mode",), "network_mode: host removes network isolation (ports bind on the host "
            "directly).", "Use the default bridge network and publish only needed ports.")
    for key, severity in (("pid", "high"), ("ipc", "medium"), ("userns_mode", "medium"), ("uts", "low"),
                          ("cgroup", "medium")):
        if svc.get(key) == "host":
            add("DC006", (key,), f"{key}: host shares the host's {key} namespace with the container.",
                f"Remove {key}: host.", severity=severity)
    for i, volume in enumerate(_l(svc.get("volumes"))):
        if isinstance(volume, dict):
            source = volume.get("source") if volume.get("type", "bind") == "bind" else None
        else:
            source = str(volume).split(":", 1)[0] if ":" in str(volume) else None
        hit = _SENSITIVE_PATHS.get(_norm_path(source)) if source and str(source).startswith("/") else None
        if hit:
            add("DC007", ("volumes", i), f"Mounts {_norm_path(source)} ({hit[1]}) into the container.",
                "Remove the mount; if a tool really needs the Docker API, use a socket proxy with a minimal "
                "allow-list (read-only does not help for the socket).", severity=hit[0])
    image_is_db = bool(_DB_IMAGE.search(split_image(resolved)[0])) if image else False
    for i, entry in enumerate(_l(svc.get("ports"))):
        raw = raws.get(("services", name, "ports", i))
        parsed = _compose_ports(raw if raw and isinstance(entry, int) else entry)  # YAML 1.1 reads 22:22 as 1342
        if not parsed or parsed[0] not in ("", "0.0.0.0", "::"):
            continue
        db = next((_DB_PORTS[p] for p in parsed[1] if p in _DB_PORTS), None) or ("database" if image_is_db else None)
        if db:
            target = parsed[1][0] if parsed[1] else "PORT"
            add("DC008", ("ports", i), f"{db} port published on all interfaces ('{parsed[2]}'): Docker bypasses "
                "host firewalls such as ufw, so it is reachable from the network.",
                f"Bind to localhost ('127.0.0.1:{target}:{target}') or drop ports: and connect over the Compose "
                "network.")
    sources = [("environment", item) for item in _environment(svc.get("environment"))]
    sources += [(("build", "args"), item) for item in _environment(_d(svc.get("build")).get("args"))]
    for where, (var, value, index) in sources:
        if value is None or isinstance(value, bool):
            continue
        text = str(value)
        if re.search(r"EMPTY_PASSWORD", var, re.I) and text.lower() in ("yes", "true", "1") or \
                (var.upper() == "POSTGRES_HOST_AUTH_METHOD" and text.lower() == "trust"):
            add("DC010", (*((where,) if isinstance(where, str) else where), index), f"{var}={text} lets anyone "
                "log in without a password.", "Remove it and set a password through secrets:.", severity="medium")
            continue
        literal, unknown = substitute(text, {})
        if unknown and not literal.strip() or text.strip().lower() in _HARMLESS:
            continue
        kind = token_kind(text)
        if secret_name(var) or kind:
            path = (where,) if isinstance(where, str) else where
            add("DC010", (*path, index), f"Hard-coded secret {'/'.join(path)} {var}={mask(literal)}"
                + (f" (looks like {kind})" if kind else "") + ".",
                f"Use Compose secrets: (with {var}_FILE=/run/secrets/...) or interpolate from an untracked .env: "
                f"{var}: ${{{var}:?}}.", severity="high" if where == "environment" else "medium")
    if "restart" not in svc and not _d(svc.get("deploy")).get("restart_policy"):
        add("DC011", (), "No restart policy: the service stays down after a crash or reboot.",
            "Add restart: unless-stopped (or on-failure for one-shot jobs).")
    if "healthcheck" not in svc:
        add("DC012", (), "No healthcheck (unless the image defines one).",
            "Add healthcheck: {test: [CMD, ...], interval: 10s, retries: 5}.")
    depends = svc.get("depends_on")
    items = [(str(d), {}) for d in _l(depends)] + [(str(k), _d(v)) for k, v in _d(depends).items()]
    weak = []
    for dep, cfg in items:
        if dep not in names:
            add("DC014", ("depends_on",), f"depends_on refers to unknown service '{dep}'.",
                "Fix the name or add that service.")
            continue
        condition = cfg.get("condition", "service_started")
        if condition == "service_started":
            weak.append(dep)
        elif condition == "service_healthy" and dep not in healthchecked:
            add("DC015", ("depends_on", dep), f"Waits for '{dep}' to be healthy, but '{dep}' defines no "
                "healthcheck (fails unless its image has one).", f"Add a healthcheck to '{dep}'.")
    if weak:
        add("DC013", ("depends_on",), f"depends_on {', '.join(weak)} only waits for the container to start, not "
            "to be ready.", "Use the long form with condition: service_healthy (and give the dependency a "
            "healthcheck).")
    caps = [cap_severity(c) for c in _l(svc.get("cap_add"))]
    if caps:
        worst = min((s for _, s in caps), key=lambda s: _RANK[s])
        add("DC016", ("cap_add",), f"Adds capabilities {', '.join(c for c, _ in caps)}.",
            "Remove cap_add entries that are not strictly needed; consider cap_drop: [ALL].", severity=worst)
    for i, opt in enumerate(_l(svc.get("security_opt"))):
        if _UNCONFINED.search(str(opt)):
            add("DC017", ("security_opt", i), f"security_opt {opt} disables a kernel security profile.",
                "Remove it; write a custom profile if the default one blocks something.")
    if svc.get("links"):
        add("DC019", ("links",), "links is a legacy option.", "Remove it: services reach each other by name on "
            "the Compose network.")


# --------------------------------------------------------------------------- #
# Tool cards
# --------------------------------------------------------------------------- #
_COMMON_INPUTS = {
    "min_severity": "str - Lowest severity to report: 'high', 'medium', 'low' or 'info' (default 'info').",
    "ignore_rules": "list or str - Rule ids to skip, e.g. ['DF026', 'DF011'] or 'DF026,DF011' (optional).",
    "max_findings": "int - Most findings to return, most severe first (default 60, at most 200).",
}
_OUTPUT = ("dict - {'summary': {'high', 'medium', 'low', 'info', 'total'}, 'findings': [{'rule', 'severity', 'line', "
           "%s'message', 'fix'}] most severe first, %s'source'}; {'error': ...} for unreadable input.")


def _run(linter: Any, value: Any, yaml_input: bool, what: str, example: str, min_severity: Any, ignore_rules: Any,
         max_findings: Any) -> Dict[str, Any]:
    bad = _bad_severity(min_severity)
    if bad:
        return bad
    try:
        text = _read_input(value, yaml_input, what, example)
        findings, context = linter(text)
    except ToolError as exc:
        return error_result(str(exc))
    except Exception as exc:  # a linter bug must not break the run
        return error_result(f"Could not check the {what}: {type(exc).__name__}: {clip(exc, 200)}")
    return report(findings, min_severity, ignore_rules, max_findings, context)


class Dockerfile_Linter_Tool(BaseTool):
    tool_category = "Software engineering"
    load_with_all = False

    def __init__(self) -> None:
        super().__init__(
            tool_name="Dockerfile_Linter_Tool",
            tool_description=(
                "Lints a Dockerfile's text for security, reproducibility and image-size problems, offline: unpinned "
                "or :latest base images, running as root, secrets in ENV/ARG, curl|sh, ADD of URLs, apt-get/apk/pip "
                "cache and flag mistakes, sudo, chmod 777, shell-form CMD/ENTRYPOINT, cache-busting COPY . ., "
                "EXPOSE 22, missing HEALTHCHECK and more (hadolint-style rules). Handles continuations, heredocs, "
                "parser directives and multi-stage builds. For compose files use Docker_Compose_Linter_Tool; for "
                "Kubernetes YAML use Kubernetes_Manifest_Linter_Tool."),
            tool_version="1.0.0",
            input_types={"dockerfile": "str - The full Dockerfile text.", **_COMMON_INPUTS},
            output_type=_OUTPUT % ("", "'stages': [{'index', 'name', 'base', 'line'}], "),
            demo_commands=[
                {"command": 'execution = tool.execute(dockerfile="FROM python:latest\\nCOPY . /app\\nRUN pip install '
                            '-r /app/requirements.txt\\nCMD python /app/main.py")',
                 "description": "Lint a small Python Dockerfile."},
                {"command": 'execution = tool.execute(dockerfile=dockerfile_text, min_severity="medium")',
                 "description": "Only security and correctness problems (medium and high)."},
            ],
            user_metadata={
                "limitation": "Static text analysis: it cannot see what the base image sets (USER, HEALTHCHECK), "
                              "resolve build args without defaults, or check .dockerignore and package versions.",
                "best_practice": "Pass the whole file so stage and USER checks are right; fix high and medium first. "
                                 "Rule ids are stable, so use ignore_rules for accepted findings.",
            },
        )

    def execute(self, dockerfile: str = "", min_severity: str = "info", ignore_rules: Any = None,
                max_findings: int = 60, content: str = "") -> Dict[str, Any]:
        return _run(lint_dockerfile, dockerfile or content, False, "Dockerfile",
                    "dockerfile='FROM node:20\\nUSER node'", min_severity, ignore_rules, max_findings)


class Kubernetes_Manifest_Linter_Tool(BaseTool):
    tool_category = "Software engineering"
    load_with_all = False

    def __init__(self) -> None:
        super().__init__(
            tool_name="Kubernetes_Manifest_Linter_Tool",
            tool_description=(
                "Lints Kubernetes YAML (one or many documents, or a List) offline against the Pod Security "
                "Standards and common best practice: privileged containers, privilege escalation, running as root, "
                "writable root FS, added capabilities, hostNetwork/PID/IPC, hostPath, :latest images, missing "
                "resources and probes, plain-text secrets in env, Secrets in git, RBAC wildcards, LoadBalancer/"
                "NodePort exposure, default namespace and removed apiVersions. Covers Pods, Deployments, "
                "StatefulSets, DaemonSets, ReplicaSets, Jobs and CronJobs. Render Helm charts first; for compose "
                "files use Docker_Compose_Linter_Tool."),
            tool_version="1.0.0",
            input_types={"manifest": "str - The YAML text (multiple documents separated by ---).", **_COMMON_INPUTS},
            output_type=_OUTPUT % ("'object' (Kind/name), 'container', ", "'objects': ['Kind/name', ...], "),
            demo_commands=[
                {"command": 'execution = tool.execute(manifest="apiVersion: apps/v1\\nkind: Deployment\\nmetadata:\\n'
                            '  name: web\\nspec:\\n  template:\\n    spec:\\n      containers:\\n      - name: app\\n'
                            '        image: nginx:latest")',
                 "description": "Lint a minimal Deployment."},
                {"command": 'execution = tool.execute(manifest=yaml_text, min_severity="high")',
                 "description": "Only the most serious problems across a multi-document manifest."},
            ],
            user_metadata={
                "limitation": "No cluster access: admission policies, namespace Pod Security labels, mutating "
                              "webhooks and Helm/Kustomize transformations are not seen. Custom resources are only "
                              "checked for apiVersion/kind/name.",
                "best_practice": "Pass the rendered output (helm template / kustomize build). Many low findings "
                                 "(probes, limits, seccomp) are hardening; fix high and medium first.",
            },
        )

    def execute(self, manifest: str = "", min_severity: str = "info", ignore_rules: Any = None,
                max_findings: int = 60, content: str = "") -> Dict[str, Any]:
        return _run(lint_kubernetes, manifest or content, True, "manifest",
                    "manifest='apiVersion: v1\\nkind: Pod\\n...'", min_severity, ignore_rules, max_findings)


class Docker_Compose_Linter_Tool(BaseTool):
    tool_category = "Software engineering"
    load_with_all = False

    def __init__(self) -> None:
        super().__init__(
            tool_name="Docker_Compose_Linter_Tool",
            tool_description=(
                "Lints a docker-compose.yml / compose.yaml offline, per service: privileged, host network/PID, "
                "mounted docker.sock or host system paths, database and cache ports (5432, 3306, 6379, 27017, "
                "9200, ...) published on all interfaces, untagged or :latest images, hard-coded secrets in "
                "environment, missing restart policy and healthcheck, depends_on without service_healthy, cap_add, "
                "unconfined security_opt, unknown or misspelled keys and the obsolete version key. YAML anchors and "
                "x- extensions are supported. For Dockerfiles use Dockerfile_Linter_Tool."),
            tool_version="1.0.0",
            input_types={"compose_file": "str - The compose YAML text.", **_COMMON_INPUTS},
            output_type=_OUTPUT % ("'service', ", "'services': {name: counts by severity}, "),
            demo_commands=[
                {"command": 'execution = tool.execute(compose_file="services:\\n  db:\\n    image: postgres\\n    '
                            'ports: [\\"5432:5432\\"]\\n    environment:\\n      POSTGRES_PASSWORD: secret")',
                 "description": "Lint a compose file with an exposed database."},
                {"command": 'execution = tool.execute(compose_file=compose_text, ignore_rules="DC011,DC012")',
                 "description": "Skip the restart-policy and healthcheck notes."},
            ],
            user_metadata={
                "limitation": "Does not read .env files, override files or included files, and cannot see "
                              "HEALTHCHECKs defined in images.",
                "best_practice": "Pass the merged file (docker compose config) for multi-file setups; then lint each "
                                 "service's Dockerfile with Dockerfile_Linter_Tool.",
            },
        )

    def execute(self, compose_file: str = "", min_severity: str = "info", ignore_rules: Any = None,
                max_findings: int = 60, content: str = "") -> Dict[str, Any]:
        return _run(lint_compose, compose_file or content, True, "compose file",
                    "compose_file='services:\\n  web:\\n    image: nginx:1.27'", min_severity, ignore_rules,
                    max_findings)
