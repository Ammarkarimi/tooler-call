"""Vulnerability intelligence for CVE ids: NVD records, CISA's Known Exploited Vulnerabilities and FIRST EPSS scores.

* CVE_Lookup_Tool: NIST NVD CVE API 2.0 (no key needed; without one NVD allows about 5 requests per 30 seconds, an
  optional ``NVD_API_KEY`` raises that). Id lookups fall back to CIRCL's vulnerability-lookup (cve.circl.lu) when
  NVD rate limits, refuses or times out.
* CISA_KEV_Tool: the CISA KEV catalog JSON feed (~2 MB, cached 6 hours; GitHub mirror cisagov/kev-data as fallback).
* EPSS_Score_Tool: the FIRST EPSS API (up to 100 CVEs per request, daily scores).

For vulnerabilities in a package version (pip, npm, ...) use Package_Intelligence_Tool instead.
"""

from __future__ import annotations

import json
import os
import re
from datetime import date, datetime, timedelta, timezone
from typing import Any, Dict, List, Optional, Tuple

from ..base import BaseTool, time_left
from ._common import ToolError, clip, error_result, http_get

NVD_API = "https://services.nvd.nist.gov/rest/json/cves/2.0"
NVD_DETAIL = "https://nvd.nist.gov/vuln/detail/"
CIRCL_API = "https://cve.circl.lu/api/cve/"
KEV_URLS = ["https://www.cisa.gov/sites/default/files/feeds/known_exploited_vulnerabilities.json",
            "https://raw.githubusercontent.com/cisagov/kev-data/main/known_exploited_vulnerabilities.json"]
KEV_PAGE = "https://www.cisa.gov/known-exploited-vulnerabilities-catalog?field_cve="
EPSS_API = "https://api.first.org/data/v1/epss"
KEV_TTL = 6 * 3600.0
MAX_OUTPUT = 8000
PACKAGE_HINT = "To find vulnerabilities in a package version, use Package_Intelligence_Tool."
CVE_FULL = re.compile(r"(?:CVE-)?(\d{4})-(\d{4,8})")
CWE_RE = re.compile(r"CWE-\d{1,5}")
SEVERITIES = ("LOW", "MEDIUM", "HIGH", "CRITICAL")
SOURCES = {"nvd@nist.gov": "NVD", "134c704f-9b21-4f2e-91b3-4a467353bcc0": "CISA-ADP"}
CIA = {"H": "High", "L": "Low", "N": "None"}
CVSS3 = {
    "AV": ("Attack Vector", {"N": "Network: exploitable remotely over a network",
                             "A": "Adjacent: attacker must be on the same local or adjacent network",
                             "L": "Local: needs local access, or a user to open a malicious file",
                             "P": "Physical: attacker must physically touch the device"}),
    "AC": ("Attack Complexity", {"L": "Low: no special conditions, repeatable at will",
                                 "H": "High: depends on conditions outside the attacker's control"}),
    "PR": ("Privileges Required", {"N": "None: no account needed", "L": "Low: a basic user account is needed",
                                   "H": "High: administrator-level privileges are needed"}),
    "UI": ("User Interaction", {"N": "None: no user action needed",
                                "R": "Required: a user must act, e.g. open a file or click a link"}),
    "S": ("Scope", {"U": "Unchanged: impact stays within the vulnerable component",
                    "C": "Changed: impact reaches beyond the vulnerable component (other systems or the host)"}),
    "C": ("Confidentiality impact", CIA), "I": ("Integrity impact", CIA), "A": ("Availability impact", CIA),
}
CVSS4 = {
    "AV": CVSS3["AV"], "PR": CVSS3["PR"],
    "AC": ("Attack Complexity", {"L": "Low: no security measures to evade",
                                 "H": "High: must evade or bypass security measures"}),
    "AT": ("Attack Requirements", {"N": "None: no special deployment or execution conditions",
                                   "P": "Present: needs specific conditions, e.g. a race or non-default setup"}),
    "UI": ("User Interaction", {"N": "None", "P": "Passive: limited involuntary user interaction",
                                "A": "Active: a user must take deliberate actions"}),
    "VC": ("Confidentiality impact (vulnerable system)", CIA), "VI": ("Integrity impact (vulnerable system)", CIA),
    "VA": ("Availability impact (vulnerable system)", CIA), "SC": ("Confidentiality impact (other systems)", CIA),
    "SI": ("Integrity impact (other systems)", CIA), "SA": ("Availability impact (other systems)", CIA),
    "E": ("Exploit Maturity", {"A": "Attacked: exploitation reported", "P": "Proof-of-concept exists",
                               "U": "Unreported"}),
}
REF_PRIORITY = ["Patch", "Vendor Advisory", "Mitigation", "Exploit", "Release Notes", "Third Party Advisory",
                "Issue Tracking"]
CPE_PART = {"a": "application", "o": "operating system", "h": "hardware"}


# --------------------------------------------------------------------------- #
# Input coercion
# --------------------------------------------------------------------------- #
def _as_int(value: Any, default: int, lo: int, hi: int) -> int:
    try:
        number = int(float(str(value).strip())) if value not in (None, "") else default
    except (TypeError, ValueError):
        number = default
    return max(lo, min(number, hi))


def _as_bool(value: Any) -> bool:
    if isinstance(value, str):
        return value.strip().lower() in ("1", "true", "yes", "y", "on")
    return bool(value)


def parse_cve_ids(value: Any) -> Tuple[List[str], List[str]]:
    """Valid, upper-cased, de-duplicated CVE ids (CVE-YYYY-NNNN+) from a list or a comma/space-separated string,
    plus the tokens that were not valid ids."""
    items = [str(v) for v in value] if isinstance(value, (list, tuple, set)) else [str(value or "")]
    tokens = [t.strip(" \t\r\n'\"[](){}.;:") for item in items for t in re.split(r"[\s,;]+", item[:20000])]
    ids: List[str] = []
    invalid: List[str] = []
    this_year = datetime.now(timezone.utc).year
    for token in filter(None, tokens):
        match = CVE_FULL.fullmatch(token.upper())
        if match and 1999 <= int(match.group(1)) <= this_year + 1:
            cve = f"CVE-{match.group(1)}-{match.group(2)}"
            if cve not in ids:
                ids.append(cve)
        elif len(invalid) < 10:
            invalid.append(clip(token, 40))
    return ids, invalid


def _parse_day(text: str) -> Optional[date]:
    text = (text or "").strip()
    if not text:
        return None
    try:
        return datetime.fromisoformat(text[:10]).date()
    except ValueError:
        raise ToolError(f"'{clip(text, 30)}' is not a date; use YYYY-MM-DD.") from None


def _fits(result: Dict[str, Any]) -> bool:
    return len(json.dumps(result, default=str)) <= MAX_OUTPUT


# --------------------------------------------------------------------------- #
# CVE record parsing (NVD 2.0 and CVE JSON 5 from CIRCL)
# --------------------------------------------------------------------------- #
def _explain(vector: str, table: Dict[str, Tuple[str, Dict[str, str]]]) -> Dict[str, str]:
    out: Dict[str, str] = {}
    for part in vector.split("/"):
        key, _, val = part.partition(":")
        if key in table and val != "X":
            name, meanings = table[key]
            out[name] = meanings.get(val, val)
    return out


def _severity(score: Any, version: str) -> str:
    try:
        s = float(score)
    except (TypeError, ValueError):
        return ""
    if version.startswith("2"):
        return "LOW" if s < 4 else "MEDIUM" if s < 7 else "HIGH"
    return "NONE" if s == 0 else "LOW" if s < 4 else "MEDIUM" if s < 7 else "HIGH" if s < 9 else "CRITICAL"


def _cvss_block(cvss: Dict[str, Any], scored_by: str, outer: Dict[str, Any], explain: bool) -> Dict[str, Any]:
    version = str(cvss.get("version") or "")
    vector = str(cvss.get("vectorString") or "")
    if version.startswith("4"):  # drop "not defined" components to keep the vector short
        vector = "/".join(p for p in vector.split("/") if not p.endswith(":X"))
    block: Dict[str, Any] = {
        "score": cvss.get("baseScore"),
        "severity": cvss.get("baseSeverity") or outer.get("baseSeverity") or _severity(cvss.get("baseScore"), version),
        "vector": vector, "scored_by": scored_by}
    if explain and version.startswith(("3", "4")):
        block["vector_explained"] = _explain(vector, CVSS3 if version.startswith("3") else CVSS4)
    for key, name in (("exploitabilityScore", "exploitability_score"), ("impactScore", "impact_score")):
        if outer.get(key) is not None:
            block[name] = outer[key]
    return block


def _norm_tag(tag: str) -> str:
    return tag.replace("-", " ").title() if tag.islower() else tag


def _references(refs: List[Dict[str, Any]], cap: int) -> Tuple[List[Dict[str, Any]], int]:
    seen, items = set(), []
    for i, ref in enumerate(refs or []):
        url = ref.get("url")
        if not url or url in seen:
            continue
        seen.add(url)
        tags = [_norm_tag(str(t)) for t in ref.get("tags") or [] if not str(t).startswith("x_")][:4]
        rank = min((REF_PRIORITY.index(t) for t in tags if t in REF_PRIORITY), default=len(REF_PRIORITY))
        items.append((rank, i, {"url": clip(url, 250), **({"tags": tags} if tags else {})}))
    items.sort(key=lambda x: (x[0], x[1]))
    return [x[2] for x in items[:cap]], len(items)


def _cpe_versions(match: Dict[str, Any], parts: List[str]) -> str:
    bounds = []
    if match.get("versionStartIncluding"):
        bounds.append(f">={match['versionStartIncluding']}")
    elif match.get("versionStartExcluding"):
        bounds.append(f">{match['versionStartExcluding']}")
    if match.get("versionEndIncluding"):
        bounds.append(f"<={match['versionEndIncluding']}")
    elif match.get("versionEndExcluding"):
        bounds.append(f"<{match['versionEndExcluding']}")
    if bounds:
        return ", ".join(bounds)
    version, update = parts[5], (parts[6] if len(parts) > 6 else "*")
    if version in ("*", ""):
        return "all versions"
    text = version if version != "-" else "unversioned"
    return (text + (f" {update}" if update not in ("*", "-", "") else "")).replace("\\", "")


def _add(products: Dict[str, Dict[str, Any]], key: str, kind: str, text: str) -> None:
    entry = products.setdefault(key, {"product": key, **({"type": kind} if kind else {}), "versions": []})
    if text and text not in entry["versions"]:
        entry["versions"].append(text)


def _affected_from_cpes(configurations: List[Dict[str, Any]]) -> Dict[str, Dict[str, Any]]:
    products: Dict[str, Dict[str, Any]] = {}
    for config in configurations or []:
        for node in config.get("nodes") or []:
            for match in node.get("cpeMatch") or [] if not node.get("negate") else []:
                parts = re.split(r"(?<!\\):", str(match.get("criteria") or ""))
                if match.get("vulnerable") and len(parts) > 5 and parts[0] == "cpe":
                    key = f"{parts[3]}:{parts[4]}".replace("\\", "")
                    _add(products, key, CPE_PART.get(parts[2], parts[2]), _cpe_versions(match, parts))
    return products


def _affected_from_cna(items: List[Dict[str, Any]]) -> Dict[str, Dict[str, Any]]:
    products: Dict[str, Dict[str, Any]] = {}
    for item in items or []:
        key = ":".join(x for x in (item.get("vendor"), item.get("product") or item.get("packageName")) if x)
        if not key:
            continue
        for v in item.get("versions") or []:
            if v.get("status") != "affected":
                continue
            ver = str(v.get("version") or "")
            start = f">={ver}, " if ver not in ("", "0", "*", "n/a") else ""
            text = (f"{start}<{v['lessThan']}" if v.get("lessThan") else
                    f"{start}<={v['lessThanOrEqual']}" if v.get("lessThanOrEqual") else ver)
            if v.get("changes"):
                text += "; " + ", ".join(f"{c.get('status')} at {c.get('at')}" for c in v["changes"][:5])
            _add(products, key, "", clip(text, 160))
        if not products.get(key, {}).get("versions") and item.get("defaultStatus") == "affected":
            _add(products, key, "", "all versions (default status affected)")
    return products


def _finish(record: Dict[str, Any], cvss: Dict[str, Any], refs: List[Dict[str, Any]],
            products: Dict[str, Dict[str, Any]], compact: bool) -> Dict[str, Any]:
    for label in ("v3.1", "v4.0", "v3.0", "v2.0"):
        if label in cvss:
            record["headline"] = {"cvss_version": label[1:], "score": cvss[label]["score"],
                                  "severity": cvss[label]["severity"]}
            break
    record["cvss"] = {k: cvss[k] for k in ("v4.0", "v3.1", "v3.0", "v2.0") if k in cvss} or "No CVSS score yet."
    record["references"], record["references_total"] = _references(refs, 5 if compact else 10)
    caps = (4, 4) if compact else (10, 6)
    affected = []
    for entry in list(products.values())[:caps[0]]:
        versions = entry["versions"]
        affected.append({**entry, "versions": versions[:caps[1]],
                         **({"versions_total": len(versions)} if len(versions) > caps[1] else {})})
    record["affected"] = affected or "No affected products recorded yet."
    if len(products) > caps[0]:
        record["affected_products_total"] = len(products)
    return {k: v for k, v in record.items() if v not in (None, "", [], {})}


def _from_nvd(cve: Dict[str, Any], compact: bool) -> Dict[str, Any]:
    cid = cve.get("id", "")
    desc = next((d.get("value") for d in cve.get("descriptions") or [] if d.get("lang") == "en"), "")
    metrics = cve.get("metrics") or {}
    cvss: Dict[str, Any] = {}
    for key, label in (("cvssMetricV40", "v4.0"), ("cvssMetricV31", "v3.1"), ("cvssMetricV30", "v3.0"),
                       ("cvssMetricV2", "v2.0")):
        options = [m for m in metrics.get(key) or [] if isinstance(m, dict)]
        chosen = next((m for m in options if m.get("type") == "Primary"), options[0] if options else None)
        if chosen:
            src = str(chosen.get("source") or "")
            cvss[label] = _cvss_block(chosen.get("cvssData") or {}, SOURCES.get(src, src), chosen, not compact)
    ssvc = (metrics.get("ssvcV203") or [{}])[0].get("ssvcData", {}).get("options") or []
    cwes = [d.get("value") for w in cve.get("weaknesses") or [] for d in w.get("description") or []]
    record: Dict[str, Any] = {
        "id": cid, "found": True, "source": "NVD", "url": NVD_DETAIL + cid, "status": cve.get("vulnStatus"),
        "published": str(cve.get("published") or "")[:10], "last_modified": str(cve.get("lastModified") or "")[:10],
        "tags": [t for tag in cve.get("cveTags") or [] for t in tag.get("tags") or []],
        "description": clip(desc, 600 if compact else 1500), "cwes": list(dict.fromkeys(filter(None, cwes))),
        "cisa_ssvc": {k.lower().replace(" ", "_"): v for opt in ssvc for k, v in opt.items()},
    }
    if cve.get("cisaExploitAdd"):
        record["cisa_kev"] = {"date_added": cve.get("cisaExploitAdd"), "due_date": cve.get("cisaActionDue"),
                              "name": cve.get("cisaVulnerabilityName"),
                              "required_action": clip(cve.get("cisaRequiredAction"), 300)}
    products = _affected_from_cpes(cve.get("configurations") or [])
    if not products:
        products = _affected_from_cna([a for src in cve.get("affected") or [] for a in src.get("affectedData") or []])
        if products:
            record["affected_source"] = "CNA data (NVD has not added CPE configurations yet)"
    return _finish(record, cvss, cve.get("references") or [], products, compact)


def _from_cve5(rec: Dict[str, Any], compact: bool) -> Dict[str, Any]:
    meta = rec.get("cveMetadata") or {}
    containers = rec.get("containers") or {}
    cna = containers.get("cna") or {}
    adps = [a for a in containers.get("adp") or [] if isinstance(a, dict)]
    cid = meta.get("cveId", "")
    texts = cna.get("descriptions") or cna.get("rejectedReasons") or []
    desc = next((d.get("value") for d in texts if str(d.get("lang", "")).startswith("en")), "")
    cvss: Dict[str, Any] = {}
    record: Dict[str, Any] = {
        "id": cid, "found": True, "source": "CIRCL vulnerability-lookup (CVE JSON 5 record)",
        "url": NVD_DETAIL + cid, "status": meta.get("state"), "title": clip(cna.get("title"), 200),
        "published": str(meta.get("datePublished") or "")[:10], "last_modified": str(meta.get("dateUpdated") or "")[:10],
        "description": clip(desc, 600 if compact else 1500)}
    cwes: List[str] = []
    refs = list(cna.get("references") or [])
    for container in [cna] + adps:
        scored_by = (container.get("providerMetadata") or {}).get("shortName", "")
        refs += container.get("references") or [] if container is not cna else []
        for pt in container.get("problemTypes") or []:
            for d in pt.get("descriptions") or []:
                cwes += [d["cweId"]] if d.get("cweId") else CWE_RE.findall(str(d.get("description") or ""))
        for m in container.get("metrics") or []:
            for key, label in (("cvssV4_0", "v4.0"), ("cvssV3_1", "v3.1"), ("cvssV3_0", "v3.0"), ("cvssV2_0", "v2.0")):
                if isinstance(m.get(key), dict) and label not in cvss:
                    cvss[label] = _cvss_block(m[key], scored_by, m[key], not compact)
            other = m.get("other") or {}
            content = other.get("content") or {}
            if other.get("type") == "ssvc":
                record["cisa_ssvc"] = {k.lower().replace(" ", "_"): v for opt in content.get("options") or []
                                       for k, v in opt.items()}
            elif other.get("type") == "kev":
                record["cisa_kev"] = {"date_added": content.get("dateAdded"), "reference": content.get("reference")}
    record["cwes"] = list(dict.fromkeys(cwes))
    return _finish(record, cvss, refs, _affected_from_cna(cna.get("affected") or []), compact)


# --------------------------------------------------------------------------- #
# Tools
# --------------------------------------------------------------------------- #
def _nvd_headers() -> Optional[Dict[str, str]]:
    key = os.getenv("NVD_API_KEY", "").strip()
    return {"apiKey": key} if key else None


class CVE_Lookup_Tool(BaseTool):
    tool_category = "Security"
    load_with_all = False

    def __init__(self) -> None:
        super().__init__(
            tool_name="CVE_Lookup_Tool",
            tool_description=(
                "Looks up CVE ids (e.g. CVE-2021-44228) in the NIST National Vulnerability Database: description, "
                "CVSS v4.0/v3.1/v2 scores, severities and vectors (explained in words), CWE weaknesses, dates, "
                "status, key references (patches, exploits, advisories) and affected vendor:product version ranges; "
                "or searches NVD by keyword, severity and publication date. " + PACKAGE_HINT),
            tool_version="1.0.0",
            input_types={
                "cve_id": "str - One CVE id, or up to 3 comma-separated, e.g. 'CVE-2021-44228'.",
                "keyword": "str - Search words instead of an id, e.g. 'openssh', 'wordpress plugin sql injection'.",
                "severity": "str - With a search: only CVSS v3 LOW, MEDIUM, HIGH or CRITICAL (optional).",
                "days": "int - With a search: only CVEs published in the last N days (at most 120) (optional).",
                "pub_start_date": "str - With a search: published on or after YYYY-MM-DD (range at most 120 days).",
                "pub_end_date": "str - With a search: published on or before YYYY-MM-DD (optional).",
                "limit": "int - Search results to return (default 5, at most 20).",
                "newest_first": "bool - Search results newest first (default True).",
            },
            output_type=("dict - For ids: {'results': [{'id', 'status', 'published', 'description', 'headline', "
                         "'cvss': {'v3.1': {'score', 'severity', 'vector', 'vector_explained'}, ...}, 'cwes', "
                         "'references', 'affected', 'cisa_kev'?, 'source'}]}; for searches: {'total_results', "
                         "'results': [{'id', 'published', 'score', 'severity', 'description'}]}; {'error'} on failure."),
            demo_commands=[
                {"command": 'execution = tool.execute(cve_id="CVE-2021-44228")',
                 "description": "Details, CVSS and affected versions of Log4Shell."},
                {"command": 'execution = tool.execute(keyword="openssh", days=90, severity="HIGH")',
                 "description": "High-severity OpenSSH CVEs published in the last 90 days."},
            ],
            user_metadata={
                "limitation": "NVD allows about 5 requests per 30 seconds without a key (set NVD_API_KEY to raise "
                              "it); id lookups then fall back to CIRCL, searches fail until the limit resets. New CVEs "
                              "may have no score or CPE data yet ('Awaiting Analysis'). " + PACKAGE_HINT,
                "best_practice": "Look up ids found elsewhere (advisories, scanners). Pair with CISA_KEV_Tool (is it "
                                 "exploited in the wild?) and EPSS_Score_Tool (how likely is exploitation?) to "
                                 "prioritize. Keep searches narrow with a date range or severity.",
            },
        )

    def execute(self, cve_id: Any = "", keyword: str = "", severity: str = "", days: int = 0,
                pub_start_date: str = "", pub_end_date: str = "", limit: int = 5,
                newest_first: bool = True) -> Dict[str, Any]:
        ids, invalid = parse_cve_ids(cve_id)
        if str(cve_id or "").strip() and not ids:
            return error_result(f"Not a valid CVE id: {', '.join(invalid)}. Use the form CVE-YYYY-NNNN, "
                                "e.g. 'CVE-2021-44228'.")
        if ids:
            return self._lookup(ids, invalid)
        try:
            return self._search(str(keyword or "").strip()[:200], str(severity or "").strip().upper(),
                                _as_int(days, 0, 0, 120), pub_start_date, pub_end_date,
                                _as_int(limit, 5, 1, 20), _as_bool(newest_first))
        except ToolError as exc:
            return error_result(str(exc))

    def _lookup(self, ids: List[str], invalid: List[str]) -> Dict[str, Any]:
        result: Dict[str, Any] = {"results": []}
        if len(ids) > 3:
            result["note"] = f"Looked up the first 3 of {len(ids)} ids (NVD rate limits); ask for the rest separately."
        if invalid:
            result["invalid_ids"] = invalid
        compact = len(ids) > 1
        nvd_error = ""
        for cid in ids[:3]:
            if time_left(60.0) < 12:
                result["note"] = "Stopped early to stay within the time limit."
                break
            reason = nvd_error
            if not nvd_error:
                try:
                    data = http_get(NVD_API, params={"cveId": cid}, headers=_nvd_headers(), timeout=12,
                                    cache_ttl=3600)
                    vulns = data.get("vulnerabilities") or [] if isinstance(data, dict) else []
                    if vulns:
                        result["results"].append(_from_nvd(vulns[0].get("cve") or {}, compact))
                        continue
                    reason = "NVD has no record of it"
                except ToolError as exc:
                    nvd_error = reason = f"NVD failed ({exc})"
            try:
                rec = http_get(CIRCL_API + cid, timeout=10, cache_ttl=3600)
            except ToolError as exc:
                result["results"].append({"id": cid, "found": False, "error": f"{reason}; CIRCL failed ({exc}). "
                                          "NVD allows about 5 requests per 30 s without a key: wait and retry."})
                continue
            if isinstance(rec, dict) and rec.get("cveMetadata"):
                entry = _from_cve5(rec, compact)
                entry["source_note"] = f"{reason}, so CIRCL answered."
                result["results"].append(entry)
            else:
                result["results"].append({"id": cid, "found": False, "message": f"{reason} and neither does CIRCL. "
                                          "Check the id; reserved but unpublished CVEs have no data."})
        if not _fits(result):
            for entry in result["results"]:
                entry.pop("references", None)
                for block in (entry.get("cvss") or {}).values() if isinstance(entry.get("cvss"), dict) else []:
                    block.pop("vector_explained", None)
        return result

    def _search(self, keyword: str, severity: str, days: int, start_text: str, end_text: str, limit: int,
                newest_first: bool) -> Dict[str, Any]:
        params: Dict[str, Any] = {"resultsPerPage": limit}
        if keyword:
            params["keywordSearch"] = keyword
        if severity:
            if severity not in SEVERITIES:
                raise ToolError("severity must be LOW, MEDIUM, HIGH or CRITICAL.")
            params["cvssV3Severity"] = severity
        note = ""
        start, end = _parse_day(start_text), _parse_day(end_text)
        today = datetime.now(timezone.utc).date()
        if days and not start:  # whole days, today included; NVD allows at most 120 days per search
            end, start = end or today, (end or today) - timedelta(days=days - 1)
        if start or end:
            end = end or min(start + timedelta(days=119), today)  # type: ignore[operator]
            start = start or end - timedelta(days=119)
            if start > end:
                raise ToolError("pub_start_date is after pub_end_date.")
            if (end - start).days > 119:
                start = end - timedelta(days=119)
                note = "NVD allows at most 120 days per search, so the range was shortened."
            params["pubStartDate"] = f"{start.isoformat()}T00:00:00.000"
            params["pubEndDate"] = f"{end.isoformat()}T23:59:59.999"
        if len(params) == 1:
            raise ToolError("Give cve_id, or a keyword, severity or date range to search, e.g. keyword='openssh'.")
        try:
            data = http_get(NVD_API, params=params, headers=_nvd_headers(), timeout=15, cache_ttl=1800)
            total = int(data.get("totalResults") or 0)
            vulns = data.get("vulnerabilities") or []
            if newest_first and total > limit and time_left(60.0) > 25:  # NVD lists oldest first
                data = http_get(NVD_API, params={**params, "startIndex": total - limit}, headers=_nvd_headers(),
                                timeout=12, cache_ttl=1800)
                vulns = data.get("vulnerabilities") or vulns
        except ToolError as exc:
            raise ToolError(f"NVD search failed: {exc} Without NVD_API_KEY NVD allows about 5 requests per 30 "
                            "seconds; wait and retry, or narrow the search.") from None
        except (AttributeError, TypeError, ValueError):
            raise ToolError("NVD returned an unexpected response.") from None
        rows = []
        for item in vulns:
            rec = _from_nvd(item.get("cve") or {}, compact=True)
            head = rec.get("headline") or {}
            rows.append({"id": rec.get("id"), "published": rec.get("published"), "status": rec.get("status"),
                         "score": head.get("score"), "severity": head.get("severity"),
                         "cvss_version": head.get("cvss_version"), "description": clip(rec.get("description"), 260),
                         **({"in_cisa_kev": True} if rec.get("cisa_kev") else {})})
        rows.sort(key=lambda r: (r["published"] or "", r["id"] or ""), reverse=newest_first)
        out = {"query": {k: v for k, v in params.items() if k != "resultsPerPage"}, "total_results": total,
               "shown": len(rows), "order": "newest first" if newest_first else "oldest first",
               "results": [{k: v for k, v in r.items() if v is not None} for r in rows],
               "detail": "Call again with cve_id for full details.", "source": NVD_API}
        if note:
            out["note"] = note
        return out


def load_kev() -> Tuple[Dict[str, Any], str]:
    """The KEV catalog and the URL it came from (CISA first, then the cisagov GitHub mirror)."""
    errors = []
    for url in KEV_URLS:
        try:
            data = http_get(url, timeout=20, cache_ttl=KEV_TTL)
        except ToolError as exc:
            errors.append(str(exc))
            continue
        if isinstance(data, dict) and isinstance(data.get("vulnerabilities"), list):
            return data, url
        errors.append(f"{url} returned an unexpected format.")
    raise ToolError("Could not load the CISA KEV catalog: " + " ".join(errors))


def _kev_entry(v: Dict[str, Any], full: bool) -> Dict[str, Any]:
    entry = {"cve": v.get("cveID"), "vendor": v.get("vendorProject"), "product": v.get("product"),
             "name": v.get("vulnerabilityName"), "date_added": v.get("dateAdded"), "due_date": v.get("dueDate"),
             "known_ransomware_use": v.get("knownRansomwareCampaignUse"),
             "short_description": clip(v.get("shortDescription"), 500 if full else 200)}
    if full:
        entry.update({"required_action": clip(v.get("requiredAction"), 400), "cwes": v.get("cwes") or [],
                      "notes": clip(v.get("notes"), 400), "url": KEV_PAGE + str(v.get("cveID"))})
    return entry


class CISA_KEV_Tool(BaseTool):
    tool_category = "Security"
    load_with_all = False

    def __init__(self) -> None:
        super().__init__(
            tool_name="CISA_KEV_Tool",
            tool_description=(
                "Checks CISA's Known Exploited Vulnerabilities (KEV) catalog: whether CVEs are known to be exploited "
                "in the wild, with date added, remediation due date, required action and known ransomware use; "
                "searches it by vendor, product or keyword; or lists recent additions. " + PACKAGE_HINT),
            tool_version="1.0.0",
            input_types={
                "cve_ids": "str - CVE ids to check, comma-separated (up to 50), e.g. 'CVE-2021-44228, CVE-2023-4966'.",
                "vendor": "str - Filter by vendor, e.g. 'Microsoft', 'Ivanti' (optional).",
                "product": "str - Filter by product, e.g. 'Exchange', 'PAN-OS' (optional).",
                "query": "str - Words that must all appear in the entry, e.g. 'remote code execution' (optional).",
                "recent": "bool - Only entries added in the last `days` days (default 30).",
                "days": "int - Window for recent additions in days (default 30 when recent=True).",
                "limit": "int - Entries to list (default 10, or 25 for recent; at most 50).",
            },
            output_type=("dict - {'catalog': {'version', 'released', 'count'}, 'in_kev': [{'cve', 'date_added', "
                         "'due_date', 'required_action', 'known_ransomware_use', ...}], 'not_in_kev': [...]} for "
                         "checks, or {'total_matches', 'results': [...]} for searches; {'error'} on failure."),
            demo_commands=[
                {"command": 'execution = tool.execute(cve_ids="CVE-2021-44228, CVE-2024-3094")',
                 "description": "Are these CVEs known to be exploited?"},
                {"command": 'execution = tool.execute(vendor="Fortinet", limit=5)',
                 "description": "The latest exploited Fortinet vulnerabilities."},
                {"command": 'execution = tool.execute(recent=True, days=14)',
                 "description": "What CISA added in the last two weeks."},
            ],
            user_metadata={
                "limitation": "KEV lists only vulnerabilities with reliable evidence of exploitation and a clear "
                              "remediation; absence does not mean a CVE is safe. Due dates bind US federal agencies. "
                              "The catalog is cached for 6 hours. " + PACKAGE_HINT,
                "best_practice": "Treat anything in KEV as fix-first. Combine with EPSS_Score_Tool for CVEs not in "
                                 "KEV and with CVE_Lookup_Tool for severity and affected versions.",
            },
        )

    def execute(self, cve_ids: Any = "", vendor: str = "", product: str = "", query: str = "",
                recent: bool = False, days: int = 0, limit: int = 0) -> Dict[str, Any]:
        ids, invalid = parse_cve_ids(cve_ids)
        if str(cve_ids or "").strip() and not ids:
            return error_result(f"No valid CVE ids in {clip(str(cve_ids), 60)!r}; use the form CVE-YYYY-NNNN.")
        try:
            data, url = load_kev()
        except ToolError as exc:
            return error_result(str(exc))
        vulns = [v for v in data["vulnerabilities"] if isinstance(v, dict)]
        result: Dict[str, Any] = {
            "catalog": {"version": data.get("catalogVersion"), "released": str(data.get("dateReleased") or "")[:10],
                        "count": data.get("count", len(vulns))},
            "source": "CISA KEV catalog" + (" (GitHub mirror)" if "github" in url else "") + f": {url}"}
        if ids:
            index = {str(v.get("cveID", "")).upper(): v for v in vulns}
            hits = [index[c] for c in ids[:50] if c in index]
            result["in_kev"] = [_kev_entry(v, full=len(hits) <= 5) for v in hits]
            result["not_in_kev"] = [c for c in ids[:50] if c not in index]
            if result["not_in_kev"]:
                result["note"] = ("Not being in KEV does not prove a CVE is unexploited; check EPSS_Score_Tool for "
                                  "the likelihood of exploitation.")
            if invalid:
                result["invalid_ids"] = invalid
            if len(ids) > 50:
                result["truncated"] = f"Checked the first 50 of {len(ids)} ids."
            return result
        days = _as_int(days, 0, 0, 3650) or (30 if _as_bool(recent) else 0)
        filters = {k: str(v or "").strip().lower()[:100] for k, v in (("vendor", vendor), ("product", product))}
        words = str(query or "").lower().split()[:10]
        if not (days or words or any(filters.values())):
            latest = sorted(vulns, key=lambda v: str(v.get("dateAdded")), reverse=True)[:5]
            result["latest_additions"] = [_kev_entry(v, full=False) for v in latest]
            result["hint"] = "Pass cve_ids to check CVEs, vendor/product/query to search, or recent=True."
            return result
        cutoff = (datetime.now(timezone.utc).date() - timedelta(days=days)).isoformat() if days else ""
        matches = []
        for v in vulns:
            text = " ".join(str(v.get(k) or "") for k in ("cveID", "vendorProject", "product", "vulnerabilityName",
                                                          "shortDescription")) + " " + " ".join(v.get("cwes") or [])
            if (str(v.get("dateAdded") or "") >= cutoff
                    and filters["vendor"] in str(v.get("vendorProject") or "").lower()
                    and filters["product"] in str(v.get("product") or "").lower()
                    and all(w in text.lower() for w in words)):
                matches.append(v)
        matches.sort(key=lambda v: (str(v.get("dateAdded")), str(v.get("cveID"))), reverse=True)
        limit = _as_int(limit, 25 if days else 10, 1, 50)
        result.update({"filters": {**{k: v for k, v in filters.items() if v}, **({"query": " ".join(words)}
                       if words else {}), **({"added_since": cutoff} if cutoff else {})},
                       "total_matches": len(matches),
                       "known_ransomware_use": sum(v.get("knownRansomwareCampaignUse") == "Known" for v in matches),
                       "results": [_kev_entry(v, full=False) for v in matches[:limit]]})
        while not _fits(result) and len(result["results"]) > 5:
            result["results"] = result["results"][:-5]
        if len(result["results"]) < len(matches):
            result["shown"] = len(result["results"])
        return result


def _pct(p: float) -> str:
    return f"{p:.0%}" if p >= 0.1 else f"{p:.1%}" if p >= 0.01 else f"{p:.2%}"


def _meaning(epss: float, percentile: float) -> str:
    rank = (f"in the top {max(1 - percentile, 0.001):.1%} of all scored CVEs" if percentile >= 0.9 else
            f"scores higher than {percentile:.0%} of all scored CVEs")
    return f"About {_pct(min(epss, 0.99))} chance of exploitation activity in the next 30 days; {rank}."


class EPSS_Score_Tool(BaseTool):
    tool_category = "Security"
    load_with_all = False

    def __init__(self) -> None:
        super().__init__(
            tool_name="EPSS_Score_Tool",
            tool_description=(
                "Gets FIRST EPSS scores for CVEs: the probability that a vulnerability is exploited in the wild in "
                "the next 30 days and its percentile among all CVEs, explained in plain words; a CVE's last 30 days "
                "of scores; the current top CVEs by EPSS; or a suggested patching order for a list of CVEs. "
                + PACKAGE_HINT),
            tool_version="1.0.0",
            input_types={
                "cve_ids": "str - CVE ids, comma-separated (up to 100), e.g. 'CVE-2021-44228, CVE-2023-4966'.",
                "time_series": "bool - The last 30 days of scores for the first CVE (default False).",
                "top": "int - Instead of ids: the current top N CVEs by EPSS (at most 50).",
                "prioritize": "bool - Order the given CVEs by EPSS with priority tiers (default False).",
                "threshold": "float - EPSS score for the 'high' tier when prioritizing (default 0.1, i.e. 10%).",
                "with_kev": "bool - When prioritizing, also check CISA KEV and put known-exploited CVEs first.",
                "date": "str - Scores as of a past day, YYYY-MM-DD (optional).",
            },
            output_type=("dict - {'scores': [{'cve', 'epss', 'percentile', 'meaning'}], 'not_scored': [...]}, "
                         "{'history': [...], 'trend': {...}} for time series, or {'order': [...], 'tiers': {...}} "
                         "when prioritizing; {'error'} on failure."),
            demo_commands=[
                {"command": 'execution = tool.execute(cve_ids="CVE-2021-44228, CVE-2024-3094")',
                 "description": "How likely are these to be exploited?"},
                {"command": 'execution = tool.execute(cve_ids="CVE-2023-4966, CVE-2022-1388, CVE-2021-3156", '
                            'prioritize=True, with_kev=True)',
                 "description": "Which of these should be patched first?"},
                {"command": 'execution = tool.execute(cve_ids="CVE-2024-3400", time_series=True)',
                 "description": "How did this CVE's EPSS change over the last month?"},
            ],
            user_metadata={
                "limitation": "EPSS estimates likelihood of exploitation, not severity or impact; new CVEs may not "
                              "be scored yet. Scores update daily. " + PACKAGE_HINT,
                "best_practice": "Combine EPSS with CVSS severity (CVE_Lookup_Tool) and CISA KEV (CISA_KEV_Tool): "
                                 "known-exploited first, then high EPSS (>= 0.1 or top 5%), then by severity.",
            },
        )

    def execute(self, cve_ids: Any = "", time_series: bool = False, top: int = 0, prioritize: bool = False,
                threshold: float = 0.1, with_kev: bool = False, date: str = "") -> Dict[str, Any]:
        ids, invalid = parse_cve_ids(cve_ids)
        if str(cve_ids or "").strip() and not ids:
            return error_result(f"No valid CVE ids in {clip(str(cve_ids), 60)!r}; use the form CVE-YYYY-NNNN.")
        params: Dict[str, Any] = {}
        try:
            day = _parse_day(str(date or ""))
            if day:
                params["date"] = day.isoformat()
            if not ids:
                count = _as_int(top, 0, 0, 50)
                if not count:
                    return error_result("Give cve_ids (e.g. 'CVE-2021-44228') or top=10 for the current top CVEs.")
                return self._top(count, params)
            if _as_bool(time_series):
                return self._series(ids[0], params, len(ids) > 1)
            rows, score_date = self._scores(ids[:100], params)
        except ToolError as exc:
            return error_result(str(exc))
        result: Dict[str, Any] = {"score_date": score_date, "source": EPSS_API}
        missing = [c for c in ids[:100] if c not in {r["cve"] for r in rows}]
        if _as_bool(prioritize):
            result.update(self._prioritize(rows, threshold, _as_bool(with_kev)))
        else:
            for r in rows if len(rows) <= 15 else []:
                r["meaning"] = _meaning(r["epss"], r["percentile"])
            result["scores"] = rows
            result["how_to_read"] = ("epss = probability (0-1) of exploitation activity in the next 30 days; "
                                     "percentile = share of all scored CVEs with a lower score. EPSS is not "
                                     "severity: combine with CVSS and CISA KEV.")
        if missing:
            result["not_scored"] = missing
            result["not_scored_note"] = "EPSS has no score for these (not yet published, too new, or rejected)."
        if invalid:
            result["invalid_ids"] = invalid
        if len(ids) > 100:
            result["truncated"] = f"Scored the first 100 of {len(ids)} ids."
        return result

    @staticmethod
    def _fetch(params: Dict[str, Any]) -> Dict[str, Any]:
        data = http_get(EPSS_API, params=params, timeout=12, cache_ttl=3600)
        if not isinstance(data, dict) or str(data.get("status", "OK")).upper() != "OK":
            raise ToolError(f"EPSS API error: {clip(str(data.get('message') if isinstance(data, dict) else data), 200)}")
        return data

    @staticmethod
    def _row(item: Dict[str, Any]) -> Dict[str, Any]:
        return {"cve": item.get("cve"), "epss": round(float(item.get("epss") or 0), 5),
                "percentile": round(float(item.get("percentile") or 0), 5)}

    def _scores(self, ids: List[str], params: Dict[str, Any]) -> Tuple[List[Dict[str, Any]], str]:
        data = self._fetch({**params, "cve": ",".join(ids)})
        items = [i for i in data.get("data") or [] if isinstance(i, dict)]
        try:
            rows = [self._row(i) for i in items]
        except (TypeError, ValueError):
            raise ToolError("EPSS returned scores in an unexpected format.") from None
        order = {c: n for n, c in enumerate(ids)}
        rows.sort(key=lambda r: order.get(r["cve"], len(ids)))
        return rows, str(items[0].get("date")) if items else ""

    def _series(self, cve: str, params: Dict[str, Any], more: bool) -> Dict[str, Any]:
        data = self._fetch({**params, "cve": cve, "scope": "time-series"})
        items = data.get("data") or []
        if not items:
            return error_result(f"EPSS has no score for {cve} (not published yet, too new, or rejected).")
        item = items[0]
        history = [{"date": p.get("date"), **{k: round(float(p.get(k) or 0), 5) for k in ("epss", "percentile")}}
                   for p in item.get("time-series") or []]
        current = {"date": item.get("date"), **{k: v for k, v in self._row(item).items() if k != "cve"}}
        history = sorted([h for h in history if h["date"] != current["date"]] + [current], key=lambda h: h["date"])
        first, last = history[0]["epss"], history[-1]["epss"]
        change = round(last - first, 5)
        result = {"cve": cve, "current": {**current, "meaning": _meaning(current["epss"], current["percentile"])},
                  "trend": {"from": history[0]["date"], "to": history[-1]["date"], "change": change,
                            "min": min(h["epss"] for h in history), "max": max(h["epss"] for h in history),
                            "direction": "rising" if change > max(0.005, first * 0.1) else
                            "falling" if change < -max(0.005, first * 0.1) else "stable"},
                  "history": [[h["date"], h["epss"]] for h in history], "history_format": "[date, epss]",
                  "source": EPSS_API}
        if more:
            result["note"] = "Time series covers one CVE; only the first id was used."
        return result

    def _top(self, count: int, params: Dict[str, Any]) -> Dict[str, Any]:
        data = self._fetch({**params, "order": "!epss", "limit": count})
        rows = [self._row(i) for i in data.get("data") or []]
        ordered = all(a["epss"] >= b["epss"] for a, b in zip(rows, rows[1:], strict=False))
        if not (rows and ordered and rows[0]["percentile"] >= 0.999):  # the API ignored `order`: filter and sort
            total = int(data.get("total") or 300000)
            cut = max(0.99, 1 - max(3 * count, 120) / max(total, 1))
            data = self._fetch({**params, "percentile-gt": round(cut, 6), "limit": 400})
            rows = sorted((self._row(i) for i in data.get("data") or []),
                          key=lambda r: (r["epss"], r["percentile"], r["cve"]), reverse=True)
        return {"top": rows[:count], "score_date": str((data.get("data") or [{}])[0].get("date", "")),
                "note": "Many CVEs tie near the top (EPSS ~0.9999). High EPSS means likely exploited, not severe.",
                "source": EPSS_API}

    @staticmethod
    def _prioritize(rows: List[Dict[str, Any]], threshold: Any, with_kev: bool) -> Dict[str, Any]:
        try:
            cut = float(str(threshold).strip().rstrip("%") or 0.1)
        except ValueError:
            cut = 0.1
        cut = min(max(cut / 100 if cut > 1 else cut, 0.0001), 1.0)
        out: Dict[str, Any] = {}
        kev: set = set()
        if with_kev:
            try:
                catalog, _ = load_kev()
                kev = {str(v.get("cveID", "")).upper() for v in catalog["vulnerabilities"] if isinstance(v, dict)}
            except ToolError as exc:
                out["kev_note"] = f"CISA KEV was not checked: {exc}"
        for r in rows:
            r["tier"] = ("known exploited (KEV)" if r["cve"] in kev else
                         "high" if r["epss"] >= cut or r["percentile"] >= 0.95 else
                         "medium" if r["epss"] >= min(0.01, cut) or r["percentile"] >= 0.8 else "low")
        rank = {"known exploited (KEV)": 0, "high": 1, "medium": 2, "low": 3}
        rows.sort(key=lambda r: (rank[r["tier"]], -r["epss"], -r["percentile"]))
        tiers: Dict[str, List[str]] = {}
        for r in rows:
            tiers.setdefault(r["tier"], []).append(r["cve"])
        out.update({"order": rows, "tiers": tiers,
                    "thresholds": {"high": f"epss >= {cut:g} or percentile >= 0.95",
                                   "medium": f"epss >= {min(0.01, cut):g} or percentile >= 0.80", "low": "the rest"},
                    "guidance": ("Fix in this order. EPSS is the likelihood of exploitation, not severity: within a "
                                 "tier, weigh CVSS severity (CVE_Lookup_Tool) and asset exposure; anything in CISA "
                                 "KEV (CISA_KEV_Tool) goes first.")})
        if not _fits(out):
            out["order"] = [f"{r['cve']} epss={r['epss']} pct={r['percentile']} {r['tier']}" for r in rows]
            out.pop("tiers")
        return out
