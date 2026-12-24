"""Package_Intelligence_Tool: facts about open-source packages and runtimes from free public data (no keys).

* deps.dev (Google Open Source Insights): versions, release dates, licenses, deprecation, known advisories, the
  source repository and its OpenSSF Scorecard, for PyPI, npm, Go, Maven, Cargo, NuGet and RubyGems.
* OSV.dev: vulnerability details and the versions that fix them.
* endoflife.date: support and end-of-life dates for runtimes, frameworks, databases and operating systems.
"""

from __future__ import annotations

import contextvars
import json
import re
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, timezone
from typing import Any, Callable, Dict, List, Optional, Tuple
from urllib.parse import quote

import requests

from .base import BaseTool, time_left
from .github_api import USER_AGENT, RepoFile, Snapshot
from .github_audit import (OSV_VULN, Finding, _fixed_versions, _osv_severity, _version_key, check_vulnerabilities,
                           minimal_fix, parse_dependencies, upgrade_target)

DEPSDEV = "https://api.deps.dev/v3"
EOL_API = "https://endoflife.date/api"
# deps.dev system -> (OSV ecosystem, registry page)
SYSTEMS: Dict[str, Tuple[str, str]] = {
    "pypi": ("PyPI", "https://pypi.org/project/{name}/"),
    "npm": ("npm", "https://www.npmjs.com/package/{name}"),
    "go": ("Go", "https://pkg.go.dev/{name}"),
    "maven": ("Maven", "https://central.sonatype.com/artifact/{group}/{artifact}"),
    "cargo": ("crates.io", "https://crates.io/crates/{name}"),
    "nuget": ("NuGet", "https://www.nuget.org/packages/{name}"),
    "rubygems": ("RubyGems", "https://rubygems.org/gems/{name}"),
}
OSV_TO_SYSTEM = {osv: system for system, (osv, _) in SYSTEMS.items()}
ECOSYSTEM_ALIASES = {
    "python": "pypi", "pip": "pypi", "node": "npm", "nodejs": "npm", "javascript": "npm", "js": "npm",
    "typescript": "npm", "ts": "npm", "golang": "go", "java": "maven", "kotlin": "maven", "rust": "cargo",
    "crates": "cargo", "crates.io": "cargo", "dotnet": "nuget", ".net": "nuget", "csharp": "nuget", "c#": "nuget",
    "ruby": "rubygems", "gem": "rubygems", "gems": "rubygems",
}
EOL_ALIASES = {"node": "nodejs", "node.js": "nodejs", "golang": "go", "postgres": "postgresql", "k8s": "kubernetes",
               ".net": "dotnet", "spring": "spring-boot", "next.js": "nextjs", "vue.js": "vue", "react.js": "react",
               "ruby on rails": "rails", "java": "oracle-jdk", "openjdk": "openjdk-builds-from-oracle"}
MAX_PACKAGES = 10
MAX_MANIFEST_DEPS = 400
MAX_LATEST_LOOKUPS = 80


class Http:
    """JSON GETs with a shared session, a deadline and a small in-process cache."""

    _cache: Dict[str, Tuple[float, Any]] = {}
    _lock = threading.Lock()
    TTL = 3600.0

    def __init__(self, remaining: Callable[[], float], session: Optional[requests.Session] = None) -> None:
        self.remaining = remaining
        self.session = session or requests.Session()
        self.session.headers.update({"User-Agent": USER_AGENT, "Accept": "application/json"})

    def get(self, url: str) -> Any:
        """Parsed JSON, or None for 404. Raises requests.RequestException on other failures."""
        with self._lock:
            hit = self._cache.get(url)
            if hit and time.monotonic() - hit[0] < self.TTL:
                return hit[1]
        if self.remaining() < 3:
            raise requests.Timeout("out of time")
        response = self.session.get(url, timeout=max(2.0, min(15.0, self.remaining() - 2)))
        if response.status_code == 404:
            data = None
        else:
            response.raise_for_status()
            data = response.json()
        with self._lock:
            if len(self._cache) > 2000:
                self._cache.clear()
            self._cache[url] = (time.monotonic(), data)
        return data


# --------------------------------------------------------------------------- #
# Parsing what the planner passes
# --------------------------------------------------------------------------- #
def normalize_ecosystem(value: str) -> str:
    name = (value or "").strip().lower()
    name = ECOSYSTEM_ALIASES.get(name, name)
    return name if name in SYSTEMS else ""


def split_specs(packages: str) -> List[str]:
    """Split a package list on commas, semicolons and lines, but keep a version range such as
    'idna>=2.5,<4' or 'PySocks>=1.5.6, !=1.5.7' together."""
    return [s.strip() for s in re.split(r"[\n;]+|,(?!\s*[<>=!~^]|\s*\d)", packages or "") if s.strip()]


def parse_spec(text: str, default_ecosystem: str = "") -> Tuple[str, str, str]:
    """'requests', 'requests==2.19.0', 'npm:lodash@4.17.15', '@angular/core@17', 'pkg:pypi/django@4.2'
    -> (ecosystem or '', name, version or '')."""
    spec = text.strip().strip("'\"`")
    ecosystem = normalize_ecosystem(default_ecosystem)
    purl = re.match(r"pkg:([a-z]+)/(.+)", spec, re.I)
    if purl:
        kind = {"golang": "go", "gem": "rubygems", "pypi": "pypi"}.get(purl.group(1).lower(), purl.group(1).lower())
        ecosystem = normalize_ecosystem(kind) or ecosystem
        spec = re.sub(r"[?#].*$", "", purl.group(2))
        spec = spec.replace("%40", "@").replace("%2F", "/")
        if ecosystem == "maven" and spec.count("/") == 1:
            spec = spec.replace("/", ":")
    else:
        prefix = re.match(r"([A-Za-z.#]+):(?!\d)(.+)", spec)
        if prefix and normalize_ecosystem(prefix.group(1)):
            ecosystem, spec = normalize_ecosystem(prefix.group(1)), prefix.group(2)
    maven = re.fullmatch(r"([\w.-]+:[\w.-]+):(v?\d[\w.+-]*)", spec)
    if maven:  # group:artifact:version
        return ecosystem or "maven", maven.group(1), maven.group(2)
    pinned = re.match(r"^(@?[^@\s=<>!~]+)\s*(?:===?|@|\s+)\s*(v?\d[^\s,;]*)$", spec)
    if pinned:
        return ecosystem, pinned.group(1).strip(), pinned.group(2).strip()
    name = re.split(r"[\s=<>!~^]", spec, maxsplit=1)[0]  # ranges such as >=2.0 are not a version
    return ecosystem, name.strip(), ""


def guess_systems(name: str) -> List[str]:
    if re.match(r"^[a-z0-9.-]+\.[a-z]{2,}/", name):
        return ["go"]
    if ":" in name:
        return ["maven"]
    if name.startswith("@"):
        return ["npm"]
    return ["pypi", "npm"]


def _date(value: Any) -> str:
    return str(value or "")[:10]


def _days_since(value: str) -> Optional[int]:
    try:
        when = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return None
    return (datetime.now(timezone.utc) - when).days


# --------------------------------------------------------------------------- #
# Lookups
# --------------------------------------------------------------------------- #
def _match_version(versions: List[Dict[str, Any]], wanted: str, system: str) -> Optional[Dict[str, Any]]:
    """Exact version, else with/without a leading 'v', else the newest release of a partial version ('4.2')."""
    by_name = {v["versionKey"]["version"]: v for v in versions}
    for candidate in (wanted, "v" + wanted.lstrip("v"), wanted.lstrip("v")):
        if candidate in by_name:
            return by_name[candidate]
    prefix = wanted.lstrip("v") + "."
    partial = [v for v in versions if v["versionKey"]["version"].lstrip("v").startswith(prefix)
               and not re.search(r"(a|b|rc|alpha|beta|dev|pre)", v["versionKey"]["version"].split(prefix, 1)[-1])]
    return max(partial, key=lambda v: v.get("publishedAt") or "") if partial else None


def vulnerability_details(http: Http, ids: List[str], name: str, limit: int = 12) -> List[Dict[str, Any]]:
    """OSV details for advisory ids, one entry per vulnerability (aliases merged)."""
    ordered = sorted(dict.fromkeys(ids), key=lambda i: (not i.startswith("GHSA"), i))[:limit * 2]

    def fetch(vuln_id: str) -> Tuple[str, Optional[Dict[str, Any]]]:
        try:
            return vuln_id, http.get(OSV_VULN + vuln_id)
        except (requests.RequestException, ValueError):
            return vuln_id, None

    with ThreadPoolExecutor(max_workers=8) as pool:
        details = dict(pool.map(lambda i: contextvars.copy_context().run(fetch, i), ordered))
    seen: set = set()
    found: List[Dict[str, Any]] = []
    for vuln_id in ordered:
        vuln = details.get(vuln_id) or {}
        aliases = set(vuln.get("aliases") or [])
        if vuln_id in seen or aliases & seen:
            continue
        seen |= aliases | {vuln_id}
        cve = next((a for a in sorted(aliases) if a.startswith("CVE-")), "")
        found.append({"id": vuln_id, "cve": cve or None, "severity": _osv_severity(vuln) if vuln else "unknown",
                      "summary": str(vuln.get("summary") or vuln.get("details") or "")[:200].strip() or None,
                      "fixed_in": _fixed_versions(vuln, name) if vuln else [],
                      "url": f"https://osv.dev/vulnerability/{vuln_id}"})
        if len(found) >= limit:
            break
    order = {"critical": 0, "high": 1, "medium": 2, "low": 3, "unknown": 4}
    return sorted(found, key=lambda v: order.get(v["severity"], 4))


def source_project(version_info: Optional[Dict[str, Any]]) -> Optional[str]:
    for related in (version_info or {}).get("relatedProjects") or []:
        if related.get("relationType") == "SOURCE_REPO":
            return (related.get("projectKey") or {}).get("id")
    for link in (version_info or {}).get("links") or []:
        match = re.match(r"https?://(github\.com|gitlab\.com|bitbucket\.org)/([^/\s]+)/([^/\s#?]+?)(?:\.git)?/?$",
                         str(link.get("url", "")))
        if link.get("label") == "SOURCE_REPO" and match:
            return f"{match.group(1)}/{match.group(2)}/{match.group(3)}"
    return None


def project_facts(http: Http, project_id: str) -> Optional[Dict[str, Any]]:
    data = http.get(f"{DEPSDEV}/projects/{quote(project_id, safe='')}")
    if not data:
        return None
    facts: Dict[str, Any] = {"repository": f"https://{project_id}", "stars": data.get("starsCount"),
                             "forks": data.get("forksCount"), "open_issues": data.get("openIssuesCount"),
                             "license": data.get("license") or None}
    card = data.get("scorecard") or {}
    if card:
        checks = {c.get("name"): c.get("score") for c in card.get("checks") or []}
        facts["openssf_scorecard"] = {
            "score": card.get("overallScore"), "date": _date(card.get("date")),
            "maintained": checks.get("Maintained"),
            "weak_checks": sorted(name for name, score in checks.items() if isinstance(score, (int, float))
                                  and 0 <= score <= 3),
        }
    return facts


def lookup_package(http: Http, system: str, name: str, version: str = "") -> Optional[Dict[str, Any]]:
    """Everything known about one package (and one version of it), or None if the registry has no such package."""
    base = f"{DEPSDEV}/systems/{system}/packages/{quote(name, safe='')}"
    package = http.get(base)
    if not package or not package.get("versions"):
        return None
    versions = sorted(package["versions"], key=lambda v: v.get("publishedAt") or "")
    default = next((v for v in versions if v.get("isDefault")), versions[-1])
    latest = default["versionKey"]["version"]
    result: Dict[str, Any] = {"ecosystem": SYSTEMS[system][0], "name": package["packageKey"]["name"],
                              "latest_version": latest, "latest_released": _date(default.get("publishedAt")),
                              "versions_published": len(versions)}
    target = default
    notes: List[str] = []
    if version:
        matched = _match_version(versions, version, system)
        if matched is None:
            notes.append(f"Version {version} was not found in the registry.")
        else:
            target = matched
    tv = target["versionKey"]["version"]
    if version and target is not default:
        newer = [v for v in versions if (v.get("publishedAt") or "") > (target.get("publishedAt") or "")
                 and not v.get("isDeprecated")]
        result.update({"version": tv, "version_released": _date(target.get("publishedAt")),
                       "newer_releases": len(newer)})
        if tv.lstrip("v").split(".")[0] != latest.lstrip("v").split(".")[0]:
            notes.append(f"{tv} is a major version behind the latest ({latest}).")
    if target.get("isDeprecated") or default.get("isDeprecated"):
        dep = target if target.get("isDeprecated") else default
        result["deprecated"] = dep.get("deprecatedReason") or True
    info = http.get(f"{base}/versions/{quote(tv, safe='')}") or {}
    latest_info = info if tv == latest else (http.get(f"{base}/versions/{quote(latest, safe='')}") or {})
    result["licenses"] = info.get("licenses") or latest_info.get("licenses") or []
    advisories = [a["id"] for a in info.get("advisoryKeys") or [] if a.get("id")]
    vulns = vulnerability_details(http, advisories, result["name"]) if advisories else []
    result["vulnerabilities"] = vulns
    if vulns:
        for vuln in vulns:  # the fix that applies to this version line
            fix = minimal_fix(vuln["fixed_in"], tv) if vuln["fixed_in"] else None
            vuln["fixed_in"] = fix
        unfixed = sum(1 for v in vulns if not v["fixed_in"])
        target = upgrade_target([[v["fixed_in"]] for v in vulns if v["fixed_in"]], tv)
        if target:
            result["upgrade_to"] = target
        if unfixed:
            notes.append(f"{unfixed} of the vulnerabilities have no fixed version listed.")
    if tv != latest:
        latest_advisories = [a["id"] for a in latest_info.get("advisoryKeys") or []]
        result["latest_version_vulnerabilities"] = len(set(latest_advisories))
    age = _days_since(default.get("publishedAt"))
    year_ago = datetime.now(timezone.utc).replace(year=datetime.now(timezone.utc).year - 1).isoformat()
    result["maintenance"] = {
        "days_since_latest_release": age,
        "releases_in_last_year": sum(1 for v in versions if (v.get("publishedAt") or "") >= year_ago),
    }
    status = (latest_info.get("projectStatus") or {}).get("status")
    if status and status != "active":
        result["maintenance"]["status"] = status
    project = source_project(latest_info) or source_project(info)
    if project:
        try:
            facts = project_facts(http, project)
        except (requests.RequestException, ValueError):
            facts = None
        result["source"] = facts or {"repository": f"https://{project}"}
        maintained = ((facts or {}).get("openssf_scorecard") or {}).get("maintained")
        if isinstance(maintained, (int, float)) and maintained >= 0:
            result["maintenance"]["openssf_maintained_score"] = maintained
    if system == "maven" and ":" in result["name"]:
        group, artifact = result["name"].split(":", 1)
        result["registry_page"] = SYSTEMS[system][1].format(group=group, artifact=artifact)
    else:
        result["registry_page"] = SYSTEMS[system][1].format(name=result["name"])
    if notes:
        result["notes"] = notes
    return result


# --------------------------------------------------------------------------- #
# End of life (endoflife.date)
# --------------------------------------------------------------------------- #
_products: Tuple[float, List[str]] = (0.0, [])


def eol_products(http: Http) -> List[str]:
    global _products
    if time.monotonic() - _products[0] > 86400 or not _products[1]:
        try:
            data = http.get(f"{EOL_API}/all.json")
            if isinstance(data, list):
                _products = (time.monotonic(), [str(p) for p in data])
        except (requests.RequestException, ValueError):
            pass
    return _products[1]


def eol_product_name(http: Http, name: str) -> Optional[str]:
    key = EOL_ALIASES.get(name.strip().lower(), name.strip().lower())
    products = eol_products(http)
    return key if key in products else None


def _status(cycle: Dict[str, Any], today: str) -> str:
    eol = cycle.get("eol")
    support = cycle.get("support")
    if eol is True or (isinstance(eol, str) and eol <= today):
        return "end of life"
    if support is True or support is None or (isinstance(support, str) and support > today):
        return "supported"
    return "security fixes only"


def lifecycle(http: Http, product: str, version: str = "") -> Optional[Dict[str, Any]]:
    cycles = http.get(f"{EOL_API}/{quote(product, safe='')}.json")
    if not isinstance(cycles, list) or not cycles:
        return None
    today = date.today().isoformat()

    def row(c: Dict[str, Any]) -> Dict[str, Any]:
        item = {"cycle": str(c.get("cycle")), "released": c.get("releaseDate"), "latest": c.get("latest"),
                "active_support_until": c.get("support"), "end_of_life": c.get("eol"), "status": _status(c, today)}
        if c.get("lts"):
            item["lts"] = c.get("lts")
        return {k: v for k, v in item.items() if v not in (None, "")}

    result: Dict[str, Any] = {"product": product, "source": f"https://endoflife.date/{product}"}
    if version:
        wanted = version.lstrip("v")
        matches = [c for c in cycles if wanted == str(c.get("cycle")) or wanted.startswith(str(c.get("cycle")) + ".")]
        if matches:
            result["cycle"] = row(max(matches, key=lambda c: len(str(c.get("cycle")))))
        else:
            result["note"] = f"No release cycle matches {version}."
    result["current_cycles"] = [row(c) for c in cycles[:4]]
    # Still maintained: active support or security fixes only.
    supported = [str(c.get("cycle")) for c in cycles if _status(c, today) != "end of life"]
    result["supported_cycles"] = supported[:10]
    return result


# --------------------------------------------------------------------------- #
# Manifests
# --------------------------------------------------------------------------- #
MANIFEST_NAMES = ("requirements.txt", "Pipfile.lock", "poetry.lock", "uv.lock", "pdm.lock", "Cargo.lock",
                  "package-lock.json", "yarn.lock", "pnpm-lock.yaml", "go.mod", "Gemfile.lock", "composer.lock",
                  "package.json")


def guess_manifest_name(text: str) -> str:
    stripped = text.lstrip()
    if '"lockfileVersion"' in text:
        return "package-lock.json"
    if stripped.startswith("{") and '"dependencies"' in text or '"devDependencies"' in text:
        if '"packages"' in text and '"content-hash"' in text:
            return "composer.lock"
        return "package.json"
    if re.search(r"^module\s+\S+", text, re.M) and "require" in text:
        return "go.mod"
    if "[[package]]" in text:
        return "Cargo.lock" if "crates.io-index" in text or "checksum =" in text else "poetry.lock"
    if re.search(r"^GEM\s*$", text, re.M):
        return "Gemfile.lock"
    if "lockfileVersion:" in text:
        return "pnpm-lock.yaml"
    if re.search(r'^"?[^\s"]+@[^\s]+"?:\s*$', text, re.M) and "version" in text:
        return "yarn.lock"
    return "requirements.txt"


def package_json_dependencies(text: str) -> List[Tuple[str, str]]:
    """package.json ranges -> (name, lowest version the range allows)."""
    try:
        data = json.loads(text)
    except ValueError:
        return []
    found = []
    for section in ("dependencies", "devDependencies", "optionalDependencies"):
        for name, spec in (data.get(section) or {}).items():
            match = re.search(r"(\d+(?:\.\d+){0,2}(?:-[0-9A-Za-z.]+)?)", str(spec))
            if match and not re.match(r"^(file:|link:|git|http|workspace:)", str(spec)):
                version = match.group(1)
                version += ".0" * (2 - version.count(".")) if "-" not in version else ""
                found.append((name, version))
    return found


PEP508 = re.compile(r"""^\s*([A-Za-z0-9][A-Za-z0-9._-]*)\s*(\[[^\]]*\])?\s*\(?\s*"""
                    r"""((?:[<>=!~]=?=?\s*[0-9][^\s,;'")]*\s*,?\s*)+)""")


def python_range_dependencies(text: str) -> List[Tuple[str, str]]:
    """requirements or pyproject.toml lines with ranges ('urllib3>=1.26,<3', "idna~=3.4") -> (name, lowest
    version the range allows). Specs that set no lower bound are skipped."""
    found: Dict[str, Tuple[str, str]] = {}
    candidates = re.findall(r"""["']([^"'\n]+)["']""", text) + text.splitlines()
    for item in candidates:
        match = PEP508.match(item.split(";")[0])
        if not match:
            continue
        lowest = re.search(r"(?:>=|~=|===?)\s*([0-9][0-9A-Za-z.+!-]*)", match.group(3))
        if lowest and match.group(1).lower() not in found:
            version = lowest.group(1).replace(".*", "").rstrip(".")
            found[match.group(1).lower()] = (match.group(1), version)
    return list(found.values())[:MAX_MANIFEST_DEPS]


def check_manifest(http: Http, text: str, name: str, remaining: Callable[[], float]) -> Dict[str, Any]:
    file_name = name.strip() or guess_manifest_name(text)
    base = file_name.rsplit("/", 1)[-1]
    if base.lower() == "package.json":
        from .github_audit import Dependency

        deps = [Dependency("npm", n, v, base) for n, v in package_json_dependencies(text)]
        range_note = "package.json lists version ranges; each range was checked at the lowest version it allows."
    else:
        snapshot = Snapshot("local", "manifest", "HEAD", files={base: RepoFile(base, len(text), text)})
        deps = parse_dependencies(snapshot, limit=MAX_MANIFEST_DEPS)
        range_note = ""
        if not deps and (base.lower() in ("pyproject.toml", "setup.cfg", "setup.py")
                         or re.search(r"requirements|constraints", base, re.I)):
            from .github_audit import Dependency

            deps = [Dependency("PyPI", n, v, base) for n, v in python_range_dependencies(text)]
            range_note = (f"{base} lists version ranges; each range was checked at the lowest version it allows, "
                          "so a vulnerability means the range still lets that version be installed.")
    if not deps:
        return {"error": f"No pinned dependencies found in {base}. Supported: {', '.join(MANIFEST_NAMES)} "
                         "(exact pins such as name==1.2.3, or ranges with a lower bound such as name>=1.2)."}
    findings: List[Finding] = []
    vulns = check_vulnerabilities(deps, remaining, findings, http.session)
    result: Dict[str, Any] = {"manifest": base, "dependencies_checked": len(deps)}
    if vulns.get("error"):
        result["vulnerability_check"] = vulns["error"]
    result["vulnerable"] = [{"package": f.title, "severity": f.severity, "details": f.detail} for f in findings]

    def latest(dep: Any) -> Tuple[Any, Optional[Dict[str, Any]]]:
        system = OSV_TO_SYSTEM.get(dep.ecosystem)
        if not system or remaining() < 6:
            return dep, None
        try:
            package = http.get(f"{DEPSDEV}/systems/{system}/packages/{quote(dep.name, safe='')}")
        except (requests.RequestException, ValueError):
            return dep, None
        return dep, package

    outdated, deprecated = [], []
    with ThreadPoolExecutor(max_workers=8) as pool:
        for dep, package in pool.map(lambda d: contextvars.copy_context().run(latest, d), deps[:MAX_LATEST_LOOKUPS]):
            if not package or not package.get("versions"):
                continue
            versions = package["versions"]
            default = next((v for v in versions if v.get("isDefault")), None)
            current = next((v for v in versions if v["versionKey"]["version"].lstrip("v") == dep.version.lstrip("v")),
                           None)
            if current and current.get("isDeprecated"):
                deprecated.append({"package": dep.name, "version": dep.version,
                                   "reason": current.get("deprecatedReason") or "deprecated"})
            if default:
                newest = default["versionKey"]["version"]
                if newest.lstrip("v").split(".")[0] != dep.version.lstrip("v").split(".")[0] and \
                        _version_key(newest) > _version_key(dep.version):
                    outdated.append({"package": dep.name, "version": dep.version, "latest": newest})
    result["major_versions_behind"] = outdated[:40]
    if deprecated:
        result["deprecated"] = deprecated[:20]
    if len(deps) > MAX_LATEST_LOOKUPS:
        result["note"] = f"Latest versions were looked up for the first {MAX_LATEST_LOOKUPS} dependencies only."
    if range_note:
        result["note"] = (result.get("note", "") + " " + range_note).strip()
    return result


# --------------------------------------------------------------------------- #
# The tool
# --------------------------------------------------------------------------- #
class Package_Intelligence_Tool(BaseTool):
    tool_category = "Packages"
    load_with_all = False

    def __init__(self, model_string: Optional[str] = None) -> None:
        super().__init__(
            tool_name="Package_Intelligence_Tool",
            tool_description=(
                "Looks up open-source packages and runtimes: latest and past versions, release dates, licenses, "
                "deprecation, known security vulnerabilities in a given version and the version that fixes them, "
                "maintenance activity, the source repository with its OpenSSF security score, and support or "
                "end-of-life dates for runtimes, frameworks, databases and operating systems. Covers PyPI, npm, "
                "Go, Maven, Cargo, NuGet and RubyGems. It can also check a whole dependency file."),
            tool_version="1.0.0",
            input_types={
                "packages": "str - One or more packages, comma-separated, optionally with a version and ecosystem: "
                            "'requests==2.19.0', 'npm:lodash@4.17.15', 'django 4.2', 'nodejs 18', 'python 3.9'.",
                "ecosystem": "str - pypi, npm, go, maven, cargo, nuget or rubygems, for packages given without one "
                             "(optional).",
                "manifest": "str - The text of a dependency file to check instead (requirements.txt, "
                            "package.json, package-lock.json, poetry.lock, go.mod, Cargo.lock, ...) (optional).",
                "manifest_name": "str - The dependency file's name, e.g. 'requirements.txt' (optional).",
            },
            output_type=("dict - Per package: latest version, the given version's release date and vulnerabilities "
                         "(with fixed versions and an upgrade target), licenses, deprecation, maintenance, source "
                         "repository facts, and end-of-life dates when relevant; or, for a manifest, the vulnerable, "
                         "deprecated and outdated dependencies."),
            demo_commands=[
                {"command": 'execution = tool.execute(packages="requests==2.19.0")',
                 "description": "Is this version safe, and what should I upgrade to?"},
                {"command": 'execution = tool.execute(packages="nodejs 18, python 3.9, django 4.2")',
                 "description": "When do these lose support?"},
                {"command": 'execution = tool.execute(manifest="flask==0.12\\njinja2==2.10\\n", '
                            'manifest_name="requirements.txt")',
                 "description": "Check a dependency file for vulnerable and outdated packages."},
            ],
            user_metadata={
                "limitations": [
                    f"At most {MAX_PACKAGES} packages per call.",
                    "Vulnerabilities are those published in OSV.dev; a package without advisories is not "
                    "proven safe.",
                    "Without an ecosystem, a name is looked up on PyPI and npm and the better-known match is used.",
                    "It does not compare APIs between versions or suggest alternatives (use a web search).",
                ],
                "best_practices": [
                    "Give exact versions to check vulnerabilities in what is actually installed.",
                    "Name the ecosystem when a package name exists in several (e.g. 'npm:react').",
                    "Use runtime and framework names with a version for support dates ('nodejs 20').",
                ],
            },
            model_string=model_string,
        )

    def execute(self, packages: str = "", ecosystem: str = "", manifest: str = "",
                manifest_name: str = "") -> Dict[str, Any]:
        deadline = time.monotonic() + max(8.0, min(time_left(60.0) - 2.0, 60.0))
        remaining = lambda: deadline - time.monotonic()  # noqa: E731
        http = Http(remaining)
        if (manifest or "").strip():
            try:
                return check_manifest(http, manifest, manifest_name, remaining)
            except (requests.RequestException, ValueError) as exc:
                return {"error": f"The lookup failed: {type(exc).__name__}: {exc}"}
        specs = split_specs(packages)
        if not specs:
            return {"error": "Name at least one package in 'packages' (or pass a dependency file in 'manifest')."}
        if len(specs) > MAX_PACKAGES:
            specs = specs[:MAX_PACKAGES]
        default_ecosystem = normalize_ecosystem(ecosystem)
        if ecosystem and not default_ecosystem:
            return {"error": f"Unknown ecosystem '{ecosystem}'. Use one of: {', '.join(SYSTEMS)}."}

        def one(spec: str) -> Dict[str, Any]:
            try:
                return self._one(http, spec, default_ecosystem)
            except (requests.RequestException, ValueError) as exc:
                return {"query": spec.strip(), "error": f"The lookup failed: {type(exc).__name__}"}

        with ThreadPoolExecutor(max_workers=min(len(specs), 5)) as pool:
            results = list(pool.map(lambda s: contextvars.copy_context().run(one, s), specs))
        out: Dict[str, Any] = {"results": results}
        if len(split_specs(packages)) > MAX_PACKAGES:
            out["note"] = f"Only the first {MAX_PACKAGES} packages were checked."
        return out

    @staticmethod
    def _one(http: Http, spec: str, default_ecosystem: str) -> Dict[str, Any]:
        ecosystem, name, version = parse_spec(spec, default_ecosystem)
        if not name:
            return {"query": spec.strip(), "error": "No package name."}
        entry: Dict[str, Any] = {"query": spec.strip()}
        product = eol_product_name(http, name)
        explicit = bool(ecosystem)
        systems = [ecosystem] if ecosystem else guess_systems(name)
        if product and not explicit and name.lower() in ("python", "nodejs", "node", "node.js", "go", "golang",
                                                         "java", "ruby", "php", "dotnet", ".net", "ubuntu",
                                                         "debian", "postgresql", "postgres", "mysql", "redis",
                                                         "kubernetes", "k8s", "nginx", "mongodb"):
            systems = []  # a runtime or a system: its support dates are what matters
        found: List[Dict[str, Any]] = []
        for system in systems:
            package = lookup_package(http, system, name, version)
            if package:
                found.append(package)
        if len(found) > 1:  # the same name in PyPI and npm: keep the better-known one
            found.sort(key=lambda p: -((p.get("source") or {}).get("stars") or 0))
            entry["also_found_in"] = [p["ecosystem"] for p in found[1:]]
            found = found[:1]
        if found:
            entry.update(found[0])
        if product:
            cycle = lifecycle(http, product, version)
            if cycle:
                entry["lifecycle"] = cycle
        if not found and not entry.get("lifecycle"):
            where = ", ".join(SYSTEMS[s][0] for s in systems) if systems else "the registries"
            entry["error"] = f"No package named '{name}' was found in {where}."
        return entry
