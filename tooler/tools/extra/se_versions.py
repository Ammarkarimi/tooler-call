"""Release engineering without a network: version numbers, Conventional Commits and changelogs.

* Semver_Tool parses, compares, sorts and bumps versions and checks ranges, for SemVer 2.0.0 with npm
  (node-semver) range syntax, and for Python PEP 440 versions and specifiers. Pure Python: it does not use the
  ``packaging`` library, so results follow the specs as implemented here (node-semver 7 and packaging 24 rules).
* Conventional_Commit_Tool validates commit messages against Conventional Commits 1.0.0 and recommends the next
  version for a list of commits (semantic-release defaults).
* Changelog_Generator_Tool renders a Keep a Changelog section from commit messages. Optionally it reads the commits
  between two refs of a public GitHub repository from the REST compare API (no key needed: 60 requests an hour per
  IP address; an optional ``GITHUB_TOKEN`` raises that to 5,000 and gives access to private repositories).
"""

from __future__ import annotations

import datetime as _dt
import difflib
import functools
import json
import os
import re
from dataclasses import dataclass, replace
from typing import Any, Dict, List, Optional, Tuple, Union
from urllib.parse import quote

from ..base import BaseTool, time_left
from ._common import ToolError, clip, error_result, http_get

MAX_VERSIONS = 500
MAX_VERSION_CHARS = 256
MAX_RANGE_CHARS = 1000
SHOWN = 60

Ident = Union[int, str]


# --------------------------------------------------------------------------- #
# Input coercion
# --------------------------------------------------------------------------- #
def _as_bool(value: Any) -> bool:
    if isinstance(value, str):
        return value.strip().lower() in ("1", "true", "yes", "y", "on")
    return bool(value)


def _json_list(text: str) -> Optional[List[Any]]:
    text = text.strip()
    if text.startswith("[") and text.endswith("]"):
        try:
            value = json.loads(text)
        except ValueError:
            return None
        return value if isinstance(value, list) else None
    return None


def _str_list(value: Any) -> List[str]:
    """Versions from a list, or from a string separated by commas, semicolons, whitespace or newlines."""
    if value is None or value == "":
        return []
    if isinstance(value, str):
        parsed = _json_list(value)
        if parsed is None:
            return [part for part in re.split(r"[,;\s]+", value) if part]
        value = parsed
    if not isinstance(value, (list, tuple, set)):
        value = [value]
    return [str(item).strip() for item in value if item is not None and str(item).strip()]


def _cmp(a: Any, b: Any) -> int:
    return (a > b) - (a < b)


# --------------------------------------------------------------------------- #
# SemVer 2.0.0
# --------------------------------------------------------------------------- #
_NUM = r"0|[1-9]\d*"
_PRE_ID = r"(?:0|[1-9]\d*|\d*[A-Za-z-][0-9A-Za-z-]*)"
_PRE = rf"{_PRE_ID}(?:\.{_PRE_ID})*"
_BUILD = r"[0-9A-Za-z-]+(?:\.[0-9A-Za-z-]+)*"
_SEMVER_RE = re.compile(rf"^({_NUM})\.({_NUM})\.({_NUM})(?:-({_PRE}))?(?:\+({_BUILD}))?$")


@dataclass(frozen=True)
class SemVer:
    major: int
    minor: int
    patch: int
    prerelease: Tuple[Ident, ...] = ()
    build: Tuple[str, ...] = ()

    @property
    def core(self) -> str:
        return f"{self.major}.{self.minor}.{self.patch}"

    def __str__(self) -> str:
        text = self.core
        if self.prerelease:
            text += "-" + ".".join(str(part) for part in self.prerelease)
        if self.build:
            text += "+" + ".".join(self.build)
        return text


def _ident(text: str) -> Ident:
    return int(text) if text.isdigit() else text


def _semver_hint(text: str) -> str:
    core = re.split(r"[-+]", text, maxsplit=1)[0]
    if not text:
        return "The version is empty."
    if re.fullmatch(r"\d+(\.\d+)?", text):
        padded = ".".join((text.split(".") + ["0", "0"])[:3])
        return f"'{text}' is not SemVer: it needs three numbers MAJOR.MINOR.PATCH (e.g. {padded})."
    if re.fullmatch(r"\d+(\.\d+){3,}", core):
        return f"'{text}' has more than three numbers; SemVer has exactly three (PEP 440 allows more: ecosystem='pypi')."
    if re.search(r"(^|\.)0\d", core):
        return f"'{text}' is not SemVer: numbers must not have leading zeros."
    if "-" not in text and re.fullmatch(r"\d+(\.\d+)*[_.]?(a|b|c|rc|alpha|beta|pre|preview|post|dev)\d*.*", text, re.I):
        return f"'{text}' looks like a PEP 440 (Python) version: use ecosystem='pypi', or write SemVer like 1.0.0-rc.1."
    return f"'{text}' is not a valid SemVer 2.0.0 version (MAJOR.MINOR.PATCH[-PRERELEASE][+BUILD], e.g. 1.4.0-beta.2)."


def parse_semver(text: Any) -> SemVer:
    raw = str(text or "").strip()
    if len(raw) > MAX_VERSION_CHARS:
        raise ValueError(f"A version may have at most {MAX_VERSION_CHARS} characters.")
    cleaned = re.sub(r"^[=vV\s]+", "", raw)  # node-semver accepts a leading 'v' or '='
    match = _SEMVER_RE.match(cleaned)
    if not match:
        raise ValueError(_semver_hint(cleaned or raw))
    major, minor, patch, pre, build = match.groups()
    return SemVer(int(major), int(minor), int(patch), tuple(_ident(p) for p in pre.split(".")) if pre else (),
                  tuple(build.split(".")) if build else ())


def _cmp_ident(a: Ident, b: Ident) -> int:
    if isinstance(a, int) and isinstance(b, int):
        return _cmp(a, b)
    if isinstance(a, int):
        return -1
    if isinstance(b, int):
        return 1
    return _cmp(a, b)


def semver_compare(a: SemVer, b: SemVer) -> int:
    result = _cmp((a.major, a.minor, a.patch), (b.major, b.minor, b.patch))
    if result or (not a.prerelease and not b.prerelease):
        return result
    if not a.prerelease or not b.prerelease:
        return 1 if not a.prerelease else -1
    for x, y in zip(a.prerelease, b.prerelease, strict=False):
        result = _cmp_ident(x, y)
        if result:
            return result
    return _cmp(len(a.prerelease), len(b.prerelease))


def _semver_reason(a: SemVer, b: SemVer) -> str:
    for name, x, y in (("major", a.major, b.major), ("minor", a.minor, b.minor), ("patch", a.patch, b.patch)):
        if x != y:
            return f"the {name} numbers differ ({x} vs {y})"
    if not a.prerelease and not b.prerelease:
        return "same version" + ("; build metadata is ignored for precedence" if a.build != b.build else "")
    if not a.prerelease or not b.prerelease:
        pre = a if a.prerelease else b
        return f"{pre} is a pre-release of {pre.core}, and a pre-release has lower precedence than its release"
    for index, (x, y) in enumerate(zip(a.prerelease, b.prerelease, strict=False), 1):
        if _cmp_ident(x, y):
            if isinstance(x, int) and isinstance(y, int):
                kind = "numeric identifiers compare as numbers"
            elif isinstance(x, int) or isinstance(y, int):
                kind = "numeric identifiers sort before alphanumeric ones"
            else:
                kind = "alphanumeric identifiers compare in ASCII order"
            return f"pre-release identifier {index} differs ({x} vs {y}): {kind}"
    if len(a.prerelease) != len(b.prerelease):
        return "the pre-release with more identifiers is higher when all earlier identifiers are equal"
    return "same precedence" + ("; build metadata is ignored" if a.build != b.build else "")


def _semver_pre(prerelease: Tuple[Ident, ...], preid: str) -> Tuple[Ident, ...]:
    """node-semver's inc('pre', preid)."""
    parts: List[Ident] = list(prerelease) or []
    if not parts:
        parts = [0]
    else:
        for i in range(len(parts) - 1, -1, -1):
            if isinstance(parts[i], int):
                parts[i] = int(parts[i]) + 1
                break
        else:
            parts.append(0)
    if preid and (parts[0] != _ident(preid) or len(parts) < 2 or not isinstance(parts[1], int)):
        parts = [_ident(preid), 0]
    return tuple(parts)


def semver_bump(v: SemVer, kind: str, preid: str = "") -> SemVer:
    M, m, p, pre = v.major, v.minor, v.patch, v.prerelease
    if kind == "major":
        return SemVer(M + 1 if (m or p or not pre) else M, 0, 0)
    if kind == "minor":
        return SemVer(M, m + 1 if (p or not pre) else m, 0)
    if kind == "patch":
        return SemVer(M, m, p if pre else p + 1)
    if kind == "premajor":
        return SemVer(M + 1, 0, 0, _semver_pre((), preid))
    if kind == "preminor":
        return SemVer(M, m + 1, 0, _semver_pre((), preid))
    if kind == "prepatch":
        return SemVer(M, m, p + 1, _semver_pre((), preid))
    if kind == "prerelease":
        return SemVer(M, m, p, _semver_pre(pre, preid)) if pre else SemVer(M, m, p + 1, _semver_pre((), preid))
    raise ValueError(f"Unknown bump '{kind}'.")


# --------------------------------------------------------------------------- #
# npm ranges (node-semver)
# --------------------------------------------------------------------------- #
_XID = r"[xX*]|0|[1-9]\d*"
_PARTIAL = rf"({_XID})(?:\.({_XID})(?:\.({_XID})(?:-({_PRE}))?(?:\+{_BUILD})?)?)?"
_TOKEN_RE = re.compile(rf"^(~>|~|\^|>=|<=|>|<|=)?[v=]*{_PARTIAL}$")
_PARTIAL_RE = re.compile(rf"^[v=]*{_PARTIAL}$")
_LOWEST = (0,)  # the "-0" pre-release, lowest possible


@dataclass(frozen=True)
class Comparator:
    op: str  # "<", "<=", ">", ">=", "=", or "" for any version
    version: Optional[SemVer] = None

    def test(self, v: SemVer) -> bool:
        if not self.op or self.version is None:
            return True
        c = semver_compare(v, self.version)
        return {"<": c < 0, "<=": c <= 0, ">": c > 0, ">=": c >= 0, "=": c == 0}[self.op]

    def __str__(self) -> str:
        if not self.op:
            return "*"
        return ("" if self.op == "=" else self.op) + str(self.version)


ANY = Comparator("")


def _isx(part: Optional[str]) -> bool:
    return part is None or part in ("x", "X", "*")


def _C(op: str, M: int, m: int, p: int, pre: Tuple[Ident, ...] = ()) -> Comparator:
    return Comparator(op, SemVer(M, m, p, pre))


def _caret(M: Any, m: Any, p: Any, pre: Tuple[Ident, ...], z: Tuple[Ident, ...]) -> List[Comparator]:
    if _isx(M):
        return [ANY]
    M = int(M)
    if _isx(m):
        return [_C(">=", M, 0, 0, z), _C("<", M + 1, 0, 0, _LOWEST)]
    m = int(m)
    if _isx(p):
        upper = _C("<", 0, m + 1, 0, _LOWEST) if M == 0 else _C("<", M + 1, 0, 0, _LOWEST)
        return [_C(">=", M, m, 0, z), upper]
    p = int(p)
    if M == 0:
        upper = _C("<", 0, 0, p + 1, _LOWEST) if m == 0 else _C("<", 0, m + 1, 0, _LOWEST)
        return [_C(">=", 0, m, p, pre or z), upper]
    return [_C(">=", M, m, p, pre), _C("<", M + 1, 0, 0, _LOWEST)]


def _tilde(M: Any, m: Any, p: Any, pre: Tuple[Ident, ...]) -> List[Comparator]:
    if _isx(M):
        return [ANY]
    M = int(M)
    if _isx(m):
        return [_C(">=", M, 0, 0), _C("<", M + 1, 0, 0, _LOWEST)]
    m = int(m)
    return [_C(">=", M, m, 0 if _isx(p) else int(p), () if _isx(p) else pre), _C("<", M, m + 1, 0, _LOWEST)]


def _xrange(op: str, M: Any, m: Any, p: Any, pre: Tuple[Ident, ...], z: Tuple[Ident, ...]) -> List[Comparator]:
    xM = _isx(M)
    xm = xM or _isx(m)
    xp = xm or _isx(p)
    if op == "=" and xp:
        op = ""
    if xM:
        return [_C("<", 0, 0, 0, _LOWEST)] if op in (">", "<") else [ANY]
    M = int(M)
    if op and xp:
        m = 0 if xm else int(m)
        suffix = z
        if op == ">":
            op = ">="
            M, m = (M + 1, 0) if xm else (M, m + 1)
        elif op == "<=":
            op = "<"
            M, m = (M + 1, m) if xm else (M, m + 1)
        if op == "<":
            suffix = _LOWEST
        return [_C(op, M, m, 0, suffix)]
    if xm:
        return [_C(">=", M, 0, 0, z), _C("<", M + 1, 0, 0, _LOWEST)]
    if xp:
        return [_C(">=", M, int(m), 0, z), _C("<", M, int(m) + 1, 0, _LOWEST)]
    return [_C(op or "=", M, int(m), int(p), pre)]


def _hyphen(f: Tuple, t: Tuple, incpre: bool) -> List[Comparator]:
    z = _LOWEST if incpre else ()
    (fM, fm, fp, fpre), (tM, tm, tp, tpre) = f, t
    out: List[Comparator] = []
    if not _isx(fM):
        if _isx(fm):
            out.append(_C(">=", int(fM), 0, 0, z))
        elif _isx(fp):
            out.append(_C(">=", int(fM), int(fm), 0, z))
        else:
            out.append(_C(">=", int(fM), int(fm), int(fp), fpre or z))
    if not _isx(tM):
        if _isx(tm):
            out.append(_C("<", int(tM) + 1, 0, 0, _LOWEST))
        elif _isx(tp):
            out.append(_C("<", int(tM), int(tm) + 1, 0, _LOWEST))
        elif tpre:
            out.append(_C("<=", int(tM), int(tm), int(tp), tpre))
        elif incpre:
            out.append(_C("<", int(tM), int(tm), int(tp) + 1, _LOWEST))
        else:
            out.append(_C("<=", int(tM), int(tm), int(tp)))
    return out or [ANY]


def _pre_tuple(text: Optional[str]) -> Tuple[Ident, ...]:
    return tuple(_ident(part) for part in text.split(".")) if text else ()


def _token_note(tok: str, op: str, M: Any, m: Any, p: Any) -> str:
    if op == "^" and not _isx(M):
        if int(M) > 0 or _isx(m):
            return f"{tok}: the caret allows minor and patch updates within major version {M}."
        if int(m) > 0 or _isx(p):
            return f"{tok}: for 0.x versions the caret is stricter and allows only patch updates within 0.{m}."
        return f"{tok}: for 0.0.x versions the caret allows no updates, only 0.0.{p} itself."
    if op in ("~", "~>") and not _isx(M):
        if _isx(m):
            return f"{tok}: a tilde without a minor version allows any {M}.x.x."
        return f"{tok}: the tilde allows patch updates within {M}.{m}."
    if not op and not _isx(M) and (_isx(m) or _isx(p)):
        return f"{tok}: an X-range, any version that starts with {M}{'' if _isx(m) else '.' + str(m)}."
    return ""


@dataclass
class NpmRange:
    raw: str
    sets: List[List[Comparator]]
    notes: List[str]

    @property
    def desugared(self) -> str:
        return " || ".join(" ".join(str(c) for c in comps) for comps in self.sets)


def parse_npm_range(text: str, incpre: bool = False) -> NpmRange:
    raw = text.strip()
    notes: List[str] = []
    if re.search(r"~=|===|==|!=", raw):
        raise ValueError(f"'{raw}' looks like a PEP 440 specifier: use ecosystem='pypi'.")
    if "," in raw:
        notes.append("Commas were read as spaces: npm ranges join comparators with spaces (AND) and || (OR).")
        raw = raw.replace(",", " ")
    z = _LOWEST if incpre else ()
    sets: List[List[Comparator]] = []
    for part in re.split(r"\s*\|\|\s*", raw):
        part = re.sub(r"(~>|~|\^|>=|<=|>|<|=)\s+", r"\1", part.strip())
        hyphen = re.match(r"^(\S+)\s+-\s+(\S+)$", part)
        if hyphen:
            ends = [_PARTIAL_RE.match(side) for side in hyphen.groups()]
            if not all(ends):
                raise ValueError(f"'{part}' is not a valid hyphen range (e.g. 1.2.3 - 2.3.4).")
            f, t = ((e.group(1), e.group(2), e.group(3), _pre_tuple(e.group(4))) for e in ends)
            sets.append(_hyphen(f, t, incpre))
            notes.append(f"{part}: a hyphen range, inclusive at both ends (a partial upper end includes all of it).")
            continue
        comps: List[Comparator] = []
        for tok in part.split():
            match = _TOKEN_RE.match(tok)
            if not match:
                raise ValueError(f"'{tok}' is not a valid comparator (forms: 1.2.3, >=1.2.3, <2, ~1.2, ^1.2.3, 1.x, *, "
                                 "1.2.3 - 2.0.0, a || b).")
            op, M, m, p, pre = match.groups()
            pre_t = _pre_tuple(pre)
            if op in ("~", "~>"):
                comps.extend(_tilde(M, m, p, pre_t))
            elif op == "^":
                comps.extend(_caret(M, m, p, pre_t, z))
            else:
                comps.extend(_xrange(op or "", M, m, p, pre_t, z))
            note = _token_note(tok, op or "", M, m, p)
            if note and note not in notes:
                notes.append(note)
        if len(comps) > 1:
            comps = [c for c in comps if c.op] or [ANY]
        sets.append(comps or [ANY])
    return NpmRange(text.strip(), sets, notes)


def npm_test(rng: NpmRange, v: SemVer, incpre: bool) -> Tuple[bool, str]:
    reasons: List[str] = []
    for comps in rng.sets:
        failed = next((c for c in comps if not c.test(v)), None)
        if failed is not None:
            reasons.append(f"fails {failed}")
            continue
        if v.prerelease and not incpre:
            allowed = any(c.op and c.version and c.version.prerelease and c.version.core == v.core for c in comps)
            if not allowed:
                reasons.append(f"is a pre-release, and no comparator in '{' '.join(map(str, comps))}' names a "
                               f"pre-release of {v.core} (set include_prerelease=true to allow it)")
                continue
        return True, f"matches {' '.join(map(str, comps))}"
    return False, clip("; ".join(dict.fromkeys(reasons)), 240)


def _describe_set(comps: List[Comparator]) -> str:
    words = {">=": "at least", ">": "above", "<": "below", "<=": "at most", "=": "exactly"}
    phrases = []
    for c in comps:
        if not c.op or c.version is None:
            continue
        if c.op == "<" and str(c.version) == "0.0.0-0":
            return "no version at all"
        shown = c.version.core if c.op == "<" and c.version.prerelease == _LOWEST else str(c.version)
        phrases.append(f"{words[c.op]} {shown}")
    return " and ".join(phrases) if phrases else "any version"


def _npm_explain(rng: NpmRange, incpre: bool) -> str:
    out = [f"'{rng.raw}' means {rng.desugared}." if rng.raw != rng.desugared else f"'{rng.raw}' is a plain comparator set."]
    out.append("It matches " + "; or ".join(_describe_set(s) for s in rng.sets) + ".")
    out.extend(rng.notes)
    if any(c.op == "<" and c.version and c.version.prerelease == _LOWEST for s in rng.sets for c in s):
        out.append("An upper bound like <2.0.0-0 also excludes the pre-releases of 2.0.0.")
    if incpre:
        out.append("Pre-releases are included (include_prerelease=true).")
    else:
        cores = sorted({c.version.core for s in rng.sets for c in s if c.op and c.version and c.version.prerelease
                        and not (c.op == "<" and c.version.prerelease == _LOWEST)})
        if cores:
            out.append(f"Pre-release versions match only on {', '.join(cores)}, because a comparator names a "
                       "pre-release there.")
        else:
            out.append("Pre-release versions (with a -tag) never match unless include_prerelease=true.")
    return " ".join(out)


# --------------------------------------------------------------------------- #
# PEP 440
# --------------------------------------------------------------------------- #
_PEP_RE = re.compile(r"""^v?
    (?:(?P<epoch>[0-9]+)!)?
    (?P<release>[0-9]+(?:\.[0-9]+)*)
    (?P<pre>[-_.]?(?P<pre_l>alpha|a|beta|b|preview|pre|c|rc)[-_.]?(?P<pre_n>[0-9]+)?)?
    (?P<post>(?:-(?P<post_n1>[0-9]+))|(?:[-_.]?(?P<post_l>post|rev|r)[-_.]?(?P<post_n2>[0-9]+)?))?
    (?P<dev>[-_.]?(?P<dev_l>dev)[-_.]?(?P<dev_n>[0-9]+)?)?
    (?:\+(?P<local>[a-z0-9]+(?:[-_.][a-z0-9]+)*))?$""", re.VERBOSE | re.IGNORECASE)
_PRE_LABELS = {"alpha": "a", "a": "a", "beta": "b", "b": "b", "c": "rc", "rc": "rc", "pre": "rc", "preview": "rc"}


@dataclass(frozen=True)
class PepVersion:
    raw: str
    epoch: int
    release: Tuple[int, ...]
    pre: Optional[Tuple[str, int]] = None
    post: Optional[int] = None
    dev: Optional[int] = None
    local: Optional[Tuple[Ident, ...]] = None

    def __str__(self) -> str:
        text = (f"{self.epoch}!" if self.epoch else "") + ".".join(map(str, self.release))
        if self.pre:
            text += f"{self.pre[0]}{self.pre[1]}"
        if self.post is not None:
            text += f".post{self.post}"
        if self.dev is not None:
            text += f".dev{self.dev}"
        if self.local:
            text += "+" + ".".join(map(str, self.local))
        return text

    @property
    def is_prerelease(self) -> bool:
        return self.pre is not None or self.dev is not None

    def public(self) -> "PepVersion":
        return replace(self, local=None)

    def base(self) -> "PepVersion":
        return replace(self, pre=None, post=None, dev=None, local=None)

    @property
    def key(self) -> Tuple:
        release = list(self.release)
        while release and release[-1] == 0:
            release.pop()
        if self.pre is None and self.post is None and self.dev is not None:
            pre: Tuple = (0,)  # 1.0.dev0 sorts before 1.0a0
        else:
            pre = (2,) if self.pre is None else (1,) + self.pre
        post = (0,) if self.post is None else (1, self.post)
        dev = (2,) if self.dev is None else (1, self.dev)
        local = (0,) if self.local is None else (1, tuple((1, p, "") if isinstance(p, int) else (0, 0, p)
                                                          for p in self.local))
        return (self.epoch, tuple(release), pre, post, dev, local)


def parse_pep440(text: Any) -> PepVersion:
    raw = str(text or "").strip()
    if len(raw) > MAX_VERSION_CHARS:
        raise ValueError(f"A version may have at most {MAX_VERSION_CHARS} characters.")
    m = _PEP_RE.match(raw)
    if not m:
        raise ValueError(f"'{raw}' is not a valid PEP 440 version (e.g. 1.2.3, 2.0rc1, 1.0.post1, 1.0.dev3, 1!2.0, "
                         "1.0+local.7).")
    pre = (_PRE_LABELS[m.group("pre_l").lower()], int(m.group("pre_n") or 0)) if m.group("pre_l") else None
    post = int(m.group("post_n1") or m.group("post_n2") or 0) if m.group("post") else None
    dev = int(m.group("dev_n") or 0) if m.group("dev") else None
    local = None
    if m.group("local"):
        local = tuple(int(p) if p.isdigit() else p.lower() for p in re.split(r"[-_.]", m.group("local")))
    return PepVersion(raw, int(m.group("epoch") or 0), tuple(int(x) for x in m.group("release").split(".")),
                      pre, post, dev, local)


@dataclass(frozen=True)
class PepSpec:
    op: str
    text: str
    version: Optional[PepVersion]
    wildcard: bool = False

    def __str__(self) -> str:
        return f"{self.op}{self.text}"

    @property
    def allows_prereleases(self) -> bool:
        return self.op != "!=" and self.version is not None and not self.wildcard and self.version.is_prerelease


def parse_pep_spec(item: str) -> PepSpec:
    m = re.match(r"^\s*(~=|===|==|!=|<=|>=|<|>)\s*(.*?)\s*$", item)
    if not m:
        raise ValueError(f"'{item.strip()}' needs an operator (~=, ==, !=, <=, >=, <, >, ===), e.g. '=={item.strip()}'.")
    op, text = m.groups()
    if not text:
        raise ValueError(f"'{op}' needs a version after it.")
    if op == "===":
        try:
            version: Optional[PepVersion] = parse_pep440(text)
        except ValueError:
            version = None
        return PepSpec(op, text, version)
    if text.endswith(".*"):
        if op not in ("==", "!="):
            raise ValueError(f"'{op}{text}': a '.*' wildcard is only allowed with == and !=.")
        version = parse_pep440(text[:-2])
        if version.is_prerelease or version.post is not None or version.local:
            raise ValueError(f"'{op}{text}': '.*' must follow the release numbers directly, e.g. ==1.2.*.")
        return PepSpec(op, text, version, True)
    version = parse_pep440(text)
    if version.local and op not in ("==", "!="):
        raise ValueError(f"'{op}{text}': local versions (+...) are only allowed with == and !=.")
    if op == "~=" and len(version.release) < 2:
        raise ValueError(f"'~={text}' needs at least two release numbers, e.g. ~=2.2.")
    return PepSpec(op, text, version)


def parse_pep_specset(text: str) -> Tuple[List[PepSpec], Optional[str]]:
    raw = text.split(";", 1)[0].strip()  # drop environment markers
    if "||" in raw:
        raise ValueError("PEP 440 has no '||': commas mean AND; check alternatives with separate calls.")
    name = None
    named = re.match(r"^([A-Za-z][A-Za-z0-9._-]*)\s*(?:\[[^\]]*\])?\s*(?=[<>=!~(])", raw)
    if named:
        name, raw = named.group(1), raw[named.end():]
    raw = raw.strip()
    if raw.startswith("(") and raw.endswith(")"):
        raw = raw[1:-1]
    return [parse_pep_spec(item) for item in raw.split(",") if item.strip()], name


def _wild_match(prefix: PepVersion, v: PepVersion) -> bool:
    n = len(prefix.release)
    release = v.release + (0,) * max(0, n - len(v.release))
    return v.epoch == prefix.epoch and release[:n] == prefix.release


def pep_spec_match(spec: PepSpec, v: PepVersion) -> Tuple[bool, str]:
    op, sv = spec.op, spec.version
    if op == "===":
        t = spec.text.lower()
        return v.raw.lower() == t or str(v).lower() == t, ""
    assert sv is not None
    if op in ("==", "!="):
        if spec.wildcard:
            equal = _wild_match(sv, v)
        else:
            equal = (v if sv.local else v.public()).key == sv.key
        return (equal if op == "==" else not equal), ""
    if op == "~=":
        prefix = replace(sv.base(), release=sv.release[:-1])
        return v.public().key >= sv.key and _wild_match(prefix, v), ""
    if op in ("<=", ">="):
        c = _cmp(v.public().key, sv.key)
        return (c <= 0 if op == "<=" else c >= 0), ""
    same_base = v.base().key == sv.base().key
    if op == "<":
        if not v.key < sv.key:
            return False, ""
        if not sv.is_prerelease and v.is_prerelease and same_base:
            return False, f"<{spec.text} excludes pre-releases of {sv}"
        return True, ""
    if not v.key > sv.key:
        return False, ""
    if sv.post is None and v.post is not None and same_base:
        return False, f">{spec.text} excludes post-releases of {sv}"
    if v.local is not None and same_base:
        return False, f">{spec.text} excludes local versions of {sv}"
    return True, ""


def pep_contains(specs: List[PepSpec], v: PepVersion, incpre: bool) -> Tuple[bool, str]:
    for spec in specs:
        ok, why = pep_spec_match(spec, v)
        if not ok:
            return False, f"fails {spec}" + (f" ({why})" if why else "")
    if v.is_prerelease and not incpre and not any(s.allows_prereleases for s in specs):
        return False, ("is a pre-release, excluded because no specifier names a pre-release (pip needs --pre; or set "
                       "include_prerelease=true)")
    return True, "matches " + (", ".join(map(str, specs)) if specs else "the empty specifier")


def _pep_note(s: PepSpec) -> str:
    v = s.version
    if s.op == "===":
        return f"==={s.text}: arbitrary string equality, without normalization."
    assert v is not None
    if s.op == "~=":
        prefix = (f"{v.epoch}!" if v.epoch else "") + ".".join(map(str, v.release[:-1]))
        return f"~={s.text}: compatible release, the same as >={s.text}, =={prefix}.*."
    if s.wildcard:
        verb = "any version" if s.op == "==" else "every version except those"
        return f"{s.op}{s.text}: {verb} whose release starts with {v} (e.g. {v}, {v}.0, {v}.5, {v}.1.post1)."
    if s.op == "==":
        return (f"=={s.text}: exactly {v} (trailing zeros do not matter"
                + ("" if v.local else "; local labels like +build1 on candidates are ignored") + ").")
    if s.op == "!=":
        return f"!={s.text}: any version except {v}."
    if s.op in (">=", "<="):
        return f"{s.op}{s.text}: {v} or {'later' if s.op == '>=' else 'earlier'}."
    if s.op == "<":
        return f"<{s.text}: earlier than {v}" + ("" if v.is_prerelease else f", and not pre-releases of {v}") + "."
    return f">{s.text}: later than {v}" + ("" if v.post is not None else f", but not post-releases of {v}") + "."


def _pep_explain(specs: List[PepSpec], incpre: bool) -> str:
    if not specs:
        out = ["An empty specifier matches every final release."]
    else:
        out = (["All specifiers must match (commas mean AND)."] if len(specs) > 1 else []) + [_pep_note(s) for s in specs]
    if incpre:
        out.append("Pre-releases are included (include_prerelease=true).")
    elif any(s.allows_prereleases for s in specs):
        out.append("A specifier names a pre-release, so pre-releases and dev releases can match.")
    else:
        out.append("Pre-releases and dev releases (e.g. 2.0rc1, 2.0.dev1) are excluded unless a specifier names one "
                   "or include_prerelease=true.")
    return " ".join(out)


def pep_bump(v: PepVersion, kind: str, preid: str = "") -> PepVersion:
    label = _PRE_LABELS.get((preid or "").lower())
    if preid and not label:
        raise ValueError("For PyPI, preid must be a, b or rc (or alpha, beta, c, pre, preview).")
    release = list(v.release)

    def bumped(index: int) -> Tuple[int, ...]:
        rel = release + [0] * max(0, index + 1 - len(release))
        rel[index] += 1
        return tuple(rel[:index + 1] + [0] * (len(rel) - index - 1))

    final = PepVersion("", v.epoch, tuple(release))
    if kind in ("major", "minor", "patch"):
        index = ("major", "minor", "patch").index(kind)
        rel = release + [0] * max(0, index + 1 - len(release))
        if v.is_prerelease and v.post is None and all(x == 0 for x in rel[index + 1:]):
            return PepVersion("", v.epoch, tuple(rel))  # releasing the pre-release
        return PepVersion("", v.epoch, bumped(index))
    if kind in ("premajor", "preminor", "prepatch"):
        index = ("premajor", "preminor", "prepatch").index(kind)
        return PepVersion("", v.epoch, bumped(index), (label or "a", 1))
    if kind == "prerelease":
        if v.pre and v.dev is not None:
            return replace(final, pre=v.pre)
        if v.pre:
            if label and label != v.pre[0]:
                if label < v.pre[0]:
                    raise ValueError(f"'{label}' sorts before the current '{v.pre[0]}' pre-release.")
                return replace(final, pre=(label, 1))
            return replace(final, pre=(v.pre[0], v.pre[1] + 1))
        if v.dev is not None and v.post is None:
            return replace(final, pre=(label or "a", 1))
        return PepVersion("", v.epoch, bumped(2), (label or "a", 1))
    if kind == "post":
        return replace(final, pre=v.pre, post=(v.post + 1) if v.post is not None else 1)
    raise ValueError(f"Unknown bump '{kind}'.")


# --------------------------------------------------------------------------- #
# Semver_Tool
# --------------------------------------------------------------------------- #
_ACTIONS = {"parse": "parse", "validate": "parse", "normalize": "parse", "compare": "compare", "cmp": "compare",
            "sort": "sort", "satisfies": "satisfies", "satisfy": "satisfies", "check": "satisfies",
            "match": "satisfies", "test": "satisfies", "explain": "satisfies", "range": "satisfies",
            "max_satisfying": "max_satisfying", "maxsatisfying": "max_satisfying", "max": "max_satisfying",
            "latest": "max_satisfying", "bump": "bump", "inc": "bump", "increment": "bump", "next": "bump"}
BUMPS = ("major", "minor", "patch", "premajor", "preminor", "prepatch", "prerelease")


class Semver_Tool(BaseTool):
    tool_category = "Software engineering"
    load_with_all = False

    def __init__(self) -> None:
        super().__init__(
            tool_name="Semver_Tool",
            tool_description="Parses, compares, sorts and bumps version numbers and checks them against ranges, "
                             "offline: SemVer 2.0.0 with npm range syntax (^, ~, 1.x, *, hyphen ranges, ||, "
                             "pre-release rules) or Python PEP 440 versions and specifiers (~=, ==1.2.*, !=, ===, "
                             "epochs, pre/post/dev releases). Explains what a range allows (e.g. ^0.2.3 means "
                             ">=0.2.3 <0.3.0-0). It does not know which versions exist: get those from "
                             "Package_Intelligence_Tool first.",
            tool_version="1.0.0",
            input_types={
                "action": "str - parse | compare | sort | satisfies | max_satisfying | bump (default parse). "
                          "satisfies without versions just explains the range.",
                "versions": "list[str] or str - Versions, as a list or separated by commas/newlines.",
                "range": "str - npm range ('^1.2.3 || >=2.1.0 <3') or PEP 440 specifiers ('>=1.4,<2,!=1.5.0').",
                "ecosystem": "str - 'semver' / 'npm' (default) or 'pypi' (PEP 440).",
                "bump": "str - For action='bump': major | minor | patch | premajor | preminor | prepatch | "
                        "prerelease (PyPI also: post).",
                "preid": "str - Optional pre-release label for bumps, e.g. 'beta' (npm) or 'rc' (PyPI).",
                "include_prerelease": "bool - Let pre-releases match any range (default false).",
                "descending": "bool - For sort: highest first (default false).",
            },
            output_type="dict - Per action: 'results' (parse), 'comparisons' with result -1/0/1 and a reason "
                        "(compare), 'sorted' (sort), 'desugared', 'explanation' and per-version 'results' "
                        "(satisfies), 'max_satisfying' (max_satisfying), 'next' (bump); {'error': ...} on failure.",
            demo_commands=[
                {"command": 'execution = tool.execute(action="satisfies", range="^0.2.3", versions="0.2.5, 0.3.0, '
                            '0.2.4-beta.1")',
                 "description": "Explain a caret range on a 0.x version and check three versions."},
                {"command": 'execution = tool.execute(action="max_satisfying", range=">=1.4,<2,!=1.5.0", '
                            'versions=["1.4.2", "1.5.0", "1.6.0rc1", "1.9.1", "2.0.0"], ecosystem="pypi")',
                 "description": "Pick the newest PyPI version that a requirement allows."},
                {"command": 'execution = tool.execute(action="sort", versions=["1.0.0-rc.1", "1.0.0", '
                            '"1.0.0-beta.11", "1.0.0-beta.2"])',
                 "description": "Sort by SemVer precedence."},
                {"command": 'execution = tool.execute(action="bump", versions="1.2.3", bump="prerelease", '
                            'preid="beta")',
                 "description": "Next beta pre-release (1.2.4-beta.0)."},
            ],
            user_metadata={
                "limitation": "Implements node-semver 7 and PEP 440 / packaging rules itself; loose node-semver "
                              "mode, Cargo/Composer/Maven range syntaxes and npm dist-tags are not supported. "
                              "Bumps follow npm inc() rules (a minor bump of 1.1.0-rc.1 gives 1.1.0).",
                "best_practice": "Use ecosystem='pypi' for Python requirements. To recommend the next version from "
                                 "commit messages use Conventional_Commit_Tool.",
            },
        )

    def execute(self, action: str = "parse", versions: Any = None, range: str = "", ecosystem: str = "semver",
                bump: str = "", preid: str = "", include_prerelease: Any = False, version: str = "",
                descending: Any = False) -> Dict[str, Any]:
        act = re.sub(r"[\s-]+", "_", str(action or "parse").strip().lower())
        bump_kind = str(bump or "").strip().lower().replace("pre-release", "prerelease")
        if act in BUMPS or act == "post":
            act, bump_kind = "bump", bump_kind or act
        act = _ACTIONS.get(act, "")
        if not act:
            return error_result("Unknown action; use parse, compare, sort, satisfies, max_satisfying or bump.")
        eco_text = str(ecosystem or "semver").strip().lower()
        if eco_text in ("semver", "npm", "node", "js", "javascript", ""):
            eco = "semver"
        elif eco_text in ("pypi", "pip", "python", "pep440", "pep 440", "py"):
            eco = "pypi"
        else:
            return error_result("ecosystem must be 'semver' (npm rules) or 'pypi' (PEP 440).")
        items = _str_list(versions) + _str_list(version)
        if len(items) > MAX_VERSIONS:
            return error_result(f"At most {MAX_VERSIONS} versions per call (got {len(items)}).")
        range_text = str(range or "").strip()
        if len(range_text) > MAX_RANGE_CHARS:
            return error_result(f"The range may have at most {MAX_RANGE_CHARS} characters.")
        incpre = _as_bool(include_prerelease)
        parse = parse_semver if eco == "semver" else parse_pep440
        parsed: List[Tuple[str, Any, str]] = []
        for raw in items:
            try:
                parsed.append((raw, parse(raw), ""))
            except ValueError as exc:
                parsed.append((raw, None, str(exc)))
        valid = [(raw, obj) for raw, obj, _ in parsed if obj is not None]
        invalid = [{"input": raw, "error": err} for raw, obj, err in parsed if obj is None][:20]

        def cmp(a: Any, b: Any) -> int:
            return semver_compare(a, b) if eco == "semver" else _cmp(a.key, b.key)

        out: Dict[str, Any] = {"action": act, "ecosystem": eco}
        try:
            if act == "parse":
                if not items:
                    return error_result("Give one or more versions, e.g. versions='1.2.3-beta.1'.")
                out["results"] = [{"input": raw, "valid": False, "error": err} if obj is None
                                  else {"input": raw, "valid": True, **self._describe(obj)}
                                  for raw, obj, err in parsed[:SHOWN]]
                out.update(valid=len(valid), invalid=len(items) - len(valid))
            elif act in ("compare", "sort"):
                if len(valid) < (2 if act == "compare" else 1):
                    return error_result(f"{act} needs at least {2 if act == 'compare' else 1} valid versions.",
                                        invalid=invalid)
                if act == "compare":
                    first_raw, first = valid[0]
                    comps = []
                    for raw, obj in valid[1:SHOWN + 1]:
                        c = cmp(first, obj)
                        reason = _semver_reason(first, obj) if eco == "semver" else self._pep_reason(first, obj)
                        comps.append({"a": first_raw, "b": raw, "result": c,
                                      "relation": f"{first_raw} {'<' if c < 0 else '>' if c > 0 else '=='} {raw}",
                                      "reason": reason})
                    out["comparisons"] = comps
                    if len(comps) == 1:
                        out.update({k: comps[0][k] for k in ("result", "relation", "reason")})
                key = functools.cmp_to_key(lambda x, y: cmp(x[1], y[1]))
                ordered = [raw for raw, _ in sorted(valid, key=key, reverse=_as_bool(descending))]
                if act == "sort":
                    out.update(sorted=ordered, descending=_as_bool(descending))
                else:
                    out.update(highest=ordered[-1], lowest=ordered[0])
            elif act in ("satisfies", "max_satisfying"):
                if not range_text:
                    return error_result("Give a range, e.g. range='^1.2.3' (npm) or range='>=1.4,<2' (pypi).")
                if eco == "semver":
                    rng = parse_npm_range(range_text, incpre)
                    out.update(range=range_text, desugared=rng.desugared, explanation=_npm_explain(rng, incpre))

                    def test(obj: Any, pre: bool) -> Tuple[bool, str]:
                        return npm_test(rng, obj, pre)
                else:
                    specs, name = parse_pep_specset(range_text)
                    out.update(range=range_text, specifiers=[str(s) for s in specs],
                               explanation=_pep_explain(specs, incpre))
                    if name:
                        out["package"] = name

                    def test(obj: Any, pre: bool) -> Tuple[bool, str]:
                        return pep_contains(specs, obj, pre)
                checks = [(raw, obj) + test(obj, incpre) for raw, obj in valid]
                matching = [(raw, obj) for raw, obj, ok, _ in checks if ok]
                if act == "satisfies":
                    if checks:
                        out["results"] = [{"version": raw, "satisfies": ok, "reason": why}
                                          for raw, _, ok, why in checks[:SHOWN]]
                        out["satisfying_count"] = len(matching)
                        if len(checks) == 1:
                            out["satisfies"] = checks[0][2]
                else:
                    if not valid:
                        return error_result("max_satisfying needs versions to choose from.", invalid=invalid)
                    if not matching and eco == "pypi" and not incpre:
                        matching = [(raw, obj) for raw, obj in valid if test(obj, True)[0]]
                        if matching:
                            out["note"] = ("Only pre-releases match; packaging's SpecifierSet.filter falls back to "
                                           "them when nothing else matches.")
                    key = functools.cmp_to_key(lambda x, y: cmp(x[1], y[1]))
                    ranked = [raw for raw, _ in sorted(matching, key=key, reverse=True)]
                    out["max_satisfying"] = ranked[0] if ranked else None
                    out["satisfying"] = ranked[:SHOWN]
                    if not ranked:
                        out["note"] = "No given version satisfies the range."
            else:  # bump
                if bump_kind == "pre":
                    bump_kind = "prerelease"
                allowed = BUMPS + (("post",) if eco == "pypi" else ())
                if bump_kind not in allowed:
                    return error_result(f"Give bump as one of {', '.join(allowed)}.")
                if not items:
                    return error_result("Give the version to bump, e.g. versions='1.2.3'.")
                preid_text = str(preid or "").strip()
                if eco == "semver" and preid_text and not re.fullmatch(_PRE_ID, preid_text):
                    return error_result("preid must be a SemVer identifier such as 'beta' or 'rc'.")
                results = []
                for raw, obj, err in parsed[:SHOWN]:
                    if obj is None:
                        results.append({"version": raw, "error": err})
                        continue
                    new = semver_bump(obj, bump_kind, preid_text) if eco == "semver" else pep_bump(obj, bump_kind,
                                                                                                    preid_text)
                    results.append({"version": raw, "bump": bump_kind, "next": str(new)})
                if len(results) == 1:
                    if "error" in results[0]:
                        return error_result(results[0]["error"])
                    out.update(results[0])
                else:
                    out["results"] = results
        except ValueError as exc:
            return error_result(str(exc))
        if invalid and act != "parse":
            out["invalid"] = invalid
        return out

    @staticmethod
    def _describe(obj: Any) -> Dict[str, Any]:
        if isinstance(obj, SemVer):
            return {"normalized": str(obj), "major": obj.major, "minor": obj.minor, "patch": obj.patch,
                    "prerelease": list(obj.prerelease), "build": list(obj.build),
                    "is_prerelease": bool(obj.prerelease)}
        return {"normalized": str(obj), "epoch": obj.epoch, "release": list(obj.release),
                "pre": f"{obj.pre[0]}{obj.pre[1]}" if obj.pre else None, "post": obj.post, "dev": obj.dev,
                "local": ".".join(map(str, obj.local)) if obj.local else None, "public": str(obj.public()),
                "base_version": str(obj.base()), "is_prerelease": obj.is_prerelease,
                "is_postrelease": obj.post is not None}

    @staticmethod
    def _pep_reason(a: PepVersion, b: PepVersion) -> str:
        names = ("epoch", "release numbers (trailing zeros ignored)", "pre-release", "post-release", "dev-release",
                 "local label")
        for name, x, y in zip(names, a.key, b.key, strict=False):
            if x != y:
                if name == "pre-release" and (x[0] == 0 or y[0] == 0):
                    return "a dev release without a pre-release tag sorts before the pre-releases of its version"
                if name == "pre-release":
                    return "a pre-release sorts before the final release" if 2 in (x[0], y[0]) else \
                        "the pre-releases differ (a < b < rc, then by number)"
                return f"they differ first in the {name}"
        return "equal under PEP 440 (same normalized version)"


# --------------------------------------------------------------------------- #
# Conventional Commits
# --------------------------------------------------------------------------- #
CC_SPEC = "https://www.conventionalcommits.org/en/v1.0.0/"
DEFAULT_TYPES = ["feat", "fix", "docs", "style", "refactor", "perf", "test", "build", "ci", "chore", "revert"]
_ALIASES = {"feature": "feat", "features": "feat", "bug": "fix", "bugfix": "fix", "hotfix": "fix", "fixes": "fix",
            "fixed": "fix", "doc": "docs", "documentation": "docs", "tests": "test", "testing": "test",
            "performance": "perf", "refactoring": "refactor", "formatting": "style", "format": "style",
            "deps": "chore", "release": "chore", "misc": "chore", "chores": "chore"}
_HEADER_RE = re.compile(r"^(?P<type>[A-Za-z][A-Za-z0-9_-]*)(?P<sp1>\s*)(?P<bang1>!?)(?P<sp2>\s*)"
                        r"(?:(?P<open>[(\[{])(?P<scope>[^)\]}]*)(?P<close>[)\]}]?))?"
                        r"(?P<sp3>\s*)(?P<bang2>!?)(?P<sp4>\s*)(?P<sep>:)?(?P<sp5>[ \t]*)(?P<desc>.*)$")
_FOOTER_RE = re.compile(r"^(BREAKING CHANGE|BREAKING-CHANGE|[A-Za-z][A-Za-z0-9-]*)(: | #)(.*)$")
_BREAKING_LIKE = re.compile(r"^breaking(?:[ _-]?changes?)?\s*[:!-]", re.I)
_IGNORED = [
    (re.compile(r"^Merge (pull request|branch|remote-tracking branch|tag|commit|(?:\S+ )?into)\b|^Merged? .+ into \S"),
     "merge commit"),
    (re.compile(r"^(Automatic merge|Auto-merged)\b"), "automatic merge commit"),
    (re.compile(r"^(fixup|squash|amend)! "), "fixup/squash commit"),
    (re.compile(r'^Revert "'), "git revert commit (Conventional style: 'revert: <header>')"),
]
_GUESS = [
    (r"^revert", "revert"),
    (r"\b(readme|docs?|documentation|docstrings?|changelog|typos?)\b", "docs"),
    (r"^(tests?|tested|testing)\b|\bunit tests?\b", "test"),
    (r"^(fix(es|ed|ing)?|resolve[sd]?|correct(s|ed)?|repair(s|ed)?)\b|\b(bugs?|crash(es)?)\b", "fix"),
    (r"^(optimi[sz]e[sd]?|speed|faster)\b|\bperformance\b", "perf"),
    (r"^(refactor\w*|restructure[sd]?|rename[sd]?|move[sd]?|extract(s|ed)?|simplif\w+|clean ?up|remove[sd]?|"
     r"delete[sd]?|drop(s|ped)?)\b", "refactor"),
    (r"^(format(s|ted)?|lint(ed)?|reformat\w*|whitespace)\b", "style"),
    (r"\b(ci|workflows?|github actions|pipeline)\b", "ci"),
    (r"^(bump(s|ed)?|upgrade[sd]?|update[sd]?)\b.*\b(deps?|dependenc(y|ies)|packages?|requirements)\b", "chore"),
    (r"\b(dockerfile|makefile|webpack|setup\.py|pyproject)\b", "build"),
    (r"^(add(s|ed|ing)?|implement(s|ed)?|introduce[sd]?|create[sd]?|support(s|ed)?|new|allow(s|ed)?|enable[sd]?|"
     r"improve[sd]?|update[sd]?|change[sd]?)\b", "feat"),
]
_IMPERATIVE = {"added": "add", "adds": "add", "fixed": "fix", "fixes": "fix", "updated": "update",
               "updates": "update", "removed": "remove", "removes": "remove", "changed": "change",
               "changes": "change", "improved": "improve", "improves": "improve", "implemented": "implement",
               "refactored": "refactor", "renamed": "rename", "moved": "move", "deleted": "delete",
               "created": "create", "bumped": "bump", "upgraded": "upgrade", "replaced": "replace",
               "dropped": "drop", "optimized": "optimize", "resolved": "resolve", "allowed": "allow"}


def _normalize_type(word: str, allowed: List[str]) -> Optional[str]:
    low = word.lower()
    if low in allowed:
        return low
    alias = _ALIASES.get(low)
    if alias in allowed:
        return alias
    close = difflib.get_close_matches(low, allowed, n=1, cutoff=0.6)
    return close[0] if close else None


def _clean_desc(text: str) -> str:
    text = re.sub(r"\s+", " ", text).strip().rstrip(".").strip()
    if len(text) > 1 and text[0].isupper() and text[1].islower():
        text = text[0].lower() + text[1:]
    return text


def _guess_type(header: str, allowed: List[str]) -> Tuple[str, str]:
    low = header.lower()
    guess = next((t for pattern, t in _GUESS if t in allowed and re.search(pattern, low)), None)
    guess = guess or ("chore" if "chore" in allowed else allowed[0])
    words = header.split()
    if words:
        words[0] = _IMPERATIVE.get(words[0].lower(), words[0])
        if words[0].lower() == guess and len(words) > 1:  # "Fix crash" -> "fix: crash"
            words = words[1:]
    return guess, _clean_desc(" ".join(words)) or "describe the change"


def _analyse_header(header: str, allowed: List[str], max_len: int, errors: List[str],
                    warnings: List[str]) -> Dict[str, Any]:
    info: Dict[str, Any] = {"type": None, "scope": None, "breaking": False, "description": header}
    if max_len and len(header) > max_len:
        warnings.append(f"The header has {len(header)} characters; keep it within {max_len}.")
    m = _HEADER_RE.match(header[:1000])
    g = m.groupdict() if m else {}
    word = g.get("type") or ""
    bang = bool(g.get("bang1") or g.get("bang2"))
    prefixed = bool(g.get("sep") or g.get("open") or (bang and _normalize_type(word, allowed))
                    or word.lower() in allowed)
    if not prefixed:
        errors.append("The header has no type prefix: start it with a type and ': ', e.g. 'feat: add login page' "
                      "or 'fix(parser): handle empty input'.")
        guessed, desc = _guess_type(header, allowed)
        info["suggested_header"] = f"{guessed}: {desc}"
        info["note"] = "The suggested type was guessed from keywords; use feat or fix if behaviour changes."
        return info
    open_, scope, sep, desc = g["open"], g["scope"], g["sep"], g["desc"] or ""
    if (g["sp1"] and (g["bang1"] or open_ or g["bang2"] or sep)) or (g["sp2"] and (open_ or g["bang2"] or sep)) \
            or (g["sp3"] and (g["bang2"] or sep)) or (g["sp4"] and sep):
        errors.append("Remove the spaces between the type, scope, '!' and ':' (e.g. 'feat(api)!: ...').")
    if open_ and open_ != "(":
        errors.append("Put the scope in parentheses: 'type(scope): ...', not brackets.")
    elif open_ and g["close"] != ")":
        errors.append("The scope's closing parenthesis is missing.")
    if open_ and not (scope or "").strip():
        errors.append("The scope is empty: remove '()' or name a section, e.g. 'fix(parser): ...'.")
    elif scope and re.search(r"\s", scope.strip()):
        warnings.append("The scope contains spaces; use a noun such as 'api' or 'user-profile'.")
    if g["bang1"] and open_:
        errors.append("Put '!' right before the colon, after the scope: 'feat(api)!: ...'.")
    if not sep:
        if desc.lstrip().startswith(("-", "\u2013", "\u2014")):
            errors.append("Separate type and description with ': ' (colon and space), not a dash.")
        else:
            errors.append("A colon and a space must follow the type/scope: 'type(scope): description'.")
        desc = desc.lstrip(" -\u2013\u2014")
    elif desc and not g["sp5"]:
        errors.append("Add a space after the colon: 'feat: add x', not 'feat:add x'.")
    elif len(g["sp5"]) > 1 or "\t" in g["sp5"]:
        warnings.append("Use exactly one space after the colon.")
    desc = desc.strip()
    if not desc:
        errors.append("The description after ': ' is empty.")
    low = word.lower()
    stype = _normalize_type(word, allowed)
    if low not in allowed:
        errors.append(f"The type '{word}' is not one of the allowed types ({', '.join(allowed)})."
                      + (f" Did you mean '{stype}'?" if stype else ""))
        stype = stype or _guess_type(desc, allowed)[0]
    elif word != low:
        warnings.append(f"Write the type in lower case: '{low}'.")
    if desc.endswith("."):
        warnings.append("Do not end the description with a period.")
    if len(desc) > 1 and desc[0].isupper() and desc[1].islower():
        warnings.append("Start the description with a lower-case letter ('add ...', not 'Add ...').")
    sscope = re.sub(r"\s+", "-", scope.strip()) if scope and scope.strip() else ""
    info.update(type=low, scope=sscope or None, breaking=bang, description=desc, normalized_type=stype,
                suggested_header=f"{stype}{f'({sscope})' if sscope else ''}{'!' if bang else ''}: "
                                 f"{_clean_desc(desc) or 'describe the change'}")
    return info


def analyse_commit(message: str, allowed: List[str], max_len: int = 100) -> Dict[str, Any]:
    lines = [line.rstrip() for line in str(message)[:20000].replace("\r\n", "\n").replace("\r", "\n").split("\n")]
    lines = [line for line in lines if not re.match(r"^#( |$)", line)]  # git comment lines
    while lines and not lines[0].strip():
        lines.pop(0)
    while lines and not lines[-1].strip():
        lines.pop()
    if not lines:
        return {"header": "", "valid": False, "errors": ["The commit message is empty."]}
    header = lines[0].strip()
    for pattern, reason in _IGNORED:
        if pattern.search(header):
            return {"header": clip(header, 200), "valid": True, "ignored": True, "reason": reason}
    errors: List[str] = []
    warnings: List[str] = []
    info = _analyse_header(header, allowed, max_len, errors, warnings)
    rest = lines[1:]
    if rest and rest[0].strip():
        errors.append("Leave one blank line between the header and the body.")
    paragraphs: List[List[Tuple[int, str]]] = []
    current: List[Tuple[int, str]] = []
    for index, line in enumerate(rest):
        if line.strip():
            current.append((index, line))
        elif current:
            paragraphs.append(current)
            current = []
    if current:
        paragraphs.append(current)

    def footer_start(p: List[Tuple[int, str]]) -> bool:
        return bool(_FOOTER_RE.match(p[0][1]))

    start = next((i for i in range(len(paragraphs)) if all(footer_start(q) for q in paragraphs[i:])), None)
    if start is None:
        start = next((i for i, p in enumerate(paragraphs) if re.match(r"^BREAKING[ -]CHANGE: ", p[0][1])), None)
    footers: List[Dict[str, str]] = []
    footer_lines = set()
    for p in paragraphs[start:] if start is not None else []:
        for index, line in p:
            footer_lines.add(index)
            fm = _FOOTER_RE.match(line)
            if fm:
                footers.append({"token": fm.group(1), "value": fm.group(3)})
            elif footers:
                footers[-1]["value"] += "\n" + line
    breaking = bool(info.get("breaking"))
    for f in footers:
        if f["token"] in ("BREAKING CHANGE", "BREAKING-CHANGE"):
            breaking = True
            if not f["value"].strip():
                errors.append("The BREAKING CHANGE footer needs a description after ': '.")
    for index, line in enumerate(rest):
        text = line.strip()
        if _BREAKING_LIKE.match(text) and not re.match(r"^BREAKING[ -]CHANGE: \S", line):
            errors.append(f"Write breaking changes as 'BREAKING CHANGE: <description>' (upper case, colon, space), "
                          f"not '{clip(text, 30)}'.")
            breaking = True
        elif re.match(r"^BREAKING[ -]CHANGE: ", line) and index not in footer_lines:
            errors.append("'BREAKING CHANGE:' must start a footer paragraph at the end, after a blank line.")
            breaking = True
        elif re.match(r"^[A-Z][a-z]+(?:[ -][a-z]+)* by: \S", line) and " " in line.split(":")[0]:
            warnings.append(f"Footer tokens use '-' instead of spaces: '{line.split(':')[0].replace(' ', '-')}: ...'.")
    body = "\n\n".join("\n".join(line for _, line in p) for p in (paragraphs[:start] if start is not None
                                                                  else paragraphs))
    result: Dict[str, Any] = {"header": clip(header, 200), "valid": not errors, "type": info.get("type"),
                              "scope": info.get("scope"), "breaking": breaking,
                              "description": clip(info.get("description"), 200)}
    if body:
        result["body"] = clip(body, 300)
    if footers:
        result["footers"] = [{"token": f["token"], "value": clip(f["value"].strip(), 200)} for f in footers[:10]]
    if errors:
        result["errors"] = errors
    if warnings:
        result["warnings"] = warnings
    if (errors or warnings) and info.get("suggested_header") and info["suggested_header"] != header:
        result["suggested_header"] = info["suggested_header"]
        if info.get("note"):
            result["note"] = info["note"]
    result["_type"] = info.get("normalized_type")
    return result


def recommend_bump(results: List[Dict[str, Any]], current_version: str = "") -> Dict[str, Any]:
    """semantic-release defaults: breaking -> major, feat -> minor, fix/perf/revert -> patch, others none."""
    level = 0
    counts = {"breaking": 0, "feat": 0, "fix": 0, "perf": 0, "revert": 0, "other": 0, "skipped": 0}
    for r in results:
        if r.get("ignored"):
            continue
        typ = r.get("_type")
        if not typ:
            counts["skipped"] += 1
            continue
        if r.get("breaking"):
            counts["breaking"] += 1
            level = 3
        if typ in counts and typ not in ("breaking", "other", "skipped"):
            counts[typ] += 1
            level = max(level, 2 if typ == "feat" else 1)
        elif not r.get("breaking"):
            counts["other"] += 1
    bump = ["none", "patch", "minor", "major"][level]
    out: Dict[str, Any] = {"bump": bump, "counts": {k: v for k, v in counts.items() if v},
                           "rules": "breaking -> major (minor before 1.0.0), feat -> minor, fix/perf/revert -> patch, "
                                    "other types -> no release (semantic-release defaults)"}
    text = str(current_version or "").strip()
    if text:
        cleaned = re.sub(r"^[vV=]+", "", text)
        if re.fullmatch(r"\d+(\.\d+)?", cleaned):
            cleaned = ".".join((cleaned.split(".") + ["0", "0"])[:3])
        current = parse_semver(cleaned)
        effective = "minor" if bump == "major" and current.major == 0 else bump
        nxt = current if effective == "none" else semver_bump(current, effective)
        out.update(current_version=text, effective_bump=effective, next_version=str(nxt))
        if text[:1] in "vV":
            out["next_tag"] = text[0] + str(nxt)
    return out


# --------------------------------------------------------------------------- #
# Reading commits from text
# --------------------------------------------------------------------------- #
_ONELINE_RE = re.compile(r"^[*|\\/ ]*([0-9a-f]{7,40})\s+(.*)$")
_DECORATION_RE = re.compile(r"^\(([^)]*)\)\s+(.*)$")
_HEADERISH = re.compile(r"^[A-Za-z]+(\([^)]*\))?!?:\s")


def _split_sha(text: str) -> Tuple[Optional[str], str]:
    first, _, rest = text.strip().partition("\n")
    sha = None
    m = _ONELINE_RE.match(first)
    if m:
        sha, first = m.group(1), m.group(2)
    else:
        first = re.sub(r"^\s*(?:[-*+]|\d+[.)])\s+", "", first)
    d = _DECORATION_RE.match(first)
    if d and re.search(r"HEAD|tag: |->|origin/|upstream/|, ", d.group(1)):
        first = d.group(2)
    return sha, first.strip() + ("\n" + rest if rest else "")


def _from_item(item: Any) -> Optional[Tuple[Optional[str], str, bool]]:
    if isinstance(item, dict):
        commit = item.get("commit") if isinstance(item.get("commit"), dict) else {}
        message = item.get("message") or commit.get("message") or item.get("subject") or item.get("title") or ""
        sha = item.get("sha") or item.get("hash") or item.get("id")
        return (str(sha) if sha else None, str(message), len(item.get("parents") or []) > 1) if message else None
    if item is None or not str(item).strip():
        return None
    return _split_sha(str(item)) + (False,)


def parse_commits(value: Any, per_line: bool) -> List[Tuple[Optional[str], str, bool]]:
    """Commits from a list, JSON list, full `git log`, '---'-separated blocks, or lines (`git log --oneline`)."""
    if isinstance(value, str):
        listed = _json_list(value)
        if listed is not None:
            value = listed
    if isinstance(value, (list, tuple)):
        return [c for c in (_from_item(item) for item in value) if c]
    text = str(value or "")
    if re.search(r"^commit [0-9a-f]{7,40}\b", text, re.M):
        out = []
        for block in re.split(r"^(?=commit [0-9a-f]{7,40}\b)", text, flags=re.M):
            lines = block.strip("\n").splitlines()
            m = re.match(r"commit ([0-9a-f]{7,40})", lines[0]) if lines else None
            if not m:
                continue
            start = next((i for i, line in enumerate(lines) if not line.strip()), len(lines))
            msg = "\n".join(line[4:] if line.startswith("    ") else line for line in lines[start + 1:]).strip()
            if msg:
                out.append((m.group(1), msg, any(line.startswith("Merge: ") for line in lines[1:start])))
        return out
    if re.search(r"^\s*(-{3,}|={3,})\s*$", text, re.M):
        blocks = re.split(r"^\s*(?:-{3,}|={3,})\s*$", text, flags=re.M)
        return [_split_sha(b) + (False,) for b in blocks if b.strip()]
    lines = [line for line in text.splitlines() if line.strip()]
    if not per_line and len(lines) > 1 and not re.search(r"\S[ \t]*\n\s*\n\s*\S", text):
        per_line = all(_ONELINE_RE.match(line) or _HEADERISH.match(line.strip())
                       or any(p.search(line.strip()) for p, _ in _IGNORED) for line in lines)
    if per_line:
        return [_split_sha(line) + (False,) for line in lines]
    return [(None, text, False)] if text.strip() else []


class Conventional_Commit_Tool(BaseTool):
    tool_category = "Software engineering"
    load_with_all = False

    def __init__(self) -> None:
        super().__init__(
            tool_name="Conventional_Commit_Tool",
            tool_description="Validates commit messages against Conventional Commits 1.0.0 (type(scope)!: "
                             "description, blank line, body, footers such as BREAKING CHANGE) and lists each problem "
                             "with a suggested corrected header. Given several messages and current_version it "
                             "recommends the semver bump and next version. Offline; to write a new message from a "
                             "diff use Commit_Message_Writer_Tool.",
            tool_version="1.0.0",
            input_types={
                "messages": "list[str] or str - Commit messages. A string is one message, unless it is `git log "
                            "--oneline` output or one header per line.",
                "current_version": "str - Optional current version, e.g. '1.4.2' or 'v0.3.1', to compute the next.",
                "allowed_types": "list[str] or str - Allowed types (default feat, fix, docs, style, refactor, perf, "
                                 "test, build, ci, chore, revert).",
                "max_header_length": "int - Warn above this header length (default 100; 0 turns it off).",
            },
            output_type="dict - {'results': [{'header', 'valid', 'type', 'scope', 'breaking', 'errors', "
                        "'warnings', 'suggested_header', ...}], 'summary': {...}, 'release': {'bump', "
                        "'next_version', ...}}; {'error': ...} on failure.",
            demo_commands=[
                {"command": 'execution = tool.execute(messages="Added dark mode.")',
                 "description": "Check one message; returns errors and a suggested header like 'feat: add dark "
                                "mode'."},
                {"command": 'execution = tool.execute(messages=["feat(api): add search endpoint", "fix: handle '
                            'empty query", "feat!: drop Node 16 support"], current_version="1.4.2")',
                 "description": "Validate a release's commits and get the next version (2.0.0)."},
            ],
            user_metadata={
                "limitation": "Rule checks follow the spec plus common commitlint conventions (lower-case type and "
                              "description start, no trailing period) reported as warnings. Merge, fixup and git "
                              "revert commits are ignored. Suggested types for messages without a prefix are guesses.",
                "best_practice": "Pass all commits since the last tag with current_version to plan a release; then "
                                 "render notes with Changelog_Generator_Tool.",
            },
        )

    def execute(self, messages: Any = None, current_version: str = "", allowed_types: Any = None,
                max_header_length: Any = 100, message: str = "") -> Dict[str, Any]:
        commits = parse_commits(messages, per_line=False) + parse_commits(message, per_line=False)
        if not commits:
            return error_result("Give one or more commit messages, e.g. messages='feat(parser): add arrays'.")
        if len(commits) > 300:
            return error_result(f"At most 300 messages per call (got {len(commits)}).")
        allowed = [t.lower() for t in _str_list(allowed_types)] or list(DEFAULT_TYPES)
        if len(allowed) > 50 or not all(re.fullmatch(r"[a-z][a-z0-9-]*", t) for t in allowed):
            return error_result("allowed_types must be up to 50 lower-case words, e.g. 'feat,fix,docs'.")
        try:
            max_len = max(0, min(int(float(max_header_length)), 1000))
        except (TypeError, ValueError):
            max_len = 100
        results = [analyse_commit(msg, allowed, max_len) for _, msg, _ in commits]
        out: Dict[str, Any] = {
            "results": [{k: v for k, v in r.items() if not k.startswith("_")} for r in results[:SHOWN]],
            "summary": {"messages": len(results), "valid": sum(1 for r in results if r["valid"] and not r.get("ignored")),
                        "invalid": sum(1 for r in results if not r["valid"]),
                        "ignored": sum(1 for r in results if r.get("ignored"))},
            "source": CC_SPEC,
        }
        if len(results) == 1:
            out["valid"] = results[0]["valid"]
        if str(current_version or "").strip() or len(results) > 1:
            try:
                out["release"] = recommend_bump(results, current_version)
            except ValueError as exc:
                return error_result(f"current_version: {exc}")
        return out


# --------------------------------------------------------------------------- #
# Changelog
# --------------------------------------------------------------------------- #
SECTIONS = ["Added", "Changed", "Deprecated", "Removed", "Fixed", "Security"]
GITHUB_API = "https://api.github.com"
_TYPE_SECTION = {"feat": "Added", "feature": "Added", "add": "Added", "fix": "Fixed", "bugfix": "Fixed",
                 "bug": "Fixed", "hotfix": "Fixed", "perf": "Changed", "refactor": "Changed", "revert": "Changed",
                 "change": "Changed", "improvement": "Changed", "enhancement": "Changed", "deprecate": "Deprecated",
                 "remove": "Removed", "security": "Security", "sec": "Security"}
_INTERNAL_TYPES = {"docs", "doc", "style", "test", "tests", "build", "ci", "chore", "deps", "release", "wip"}
_NOISE = [p for p, _ in _IGNORED[:3]] + [
    re.compile(r"^(wip|work in progress)\b|^\W*$", re.I),
    re.compile(r"^(initial commit|first commit|init|initial import)$", re.I),
    re.compile(r"^(chore|build|ci)(\([^)]*\))?!?:\s*(release|bump version|prepare release|version bump|v?\d+\.\d+)",
               re.I),
    re.compile(r"^(release|releasing|bump version|version bump|bump to|prepare (for )?release)\b.*\d", re.I),
    re.compile(r"^v?\d+\.\d+(\.\d+)?([-+.]\S*)?$"),
    re.compile(r"^(Update|Create|Delete|Rename) [\w./-]+\.\w{1,8}$|^Add files via upload$"),
]
_SEC_ID = re.compile(r"\b(CVE-\d{4}-\d{3,}|GHSA(-[0-9a-z]{4}){3})\b", re.I)
_SEC_STRONG = re.compile(r"\b(vulnerabilit(y|ies)|vulnerable|security (fix|patch|issue|advisory|update))\b", re.I)
_SEC_WEAK = re.compile(r"\b(security|xss|csrf|ssrf|rce|injection|sanitiz\w*|exploit\w*)\b", re.I)
_DEPRECATE = re.compile(r"\bdeprecat(e|es|ed|ing)\b", re.I)
_REMOVE = re.compile(r"^(remove[sd]?|delete[sd]?|drop(s|ped)?)\b|\b(no longer supports?|drop(s|ped)? support|"
                     r"remove[sd]? support)\b", re.I)
_FIXED = re.compile(r"^(fix(es|ed|ing)?|resolve[sd]?|correct(s|ed)?|repair(s|ed)?|patch(es|ed)?|prevent(s|ed)?|"
                    r"handle[sd]?|avoid(s|ed)?)\b|\b(bugs?|crash(es|ing)?|regression)\b", re.I)
_ADDED = re.compile(r"^(add(s|ed|ing)?|implement(s|ed)?|introduce[sd]?|create[sd]?|support(s|ed)?|new|allow(s|ed)?|"
                    r"enable[sd]?|provide[sd]?|expose[sd]?)\b", re.I)
_INTERNAL = re.compile(r"\b(readme|docs|documentation|docstrings?|typos?|changelog|unit tests?|tests|test (suite|"
                       r"coverage|cases?)|ci|workflows?|github actions|lint(ing|er)?|formatting|prettier|eslint|"
                       r"flake8|ruff|gitignore|dependabot|pre-commit)\b|^(tests?|format(ted)?|reformat(ted)?)\b|"
                       r"^(bump(s|ed)?|upgrade[sd]?|update[sd]?)\b.*\b(deps|dependenc(y|ies)|requirements|lock ?file)\b|"
                       r"^bump(s|ed)? \S+ from \S+ to \S+", re.I)
_CC_LOOSE = re.compile(r"^(?P<type>[A-Za-z]+)(?:\((?P<scope>[^)]*)\))?(?P<bang>!)?:\s*(?P<desc>\S.*)$")
_REVERT = re.compile(r'^Revert "(?P<a>.+)"$|^revert(?:\([^)]*\))?!?:\s*(?P<b>.+)$', re.I)


def _section(header: str, body: str) -> Tuple[str, Optional[str], Optional[str], str, bool]:
    """(section or 'internal', conventional type, scope, description, breaking) for one commit."""
    m = _CC_LOOSE.match(header)
    if m:
        t, desc = m.group("type").lower(), m.group("desc")
        fixlike = t in ("fix", "bugfix", "bug", "hotfix")
        if t in _TYPE_SECTION or t in _INTERNAL_TYPES:
            if t in ("security", "sec") or _SEC_ID.search(header + "\n" + body) or \
                    ((fixlike or t in _INTERNAL_TYPES) and _SEC_STRONG.search(desc)) or (fixlike and _SEC_WEAK.search(desc)):
                section = "Security"
            elif t in _INTERNAL_TYPES:
                section = "internal"
            else:
                section = _TYPE_SECTION[t]
                if section in ("Added", "Changed"):
                    section = "Deprecated" if _DEPRECATE.search(desc) else "Removed" if _REMOVE.search(desc) else section
            return section, t, (m.group("scope") or "").strip() or None, desc, bool(m.group("bang"))
    if _SEC_ID.search(header) or _SEC_STRONG.search(header):
        return "Security", None, None, header, False
    if _INTERNAL.search(header):
        return "internal", None, None, header, False
    if _DEPRECATE.search(header):
        return "Deprecated", None, None, header, False
    if _REMOVE.search(header):
        return "Removed", None, None, header, False
    if _FIXED.search(header):
        return ("Security" if _SEC_WEAK.search(header) else "Fixed"), None, None, header, False
    return ("Added" if _ADDED.search(header) else "Changed"), None, None, header, False


def build_changelog(commits: List[Tuple[Optional[str], str, bool]], version: str, date: str, repo: str = "",
                    compare: Tuple[str, str] = ("", ""), include_internal: bool = False) -> Dict[str, Any]:
    entries: Dict[str, List[str]] = {s: [] for s in SECTIONS}
    dropped: List[Dict[str, str]] = []
    internal: List[str] = []
    seen = set()
    level, breaking_count = 0, 0
    headers = [(msg.strip().splitlines() or [""])[0].strip() for _, msg, _ in commits]
    reverted = set()
    for h in headers:
        r = _REVERT.match(h)
        if r and (r.group("a") or r.group("b")).strip().lower() in {x.lower() for x in headers}:
            reverted.update({h.lower(), (r.group("a") or r.group("b")).strip().lower()})
    for (sha, msg, is_merge), header in zip(commits, headers, strict=True):
        body = "\n".join(msg.strip().splitlines()[1:])
        reason = ("merge commit" if is_merge else "reverted in the same range" if header.lower() in reverted
                  else "too short" if len(header) < 4 else next(("noise (merge, release, WIP or web-editor default)"
                                                                 for p in _NOISE if p.search(header)), ""))
        if reason:
            dropped.append({"commit": clip(header, 80), "reason": reason})
            continue
        section, ctype, scope, desc, breaking = _section(header, body)
        rev = _REVERT.match(header)
        if rev:
            section, desc = "Changed", f'Revert "{(rev.group("a") or rev.group("b")).strip()}"'
        note = re.search(r"^BREAKING[ -]CHANGE:\s*(.+)$", body, re.M)
        breaking = breaking or bool(note)
        if breaking:
            breaking_count += 1
            level = 3
        elif ctype in ("feat", "feature", "add"):
            level = max(level, 2)
        elif ctype in ("fix", "bugfix", "bug", "hotfix", "perf", "revert"):
            level = max(level, 1)
        if section == "internal":
            if not include_internal and not breaking:
                internal.append(clip(header, 80))
                continue
            section = "Changed"
        text = re.sub(r"\s+", " ", desc).strip().rstrip(".")
        key = (section, text.lower())
        if key in seen:
            dropped.append({"commit": clip(header, 80), "reason": "duplicate"})
            continue
        seen.add(key)
        text = text[:1].upper() + text[1:]
        if repo:
            text = re.sub(r"\(#(\d+)\)", lambda mm: f"([#{mm.group(1)}](https://github.com/{repo}/issues/{mm.group(1)}))",
                          text)
        line = "- " + (f"**{scope}:** " if scope else "") + clip(text, 300) + (" **(breaking)**" if breaking else "")
        if sha:
            line += f" ([{sha[:7]}](https://github.com/{repo}/commit/{sha}))" if repo else f" ({sha[:7]})"
        if note:
            line += "\n  - " + clip(note.group(1).strip(), 200)
        entries[section].append(line)
    lines = [f"## [{version}]" + (f" - {date}" if date else ""), ""]
    for s in SECTIONS:
        if entries[s]:
            lines += [f"### {s}", ""] + entries[s] + [""]
    if not any(entries.values()):
        lines += ["_No user-facing changes._", ""]
    if repo and compare[0] and compare[1]:
        lines.append(f"[{version}]: https://github.com/{repo}/compare/{compare[0]}...{compare[1]}")
    markdown = "\n".join(lines).strip() + "\n"
    out: Dict[str, Any] = {
        "version": version, "date": date or None, "markdown": clip(markdown, 6000),
        "sections": {s: len(entries[s]) for s in SECTIONS if entries[s]},
        "commits": {"total": len(commits), "included": sum(len(v) for v in entries.values()),
                    "internal_skipped": len(internal), "dropped": len(dropped)},
        "breaking_changes": breaking_count,
        "recommended_bump": ["none", "patch", "minor", "major"][level],
    }
    if len(markdown) > 6000:
        out["markdown_truncated"] = True
    if dropped:
        out["dropped"] = dropped[:10]
    if internal:
        out["internal"] = internal[:10]
    return out


def _normalize_repo(repo: str) -> str:
    text = re.sub(r"^(https?://)?(www\.)?github\.com/", "", repo.strip(), flags=re.I)
    text = re.sub(r"\.git$", "", text.strip("/"))
    text = "/".join(text.split("/")[:2])
    if not re.fullmatch(r"[A-Za-z0-9](?:[A-Za-z0-9-]{0,38})/[A-Za-z0-9._-]{1,100}", text):
        raise ToolError(f"repo must be 'owner/name' on github.com (got '{clip(repo, 60)}').")
    return text


def fetch_github_commits(repo: str, base: str, head: str) -> Tuple[List[Tuple[Optional[str], str, bool]],
                                                                    Dict[str, Any]]:
    headers = {"Accept": "application/vnd.github+json", "X-GitHub-Api-Version": "2022-11-28"}
    token = os.getenv("GITHUB_TOKEN", "").strip()
    if token:
        headers["Authorization"] = f"Bearer {token}"
    try:
        if not head:
            info = http_get(f"{GITHUB_API}/repos/{repo}", headers=headers, cache_ttl=600)
            head = str(info.get("default_branch") or "main") if isinstance(info, dict) else "main"
        url = f"{GITHUB_API}/repos/{repo}/compare/{quote(base, safe='/:')}...{quote(head, safe='/:')}"
        raw: List[Dict[str, Any]] = []
        meta: Dict[str, Any] = {"head": head}
        page = 1
        while True:
            data = http_get(url, params={"per_page": 100, "page": page}, headers=headers, cache_ttl=300)
            if not isinstance(data, dict):
                raise ToolError("GitHub returned an unexpected response.")
            if page == 1:
                meta.update(total_commits=data.get("total_commits"), status=data.get("status"),
                            compare_url=data.get("html_url") or f"https://github.com/{repo}/compare/{base}...{head}")
            batch = [c for c in data.get("commits") or [] if isinstance(c, dict)]
            raw.extend(batch)
            total = meta.get("total_commits")
            if len(batch) < 100 or (isinstance(total, int) and len(raw) >= total):
                break
            if page >= 3 or time_left(60) < 12:
                meta["truncated"] = True
                break
            page += 1
    except ToolError as exc:
        text = str(exc)
        if "404" in text:
            raise ToolError(f"GitHub found no repository {repo} or no ref '{base}' / '{head}' (404). Check the names; "
                            "private repositories need GITHUB_TOKEN.") from None
        if "403" in text or "429" in text:
            raise ToolError(text + " Unauthenticated GitHub API calls are limited to 60 an hour per IP; set "
                                   "GITHUB_TOKEN to raise the limit.") from None
        raise
    commits = [(c.get("sha"), str((c.get("commit") or {}).get("message") or ""), len(c.get("parents") or []) > 1)
               for c in reversed(raw)]  # newest first, like git log
    return [c for c in commits if c[1].strip()], meta


class Changelog_Generator_Tool(BaseTool):
    tool_category = "Software engineering"
    load_with_all = False

    def __init__(self) -> None:
        super().__init__(
            tool_name="Changelog_Generator_Tool",
            tool_description="Turns commit messages into a Keep a Changelog release section in Markdown (Added, "
                             "Changed, Deprecated, Removed, Fixed, Security), using Conventional Commit types and "
                             "keywords and dropping merge, release and other noise commits. Takes the commits as text "
                             "(one per line, `git log --oneline` output works) or reads them from a public GitHub "
                             "repository between two refs. To validate messages use Conventional_Commit_Tool.",
            tool_version="1.0.0",
            input_types={
                "commits": "list[str] or str - Commit messages, one per line (hashes from `git log --oneline` are "
                           "kept as links), or a list. Leave empty to read them from repo.",
                "version": "str - Release version for the heading, e.g. '1.4.0' (default 'Unreleased').",
                "date": "str - Release date YYYY-MM-DD (default today; ignored for Unreleased).",
                "repo": "str - Optional 'owner/name' on github.com: links commits and, without commits, fetches "
                        "them.",
                "base": "str - With repo: the older ref, usually the previous tag, e.g. 'v1.3.0'.",
                "head": "str - With repo: the newer ref (default: the repository's default branch).",
                "include_internal": "bool - Also list docs/test/ci/chore/style/build commits under Changed "
                                    "(default false).",
            },
            output_type="dict - {'markdown': '## [1.4.0] - 2026-01-31 ...', 'sections': {'Added': 2, ...}, "
                        "'commits': {...}, 'recommended_bump': ..., 'dropped': [...]}; {'error': ...} on failure.",
            demo_commands=[
                {"command": 'execution = tool.execute(commits="a1b2c3d feat(api): add search endpoint\\n'
                            'e4f5a6b fix: handle empty query\\n9c8d7e6 Merge pull request #12 from x/y", '
                            'version="1.4.0", date="2026-01-31")',
                 "description": "Changelog from `git log --oneline` output."},
                {"command": 'execution = tool.execute(repo="psf/requests", base="v2.31.0", head="v2.32.0", '
                            'version="2.32.0")',
                 "description": "Fetch the commits between two tags from GitHub and render the release notes."},
            ],
            user_metadata={
                "limitation": "Sections for commits without a conventional type are guessed from keywords. GitHub "
                              "fetching reads at most 300 commits (unauthenticated limit 60 requests/hour) and works "
                              "only for github.com.",
                "best_practice": "Use Conventional_Commit_Tool with current_version to choose the version number "
                                 "first; review the guessed sections before publishing.",
            },
        )

    def execute(self, commits: Any = None, version: str = "", date: str = "", repo: str = "", base: str = "",
                head: str = "", include_internal: Any = False) -> Dict[str, Any]:
        version_text = re.sub(r"^[vV](?=\d)", "", str(version or "").strip()) or "Unreleased"
        if len(version_text) > 64:
            return error_result("version may have at most 64 characters.")
        if version_text.lower() == "unreleased":
            version_text, date_text = "Unreleased", ""
        else:
            date_text = str(date or "").strip()
            if not date_text or date_text.lower() == "today":
                date_text = _dt.date.today().isoformat()
            else:
                try:
                    date_text = _dt.date.fromisoformat(date_text[:10]).isoformat()
                except ValueError:
                    return error_result("date must be YYYY-MM-DD, e.g. '2026-01-31'.")
        try:
            repo_name = _normalize_repo(repo) if str(repo or "").strip() else ""
            refs = [str(r or "").strip() for r in (base, head)]
            for ref in refs:
                if ref and (".." in ref or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._/:+-]{0,199}", ref)):
                    raise ToolError(f"'{clip(ref, 40)}' is not a valid ref: use a branch, tag or commit SHA.")
            items = parse_commits(commits, per_line=True)
            meta: Dict[str, Any] = {}
            if not items:
                if not repo_name:
                    return error_result("Give commits (one message per line) or repo='owner/name' with base.")
                if not refs[0]:
                    return error_result("Give base, the older ref (e.g. the previous tag 'v1.3.0').")
                items, meta = fetch_github_commits(repo_name, refs[0], refs[1])
                refs[1] = meta.get("head", refs[1])
        except ToolError as exc:
            return error_result(str(exc))
        if len(items) > 2000:
            items = items[:2000]
            meta["note"] = "Only the first 2000 commits were used."
        out = build_changelog(items, version_text, date_text, repo_name, (refs[0], refs[1] or "HEAD"),
                              _as_bool(include_internal))
        out["source"] = meta.get("compare_url") or "commit messages given"
        for key in ("total_commits", "status", "truncated", "note"):
            if meta.get(key) is not None:
                out[key] = meta[key]
        if meta.get("status") == "behind":
            out["warning"] = "head is behind base: did you swap base and head?"
        return out
