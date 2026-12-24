import base64
import hashlib
import json

import pytest

from tooler.tools.extra import pkg_js
from tooler.tools.extra._common import CATEGORIES, FetchResult, ToolError, clear_cache

TOOLS = [pkg_js.NPM_Registry_Tool, pkg_js.Bundle_Size_Tool, pkg_js.JSDelivr_Stats_Tool]

MANIFEST = {
    "name": "left-pad", "version": "1.3.0", "description": "String left pad", "license": "WTFPL",
    "dependencies": {"b": "^1.0.0", "a": "~2.0.0"}, "peerDependencies": {"react": ">=17"},
    "peerDependenciesMeta": {"react": {"optional": True}}, "engines": {"node": ">=14"},
    "types": "index.d.ts", "module": "index.mjs", "main": "index.js",
    "repository": {"type": "git", "url": "git+https://github.com/stevemao/left-pad.git"},
    "maintainers": [{"name": "stevemao", "email": "x@example.com"}],
    "dist": {"unpackedSize": 4096, "fileCount": 6, "attestations": {"url": "u"}},
}
HISTORY = {"versions": [
    {"versionKey": {"version": "1.0.0"}, "publishedAt": "2015-01-01T00:00:00Z"},
    {"versionKey": {"version": "1.3.0"}, "publishedAt": "2018-04-09T00:00:00Z"},
    {"versionKey": {"version": "2.0.0-beta.1"}, "publishedAt": "2019-01-01T00:00:00Z", "isDeprecated": True},
]}


@pytest.fixture(autouse=True)
def _clear():
    clear_cache()
    yield
    clear_cache()


def fake_fetch(responses):
    def fetch(url, **kw):
        for key, value in responses.items():
            if key in url:
                if isinstance(value, Exception):
                    raise value
                body = value if isinstance(value, bytes) else json.dumps(value).encode()
                return FetchResult(url, 200, {}, body, [], 1, False)
        return FetchResult(url, 404, {}, b"", [], 1, False)
    return fetch


def fake_get(routes, calls=None):
    def get(url, params=None, **kw):
        if calls is not None:
            calls.append((url, params))
        for key, value in routes.items():
            if key in url:
                if isinstance(value, Exception):
                    raise value
                return value(url, params) if callable(value) else value
        raise ToolError("Not found (example answered 404).")
    return get


@pytest.mark.parametrize("cls", TOOLS)
def test_cards(cls):
    tool = cls()
    assert tool.tool_name == cls.__name__
    assert cls.tool_category == "Packages" and cls.tool_category in CATEGORIES
    assert cls.load_with_all is False
    assert tool.demo_commands and all(d["command"].startswith("execution = tool.execute(") for d in tool.demo_commands)
    assert "Package_Intelligence_Tool" in tool.user_metadata["limitation"]


def test_spec_parsing():
    assert pkg_js.split_spec("@types/node@20.1.0") == ("@types/node", "20.1.0")
    assert pkg_js.split_spec("react") == ("react", "")
    assert pkg_js.split_spec("npm:lodash@^4") == ("lodash", "^4")
    assert pkg_js.split_spec("react 18.2.0") == ("react", "18.2.0")
    assert pkg_js.split_spec("https://www.npmjs.com/package/@babel/core/v/7.0.0") == ("@babel/core", "7.0.0")
    assert [pkg_js.version_kind(v) for v in ("1.2.3", "next", "^18", "v18", "x", "!!")] == \
        ["exact", "tag", "range", "range", "range", "invalid"]
    assert pkg_js.reg_path("@types/node") == "@types%2Fnode"
    assert pkg_js.name_problem("Bad Name!") and not pkg_js.name_problem("@scope/pkg.js")


def test_npm_single(monkeypatch):
    calls = []
    monkeypatch.setattr(pkg_js, "http_get", fake_get({
        "registry.npmjs.org/-/package/left-pad/dist-tags": {"latest": "1.3.0", "next": "2.0.0-beta.1"},
        "registry.npmjs.org/left-pad/latest": MANIFEST,
        "last-week": {"downloads": 1000}, "last-month": {"downloads": 4000},
    }, calls))
    monkeypatch.setattr(pkg_js, "fetch_public_url", fake_fetch({"api.deps.dev": HISTORY}))
    result = pkg_js.NPM_Registry_Tool().execute(name="left-pad", releases="2")
    assert result["version"] == "1.3.0" and result["is_latest"] is True
    assert result["dependencies"]["count"] == 2 and list(result["dependencies"]["packages"]) == ["a", "b"]
    assert result["optional_peers"] == ["react"]
    assert result["types"] == {"bundled": True, "entry": "index.d.ts"}
    assert result["module_format"] == "dual (ESM + CommonJS)"
    assert result["repository"] == "https://github.com/stevemao/left-pad"
    assert result["maintainers"] == ["stevemao"] and "x@example.com" not in json.dumps(result)
    assert result["downloads"] == {"last_week": 1000, "last_month": 4000}
    releases = result["releases"]
    assert releases["versions_count"] == 3 and releases["prerelease_versions"] == 1
    assert releases["this_version_published"] == "2018-04-09"
    assert [r["version"] for r in releases["recent_stable_releases"]] == ["1.3.0", "1.0.0"]
    assert releases["latest_publish_any"]["version"] == "2.0.0-beta.1"
    assert result["provenance_attested"] is True and len(json.dumps(result)) < 8000


def test_npm_scoped_range_and_types_hint(monkeypatch):
    calls = []
    manifest = dict(MANIFEST, name="@scope/pkg", version="2.1.0", types=None, module=None)
    monkeypatch.setattr(pkg_js, "http_get", fake_get({
        "data.jsdelivr.com": {"version": "2.1.0"},
        "registry.npmjs.org/@types%2Fscope__pkg/latest": {"version": "2.0.3"},
        "registry.npmjs.org/@scope%2Fpkg/2.1.0": manifest,
        "dist-tags": {"latest": "2.1.0"},
        "downloads": {"downloads": 5},
    }, calls))
    monkeypatch.setattr(pkg_js, "fetch_public_url", fake_fetch({"api.deps.dev": ToolError("deps.dev down")}))
    result = pkg_js.NPM_Registry_Tool().execute(name="@scope/pkg", version="^2")
    assert result["version"] == "2.1.0"
    assert result["types"]["definitely_typed"] == "@types/scope__pkg@2.0.3"
    assert result["module_format"] == "CommonJS"
    assert any("resolved to 2.1.0" in n for n in result["notes"])
    assert any("Release dates unavailable" in n for n in result["notes"])
    assert any("/downloads/point/last-week/@scope/pkg" in url for url, _ in calls)


def test_npm_errors(monkeypatch):
    monkeypatch.setattr(pkg_js, "http_get", fake_get({}))
    monkeypatch.setattr(pkg_js, "fetch_public_url", fake_fetch({}))
    tool = pkg_js.NPM_Registry_Tool()
    assert "has no package named" in tool.execute(name="nope-zz")["error"]
    assert "error" in tool.execute(name="")
    assert "not a valid npm package name" in tool.execute(name="bad/name/x")["error"]
    assert "not a version" in tool.execute(name="react", version="!!")["error"]
    monkeypatch.setattr(pkg_js, "http_get", fake_get({"dist-tags": {"latest": "1.0.0"}}))
    assert "Its dist-tags" in tool.execute(name="react", version="9.9.9")["error"]


def test_npm_compare(monkeypatch):
    def manifest(url, params):
        if "ghost" in url:
            raise ToolError("Not found (registry.npmjs.org answered 404).")
        name = "small" if "/small/" in url else "big"
        return dict(MANIFEST, name=name, dependencies={} if name == "small" else {"x": "1"},
                    dist={"unpackedSize": 10 if name == "small" else 99})
    monkeypatch.setattr(pkg_js, "http_get", fake_get({
        "dist-tags": {"latest": "1.3.0"}, "/latest": manifest,
        "last-week": lambda url, p: {"downloads": 7 if "big" in url else 3}, "last-month": {"downloads": 1},
    }))
    monkeypatch.setattr(pkg_js, "fetch_public_url", fake_fetch({"api.deps.dev": HISTORY}))
    result = pkg_js.NPM_Registry_Tool().execute(name="small, big, ghost-pkg")
    rows = {r["name"]: r for r in result["packages"]}
    assert "error" not in rows["small"] and rows["small"]["dependencies"] == 0
    assert result["highlights"]["most_weekly_downloads"] == "big"
    assert result["highlights"]["fewest_dependencies"] == "small"
    assert result["highlights"]["smallest_unpacked"] == "small"
    assert any("error" in r for r in result["packages"])


BP = {"name": "dayjs", "version": "1.11.10", "size": 7000, "gzip": 3072, "dependencyCount": 0,
      "hasJSModule": "esm/index.js", "hasJSNext": False, "hasSideEffects": False, "isModuleType": False}


def test_bundle_bundlephobia(monkeypatch):
    calls = []
    monkeypatch.setattr(pkg_js, "http_get", fake_get({"bundlephobia.com": BP}, calls))
    result = pkg_js.Bundle_Size_Tool().execute(name="dayjs@1.11.10")
    assert calls[0][1] == {"package": "dayjs@1.11.10"}
    assert result["measured_by"] == "bundlephobia" and result["gzip"] == "3.0 kB"
    assert result["es_module"] is True and result["tree_shakeable"] is True
    assert result["download_time"] == {"slow_3g_ms": 60, "emerging_4g_ms": 3}


def test_bundle_fallback_and_compare(monkeypatch):
    esm = (b"/**\n * Bundled by jsDelivr\n */\nimport e from\"/npm/scheduler@0.23.0/+esm\";var a=1;"
           b"\n//# sourceMappingURL=/sm/x.map")

    def bundlephobia(url, params):
        if params["package"].startswith("moment"):
            raise ToolError("bundlephobia.com refused the request (403).")
        return dict(BP, gzip=10 if params["package"].startswith("tiny") else 5000, name=params["package"])

    monkeypatch.setattr(pkg_js, "http_get", fake_get({
        "bundlephobia.com": bundlephobia,
        "registry.npmjs.org/moment/latest": dict(MANIFEST, name="moment", version="2.30.1"),
    }))
    monkeypatch.setattr(pkg_js, "fetch_public_url", fake_fetch({"+esm": esm}))
    single = pkg_js.Bundle_Size_Tool().execute(name="moment")
    assert single["measured_by"] == "fallback" and single["bundle_size"] is None
    assert "NOT the bundle size" in single["note"] and single["npm_unpacked_size_bytes"] == 4096
    assert single["esm_estimate"]["external_dependencies"] == ["scheduler"]
    assert single["esm_estimate"]["minified_bytes"] == len(b'import e from"/npm/scheduler@0.23.0/+esm";var a=1;')
    result = pkg_js.Bundle_Size_Tool().execute(compare=["big", "tiny", "moment"])
    assert result["smallest_first"][0] == "tiny"
    assert "jsDelivr +esm estimate" in result["ranked_by"]


def test_bundle_errors(monkeypatch):
    monkeypatch.setattr(pkg_js, "http_get", fake_get({}))
    monkeypatch.setattr(pkg_js, "fetch_public_url", fake_fetch({}))
    assert "error" in pkg_js.Bundle_Size_Tool().execute()
    assert "npm has no package" in pkg_js.Bundle_Size_Tool().execute(name="ghost-pkg")["error"]


STATS = {"hits": {"total": 200, "rank": 5, "typeRank": 3, "prev": {"total": 100}, "dates": {"2024-01-01": 200}},
         "bandwidth": {"total": 2048, "rank": 9, "typeRank": 4, "prev": {"total": 0}}}
LISTING = {"default": "/dist/lib.min.js", "files": [
    {"name": "/dist/lib.min.js", "size": 12, "hash": base64.b64encode(hashlib.sha256(b"console.log()").digest())
     .decode()},
    {"name": "/dist/lib.css", "size": 5}, {"name": "/README.md", "size": 3}]}


def jsd_routes(extra=None):
    routes = {
        "/resolved": lambda url, p: {"version": "3.0.0" if p["specifier"] in ("latest", "3") else None},
        "/stats/packages/npm/lib/versions": [{"version": "3.0.0", "hits": {"total": 150}}],
        "/files": [{"name": "/dist/lib.min.js", "hits": {"total": 9}}],
        "/stats/packages/npm/lib": STATS,
        "/entrypoints": {"entrypoints": {"js": {"file": "/dist/lib.min.js", "guessed": False}}},
        "/packages/npm/lib@3.0.0": LISTING,
        "dist-tags": {"latest": "3.0.0"},
        "/packages/npm/lib": {"tags": {"latest": "3.0.0"}, "versions": [{"version": "3.0.0"},
                                                                       {"version": "3.0.0-rc.1"}]},
    }
    routes.update(extra or {})
    return routes


def test_jsdelivr_overview_stats_versions(monkeypatch):
    calls = []
    monkeypatch.setattr(pkg_js, "http_get", fake_get(jsd_routes(), calls))
    tool = pkg_js.JSDelivr_Stats_Tool()
    overview = tool.execute(name="lib")
    assert overview["hits"]["change_vs_previous_period_pct"] == 100.0
    assert overview["bandwidth"]["total_human"] == "2.0 kB"
    assert overview["top_versions"][0]["share_pct"] == 75.0
    assert overview["cdn"]["js_url"] == "https://cdn.jsdelivr.net/npm/lib@3.0.0/dist/lib.min.js"
    stats = tool.execute(name="lib", mode="stats", period="Weekly")
    assert stats["hits_series"] == {"2024-01-01": 200} and stats["period"] == "week"
    versions = tool.execute(name="lib", mode="versions")
    assert versions["versions_count"] == 2 and versions["latest_stable"] == ["3.0.0"]
    assert "error" in tool.execute(name="lib", period="decade")
    assert "error" in tool.execute(name="lib", mode="bogus")


def test_jsdelivr_files_and_sri(monkeypatch):
    monkeypatch.setattr(pkg_js, "http_get", fake_get(jsd_routes()))
    monkeypatch.setattr(pkg_js, "fetch_public_url", fake_fetch({"cdn.jsdelivr.net/npm/lib@3.0.0/": b"console.log()"}))
    tool = pkg_js.JSDelivr_Stats_Tool()
    files = tool.execute(name="lib@3", mode="files", file="dist", limit="1")
    assert files["version"] == "3.0.0" and files["files_count"] == 3 and files["more_files"] == 1
    assert files["files"][0]["url"].startswith("https://cdn.jsdelivr.net/npm/lib@3.0.0/dist/")
    sri = tool.execute(name="https://cdn.jsdelivr.net/npm/lib@3/dist/lib.min.js", sri="yes")
    expected = "sha384-" + base64.b64encode(hashlib.sha384(b"console.log()").digest()).decode()
    assert sri["integrity"] == expected and sri["matches_jsdelivr_listing"] is True
    assert sri["html"].startswith("<script src=") and 'crossorigin="anonymous"' in sri["html"]
    assert any("resolved to 3.0.0" in n for n in sri["notes"])
    css = tool.execute(name="lib", version="3.0.0", file="/dist/lib.css", sri=True)
    assert css["html"].startswith('<link rel="stylesheet"') and css["matches_jsdelivr_listing"] is None
    default = tool.execute(name="lib", version="3.0.0", sri=True)
    assert default["file"] == "dist/lib.min.js"
    generated = tool.execute(name="lib", version="3.0.0", file="dist/lib.css.min.css", sri=True)
    assert "generated" in generated["error"] and "dist/lib.css" in generated["similar_files"]
    assert "plain path" in tool.execute(name="lib", file="../etc/passwd", sri=True)["error"]


def test_jsdelivr_errors(monkeypatch):
    monkeypatch.setattr(pkg_js, "http_get", fake_get(jsd_routes({"/resolved": ToolError("Not found (x 404).")})))
    tool = pkg_js.JSDelivr_Stats_Tool()
    assert "has no package named" in tool.execute(name="lib")["error"]
    assert "error" in tool.execute(name="")
    monkeypatch.setattr(pkg_js, "http_get", fake_get(jsd_routes()))
    assert "No published version" in tool.execute(name="lib", version="^9", mode="files")["error"]
