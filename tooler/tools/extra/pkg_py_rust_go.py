"""Registry facts for Python, Rust and Go packages, read from each ecosystem's own public service (no keys needed).

* ``PyPI_Downloads_Tool``: the PyPI JSON API (project and release metadata, yanked releases, files and wheels) and
  pypistats.org (downloads without mirrors, 30-day trend, Python-version and OS split; pypistats data lags about a
  day and covers the last 180 days). Compares up to 5 packages side by side.
* ``Crates_Registry_Tool``: the crates.io API (crate, versions, one version, its dependencies, reverse dependency
  count, search). crates.io asks API clients for at most one request per second, so this module spaces its own
  crates.io requests at least a second apart and caches answers for 30 minutes; a call makes 2 to 5 requests.
* ``Go_Module_Tool``: the Go module proxy (proxy.golang.org): ``@v/list``, ``@latest``, ``.info`` and ``.mod``
  files, parsed for require/replace/exclude/retract directives, the ``// Deprecated:`` comment and the go
  directive. Module paths and versions are case-encoded for the proxy ('!' + lowercase for capitals).

Known vulnerabilities and safe upgrade versions are not the job of these tools: Package_Intelligence_Tool (deps.dev
and OSV) covers them for all three ecosystems.
"""

from __future__ import annotations

import json
import re
import threading
import time
from datetime import date, datetime, timezone
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import quote

from ..base import BaseTool, time_left
from ._common import ToolError, clip, error_result, http_get

PYPI = "https://pypi.org/pypi"
PYPISTATS = "https://pypistats.org/api/packages"
CRATES = "https://crates.io/api/v1"
GOPROXY = "https://proxy.golang.org"

PYPI_TTL = 900.0
STATS_TTL = 3 * 3600.0  # pypistats updates once a day
CRATES_TTL = 1800.0
GO_TTL = 900.0
MAX_RESULT_CHARS = 7800
MAX_COMPARE = 5
VULN_NOTE = "For known vulnerabilities and safe upgrade versions use Package_Intelligence_Tool."


# --------------------------------------------------------------------------- #
# Shared helpers
# --------------------------------------------------------------------------- #
def _as_int(value: Any, default: int, low: int, high: int) -> int:
    try:
        number = int(float(str(value).strip())) if value not in (None, "") else default
    except (TypeError, ValueError):
        number = default
    return max(low, min(number, high))


def _as_bool(value: Any, default: bool) -> bool:
    if isinstance(value, bool):
        return value
    if value is None or value == "":
        return default
    if isinstance(value, (int, float)):
        return bool(value)
    text = str(value).strip().lower()
    if text in ("1", "true", "yes", "y", "on"):
        return True
    if text in ("0", "false", "no", "n", "off", "none"):
        return False
    return default


def _as_list(value: Any) -> List[str]:
    if value is None:
        return []
    if isinstance(value, str):
        items: List[Any] = re.split(r"[,\s;]+", value[:2000])
    elif isinstance(value, (list, tuple, set)):
        items = list(value)[:50]
    else:
        items = [value]
    return [str(item).strip() for item in items if str(item).strip()]


def _day(stamp: Any) -> Optional[str]:
    """'2024-05-29T15:37:47.027275Z' -> '2024-05-29'."""
    text = str(stamp or "")
    return text[:10] if re.match(r"^\d{4}-\d{2}-\d{2}", text) else None


def _days_since(day: Optional[str]) -> Optional[int]:
    if not day:
        return None
    try:
        return (datetime.now(timezone.utc).date() - date.fromisoformat(day)).days
    except ValueError:
        return None


def _fit(result: Dict[str, Any], trims: List[str], limit: int = MAX_RESULT_CHARS) -> Dict[str, Any]:
    """Halve the lists/dicts at the dotted paths in ``trims`` (in order) until the JSON fits ``limit`` characters."""
    def size() -> int:
        return len(json.dumps(result, default=str))

    shortened = False
    for path in trims:
        while size() > limit:
            *head, last = path.split(".")
            parent: Any = result
            for part in head:
                parent = parent.get(part) if isinstance(parent, dict) else None
            if not isinstance(parent, dict):
                break
            value = parent.get(last)
            if isinstance(value, list) and len(value) > 1:
                parent[last] = value[: len(value) // 2]
            elif isinstance(value, dict) and len(value) > 1:
                parent[last] = dict(list(value.items())[: len(value) // 2])
            else:
                break
            shortened = True
    if shortened:
        result["note"] = (result.get("note", "") + " Some lists were shortened to fit the result size.").strip()
    return result


# --------------------------------------------------------------------------- #
# PyPI
# --------------------------------------------------------------------------- #
_PEP508_NAME = re.compile(r"^[A-Za-z0-9](?:[A-Za-z0-9._-]{0,200}[A-Za-z0-9])?$")
_PRERELEASE = re.compile(r"(?:\d|[._-])(?:a|b|c|rc|alpha|beta|pre|preview)(?:[._-]?\d+)?(?:$|[._-])|dev")


def normalize_pypi_name(name: str) -> str:
    """PEP 503 normalization: runs of '-', '_' and '.' become '-', lowercase."""
    return re.sub(r"[-_.]+", "-", name).lower()


def parse_pypi_spec(text: str) -> Tuple[str, str]:
    """'requests', 'requests==2.31.0', 'Django[argon2]>=4', 'pip install httpx', a pypi.org URL -> (name, version)."""
    text = (text or "").strip()[:300]
    text = re.sub(r"^(?:pip3?|uv pip|python3? -m pip)\s+install\s+(?:-U\s+)?", "", text, flags=re.I)
    url = re.match(r"^(?:https?://)?(?:www\.)?pypi\.(?:org|python\.org)/(?:project|pypi)/([^/\s]+)(?:/([^/\s]+))?",
                   text, flags=re.I)
    if url:
        version = url.group(2) or ""
        return url.group(1), "" if version in ("json", "") else version
    text = text.split(";", 1)[0].strip()
    match = re.match(r"^([A-Za-z0-9][A-Za-z0-9._-]*)\s*(?:\[[^\]]*\])?\s*(?:(===?|@)\s*v?([A-Za-z0-9.!+_-]+))?", text)
    if not match:
        return text, ""
    return match.group(1), match.group(3) or ""


def is_prerelease(version: str) -> bool:
    return bool(_PRERELEASE.search(version.split("+", 1)[0].lower()))


def _wheel_platform(tag: str) -> str:
    """'manylinux_2_17_x86_64' -> 'linux-x86_64', 'musllinux_1_2_aarch64' -> 'linux-musl-aarch64', ..."""
    tag = tag.lower()
    linux = re.match(r"^(manylinux|musllinux)(?:_\d+_\d+|1|2010|2014)?_(.+)$", tag)
    if linux:
        return ("linux-musl-" if linux.group(1) == "musllinux" else "linux-") + linux.group(2)
    if tag.startswith("linux_"):
        return "linux-" + tag[6:]
    mac = re.match(r"^macosx_\d+_\d+_(.+)$", tag)
    if mac:
        return "macos-" + mac.group(1)
    windows = {"win32": "windows-x86", "win_amd64": "windows-x86_64", "win_arm64": "windows-arm64",
               "win_ia64": "windows-ia64"}
    if tag in windows:
        return windows[tag]
    for system in ("android", "ios", "emscripten", "pyodide"):
        if tag.startswith(system):
            return system
    return tag


def summarize_files(files: List[Dict[str, Any]]) -> Dict[str, Any]:
    """What a release ships: sdist, pure-Python wheels or platform wheels, and for which platforms and Pythons."""
    sdist = False
    pure = platform = 0
    platforms: set = set()
    pythons: set = set()
    abi3 = free_threaded = False
    other: List[str] = []
    for item in files or []:
        filename = str(item.get("filename") or "")
        if filename.endswith(".whl"):
            parts = filename[:-4].split("-")
            if len(parts) < 5:
                continue
            python_tag, abi_tag, platform_tag = parts[-3], parts[-2], parts[-1]
            if platform_tag == "any":
                pure += 1
            else:
                platform += 1
                platforms.update(_wheel_platform(p) for p in platform_tag.split("."))
            for tag in python_tag.split("."):
                cpython = re.match(r"^cp(\d)(\d+)$", tag)
                pythons.add(f"{cpython.group(1)}.{cpython.group(2)}" if cpython else tag)
            abi3 = abi3 or abi_tag == "abi3"
            free_threaded = free_threaded or bool(re.match(r"^cp\d+t$", abi_tag))
        elif item.get("packagetype") == "sdist" or filename.endswith((".tar.gz", ".zip", ".tar.bz2", ".tgz")):
            sdist = True
        elif filename:
            other.append(str(item.get("packagetype") or filename.rsplit(".", 1)[-1]))
    if platform:
        kind = "platform wheels" + (" + pure wheel" if pure else "")
    elif pure:
        kind = "pure-Python wheel"
    elif sdist:
        kind = "sdist only (installs build from source)"
    elif other:
        kind = "legacy files only (" + ", ".join(sorted(set(other))) + ")"
    else:
        kind = "no files"

    def python_order(tag: str) -> Tuple[int, Any]:
        number = re.match(r"^(\d+)\.(\d+)$", tag)
        return (0, (int(number.group(1)), int(number.group(2)))) if number else (1, tag)

    summary: Dict[str, Any] = {"kind": kind, "sdist": sdist, "pure_wheels": pure, "platform_wheels": platform}
    if platforms:
        summary["platforms"] = sorted(platforms)
    if pythons:
        summary["python_tags"] = sorted(pythons, key=python_order)
    if abi3:
        summary["abi3"] = True
    if free_threaded:
        summary["free_threaded_wheels"] = True
    return summary


def _pypi_license(info: Dict[str, Any]) -> Optional[str]:
    expression = (info.get("license_expression") or "").strip()
    if expression:
        return clip(expression, 120)
    text = (info.get("license") or "").strip()
    if text and len(text) <= 80 and "\n" not in text:
        return text
    classifiers = [c.split(" :: ")[-1] for c in info.get("classifiers") or [] if str(c).startswith("License ::")]
    if classifiers:
        return "; ".join(classifiers)
    if text:
        return clip(text.splitlines()[0], 80) + " (license text in metadata)"
    return None


def _classifier_values(info: Dict[str, Any], prefix: str) -> List[str]:
    return [str(c)[len(prefix):] for c in info.get("classifiers") or [] if str(c).startswith(prefix)]


def _release_rows(releases: Dict[str, Any]) -> List[Dict[str, Any]]:
    """One row per release with its first upload date, newest first; releases without files go last."""
    rows = []
    for version, files in (releases or {}).items():
        files = files or []
        stamps = [f.get("upload_time_iso_8601") or f.get("upload_time") or "" for f in files]
        stamps = [s for s in stamps if s]
        yanked = bool(files) and all(f.get("yanked") for f in files)
        reasons = {f.get("yanked_reason") for f in files if f.get("yanked_reason")}
        rows.append({"version": version, "date": _day(min(stamps)) if stamps else None, "stamp": min(stamps, default=""),
                     "yanked": yanked, "yanked_reason": next(iter(reasons), None), "files": len(files),
                     "prerelease": is_prerelease(version)})
    rows.sort(key=lambda r: (r["stamp"] != "", r["stamp"]), reverse=True)
    return rows


def _dependencies(requires_dist: List[str]) -> Dict[str, Any]:
    required, optional = [], 0
    for requirement in requires_dist or []:
        text = str(requirement)
        if "extra ==" in text.replace(" ", "").replace("extra==", "extra =="):
            optional += 1
            continue
        required.append(clip(text.split(";", 1)[0].strip(), 80))
    return {"required": required[:25], "required_count": len(required), "optional_count": optional}


def _trend(rows: List[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
    per_day: Dict[str, int] = {}
    for row in rows or []:
        if row.get("category") not in (None, "without_mirrors"):
            continue
        day = str(row.get("date") or "")
        per_day[day] = per_day.get(day, 0) + int(row.get("downloads") or 0)
    days = sorted(d for d in per_day if d)
    if len(days) < 14:
        return None

    def change(current: int, previous: int) -> Optional[float]:
        return round((current - previous) / previous * 100, 1) if previous else None

    last30 = sum(per_day[d] for d in days[-30:])
    prev30 = sum(per_day[d] for d in days[-60:-30]) if len(days) >= 60 else 0
    last7 = sum(per_day[d] for d in days[-7:])
    prev7 = sum(per_day[d] for d in days[-14:-7])
    pct = change(last30, prev30)
    basis = pct if pct is not None else change(last7, prev7)
    direction = "flat" if basis is None or abs(basis) < 5 else ("rising" if basis > 0 else "falling")
    return {"last_30_days": last30, "previous_30_days": prev30 or None, "change_30d_pct": pct,
            "last_7_vs_previous_7_pct": change(last7, prev7), "direction": direction,
            "daily_average_30d": last30 // max(1, len(days[-30:])), "total_180d": sum(per_day.values()),
            "data_from": days[0], "data_through": days[-1]}


def _share(rows: List[Dict[str, Any]], top: int = 8, days: int = 30) -> Dict[str, float]:
    """Percent of downloads per category over the last ``days`` days of data."""
    dates = sorted({str(r.get("date") or "") for r in rows or []})
    window = set(dates[-days:])
    totals: Dict[str, int] = {}
    for row in rows or []:
        if str(row.get("date") or "") not in window:
            continue
        category = str(row.get("category") or "null")
        category = "unknown" if category in ("null", "None", "") else category
        totals[category] = totals.get(category, 0) + int(row.get("downloads") or 0)
    total = sum(totals.values())
    if not total:
        return {}
    ordered = sorted(totals.items(), key=lambda kv: kv[1], reverse=True)
    share = {name: round(count / total * 100, 1) for name, count in ordered[:top]}
    rest = sum(count for _, count in ordered[top:])
    if rest:
        share["other"] = round(rest / total * 100, 1)
    return share


class PyPI_Downloads_Tool(BaseTool):
    tool_category = "Packages"
    load_with_all = False

    def __init__(self) -> None:
        super().__init__(
            tool_name="PyPI_Downloads_Tool",
            tool_description=(
                "Facts and download statistics for a Python package from PyPI's JSON API and pypistats.org: "
                "summary, latest version and its date, recent release dates, yanked releases, requires_python, "
                "license, development status, project URLs, wheel availability (pure-Python, platform wheels or "
                "sdist only), dependencies, and downloads (last day/week/month, 30-day trend, Python-version and "
                "OS split). Compares up to 5 packages side by side. For known vulnerabilities and upgrade "
                "versions use Package_Intelligence_Tool."),
            tool_version="1.0.0",
            input_types={
                "package": "str - PyPI project name, e.g. 'requests'; 'name==version', a pypi.org URL or a "
                           "comma-separated list (compared) also work.",
                "version": "str - A specific release to describe (default: the latest).",
                "compare": "list[str] - Other packages to compare with `package` side by side (5 in total at "
                           "most), e.g. ['httpx', 'aiohttp'].",
                "include_downloads": "bool - Fetch pypistats download numbers (default true).",
                "releases": "int - How many recent releases to list with dates (default 8, at most 30).",
            },
            output_type=(
                "dict - One package: {'name', 'summary', 'latest_version', 'latest_release_date', "
                "'days_since_latest_release', 'requires_python', 'license', 'development_status', "
                "'python_classifiers', 'project_urls', 'files' (wheel kind, platforms, python tags), "
                "'dependencies', 'recent_releases', 'yanked_releases', 'downloads' {'last_day', 'last_week', "
                "'last_month', 'trend', 'python_versions_pct', 'os_pct'}, 'source'}. Compare: {'packages': [...], "
                "'ranking_by_last_month': [...]}. {'error': ...} on failure."),
            demo_commands=[
                {"command": 'execution = tool.execute(package="requests")',
                 "description": "PyPI facts, wheels and download trend for requests."},
                {"command": 'execution = tool.execute(package="httpx", compare=["requests", "aiohttp"])',
                 "description": "Compare three HTTP clients by downloads, release freshness and wheels."},
                {"command": 'execution = tool.execute(package="numpy", version="1.26.4", include_downloads=False)',
                 "description": "Which Python versions and platforms numpy 1.26.4 ships wheels for."},
            ],
            user_metadata={
                "limitation": (
                    "PyPI only (not conda). pypistats counts downloads without mirrors, lags about a day and keeps "
                    "180 days; CI traffic inflates counts, so treat them as relative popularity. Python-version "
                    "and OS shares cover the last 30 days of data. Vulnerabilities are only counted, not "
                    "explained: " + VULN_NOTE),
                "best_practice": (
                    "Use it to judge a Python package's popularity, freshness, platform support and whether it "
                    "installs from wheels; use `compare` to choose between alternatives. " + VULN_NOTE +
                    " For Rust crates use Crates_Registry_Tool, for Go modules Go_Module_Tool."),
            },
        )

    # ------------------------------------------------------------------ #
    def execute(self, package: str = "", version: str = "", compare: Any = None, include_downloads: Any = True,
                releases: Any = 8) -> Dict[str, Any]:
        include_downloads = _as_bool(include_downloads, True)
        releases_n = _as_int(releases, 8, 1, 30)
        names = _as_list(package) if isinstance(package, (list, tuple)) or "," in str(package or "") \
            else ([str(package).strip()] if str(package or "").strip() else [])
        names += _as_list(compare)
        specs: List[Tuple[str, str]] = []
        seen = set()
        for raw in names:
            name, spec_version = parse_pypi_spec(raw)
            if not _PEP508_NAME.match(name or ""):
                return error_result(f"'{clip(raw, 60)}' is not a valid PyPI project name.")
            key = normalize_pypi_name(name)
            if key not in seen:
                seen.add(key)
                specs.append((key, spec_version))
        if not specs:
            return error_result("Give a PyPI package name, e.g. package='requests'.")
        if len(specs) > MAX_COMPARE:
            return error_result(f"Compare at most {MAX_COMPARE} packages at once ({len(specs)} were given).")
        if len(specs) > 1:
            return self._compare(specs, include_downloads)
        name, spec_version = specs[0]
        version = str(version or "").strip().lstrip("=").strip() or spec_version
        if version.lower() == "latest":
            version = ""
        if version and not re.match(r"^v?[A-Za-z0-9.!+_-]{1,60}$", version):
            return error_result(f"'{clip(version, 60)}' is not a valid version string.")
        return self._single(name, version.lstrip("v") if re.match(r"^v\d", version) else version,
                            include_downloads, releases_n)

    # ------------------------------------------------------------------ #
    @staticmethod
    def _project(name: str) -> Dict[str, Any]:
        try:
            data = http_get(f"{PYPI}/{quote(name)}/json", cache_ttl=PYPI_TTL)
        except ToolError as exc:
            if "404" in str(exc):
                raise ToolError(f"PyPI has no project named '{name}'. Check the spelling (PyPI names can differ "
                                f"from import names, e.g. 'beautifulsoup4' for bs4).") from None
            raise
        if not isinstance(data, dict) or not isinstance(data.get("info"), dict):
            raise ToolError("PyPI returned an unexpected answer.")
        return data

    def _single(self, name: str, version: str, include_downloads: bool, releases_n: int) -> Dict[str, Any]:
        try:
            project = self._project(name)
        except ToolError as exc:
            return error_result(str(exc))
        info = project["info"]
        rows = _release_rows(project.get("releases") or {})
        latest = str(info.get("version") or "")
        by_version = {r["version"]: r for r in rows}
        files = project.get("urls") or []
        vulnerabilities = project.get("vulnerabilities") or []
        notes: List[str] = []
        if version and version != latest:
            if version not in by_version:
                alt = [v for v in by_version if re.sub(r"(\.0)+$", "", v) == re.sub(r"(\.0)+$", "", version)]
                if not alt:
                    recent = [r["version"] for r in rows[:10]]
                    return error_result(f"{info.get('name') or name} has no release '{version}' on PyPI.",
                                        latest_version=latest, recent_versions=recent)
                version = alt[0]
            try:
                release = http_get(f"{PYPI}/{quote(name)}/{quote(version)}/json", cache_ttl=PYPI_TTL)
                info = release.get("info") or info
                files = release.get("urls") or (project.get("releases") or {}).get(version) or []
                vulnerabilities = release.get("vulnerabilities") or []
            except ToolError as exc:
                files = (project.get("releases") or {}).get(version) or []
                notes.append(f"Release metadata for {version} could not be read ({exc}); using the latest "
                             "release's metadata for everything but files.")
            notes.append(f"A newer version exists: {latest}." if by_version.get(version, {}).get("stamp", "")
                         < by_version.get(latest, {}).get("stamp", "") else f"The latest version is {latest}.")
        described = version or latest
        row = by_version.get(described, {})
        latest_row = by_version.get(latest, {})
        project_urls = dict(list((info.get("project_urls") or {}).items())[:8])
        if info.get("home_page") and info["home_page"] not in project_urls.values():
            project_urls["Homepage"] = info["home_page"]
        status = _classifier_values(info, "Development Status :: ")
        python_classifiers = [v for v in _classifier_values(info, "Programming Language :: Python :: ")
                              if re.match(r"^\d+(\.\d+)?$", v)]
        stable = [r for r in rows if not r["prerelease"] and not r["yanked"] and r["files"]]
        result: Dict[str, Any] = {
            "name": info.get("name") or name,
            "normalized_name": name,
            "summary": clip(info.get("summary") or "", 300),
            "latest_version": latest,
            "latest_release_date": latest_row.get("date"),
            "days_since_latest_release": _days_since(latest_row.get("date")),
        }
        if version:
            result["version"] = described
            result["version_release_date"] = row.get("date")
            if row.get("yanked"):
                result["version_yanked"] = row.get("yanked_reason") or True
        if stable and stable[0]["version"] != latest:
            result["latest_stable_version"] = stable[0]["version"]
        result.update({
            "requires_python": info.get("requires_python") or None,
            "license": _pypi_license(info),
            "development_status": status[0] if status else None,
            "python_classifiers": python_classifiers,
            "project_urls": project_urls,
            "files": summarize_files(files),
            "dependencies": _dependencies(info.get("requires_dist") or []),
            "extras": (info.get("provides_extra") or [])[:15],
            "total_releases": len(rows),
            "first_release_date": next((r["date"] for r in reversed(rows) if r["date"]), None),
            "recent_releases": [{k: r[k] for k in ("version", "date")} | ({"yanked": True} if r["yanked"] else {})
                                | ({"prerelease": True} if r["prerelease"] else {}) for r in rows[:releases_n]],
            "yanked_releases": [{"version": r["version"], "date": r["date"], "reason": r["yanked_reason"]}
                                for r in rows if r["yanked"]][:15],
        })
        known = [v for v in vulnerabilities if not v.get("withdrawn")]
        result["known_vulnerabilities"] = {
            "count": len(known), "ids": [v.get("id") for v in known[:8]],
            "note": f"From PyPI (OSV) for {described}. {VULN_NOTE}"}
        if include_downloads:
            result["downloads"] = self._downloads(name, breakdown=True)
        if notes:
            result["note"] = " ".join(notes)
        result["source"] = {"pypi": f"https://pypi.org/project/{name}/",
                            "pypistats": f"https://pypistats.org/packages/{name}" if include_downloads else None}
        return _fit(result, ["dependencies.required", "recent_releases", "yanked_releases", "project_urls",
                             "files.platforms", "files.python_tags"])

    @staticmethod
    def _downloads(name: str, breakdown: bool) -> Dict[str, Any]:
        try:
            recent = http_get(f"{PYPISTATS}/{quote(name)}/recent", cache_ttl=STATS_TTL)
        except ToolError as exc:
            if "404" in str(exc):
                return {"error": "pypistats.org has no download data for this package (new or very rarely used)."}
            return {"error": f"Download statistics unavailable: {exc}"}
        data = recent.get("data") if isinstance(recent, dict) else None
        data = data if isinstance(data, dict) else {}
        out: Dict[str, Any] = {key: data.get(key) for key in ("last_day", "last_week", "last_month")}
        if isinstance(out["last_week"], int) and isinstance(out["last_month"], int) and out["last_month"]:
            # >1: the last week ran above the 30-day daily average (growing); <1: below it.
            out["week_vs_month_pace"] = round((out["last_week"] / 7) / (out["last_month"] / 30), 2)
        if not breakdown:
            return out
        errors = []
        for key, path, params in (("trend", "overall", {"mirrors": "false"}),
                                  ("python_versions_pct", "python_minor", None), ("os_pct", "system", None)):
            if time_left(30) < 6:
                errors.append(f"{path}: skipped, out of time")
                continue
            try:
                rows = http_get(f"{PYPISTATS}/{quote(name)}/{path}", params=params, cache_ttl=STATS_TTL)
            except ToolError as exc:
                errors.append(f"{path}: {exc}")
                continue
            rows = rows.get("data") if isinstance(rows, dict) else None
            out[key] = (_trend(rows) if key == "trend" else _share(rows)) if isinstance(rows, list) else None
        if errors:
            out["partial"] = errors
        out["counts_note"] = "Downloads without mirrors; shares cover the last 30 days of data."
        return out

    def _compare(self, specs: List[Tuple[str, str]], include_downloads: bool) -> Dict[str, Any]:
        packages: List[Dict[str, Any]] = []
        errors: Dict[str, str] = {}
        for name, _ in specs:
            if time_left(30) < 6:
                errors[name] = "skipped: out of time"
                continue
            try:
                project = self._project(name)
            except ToolError as exc:
                errors[name] = str(exc)
                continue
            info = project["info"]
            rows = _release_rows(project.get("releases") or {})
            latest = str(info.get("version") or "")
            latest_row = next((r for r in rows if r["version"] == latest), {})
            status = _classifier_values(info, "Development Status :: ")
            entry: Dict[str, Any] = {
                "name": info.get("name") or name,
                "summary": clip(info.get("summary") or "", 140),
                "latest_version": latest,
                "latest_release_date": latest_row.get("date"),
                "days_since_latest_release": _days_since(latest_row.get("date")),
                "releases_last_365_days": sum(1 for r in rows if (_days_since(r["date"]) or 10**6) <= 365),
                "requires_python": info.get("requires_python") or None,
                "license": _pypi_license(info),
                "development_status": status[0] if status else None,
                "wheels": summarize_files(project.get("urls") or [])["kind"],
                "required_dependencies": _dependencies(info.get("requires_dist") or [])["required_count"],
                "known_vulnerabilities_in_latest": len([v for v in project.get("vulnerabilities") or []
                                                        if not v.get("withdrawn")]),
            }
            if include_downloads:
                entry["downloads"] = self._downloads(name, breakdown=False)
            packages.append(entry)
        if not packages:
            return error_result("None of the packages could be read from PyPI.", errors=errors)
        result: Dict[str, Any] = {"packages": packages}
        if include_downloads:
            def monthly(entry: Dict[str, Any]) -> int:
                value = (entry.get("downloads") or {}).get("last_month")
                return value if isinstance(value, int) else -1
            ranked = sorted(packages, key=monthly, reverse=True)
            total = sum(max(0, monthly(p)) for p in packages)
            result["ranking_by_last_month"] = [
                {"name": p["name"], "last_month": monthly(p) if monthly(p) >= 0 else None,
                 "share_pct": round(monthly(p) / total * 100, 1) if total and monthly(p) >= 0 else None}
                for p in ranked]
        if errors:
            result["errors"] = errors
        result["note"] = VULN_NOTE
        result["source"] = "https://pypi.org/pypi/{name}/json and https://pypistats.org/api/"
        return _fit(result, ["packages"])


# --------------------------------------------------------------------------- #
# crates.io
# --------------------------------------------------------------------------- #
CRATES_INTERVAL = 1.0  # crates.io: at most one request per second
_crates_lock = threading.Lock()
_crates_last = [0.0]
_crates_seen: Dict[str, float] = {}  # request key -> when http_get's cache for it expires
_CRATE_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,63}$")


def _crates_get(path: str, params: Optional[Dict[str, Any]] = None, ttl: float = CRATES_TTL) -> Any:
    """GET crates.io, at least ``CRATES_INTERVAL`` seconds after this process's previous uncached request."""
    key = path + "?" + json.dumps(sorted((params or {}).items()), default=str)
    with _crates_lock:
        cached = _crates_seen.get(key, 0.0) > time.monotonic()
        if not cached:
            wait = _crates_last[0] + CRATES_INTERVAL - time.monotonic()
            if wait > 0:
                if time_left(60) < wait + 5:
                    raise ToolError("Not enough time left for another crates.io request (one per second allowed).")
                time.sleep(wait)
        try:
            data = http_get(CRATES + path, params=params, cache_ttl=ttl)
        except ToolError:
            if not cached:
                _crates_last[0] = time.monotonic()
            raise
        if not cached:
            now = time.monotonic()
            _crates_last[0] = now
            if len(_crates_seen) > 256:
                for stale in [k for k, expiry in _crates_seen.items() if expiry <= now] or list(_crates_seen)[:64]:
                    _crates_seen.pop(stale, None)
            _crates_seen[key] = now + ttl
        return data


def parse_crate_spec(text: str) -> Tuple[str, str]:
    """'serde', 'serde@1.0.200', 'serde = "1.0"', 'serde 1.0.200', crates.io/docs.rs/lib.rs URLs -> (name, version)."""
    text = (text or "").strip()[:300]
    text = re.sub(r"^cargo\s+(?:add|install)\s+", "", text, flags=re.I)
    url = re.match(r"^(?:https?://)?(?:www\.)?(?:crates\.io/crates|docs\.rs(?:/crate)?|lib\.rs/crates)/"
                   r"([A-Za-z0-9_-]+)(?:/([0-9][^/\s]*|latest))?", text, flags=re.I)
    if url:
        return url.group(1), "" if (url.group(2) or "latest") == "latest" else url.group(2)
    match = re.match(r"^([A-Za-z0-9][A-Za-z0-9_-]*)\s*(?:@|=|\s)?\s*[\"']?[=^~]?\s*v?([0-9][0-9A-Za-z.+-]*)?", text)
    if not match:
        return text, ""
    return match.group(1), match.group(2) or ""


def _features(features: Dict[str, Any]) -> Dict[str, Any]:
    features = features if isinstance(features, dict) else {}
    out: Dict[str, Any] = {"count": len(features), "default": list(features.get("default") or [])[:20]}
    if len(features) <= 40:
        out["map"] = {name: list(enables or [])[:6] for name, enables in features.items() if name != "default"}
    else:
        out["names"] = [name for name in features if name != "default"][:80]
    return out


def _crate_version(version: Dict[str, Any]) -> Dict[str, Any]:
    published = version.get("published_by") or {}
    entry: Dict[str, Any] = {
        "version": version.get("num"),
        "published": _day(version.get("created_at")),
        "license": version.get("license"),
        "msrv": version.get("rust_version"),
        "edition": version.get("edition"),
        "downloads": version.get("downloads"),
        "crate_size_kb": round(version["crate_size"] / 1024, 1) if isinstance(version.get("crate_size"), int)
        else None,
        "published_by": published.get("login"),
        "features": _features(version.get("features") or {}),
    }
    if version.get("yanked"):
        entry["yanked"] = version.get("yank_message") or True
    if version.get("bin_names"):
        entry["binaries"] = list(version["bin_names"])[:10]
    return {k: v for k, v in entry.items() if v is not None}


class Crates_Registry_Tool(BaseTool):
    tool_category = "Packages"
    load_with_all = False

    def __init__(self) -> None:
        super().__init__(
            tool_name="Crates_Registry_Tool",
            tool_description=(
                "Facts about a Rust crate from the crates.io API: description, latest stable and highest version, "
                "total and recent (90-day) downloads, license, MSRV (rust_version), edition, features of the "
                "latest (or a given) version, recent versions with dates, yanked versions, release tracks, "
                "reverse dependency count, repository and docs.rs links; optionally a version's dependencies. "
                "With `query` it searches crates.io instead. For known vulnerabilities and upgrade versions use "
                "Package_Intelligence_Tool."),
            tool_version="1.0.0",
            input_types={
                "name": "str - Crate name, e.g. 'serde'; 'serde@1.0.200' or a crates.io/docs.rs URL also work.",
                "version": "str - Exact version to describe in detail (default: the default/latest stable one).",
                "query": "str - Search crates.io for crates matching these words instead of looking one up.",
                "show_dependencies": "bool - Also list the described version's dependencies (default false).",
                "limit": "int - Recent versions or search results to list (default 10, at most 30).",
            },
            output_type=(
                "dict - {'name', 'description', 'latest_stable_version', 'max_version', 'downloads', "
                "'recent_downloads_90d', 'reverse_dependencies', 'created', 'updated', 'links' {'repository', "
                "'documentation', 'crates_io'}, 'described_version' {'version', 'license', 'msrv', 'edition', "
                "'features', ...}, 'recent_versions', 'yanked_versions', 'release_tracks', 'dependencies'?, "
                "'source'}; with query: {'results': [...], 'total'}; {'error': ...} on failure."),
            demo_commands=[
                {"command": 'execution = tool.execute(name="serde")',
                 "description": "Latest version, MSRV, features, downloads and dependents of serde."},
                {"command": 'execution = tool.execute(name="tokio", version="1.38.0", show_dependencies=True)',
                 "description": "Features, MSRV and dependencies of one tokio release."},
                {"command": 'execution = tool.execute(query="async http client", limit=5)',
                 "description": "Find crates for a purpose, ranked by crates.io relevance."},
            ],
            user_metadata={
                "limitation": (
                    "crates.io only (no private registries or git dependencies). crates.io allows one request per "
                    "second, so a lookup takes 2 to 5 seconds; results are cached for 30 minutes. Yanked versions "
                    "are complete only when the crate has no more versions than were fetched (see "
                    "'yanked_versions_scope'). Recent downloads cover the last 90 days. " + VULN_NOTE),
                "best_practice": (
                    "Give the crate name exactly; use `query` first when unsure of it. Check 'described_version' "
                    "for MSRV and feature flags before adding a dependency. " + VULN_NOTE +
                    " For Python use PyPI_Downloads_Tool, for Go Go_Module_Tool."),
            },
        )

    def execute(self, name: str = "", version: str = "", query: str = "", show_dependencies: Any = False,
                limit: Any = 10) -> Dict[str, Any]:
        limit_n = _as_int(limit, 10, 1, 30)
        query = str(query or "").strip()
        name_text = str(name or "").strip()
        if query and not name_text:
            return self._search(query[:100], limit_n)
        if not name_text:
            return error_result("Give a crate name (name='serde') or search words (query='json parser').")
        crate, spec_version = parse_crate_spec(name_text)
        if not _CRATE_NAME.match(crate or ""):
            return error_result(f"'{clip(name_text, 60)}' is not a valid crate name (letters, digits, '-' and '_').")
        version = str(version or "").strip().lstrip("=v^~ ") or spec_version
        if version.lower() == "latest":
            version = ""
        if version and not re.match(r"^[0-9][0-9A-Za-z.+-]{0,60}$", version):
            return error_result(f"'{clip(version, 60)}' is not a crate version like '1.0.200'.")
        return self._lookup(crate, version, _as_bool(show_dependencies, False), limit_n)

    # ------------------------------------------------------------------ #
    def _search(self, query: str, limit: int) -> Dict[str, Any]:
        try:
            data = _crates_get("/crates", params={"q": query, "per_page": limit})
        except ToolError as exc:
            return error_result(str(exc))
        results = []
        for item in (data.get("crates") or [])[:limit]:
            results.append({
                "name": item.get("name"),
                "description": clip((item.get("description") or "").strip(), 160),
                "latest_stable_version": item.get("max_stable_version") or item.get("max_version"),
                "downloads": item.get("downloads"),
                "recent_downloads_90d": item.get("recent_downloads"),
                "updated": _day(item.get("updated_at")),
                "repository": item.get("repository"),
                **({"exact_match": True} if item.get("exact_match") else {}),
            })
        return _fit({"query": query, "total": (data.get("meta") or {}).get("total"), "results": results,
                     "note": "Ranked by crates.io relevance. Look one up with name=... for details. " + VULN_NOTE,
                     "source": f"https://crates.io/search?q={quote(query)}"}, ["results"])

    def _lookup(self, crate: str, version: str, show_dependencies: bool, limit: int) -> Dict[str, Any]:
        try:
            summary = _crates_get(f"/crates/{crate}",
                                  params={"include": "default_version,downloads,keywords,categories"})
        except ToolError as exc:
            if "404" not in str(exc):
                return error_result(str(exc))
            suggestions: List[str] = []
            try:
                found = _crates_get("/crates", params={"q": crate, "per_page": 5})
                suggestions = [c.get("name") for c in found.get("crates") or [] if c.get("name")]
            except ToolError:
                pass
            return error_result(f"crates.io has no crate named '{crate}'.", similar_crates=suggestions)
        info = summary.get("crate") if isinstance(summary, dict) else None
        if not isinstance(info, dict):
            return error_result("crates.io returned an unexpected answer.")
        name = info.get("name") or crate
        notes: List[str] = []
        default = next(iter(summary.get("versions") or []), {}) or {}
        feature_count = len(default.get("features") or {})
        # Versions carry their feature maps; keep the page small for crates with huge feature lists (web-sys).
        per_page = 100 if feature_count <= 50 else (30 if feature_count <= 300 else 10)
        versions: List[Dict[str, Any]] = []
        tracks: Dict[str, Any] = {}
        total_versions = info.get("num_versions")
        try:
            page = _crates_get(f"/crates/{name}/versions",
                               params={"per_page": per_page, "sort": "date", "include": "release_tracks"})
            versions = [v for v in page.get("versions") or [] if isinstance(v, dict)]
            meta = page.get("meta") or {}
            tracks = meta.get("release_tracks") or {}
            total_versions = meta.get("total") or total_versions
        except ToolError as exc:
            notes.append(f"Version list unavailable: {exc}")
        described: Dict[str, Any] = default
        if version:
            described = next((v for v in versions if v.get("num") == version), {})
            if not described:
                try:
                    described = (_crates_get(f"/crates/{name}/{quote(version)}") or {}).get("version") or {}
                except ToolError as exc:
                    recent = [v.get("num") for v in versions[:10]]
                    if "404" in str(exc):
                        return error_result(f"{name} has no version '{version}' on crates.io.",
                                            latest_stable_version=info.get("max_stable_version"),
                                            recent_versions=recent)
                    return error_result(str(exc))
        reverse: Optional[int] = None
        try:
            reverse_page = _crates_get(f"/crates/{name}/reverse_dependencies", params={"per_page": 1})
            reverse = (reverse_page.get("meta") or {}).get("total")
        except ToolError as exc:
            notes.append(f"Reverse dependency count unavailable: {exc}")
        dependencies: Optional[Dict[str, List[Dict[str, Any]]]] = None
        if show_dependencies and described.get("num"):
            try:
                deps = _crates_get(f"/crates/{name}/{quote(str(described['num']))}/dependencies")
                dependencies = {}
                for dep in deps.get("dependencies") or []:
                    entry = {"crate": dep.get("crate_id"), "req": dep.get("req")}
                    if dep.get("optional"):
                        entry["optional"] = True
                    if dep.get("target"):
                        entry["target"] = dep["target"]
                    if dep.get("default_features") is False:
                        entry["default_features"] = False
                    dependencies.setdefault(dep.get("kind") or "normal", []).append(entry)
            except ToolError as exc:
                notes.append(f"Dependencies unavailable: {exc}")
        yanked = [{"version": v.get("num"), "date": _day(v.get("created_at")),
                   **({"reason": v["yank_message"]} if v.get("yank_message") else {})}
                  for v in versions if v.get("yanked")]
        complete = bool(versions) and (not isinstance(total_versions, int) or len(versions) >= total_versions)
        result: Dict[str, Any] = {
            "name": name,
            "description": clip((info.get("description") or "").strip(), 400),
            "latest_stable_version": info.get("max_stable_version"),
            "max_version": info.get("max_version"),
            "default_version": info.get("default_version"),
            "newest_published": info.get("newest_version"),
            "downloads": info.get("downloads"),
            "recent_downloads_90d": info.get("recent_downloads"),
            "reverse_dependencies": reverse,
            "num_versions": total_versions,
            "created": _day(info.get("created_at")),
            "updated": _day(info.get("updated_at")),
            "days_since_update": _days_since(_day(info.get("updated_at"))),
            "keywords": [k if isinstance(k, str) else k.get("keyword") for k in
                         (info.get("keywords") or summary.get("keywords") or [])][:10],
            "categories": [c if isinstance(c, str) else c.get("slug") for c in
                           (info.get("categories") or summary.get("categories") or [])][:10],
            "links": {
                "repository": info.get("repository"),
                "homepage": info.get("homepage"),
                "documentation": info.get("documentation") or f"https://docs.rs/{name}",
                "docs_rs": f"https://docs.rs/{name}/{described.get('num') or 'latest'}",
                "crates_io": f"https://crates.io/crates/{name}",
            },
            "described_version": _crate_version(described) if described else None,
            "recent_versions": [
                {"version": v.get("num"), "date": _day(v.get("created_at")),
                 **({"msrv": v["rust_version"]} if v.get("rust_version") else {}),
                 **({"yanked": True} if v.get("yanked") else {})} for v in versions[:limit]],
            "yanked_versions": yanked[:20],
            "yanked_versions_scope": ("all versions" if complete else
                                      f"the {len(versions)} most recent of {total_versions} versions"),
            "release_tracks": {track: {"highest": t.get("highest"), "count": t.get("count"),
                                       "last_published": _day(t.get("last_published"))}
                               for track, t in list(tracks.items())[:8] if isinstance(t, dict)},
        }
        if info.get("trustpub_only"):
            result["trusted_publishing_only"] = True
        if info.get("yanked"):
            notes.append("Every version of this crate is yanked.")
        if dependencies is not None:
            result["dependencies"] = dependencies
        notes.append(VULN_NOTE)
        result["note"] = " ".join(notes)
        result["source"] = f"https://crates.io/crates/{name}"
        return _fit(result, ["described_version.features.names", "described_version.features.map", "dependencies",
                             "recent_versions", "yanked_versions", "release_tracks"])


# --------------------------------------------------------------------------- #
# Go module proxy
# --------------------------------------------------------------------------- #
_SEMVER = re.compile(r"^v(\d+)\.(\d+)\.(\d+)(?:-([0-9A-Za-z.-]+))?(?:\+([0-9A-Za-z.-]+))?$")
_PSEUDO = re.compile(r"(?:^|[-.])\d{14}-[0-9a-f]{12}$")
_MODULE_PATH = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._~+-]*(?:/[A-Za-z0-9._~+-]+)*$")
_GO_VERSION = re.compile(r"^v?[0-9A-Za-z][0-9A-Za-z.+-]{0,100}$")
_DIRECTIVES = ("module", "go", "toolchain", "require", "replace", "exclude", "retract", "godebug", "tool", "ignore")


def go_case_encode(text: str) -> str:
    """The module proxy's escaping: each uppercase letter becomes '!' + its lowercase."""
    return re.sub(r"[A-Z]", lambda m: "!" + m.group(0).lower(), text)


def semver_key(version: str) -> Tuple[Any, ...]:
    """Sort key for Go semantic versions (prereleases before releases; build metadata ignored)."""
    match = _SEMVER.match(version or "")
    if not match:
        return (0, (0, 0, 0), (0, ()))
    numbers = (int(match.group(1)), int(match.group(2)), int(match.group(3)))
    prerelease = match.group(4)
    if prerelease is None:
        return (1, numbers, (1, ()))
    parts = tuple((0, int(p), "") if p.isdigit() else (1, 0, p) for p in prerelease.split("."))
    return (1, numbers, (0, parts))


def is_pseudo_version(version: str) -> bool:
    match = _SEMVER.match(version or "")
    return bool(match and match.group(4) and _PSEUDO.search(match.group(4)))


def _is_go_prerelease(version: str) -> bool:
    match = _SEMVER.match(version or "")
    return bool(match and match.group(4))


def _split_comment(line: str) -> Tuple[str, str]:
    """Split a go.mod line into code and its '//' comment, ignoring '//' inside quoted strings."""
    quote_char = ""
    for index, char in enumerate(line):
        if quote_char:
            if char == quote_char and (quote_char == "`" or line[index - 1] != "\\"):
                quote_char = ""
        elif char in "\"`":
            quote_char = char
        elif line.startswith("//", index):
            return line[:index].strip(), line[index + 2:].strip()
    return line.strip(), ""


def _tokens(code: str) -> List[str]:
    return [t.strip("\"`") for t in re.findall(r"\"(?:[^\"\\]|\\.)*\"|`[^`]*`|\[|\]|,|=>|[^\s\[\],]+", code)
            if t not in (",",)]


def _deprecation(comments: List[str]) -> Optional[str]:
    """The paragraph starting with 'Deprecated:' in a comment block, without the prefix."""
    paragraphs: List[List[str]] = [[]]
    for comment in comments:
        if comment.strip():
            paragraphs[-1].append(comment.strip())
        elif paragraphs[-1]:
            paragraphs.append([])
    for paragraph in paragraphs:
        if paragraph and paragraph[0].startswith("Deprecated:"):
            return clip(" ".join(paragraph)[len("Deprecated:"):].strip(), 500) or "deprecated"
    return None


def parse_go_mod(text: str) -> Dict[str, Any]:
    """Parse a go.mod file: module, deprecation, go/toolchain, require, replace, exclude and retract directives."""
    result: Dict[str, Any] = {"module": None, "deprecated": None, "go": None, "toolchain": None, "require": [],
                              "replace": [], "exclude": [], "retract": []}
    block: Optional[str] = None
    comments: List[str] = []
    for raw in (text or "")[:300_000].splitlines()[:8000]:
        code, comment = _split_comment(raw.strip())
        if not code:
            if raw.strip().startswith("//"):
                comments.append(comment)
            else:
                comments = []  # a blank line ends a comment block
            continue
        if block:
            if code == ")":
                block = None
                comments = []
                continue
            _go_mod_entry(result, block, _tokens(code), comment, comments)
            comments = []
            continue
        words = _tokens(code)
        if not words or words[0] not in _DIRECTIVES:
            comments = []
            continue
        directive, args = words[0], words[1:]
        if args == ["("] or code.endswith("("):
            block = directive
            comments = []
            continue
        if directive == "module":
            result["module"] = args[0] if args else None
            result["deprecated"] = _deprecation(comments) or _deprecation([comment])
        elif directive == "go":
            result["go"] = args[0] if args else None
        elif directive == "toolchain":
            result["toolchain"] = args[0] if args else None
        else:
            _go_mod_entry(result, directive, args, comment, comments)
        comments = []
    return result


def _go_mod_entry(result: Dict[str, Any], directive: str, args: List[str], comment: str,
                  comments: List[str]) -> None:
    if directive == "require" and len(args) >= 2:
        indirect = bool(re.match(r"^indirect(?:;|$)", comment))
        result["require"].append({"module": args[0], "version": args[1], "indirect": indirect})
    elif directive == "exclude" and len(args) >= 2:
        result["exclude"].append({"module": args[0], "version": args[1]})
    elif directive == "replace" and "=>" in args:
        arrow = args.index("=>")
        old, new = args[:arrow], args[arrow + 1:]
        if old and new:
            entry = {"old": old[0], "new": new[0]}
            if len(old) > 1:
                entry["old_version"] = old[1]
            if len(new) > 1:
                entry["new_version"] = new[1]
            if not re.match(r"^v\d", entry.get("new_version", "")) and (new[0].startswith((".", "/"))):
                entry["local_path"] = True
            result["replace"].append(entry)
    elif directive == "retract" and args:
        rationale = " ".join(c for c in comments if c.strip()) or comment
        if args[0] == "[" and len(args) >= 3:
            low, high = args[1], args[2] if args[2] != "]" else args[1]
            entry: Dict[str, Any] = {"low": low, "high": high}
        else:
            entry = {"low": args[0], "high": args[0]}
        if rationale:
            entry["rationale"] = clip(rationale, 200)
        result["retract"].append(entry)


class Go_Module_Tool(BaseTool):
    tool_category = "Packages"
    load_with_all = False

    def __init__(self) -> None:
        super().__init__(
            tool_name="Go_Module_Tool",
            tool_description=(
                "Facts about a Go module from the Go module proxy (proxy.golang.org): latest version and its "
                "date, all tagged versions (semver-sorted), retracted versions with rationale, the module's "
                "'Deprecated:' notice, the minimum Go version (go directive) and toolchain, direct and indirect "
                "dependencies, replace and exclude directives of a version, its VCS origin, a newer major version "
                "path (/v2, /v3...), and the pkg.go.dev link. For known vulnerabilities and upgrade versions use "
                "Package_Intelligence_Tool."),
            tool_version="1.0.0",
            input_types={
                "module": "str - Module path, e.g. 'github.com/gin-gonic/gin'; 'path@v1.9.1', a pkg.go.dev or "
                          "GitHub URL, or a package path inside a module also work.",
                "version": "str - Version to describe (default: the latest usable release), e.g. 'v1.9.1'.",
                "limit": "int - How many versions to list, newest first (default 15, at most 100).",
                "check_newer_major": "bool - Look for the next major version path, e.g. '/v2' (default true).",
            },
            output_type=(
                "dict - {'module', 'latest_version', 'latest_time', 'versions_count', 'versions', "
                "'prerelease_count', 'retracted', 'retracted_versions', 'deprecated', 'newer_major_version', "
                "'version_detail' {'version', 'time', 'go_version', 'toolchain', 'direct_dependencies', "
                "'indirect_dependency_count', 'replace', 'exclude', 'origin', 'retracted'}, 'pkg_go_dev', "
                "'source'}; {'error': ...} on failure."),
            demo_commands=[
                {"command": 'execution = tool.execute(module="github.com/gin-gonic/gin")',
                 "description": "Latest gin version, minimum Go version and direct dependencies."},
                {"command": 'execution = tool.execute(module="google.golang.org/grpc", version="v1.74.0")',
                 "description": "Check whether a grpc release is retracted and what it requires."},
                {"command": 'execution = tool.execute(module="github.com/BurntSushi/toml", limit=5)',
                 "description": "Case-sensitive module path; the five newest versions."},
            ],
            user_metadata={
                "limitation": (
                    "Public modules served by proxy.golang.org only (no private modules or GOPROXY=direct). The "
                    "version list holds tagged versions only; pseudo-versions (untagged commits) appear only when "
                    "a module has no tags or when asked for one. Retractions and deprecation come from the go.mod "
                    "of the highest version, as the go command reads them. Standard-library packages are not "
                    "modules. " + VULN_NOTE),
                "best_practice": (
                    "Give the module path with its exact capitalisation (e.g. github.com/BurntSushi/toml). Check "
                    "'deprecated', 'retracted_versions' and 'newer_major_version' before choosing a version. " +
                    VULN_NOTE + " For Python use PyPI_Downloads_Tool, for Rust Crates_Registry_Tool."),
            },
        )

    # ------------------------------------------------------------------ #
    @staticmethod
    def _parse_input(module: str, version: str) -> Tuple[str, str]:
        text = (module or "").strip()[:400]
        text = re.sub(r"^go\s+(?:get|install)\s+(?:-u\s+)?", "", text, flags=re.I)
        text = re.sub(r"^https?://", "", text, flags=re.I)
        text = re.sub(r"^(?:pkg\.go\.dev|godoc\.org)/", "", text, flags=re.I)
        text = re.sub(r"[?#].*$", "", text)
        github = re.match(r"^(github\.com|gitlab\.com|bitbucket\.org)/([^/]+)/([^/@]+)/(?:tree|blob|-/tree)/.*$",
                          text, flags=re.I)
        if github:
            text = "/".join(github.groups())
        if "@" in text:
            text, at_version = text.split("@", 1)
            version = version or at_version
        text = re.sub(r"\.git$", "", text.strip().rstrip("/"))
        version = (version or "").strip()
        if version.lower() in ("latest", "upgrade", "patch"):
            version = ""
        if version and re.match(r"^\d", version):
            version = "v" + version
        return text, version

    def execute(self, module: str = "", version: str = "", limit: Any = 15,
                check_newer_major: Any = True) -> Dict[str, Any]:
        path, version = self._parse_input(str(module or ""), str(version or ""))
        if not path:
            return error_result("Give a Go module path, e.g. module='github.com/gin-gonic/gin'.")
        if not _MODULE_PATH.match(path) or ".." in path.split("/") or len(path) > 300:
            return error_result(f"'{clip(path, 80)}' is not a valid Go module path.")
        if "." not in path.split("/", 1)[0]:
            return error_result(f"'{path}' looks like a standard-library package, which is not a module on the "
                                f"proxy. See https://pkg.go.dev/{path} (it ships with Go).")
        if version and not _GO_VERSION.match(version):
            return error_result(f"'{clip(version, 60)}' is not a Go module version like 'v1.9.1'.")
        limit_n = _as_int(limit, 15, 1, 100)
        try:
            return self._describe(path, version, limit_n, _as_bool(check_newer_major, True))
        except ToolError as exc:
            return error_result(str(exc))

    # ------------------------------------------------------------------ #
    @staticmethod
    def _get(path: str, suffix: str, as_json: bool = True) -> Any:
        return http_get(f"{GOPROXY}/{go_case_encode(path)}/{suffix}", as_json=as_json, cache_ttl=GO_TTL)

    def _version_list(self, path: str) -> Tuple[str, List[str], List[str]]:
        """(module path, versions, notes); walks up from a package path to its module if needed (two steps)."""
        notes: List[str] = []
        current = path
        for _ in range(3):
            try:
                text = self._get(current, "@v/list", as_json=False)
                if current != path:
                    notes.append(f"'{path}' is a package inside the module '{current}'.")
                versions = [v.strip() for v in str(text).splitlines() if _SEMVER.match(v.strip())]
                return current, versions, notes
            except ToolError as exc:
                message = str(exc)
                if not re.search(r"\b(404|410)\b|not found", message, flags=re.I):
                    raise
                parent = current.rsplit("/", 1)[0] if current.count("/") >= 2 else ""
                if not parent or time_left(30) < 8:
                    hint = message.split(":", 1)[-1].strip()
                    raise ToolError(f"proxy.golang.org has no module '{path}'. Module paths are case-sensitive "
                                    f"(e.g. github.com/BurntSushi/toml). Proxy said: {clip(hint, 160)}") from None
                current = parent
        raise ToolError(f"proxy.golang.org has no module '{path}'.")

    def _describe(self, path: str, version: str, limit: int, check_newer_major: bool) -> Dict[str, Any]:
        module, versions, notes = self._version_list(path)
        versions = sorted(set(versions), key=semver_key, reverse=True)
        releases = [v for v in versions if not _is_go_prerelease(v)]
        latest_info: Dict[str, Any] = {}
        if versions:
            highest = releases[0] if releases else versions[0]
        else:
            latest_info = self._get(module, "@latest") or {}
            highest = str(latest_info.get("Version") or "")
            if not highest:
                raise ToolError(f"proxy.golang.org knows '{module}' but lists no versions for it.")
            notes.append("The module has no tagged versions; its latest version is a pseudo-version (a commit)."
                         if is_pseudo_version(highest) else "The version list is empty; latest comes from @latest.")
        highest_mod = parse_go_mod(self._get(module, f"@v/{go_case_encode(highest)}.mod", as_json=False))
        retracted_entries = []
        retracted: set = set()
        for entry in highest_mod["retract"]:
            low, high = semver_key(entry["low"]), semver_key(entry["high"])
            matched = [v for v in versions if low <= semver_key(v) <= high]
            retracted.update(matched)
            retracted_entries.append({**entry, "published_versions": matched[:10]})
        usable = [v for v in releases if v not in retracted] or [v for v in versions if v not in retracted]
        latest = usable[0] if usable else highest
        if latest != highest:
            notes.append(f"{highest} is the highest version but is retracted; the go command picks {latest}.")
        if not latest_info or latest_info.get("Version") != latest:
            try:
                latest_info = self._get(module, f"@v/{go_case_encode(latest)}.info") or {}
            except ToolError as exc:
                latest_info = {}
                notes.append(f"Release time of {latest} unavailable: {exc}")
        target = version or latest
        if version and version not in versions and not is_pseudo_version(version) and versions:
            near = [v for v in versions if v.startswith(version + ".") or v.startswith(version + "-")]
            if near and not _SEMVER.match(version):
                target = near[0]
                notes.append(f"'{version}' resolved to {target}.")
        detail = self._version_detail(module, target, latest, latest_info, highest, highest_mod, retracted)
        if "error" in detail:
            return error_result(detail["error"], latest_version=latest, recent_versions=versions[:10])
        result: Dict[str, Any] = {
            "module": module,
            "latest_version": latest,
            "latest_time": _day(latest_info.get("Time")) if latest_info.get("Version") == latest else None,
            "versions_count": len(versions),
            "versions": versions[:limit],
            "prerelease_count": len(versions) - len(releases),
            "pseudo_versions_note": ("@v/list holds tagged versions only; untagged commits are reachable as "
                                     "pseudo-versions like v0.0.0-20240101000000-abcdef123456."),
            "deprecated": highest_mod["deprecated"],
            "retracted": retracted_entries[:15],
            "retracted_versions": sorted(retracted, key=semver_key, reverse=True)[:30],
            "version_detail": detail,
        }
        if any(v.endswith("+incompatible") for v in versions):
            result["incompatible_note"] = ("Versions marked +incompatible are v2+ tags of a repository without a "
                                           "/vN module path or go.mod.")
        if check_newer_major and time_left(30) > 8:
            newer = self._newer_major(module)
            if newer:
                result["newer_major_version"] = newer
        result["pkg_go_dev"] = f"https://pkg.go.dev/{module}"
        notes.append(VULN_NOTE)
        result["note"] = " ".join(notes)
        result["source"] = f"{GOPROXY}/{go_case_encode(module)}/@v/list"
        return _fit(result, ["version_detail.direct_dependencies", "versions", "retracted", "retracted_versions",
                             "version_detail.replace", "version_detail.exclude"])

    def _version_detail(self, module: str, target: str, latest: str, latest_info: Dict[str, Any], highest: str,
                        highest_mod: Dict[str, Any], retracted: set) -> Dict[str, Any]:
        info = latest_info if target == latest and latest_info.get("Version") == latest else None
        if info is None:
            try:
                info = self._get(module, f"@v/{go_case_encode(target)}.info") or {}
            except ToolError as exc:
                if re.search(r"\b(404|410)\b|not found|invalid version", str(exc), flags=re.I):
                    return {"error": f"{module} has no version '{target}' on proxy.golang.org."}
                raise
        canonical = str(info.get("Version") or target)
        if canonical == highest:
            mod = highest_mod
        else:
            mod = parse_go_mod(self._get(module, f"@v/{go_case_encode(canonical)}.mod", as_json=False))
        direct = [{"module": r["module"], "version": r["version"]} for r in mod["require"] if not r["indirect"]]
        origin = info.get("Origin") or {}
        detail: Dict[str, Any] = {
            "version": canonical,
            "time": _day(info.get("Time")),
            "go_version": mod["go"],
            "toolchain": mod["toolchain"],
            "direct_dependencies": direct[:60],
            "direct_dependency_count": len(direct),
            "indirect_dependency_count": sum(1 for r in mod["require"] if r["indirect"]),
            "replace": mod["replace"][:20],
            "exclude": mod["exclude"][:20],
            "retracted": canonical in retracted,
            "pseudo_version": is_pseudo_version(canonical),
            "pkg_go_dev": f"https://pkg.go.dev/{module}@{canonical}",
        }
        if origin:
            detail["origin"] = {k.lower(): origin[k] for k in ("VCS", "URL", "Ref", "Hash") if origin.get(k)}
        if mod["module"] and mod["module"] != module and not canonical.endswith("+incompatible"):
            detail["go_mod_module_path"] = mod["module"]
        if canonical != latest:
            detail["note"] = f"Not the latest version; latest is {latest}."
        return detail

    def _newer_major(self, module: str) -> Optional[Dict[str, Any]]:
        if module.startswith("gopkg.in/"):
            return None
        suffix = re.search(r"/v(\d+)$", module)
        base = module[: suffix.start()] if suffix else module
        candidate = f"{base}/v{int(suffix.group(1)) + 1 if suffix else 2}"
        try:
            text = http_get(f"{GOPROXY}/{go_case_encode(candidate)}/@v/list", as_json=False, cache_ttl=GO_TTL,
                            timeout=6)
        except ToolError:
            return None
        found = sorted((v.strip() for v in str(text).splitlines() if _SEMVER.match(v.strip())), key=semver_key,
                       reverse=True)
        if not found:
            return None
        stable = [v for v in found if not _is_go_prerelease(v)]
        return {"module": candidate, "latest_version": (stable or found)[0],
                "note": "A newer major version is a separate module path; switching needs import path changes."}
