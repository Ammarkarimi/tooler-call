from datetime import datetime, timedelta, timezone

import pytest

from tooler.tools.extra import sec_vulns
from tooler.tools.extra._common import CATEGORIES, ToolError, clear_cache
from tooler.tools.extra.sec_vulns import CISA_KEV_Tool, CVE_Lookup_Tool, EPSS_Score_Tool, parse_cve_ids

NVD_CVE = {
    "id": "CVE-2021-44228", "published": "2021-12-10T10:15:09.143", "lastModified": "2026-08-11T19:33:44.513",
    "vulnStatus": "Analyzed", "cveTags": [],
    "descriptions": [{"lang": "en", "value": "Apache Log4j2 JNDI features do not protect against attacker LDAP."},
                     {"lang": "es", "value": "Log4j2 ..."}],
    "metrics": {
        "cvssMetricV40": [{"source": "psirt@example.com", "type": "Secondary", "cvssData": {
            "version": "4.0", "baseScore": 9.3, "baseSeverity": "CRITICAL",
            "vectorString": "CVSS:4.0/AV:N/AC:L/AT:N/PR:N/UI:N/VC:H/VI:H/VA:H/SC:N/SI:N/SA:N/E:X/CR:X"}}],
        "cvssMetricV31": [
            {"source": "other@example.com", "type": "Secondary", "cvssData": {"version": "3.1", "baseScore": 9.0}},
            {"source": "nvd@nist.gov", "type": "Primary", "exploitabilityScore": 3.9, "impactScore": 6.0,
             "cvssData": {"version": "3.1", "baseScore": 10.0, "baseSeverity": "CRITICAL",
                          "vectorString": "CVSS:3.1/AV:N/AC:L/PR:N/UI:N/S:C/C:H/I:H/A:H"}}],
        "cvssMetricV2": [{"source": "nvd@nist.gov", "type": "Primary", "baseSeverity": "HIGH",
                          "cvssData": {"version": "2.0", "baseScore": 9.3, "vectorString": "AV:N/AC:M/Au:N/C:C/I:C/A:C"}}],
        "ssvcV203": [{"ssvcData": {"options": [{"exploitation": "active"}, {"technicalImpact": "total"}]}}],
    },
    "cisaExploitAdd": "2021-12-10", "cisaActionDue": "2021-12-24", "cisaRequiredAction": "Apply updates.",
    "cisaVulnerabilityName": "Apache Log4j2 RCE",
    "weaknesses": [{"description": [{"lang": "en", "value": "CWE-917"}, {"lang": "en", "value": "CWE-20"}]},
                   {"description": [{"lang": "en", "value": "CWE-917"}]}],
    "configurations": [{"nodes": [{"operator": "OR", "negate": False, "cpeMatch": [
        {"vulnerable": True, "criteria": "cpe:2.3:a:apache:log4j:*:*:*:*:*:*:*:*",
         "versionStartIncluding": "2.0.1", "versionEndExcluding": "2.12.2"},
        {"vulnerable": True, "criteria": "cpe:2.3:a:apache:log4j:2.0:beta9:*:*:*:*:*:*"},
        {"vulnerable": False, "criteria": "cpe:2.3:h:siemens:box:-:*:*:*:*:*:*:*"},
        {"vulnerable": True, "criteria": "cpe:2.3:o:cisco:ios:*:*:*:*:*:*:*:*"}]}]}],
    "references": [{"url": "https://example.com/blog", "tags": ["Third Party Advisory"]},
                   {"url": "https://example.com/exploit", "tags": ["Exploit"]},
                   {"url": "https://example.com/patch", "tags": ["Patch", "Vendor Advisory"]},
                   {"url": "https://example.com/patch", "tags": ["Patch"]}],
}

CIRCL_RECORD = {
    "cveMetadata": {"cveId": "CVE-2024-3094", "state": "PUBLISHED", "datePublished": "2024-03-29T16:51:12Z",
                    "dateUpdated": "2025-01-01T00:00:00Z"},
    "containers": {
        "cna": {"title": "xz backdoor", "providerMetadata": {"shortName": "redhat"},
                "descriptions": [{"lang": "en", "value": "Malicious code was discovered in xz."}],
                "affected": [{"vendor": "tukaani", "product": "xz", "versions": [
                    {"version": "5.6.0", "lessThan": "5.6.2", "status": "affected"},
                    {"version": "5.4.6", "status": "unaffected"}]}],
                "references": [{"url": "https://example.com/advisory", "tags": ["vendor-advisory", "x_refsource_MISC"]}],
                "metrics": [{"cvssV3_1": {"version": "3.1", "baseScore": 10, "baseSeverity": "CRITICAL",
                                          "vectorString": "CVSS:3.1/AV:N/AC:L/PR:N/UI:N/S:C/C:H/I:H/A:H"}}],
                "problemTypes": [{"descriptions": [{"description": "CWE-506 Embedded Malicious Code"}]}]},
        "adp": [{"providerMetadata": {"shortName": "CISA-ADP"}, "metrics": [
            {"other": {"type": "ssvc", "content": {"options": [{"Exploitation": "none"}, {"Technical Impact": "total"}]}}}]}],
    },
}


def today(offset=0):
    return (datetime.now(timezone.utc).date() - timedelta(days=offset)).isoformat()


KEV = {"catalogVersion": "2026.12.23", "dateReleased": "2026-12-23T17:48:01Z", "count": 3, "vulnerabilities": [
    {"cveID": "CVE-2021-44228", "vendorProject": "Apache", "product": "Log4j2", "vulnerabilityName": "Log4j2 RCE",
     "dateAdded": "2021-12-10", "dueDate": "2021-12-24", "requiredAction": "Apply updates.",
     "knownRansomwareCampaignUse": "Known", "shortDescription": "Remote code execution via JNDI.",
     "notes": "https://logging.apache.org", "cwes": ["CWE-917"]},
    {"cveID": "CVE-2026-1111", "vendorProject": "Fortinet", "product": "FortiOS", "vulnerabilityName": "FortiOS bug",
     "dateAdded": today(3), "dueDate": today(-18), "requiredAction": "Patch.", "knownRansomwareCampaignUse": "Unknown",
     "shortDescription": "Heap overflow allows remote code execution.", "cwes": ["CWE-122"]},
    {"cveID": "CVE-2026-2222", "vendorProject": "Microsoft", "product": "Exchange Server", "vulnerabilityName": "Exch",
     "dateAdded": today(60), "dueDate": today(40), "requiredAction": "Patch.", "knownRansomwareCampaignUse": "Unknown",
     "shortDescription": "Privilege escalation.", "cwes": []},
]}


def epss_item(cve, epss, pct):
    return {"cve": cve, "epss": f"{epss:.9f}", "percentile": f"{pct:.9f}", "date": "2026-12-23"}


@pytest.fixture
def calls(monkeypatch):
    clear_cache()
    log = []
    handlers = {}

    def fake(url, params=None, **kw):
        log.append((url, dict(params or {}), kw))
        for prefix, handler in handlers.items():
            if url.startswith(prefix):
                return handler(url, params or {})
        raise ToolError(f"unexpected {url}")

    monkeypatch.setattr(sec_vulns, "http_get", fake)
    monkeypatch.delenv("NVD_API_KEY", raising=False)
    return log, handlers


@pytest.mark.parametrize("cls", [CVE_Lookup_Tool, CISA_KEV_Tool, EPSS_Score_Tool])
def test_cards(cls):
    tool = cls()
    assert tool.tool_name == cls.__name__
    assert tool.tool_category == "Security" and tool.tool_category in CATEGORIES
    assert cls.load_with_all is False
    assert tool.demo_commands and all(d["command"].startswith("execution = tool.execute(") for d in tool.demo_commands)
    assert "Package_Intelligence_Tool" in tool.tool_description + str(tool.user_metadata)


def test_parse_cve_ids():
    ids, invalid = parse_cve_ids("['cve-2021-44228', 'CVE-2026-156442'], CVE-2021-44228 2023-4966 CVE-21-1 x")
    assert ids == ["CVE-2021-44228", "CVE-2026-156442", "CVE-2023-4966"]
    assert invalid == ["CVE-21-1", "x"]
    assert parse_cve_ids(["CVE-1990-1234"])[0] == []


def test_cve_lookup_nvd(calls):
    log, handlers = calls
    handlers[sec_vulns.NVD_API] = lambda url, p: {"totalResults": 1, "vulnerabilities": [{"cve": NVD_CVE}]}
    out = CVE_Lookup_Tool().execute(cve_id=" cve-2021-44228 ")
    rec = out["results"][0]
    assert log[0][1] == {"cveId": "CVE-2021-44228"} and log[0][2]["headers"] is None
    assert rec["source"] == "NVD" and rec["description"].startswith("Apache Log4j2")
    assert rec["headline"] == {"cvss_version": "3.1", "score": 10.0, "severity": "CRITICAL"}
    v31 = rec["cvss"]["v3.1"]
    assert v31["scored_by"] == "NVD" and v31["vector_explained"]["Attack Vector"].startswith("Network")
    assert v31["vector_explained"]["Scope"].startswith("Changed")
    assert rec["cvss"]["v4.0"]["vector"].endswith("SA:N") and "Attack Requirements" in rec["cvss"]["v4.0"]["vector_explained"]
    assert rec["cvss"]["v2.0"]["severity"] == "HIGH"
    assert rec["cwes"] == ["CWE-917", "CWE-20"]
    assert rec["cisa_kev"]["date_added"] == "2021-12-10" and rec["cisa_ssvc"]["exploitation"] == "active"
    assert [r["url"] for r in rec["references"]] == ["https://example.com/patch", "https://example.com/exploit",
                                                     "https://example.com/blog"]
    assert rec["affected"][0] == {"product": "apache:log4j", "type": "application",
                                  "versions": [">=2.0.1, <2.12.2", "2.0 beta9"]}
    assert rec["affected"][1]["versions"] == ["all versions"] and len(rec["affected"]) == 2


def test_cve_lookup_falls_back_to_circl(calls, monkeypatch):
    log, handlers = calls
    monkeypatch.setenv("NVD_API_KEY", "k")

    def nvd(url, p):
        raise ToolError("services.nvd.nist.gov is rate limiting requests (429).")
    handlers[sec_vulns.NVD_API] = nvd
    handlers[sec_vulns.CIRCL_API] = lambda url, p: CIRCL_RECORD if url.endswith("3094") else {}
    out = CVE_Lookup_Tool().execute(cve_id="CVE-2024-3094, CVE-2024-9999")
    assert log[0][2]["headers"] == {"apiKey": "k"}
    assert sum(1 for u, _, _ in log if u == sec_vulns.NVD_API) == 1  # NVD skipped after it failed
    first, second = out["results"]
    assert first["source"].startswith("CIRCL") and "429" in first["source_note"]
    assert first["cvss"]["v3.1"]["score"] == 10 and first["cwes"] == ["CWE-506"]
    assert first["affected"] == [{"product": "tukaani:xz", "versions": [">=5.6.0, <5.6.2"]}]
    assert first["references"][0]["tags"] == ["Vendor Advisory"] and first["cisa_ssvc"]["exploitation"] == "none"
    assert second["found"] is False


def test_cve_lookup_errors(calls):
    log, handlers = calls
    assert "CVE-YYYY-NNNN" in CVE_Lookup_Tool().execute(cve_id="log4shell")["error"]
    assert "keyword" in CVE_Lookup_Tool().execute()["error"]
    assert "severity" in CVE_Lookup_Tool().execute(keyword="x", severity="huge")["error"]
    handlers[sec_vulns.NVD_API] = lambda url, p: (_ for _ in ()).throw(ToolError("timeout"))
    handlers[sec_vulns.CIRCL_API] = lambda url, p: (_ for _ in ()).throw(ToolError("down"))
    rec = CVE_Lookup_Tool().execute(cve_id="CVE-2021-44228")["results"][0]
    assert rec["found"] is False and "timeout" in rec["error"] and "down" in rec["error"]
    assert "5 requests per 30" in CVE_Lookup_Tool().execute(keyword="openssh")["error"]


def test_cve_search_newest_first_and_dates(calls):
    log, handlers = calls

    def nvd(url, p):
        start = p.get("startIndex", 0)
        cves = [dict(NVD_CVE, id=f"CVE-2026-{1000 + i}", published=f"2026-10-{10 + i}T00:00:00", cisaExploitAdd=None)
                for i in range(start, min(start + p["resultsPerPage"], 12))]
        return {"totalResults": 12, "vulnerabilities": [{"cve": c} for c in cves]}
    handlers[sec_vulns.NVD_API] = nvd
    out = CVE_Lookup_Tool().execute(keyword="openssh", severity="high", pub_start_date="2026-01-01",
                                    pub_end_date="2026-12-01", limit="3")
    assert log[-1][1]["startIndex"] == 9 and log[-1][1]["cvssV3Severity"] == "HIGH"
    assert log[0][1]["pubStartDate"] == "2026-08-04T00:00:00.000" and "shortened" in out["note"]
    assert [r["id"] for r in out["results"]] == ["CVE-2026-1011", "CVE-2026-1010", "CVE-2026-1009"]
    assert out["total_results"] == 12 and out["results"][0]["score"] == 10.0
    out = CVE_Lookup_Tool().execute(keyword="openssh", days=7, newest_first="false", limit=2)
    assert out["order"] == "oldest first" and "startIndex" not in log[-1][1]
    assert log[-1][1]["pubEndDate"].startswith(today())


def test_kev_check_search_recent(calls):
    log, handlers = calls
    handlers[sec_vulns.KEV_URLS[0]] = lambda url, p: (_ for _ in ()).throw(ToolError("cisa down"))
    handlers[sec_vulns.KEV_URLS[1]] = lambda url, p: KEV
    tool = CISA_KEV_Tool()
    out = tool.execute(cve_ids="cve-2021-44228, CVE-2020-0001")
    assert "GitHub mirror" in out["source"] and out["catalog"]["count"] == 3
    assert out["in_kev"][0]["known_ransomware_use"] == "Known" and out["in_kev"][0]["required_action"]
    assert out["not_in_kev"] == ["CVE-2020-0001"] and "EPSS" in out["note"]
    assert log[0][2]["cache_ttl"] == sec_vulns.KEV_TTL
    out = tool.execute(vendor="fortinet")
    assert out["total_matches"] == 1 and out["results"][0]["cve"] == "CVE-2026-1111"
    assert tool.execute(query="remote code execution")["total_matches"] == 2
    out = tool.execute(recent="true")
    assert [r["cve"] for r in out["results"]] == ["CVE-2026-1111"] and out["filters"]["added_since"] == today(30)
    assert tool.execute(days="90", product="exchange")["total_matches"] == 1
    assert len(tool.execute()["latest_additions"]) == 3
    assert "CVE-YYYY-NNNN" in tool.execute(cve_ids="nope")["error"]


def test_kev_unavailable(calls):
    log, handlers = calls
    handlers["https://"] = lambda url, p: (_ for _ in ()).throw(ToolError("blocked"))
    assert "Could not load" in CISA_KEV_Tool().execute(cve_ids="CVE-2021-44228")["error"]


def test_epss_scores_and_prioritize(calls):
    log, handlers = calls
    data = [epss_item("CVE-2024-3094", 0.909, 0.998), epss_item("CVE-2021-44228", 0.99999, 1.0),
            epss_item("CVE-2023-0001", 0.02, 0.85), epss_item("CVE-2023-0002", 0.0004, 0.1)]
    handlers[sec_vulns.EPSS_API] = lambda url, p: {"status": "OK", "data": [d for d in data if d["cve"] in p["cve"]]}
    handlers[sec_vulns.KEV_URLS[0]] = lambda url, p: KEV
    tool = EPSS_Score_Tool()
    out = tool.execute(cve_ids=["CVE-2021-44228", "CVE-2024-3094", "CVE-2026-99999"], date="2026-12-01")
    assert log[0][1] == {"cve": "CVE-2021-44228,CVE-2024-3094,CVE-2026-99999", "date": "2026-12-01"}
    assert [r["cve"] for r in out["scores"]] == ["CVE-2021-44228", "CVE-2024-3094"]
    assert out["scores"][1]["meaning"].startswith("About 91% chance") and "top 0.2%" in out["scores"][1]["meaning"] and out["not_scored"] == ["CVE-2026-99999"]
    out = tool.execute(cve_ids="CVE-2023-0002,CVE-2023-0001,CVE-2024-3094,CVE-2021-44228", prioritize="yes",
                       threshold="5%", with_kev=True)
    assert [r["cve"] for r in out["order"]] == ["CVE-2021-44228", "CVE-2024-3094", "CVE-2023-0001", "CVE-2023-0002"]
    assert out["tiers"] == {"known exploited (KEV)": ["CVE-2021-44228"], "high": ["CVE-2024-3094"],
                            "medium": ["CVE-2023-0001"], "low": ["CVE-2023-0002"]}
    assert "0.05" in out["thresholds"]["high"] and "not severity" in out["guidance"]


def test_epss_time_series_and_top(calls):
    log, handlers = calls
    series = [{"epss": f"{0.1 + i / 100:.5f}", "percentile": "0.9", "date": f"2026-12-{22 - i:02d}"} for i in range(5)]

    def epss(url, p):
        if p.get("scope") == "time-series":
            return {"status": "OK", "data": [dict(epss_item(p["cve"], 0.3, 0.97), **{"time-series": series})]}
        if p.get("order"):  # API ignores the order: unsorted low scores
            return {"status": "OK", "total": 400000, "data": [epss_item("CVE-2027-1", 0.004, 0.39),
                                                              epss_item("CVE-2027-2", 0.004, 0.39)]}
        return {"status": "OK", "data": [epss_item("CVE-2026-1", 0.9, 0.9991), epss_item("CVE-2026-2", 0.99, 0.9999),
                                         epss_item("CVE-2026-3", 0.95, 0.9995)]}
    handlers[sec_vulns.EPSS_API] = epss
    tool = EPSS_Score_Tool()
    out = tool.execute(cve_ids="CVE-2024-3400, CVE-2021-44228", time_series=True)
    assert out["cve"] == "CVE-2024-3400" and "first id" in out["note"]
    assert out["history"][0] == ["2026-12-18", 0.14] and out["history"][-1] == ["2026-12-23", 0.3]
    assert out["trend"]["direction"] == "rising" and out["trend"]["max"] == 0.3
    out = tool.execute(top="2")
    assert [r["cve"] for r in out["top"]] == ["CVE-2026-2", "CVE-2026-3"]
    assert log[-1][1]["percentile-gt"] >= 0.99
    assert "top=10" in tool.execute()["error"]
    assert "YYYY-MM-DD" in tool.execute(cve_ids="CVE-2021-44228", date="yesterday")["error"]
    handlers[sec_vulns.EPSS_API] = lambda url, p: (_ for _ in ()).throw(ToolError("api.first.org did not answer"))
    assert "did not answer" in tool.execute(cve_ids="CVE-2021-44228")["error"]
