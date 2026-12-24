"""npm package facts, bundle sizes and jsDelivr CDN data, from free public services (no API keys).

* NPM_Registry_Tool: registry.npmjs.org for one version's manifest (``/{name}/{version|tag}``, a few KB) and the
  dist-tags (``/-/package/{name}/dist-tags``), never the full packument (many MB for popular packages);
  api.npmjs.org for weekly and monthly downloads; deps.dev for the version list with publish dates (about 200 bytes
  per version, read with a 4 MB cap). Version ranges are resolved with jsDelivr's resolver.
* Bundle_Size_Tool: Bundlephobia's size API. When Bundlephobia fails (bot protection, rate limits, build errors),
  it falls back to the registry's unpackedSize, marked as not a bundle size, plus an estimate from jsDelivr's
  ``+esm`` build of the package's own code.
* JSDelivr_Stats_Tool: jsDelivr's data API v1 (hits, bandwidth, rank; versions; a version's files and entry points)
  and the CDN itself for Subresource Integrity hashes (files up to 5 MB).

Known vulnerabilities and upgrade targets are Package_Intelligence_Tool's job.
"""

from __future__ import annotations

import base64
import contextvars
import gzip
import hashlib
import json
import re
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from typing import Any, Callable, Dict, List, Optional, Tuple
from urllib.parse import quote, unquote

from ..base import BaseTool, time_left
from ._common import ToolError, clip, error_result, fetch_public_url, http_get

REGISTRY = "https://registry.npmjs.org"
DOWNLOADS = "https://api.npmjs.org/downloads/point"
DEPSDEV = "https://api.deps.dev/v3/systems/npm/packages"
JSD_DATA = "https://data.jsdelivr.com/v1"
JSD_CDN = "https://cdn.jsdelivr.net/npm"
BUNDLEPHOBIA = "https://bundlephobia.com/api/size"
MAX_COMPARE = 5
HISTORY_MAX_BYTES = 4_000_000
FILE_MAX_BYTES = 5 * 1024 * 1024
SPEEDS_KB_S = {"slow_3g": 50, "emerging_4g": 875}  # Bundlephobia's assumptions (kB/s, transfer only)
VULN_HINT = "For known vulnerabilities and upgrade versions use Package_Intelligence_Tool."

NAME_RE = re.compile(r"^(?:@[a-z0-9~-][a-z0-9._~-]*/)?[a-z0-9~-][a-z0-9._~-]*$", re.I)
EXACT_RE = re.compile(r"^[v=]*(\d+\.\d+\.\d+(?:-[0-9A-Za-z.-]+)?(?:\+[0-9A-Za-z.-]+)?)$")
TAG_RE = re.compile(r"^[A-Za-z][A-Za-z0-9._-]{0,63}$")
RANGE_RE = re.compile(r"^[0-9A-Za-z.*^~<>=|+ -]{1,100}$")
NPM_URL_RE = re.compile(r"^(?:https?://)?(?:www\.)?npmjs\.(?:com|org)/package/(.+?)(?:/v/([^/?#]+))?/?(?:[?#].*)?$",
                        re.I)
CDN_URL_RE = re.compile(r"^(?:https?://)?(?:cdn|fastly|gcore)\.jsdelivr\.net/npm/(.+)$", re.I)
FILE_RE = re.compile(r"^[\w.@+~ ,()!$-]+(?:/[\w.@+~ ,()!$-]+)*$")
PERIOD_RE = re.compile(r"^(day|week|month|quarter|year|s-month|s-quarter|s-year|\d{4}(?:-\d{2}|-Q[1-4])?)$")
PERIOD_ALIASES = {"7d": "week", "weekly": "week", "30d": "month", "monthly": "month", "365d": "year",
                  "yearly": "year", "annual": "year", "daily": "day", "90d": "quarter", "quarterly": "quarter"}


# --------------------------------------------------------------------------- #
# Input helpers
# --------------------------------------------------------------------------- #
def split_spec(text: Any) -> Tuple[str, str]:
    """'react@18.2.0', '@types/node@20', 'npm:lodash', 'react 18' or an npmjs.com URL -> (name, version)."""
    text = str(text or "").strip().strip("'\"`").strip()
    match = NPM_URL_RE.match(text)
    if match:
        return unquote(match.group(1)), unquote(match.group(2) or "")
    if text.lower().startswith("npm:"):
        text = text[4:].strip()
    text = text.replace("==", "@")
    if " " in text:
        head, _, tail = text.partition(" ")
        if "@" not in head[1:]:
            text = f"{head}@{tail.strip()}"
    at = text.find("@", 1)
    return (text[:at].strip(), text[at + 1:].strip()) if at > 0 else (text, "")


def name_problem(name: str) -> str:
    if not name:
        return "Give an npm package name, e.g. name='react' or name='@types/node'."
    if len(name) > 214 or not NAME_RE.match(name):
        return f"'{clip(name, 80)}' is not a valid npm package name."
    return ""


def version_kind(spec: str) -> str:
    """'exact', 'tag' (dist-tag such as latest/next), 'range' (^18, 18.x, >=2 <3) or 'invalid'."""
    if EXACT_RE.match(spec):
        return "exact"
    if TAG_RE.match(spec) and not re.match(r"^v?\d", spec) and spec.lower() != "x":
        return "tag"
    return "range" if RANGE_RE.match(spec) else "invalid"


def as_list(value: Any) -> List[str]:
    if isinstance(value, (list, tuple)):
        items = [str(v) for v in value]
    else:
        items = re.split(r"[,;\n]+", str(value or ""))
    return [item.strip() for item in items if item and item.strip()]


def as_int(value: Any, default: int, low: int, high: int) -> int:
    try:
        number = int(float(value))
    except (TypeError, ValueError):
        number = default
    return max(low, min(number, high))


def as_bool(value: Any) -> bool:
    return value is True or str(value).strip().lower() in ("true", "1", "yes", "y", "on")


def human_bytes(size: Any) -> Optional[str]:
    if not isinstance(size, (int, float)):
        return None
    for unit in ("B", "kB", "MB", "GB", "TB"):
        if size < 1024 or unit == "TB":
            return f"{size:.0f} {unit}" if unit == "B" else f"{size:.1f} {unit}"
        size /= 1024
    return None


def reg_path(name: str) -> str:
    return quote(name, safe="@")  # @types%2Fnode, as the registry and deps.dev expect


def plain_path(name: str) -> str:
    return quote(name, safe="@/")  # @types/node, as jsDelivr and the downloads API expect


def run_parallel(calls: Dict[str, Callable[[], Any]], workers: int = 6) -> Dict[str, Any]:
    """Run independent fetches at once; each value is the result or the ToolError it failed with."""
    results: Dict[str, Any] = {}
    if not calls:
        return results
    with ThreadPoolExecutor(max_workers=max(1, min(workers, len(calls)))) as pool:
        futures = {key: pool.submit(contextvars.copy_context().run, fn) for key, fn in calls.items()}
        for key, future in futures.items():
            try:
                results[key] = future.result()
            except ToolError as exc:
                results[key] = exc
            except Exception as exc:  # a malformed response must not take the whole call down
                results[key] = ToolError(f"Unexpected response ({type(exc).__name__}).")
    return results


def not_found(exc: Exception) -> bool:
    return "404" in str(exc)


def jsd_resolve(name: str, specifier: str) -> str:
    """The exact version a tag or range points to, via jsDelivr's resolver."""
    try:
        data = http_get(f"{JSD_DATA}/packages/npm/{plain_path(name)}/resolved",
                        params={"specifier": specifier or "latest"}, cache_ttl=600)
    except ToolError as exc:
        if not_found(exc):
            raise ToolError(f"npm has no package named '{name}'.") from None
        raise
    version = data.get("version") if isinstance(data, dict) else None
    if not version:
        raise ToolError(f"No published version of {name} matches '{specifier}'.")
    return str(version)


def fetch_manifest(name: str, spec: str) -> Dict[str, Any]:
    """One version's package.json from the registry (spec: exact version, dist-tag or range)."""
    if version_kind(spec) == "range":
        spec = jsd_resolve(name, spec)
    try:
        data = http_get(f"{REGISTRY}/{reg_path(name)}/{quote(spec, safe='')}", cache_ttl=600)
    except ToolError as exc:
        if not_found(exc):
            raise ToolError(f"npm has no package '{name}' with version or tag '{spec}'.") from None
        raise
    if not isinstance(data, dict) or "version" not in data:
        raise ToolError(f"The registry returned no manifest for {name}@{spec}.")
    return data


def exports_find(node: Any, test: Callable[[str, Any], bool], depth: int = 0) -> bool:
    if depth > 6 or not isinstance(node, dict):
        return False
    return any(test(str(k), v) or exports_find(v, test, depth + 1) for k, v in list(node.items())[:200])


def module_format(manifest: Dict[str, Any]) -> str:
    if str(manifest.get("name", "")).startswith("@types/"):
        return "types only"
    exports = manifest.get("exports")
    main = str(manifest.get("main") or "")
    is_module = manifest.get("type") == "module"
    esm = is_module or bool(manifest.get("module")) or main.endswith(".mjs") or \
        exports_find(exports, lambda k, v: k == "import")
    has_require = main.endswith(".cjs") or exports_find(exports, lambda k, v: k == "require")
    cjs = has_require if is_module else (has_require or bool(main) or not esm)
    if esm and cjs:
        return "dual (ESM + CommonJS)"
    return "ESM only" if esm else "CommonJS"


def types_info(manifest: Dict[str, Any]) -> Dict[str, Any]:
    name = str(manifest.get("name", ""))
    if name.startswith("@types/"):
        return {"bundled": True, "note": "This is a DefinitelyTyped declarations package."}
    declared = manifest.get("types") or manifest.get("typings")
    if declared:
        return {"bundled": True, "entry": clip(declared, 120)}
    if exports_find(manifest.get("exports"), lambda k, v: k == "types" or (
            isinstance(v, str) and re.search(r"\.d\.[mc]?ts$", v) is not None)):
        return {"bundled": True, "entry": "declared in 'exports' (types condition)"}
    if manifest.get("typesVersions"):
        return {"bundled": True, "entry": "typesVersions"}
    scoped = name[1:].replace("/", "__") if name.startswith("@") else name
    at_types = f"@types/{scoped}"
    try:
        dt = http_get(f"{REGISTRY}/{reg_path(at_types)}/latest", cache_ttl=3600)
    except ToolError:
        return {"bundled": False, "definitely_typed": None,
                "note": "No types declared and no @types package found (a root index.d.ts may still exist)."}
    out = {"bundled": False, "definitely_typed": f"{at_types}@{dt.get('version')}"}
    if dt.get("deprecated"):
        out["note"] = f"{at_types} is deprecated: {clip(dt.get('deprecated'), 160)}"
    return out


def repo_url(repo: Any) -> Optional[str]:
    url = repo.get("url") if isinstance(repo, dict) else repo
    if not isinstance(url, str) or not url.strip():
        return None
    url = re.sub(r"^git\+", "", url.strip())
    url = re.sub(r"^(?:git|ssh)://(?:git@)?", "https://", url)
    url = re.sub(r"^git@([^:]+):", r"https://\1/", url)
    for prefix, host in (("github:", "github.com"), ("gitlab:", "gitlab.com"), ("bitbucket:", "bitbucket.org")):
        if url.startswith(prefix):
            url = f"https://{host}/{url[len(prefix):]}"
    if re.match(r"^[\w.-]+/[\w.-]+$", url):
        url = f"https://github.com/{url}"
    url = re.sub(r"\.git$", "", url)
    if isinstance(repo, dict) and repo.get("directory"):
        url += f" (directory {clip(repo['directory'], 80)})"
    return clip(url, 200)


def license_of(manifest: Dict[str, Any]) -> Optional[str]:
    lic = manifest.get("license")
    if isinstance(lic, dict):
        lic = lic.get("type")
    if not lic and isinstance(manifest.get("licenses"), list):
        lic = " OR ".join(str(item.get("type", item) if isinstance(item, dict) else item)
                          for item in manifest["licenses"][:3])
    return clip(lic, 80) if lic else None


def dep_summary(deps: Any, limit: int = 25) -> Dict[str, Any]:
    deps = deps if isinstance(deps, dict) else {}
    names = sorted(deps)
    out: Dict[str, Any] = {"count": len(names), "packages": {n: clip(deps[n], 40) for n in names[:limit]}}
    if len(names) > limit:
        out["more"] = len(names) - limit
    return out


# --------------------------------------------------------------------------- #
# NPM_Registry_Tool
# --------------------------------------------------------------------------- #
def fetch_history(name: str) -> Dict[str, Any]:
    """deps.dev's version list (version + publish date), read with a size cap."""
    result = fetch_public_url(f"{DEPSDEV}/{reg_path(name)}", max_bytes=HISTORY_MAX_BYTES, timeout=10)
    if result.status == 404:
        raise ToolError("deps.dev has no record of this package yet.")
    if result.status != 200:
        raise ToolError(f"deps.dev answered {result.status}.")
    if result.truncated:
        raise ToolError("The version list is over 4 MB, so release dates were skipped.")
    try:
        return json.loads(result.body)
    except ValueError:
        raise ToolError("deps.dev did not return JSON.") from None


def release_history(data: Dict[str, Any], version: str, recent: int) -> Dict[str, Any]:
    rows = []
    for item in data.get("versions") or []:
        number = str((item.get("versionKey") or {}).get("version") or "")
        if number:
            rows.append((number, str(item.get("publishedAt") or ""), bool(item.get("isDeprecated"))))
    dated = sorted((r for r in rows if r[1]), key=lambda r: r[1], reverse=True)
    stable = [r for r in dated if "-" not in r[0]]
    year_ago = (datetime.now(timezone.utc) - timedelta(days=365)).strftime("%Y-%m-%dT%H:%M:%S")
    out: Dict[str, Any] = {
        "versions_count": len(rows),
        "prerelease_versions": sum(1 for r in rows if "-" in r[0]),
        "deprecated_versions": sum(1 for r in rows if r[2]),
        "first_release": dated[-1][1][:10] if dated else None,
        "recent_stable_releases": [{"version": r[0], "date": r[1][:10]} for r in stable[:recent]],
        "stable_releases_last_12_months": sum(1 for r in stable if r[1] >= year_ago),
    }
    if dated and dated[0] not in stable[:1]:
        out["latest_publish_any"] = {"version": dated[0][0], "date": dated[0][1][:10]}
    if stable:
        last = datetime.strptime(stable[0][1][:10], "%Y-%m-%d").replace(tzinfo=timezone.utc)
        out["days_since_last_stable_release"] = (datetime.now(timezone.utc) - last).days
    published = next((r[1][:10] for r in rows if r[0] == version), None)
    out["this_version_published"] = published or "unknown (deps.dev may not have indexed it yet)"
    return out


def downloads(name: str, period: str) -> Optional[int]:
    try:
        data = http_get(f"{DOWNLOADS}/{period}/{plain_path(name)}", cache_ttl=3600)
    except ToolError as exc:
        if not_found(exc):
            return 0
        raise
    return data.get("downloads") if isinstance(data, dict) else None


def npm_facts(name: str, version: str, recent: int) -> Dict[str, Any]:
    spec = version or "latest"
    kind = version_kind(spec)
    if kind == "invalid":
        raise ToolError(f"'{clip(spec, 40)}' is not a version, dist-tag or range.")
    notes: List[str] = []
    if kind == "range":
        resolved = jsd_resolve(name, spec)
        notes.append(f"Range '{spec}' resolved to {resolved}.")
        spec = resolved
    got = run_parallel({
        "manifest": lambda: fetch_manifest(name, spec),
        "tags": lambda: http_get(f"{REGISTRY}/-/package/{reg_path(name)}/dist-tags", cache_ttl=600),
        "week": lambda: downloads(name, "last-week"),
        "month": lambda: downloads(name, "last-month"),
        "history": lambda: fetch_history(name),
    })
    manifest, tags = got["manifest"], got["tags"]
    if isinstance(manifest, ToolError):
        if isinstance(tags, ToolError) and not_found(tags):
            raise ToolError(f"npm has no package named '{name}'.")
        if isinstance(tags, dict):
            raise ToolError(f"{manifest} Its dist-tags are: {json.dumps(dict(list(tags.items())[:10]))}.")
        raise manifest
    resolved = str(manifest.get("version"))
    dist = manifest.get("dist") if isinstance(manifest.get("dist"), dict) else {}
    peer_meta = manifest.get("peerDependenciesMeta") if isinstance(manifest.get("peerDependenciesMeta"), dict) else {}
    bins = manifest.get("bin")
    facts: Dict[str, Any] = {
        "name": manifest.get("name", name),
        "version": resolved,
        "description": clip(manifest.get("description"), 300) or None,
        "license": license_of(manifest),
        "deprecated": clip(manifest.get("deprecated"), 300) if manifest.get("deprecated") else False,
        "dependencies": dep_summary(manifest.get("dependencies")),
        "peer_dependencies": dep_summary(manifest.get("peerDependencies")),
        "optional_peers": sorted(k for k, v in peer_meta.items() if isinstance(v, dict) and v.get("optional"))[:20],
        "optional_dependencies": dep_summary(manifest.get("optionalDependencies"), 10),
        "dev_dependencies_count": len(manifest.get("devDependencies") or {}),
        "engines": {k: clip(v, 60) for k, v in list((manifest.get("engines") or {}).items())[:5]}
        if isinstance(manifest.get("engines"), dict) else {},
        "module_format": module_format(manifest),
        "types": types_info(manifest),
        "repository": repo_url(manifest.get("repository")),
        "homepage": clip(manifest.get("homepage"), 200) if isinstance(manifest.get("homepage"), str) else None,
        "maintainers_count": len(manifest.get("maintainers") or []),
        "maintainers": [m.get("name") for m in (manifest.get("maintainers") or [])[:10] if isinstance(m, dict)],
        "unpacked_size_bytes": dist.get("unpackedSize"),
        "unpacked_size": human_bytes(dist.get("unpackedSize")),
        "file_count": dist.get("fileCount"),
        "provenance_attested": bool(dist.get("attestations")),
        "bin": sorted(bins)[:10] if isinstance(bins, dict) else ([manifest.get("name")] if bins else []),
        "npm_page": f"https://www.npmjs.com/package/{plain_path(name)}/v/{resolved}",
    }
    if isinstance(tags, dict):
        facts["dist_tags"] = dict(sorted(tags.items(), key=lambda kv: kv[0] != "latest")[:10])
        if len(tags) > 10:
            facts["dist_tags_more"] = len(tags) - 10
        facts["is_latest"] = tags.get("latest") == resolved
    facts["downloads"] = {f"last_{key}": (None if isinstance(got[key], ToolError) else got[key])
                          for key in ("week", "month")}
    history = got["history"]
    if isinstance(history, ToolError):
        notes.append(f"Release dates unavailable: {history}")
    else:
        facts["releases"] = release_history(history, resolved, recent)
    if notes:
        facts["notes"] = notes
    return facts


def compare_row(facts: Dict[str, Any]) -> Dict[str, Any]:
    releases = facts.get("releases") or {}
    return {
        "name": facts["name"], "version": facts["version"], "description": clip(facts.get("description"), 120),
        "license": facts.get("license"), "deprecated": facts.get("deprecated"),
        "weekly_downloads": facts["downloads"]["last_week"], "monthly_downloads": facts["downloads"]["last_month"],
        "versions_count": releases.get("versions_count"),
        "version_published": releases.get("this_version_published"),
        "stable_releases_last_12_months": releases.get("stable_releases_last_12_months"),
        "dependencies": facts["dependencies"]["count"],
        "peer_dependencies": list(facts["peer_dependencies"]["packages"]),
        "unpacked_size": facts.get("unpacked_size"), "unpacked_size_bytes": facts.get("unpacked_size_bytes"),
        "types": "bundled" if facts["types"].get("bundled") else (facts["types"].get("definitely_typed") or "none"),
        "module_format": facts.get("module_format"), "node_engine": facts.get("engines", {}).get("node"),
        "maintainers_count": facts.get("maintainers_count"), "repository": facts.get("repository"),
    }


def best(rows: List[Dict[str, Any]], key: str, highest: bool) -> Optional[str]:
    valid = [r for r in rows if isinstance(r.get(key), (int, float))]
    if not valid:
        return None
    return (max if highest else min)(valid, key=lambda r: r[key])["name"]


def parse_specs(name: Any, version: Any, compare: Any) -> List[Tuple[str, str]]:
    items = as_list(compare) or as_list(name)
    specs = [split_spec(item) for item in items]
    if len(specs) == 1 and version and not specs[0][1]:
        specs = [(specs[0][0], str(version).strip())]
    return specs


class NPM_Registry_Tool(BaseTool):
    tool_category = "Packages"
    load_with_all = False

    def __init__(self) -> None:
        super().__init__(
            tool_name="NPM_Registry_Tool",
            tool_description=(
                "Facts about an npm (JavaScript/TypeScript) package from the npm registry: description, latest "
                "version and dist-tags, versions count and recent release dates, license, deprecation, "
                "dependencies/peer/optional dependencies, Node engine, TypeScript types (bundled or @types), module "
                "format, repository, maintainers, unpacked size and file count, and weekly/monthly downloads. "
                "Compares up to 5 packages side by side. Not for vulnerabilities (use Package_Intelligence_Tool) "
                "or browser bundle size (use Bundle_Size_Tool)."),
            tool_version="1.0.0",
            input_types={
                "name": "str - Package name, e.g. 'react', '@types/node', 'lodash@4.17.21' or an npmjs.com URL. "
                        "Comma-separated names start a comparison.",
                "version": "str - Exact version, dist-tag ('next') or range ('^18') (optional; default latest).",
                "compare": "list[str] | str - Up to 5 packages to compare side by side, e.g. "
                           "['react', 'preact', 'solid-js'] (optional).",
                "releases": "int - How many recent stable releases to list (default 5, at most 15).",
            },
            output_type=("dict - {'name', 'version', 'description', 'license', 'deprecated', 'dist_tags', "
                         "'releases': {versions_count, recent_stable_releases, ...}, 'dependencies', "
                         "'peer_dependencies', 'engines', 'types', 'module_format', 'repository', 'maintainers', "
                         "'unpacked_size', 'file_count', 'downloads': {last_week, last_month}, ...}; in compare mode "
                         "{'packages': [rows], 'highlights': {...}}; {'error': ...} on failure."),
            demo_commands=[
                {"command": 'execution = tool.execute(name="react")', "description": "Facts about React's latest."},
                {"command": 'execution = tool.execute(name="@types/node", version="20.11.0")',
                 "description": "A scoped package at an exact version."},
                {"command": 'execution = tool.execute(compare=["axios", "ky", "got"])',
                 "description": "Compare three HTTP clients side by side."},
            ],
            user_metadata={
                "limitation": ("Release dates come from deps.dev and can lag new releases by hours; the full "
                               "version list is skipped for packages whose list exceeds 4 MB. Types detection reads "
                               "package.json only (an undeclared root index.d.ts is missed). " + VULN_HINT),
                "best_practice": ("Pass exact versions to inspect what is installed; use compare for choosing "
                                  "between libraries; pair with Bundle_Size_Tool for front-end weight and "
                                  "Package_Intelligence_Tool for security."),
            },
        )

    def execute(self, name: str = "", version: str = "", compare: Any = "", releases: int = 5) -> Dict[str, Any]:
        specs = parse_specs(name, version, compare)
        if not specs:
            return error_result("Give a package name, e.g. name='react', or compare=['react', 'preact'].")
        recent = as_int(releases, 5, 1, 15)
        for pkg, _ in specs:
            if name_problem(pkg):
                return error_result(name_problem(pkg))
        try:
            if len(specs) == 1:
                facts = npm_facts(specs[0][0], specs[0][1], recent)
                facts["note"] = VULN_HINT
                facts["source"] = [REGISTRY, "https://api.npmjs.org/downloads", "https://deps.dev"]
                return facts
            got = run_parallel({f"{i}": (lambda p=p: npm_facts(p[0], p[1], 3)) for i, p in
                                enumerate(specs[:MAX_COMPARE])}, workers=MAX_COMPARE)
        except ToolError as exc:
            return error_result(str(exc))
        rows = [{"name": specs[int(k)][0], "error": str(v)} if isinstance(v, ToolError) else compare_row(v)
                for k, v in got.items()]
        ok = [r for r in rows if "error" not in r]
        result: Dict[str, Any] = {
            "packages": rows,
            "highlights": {
                "most_weekly_downloads": best(ok, "weekly_downloads", True),
                "fewest_dependencies": best(ok, "dependencies", False),
                "smallest_unpacked": best(ok, "unpacked_size_bytes", False),
                "most_stable_releases_last_12_months": best(ok, "stable_releases_last_12_months", True),
                "types_bundled": [r["name"] for r in ok if r["types"] == "bundled"],
                "deprecated": [r["name"] for r in ok if r["deprecated"]],
            },
            "note": VULN_HINT,
            "source": [REGISTRY, "https://api.npmjs.org/downloads", "https://deps.dev"],
        }
        if len(specs) > MAX_COMPARE:
            result["truncated"] = f"Only the first {MAX_COMPARE} packages were compared."
        return result


# --------------------------------------------------------------------------- #
# Bundle_Size_Tool
# --------------------------------------------------------------------------- #
def download_times(gzip_bytes: Any) -> Optional[Dict[str, Any]]:
    if not isinstance(gzip_bytes, (int, float)):
        return None
    return {f"{k}_ms": round(gzip_bytes / 1024 / v * 1000) for k, v in SPEEDS_KB_S.items()}


def esm_estimate(name: str, version: str) -> Dict[str, Any]:
    """The package's own code as jsDelivr bundles and minifies it (+esm); dependencies stay external."""
    result = fetch_public_url(f"{JSD_CDN}/{plain_path(name)}@{quote(version, safe='')}/+esm",
                              max_bytes=FILE_MAX_BYTES, timeout=10)
    if result.status != 200:
        raise ToolError(f"jsDelivr could not build an ES module of {name}@{version} ({result.status}).")
    if result.truncated:
        return {"note": "jsDelivr's minified ES module build is over 5 MB."}
    code = result.body
    if code.startswith(b"/**"):
        end = code.find(b"*/", 0, 4000)
        code = code[end + 2:].lstrip() if end > 0 else code
    code = code.split(b"\n//# sourceMappingURL=")[0]
    head = code[:200_000].decode("utf-8", "replace")
    external = sorted(set(re.findall(r"""(?:from|import)\s*\(?\s*["']/npm/((?:@[^/@"']+/)?[^/@"']+)@""", head)))
    size = len(code)
    packed = len(gzip.compress(code, compresslevel=9, mtime=0))
    return {"minified_bytes": size, "minified": human_bytes(size), "gzip_bytes": packed, "gzip": human_bytes(packed),
            "external_dependencies": external[:20], "download_time": download_times(packed),
            "note": "Own code only, minified by jsDelivr (+esm, Rollup + esbuild), gzip computed here; "
                    "the external dependencies are NOT included."}


def bundle_one(name: str, version: str) -> Dict[str, Any]:
    if version and version_kind(version) != "exact":
        try:
            version = jsd_resolve(name, version)
        except ToolError as exc:
            if "No published version" in str(exc) or "no package" in str(exc):
                raise
    spec = f"{name}@{version}" if version else name
    try:
        data = http_get(BUNDLEPHOBIA, params={"package": spec}, cache_ttl=86400, timeout=15)
        if not isinstance(data, dict) or not isinstance(data.get("gzip"), (int, float)):
            raise ToolError("Bundlephobia returned no size.")
    except ToolError as exc:
        return bundle_fallback(name, version, str(exc))
    side_effects = data.get("hasSideEffects")
    es_module = bool(data.get("hasJSModule") or data.get("hasJSNext") or data.get("isModuleType"))
    composition = [{"name": d.get("name"), "approx_bytes": d.get("approximateSize")}
                   for d in (data.get("dependencySizes") or [])[:6] if isinstance(d, dict)]
    out = {
        "name": data.get("name", name), "version": data.get("version", version), "measured_by": "bundlephobia",
        "minified_bytes": data.get("size"), "minified": human_bytes(data.get("size")),
        "gzip_bytes": data.get("gzip"), "gzip": human_bytes(data.get("gzip")),
        "dependency_count": data.get("dependencyCount"),
        "es_module": es_module,
        "side_effects": side_effects if isinstance(side_effects, bool) else as_list(side_effects)[:10],
        "tree_shakeable": es_module and side_effects is False,
        "peer_dependencies": (data.get("peerDependencies") or [])[:10],
        "download_time": download_times(data.get("gzip")),
        "source": f"https://bundlephobia.com/package/{spec}",
    }
    if composition:
        out["composition"] = composition
    return out


def bundle_fallback(name: str, version: str, reason: str) -> Dict[str, Any]:
    manifest = fetch_manifest(name, version or "latest")
    resolved = str(manifest.get("version"))
    dist = manifest.get("dist") if isinstance(manifest.get("dist"), dict) else {}
    fmt = module_format(manifest)
    side_effects = manifest.get("sideEffects", "not declared")
    out: Dict[str, Any] = {
        "name": name, "version": resolved, "measured_by": "fallback", "bundle_size": None,
        "bundlephobia_error": clip(reason, 200),
        "npm_unpacked_size_bytes": dist.get("unpackedSize"), "npm_unpacked_size": human_bytes(dist.get("unpackedSize")),
        "npm_file_count": dist.get("fileCount"),
        "direct_dependencies": len(manifest.get("dependencies") or {}),
        "es_module": "ESM" in fmt, "module_format": fmt,
        "side_effects": side_effects if isinstance(side_effects, (bool, str)) else as_list(side_effects)[:10],
        "note": ("Bundlephobia was unavailable. npm_unpacked_size is the size of every file in the npm tarball "
                 "(sources, types, maps, docs, CJS and ESM copies): it is NOT the bundle size and usually "
                 "overstates it, and it excludes dependencies."),
        "source": [f"{REGISTRY}/{reg_path(name)}/{resolved}"],
    }
    if time_left(30) > 15:
        try:
            out["esm_estimate"] = esm_estimate(name, resolved)
            out["source"].append(f"{JSD_CDN}/{plain_path(name)}@{resolved}/+esm")
        except ToolError as exc:
            out["esm_estimate"] = {"error": str(exc)}
    return out


def size_key(row: Dict[str, Any]) -> Tuple[str, Optional[float]]:
    if isinstance(row.get("gzip_bytes"), (int, float)):
        return "gzip", row["gzip_bytes"]
    est = row.get("esm_estimate") or {}
    if isinstance(est.get("gzip_bytes"), (int, float)):
        return "esm_estimate", est["gzip_bytes"]
    return "unpacked", row.get("npm_unpacked_size_bytes")


class Bundle_Size_Tool(BaseTool):
    tool_category = "Packages"
    load_with_all = False

    def __init__(self) -> None:
        super().__init__(
            tool_name="Bundle_Size_Tool",
            tool_description=(
                "How much an npm package adds to a front-end bundle, from Bundlephobia: minified and gzip size, "
                "dependency count, ES module support (tree-shaking) and side effects, and download time on slow 3G "
                "and 4G. Compares up to 5 packages, smallest first. If Bundlephobia fails it falls back to the "
                "registry's unpacked size (not a bundle size) plus a jsDelivr build estimate. For general package "
                "facts use NPM_Registry_Tool."),
            tool_version="1.0.0",
            input_types={
                "name": "str - Package, e.g. 'dayjs' or 'lodash@4.17.21'; comma-separated names compare them.",
                "version": "str - Version, tag or range (optional; default latest).",
                "compare": "list[str] | str - Up to 5 packages to compare, e.g. ['moment', 'dayjs', 'date-fns'] "
                           "(optional).",
            },
            output_type=("dict - {'name', 'version', 'minified', 'gzip', 'gzip_bytes', 'dependency_count', "
                         "'es_module', 'side_effects', 'tree_shakeable', 'download_time': {slow_3g_ms, "
                         "emerging_4g_ms}, 'measured_by', 'source'}; compare mode {'packages': [...], "
                         "'smallest_first': [...]}; {'error': ...} on failure."),
            demo_commands=[
                {"command": 'execution = tool.execute(name="dayjs")', "description": "Bundle size of Day.js."},
                {"command": 'execution = tool.execute(compare=["moment", "dayjs", "date-fns"])',
                 "description": "Which date library is lightest?"},
                {"command": 'execution = tool.execute(name="react", version="18.2.0")',
                 "description": "Size of a specific version."},
            ],
            user_metadata={
                "limitation": ("Sizes are for importing the whole package entry; tree-shaking a few named imports "
                               "can be much smaller. Bundlephobia builds new packages slowly and may block or "
                               "rate-limit; the fallback is then only an estimate. Download times assume 50 kB/s "
                               "(slow 3G) and 875 kB/s (4G), transfer only. " + VULN_HINT),
                "best_practice": ("Compare alternatives in one call; check 'measured_by' before trusting numbers, "
                                  "and prefer packages with es_module true and side_effects false."),
            },
        )

    def execute(self, name: str = "", version: str = "", compare: Any = "") -> Dict[str, Any]:
        specs = parse_specs(name, version, compare)
        if not specs:
            return error_result("Give a package name, e.g. name='dayjs', or compare=['moment', 'dayjs'].")
        for pkg, _ in specs:
            if name_problem(pkg):
                return error_result(name_problem(pkg))
        if len(specs) == 1:
            try:
                result = bundle_one(*specs[0])
            except ToolError as exc:
                return error_result(str(exc))
            result["note_security"] = VULN_HINT
            return result
        got = run_parallel({f"{i}": (lambda p=p: bundle_one(*p)) for i, p in enumerate(specs[:MAX_COMPARE])},
                           workers=MAX_COMPARE)
        rows = [{"name": specs[int(k)][0], "error": str(v)} if isinstance(v, ToolError) else v for k, v in got.items()]
        ok = [r for r in rows if "error" not in r]
        measured = [(r, *size_key(r)) for r in ok]
        comparable = [m for m in measured if m[1] != "unpacked" and isinstance(m[2], (int, float))]
        if comparable:
            ranked = sorted(comparable, key=lambda m: m[2])
            ranked_by = "gzip size (Bundlephobia)"
            if any(m[1] == "esm_estimate" for m in comparable):
                ranked_by += "; fallback rows use the jsDelivr +esm estimate (own code, dependencies excluded)"
        else:
            ranked = sorted((m for m in measured if isinstance(m[2], (int, float))), key=lambda m: m[2])
            ranked_by = "npm unpacked size (NOT bundle size)"
        result: Dict[str, Any] = {
            "packages": rows,
            "smallest_first": [m[0]["name"] for m in ranked],
            "ranked_by": ranked_by,
            "note_security": VULN_HINT,
        }
        if len(specs) > MAX_COMPARE:
            result["truncated"] = f"Only the first {MAX_COMPARE} packages were compared."
        return result


# --------------------------------------------------------------------------- #
# JSDelivr_Stats_Tool
# --------------------------------------------------------------------------- #
def series(dates: Any) -> Dict[str, int]:
    """Daily counts as is for short periods, summed by month for long ones."""
    if not isinstance(dates, dict):
        return {}
    if len(dates) <= 31:
        return {k: v for k, v in dates.items() if isinstance(v, (int, float))}
    months: Dict[str, int] = {}
    for day, count in dates.items():
        if isinstance(count, (int, float)):
            months[day[:7]] = months.get(day[:7], 0) + int(count)
    return months


def metric(block: Any, as_bytes: bool) -> Dict[str, Any]:
    block = block if isinstance(block, dict) else {}
    total = block.get("total")
    prev = (block.get("prev") or {}).get("total")
    out: Dict[str, Any] = {"total": total, "rank": block.get("rank"), "npm_rank": block.get("typeRank")}
    if as_bytes:
        out["total_human"] = human_bytes(total)
    if isinstance(total, (int, float)) and isinstance(prev, (int, float)) and prev:
        out["change_vs_previous_period_pct"] = round((total - prev) / prev * 100, 1)
    return out


def split_cdn_input(name: str, version: str, file: str) -> Tuple[str, str, str]:
    match = CDN_URL_RE.match((name or "").strip())
    if match:
        parts = match.group(1).split("?")[0].split("/")
        count = 2 if parts[0].startswith("@") else 1
        pkg, ver = split_spec(unquote("/".join(parts[:count])))
        return pkg, version or ver, file or unquote("/".join(parts[count:]))
    pkg, ver = split_spec(name)
    return pkg, version or ver, file


class JSDelivr_Stats_Tool(BaseTool):
    tool_category = "Packages"
    load_with_all = False

    def __init__(self) -> None:
        super().__init__(
            tool_name="JSDelivr_Stats_Tool",
            tool_description=(
                "jsDelivr CDN data for an npm package: CDN popularity (hits, bandwidth, rank, trend, most-used "
                "versions), versions and tags, the files of a version with ready CDN URLs, and on request a "
                "Subresource Integrity (sha384) hash with the <script>/<link> tag for one file. Use it to embed a "
                "library from a CDN; for registry facts and npm downloads use NPM_Registry_Tool."),
            tool_version="1.0.0",
            input_types={
                "name": "str - npm package, e.g. 'jquery', 'bootstrap@5.3.3', or a cdn.jsdelivr.net/npm/... URL.",
                "mode": "str - 'overview' (default), 'stats', 'versions' or 'files'.",
                "version": "str - Version, tag or range (default latest), for files, CDN URLs and SRI.",
                "period": "str - day, week, month (default), quarter, year, or YYYY / YYYY-MM.",
                "file": "str - File in the package, e.g. 'dist/js/bootstrap.min.js' (for sri); in files mode, "
                        "lists only paths containing this text.",
                "sri": "bool - Download the file (max 5 MB) and return its sha384 integrity and HTML tag.",
                "limit": "int - Maximum versions or files listed (default 20, at most 100).",
            },
            output_type=("dict - overview/stats: {'hits': {total, rank, npm_rank, change_vs_previous_period_pct}, "
                         "'bandwidth', 'top_versions', 'tags', 'cdn'}; versions: {'tags', 'versions', "
                         "'versions_count'}; files: {'files': [{name, size, url}], 'entrypoints'}; sri: "
                         "{'url', 'integrity', 'html'}; {'error': ...} on failure."),
            demo_commands=[
                {"command": 'execution = tool.execute(name="jquery")',
                 "description": "CDN popularity, tags and entry URL of jQuery."},
                {"command": 'execution = tool.execute(name="bootstrap", version="5.3.3", '
                            'file="dist/css/bootstrap.min.css", sri=True)',
                 "description": "SRI hash and <link> tag for Bootstrap's CSS."},
                {"command": 'execution = tool.execute(name="chart.js", mode="files", file="dist")',
                 "description": "List the dist files of Chart.js with CDN URLs."},
            ],
            user_metadata={
                "limitation": ("Hits count CDN requests on jsDelivr only, not npm installs. SRI is refused for "
                               "files jsDelivr generates on the fly (+esm, auto-minified .min.js), whose bytes can "
                               "change. " + VULN_HINT),
                "best_practice": ("Pin an exact version for SRI (ranges are resolved first); use mode='files' to "
                                  "find the right file, then sri=True with that file."),
            },
        )

    def execute(self, name: str = "", mode: str = "", version: str = "", period: str = "month", file: str = "",
                sri: Any = False, limit: int = 20) -> Dict[str, Any]:
        pkg, version, file = split_cdn_input(str(name or ""), str(version or "").strip(), str(file or "").strip())
        if name_problem(pkg):
            return error_result(name_problem(pkg))
        mode = (str(mode or "").strip().lower() or "overview").replace("popularity", "stats")
        if mode not in ("overview", "stats", "versions", "files", "sri"):
            return error_result("mode must be 'overview', 'stats', 'versions' or 'files' (or set sri=True).")
        period = str(period or "month").strip().lower()
        period = PERIOD_ALIASES.get(period, period).replace("-q", "-Q")
        if not PERIOD_RE.match(period):
            return error_result("period must be day, week, month, quarter, year, or a date like 2024 or 2024-05.")
        limit = as_int(limit, 20, 1, 100)
        file = file.lstrip("/")
        if file and (len(file) > 300 or ".." in file.split("/") or not FILE_RE.match(file)):
            return error_result("file must be a plain path inside the package, e.g. 'dist/jquery.min.js'.")
        try:
            if as_bool(sri) or mode == "sri":
                return self._sri(pkg, version, file)
            if mode == "versions":
                return self._versions(pkg, limit)
            if mode == "files":
                return self._files(pkg, version, file, limit, period)
            return self._stats(pkg, version, period, overview=mode == "overview")
        except ToolError as exc:
            return error_result(str(exc))

    @staticmethod
    def _base(pkg: str) -> str:
        return f"{JSD_DATA}/packages/npm/{plain_path(pkg)}"

    def _stats(self, pkg: str, version: str, period: str, overview: bool) -> Dict[str, Any]:
        stats_url = f"{JSD_DATA}/stats/packages/npm/{plain_path(pkg)}"
        calls: Dict[str, Callable[[], Any]] = {
            "stats": lambda: http_get(stats_url, params={"period": period}, cache_ttl=3600),
            "top": lambda: http_get(f"{stats_url}/versions", params={"period": period, "limit": 5}, cache_ttl=3600),
        }
        if overview:
            calls["version"] = lambda: jsd_resolve(pkg, version or "latest")
            calls["tags"] = lambda: http_get(f"{REGISTRY}/-/package/{reg_path(pkg)}/dist-tags", cache_ttl=600)
        got = run_parallel(calls)
        if isinstance(got["stats"], ToolError):
            raise got["stats"]
        if overview and isinstance(got["version"], ToolError):
            raise got["version"]
        stats = got["stats"] if isinstance(got["stats"], dict) else {}
        hits = metric(stats.get("hits"), False)
        out: Dict[str, Any] = {"name": pkg, "period": period, "hits": hits,
                               "bandwidth": metric(stats.get("bandwidth"), True)}
        if not hits.get("total"):
            out["note"] = "No jsDelivr traffic in this period (the package may not be used from the CDN)."
        top = got["top"] if isinstance(got["top"], list) else []
        total = hits.get("total") or 0
        out["top_versions"] = [{"version": t.get("version"), "hits": (t.get("hits") or {}).get("total"),
                                "share_pct": round((t.get("hits") or {}).get("total", 0) / total * 100, 1)
                                if total else None} for t in top[:5] if isinstance(t, dict)]
        if not overview:
            out["hits_series"] = series((stats.get("hits") or {}).get("dates"))
        else:
            resolved = got["version"]
            if isinstance(got["tags"], dict):
                out["tags"] = dict(list(got["tags"].items())[:10])
            out["cdn"] = self._cdn(pkg, resolved)
        out["source"] = f"https://www.jsdelivr.com/package/npm/{plain_path(pkg)}"
        return out

    def _cdn(self, pkg: str, version: str) -> Dict[str, Any]:
        cdn: Dict[str, Any] = {"version": version, "esm_import": f"{JSD_CDN}/{plain_path(pkg)}@{version}/+esm"}
        try:
            entry = http_get(f"{self._base(pkg)}@{quote(version, safe='')}/entrypoints", cache_ttl=86400)
            for kind, item in ((entry or {}).get("entrypoints") or {}).items():
                if isinstance(item, dict) and item.get("file"):
                    cdn[f"{kind}_url"] = f"{JSD_CDN}/{plain_path(pkg)}@{version}{item['file']}"
        except ToolError:
            pass
        major = version.split(".")[0]
        cdn["auto_updating_major"] = f"{JSD_CDN}/{plain_path(pkg)}@{major}"
        return cdn

    def _versions(self, pkg: str, limit: int) -> Dict[str, Any]:
        try:
            data = http_get(self._base(pkg), cache_ttl=900)
        except ToolError as exc:
            if not_found(exc):
                raise ToolError(f"npm has no package named '{pkg}'.") from None
            raise
        versions = [v.get("version") for v in (data.get("versions") or []) if isinstance(v, dict)]
        stable = [v for v in versions if v and "-" not in v]
        return {"name": pkg, "tags": dict(list((data.get("tags") or {}).items())[:10]),
                "versions_count": len(versions), "stable_versions_count": len(stable),
                "versions": versions[:limit], "latest_stable": stable[:5],
                "source": f"{JSD_DATA}/packages/npm/{plain_path(pkg)}"}

    def _listing(self, pkg: str, version: str) -> Tuple[str, Dict[str, Any]]:
        resolved = version if version_kind(version or "x") == "exact" else jsd_resolve(pkg, version or "latest")
        try:
            data = http_get(f"{self._base(pkg)}@{quote(resolved, safe='')}", params={"structure": "flat"},
                            cache_ttl=86400)
        except ToolError as exc:
            if not_found(exc):
                raise ToolError(f"jsDelivr has no {pkg}@{resolved}.") from None
            raise
        return resolved, data if isinstance(data, dict) else {}

    def _files(self, pkg: str, version: str, needle: str, limit: int, period: str) -> Dict[str, Any]:
        resolved, data = self._listing(pkg, version)
        files = [f for f in (data.get("files") or []) if isinstance(f, dict) and f.get("name")]
        shown = [f for f in files if needle.lower() in f["name"].lower()] if needle else files
        prefix = f"{JSD_CDN}/{plain_path(pkg)}@{resolved}"
        out: Dict[str, Any] = {
            "name": pkg, "version": resolved, "files_count": len(files),
            "total_size": human_bytes(sum(f.get("size") or 0 for f in files)),
            "default_file": data.get("default"),
            "files": [{"name": f["name"], "size": f.get("size"), "url": prefix + quote(f["name"], safe="/@+~")}
                      for f in shown[:limit]],
        }
        if len(shown) > limit:
            out["more_files"] = len(shown) - limit
        try:
            popular = http_get(f"{JSD_DATA}/stats/packages/npm/{plain_path(pkg)}@{quote(resolved, safe='')}/files",
                               params={"period": period, "limit": 5}, cache_ttl=3600)
            out["most_requested_files"] = [{"name": p.get("name"), "hits": (p.get("hits") or {}).get("total")}
                                           for p in popular[:5] if isinstance(p, dict)]
        except (ToolError, TypeError):
            pass
        out["cdn"] = self._cdn(pkg, resolved)
        out["source"] = f"{JSD_DATA}/packages/npm/{plain_path(pkg)}@{resolved}?structure=flat"
        return out

    def _sri(self, pkg: str, version: str, file: str) -> Dict[str, Any]:
        resolved, data = self._listing(pkg, version)
        listed = {f["name"].lstrip("/"): f for f in (data.get("files") or []) if isinstance(f, dict) and f.get("name")}
        notes = []
        if version_kind(version or "x") != "exact":
            notes.append(f"'{version or 'latest'}' resolved to {resolved}; SRI must pin this exact version.")
        if not file:
            try:
                entry = http_get(f"{self._base(pkg)}@{quote(resolved, safe='')}/entrypoints", cache_ttl=86400)
                points = (entry or {}).get("entrypoints") or {}
                file = str((points.get("js") or points.get("css") or {}).get("file") or "").lstrip("/")
            except ToolError:
                file = ""
            if file not in listed:
                file = str(data.get("default") or "").lstrip("/")
            if file not in listed:
                return error_result("Name the file to hash, e.g. file='dist/app.min.js' (see mode='files').")
            notes.append(f"No file given; used the entry point {file}.")
        if file not in listed:
            close = [n for n in listed if file.rsplit("/", 1)[-1].split(".")[0].lower() in n.lower()][:8]
            return error_result(f"{file} is not a file of {pkg}@{resolved}. jsDelivr would generate it on the fly, "
                                "and generated files must not be used with SRI.", similar_files=close)
        info = listed[file]
        if (info.get("size") or 0) > FILE_MAX_BYTES:
            return error_result(f"{file} is {human_bytes(info.get('size'))}; SRI hashing is limited to 5 MB.")
        url = f"{JSD_CDN}/{plain_path(pkg)}@{resolved}/{quote(file, safe='/@+~')}"
        fetched = fetch_public_url(url, max_bytes=FILE_MAX_BYTES + 1, timeout=15)
        if fetched.status != 200:
            raise ToolError(f"cdn.jsdelivr.net answered {fetched.status} for {url}.")
        if fetched.truncated or len(fetched.body) > FILE_MAX_BYTES:
            raise ToolError(f"{file} is larger than 5 MB.")
        body = fetched.body
        integrity = "sha384-" + base64.b64encode(hashlib.sha384(body).digest()).decode()
        sha256 = base64.b64encode(hashlib.sha256(body).digest()).decode()
        if file.endswith(".css"):
            html = f'<link rel="stylesheet" href="{url}" integrity="{integrity}" crossorigin="anonymous">'
        elif file.endswith((".js", ".mjs", ".cjs")):
            kind = ' type="module"' if file.endswith(".mjs") else ""
            html = f'<script{kind} src="{url}" integrity="{integrity}" crossorigin="anonymous"></script>'
        else:
            html = None
        out: Dict[str, Any] = {"name": pkg, "version": resolved, "file": file, "url": url, "size": len(body),
                               "integrity": integrity, "html": html,
                               "matches_jsdelivr_listing": (info.get("hash") == sha256) if info.get("hash") else None,
                               "source": url}
        if notes:
            out["notes"] = notes
        return out
