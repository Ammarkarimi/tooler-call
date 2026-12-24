import json

import pytest

from tooler.tools.extra import _common
from tooler.tools.extra import sec_reference as mod
from tooler.tools.extra._common import CATEGORIES, ToolError

TOOLS = [mod.CWE_Lookup_Tool, mod.OWASP_Top10_Tool, mod.Security_Advisory_Search_Tool]


@pytest.fixture(autouse=True)
def _clear():
    _common.clear_cache()
    yield
    _common.clear_cache()


@pytest.mark.parametrize("cls", TOOLS)
def test_cards(cls):
    tool = cls()
    assert tool.tool_name == cls.__name__
    assert tool.tool_category in CATEGORIES and tool.tool_category == "Security"
    assert cls.load_with_all is False
    assert tool.demo_commands and all("execution = tool.execute(" in d["command"] for d in tool.demo_commands)
    assert tool.input_types and tool.user_metadata


# --------------------------------------------------------------------------- CWE
WEAKNESS_79 = {
    "ID": "79", "Name": "Improper Neutralization of Input During Web Page Generation", "Abstraction": "Base",
    "Status": "Stable", "Description": "The product does not neutralize input. (Roles: Common-Name, Acronym)",
    "ExtendedDescription": "\n\n **Reflected XSS** occurs \n\t when ...", "LikelihoodOfExploit": "High",
    "RelatedWeaknesses": [{"Nature": "ChildOf", "CweID": "74", "ViewID": "1000"},
                          {"Nature": "ChildOf", "CweID": "74", "ViewID": "1003"}],
    "ApplicablePlatforms": [{"Type": "Technology", "Class": "Web Based", "Prevalence": "Often"}],
    "CommonConsequences": [{"Scope": ["Confidentiality"], "Impact": ["Read Application Data"], "Note": "x"}],
    "PotentialMitigations": [{"Phase": ["Implementation"], "Strategy": "Output Encoding", "Description": "Encode."}],
    "DemonstrativeExamples": [{"Entries": [{"IntroText": "Displays a welcome message."},
                                           {"Nature": "Bad", "Language": "PHP", "ExampleCode": "echo $x;"}]}],
    "ObservedExamples": [{"Reference": "CVE-2021-25926", "Description": "Reflected XSS."}],
    "AlternateTerms": [{"Term": "XSS"}], "MappingNotes": {"Usage": "Allowed"},
}


def weakness(cwe):
    return dict(WEAKNESS_79, ID=str(cwe), Name=f"Weakness {cwe}")


def test_cwe_lookup_by_id(monkeypatch):
    calls = []

    def fake(url, params=None, **kw):
        calls.append(url)
        assert url.endswith("/cwe/weakness/79")
        return {"Weaknesses": [WEAKNESS_79]}

    monkeypatch.setattr(mod, "http_get", fake)
    out = mod.CWE_Lookup_Tool().execute(cwe_id="CWE-79")
    entry = out["entries"][0]
    assert entry["id"] == "CWE-79" and entry["likelihood_of_exploit"] == "High"
    assert "Roles" not in entry["description"] and "**" not in entry["extended_description"]
    assert entry["related_weaknesses"] == ["ChildOf CWE-74"]
    assert entry["demonstrative_examples"] == ["Displays a welcome message. (PHP)"]
    assert entry["top25_rank"] == {"2024": 1, "2025": 1}
    assert any(o.startswith("A03:2021") for o in entry["owasp"])
    assert entry["url"].endswith("/79.html") and len(calls) == 1


def test_cwe_search_fetches_best_hits(monkeypatch):
    def fake(url, params=None, **kw):
        ids = url.rsplit("/", 1)[1].split(",")
        return {"Weaknesses": [weakness(i) for i in ids]}

    monkeypatch.setattr(mod, "http_get", fake)
    out = mod.CWE_Lookup_Tool().execute(search="SQL injection in the login query", limit="2")
    assert out["matches"][0]["id"] == "CWE-89" and "sql injection" in out["matches"][0]["matched"]
    assert len(out["entries"]) == 2 and out["entries"][0]["id"] == "CWE-89"
    assert len(json.dumps(out)) <= mod.MAX_CHARS + 500


def test_cwe_category_and_missing_ids(monkeypatch):
    def fake(url, params=None, **kw):
        if "/cwe/weakness/" in url:
            raise ToolError("Not found (cwe-api.mitre.org answered 404).")
        if url.endswith("/cwe/1019"):
            return [{"Type": "category", "ID": "1019"}]
        if url.endswith("/cwe/category/1019"):
            return {"Categories": [{"ID": "1019", "Name": "Validate Inputs", "Summary": "Input validation.",
                                    "Relationships": [{"CweID": "20"}, {"CweID": "79"}]}]}
        raise ToolError("Not found (cwe-api.mitre.org answered 404).")

    monkeypatch.setattr(mod, "http_get", fake)
    out = mod.CWE_Lookup_Tool().execute(cwe_id=[1019, "99999"])
    assert out["entries"][0]["type"] == "category" and out["entries"][0]["members"] == ["CWE-20", "CWE-79"]
    assert out["not_found"] == ["CWE-99999 does not exist"]


def test_cwe_relations(monkeypatch):
    def fake(url, params=None, **kw):
        if url.endswith("/children"):
            assert params == {"view": "1000"}
            return [{"Type": "variant_weakness", "ID": "80"}]
        if url.endswith("/parents"):
            return [{"Type": "class_weakness", "ID": "74"}]
        return {"Weaknesses": [WEAKNESS_79]}

    monkeypatch.setattr(mod, "http_get", fake)
    entry = mod.CWE_Lookup_Tool().execute(cwe_id="79", relations="true")["entries"][0]
    assert entry["children"] == [{"id": "CWE-80", "type": "variant_weakness"}]
    assert entry["parents"][0]["name"] == "Injection (generic)"


def test_cwe_errors(monkeypatch):
    tool = mod.CWE_Lookup_Tool()
    assert "error" in tool.execute()
    assert "error" in tool.execute(cwe_id="xss")
    assert "error" in tool.execute(search="qwertyuiop zxcvb")
    monkeypatch.setattr(mod, "http_get", lambda *a, **k: (_ for _ in ()).throw(ToolError("timed out")))
    assert "timed out" in tool.execute(cwe_id="79")["error"]


# --------------------------------------------------------------------------- OWASP
def test_owasp_get_and_list():
    tool = mod.OWASP_Top10_Tool()
    both = tool.execute(id="a3")["entries"]
    assert [e["id"] for e in both] == ["A03:2021", "A03:2025"]
    assert both[1]["name"] == "Software Supply Chain Failures" and both[0]["see_also"] == "A05:2025 Injection"
    assert tool.execute(id="API1")["entries"][0]["mapped_cwes"] == ["CWE-639", "CWE-285"]
    llm = tool.execute(id="llm01:2025")["entries"][0]
    assert llm["name"] == "Prompt Injection" and "cwe_note" in llm
    names = [e["name"] for e in tool.execute(action="list")["lists"][0]["entries"]]
    assert names[9] == "Mishandling of Exceptional Conditions" and len(names) == 10
    assert len(tool.execute(action="list", list_name="all")["lists"]) == 4
    assert "error" in tool.execute(id="A11:2021")
    assert "error" in tool.execute(action="list", list_name="2019")


def test_owasp_search_and_classify():
    tool = mod.OWASP_Top10_Tool()
    best = tool.execute(query="CWE-918")["best_per_list"]
    assert best["OWASP Top 10:2021"].startswith("A10:2021") and best["OWASP Top 10:2025"].startswith("A01:2025")
    out = tool.execute(action="classify", text="SQL injection via the username parameter of the login form",
                       limit="3")
    assert {m["id"] for m in out["matches"][:2]} == {"A03:2021", "A05:2025"}
    assert "sql injection" in out["matches"][0]["matched_keywords"] and len(out["matches"]) == 3
    llm = tool.execute(text="The LLM agent follows hidden instructions from a web page", list_name="llm")
    assert llm["matches"][0]["id"] == "LLM01:2025"
    assert "error" in tool.execute(action="classify")
    assert "error" in tool.execute(action="classify", text="lorem ipsum dolor")


# --------------------------------------------------------------------------- advisories
GITHUB_ADVISORY = {
    "ghsa_id": "GHSA-35jh-r3h4-6jhm", "cve_id": "CVE-2021-23337", "summary": "Command Injection in lodash",
    "description": "lodash versions prior to 4.17.21 ...", "severity": "high", "type": "reviewed",
    "html_url": "https://github.com/advisories/GHSA-35jh-r3h4-6jhm", "published_at": "2021-05-06T16:05:51Z",
    "cvss_severities": {"cvss_v3": {"vector_string": "CVSS:3.1/AV:N/AC:L/PR:H/UI:N/S:U/C:H/I:H/A:H", "score": 7.2},
                        "cvss_v4": {"vector_string": None, "score": None}},
    "cwes": [{"cwe_id": "CWE-77", "name": "Command Injection"}], "epss": [{"percentage": 0.02}],
    "vulnerabilities": [{"package": {"ecosystem": "npm", "name": "lodash"}, "vulnerable_version_range": "< 4.17.21",
                         "first_patched_version": "4.17.21"}],
}
OSV_GHSA = {
    "id": "GHSA-35jh-r3h4-6jhm", "aliases": ["CVE-2021-23337"], "summary": "Command Injection in lodash",
    "details": "lodash versions prior to 4.17.21 ...", "published": "2021-05-06T16:05:51Z",
    "database_specific": {"severity": "HIGH", "cwe_ids": ["CWE-77", "CWE-94"]},
    "severity": [{"type": "CVSS_V3", "score": "CVSS:3.1/AV:N/AC:L/PR:H/UI:N/S:U/C:H/I:H/A:H"}],
    "affected": [{"package": {"name": "lodash", "ecosystem": "npm"},
                  "ranges": [{"type": "SEMVER", "events": [{"introduced": "0"}, {"fixed": "4.17.21"}]}]}],
}


def test_advisory_package_search(monkeypatch):
    seen = {}

    def fake(url, params=None, headers=None, **kw):
        seen.update(url=url, params=params, headers=headers)
        return [GITHUB_ADVISORY]

    monkeypatch.setattr(mod, "http_get", fake)
    monkeypatch.delenv("GITHUB_TOKEN", raising=False)
    monkeypatch.delenv("GH_TOKEN", raising=False)
    out = mod.Security_Advisory_Search_Tool().execute(query="lodash 4.17.20", ecosystem="Node",
                                                       severity="Moderate", per_page="50")
    assert seen["params"]["affects"] == "lodash@4.17.20" and seen["params"]["ecosystem"] == "npm"
    assert seen["params"]["severity"] == "medium" and seen["params"]["per_page"] == 20
    assert "Authorization" not in seen["headers"]
    adv = out["advisories"][0]
    assert adv["cvss"] == {"cvss_v3": {"score": 7.2, "vector": "CVSS:3.1/AV:N/AC:L/PR:H/UI:N/S:U/C:H/I:H/A:H"}}
    assert adv["affected"][0]["first_patched"] == "4.17.21" and adv["cwes"] == ["CWE-77 Command Injection"]
    assert "description" in adv and out["source"].startswith("GitHub")


def test_advisory_token_and_filters(monkeypatch):
    seen = {}
    monkeypatch.setattr(mod, "http_get", lambda url, params=None, headers=None, **kw: seen.update(
        params=params, headers=headers) or [])
    monkeypatch.setenv("GITHUB_TOKEN", "t0ken")
    out = mod.Security_Advisory_Search_Tool().execute(ecosystem="pypi", cwes="CWE-79, 89", published=">=2025-01-01")
    assert seen["headers"]["Authorization"] == "Bearer t0ken"
    assert seen["params"]["cwes"] == "79,89" and seen["params"]["ecosystem"] == "pip" and out["count"] == 0


def test_advisory_id_falls_back_to_osv(monkeypatch):
    def fake(url, params=None, **kw):
        if "api.github.com" in url:
            raise ToolError("api.github.com refused the request (403).")
        if url.endswith("/vulns/CVE-2021-23337"):
            return {"id": "CVE-2021-23337", "aliases": ["GHSA-35jh-r3h4-6jhm"], "affected": []}
        assert url.endswith("/vulns/GHSA-35jh-r3h4-6jhm")
        return OSV_GHSA

    monkeypatch.setattr(mod, "http_get", fake)
    out = mod.Security_Advisory_Search_Tool().execute(cve_id="cve-2021-23337")
    adv = out["advisories"][0]
    assert out["source"] == "OSV.dev (fallback)" and "403" in out["note"]
    assert adv["ghsa_id"] == "GHSA-35jh-r3h4-6jhm" and adv["severity"] == "high"
    assert adv["affected"][0] == {"ecosystem": "npm", "package": "lodash", "vulnerable_range": "< 4.17.21",
                                  "first_patched": "4.17.21"}


def test_advisory_package_falls_back_to_osv_query(monkeypatch):
    monkeypatch.setattr(mod, "http_get", lambda *a, **k: (_ for _ in ()).throw(ToolError("rate limited (429)")))
    bodies = []

    def fake_post(url, json_body=None, **kw):
        bodies.append(json_body)
        return {"vulns": [OSV_GHSA, dict(OSV_GHSA, id="CVE-2021-23337", aliases=["GHSA-35jh-r3h4-6jhm"])]}

    monkeypatch.setattr(mod, "http_post", fake_post)
    out = mod.Security_Advisory_Search_Tool().execute(affects="lodash@4.17.20", ecosystem="npm")
    assert bodies == [{"package": {"name": "lodash", "ecosystem": "npm"}, "version": "4.17.20"}]
    assert out["count"] == 1 and out["advisories"][0]["id"] == "GHSA-35jh-r3h4-6jhm"


def test_advisory_errors(monkeypatch):
    tool = mod.Security_Advisory_Search_Tool()
    assert "error" in tool.execute()
    assert "error" in tool.execute(affects="x", ecosystem="cobol")
    assert "error" in tool.execute(affects="x", severity="severe")
    assert "error" in tool.execute(affects="x", published="last week")
    monkeypatch.setattr(mod, "http_get", lambda *a, **k: (_ for _ in ()).throw(ToolError("refused (403)")))
    assert "OSV fallback needs" in tool.execute(severity="critical")["error"]
