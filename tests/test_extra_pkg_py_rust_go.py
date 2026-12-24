"""Tests for PyPI_Downloads_Tool, Crates_Registry_Tool and Go_Module_Tool (no network)."""

import json

import pytest

from tooler.tools.extra import _common
from tooler.tools.extra import pkg_py_rust_go as mod
from tooler.tools.extra._common import CATEGORIES, ToolError


@pytest.fixture(autouse=True)
def _reset(monkeypatch):
    _common.clear_cache()
    mod._crates_seen.clear()
    monkeypatch.setattr(mod, "CRATES_INTERVAL", 0.0)
    yield
    _common.clear_cache()


def fake_get(routes, calls=None):
    """routes: {url_substring: value or ToolError}; longest matching key wins."""
    def fake(url, params=None, **kw):
        full = url + ("?" + "&".join(f"{k}={v}" for k, v in sorted(params.items())) if params else "")
        if calls is not None:
            calls.append(full)
        for key in sorted(routes, key=len, reverse=True):
            if key in full:
                value = routes[key]
                if isinstance(value, Exception):
                    raise value
                return value
        raise ToolError("Not found (test answered 404).")
    return fake


@pytest.mark.parametrize("cls", [mod.PyPI_Downloads_Tool, mod.Crates_Registry_Tool, mod.Go_Module_Tool])
def test_cards(cls):
    tool = cls()
    assert tool.tool_name == cls.__name__
    assert tool.tool_category == "Packages" and tool.tool_category in CATEGORIES
    assert cls.load_with_all is False
    assert tool.demo_commands and all(d["command"].startswith("execution = tool.execute(") for d in tool.demo_commands)
    assert "Package_Intelligence_Tool" in tool.tool_description
    assert "Package_Intelligence_Tool" in tool.user_metadata["best_practice"]


# --------------------------------------------------------------------------- PyPI
def _file(name, stamp, yanked=False, reason=None, kind="bdist_wheel"):
    return {"filename": name, "upload_time_iso_8601": stamp, "yanked": yanked, "yanked_reason": reason,
            "packagetype": kind}


PYPI_PROJECT = {
    "info": {"name": "requests", "version": "2.32.3", "summary": "Python HTTP for Humans.",
             "requires_python": ">=3.8", "license": "Apache-2.0", "license_expression": None,
             "classifiers": ["Development Status :: 5 - Production/Stable", "Programming Language :: Python :: 3.12",
                             "Programming Language :: Python :: 3 :: Only"],
             "project_urls": {"Source": "https://github.com/psf/requests"}, "home_page": None,
             "requires_dist": ["idna<4,>=2.5", "urllib3<3,>=1.21.1", 'PySocks>=1.5.6; extra == "socks"'],
             "provides_extra": ["socks"]},
    "releases": {
        "2.32.3": [_file("requests-2.32.3-py3-none-any.whl", "2024-05-29T15:37:47Z"),
                   _file("requests-2.32.3.tar.gz", "2024-05-29T15:37:49Z", kind="sdist")],
        "2.32.0": [_file("requests-2.32.0-py3-none-any.whl", "2024-05-20T10:00:00Z", True, "conflicts")],
        "2.31.0": [_file("requests-2.31.0-py3-none-any.whl", "2023-05-22T15:12:42Z")],
        "3.0.0rc1": [_file("requests-3.0.0rc1-py3-none-any.whl", "2022-01-01T00:00:00Z")],
        "0.0.1": [],
    },
    "urls": [_file("requests-2.32.3-py3-none-any.whl", "2024-05-29T15:37:47Z"),
             _file("requests-2.32.3.tar.gz", "2024-05-29T15:37:49Z", kind="sdist")],
    "vulnerabilities": [],
}


def _overall():
    rows = []
    for i in range(60):
        day = f"2026-{10 + i // 30:02d}-{i % 30 + 1:02d}"
        rows.append({"category": "without_mirrors", "date": day, "downloads": 100 if i < 30 else 150})
    return {"data": rows}


PYPI_ROUTES = {
    "pypi.org/pypi/requests/json": PYPI_PROJECT,
    "pypi.org/pypi/requests/2.31.0/json": {
        "info": {**PYPI_PROJECT["info"], "version": "2.31.0", "requires_python": ">=3.7"},
        "urls": PYPI_PROJECT["releases"]["2.31.0"],
        "vulnerabilities": [{"id": "GHSA-9wx4-h78v-vm56", "withdrawn": None}]},
    "requests/recent": {"data": {"last_day": 10, "last_week": 70, "last_month": 300}},
    "requests/overall": _overall(),
    "requests/python_minor": {"data": [{"category": "3.12", "date": "2026-11-01", "downloads": 75},
                                       {"category": "null", "date": "2026-11-01", "downloads": 25}]},
    "requests/system": {"data": [{"category": "Linux", "date": "2026-11-01", "downloads": 90},
                                 {"category": "Windows", "date": "2026-11-01", "downloads": 10}]},
}


def test_pypi_single(monkeypatch):
    calls = []
    monkeypatch.setattr(mod, "http_get", fake_get(PYPI_ROUTES, calls))
    out = mod.PyPI_Downloads_Tool().execute(package="Requests")
    assert "error" not in out, out
    assert out["latest_version"] == "2.32.3" and out["latest_release_date"] == "2024-05-29"
    assert out["development_status"] == "5 - Production/Stable" and out["license"] == "Apache-2.0"
    assert out["files"]["kind"] == "pure-Python wheel" and out["files"]["sdist"] is True
    assert out["yanked_releases"] == [{"version": "2.32.0", "date": "2024-05-20", "reason": "conflicts"}]
    assert out["recent_releases"][0]["version"] == "2.32.3"
    assert any(r.get("prerelease") for r in out["recent_releases"])
    assert out["dependencies"]["required_count"] == 2 and out["dependencies"]["optional_count"] == 1
    downloads = out["downloads"]
    assert downloads["last_month"] == 300
    assert downloads["trend"]["change_30d_pct"] == 50.0 and downloads["trend"]["direction"] == "rising"
    assert downloads["python_versions_pct"] == {"3.12": 75.0, "unknown": 25.0}
    assert downloads["os_pct"]["Linux"] == 90.0
    assert any("overall" in c and "mirrors=false" in c for c in calls)
    assert len(json.dumps(out)) < 8000


def test_pypi_version_and_spec(monkeypatch):
    monkeypatch.setattr(mod, "http_get", fake_get(PYPI_ROUTES))
    out = mod.PyPI_Downloads_Tool().execute(package="requests==2.31.0", include_downloads="false")
    assert out["version"] == "2.31.0" and out["requires_python"] == ">=3.7"
    assert out["known_vulnerabilities"]["count"] == 1 and "Package_Intelligence_Tool" in out["known_vulnerabilities"]["note"]
    assert "2.32.3" in out["note"] and "downloads" not in out
    missing = mod.PyPI_Downloads_Tool().execute(package="requests", version="9.9.9")
    assert "error" in missing and missing["latest_version"] == "2.32.3"


def test_pypi_compare(monkeypatch):
    routes = dict(PYPI_ROUTES)
    routes["pypi.org/pypi/httpx/json"] = {**PYPI_PROJECT, "info": {**PYPI_PROJECT["info"], "name": "httpx"}}
    routes["httpx/recent"] = {"data": {"last_day": 5, "last_week": 35, "last_month": 100}}
    monkeypatch.setattr(mod, "http_get", fake_get(routes))
    out = mod.PyPI_Downloads_Tool().execute(package="httpx", compare="requests, nosuchpkg")
    assert [p["name"] for p in out["packages"]] == ["httpx", "requests"]
    assert out["ranking_by_last_month"][0] == {"name": "requests", "last_month": 300, "share_pct": 75.0}
    assert "nosuchpkg" in out["errors"]
    too_many = mod.PyPI_Downloads_Tool().execute(package="a,b,c,d,e,f")
    assert "error" in too_many


def test_pypi_errors(monkeypatch):
    monkeypatch.setattr(mod, "http_get", fake_get({}))
    assert "error" in mod.PyPI_Downloads_Tool().execute(package="")
    assert "error" in mod.PyPI_Downloads_Tool().execute(package="bad name!")
    out = mod.PyPI_Downloads_Tool().execute(package="nosuchpkg")
    assert "no project named 'nosuchpkg'" in out["error"]


def test_pypi_downloads_failure_is_partial(monkeypatch):
    routes = dict(PYPI_ROUTES)
    routes["requests/recent"] = ToolError("pypistats.org had a server error (502). Try again later.")
    monkeypatch.setattr(mod, "http_get", fake_get(routes))
    out = mod.PyPI_Downloads_Tool().execute(package="requests")
    assert out["latest_version"] == "2.32.3" and "error" in out["downloads"]


def test_pypi_helpers():
    assert mod.normalize_pypi_name("Django_REST.framework") == "django-rest-framework"
    assert mod.parse_pypi_spec("pip install Django[argon2]==4.2.1") == ("Django", "4.2.1")
    assert mod.parse_pypi_spec("https://pypi.org/project/httpx/0.27.0/") == ("httpx", "0.27.0")
    assert mod.is_prerelease("2.0.0rc1") and mod.is_prerelease("1.0.dev3") and not mod.is_prerelease("2.0+cu118")
    files = mod.summarize_files([
        {"filename": "numpy-2.0-cp312-cp312-manylinux_2_17_x86_64.manylinux2014_x86_64.whl"},
        {"filename": "numpy-2.0-cp313-cp313t-macosx_11_0_arm64.whl"},
        {"filename": "numpy-2.0-cp39-abi3-win_amd64.whl"}])
    assert files["kind"] == "platform wheels" and files["python_tags"] == ["3.9", "3.12", "3.13"]
    assert files["platforms"] == ["linux-x86_64", "macos-arm64", "windows-x86_64"]
    assert files["abi3"] and files["free_threaded_wheels"]
    assert mod.summarize_files([{"filename": "x-1.tar.gz", "packagetype": "sdist"}])["kind"].startswith("sdist only")


# --------------------------------------------------------------------------- crates.io
def _version(num, date, yanked=False, features=None, msrv="1.60"):
    return {"num": num, "created_at": f"{date}T00:00:00Z", "yanked": yanked, "yank_message": None,
            "license": "MIT OR Apache-2.0", "rust_version": msrv, "edition": "2021", "downloads": 10,
            "crate_size": 2048, "published_by": {"login": "dtolnay"},
            "features": features if features is not None else {"default": ["std"], "std": [], "derive": ["dep"]}}


CRATE_ROUTES = {
    "/crates/serde?include": {
        "crate": {"name": "serde", "description": "A serialization framework", "max_stable_version": "1.0.230",
                  "max_version": "1.0.230", "default_version": "1.0.230", "newest_version": "1.0.230",
                  "downloads": 2000, "recent_downloads": 500, "num_versions": 3, "created_at": "2014-12-05T00:00:00Z",
                  "updated_at": "2026-12-08T00:00:00Z", "keywords": ["serde"], "categories": ["encoding"],
                  "repository": "https://github.com/serde-rs/serde", "documentation": "https://docs.rs/serde"},
        "versions": [_version("1.0.230", "2026-12-08")]},
    "/crates/serde/versions": {
        "versions": [_version("1.0.230", "2026-12-08"), _version("1.0.229", "2026-12-01", yanked=True),
                     _version("1.0.228", "2026-11-01", msrv=None)],
        "meta": {"total": 3, "release_tracks": {"1": {"highest": "1.0.230", "count": 3,
                                                      "last_published": "2026-12-08T00:00:00Z"}}}},
    "/crates/serde/reverse_dependencies": {"dependencies": [], "meta": {"total": 157667}},
    "/crates/serde/1.0.228/dependencies": {"dependencies": [
        {"crate_id": "serde_derive", "req": "^1", "optional": True, "kind": "normal", "default_features": True},
        {"crate_id": "trybuild", "req": "^1.0", "optional": False, "kind": "dev", "default_features": True}]},
}


def test_crate_lookup(monkeypatch):
    calls = []
    monkeypatch.setattr(mod, "http_get", fake_get(CRATE_ROUTES, calls))
    out = mod.Crates_Registry_Tool().execute(name="serde")
    assert "error" not in out, out
    assert out["latest_stable_version"] == "1.0.230" and out["reverse_dependencies"] == 157667
    assert out["recent_downloads_90d"] == 500
    assert out["described_version"]["msrv"] == "1.60"
    assert out["described_version"]["features"]["default"] == ["std"]
    assert out["yanked_versions"] == [{"version": "1.0.229", "date": "2026-12-01"}]
    assert out["yanked_versions_scope"] == "all versions"
    assert out["release_tracks"]["1"]["highest"] == "1.0.230"
    assert "Package_Intelligence_Tool" in out["note"]
    assert len(calls) == 3


def test_crate_version_with_dependencies(monkeypatch):
    monkeypatch.setattr(mod, "http_get", fake_get(CRATE_ROUTES))
    out = mod.Crates_Registry_Tool().execute(name="serde@1.0.228", show_dependencies="yes", limit="2")
    assert out["described_version"]["version"] == "1.0.228"
    assert out["dependencies"]["normal"] == [{"crate": "serde_derive", "req": "^1", "optional": True}]
    assert out["dependencies"]["dev"][0]["crate"] == "trybuild"
    assert len(out["recent_versions"]) == 2


def test_crate_missing_and_search(monkeypatch):
    routes = {"/crates?per_page=5&q=serdee": {"crates": [{"name": "serde"}], "meta": {"total": 1}},
              "/crates?per_page=3&q=json": {"crates": [{"name": "serde_json", "description": "JSON",
                                                        "max_stable_version": "1.0.1", "downloads": 9,
                                                        "exact_match": False}], "meta": {"total": 40}}}
    monkeypatch.setattr(mod, "http_get", fake_get(routes))
    tool = mod.Crates_Registry_Tool()
    missing = tool.execute(name="serdee")
    assert "no crate named 'serdee'" in missing["error"] and missing["similar_crates"] == ["serde"]
    found = tool.execute(query="json", limit=3)
    assert found["total"] == 40 and found["results"][0]["name"] == "serde_json"
    assert "error" in tool.execute()
    assert "error" in tool.execute(name="bad name/")


def test_crate_unknown_version(monkeypatch):
    monkeypatch.setattr(mod, "http_get", fake_get(CRATE_ROUTES))
    out = mod.Crates_Registry_Tool().execute(name="serde", version="9.9.9")
    assert "no version '9.9.9'" in out["error"]


def test_crates_throttle(monkeypatch):
    sleeps = []
    monkeypatch.setattr(mod, "CRATES_INTERVAL", 1.0)
    monkeypatch.setattr(mod.time, "sleep", lambda s: sleeps.append(s))
    monkeypatch.setattr(mod, "http_get", fake_get({"/crates/a": {"ok": 1}, "/crates/b": {"ok": 2}}))
    mod._crates_last[0] = 0.0
    mod._crates_get("/crates/a")
    mod._crates_get("/crates/b")
    assert len(sleeps) == 1 and 0 < sleeps[0] <= 1.0
    mod._crates_get("/crates/a")  # answered from cache: no wait
    assert len(sleeps) == 1


def test_crate_spec_parsing():
    assert mod.parse_crate_spec("serde@1.0.200") == ("serde", "1.0.200")
    assert mod.parse_crate_spec('tokio = "1.38"') == ("tokio", "1.38")
    assert mod.parse_crate_spec("https://docs.rs/serde_json/latest/serde_json/") == ("serde_json", "")
    assert mod.parse_crate_spec("https://crates.io/crates/rand/0.8.5") == ("rand", "0.8.5")


# --------------------------------------------------------------------------- Go proxy
GRPC_MOD = """// Deprecated: use google.golang.org/grpc/v2
// instead.
module google.golang.org/grpc

go 1.23.0

toolchain go1.24.1

require (
\tgithub.com/cespare/xxhash/v2 v2.3.0
\tgolang.org/x/net v0.38.0 // indirect
)

require github.com/google/go-cmp v0.7.0

replace example.com/old v1.0.0 => ../old

exclude golang.org/x/text v0.3.0

// v1.74.0 was published prematurely with known issues.
retract [v1.74.0, v1.74.1]

retract (
\t// bad tag
\tv1.20.0
\tv1.21.0 // broken build
)
"""

GO_ROUTES = {
    "google.golang.org/grpc/@v/list": "v1.74.1\nv1.73.0\nv1.74.0\nv1.20.0\nv1.75.0-pre.1\nv1.9.0\n",
    "google.golang.org/grpc/@v/v1.74.1.mod": GRPC_MOD,
    "google.golang.org/grpc/@v/v1.73.0.info": {"Version": "v1.73.0", "Time": "2026-06-01T00:00:00Z",
                                                "Origin": {"VCS": "git", "URL": "https://github.com/grpc/grpc-go",
                                                           "Ref": "refs/tags/v1.73.0"}},
    "google.golang.org/grpc/@v/v1.73.0.mod": "module google.golang.org/grpc\n\ngo 1.22\n\nrequire golang.org/x/net v0.30.0\n",
    "google.golang.org/grpc/@v/v1.74.0.info": {"Version": "v1.74.0", "Time": "2026-07-01T00:00:00Z"},
    "google.golang.org/grpc/@v/v1.74.0.mod": "module google.golang.org/grpc\n\ngo 1.23\n",
    "google.golang.org/grpc/v2/@v/list": "v2.0.0-rc.1\nv2.1.0\n",
}


def test_go_module(monkeypatch):
    monkeypatch.setattr(mod, "http_get", fake_get(GO_ROUTES))
    out = mod.Go_Module_Tool().execute(module="https://pkg.go.dev/google.golang.org/grpc")
    assert "error" not in out, out
    assert out["versions"] == ["v1.75.0-pre.1", "v1.74.1", "v1.74.0", "v1.73.0", "v1.20.0", "v1.9.0"]
    assert out["latest_version"] == "v1.73.0" and out["latest_time"] == "2026-06-01"
    assert out["retracted_versions"] == ["v1.74.1", "v1.74.0", "v1.20.0"]
    assert out["retracted"][0]["rationale"].startswith("v1.74.0 was published")
    assert out["deprecated"] == "use google.golang.org/grpc/v2 instead."
    detail = out["version_detail"]
    assert detail["version"] == "v1.73.0" and detail["go_version"] == "1.22"
    assert detail["origin"]["url"] == "https://github.com/grpc/grpc-go"
    assert out["newer_major_version"]["latest_version"] == "v2.1.0"
    assert out["pkg_go_dev"] == "https://pkg.go.dev/google.golang.org/grpc"


def test_go_version_detail_retracted(monkeypatch):
    monkeypatch.setattr(mod, "http_get", fake_get(GO_ROUTES))
    out = mod.Go_Module_Tool().execute(module="google.golang.org/grpc@1.74.0", check_newer_major="no")
    assert out["version_detail"]["version"] == "v1.74.0" and out["version_detail"]["retracted"] is True
    assert "newer_major_version" not in out


def test_go_mod_parser():
    parsed = mod.parse_go_mod(GRPC_MOD)
    assert parsed["module"] == "google.golang.org/grpc" and parsed["go"] == "1.23.0"
    assert parsed["toolchain"] == "go1.24.1"
    assert [r["module"] for r in parsed["require"] if not r["indirect"]] == \
        ["github.com/cespare/xxhash/v2", "github.com/google/go-cmp"]
    assert parsed["replace"] == [{"old": "example.com/old", "new": "../old", "old_version": "v1.0.0",
                                  "local_path": True}]
    assert parsed["exclude"] == [{"module": "golang.org/x/text", "version": "v0.3.0"}]
    assert parsed["retract"][1] == {"low": "v1.20.0", "high": "v1.20.0", "rationale": "bad tag"}
    assert parsed["retract"][2]["rationale"] == "broken build"
    same_line = mod.parse_go_mod("module example.com/x // Deprecated: gone\n")
    assert same_line["deprecated"] == "gone"


def test_go_helpers_and_case_encoding(monkeypatch):
    assert mod.go_case_encode("github.com/BurntSushi/toml") == "github.com/!burnt!sushi/toml"
    ordered = sorted(["v1.10.0", "v1.2.0", "v1.10.0-rc.1", "v1.10.0-alpha", "v2.0.0+incompatible"],
                     key=mod.semver_key)
    assert ordered == ["v1.2.0", "v1.10.0-alpha", "v1.10.0-rc.1", "v1.10.0", "v2.0.0+incompatible"]
    assert mod.is_pseudo_version("v0.0.0-20240101000000-abcdef123456")
    assert not mod.is_pseudo_version("v1.2.3-rc.1")
    calls = []
    routes = {"github.com/!burnt!sushi/toml/@v/list": "v1.6.0\n",
              "github.com/!burnt!sushi/toml/@v/v1.6.0.mod": "module github.com/BurntSushi/toml\n\ngo 1.18\n",
              "github.com/!burnt!sushi/toml/@v/v1.6.0.info": {"Version": "v1.6.0", "Time": "2025-12-18T12:15:22Z"}}
    monkeypatch.setattr(mod, "http_get", fake_get(routes, calls))
    out = mod.Go_Module_Tool().execute(module="github.com/BurntSushi/toml", limit="5", check_newer_major=False)
    assert out["latest_version"] == "v1.6.0" and out["version_detail"]["go_version"] == "1.18"
    assert all("BurntSushi" not in c for c in calls)


def test_go_package_path_and_errors(monkeypatch):
    routes = {"golang.org/x/net/http2/@v/list": ToolError("proxy.golang.org answered 410: not found"),
              "golang.org/x/net/@v/list": "v0.30.0\n",
              "golang.org/x/net/@v/v0.30.0.mod": "module golang.org/x/net\n\ngo 1.18\n",
              "golang.org/x/net/@v/v0.30.0.info": {"Version": "v0.30.0", "Time": "2024-10-01T00:00:00Z"}}
    monkeypatch.setattr(mod, "http_get", fake_get(routes))
    tool = mod.Go_Module_Tool()
    out = tool.execute(module="golang.org/x/net/http2", check_newer_major=False)
    assert out["module"] == "golang.org/x/net" and "package inside" in out["note"]
    assert "standard-library" in tool.execute(module="fmt")["error"]
    assert "error" in tool.execute(module="")
    assert "error" in tool.execute(module="github.com/x/y z")
    missing = tool.execute(module="example.com/nothing/here")
    assert "no module" in missing["error"]


def test_go_untagged_module(monkeypatch):
    pseudo = "v0.0.0-20240101000000-abcdef123456"
    routes = {"example.com/m/@v/list": "",
              "example.com/m/@latest": {"Version": pseudo, "Time": "2024-01-01T00:00:00Z"},
              f"example.com/m/@v/{pseudo}.mod": "module example.com/m\n"}
    monkeypatch.setattr(mod, "http_get", fake_get(routes))
    out = mod.Go_Module_Tool().execute(module="example.com/m", check_newer_major=False)
    assert out["latest_version"] == pseudo and out["version_detail"]["pseudo_version"] is True
    assert "pseudo-version" in out["note"]
