import datetime
import json

import pytest

from tooler.tools.extra import se_versions as mod
from tooler.tools.extra._common import CATEGORIES, ToolError, clear_cache
from tooler.tools.extra.se_versions import Changelog_Generator_Tool, Conventional_Commit_Tool, Semver_Tool

TOOLS = [Semver_Tool, Conventional_Commit_Tool, Changelog_Generator_Tool]


@pytest.fixture(autouse=True)
def _clean():
    clear_cache()
    yield
    clear_cache()


@pytest.mark.parametrize("cls", TOOLS)
def test_cards(cls):
    tool = cls()
    assert tool.tool_name == cls.__name__
    assert tool.tool_category in CATEGORIES and tool.tool_category == "Software engineering"
    assert cls.load_with_all is False
    assert tool.demo_commands and all(d["command"].startswith("execution = tool.execute(") for d in tool.demo_commands)
    json.dumps(tool.get_metadata())


# --------------------------------------------------------------------------- semver
def sv(**kw):
    return Semver_Tool().execute(**kw)


def test_semver_parse_and_hints():
    out = sv(action="parse", versions="v1.2.3-beta.1+build.5, 1.2, 01.2.3, 1.0.0rc1")
    first, short, zeros, pep = out["results"]
    assert first["normalized"] == "1.2.3-beta.1+build.5" and first["prerelease"] == ["beta", 1]
    assert first["build"] == ["build", "5"] and first["is_prerelease"]
    assert "1.2.0" in short["error"] and "leading zeros" in zeros["error"] and "pypi" in pep["error"]
    assert out["valid"] == 1 and out["invalid"] == 3


def test_semver_precedence_sort():
    order = ["1.0.0-alpha", "1.0.0-alpha.1", "1.0.0-alpha.beta", "1.0.0-beta", "1.0.0-beta.2", "1.0.0-beta.11",
             "1.0.0-rc.1", "1.0.0", "2.0.0", "2.1.0", "2.1.1"]
    shuffled = order[::2] + order[1::2]
    assert sv(action="sort", versions=shuffled)["sorted"] == order
    assert sv(action="SORT", versions=",".join(shuffled), descending="true")["sorted"] == order[::-1]


def test_semver_compare_reasons():
    out = sv(action="compare", versions=["1.0.0-alpha", "1.0.0"])
    assert out["result"] == -1 and "pre-release" in out["reason"]
    assert sv(action="compare", versions="1.0.0+a 1.0.0+b")["result"] == 0
    assert "numbers" in sv(action="compare", versions="1.0.0-beta.2 1.0.0-beta.11")["reason"]
    assert "error" in sv(action="compare", versions="1.0.0")


@pytest.mark.parametrize("rng,desugared", [
    ("^0.2.3", ">=0.2.3 <0.3.0-0"), ("^1.2.3", ">=1.2.3 <2.0.0-0"), ("^0.0.3", ">=0.0.3 <0.0.4-0"),
    ("^1.2.x", ">=1.2.0 <2.0.0-0"), ("^0.0.x", ">=0.0.0 <0.1.0-0"), ("^0.x", ">=0.0.0 <1.0.0-0"),
    ("~1.2.3", ">=1.2.3 <1.3.0-0"), ("~1", ">=1.0.0 <2.0.0-0"), ("~0.2", ">=0.2.0 <0.3.0-0"),
    ("1.x", ">=1.0.0 <2.0.0-0"), ("1.2.*", ">=1.2.0 <1.3.0-0"), ("*", "*"), (">1.2", ">=1.3.0"),
    ("<=1.2", "<1.3.0-0"), (">1", ">=2.0.0"), ("<1.2", "<1.2.0-0"),
    ("1.2.3 - 2.3.4", ">=1.2.3 <=2.3.4"), ("1.2 - 2.3.4", ">=1.2.0 <=2.3.4"), ("1.2.3 - 2.3", ">=1.2.3 <2.4.0-0"),
    ("1.2.3 - 2", ">=1.2.3 <3.0.0-0"), ("^1.2.3-beta.2", ">=1.2.3-beta.2 <2.0.0-0"),
    (">= 1.0.0 < 2 || ^3", ">=1.0.0 <2.0.0-0 || >=3.0.0 <4.0.0-0"),
])
def test_npm_desugar(rng, desugared):
    assert sv(action="explain", range=rng)["desugared"] == desugared


@pytest.mark.parametrize("rng,version,expected", [
    ("^0.2.3", "0.2.9", True), ("^0.2.3", "0.3.0", False), ("^1.2.3", "1.9.9", True), ("^1.2.3", "2.0.0", False),
    ("~1.2.3", "1.2.9", True), ("~1.2.3", "1.3.0", False), ("1.2.3 - 2.3.4", "2.3.4", True),
    ("1.2.3 - 2.3", "2.3.9", True), (">=1.0.0 <2 || >=3", "3.1.0", True), (">=1.0.0 <2 || >=3", "2.5.0", False),
    ("^1.2.3-beta.2", "1.2.3-beta.4", True), ("^1.2.3-beta.2", "1.2.4-beta.1", False), ("^1.2.3", "1.5.0-rc.1", False),
    ("1.2.3", "v1.2.3", True), ("*", "0.0.1", True), ("<1.0.0", "1.0.0-alpha", False),
])
def test_npm_satisfies(rng, version, expected):
    assert sv(action="satisfies", range=rng, versions=version)["satisfies"] is expected


def test_npm_explanation_and_prerelease_option():
    out = sv(action="satisfies", range="^0.2.3", versions="0.2.5, 0.3.0, 0.2.4-beta.1")
    assert "0.x" in out["explanation"] and "below 0.3.0" in out["explanation"]
    assert [r["satisfies"] for r in out["results"]] == [True, False, False] and out["satisfying_count"] == 1
    assert "pre-release" in out["results"][2]["reason"]
    assert sv(action="satisfies", range="^1.2.3", versions="1.5.0-rc.1", include_prerelease="yes")["satisfies"]
    assert "error" in sv(action="satisfies", range="^1.2.3.4", versions="1.2.3")
    assert "pypi" in sv(action="satisfies", range=">=1.0,!=1.5", versions="1.2.0")["error"]
    assert "error" in sv(action="satisfies", versions="1.0.0")


def test_npm_max_satisfying():
    out = sv(action="max-satisfying", range="~1.2.0 || ^2.0.0", versions="1.2.9 1.3.0 2.4.1 2.5.0-beta 3.0.0 bogus")
    assert out["max_satisfying"] == "2.4.1" and out["satisfying"] == ["2.4.1", "1.2.9"]
    assert out["invalid"][0]["input"] == "bogus"
    assert sv(action="max_satisfying", range="^9", versions="1.0.0")["max_satisfying"] is None


@pytest.mark.parametrize("version,kind,preid,expected", [
    ("1.2.3", "major", "", "2.0.0"), ("1.2.3", "minor", "", "1.3.0"), ("1.2.3", "patch", "", "1.2.4"),
    ("1.2.3-tag", "major", "", "2.0.0"), ("1.0.0-5", "major", "", "1.0.0"), ("1.1.0-5", "minor", "", "1.1.0"),
    ("1.2.0-0", "patch", "", "1.2.0"), ("1.2.3", "prerelease", "", "1.2.4-0"), ("1.2.3-0", "prerelease", "", "1.2.3-1"),
    ("1.2.3-alpha.0.beta", "prerelease", "", "1.2.3-alpha.1.beta"), ("1.2.3-alpha", "prerelease", "", "1.2.3-alpha.0"),
    ("1.2.3", "premajor", "", "2.0.0-0"), ("1.2.3", "preminor", "", "1.3.0-0"), ("1.2.3", "prepatch", "", "1.2.4-0"),
    ("1.2.3", "prerelease", "beta", "1.2.4-beta.0"), ("1.2.3-1", "prerelease", "dev", "1.2.3-dev.0"),
    ("1.2.3-dev.0", "prerelease", "dev", "1.2.3-dev.1"), ("1.2.3-alpha.1", "prerelease", "beta", "1.2.3-beta.0"),
])
def test_semver_bump(version, kind, preid, expected):
    assert sv(action="bump", versions=version, bump=kind, preid=preid)["next"] == expected


def test_bump_shortcuts_and_errors():
    assert sv(action="minor", version="v2.9.9")["next"] == "2.10.0"
    assert len(sv(action="bump", versions="1.0.0,2.0.0", bump="patch")["results"]) == 2
    assert "error" in sv(action="bump", versions="1.0.0", bump="huge")
    assert "error" in sv(action="bump", versions="1.0", bump="major")
    assert "error" in sv(action="explode", versions="1.0.0")
    assert "error" in sv(action="parse", versions=["1.0.0"] * 501)
    assert "error" in sv(action="parse", ecosystem="maven", versions="1.0.0")


# --------------------------------------------------------------------------- pep 440
def py(**kw):
    return Semver_Tool().execute(ecosystem="pypi", **kw)


def test_pep440_parse_normalization():
    norm = [r["normalized"] for r in py(action="parse", versions="1.0.0-RC1 1.0-1 v1.0 1!2.0 1.0.DEV456 "
                                                                "1.0+ubuntu-1 1.0alpha.2")["results"]]
    assert norm == ["1.0.0rc1", "1.0.post1", "1.0", "1!2.0", "1.0.dev456", "1.0+ubuntu.1", "1.0a2"]
    assert "not a valid PEP 440" in py(action="parse", versions="1.0-SNAPSHOT")["results"][0]["error"]


def test_pep440_sort_order_from_pep():
    order = ["1.dev0", "1.0.dev456", "1.0a1", "1.0a2.dev456", "1.0a12.dev456", "1.0a12", "1.0b1.dev456", "1.0b2",
             "1.0b2.post345.dev456", "1.0b2.post345", "1.0rc1.dev456", "1.0rc1", "1.0", "1.0+abc.5", "1.0+abc.7",
             "1.0+5", "1.0.post456.dev34", "1.0.post456", "1.0.15", "1.1.dev1", "1!0.1"]
    assert py(action="sort", versions=list(reversed(order)))["sorted"] == order
    assert py(action="compare", versions="1.0 1.0.0")["result"] == 0


@pytest.mark.parametrize("spec,version,expected", [
    ("~=2.2", "2.3", True), ("~=2.2", "3.0", False), ("~=2.2", "2.1", False), ("~=1.4.5", "1.4.9", True),
    ("~=1.4.5", "1.5.0", False), ("==1.2.*", "1.2", True), ("==1.2.*", "1.2.9.post1", True), ("==1.2.*", "1.3", False),
    ("!=1.5.0", "1.5", False), ("!=1.5.*", "1.6", True), (">=1.0", "1.0rc1", False), (">=1.0rc1", "1.0rc2", True),
    ("==1.0", "1.0+local", True), ("==1.0+local", "1.0", False), ("===1.0", "1.0", True), ("===1.0", "1.0.0", False),
    (">1.7", "1.7.post1", False), (">1.7.post2", "1.7.post3", True), (">=1.0", "1!0.5", True),
    ("requests>=2.0,<3; python_version>'3.8'", "2.31.0", True), ("(>=1.0, <2)", "2.0", False),
])
def test_pep440_specifiers(spec, version, expected):
    assert py(action="satisfies", range=spec, versions=version)["satisfies"] is expected


def test_pep440_prerelease_rules_and_explanation():
    assert py(action="satisfies", range="<2.0", versions="2.0a1", include_prerelease=True)["satisfies"] is False
    assert py(action="satisfies", range="<2.0", versions="1.9a1", include_prerelease=True)["satisfies"] is True
    out = py(action="satisfies", range="~=1.4.5")
    assert ">=1.4.5, ==1.4.*" in out["explanation"] and "results" not in out
    out = py(action="max_satisfying", range=">=1.4,<2,!=1.5.0", versions=["1.4.2", "1.5.0", "1.6.0rc1", "1.9.1", "2.0"])
    assert out["max_satisfying"] == "1.9.1"
    out = py(action="max_satisfying", range=">=2", versions="1.0 2.1b1 2.2rc1")
    assert out["max_satisfying"] == "2.2rc1" and "pre-releases" in out["note"]
    for bad in ("~=2", ">=1.0.*", "1.0", "<1.0+local", ">=1 || <3"):
        assert "error" in py(action="satisfies", range=bad, versions="1.0"), bad


@pytest.mark.parametrize("version,kind,preid,expected", [
    ("1.2.3", "minor", "", "1.3.0"), ("1.2", "patch", "", "1.2.1"), ("2.0.0rc1", "major", "", "2.0.0"),
    ("1.2.3rc1", "prerelease", "", "1.2.3rc2"), ("1.2.3", "prerelease", "rc", "1.2.4rc1"),
    ("1.0a3", "prerelease", "beta", "1.0b1"), ("1!1.0", "major", "", "1!2.0"), ("1.0", "post", "", "1.0.post1"),
    ("1.0.post1", "post", "", "1.0.post2"), ("1.2.3", "premajor", "", "2.0.0a1"),
])
def test_pep440_bump(version, kind, preid, expected):
    assert py(action="bump", versions=version, bump=kind, preid=preid)["next"] == expected


def test_pep440_bump_backwards_label_is_error():
    assert "error" in py(action="bump", versions="1.0rc1", bump="prerelease", preid="a")


# --------------------------------------------------------------------------- conventional commits
def cc(**kw):
    return Conventional_Commit_Tool().execute(**kw)


def test_valid_commit_with_body_and_footers():
    msg = ("fix(parser): handle empty input\n\nThe parser crashed on empty files.\n\n"
           "BREAKING CHANGE: parse() now returns None\nfor empty input\nRefs: #123\nReviewed-by: Z")
    out = cc(messages=msg)
    r = out["results"][0]
    assert out["valid"] and r["type"] == "fix" and r["scope"] == "parser" and r["breaking"]
    assert r["body"] == "The parser crashed on empty files."
    assert [f["token"] for f in r["footers"]] == ["BREAKING CHANGE", "Refs", "Reviewed-by"]
    assert r["footers"][0]["value"] == "parse() now returns None\nfor empty input"
    assert "errors" not in r and "suggested_header" not in r
    assert cc(messages="feat(api)!: drop v1 endpoints")["results"][0]["breaking"]
    assert cc(messages="feat: x\n\nBREAKING-CHANGE: y")["results"][0]["breaking"]


@pytest.mark.parametrize("message,suggested,needle", [
    ("Added new feature.", "feat: add new feature", "no type prefix"),
    ("Fix crash in parser", "fix: crash in parser", "colon"),
    ("feat:add x", "feat: add x", "space after the colon"),
    ("feature: add x", "feat: add x", "Did you mean 'feat'"),
    ("feat!(api): add x", "feat(api)!: add x", "right before the colon"),
    ("feat [api]: add x", "feat(api): add x", "parentheses"),
    ("feat (api): add x", "feat(api): add x", "spaces"),
    ("fix - handle null", "fix: handle null", "dash"),
    ("feat(): add x", "feat: add x", "scope is empty"),
])
def test_invalid_headers(message, suggested, needle):
    r = cc(messages=message)["results"][0]
    assert r["valid"] is False and r["suggested_header"] == suggested
    assert any(needle in e for e in r["errors"]), r["errors"]


def test_warnings_body_and_breaking_footer_errors():
    r = cc(messages="Feat(api): Add search.")["results"][0]
    assert r["valid"] and len(r["warnings"]) == 3 and r["suggested_header"] == "feat(api): add search"
    r = cc(messages="fix: x\nmore details here")["results"][0]
    assert not r["valid"] and any("blank line" in e for e in r["errors"])
    r = cc(messages="feat: x\n\nBreaking change: removed y")["results"][0]
    assert r["breaking"] and any("BREAKING CHANGE" in e for e in r["errors"])
    r = cc(messages="feat: x\n\nSome body\nBREAKING CHANGE: y")["results"][0]
    assert r["breaking"] and any("footer paragraph" in e for e in r["errors"])
    r = cc(messages="feat: x\n\nReviewed by: Z")["results"][0]
    assert any("Reviewed-by" in w for w in r["warnings"])
    assert cc(messages="feat: " + "x" * 120)["results"][0]["warnings"]
    assert "warnings" not in cc(messages="feat: " + "x" * 120, max_header_length="0")["results"][0]


def test_ignored_custom_types_and_splitting():
    out = cc(messages=["Merge branch 'main' into dev", 'Revert "feat: x"', "wip: try"], allowed_types="feat,fix,wip")
    assert [r.get("ignored") for r in out["results"]] == [True, True, None]
    assert out["summary"] == {"messages": 3, "valid": 1, "invalid": 0, "ignored": 2}
    out = cc(messages="a1b2c3d (HEAD -> main) feat: one\ne4f5a6b fix: two\n9c8d7e6 docs: three")
    assert [r["type"] for r in out["results"]] == ["feat", "fix", "docs"]
    out = cc(messages="feat: one\nfix: two")
    assert out["summary"]["messages"] == 2
    assert "error" in cc(messages="")
    assert "error" in cc(messages="feat: x", allowed_types="Feat Fix!")


@pytest.mark.parametrize("messages,current,bump,nxt", [
    (["feat: a", "fix: b"], "1.4.2", "minor", "1.5.0"),
    (["feat: a", "fix!: b"], "v1.4.2", "major", "2.0.0"),
    (["fix: b", "docs: c"], "1.4.2", "patch", "1.4.3"),
    (["docs: c", "chore: d"], "1.4.2", "none", "1.4.2"),
    (["feat!: a"], "0.3.1", "major", "0.4.0"),
    (["feat: a"], "0.3.1", "minor", "0.4.0"),
    (["fix: a\n\nBREAKING CHANGE: b"], "2.0", "major", "3.0.0"),
])
def test_release_recommendation(messages, current, bump, nxt):
    release = cc(messages=messages, current_version=current)["release"]
    assert release["bump"] == bump and release["next_version"] == nxt
    if current.startswith("v"):
        assert release["next_tag"] == "v" + nxt
    assert "error" in cc(messages=messages, current_version="banana")


# --------------------------------------------------------------------------- changelog
def cl(**kw):
    return Changelog_Generator_Tool().execute(**kw)


LOG = """a1b2c3d (HEAD -> main, tag: v1.4.0) feat(api): add search endpoint (#42)
e4f5a6b fix: handle empty query
1234abc fix: sanitize HTML to prevent XSS
5555555 feat: deprecate the v1 client
6666666 refactor!: remove legacy exporter
7777777 docs: update README
8888888 chore(release): 1.4.0
9c8d7e6 Merge pull request #12 from x/y
abcdef0 perf: cache parsed templates
bbbbbbb Update README.md"""


def test_changelog_from_oneline_log():
    out = cl(commits=LOG, version="v1.4.0", date="2026-01-31")
    md = out["markdown"]
    assert md.startswith("## [1.4.0] - 2026-01-31")
    assert out["sections"] == {"Added": 1, "Changed": 1, "Deprecated": 1, "Removed": 1, "Fixed": 1, "Security": 1}
    assert "- **api:** Add search endpoint (#42) (a1b2c3d)" in md
    assert "Remove legacy exporter **(breaking)**" in md and out["breaking_changes"] == 1
    assert md.index("### Added") < md.index("### Changed") < md.index("### Deprecated") < md.index("### Removed") \
        < md.index("### Fixed") < md.index("### Security")
    assert out["commits"] == {"total": 10, "included": 6, "internal_skipped": 1, "dropped": 3}
    assert out["recommended_bump"] == "major" and out["internal"] == ["docs: update README"]
    out = cl(commits=LOG, include_internal=True)
    assert out["markdown"].startswith("## [Unreleased]\n") and "Update README" in out["markdown"]


def test_changelog_freeform_and_reverts():
    commits = ["Add dark mode", "Fix crash on startup", "Deprecate old API", "Remove legacy exporter",
               "Patch CVE-2024-1234 in parser", "Improve error messages", "Fix flaky tests", "WIP",
               "feat: add x", 'Revert "feat: add x"', "fix: thing", "fix: thing"]
    out = cl(commits=commits, version="2.0.0")
    assert out["date"] == datetime.date.today().isoformat()
    assert out["sections"] == {"Added": 1, "Changed": 1, "Deprecated": 1, "Removed": 1, "Fixed": 2, "Security": 1}
    reasons = [d["reason"] for d in out["dropped"]]
    assert reasons.count("reverted in the same range") == 2 and "duplicate" in reasons
    full = "commit " + "a" * 40 + "\nAuthor: A <a@b>\nDate: x\n\n    feat: one\n\n    body\n\ncommit " + "b" * 40 + \
        "\nMerge: 1 2\nAuthor: A\n\n    Merge branch 'x'\n"
    out = cl(commits=full, version="1.0.0", repo="https://github.com/octo/demo.git")
    assert f"([aaaaaaa](https://github.com/octo/demo/commit/{'a' * 40}))" in out["markdown"]
    assert out["commits"]["dropped"] == 1


def test_changelog_errors():
    assert "error" in cl()
    assert "error" in cl(commits="feat: x", date="31/01/2026", version="1.0.0")
    assert "error" in cl(repo="not a repo")
    assert "base" in cl(repo="octo/demo")["error"]
    assert "error" in cl(repo="octo/demo", base="v1..v2")


def _compare_payload(n=3):
    commits = [{"sha": f"{i:040x}", "parents": [{}], "commit": {"message": f"feat: feature {i}"}} for i in range(n)]
    commits.append({"sha": "f" * 40, "parents": [{}, {}], "commit": {"message": "Merge pull request #9 from a/b"}})
    commits.append({"sha": "e" * 40, "parents": [{}], "commit": {"message": "fix: bug (#7)\n\nBREAKING CHANGE: z"}})
    return {"total_commits": len(commits), "status": "ahead", "commits": commits,
            "html_url": "https://github.com/octo/demo/compare/v1.0.0...main"}


def test_changelog_from_github(monkeypatch):
    calls = []

    def fake(url, params=None, headers=None, **kw):
        calls.append((url, params, dict(headers or {})))
        if url.endswith("/repos/octo/demo"):
            return {"default_branch": "main"}
        return _compare_payload()

    monkeypatch.delenv("GITHUB_TOKEN", raising=False)
    monkeypatch.setattr(mod, "http_get", fake)
    out = cl(repo="octo/demo", base="v1.0.0", version="1.1.0", date="2026-02-01")
    assert calls[0][0] == "https://api.github.com/repos/octo/demo"
    assert calls[1][0] == "https://api.github.com/repos/octo/demo/compare/v1.0.0...main"
    assert calls[1][1] == {"per_page": 100, "page": 1} and "Authorization" not in calls[1][2]
    md = out["markdown"]
    assert out["sections"] == {"Added": 3, "Fixed": 1} and "Merge" not in md
    assert md.index("Feature 2") < md.index("Feature 0") < md.index("Bug")  # newest first within a section
    assert "([#7](https://github.com/octo/demo/issues/7))" in md and "  - z" in md
    assert md.rstrip().endswith("[1.1.0]: https://github.com/octo/demo/compare/v1.0.0...main")
    assert out["source"] == "https://github.com/octo/demo/compare/v1.0.0...main" and out["total_commits"] == 5

    monkeypatch.setenv("GITHUB_TOKEN", "t0ken")
    calls.clear()
    cl(repo="octo/demo", base="v1.0.0", head="feature/x")
    assert calls[0][0].endswith("/compare/v1.0.0...feature/x") and calls[0][2]["Authorization"] == "Bearer t0ken"


def test_changelog_github_pagination_and_errors(monkeypatch):
    def paged(url, params=None, headers=None, **kw):
        page = params["page"]
        count = 100 if page < 3 else 10
        return {"total_commits": 210, "commits": [{"sha": f"{page}{i:039x}", "parents": [{}],
                                                   "commit": {"message": f"fix: p{page} c{i}"}} for i in range(count)]}

    monkeypatch.setattr(mod, "http_get", paged)
    out = cl(repo="octo/demo", base="a", head="b")
    assert out["commits"]["total"] == 210 and "truncated" not in out

    def missing(url, **kw):
        raise ToolError("Not found (api.github.com answered 404).")

    monkeypatch.setattr(mod, "http_get", missing)
    assert "no repository octo/demo" in cl(repo="octo/demo", base="v1", head="v2")["error"]

    def limited(url, **kw):
        raise ToolError("api.github.com refused the request (403).")

    monkeypatch.setattr(mod, "http_get", limited)
    assert "GITHUB_TOKEN" in cl(repo="octo/demo", base="v1", head="v2")["error"]
