"""Security reference tools: CWE weaknesses, the OWASP Top 10 lists, and GitHub security advisories. No key needed.

* ``CWE_Lookup_Tool`` reads MITRE's CWE REST API (https://cwe-api.mitre.org/api/v1: ``/cwe/weakness/{ids}``,
  ``/cwe/category/{id}``, ``/cwe/view/{id}``, ``/cwe/{id}`` for the entry type and ``/cwe/{id}/parents|children``).
  The API looks up ids only, so keyword search runs over an embedded index of the 2024 and 2025 CWE Top 25 and
  about 50 other common weaknesses (Top 25 ranks from MITRE views 1430 and 1435), then fetches the best hits.
* ``OWASP_Top10_Tool`` is offline. Editions: OWASP Top 10:2021, OWASP Top 10:2025 (names, order and mapped CWEs
  checked against https://owasp.org/Top10/2025/ in December 2026), API Security Top 10:2023 and Top 10 for LLM
  Applications 2025. Texts are condensed from the official pages. Web and API CWE mappings are the official ones
  (main ones shown first); the LLM list publishes no CWE mappings, so those are indicative.
* ``Security_Advisory_Search_Tool`` searches the GitHub Advisory Database (https://api.github.com/advisories).
  Unauthenticated GitHub allows 60 requests an hour per IP; an optional ``GITHUB_TOKEN`` (or ``GH_TOKEN``) raises
  that. When GitHub fails or finds nothing, id lookups fall back to OSV (https://api.osv.dev/v1/vulns/{id}) and
  package searches to OSV's query API.
"""

from __future__ import annotations

import json
import os
import re
from typing import Any, Dict, Iterable, List, Tuple

from ..base import BaseTool, time_left
from ._common import ToolError, clip, error_result, http_get, http_post

CWE_API = "https://cwe-api.mitre.org/api/v1"
MAX_CHARS = 7500

# --------------------------------------------------------------------------- #
# Keyword scoring shared by the CWE index and the OWASP lists
# --------------------------------------------------------------------------- #
_STOP = set("a an and are as at be by can for from has have in into is it its of on or that the this to was "
            "were when which with without via using use used app application data not no our we "
            "found finding issue vulnerability vulnerable allows allow lets attacker could may".split())


def _stem(word: str) -> str:
    for suffix, keep in (("ies", "y"), ("ing", ""), ("ion", ""), ("ed", ""), ("s", "")):
        if word.endswith(suffix) and len(word) > len(suffix) + 3 and not (suffix == "s" and word.endswith("ss")):
            word = word[: -len(suffix)] + keep
            if len(word) > 3 and word[-1] == word[-2] and word[-1] not in "aeiouls":
                word = word[:-1]  # logging -> log, scripted -> script
            break
    return word


def _tokens(text: str) -> List[str]:
    return [_stem(w) for w in re.findall(r"[a-z0-9]+", (text or "").lower()[:5000]) if w not in _STOP]


def _contains(haystack: List[str], needle: List[str]) -> bool:
    n = len(needle)
    return n > 0 and any(haystack[i:i + n] == needle for i in range(len(haystack) - n + 1))


def _score(query_tokens: List[str], keywords: Iterable[str], name: str) -> Tuple[float, List[str]]:
    """Phrase matches on keywords weigh most, then single keyword words, then words of the name."""
    score, matched, used = 0.0, [], set()
    for phrase in keywords:
        words = _tokens(phrase)
        if len(words) > 1 and _contains(query_tokens, words):
            score += 2 + 1.5 * len(words)
            matched.append(phrase)
            used.update(words)
        elif len(words) == 1 and words[0] in query_tokens:
            score += 2
            matched.append(phrase)
            used.add(words[0])
    for word in set(_tokens(name)) - used:
        if word in query_tokens:
            score += 1
            matched.append(word)
    return score, matched


def _cwe_ids(value: Any, limit: int = 5) -> List[int]:
    if isinstance(value, (list, tuple)):
        value = ",".join(str(v) for v in value)
    found = re.findall(r"(?:cwe[-_ ]?)?(?<!\d)(\d{1,6})\b", str(value or "")[:500], re.I)
    ids: List[int] = []
    for raw in found:
        if int(raw) not in ids:
            ids.append(int(raw))
    return ids[:limit]


def _bounded(value: Any, default: int, low: int, high: int) -> int:
    try:
        return max(low, min(int(float(value)), high))
    except (TypeError, ValueError):
        return default


# --------------------------------------------------------------------------- #
# CWE index: id | common name | keywords
# --------------------------------------------------------------------------- #
_TOP25 = {"2024": [79, 787, 89, 352, 22, 125, 78, 416, 862, 434, 94, 20, 77, 287, 269, 502, 200, 863, 918, 119,
                   476, 798, 190, 400, 306],
          "2025": [79, 89, 352, 862, 787, 22, 416, 125, 78, 94, 120, 434, 476, 121, 502, 122, 863, 20, 284, 200,
                   306, 918, 77, 639, 770]}

_CWE_INDEX_TEXT = """
79|Cross-site Scripting (XSS)|xss, cross-site scripting, script injection, html injection, reflected, stored xss, dom, innerhtml, output encoding, escaping
787|Out-of-bounds Write|buffer overflow, memory corruption, write past end, overwrite, memcpy, strcpy
89|SQL Injection|sqli, sql injection, sql, query, database, prepared statement, parameterized, union, blind sql
352|Cross-Site Request Forgery (CSRF)|csrf, xsrf, forged request, anti-csrf token, samesite
22|Path Traversal|path traversal, directory traversal, dot dot slash, file path, local file inclusion, lfi, zip slip, arbitrary file read
125|Out-of-bounds Read|buffer over-read, over-read, read past end, memory disclosure, heartbleed
78|OS Command Injection|os command injection, command injection, shell, system call, popen, subprocess, shell=true, exec, rce, remote code execution
416|Use After Free|use after free, uaf, dangling pointer, freed memory
862|Missing Authorization|missing authorization, no authorization check, missing access control, unprotected endpoint, permission check
434|Unrestricted File Upload|file upload, unrestricted upload, webshell, dangerous file type, upload extension
94|Code Injection|code injection, eval, exec, dynamic code, rce, remote code execution, template injection
20|Improper Input Validation|input validation, unvalidated input, untrusted input, sanitization, allowlist
77|Command Injection|command injection, argument injection, shell command
287|Improper Authentication|authentication, authentication bypass, login bypass, broken authentication, auth bypass
269|Improper Privilege Management|privilege escalation, privileges, least privilege, elevation of privilege, root
502|Deserialization of Untrusted Data|deserialization, insecure deserialization, unserialize, pickle, yaml load, object injection, gadget chain, serialized object
200|Exposure of Sensitive Information|information disclosure, information exposure, sensitive data exposure, data leak, leak, pii
863|Incorrect Authorization|incorrect authorization, flawed authorization, authorization bypass, role check
918|Server-Side Request Forgery (SSRF)|ssrf, server-side request forgery, server side request forgery, url fetch, internal network, cloud metadata, webhook
119|Memory Buffer Errors|buffer overflow, memory safety, buffer bounds, buffer
476|NULL Pointer Dereference|null pointer, null dereference, nullptr, segfault, none dereference
798|Use of Hard-coded Credentials|hardcoded, hard-coded, aws key, access key, secret key, hard-coded credentials, hardcoded credentials, hardcoded password, hardcoded secret, api key in source, embedded credentials
190|Integer Overflow or Wraparound|integer overflow, wraparound, arithmetic overflow, integer
400|Uncontrolled Resource Consumption|denial of service, dos, resource exhaustion, resource consumption, cpu exhaustion, memory exhaustion
306|Missing Authentication for Critical Function|missing authentication, unauthenticated access, no authentication, unauthenticated
120|Classic Buffer Overflow|buffer overflow, unchecked copy, strcpy, gets, buffer copy
121|Stack-based Buffer Overflow|stack overflow, stack buffer overflow, stack smashing
122|Heap-based Buffer Overflow|heap overflow, heap buffer overflow
284|Improper Access Control|access control, broken access control, unauthorized access, permissions
639|Insecure Direct Object Reference (IDOR)|idor, insecure direct object reference, bola, object id, user id, user-controlled key, horizontal privilege escalation
770|Allocation of Resources Without Limits|rate limit, rate limiting, no rate limit, throttling, unlimited allocation, quota
74|Injection (generic)|injection, special elements, downstream component
88|Argument Injection|argument injection, option injection, command line argument
90|LDAP Injection|ldap injection, ldap
91|XML Injection|xml injection, xpath injection
643|XPath Injection|xpath injection, xpath
917|Expression Language Injection|expression language injection, el injection, ognl, spel
1336|Server-Side Template Injection|ssti, template injection, server-side template injection, jinja, twig
113|HTTP Response Splitting|response splitting, crlf injection, header injection
117|Log Injection|log injection, log forging, log neutralization
601|Open Redirect|open redirect, url redirection, unvalidated redirect, redirect
611|XML External Entity (XXE)|xxe, xml external entity, external entity, dtd
776|XML Entity Expansion|billion laughs, entity expansion, xml bomb
1321|Prototype Pollution|prototype pollution, __proto__, object prototype
915|Mass Assignment|mass assignment, overposting, autobinding, object attributes
285|Improper Authorization|improper authorization, authorization
307|Brute Force (No Login Attempt Limit)|brute force, login attempts, account lockout, credential stuffing, password guessing
521|Weak Password Requirements|weak password, password policy, password complexity
384|Session Fixation|session fixation, session id reuse
613|Insufficient Session Expiration|session expiration, session timeout, logout, long-lived session
614|Cookie Without Secure Flag|secure flag, secure attribute, cookie over http
1004|Cookie Without HttpOnly Flag|httponly, cookie flag, cookie accessible to javascript
295|Improper Certificate Validation|certificate validation, tls verification, verify=false, ssl verification, self-signed certificate
319|Cleartext Transmission|cleartext transmission, plaintext http, unencrypted traffic, no tls, http instead of https
312|Cleartext Storage of Sensitive Information|cleartext storage, plaintext storage, unencrypted storage
311|Missing Encryption|missing encryption, unencrypted, no encryption
327|Broken or Risky Crypto Algorithm|weak cipher, broken crypto, des, rc4, ecb, weak algorithm, cryptographic algorithm
328|Weak Hash|weak hash, md5, sha1
916|Weak Password Hashing|password hashing, password hash, unsalted, fast hash, bcrypt, argon2, pbkdf2
330|Insufficiently Random Values|insecure random, predictable random, randomness, math.random, weak prng
321|Hard-coded Cryptographic Key|hardcoded key, hard-coded key, embedded key, static key
347|Improper Signature Verification|signature verification, jwt signature, alg none, unsigned token, jwt
345|Insufficient Verification of Data Authenticity|data authenticity, integrity check, tampering, unsigned data
362|Race Condition|race condition, concurrency, concurrent access, synchronization
367|Time-of-check Time-of-use (TOCTOU)|toctou, time of check, time of use
732|Incorrect Permission Assignment|file permissions, world-writable, chmod 777, permission assignment
209|Error Message Information Exposure|stack trace, verbose error, error message, debug message
532|Sensitive Information in Log Files|sensitive data in logs, password in log, token in log, logging secrets
548|Directory Listing|directory listing, directory indexing, autoindex
522|Insufficiently Protected Credentials|credentials, plaintext password, password transmitted, credential storage
1333|Regular Expression DoS (ReDoS)|redos, regex, regular expression, catastrophic backtracking
674|Uncontrolled Recursion|recursion, stack exhaustion, deep nesting
835|Infinite Loop|infinite loop, unreachable exit condition, hang
415|Double Free|double free
134|Format String|format string, printf
59|Symlink Following|symlink, symbolic link, link following
427|Uncontrolled Search Path (DLL Hijacking)|dll hijacking, search path, library hijacking, path hijacking
829|Inclusion from Untrusted Control Sphere|untrusted source, third-party script, remote include, cdn script
494|Download of Code Without Integrity Check|integrity check, unsigned update, auto-update, subresource integrity
1104|Unmaintained Third-Party Components|unmaintained dependency, outdated dependency, abandoned library, end of life
1395|Dependency on Vulnerable Third-Party Component|vulnerable dependency, vulnerable component, vulnerable library, known vulnerability, outdated component
1021|Clickjacking|clickjacking, ui redress, x-frame-options, frame ancestors, iframe
942|Permissive CORS Policy|cors, cross-origin resource sharing, access-control-allow-origin, wildcard origin
444|HTTP Request Smuggling|request smuggling, http desync, content-length, transfer-encoding
1427|Prompt Injection (LLM)|prompt injection, llm prompt, jailbreak, indirect prompt injection
1426|Improper Validation of Generative AI Output|llm output, ai output, model output, generated output
778|Insufficient Logging|insufficient logging, no logging, missing audit log, audit trail
703|Improper Exception Handling|exception handling, unhandled exception, error handling, fail open
252|Unchecked Return Value|unchecked return value, ignored error, return code
843|Type Confusion|type confusion
640|Weak Password Recovery|password reset, password recovery, forgot password, security questions
1236|CSV Injection|csv injection, formula injection, spreadsheet
489|Active Debug Code|debug mode, debug code, debug endpoint, debug enabled
250|Execution with Unnecessary Privileges|run as root, unnecessary privileges, excessive privileges, least privilege
"""


def _parse_index(text: str) -> List[Dict[str, Any]]:
    entries = []
    for line in text.strip().splitlines():
        cwe, name, keywords = line.split("|", 2)
        entries.append({"id": int(cwe), "name": name, "keywords": [k.strip() for k in keywords.split(",")]})
    return entries


_CWE_INDEX = _parse_index(_CWE_INDEX_TEXT)
_CWE_NAMES = {e["id"]: e["name"] for e in _CWE_INDEX}


def _top25(cwe: int) -> Dict[str, int]:
    return {year: ids.index(cwe) + 1 for year, ids in _TOP25.items() if cwe in ids}


def search_cwe_index(query: str, limit: int = 8) -> List[Dict[str, Any]]:
    words = _tokens(query)
    hits = []
    for entry in _CWE_INDEX:
        score, matched = _score(words, entry["keywords"], entry["name"])
        if score > 0:
            ranks = _top25(entry["id"])
            hits.append({"id": f"CWE-{entry['id']}", "name": entry["name"], "score": round(score, 1),
                         "matched": matched, **({"top25_rank": ranks} if ranks else {}),
                         "_sort": (-score, min(ranks.values()) if ranks else 99, entry["id"])})
    hits.sort(key=lambda h: h.pop("_sort"))
    floor = max(2.0, hits[0]["score"] * 0.2) if hits else 0  # drop stray name-word matches; keep keyword hits
    return [h for h in hits if h["score"] >= floor][:limit]


def _clean(text: Any) -> str:
    text = re.sub(r"\(Roles:[^)]*\)", "", str(text or "")).replace("**", "").replace("```", " ")
    return re.sub(r"\s+", " ", text).strip()


def _format_weakness(w: Dict[str, Any], compact: bool) -> Dict[str, Any]:
    cwe = int(w.get("ID", 0))
    n_items = 3 if compact else 5
    related, seen = [], set()
    for rel in w.get("RelatedWeaknesses") or []:
        key = f"{rel.get('Nature')} CWE-{rel.get('CweID')}"
        if key not in seen:
            seen.add(key)
            related.append(key)
    examples = []
    for example in (w.get("DemonstrativeExamples") or [])[: 2 if compact else 3]:
        intro = next((e.get("IntroText") for e in example.get("Entries", []) if e.get("IntroText")), "")
        language = next((e.get("Language") for e in example.get("Entries", []) if e.get("Language")), "")
        if intro:
            examples.append(clip(_clean(intro), 220) + (f" ({language})" if language else ""))
    platforms = []
    for p in (w.get("ApplicablePlatforms") or [])[:8]:
        label = f"{p.get('Type', '')}: {p.get('Name') or p.get('Class') or ''}"
        platforms.append(label + (f" ({p['Prevalence']})" if p.get("Prevalence") not in (None, "Undetermined") else ""))
    result = {
        "id": f"CWE-{cwe}", "name": w.get("Name"), "abstraction": w.get("Abstraction"), "status": w.get("Status"),
        "description": clip(_clean(w.get("Description")), 600),
        "extended_description": clip(_clean(w.get("ExtendedDescription")), 350 if compact else 800),
        "likelihood_of_exploit": w.get("LikelihoodOfExploit"),
        "common_consequences": [{"scope": c.get("Scope"), "impact": c.get("Impact")}
                                for c in (w.get("CommonConsequences") or [])[:n_items]],
        "potential_mitigations": [
            {k: v for k, v in (("phase", ", ".join(m.get("Phase") or [])), ("strategy", m.get("Strategy")),
                               ("description", clip(_clean(m.get("Description")), 180 if compact else 320)),
                               ("effectiveness", m.get("Effectiveness"))) if v}
            for m in (w.get("PotentialMitigations") or [])[:n_items]],
        "related_weaknesses": related[:10],
        "applicable_platforms": platforms,
        "alternate_terms": [t.get("Term") for t in (w.get("AlternateTerms") or [])[:6] if t.get("Term")],
        "demonstrative_examples": examples,
        "observed_examples": [f"{o.get('Reference')}: {clip(o.get('Description'), 140)}"
                              for o in (w.get("ObservedExamples") or [])[: 2 if compact else 3]],
        "mapping_usage": (w.get("MappingNotes") or {}).get("Usage"),
        "top25_rank": _top25(cwe) or None,
        "owasp": owasp_for_cwe(cwe) or None,
        "url": f"https://cwe.mitre.org/data/definitions/{cwe}.html",
    }
    return {k: v for k, v in result.items() if v not in (None, "", [])}


def _format_group(kind: str, data: Dict[str, Any]) -> Dict[str, Any]:
    members = data.get("Relationships") or data.get("Members") or []
    return {k: v for k, v in {
        "id": f"CWE-{data.get('ID')}", "type": kind, "name": data.get("Name"), "status": data.get("Status"),
        "summary": clip(_clean(data.get("Summary") or data.get("Objective")), 600),
        "members": [f"CWE-{m.get('CweID')}" for m in members[:40]],
        "url": f"https://cwe.mitre.org/data/definitions/{data.get('ID')}.html"}.items() if v}


def _fit(result: Dict[str, Any], key: str) -> Dict[str, Any]:
    """Drop optional fields of the entries in ``result[key]`` until the result fits the output budget."""
    for field in ("observed_examples", "alternate_terms", "applicable_platforms", "demonstrative_examples",
                  "extended_description", "common_consequences"):
        if len(json.dumps(result, default=str)) <= MAX_CHARS:
            break
        for entry in result.get(key, []):
            entry.pop(field, None)
    return result


class CWE_Lookup_Tool(BaseTool):
    tool_category = "Security"
    load_with_all = False

    def __init__(self) -> None:
        super().__init__(
            tool_name="CWE_Lookup_Tool",
            tool_description="Looks up MITRE CWE weakness entries by id (e.g. 'CWE-79', '89'): name, description, "
                             "likelihood of exploit, consequences, mitigations, related weaknesses, platforms, "
                             "examples, Top 25 rank and OWASP mapping, from the CWE REST API. With `search` it finds "
                             "CWE ids for a weakness described in words ('sql injection', 'path traversal'). For "
                             "OWASP categories use OWASP_Top10_Tool; for CVEs in packages use "
                             "Security_Advisory_Search_Tool.",
            tool_version="1.0.0",
            input_types={
                "cwe_id": "str - One or more CWE ids, e.g. 'CWE-79' or '79, 89' (at most 5). Categories and views "
                          "(e.g. 'CWE-1019') work too.",
                "search": "str - Keywords for a weakness, e.g. 'deserialization of untrusted data'. Matches a local "
                          "index of ~90 common CWEs (Top 25 2024/2025 and others), then fetches the best hits.",
                "limit": "int - With search: how many hits to fetch details for (default 3, at most 5).",
                "relations": "bool - Also list parents and children in the Research view 1000 (first id only).",
            },
            output_type="dict - {'entries': [{'id', 'name', 'description', 'likelihood_of_exploit', "
                        "'common_consequences', 'potential_mitigations', 'related_weaknesses', 'top25_rank', "
                        "'owasp', 'url', ...}], 'matches': [...] (search), 'source'}; {'error': ...} on failure.",
            demo_commands=[
                {"command": 'execution = tool.execute(cwe_id="CWE-79")', "description": "Details of XSS."},
                {"command": 'execution = tool.execute(search="sql injection in login query")',
                 "description": "Find the CWE for a finding described in words."},
                {"command": 'execution = tool.execute(cwe_id="22", relations=True)',
                 "description": "Path traversal with its parent and child weaknesses."},
            ],
            user_metadata={
                "limitation": "Keyword search only knows the ~90 indexed CWEs (of ~985); rarer weaknesses need their "
                              "id. Long texts (mitigations, examples) are clipped.",
                "best_practice": "Use search to map a finding to CWE ids, then pass the id to OWASP_Top10_Tool "
                                 "(query='CWE-89') for the OWASP category.",
            },
        )

    def execute(self, cwe_id: Any = "", search: str = "", limit: int = 3, relations: bool = False) -> Dict[str, Any]:
        ids = _cwe_ids(cwe_id)
        search = str(search or "").strip()[:500]
        if str(cwe_id or "").strip() and not ids:
            return error_result("cwe_id must look like 'CWE-79' or '79'.")
        result: Dict[str, Any] = {}
        if not ids and search:
            if re.fullmatch(r"(?i)\s*(cwe[-_ ]?\d+[\s,;]*)+", search):
                ids = _cwe_ids(search)
            else:
                matches = search_cwe_index(search)
                if not matches:
                    return error_result("No CWE in the local index matched those words. Try other terms (e.g. "
                                        "'command injection', 'race condition') or look the id up on "
                                        "https://cwe.mitre.org/find/ and pass cwe_id.", query=search)
                result = {"query": search, "matches": matches}
                ids = _cwe_ids([m["id"] for m in matches[:_bounded(limit, 3, 1, 5)]])
        if not ids:
            return error_result("Give cwe_id (e.g. 'CWE-79') or search words (e.g. 'path traversal').")
        entries, problems = self._fetch(ids, compact=len(ids) > 1)
        if not entries and problems:
            return error_result("; ".join(problems), **result)
        result["entries"] = entries
        if problems:
            result["not_found"] = problems
        if relations in (True, "true", "True", 1, "1", "yes") and entries and time_left(30) > 8:
            first = int(entries[0]["id"][4:])
            for direction in ("parents", "children"):
                try:
                    found = http_get(f"{CWE_API}/cwe/{first}/{direction}", params={"view": "1000"}, cache_ttl=86400)
                except ToolError as exc:
                    entries[0][direction] = f"unavailable: {exc}"
                    continue
                entries[0][direction] = [
                    {"id": f"CWE-{r.get('ID')}", "type": r.get("Type"),
                     **({"name": _CWE_NAMES[int(r["ID"])]} if str(r.get("ID", "")).isdigit()
                        and int(r["ID"]) in _CWE_NAMES else {})}
                    for r in (found if isinstance(found, list) else [])[:25]]
        result["source"] = "MITRE CWE REST API (cwe-api.mitre.org)"
        return _fit(result, "entries")

    @staticmethod
    def _fetch(ids: List[int], compact: bool) -> Tuple[List[Dict[str, Any]], List[str]]:
        joined = ",".join(str(i) for i in ids)
        try:
            data = http_get(f"{CWE_API}/cwe/weakness/{joined}", cache_ttl=86400)
            found = {int(w["ID"]): w for w in data.get("Weaknesses", []) if str(w.get("ID", "")).isdigit()}
            if all(i in found for i in ids):
                return [_format_weakness(found[i], compact) for i in ids], []
        except ToolError as exc:
            if "404" not in str(exc):
                return [], [f"The CWE API failed: {exc}"]
        # Some id is not a weakness: look each one up by type.
        entries, problems = [], []
        for cwe in ids:
            if time_left(30) < 6:
                problems.append(f"CWE-{cwe}: skipped, out of time")
                continue
            try:
                kinds = http_get(f"{CWE_API}/cwe/{cwe}", cache_ttl=86400)
                kind = (kinds[0] if isinstance(kinds, list) and kinds else {}).get("Type", "")
                if kind == "category":
                    data = http_get(f"{CWE_API}/cwe/category/{cwe}", cache_ttl=86400)
                    entries.append(_format_group("category", (data.get("Categories") or [{}])[0]))
                elif kind == "view":
                    data = http_get(f"{CWE_API}/cwe/view/{cwe}", cache_ttl=86400)
                    entries.append(_format_group("view", (data.get("Views") or [{}])[0]))
                else:
                    data = http_get(f"{CWE_API}/cwe/weakness/{cwe}", cache_ttl=86400)
                    entries.append(_format_weakness(data["Weaknesses"][0], compact))
            except ToolError as exc:
                problems.append(f"CWE-{cwe} does not exist" if "404" in str(exc) else f"CWE-{cwe}: {exc}")
            except (KeyError, IndexError, TypeError, AttributeError):
                problems.append(f"CWE-{cwe}: unexpected answer from the CWE API")
        return entries, problems


# --------------------------------------------------------------------------- #
# OWASP lists. Each entry: id, name, description, example, prevention, CWE ids (main first), keywords.
# --------------------------------------------------------------------------- #
def _ids(text: str) -> List[int]:
    return [int(x) for x in text.split()]


_SSRF_KW = ["ssrf", "server-side request forgery", "server side request forgery", "url fetch", "fetch url",
            "webhook", "cloud metadata", "169.254.169.254", "internal network", "internal service", "dns rebinding"]
_ACCESS_KW = ["access control", "broken access control", "authorization", "idor", "insecure direct object reference",
              "privilege escalation", "missing authorization", "path traversal", "directory traversal",
              "force browsing", "cors", "csrf", "cross-site request forgery", "open redirect", "permission",
              "unauthorized access", "another user", "other users", "other customers", "another account",
              "someone else", "admin page", "bypass", "jwt tampering"]
_CRYPTO_KW = ["cryptographic", "crypto", "encryption", "unencrypted", "plaintext", "cleartext", "clear text", "tls",
              "ssl", "https", "weak cipher", "md5", "sha1", "des", "rc4", "ecb", "hash", "unsalted", "weak key",
              "hardcoded key", "key management", "random", "prng", "sensitive data exposure", "password storage"]
_INJECTION_KW = ["injection", "sql injection", "sqli", "nosql", "command injection", "os command", "shell",
                 "ldap injection", "xpath", "expression language", "ognl", "template injection", "ssti", "xss",
                 "cross-site scripting", "eval", "code injection", "unsanitized", "unescaped", "concatenated",
                 "parameterized", "prepared statement", "crlf", "header injection", "query"]
_DESIGN_KW = ["insecure design", "design flaw", "threat model", "business logic", "logic flaw", "workflow",
              "security questions", "trust boundary", "client-side validation", "file upload", "abuse",
              "plausibility check", "race condition"]
_MISCONFIG_KW = ["misconfiguration", "misconfigured", "configuration", "default credentials", "default password",
                 "default account", "debug mode", "stack trace", "verbose error", "directory listing",
                 "security headers", "missing header", "hsts", "content security policy", "csp", "x-frame-options",
                 "cors", "xxe", "xml external entity", "s3 bucket", "public bucket", "open port", "sample application",
                 "hardening", "httponly", "secure flag", "cookie flag"]
_COMPONENT_KW = ["outdated", "vulnerable component", "vulnerable library", "vulnerable dependency", "dependency",
                 "third-party library", "known vulnerability", "cve", "unpatched", "patch", "end of life",
                 "unsupported version", "old version", "upgrade", "software composition analysis", "log4shell"]
_SUPPLY_KW = _COMPONENT_KW + ["supply chain", "sbom", "malicious package", "typosquatting", "dependency confusion",
                              "worm", "build pipeline", "ci/cd", "compromised vendor", "ide extension",
                              "transitive dependency"]
_AUTH_KW = ["authentication", "login", "credential stuffing", "brute force", "password spraying", "weak password",
            "default password", "mfa", "2fa", "multi-factor", "session fixation", "session timeout",
            "session expiration", "session id", "logout", "password reset", "account enumeration",
            "user enumeration", "hardcoded password", "hardcoded credentials", "certificate validation"]
_INTEGRITY_KW = ["integrity", "deserialization", "insecure deserialization", "unserialize", "pickle", "serialized",
                 "object injection", "unsigned update", "auto-update", "code signing", "signature verification",
                 "ci/cd", "pipeline", "cdn", "subresource integrity", "untrusted source", "mass assignment",
                 "tampering"]
_LOGGING_KW = ["logging", "log", "monitoring", "alerting", "audit trail", "audit log", "insufficient logging",
               "no logging", "log injection", "detection", "incident response", "siem", "password in log",
               "sensitive data in logs", "forensics"]


def _entry(eid: str, name: str, url: str, description: str, example: str, prevention: List[str], cwes: str,
           keywords: List[str]) -> Dict[str, Any]:
    return {"id": eid, "name": name, "url": url, "description": description, "example": example,
            "prevention": prevention, "cwes": _ids(cwes), "keywords": keywords}


_W21 = "https://owasp.org/Top10/2021/"
_W25 = "https://owasp.org/Top10/2025/"
_API = "https://owasp.org/API-Security/editions/2023/en/"
_LLM = "https://genai.owasp.org/llmrisk/"

_PREV_ACCESS = ["Enforce access control in trusted server-side code; deny by default except for public resources.",
                "Implement access control once and reuse it; minimize CORS usage.",
                "Enforce record ownership instead of letting users act on any record.",
                "Disable directory listing; keep .git and backups out of web roots; log and alert on failures.",
                "Rate limit APIs; invalidate sessions on logout and keep JWTs short-lived."]
_PREV_CRYPTO = ["Classify data; do not store sensitive data unnecessarily.",
                "Encrypt sensitive data at rest and in transit (TLS only, HSTS).",
                "Use strong current algorithms, authenticated encryption, CSPRNG keys/IVs and proper key management.",
                "Store passwords with salted adaptive hashing: Argon2, scrypt, bcrypt or PBKDF2."]
_PREV_INJECTION = ["Use a safe API: parameterized queries, prepared statements or an ORM that avoids the interpreter.",
                   "Use positive server-side input validation.",
                   "Escape special characters for any residual dynamic query with the interpreter's own syntax.",
                   "Encode output for its context (HTML, JS, URL) against XSS; use LIMIT to cap mass disclosure."]
_PREV_DESIGN = ["Establish a secure development lifecycle with AppSec professionals.",
                "Use a library of secure design patterns or paved-road components.",
                "Threat model authentication, access control, business logic and key flows.",
                "Write tests proving critical flows resist the threat model; add plausibility checks at each tier."]
_PREV_MISCONFIG = ["Automate a repeatable hardening process; configure environments identically with distinct "
                   "credentials.",
                   "Ship a minimal platform: remove unused features, frameworks, samples and default accounts.",
                   "Review configurations with every patch, including cloud storage permissions.",
                   "Send security headers; verify configurations automatically in all environments."]
_PREV_AUTH = ["Implement multi-factor authentication against credential stuffing and brute force.",
              "Never ship default credentials; check new passwords against breached/weak password lists.",
              "Limit or progressively delay failed logins and alert on attacks; avoid account enumeration.",
              "Use a server-side session manager issuing new random session ids after login, invalidated on logout."]
_PREV_INTEGRITY = ["Verify software and data with digital signatures.",
                   "Consume only trusted repositories (or a vetted internal mirror).",
                   "Review code and configuration changes; segregate and lock down CI/CD.",
                   "Do not accept unsigned serialized data from untrusted clients; avoid native deserialization."]
_PREV_LOGGING = ["Log login, access control and input validation failures with user context; keep logs for "
                 "forensics.",
                 "Use a format log management can consume; encode log data against log injection.",
                 "Keep tamper-evident audit trails for high-value transactions.",
                 "Monitor and alert on suspicious activity; have an incident response plan."]
_PREV_SSRF = ["Isolate the URL-fetching function in a separate network with deny-by-default egress.",
              "Validate client-supplied URLs against an allow list of schemes, ports and destinations.",
              "Disable redirects and do not return raw responses; beware of DNS rebinding.",
              "Do not rely on deny lists or regular expressions."]

_OWASP: Dict[str, Dict[str, Any]] = {
    "web2021": {"title": "OWASP Top 10:2021", "url": _W21, "entries": [
        _entry("A01:2021", "Broken Access Control", _W21 + "A01_2021-Broken_Access_Control/",
               "Users can act outside their intended permissions: bypassing checks by tampering with URLs or API "
               "requests, IDOR, missing checks on POST/PUT/DELETE, privilege elevation, JWT/cookie tampering, CORS "
               "misconfiguration, force browsing. Leads to unauthorized disclosure, modification or destruction.",
               "The app uses an unverified 'acct' parameter in an SQL call; the attacker changes it to open any "
               "user's account.", _PREV_ACCESS,
               "22 200 201 284 285 352 601 639 862 863 23 35 59 219 264 275 276 359 377 402 425 441 497 538 540 548 "
               "552 566 651 668 706 913 922 1275", _ACCESS_KW),
        _entry("A02:2021", "Cryptographic Failures", _W21 + "A02_2021-Cryptographic_Failures/",
               "Failures of (or missing) cryptography that expose sensitive data: clear-text transport, old or weak "
               "algorithms, default/weak/reused keys, unvalidated certificates, weak IVs or ECB mode, weak or unsalted "
               "password hashes, insufficient randomness.",
               "Passwords are stored as unsalted fast hashes; a file-upload flaw leaks the database and GPUs crack "
               "them.", _PREV_CRYPTO,
               "259 319 321 326 327 328 330 331 338 916 261 296 310 322 323 324 325 329 335 336 337 340 347 523 720 "
               "757 759 760 780 818", _CRYPTO_KW),
        _entry("A03:2021", "Injection", _W21 + "A03_2021-Injection/",
               "Untrusted data reaches an interpreter as part of a command or query: SQL, NoSQL, OS command, ORM, "
               "LDAP, EL/OGNL injection; cross-site scripting is included since 2021.",
               "A query is built as \"... WHERE custID='\" + id + \"'\"; the attacker sends ' OR '1'='1 and gets all "
               "accounts.", _PREV_INJECTION,
               "20 74 77 78 79 88 89 90 94 917 643 73 75 80 83 87 91 93 95 96 97 98 99 100 113 116 138 184 470 471 "
               "564 610 644 652", _INJECTION_KW),
        _entry("A04:2021", "Insecure Design", _W21 + "A04_2021-Insecure_Design/",
               "Missing or ineffective control design, as opposed to implementation bugs; calls for threat modeling, "
               "secure design patterns and reference architectures.",
               "A cinema's group booking allows 15 attendees without a deposit; attackers book 600 seats across all "
               "cinemas in a few requests.", _PREV_DESIGN,
               "209 256 269 311 312 434 501 522 602 799 840 841 73 183 213 235 257 266 280 313 316 419 430 444 451 "
               "472 525 539 579 598 642 646 650 653 656 657 807 927 1021 1173", _DESIGN_KW),
        _entry("A05:2021", "Security Misconfiguration", _W21 + "A05_2021-Security_Misconfiguration/",
               "Missing hardening or wrong permissions anywhere in the stack: unneeded features, default accounts, "
               "verbose errors and stack traces, insecure framework settings, missing security headers; XXE is "
               "included since 2021.",
               "Sample apps with an admin console and unchanged default credentials remain in production; the "
               "attacker logs in.", _PREV_MISCONFIG,
               "16 611 614 776 942 1004 260 315 526 756 2 11 13 15 520 537 541 547 1032 1174", _MISCONFIG_KW),
        _entry("A06:2021", "Vulnerable and Outdated Components", _W21 + "A06_2021-Vulnerable_and_Outdated_Components/",
               "Components (libraries, frameworks, OS, servers, runtimes) that are vulnerable, unsupported or out of "
               "date; unknown versions including transitive ones; no regular scanning or timely patching.",
               "Struts 2 RCE CVE-2017-5638 in an unpatched dependency is exploited for a major breach.",
               ["Remove unused dependencies and features.",
                "Inventory component versions continuously (e.g. OWASP Dependency-Check) and monitor CVE/NVD/OSV.",
                "Use official sources over secure links; prefer signed packages.",
                "Patch on a risk-based schedule; virtual-patch unmaintained components."],
               "1104 1035 937", _COMPONENT_KW),
        _entry("A07:2021", "Identification and Authentication Failures",
               _W21 + "A07_2021-Identification_and_Authentication_Failures/",
               "Weak identity confirmation, authentication or session management: credential stuffing and brute "
               "force allowed, weak/default passwords, weak recovery, plain or weakly hashed passwords, missing MFA, "
               "session ids in URLs, reused after login or not invalidated.",
               "Without credential-stuffing protection the login works as a password oracle for breached "
               "credentials.", _PREV_AUTH,
               "287 297 306 307 384 521 613 620 640 798 255 259 288 290 294 295 300 302 304 346 940 1216", _AUTH_KW),
        _entry("A08:2021", "Software and Data Integrity Failures",
               _W21 + "A08_2021-Software_and_Data_Integrity_Failures/",
               "Code and infrastructure that do not protect integrity: plugins or libraries from untrusted sources "
               "and CDNs, insecure CI/CD, auto-update without verification, insecure deserialization.",
               "Serialized Java user state ('rO0') passes through the client; the attacker swaps in a gadget chain "
               "and gets remote code execution.", _PREV_INTEGRITY,
               "502 494 829 345 353 426 565 784 830 915", _INTEGRITY_KW),
        _entry("A09:2021", "Security Logging and Monitoring Failures",
               _W21 + "A09_2021-Security_Logging_and_Monitoring_Failures/",
               "Auditable events not logged, unclear messages, logs not monitored or only local, no alerting or "
               "escalation, scans and pentests trigger no alerts; or logs leak to users.",
               "A health plan provider could not detect a breach of 3.5 million children's records for years; an "
               "outside party told it.", _PREV_LOGGING, "778 117 223 532", _LOGGING_KW),
        _entry("A10:2021", "Server-Side Request Forgery (SSRF)",
               _W21 + "A10_2021-Server-Side_Request_Forgery_%28SSRF%29/",
               "The application fetches a remote resource from a user-supplied URL without validation, so attackers "
               "make it send requests to unexpected destinations, even behind firewalls or VPNs.",
               "A URL-fetching feature is pointed at http://169.254.169.254/ to read cloud metadata credentials.",
               _PREV_SSRF, "918", _SSRF_KW),
    ]},
    "web2025": {"title": "OWASP Top 10:2025", "url": _W25, "entries": [
        _entry("A01:2025", "Broken Access Control", _W25 + "A01_2025-Broken_Access_Control/",
               "Users can act outside their intended permissions: no deny-by-default, tampering with URLs, state or "
               "API requests, IDOR, missing checks on POST/PUT/DELETE, privilege elevation, JWT/cookie tampering, "
               "CORS misconfiguration, force browsing. SSRF (CWE-918) is part of this category since 2025.",
               "All access control lives in front-end JavaScript; the attacker calls /app/admin_getappInfo directly "
               "with curl.", _PREV_ACCESS,
               "22 200 201 284 285 352 601 639 862 863 918 23 36 59 61 65 219 276 281 282 283 359 377 379 402 424 "
               "425 441 497 538 540 548 552 566 615 668 732 749 922 1275", _ACCESS_KW + _SSRF_KW),
        _entry("A02:2025", "Security Misconfiguration", _W25 + "A02_2025-Security_Misconfiguration/",
               "A system, application or cloud service is set up insecurely: missing hardening or cloud permissions, "
               "unneeded features, default accounts, verbose errors, insecure framework settings, missing security "
               "headers, backward compatibility over security.",
               "A cloud provider's storage sharing defaults to open to the Internet, exposing sensitive data.",
               _PREV_MISCONFIG + ["Use identity federation or short-lived credentials instead of static secrets "
                                  "in code, config or pipelines."],
               "16 611 614 776 942 1004 260 315 489 526 5 11 13 15 547 1174", _MISCONFIG_KW),
        _entry("A03:2025", "Software Supply Chain Failures", _W25 + "A03_2025-Software_Supply_Chain_Failures/",
               "Breakdowns or compromises in building, distributing or updating software: vulnerable, unsupported "
               "or untracked components (including transitive), untrusted sources, no change tracking, unhardened "
               "repositories, workstations and CI/CD, no separation of duty.",
               "The 2025 Shai-Hulud npm worm published malicious package versions whose post-install script stole "
               "tokens and spread itself.",
               ["Generate and manage an SBOM; track transitive dependencies; remove unused ones.",
                "Monitor CVE/NVD/OSV continuously with SCA tooling; patch on a risk-based schedule.",
                "Use official sources and signed packages; track changes to CI/CD, repos and registries.",
                "Harden repositories, developer workstations and CI/CD (MFA, least privilege, signed builds); use "
                "staged rollouts."],
               "1104 1395 1035 1357 1329 477 447", _SUPPLY_KW),
        _entry("A04:2025", "Cryptographic Failures", _W25 + "A04_2025-Cryptographic_Failures/",
               "Failures of (or missing) cryptography that expose sensitive data: clear-text transport, weak "
               "algorithms or modes, default/weak/reused or committed keys, unvalidated certificate chains, weak IVs, "
               "weak password hashing, insufficient randomness.",
               "A site does not enforce TLS; on public Wi-Fi the attacker downgrades to HTTP and steals the session "
               "cookie.", _PREV_CRYPTO + ["Keep the most sensitive keys in an HSM."],
               "319 321 326 327 328 330 338 347 916 261 296 320 322 323 324 325 329 331 332 334 335 336 337 340 342 "
               "523 757 759 760 780 1240 1241", _CRYPTO_KW),
        _entry("A05:2025", "Injection", _W25 + "A05_2025-Injection/",
               "Untrusted input reaches an interpreter (browser, database, shell) and is executed as commands: SQL, "
               "NoSQL, OS command, ORM, LDAP, EL/OGNL injection and XSS. LLM prompt injection is covered by LLM01.",
               "A query is built as \"... WHERE custID='\" + id + \"'\"; the attacker sends ' OR '1'='1 and gets all "
               "accounts.", _PREV_INJECTION,
               "20 74 77 78 79 88 89 90 94 917 76 80 83 86 91 93 95 96 97 98 99 103 104 112 113 114 115 116 129 159 "
               "470 493 500 564 610 643 644", _INJECTION_KW),
        _entry("A06:2025", "Insecure Design", _W25 + "A06_2025-Insecure_Design/",
               "Missing or ineffective control design rather than implementation bugs; needs requirements and "
               "resource management, secure design (threat modeling) and a secure development lifecycle.",
               "Password recovery relies on security questions, which more than one person can answer.", _PREV_DESIGN,
               "256 269 311 312 362 434 501 522 602 799 841 1021 73 183 266 286 313 316 382 419 436 444 451 454 472 "
               "525 539 598 628 642 646 653 656 657 676 693 807 1022 1125", _DESIGN_KW),
        _entry("A07:2025", "Authentication Failures", _W25 + "A07_2025-Authentication_Failures/",
               "The system can be tricked into accepting an invalid user: credential stuffing and password spraying, "
               "brute force, default or breached passwords, weak recovery, missing MFA, exposed or non-invalidated "
               "session identifiers.",
               "Attackers stuff breached credentials with predictable increments ('Winter2025' -> 'Winter2026').",
               _PREV_AUTH,
               "287 295 297 306 307 384 521 613 640 798 1392 258 259 288 289 290 291 293 294 298 299 300 302 303 304 "
               "305 308 309 346 350 620 940 941 1390 1391 1393", _AUTH_KW),
        _entry("A08:2025", "Software or Data Integrity Failures", _W25 + "A08_2025-Software_or_Data_Integrity_Failures/",
               "Code and infrastructure that treat untrusted code or data as trusted: plugins and libraries from "
               "untrusted sources or CDNs, insecure CI/CD, unverified auto-updates, insecure deserialization.",
               "support.myCompany.com is a CNAME to a support provider, so authentication cookies go to a third "
               "party that can be compromised.", _PREV_INTEGRITY,
               "502 494 829 345 353 426 565 915 506 509 784 830 926 427", _INTEGRITY_KW),
        _entry("A09:2025", "Security Logging and Alerting Failures",
               _W25 + "A09_2025-Security_Logging_and_Alerting_Failures/",
               "Without logging, monitoring and alerting, attacks go undetected: unlogged auditable events, unclear "
               "messages, unprotected or local-only logs, no alert thresholds or escalation, DAST scans trigger "
               "nothing.",
               "A health plan provider could not detect a breach of 3.5 million children's records for years; an "
               "outside party told it.", _PREV_LOGGING, "778 117 221 223 532", _LOGGING_KW),
        _entry("A10:2025", "Mishandling of Exceptional Conditions",
               _W25 + "A10_2025-Mishandling_of_Exceptional_Conditions/",
               "Programs fail to prevent, detect and respond to unusual conditions, causing crashes, logic errors, "
               "failing open, sensitive error messages, unchecked return values, NULL dereferences or resource "
               "leaks (new in 2025).",
               "Upload errors are caught but resources are never released; repeated failures exhaust them (DoS).",
               ["Catch errors where they occur and handle them meaningfully; fail closed.",
                "Roll back whole transactions on error.",
                "Add rate limits, quotas and throttling; validate input strictly.",
                "Centralize error handling, logging, monitoring and a global exception handler."],
               "209 248 252 280 390 391 476 636 703 754 755 215 234 235 274 369 394 396 397 460 478 484 550 756",
               ["exception", "exceptional condition", "error handling", "unhandled exception", "uncaught exception",
                "fail open", "fails open", "stack trace", "error message", "null pointer", "unchecked return value",
                "crash", "resource leak", "rollback", "transaction", "divide by zero", "panic",
                "swallowed exception", "edge case"]),
    ]},
    "api2023": {"title": "OWASP API Security Top 10:2023", "url": _API, "entries": [
        _entry("API1:2023", "Broken Object Level Authorization", _API + "0xa1-broken-object-level-authorization/",
               "Endpoints take object ids from the client; every access must check the caller may act on that "
               "object (BOLA/IDOR).",
               "Replacing {shopName} in /shops/{shopName}/revenue_data.json reveals other stores' sales.",
               ["Authorize each object access from user policies and hierarchy.",
                "Check in every function that uses a client-supplied id.", "Prefer unpredictable GUIDs as ids.",
                "Test the authorization mechanism."], "639 285",
               ["bola", "idor", "object level authorization", "insecure direct object reference", "object id",
                "user id", "another user", "other users", "other customers", "someone else", "enumerate ids", "horizontal privilege escalation", "authorization"]),
        _entry("API2:2023", "Broken Authentication", _API + "0xa2-broken-authentication/",
               "Flawed authentication lets attackers assume identities: credential stuffing, brute force without "
               "lockout, weak passwords, secrets in URLs, unsigned or unverified JWTs (alg 'none', no expiry check), "
               "weak password storage or keys.",
               "GraphQL query batching sends thousands of login attempts in one request, bypassing rate limits.",
               ["Use standard authentication, token and password storage; don't reinvent it.",
                "Protect recovery endpoints like login (rate limit, lockout); require re-authentication for "
                "sensitive operations.", "Use MFA; validate JWT signature and expiry.",
                "Don't use API keys for user authentication."], "307 204",
               ["authentication", "broken authentication", "login", "brute force", "credential stuffing", "jwt",
                "alg none", "unsigned token", "token validation", "api key", "lockout", "graphql batching"]),
        _entry("API3:2023", "Broken Object Property Level Authorization",
               _API + "0xa3-broken-object-property-level-authorization/",
               "Excessive data exposure plus mass assignment: the API does not check which object properties the "
               "caller may read or write.",
               "A host adds \"total_stay_price\": \"$1,000,000\" to a booking-approval request and the API saves it.",
               ["Return only properties the caller may see; avoid generic to_json().",
                "Do not bind client input to internal objects automatically; allow-list writable fields.",
                "Validate response schemas; keep returned data minimal."], "915 213",
               ["mass assignment", "excessive data exposure", "object property", "property level", "overposting",
                "autobinding", "sensitive field", "full object", "isadmin"]),
        _entry("API4:2023", "Unrestricted Resource Consumption", _API + "0xa4-unrestricted-resource-consumption/",
               "No limits on CPU, memory, bandwidth, upload size, records per page, batch size or paid third-party "
               "calls (SMS, email), causing denial of service or high bills.",
               "Scripted forgot-password calls each send a paid SMS, costing tens of thousands of dollars.",
               ["Limit memory, CPU, file descriptors and processes (containers/serverless).",
                "Cap parameter, payload, upload and page sizes; rate limit clients and sensitive operations.",
                "Set spending limits and billing alerts for third-party providers."], "770 400 799",
               ["rate limit", "rate limiting", "no rate limit", "throttling", "denial of service", "dos",
                "resource exhaustion", "resource consumption", "pagination", "page size", "large upload", "batch",
                "sms", "billing", "quota", "timeout"]),
        _entry("API5:2023", "Broken Function Level Authorization", _API + "0xa5-broken-function-level-authorization/",
               "Unclear separation between regular and administrative functions lets callers invoke endpoints they "
               "should not, e.g. admin APIs or other HTTP methods.",
               "Changing GET /api/invites/{guid} to POST /api/invites/new with role 'admin' creates admin accounts.",
               ["Use one consistent authorization module for all business functions.",
                "Deny by default; grant each function to explicit roles.",
                "Make admin controllers check the caller's role."], "285",
               ["function level authorization", "admin endpoint", "administrative function", "role",
                "vertical privilege escalation", "http method", "missing authorization", "admin api"]),
        _entry("API6:2023", "Unrestricted Access to Sensitive Business Flows",
               _API + "0xa6-unrestricted-access-to-sensitive-business-flows/",
               "A business flow (buying, posting, sign-up) is exposed without compensating for harm from excessive "
               "automated use; often not an implementation bug.",
               "Scalper bots buy most of a limited console release and resell it.",
               ["Identify flows that harm the business when automated.",
                "Use device fingerprinting, human detection (captcha) and non-human pattern detection.",
                "Block Tor exit nodes and known proxies where appropriate."], "",
               ["business flow", "automation", "bot", "scalping", "scalper", "spam", "mass account creation",
                "referral abuse", "ticket", "captcha", "abuse"]),
        _entry("API7:2023", "Server Side Request Forgery", _API + "0xa7-server-side-request-forgery/",
               "The API fetches a remote resource from a user-supplied URI without validation (webhooks, URL "
               "imports, previews, SSO), reaching internal systems.",
               "A profile-picture-from-URL feature is used to port-scan localhost and the internal network.",
               _PREV_SSRF, "918", _SSRF_KW),
        _entry("API8:2023", "Security Misconfiguration", _API + "0xa8-security-misconfiguration/",
               "Misconfigured API stack: missing hardening or patches, unneeded features or verbs, inconsistent "
               "request processing (smuggling), no TLS, missing security or cache headers, bad CORS, stack traces "
               "in errors.",
               "Private messages lack Cache-Control headers, so they stay readable in a shared browser cache.",
               ["Harden repeatably and review configuration across the whole stack.",
                "Use TLS for all API traffic, including internal.",
                "Restrict HTTP verbs, set CORS and security headers.",
                "Define response schemas, including errors, so stack traces never leak."],
               "16 942 209 319 444 388 2",
               ["misconfiguration", "configuration", "cors", "security headers", "cache-control", "tls", "https",
                "stack trace", "verbose error", "request smuggling", "http verbs", "debug", "hardening"]),
        _entry("API9:2023", "Improper Inventory Management", _API + "0xa9-improper-inventory-management/",
               "Unknown or undocumented hosts and API versions (old, beta, debug, shadow APIs) and undocumented data "
               "flows to third parties stay exposed and unpatched.",
               "A beta API host lacks the production rate limit, so the 6-digit reset token is brute forced there.",
               ["Inventory all API hosts, versions and environments, and integrated services' data flows.",
                "Generate documentation in CI/CD; restrict it to authorized users.",
                "Protect every exposed version; retire old ones; keep production data out of non-production."],
               "1059",
               ["inventory", "shadow api", "zombie api", "old api version", "deprecated version", "beta", "staging",
                "undocumented endpoint", "documentation", "api version", "legacy endpoint"]),
        _entry("API10:2023", "Unsafe Consumption of APIs", _API + "0xaa-unsafe-consumption-of-apis/",
               "Data from third-party APIs is trusted more than user input: unencrypted channels, no validation, "
               "blindly followed redirects, no limits or timeouts on responses.",
               "An attacker stores an SQL payload in a third-party address service; the API pulls and executes it.",
               ["Assess providers' API security; use TLS for all integrations.",
                "Validate and sanitize data from integrated APIs.",
                "Allow-list redirect targets; set timeouts and resource limits."], "20 200 319",
               ["third-party api", "third party api", "external api", "integration", "upstream", "partner api",
                "follow redirect", "consume api"]),
    ]},
    "llm2025": {"title": "OWASP Top 10 for LLM Applications 2025", "url": "https://genai.owasp.org/llm-top-10/",
                "entries": [
        _entry("LLM01:2025", "Prompt Injection", _LLM + "llm01-prompt-injection/",
               "User prompts or external content (web pages, files, tool output) alter the model's behavior: "
               "direct and indirect injection, jailbreaks, leading to data disclosure or unauthorized actions.",
               "Hidden instructions in a web page make the summarizing assistant exfiltrate the chat via an image "
               "link.",
               ["Constrain model behavior; define and validate output formats in code.",
                "Filter input and output; segregate and mark untrusted content.",
                "Least privilege for tools; human approval for high-risk actions; adversarial testing."],
               "1427 74",
               ["prompt injection", "indirect prompt injection", "jailbreak", "ignore previous instructions",
                "hidden instructions", "malicious prompt", "llm", "chatbot", "agent"]),
        _entry("LLM02:2025", "Sensitive Information Disclosure", _LLM + "llm022025-sensitive-information-disclosure/",
               "The model reveals PII, credentials, confidential business data or model details from training data, "
               "context or connected systems.",
               "A user receives another user's personal data because sanitization was inadequate.",
               ["Sanitize and mask data before training or retrieval.", "Strict access control on data sources.",
                "Differential privacy, redaction; clear data retention policies."], "200 359",
               ["sensitive information", "pii", "personal data", "data leak", "training data", "memorization",
                "confidential", "privacy", "llm"]),
        _entry("LLM03:2025", "Supply Chain", _LLM + "llm032025-supply-chain/",
               "Third-party models, datasets, LoRA adapters, model hubs and packages can be vulnerable, tampered "
               "with or poisoned; weak provenance and licensing.",
               "A backdoored pickle-serialized model on a public hub runs code when the application loads it.",
               ["Vet suppliers and models; red-team third-party models.",
                "Keep an AI/ML BOM; verify signatures and hashes; prefer safe formats (safetensors).",
                "Scan and patch vulnerable components."], "1395 1104 494 502 829",
               ["model supply chain", "pretrained model", "pre-trained model", "hugging face", "model hub", "lora",
                "adapter", "malicious model", "pickle model", "safetensors", "supply chain", "llm"]),
        _entry("LLM04:2025", "Data and Model Poisoning", _LLM + "llm042025-data-and-model-poisoning/",
               "Pre-training, fine-tuning or embedding data is manipulated to add backdoors, vulnerabilities or "
               "bias.",
               "Planted documents in scraped training data make the model obey a hidden trigger phrase.",
               ["Track data provenance (ML-BOM); vet data vendors.", "Sandbox unverified data; detect anomalies.",
                "Version datasets; red-team; validate outputs against trusted sources."], "345 506",
               ["data poisoning", "model poisoning", "training data poisoning", "poisoned dataset", "backdoor",
                "sleeper agent", "trigger phrase", "bias", "fine-tuning data", "llm"]),
        _entry("LLM05:2025", "Improper Output Handling", _LLM + "llm052025-improper-output-handling/",
               "Model output goes to downstream components without validation or encoding, enabling XSS, SQL "
               "injection, SSRF or code execution.",
               "LLM-generated HTML is rendered unescaped and runs an injected script (XSS).",
               ["Treat the model as an untrusted user: validate its output.",
                "Encode output for its context; use parameterized queries.",
                "Apply a strict CSP; log and monitor outputs."], "1426 79 89 94",
               ["llm output", "model output", "generated code", "generated sql", "output handling",
                "unsanitized output", "render markdown", "llm"]),
        _entry("LLM06:2025", "Excessive Agency", _LLM + "llm062025-excessive-agency/",
               "An LLM agent has excessive functionality, permissions or autonomy, so manipulated or wrong output "
               "triggers damaging actions.",
               "An indirect prompt injection in an email makes the mail assistant forward the inbox to the "
               "attacker.",
               ["Minimize tools and the functions they expose; avoid open-ended tools.",
                "Least privilege in downstream systems; act in the user's security context.",
                "Human approval for high-impact actions; authorize outside the LLM."], "250 269 862",
               ["excessive agency", "agent", "agentic", "tool use", "function calling", "plugin", "extension",
                "autonomous", "human approval", "human in the loop", "llm"]),
        _entry("LLM07:2025", "System Prompt Leakage", _LLM + "llm072025-system-prompt-leakage/",
               "System prompts may contain secrets or internal rules; the risk is relying on them for security or "
               "storing credentials in them.",
               "A system prompt holds a tool's credentials; prompt injection extracts and reuses them.",
               ["Keep secrets and roles out of system prompts.",
                "Enforce controls and authorization outside the LLM; add external guardrails."], "200 798",
               ["system prompt", "system prompt leakage", "prompt leak", "reveal instructions",
                "secrets in prompt", "credentials in prompt", "prompt extraction", "llm"]),
        _entry("LLM08:2025", "Vector and Embedding Weaknesses", _LLM + "llm082025-vector-and-embedding-weaknesses/",
               "Weaknesses in generating, storing or retrieving embeddings in RAG: cross-tenant leakage, access "
               "control gaps, embedding inversion, knowledge-base poisoning.",
               "White-on-white text in a resume tells the RAG screening assistant to recommend the candidate.",
               ["Permission-aware vector stores partitioned per tenant.", "Validate and audit knowledge sources.",
                "Log retrieval activity immutably."], "284 359 668",
               ["vector database", "vector store", "embedding", "rag", "retrieval augmented generation",
                "knowledge base", "cross-tenant", "embedding inversion", "llm"]),
        _entry("LLM09:2025", "Misinformation", _LLM + "llm092025-misinformation/",
               "Credible-looking false output (hallucination, bias) and over-reliance on it cause security, legal "
               "and reputational harm, e.g. hallucinated packages or insecure code.",
               "An assistant suggests a non-existent package; attackers register it with malware (slopsquatting).",
               ["Ground answers with RAG over verified sources.", "Cross-check with trusted sources and humans.",
                "Validate high-stakes outputs automatically; tell users the limits."], "1426",
               ["misinformation", "hallucination", "hallucinated", "hallucinated package", "slopsquatting",
                "overreliance", "over-reliance", "false information", "inaccurate output", "llm"]),
        _entry("LLM10:2025", "Unbounded Consumption", _LLM + "llm102025-unbounded-consumption/",
               "Excessive, uncontrolled inference causes denial of service, denial of wallet, degraded service, or "
               "model extraction through the API.",
               "Floods of maximum-length prompts exhaust capacity and run up the bill.",
               ["Validate and cap input size; rate limit and set quotas.",
                "Set timeouts and throttling; monitor resource use.",
                "Limit logprob exposure; watermark and protect models."], "400 770 799",
               ["unbounded consumption", "denial of wallet", "token cost", "rate limit", "quota", "model extraction",
                "model theft", "long input", "denial of service", "dos", "llm"]),
    ]},
}

_LIST_ALIASES = {"2021": "web2021", "web2021": "web2021", "top10-2021": "web2021", "top102021": "web2021",
                 "2025": "web2025", "web2025": "web2025", "top10-2025": "web2025", "top102025": "web2025",
                 "web": "web2025", "top10": "web2025", "api": "api2023", "api2023": "api2023", "api-2023": "api2023",
                 "llm": "llm2025", "llm2025": "llm2025", "genai": "llm2025", "llm-2025": "llm2025", "all": "all"}
_SEE_ALSO = {"A01:2021": "A01:2025", "A02:2021": "A04:2025", "A03:2021": "A05:2025", "A04:2021": "A06:2025",
             "A05:2021": "A02:2025", "A06:2021": "A03:2025", "A07:2021": "A07:2025", "A08:2021": "A08:2025",
             "A09:2021": "A09:2025", "A10:2021": "A01:2025"}
_SEE_ALSO.update({v: k for k, v in _SEE_ALSO.items() if k != "A10:2021"})
_BY_ID = {e["id"]: (key, e) for key, lst in _OWASP.items() for e in lst["entries"]}


def owasp_for_cwe(cwe: int) -> List[str]:
    """OWASP categories (web 2021/2025 and API 2023) whose official mapping lists this CWE."""
    return [f"{e['id']} {e['name']}" for key in ("web2021", "web2025", "api2023")
            for e in _OWASP[key]["entries"] if cwe in e["cwes"]]


def _normalize_owasp_id(raw: str) -> List[str]:
    text = re.sub(r"[\s_-]+", "", str(raw or "").upper())
    m = re.fullmatch(r"(API|LLM|A)(\d{1,2})(?::?(20\d\d))?", text)
    if not m:
        return []
    prefix, number, year = m.group(1), int(m.group(2)), m.group(3)
    if prefix == "API":
        return [f"API{number}:{year or 2023}"]
    if prefix == "LLM":
        return [f"LLM{number:02d}:{year or 2025}"]
    return [f"A{number:02d}:{y}" for y in ([year] if year else ["2021", "2025"])]


def _summary(key: str, entry: Dict[str, Any], **extra: Any) -> Dict[str, Any]:
    return {"id": entry["id"], "name": entry["name"], "list": _OWASP[key]["title"], **extra,
            "cwes": [f"CWE-{c}" for c in entry["cwes"][:8]], "url": entry["url"]}


def _full(key: str, entry: Dict[str, Any]) -> Dict[str, Any]:
    result = {"id": entry["id"], "name": entry["name"], "list": _OWASP[key]["title"],
              "description": entry["description"], "example_attack_scenario": entry["example"],
              "prevention": entry["prevention"], "mapped_cwes": [f"CWE-{c}" for c in entry["cwes"][:12]],
              "mapped_cwe_count": len(entry["cwes"]), "url": entry["url"]}
    if key == "llm2025":
        result["cwe_note"] = "Indicative: the LLM Top 10 publishes no official CWE mapping."
    if entry["id"] in _SEE_ALSO:
        other = _BY_ID[_SEE_ALSO[entry["id"]]][1]
        result["see_also"] = f"{other['id']} {other['name']}"
    return result


class OWASP_Top10_Tool(BaseTool):
    tool_category = "Security"
    load_with_all = False

    def __init__(self) -> None:
        super().__init__(
            tool_name="OWASP_Top10_Tool",
            tool_description="Offline reference of the OWASP Top 10 2021 and 2025 (web), API Security Top 10 2023 "
                             "and Top 10 for LLM Applications 2025: description, example attack, prevention and "
                             "mapped CWEs for each category. Gets a category by id, lists a list, searches by keyword "
                             "or CWE id, and classifies a finding description into the most likely categories. For "
                             "CWE details use CWE_Lookup_Tool.",
            tool_version="1.0.0",
            input_types={
                "action": "str - 'get', 'list', 'search' or 'classify' (inferred from the other arguments if "
                          "omitted).",
                "id": "str - Category id, e.g. 'A03:2021', 'A01:2025', 'API1:2023', 'LLM01'. A bare 'A03' returns "
                      "both web editions.",
                "list_name": "str - 'web2021', 'web2025' (default for list), 'api2023', 'llm2025' or 'all'; also "
                             "restricts search/classify.",
                "query": "str - For search: keywords ('deserialization') or a CWE id ('CWE-89').",
                "text": "str - For classify: a finding description, e.g. 'user id in URL lets me read other "
                        "users' invoices'.",
                "limit": "int - Maximum results for search/classify (default 5, at most 15).",
            },
            output_type="dict - get: {'entries': [{'id', 'name', 'description', 'example_attack_scenario', "
                        "'prevention', 'mapped_cwes', 'url'}]}; list: {'entries': [{'id', 'name', 'cwes'}]}; "
                        "search/classify: {'matches': [{'id', 'name', 'list', 'score', 'matched_keywords', ...}], "
                        "'best_per_list': {...}}; {'error': ...} on failure.",
            demo_commands=[
                {"command": 'execution = tool.execute(id="A03:2021")', "description": "Injection (2021)."},
                {"command": 'execution = tool.execute(action="list", list_name="api2023")',
                 "description": "List the API Security Top 10."},
                {"command": 'execution = tool.execute(action="search", query="CWE-918")',
                 "description": "Which categories map SSRF."},
                {"command": 'execution = tool.execute(action="classify", text="Changing the order id in '
                            '/api/orders/1234 shows other customers\' orders")',
                 "description": "Map a pentest finding to OWASP categories."},
            ],
            user_metadata={
                "limitation": "Texts are condensed from owasp.org; classify is keyword scoring, not judgment, so "
                              "check the top matches. LLM-list CWE mappings are indicative.",
                "best_practice": "Classify with a concrete description (component, input, effect); cite both "
                                 "the 2021 and 2025 ids for web findings.",
            },
        )

    def execute(self, action: str = "", id: str = "", list_name: str = "", query: str = "", text: str = "",
                limit: int = 5) -> Dict[str, Any]:
        action = str(action or "").strip().lower()
        if not action:
            action = "get" if id else "classify" if text else "search" if query else "list"
        lists_raw = str(list_name or "").strip().lower().replace(" ", "")
        key = _LIST_ALIASES.get(lists_raw) if lists_raw else None
        if lists_raw and not key:
            return error_result(f"Unknown list_name '{list_name}'. Use web2021, web2025, api2023, llm2025 or all.")
        limit = _bounded(limit, 5, 1, 15)
        keys = list(_OWASP) if key in (None, "all") else [key]
        if action == "get":
            wanted = _normalize_owasp_id(id)
            found = [_BY_ID[w] for w in wanted if w in _BY_ID and (key in (None, "all") or _BY_ID[w][0] == key)]
            if not found:
                return error_result(f"Unknown category id '{id}'. Use e.g. A01:2025, A03:2021, API1:2023, LLM01.")
            return {"entries": [_full(k, e) for k, e in found], "source": "OWASP (embedded reference)"}
        if action == "list":
            keys = ["web2025"] if key is None else keys
            return {"lists": [{"list": _OWASP[k]["title"], "url": _OWASP[k]["url"],
                               "entries": [{"id": e["id"], "name": e["name"],
                                            "cwes": [f"CWE-{c}" for c in e["cwes"][:5]]} for e in
                                           _OWASP[k]["entries"]]} for k in keys], "source": "OWASP"}
        if action not in ("search", "classify"):
            return error_result("action must be get, list, search or classify.")
        words = str((text if action == "classify" else query) or text or query or "").strip()[:4000]
        if not words:
            return error_result("Give query= for search or text= (a finding description) for classify.")
        cwes = set(_cwe_ids(words, 10)) if re.search(r"(?i)cwe[-_ ]?\d", words) else set()
        tokens = _tokens(words)
        matches = []
        for k in keys:
            for entry in _OWASP[k]["entries"]:
                score, matched = _score(tokens, entry["keywords"], entry["name"])
                hit_cwes = [c for c in entry["cwes"] if c in cwes]
                score += sum(6 if entry["cwes"].index(c) < 10 else 4 for c in hit_cwes)
                if score > 0:
                    matches.append(_summary(k, entry, score=round(score, 1), matched_keywords=matched,
                                            **({"matched_cwes": [f"CWE-{c}" for c in hit_cwes]} if hit_cwes else {})))
        if not matches:
            return error_result("No OWASP category matched. Describe the weakness with security terms (e.g. "
                                "'SQL injection', 'missing authorization'), or give a CWE id.", query=words[:200])
        matches.sort(key=lambda m: -m["score"])
        best: Dict[str, str] = {}
        for m in matches:
            best.setdefault(m["list"], f"{m['id']} {m['name']}")
        result = {"action": action, "matches": matches[:limit], "best_per_list": best, "source": "OWASP"}
        if action == "classify":
            result["note"] = "Keyword scoring; confirm the category against the description (action='get')."
        return result


# --------------------------------------------------------------------------- #
# GitHub Advisory Database (OSV fallback)
# --------------------------------------------------------------------------- #
GITHUB_ADVISORIES = "https://api.github.com/advisories"
OSV_API = "https://api.osv.dev/v1"
_ECOSYSTEMS = {"npm": "npm", "pip": "PyPI", "maven": "Maven", "nuget": "NuGet", "go": "Go", "rubygems": "RubyGems",
               "composer": "Packagist", "rust": "crates.io", "erlang": "Hex", "actions": "GitHub Actions",
               "pub": "Pub", "swift": "SwiftURL"}
_ECO_ALIASES = {"pypi": "pip", "python": "pip", "node": "npm", "javascript": "npm", "js": "npm", "java": "maven",
                "dotnet": "nuget", ".net": "nuget", "golang": "go", "ruby": "rubygems", "gem": "rubygems",
                "php": "composer", "packagist": "composer", "cargo": "rust", "crates.io": "rust", "crates": "rust",
                "hex": "erlang", "elixir": "erlang", "dart": "pub", "flutter": "pub", "github actions": "actions"}
_SEVERITIES = {"low", "medium", "high", "critical", "unknown"}
_GHSA = re.compile(r"GHSA(-[23456789cfghjmpqrvwx]{4}){3}", re.I)
_CVE = re.compile(r"CVE-\d{4}-\d{4,7}", re.I)


def _github_headers() -> Dict[str, str]:
    headers = {"Accept": "application/vnd.github+json", "X-GitHub-Api-Version": "2022-11-28"}
    token = os.getenv("GITHUB_TOKEN") or os.getenv("GH_TOKEN")
    if token:
        headers["Authorization"] = f"Bearer {token.strip()}"
    return headers


def _format_github(adv: Dict[str, Any], detailed: bool) -> Dict[str, Any]:
    cvss = {}
    for version, data in ((adv.get("cvss_severities") or {}).items()):
        if isinstance(data, dict) and data.get("score"):
            cvss[version] = {"score": data.get("score"), "vector": data.get("vector_string")}
    if not cvss and (adv.get("cvss") or {}).get("score"):
        cvss["cvss"] = {"score": adv["cvss"]["score"], "vector": adv["cvss"].get("vector_string")}
    affected = []
    for v in (adv.get("vulnerabilities") or [])[:8]:
        patched = v.get("first_patched_version")
        if isinstance(patched, dict):
            patched = patched.get("identifier")
        package = v.get("package") or {}
        affected.append({"ecosystem": package.get("ecosystem"), "package": package.get("name"),
                         "vulnerable_range": v.get("vulnerable_version_range"), "first_patched": patched})
    epss = (adv.get("epss") or [{}])[0] if isinstance(adv.get("epss"), list) else adv.get("epss") or {}
    result = {
        "ghsa_id": adv.get("ghsa_id"), "cve_id": adv.get("cve_id"), "summary": adv.get("summary"),
        "severity": adv.get("severity"), "cvss": cvss or None,
        "cwes": [f"{c.get('cwe_id')} {c.get('name', '')}".strip() for c in (adv.get("cwes") or [])[:5]],
        "epss_percentage": epss.get("percentage") if isinstance(epss, dict) else None,
        "affected": affected, "published": adv.get("published_at"), "updated": adv.get("updated_at"),
        "withdrawn": adv.get("withdrawn_at"), "type": adv.get("type"),
        "url": adv.get("html_url") or (f"https://github.com/advisories/{adv['ghsa_id']}" if adv.get("ghsa_id") else None),
    }
    if detailed:
        result["description"] = clip(adv.get("description"), 1500)
        result["references"] = (adv.get("references") or [])[:5]
    return {k: v for k, v in result.items() if v not in (None, "", [])}


def _osv_range(events: List[Dict[str, str]]) -> str:
    intervals: List[List[str]] = []
    for event in events:
        if event.get("introduced"):
            intervals.append([] if event["introduced"] == "0" else [f">= {event['introduced']}"])
        elif event.get("fixed") or event.get("last_affected"):
            bound = f"< {event['fixed']}" if event.get("fixed") else f"<= {event['last_affected']}"
            (intervals[-1] if intervals else intervals.append([]) or intervals[-1]).append(bound)
    return "; ".join(", ".join(i) or "all versions" for i in intervals) or "all versions"


def _format_osv(vuln: Dict[str, Any], detailed: bool) -> Dict[str, Any]:
    affected = []
    for a in (vuln.get("affected") or [])[:8]:
        package = a.get("package") or {}
        for r in a.get("ranges") or []:
            if r.get("type") == "GIT" and package:
                continue
            fixed = [e["fixed"] for e in r.get("events", []) if e.get("fixed")]
            item = {"ecosystem": package.get("ecosystem"), "package": package.get("name"),
                    "vulnerable_range": _osv_range(r.get("events", [])), "first_patched": fixed[0] if fixed else None}
            if r.get("type") == "GIT":
                item = {"repo": r.get("repo"), "range_type": "git commits"}
            affected.append({k: v for k, v in item.items() if v})
    specific = vuln.get("database_specific") or {}
    aliases = vuln.get("aliases") or []
    vid = vuln.get("id", "")
    result = {
        "id": vid, "ghsa_id": vid if vid.startswith("GHSA") else next((a for a in aliases if a.startswith("GHSA")),
                                                                         None),
        "cve_id": vid if vid.startswith("CVE") else next((a for a in aliases if a.startswith("CVE")), None),
        "summary": vuln.get("summary") or clip(vuln.get("details"), 200),
        "severity": (specific.get("severity") or "").lower() or None,
        "cvss_vectors": [s.get("score") for s in vuln.get("severity") or [] if s.get("score")],
        "cwes": specific.get("cwe_ids"), "affected": affected[:8], "published": vuln.get("published"),
        "modified": vuln.get("modified"), "withdrawn": vuln.get("withdrawn"),
        "url": f"https://osv.dev/vulnerability/{vid}",
    }
    if detailed:
        result["description"] = clip(vuln.get("details"), 1500)
    return {k: v for k, v in result.items() if v not in (None, "", [])}


class Security_Advisory_Search_Tool(BaseTool):
    tool_category = "Security"
    load_with_all = False

    def __init__(self) -> None:
        super().__init__(
            tool_name="Security_Advisory_Search_Tool",
            tool_description="Searches the GitHub Advisory Database (reviewed security advisories for open-source "
                             "packages) by GHSA id, CVE id, package (optionally at a version), ecosystem, severity, "
                             "CWE or publication date. Returns GHSA/CVE ids, summary, severity, CVSS, CWEs, affected "
                             "packages with vulnerable ranges and first patched versions, and links; falls back to "
                             "OSV.dev when GitHub fails. For weakness classes use CWE_Lookup_Tool.",
            tool_version="1.0.0",
            input_types={
                "query": "str - A GHSA id, CVE id or 'package@version' (e.g. 'lodash@4.17.20'); sorted into the "
                         "fields below.",
                "ghsa_id": "str - e.g. 'GHSA-35jh-r3h4-6jhm'.",
                "cve_id": "str - e.g. 'CVE-2021-44228'.",
                "ecosystem": "str - npm, pip, maven, nuget, go, rubygems, composer, rust, erlang, actions, pub, "
                             "swift (aliases like 'pypi' or 'cargo' work).",
                "affects": "str - Package, optionally with version: 'lodash' or 'lodash@4.17.20'.",
                "severity": "str - low, medium (or moderate), high, critical.",
                "cwes": "str - CWE ids, e.g. '79,89'.",
                "published": "str - Date or range, e.g. '>=2024-01-01' or '2024-01-01..2024-06-30'.",
                "sort": "str - 'published' (default), 'updated', 'epss_percentage'.",
                "per_page": "int - Results (default 5, at most 20).",
            },
            output_type="dict - {'advisories': [{'ghsa_id', 'cve_id', 'summary', 'severity', 'cvss', 'cwes', "
                        "'affected': [{'package', 'vulnerable_range', 'first_patched'}], 'published', 'url'}], "
                        "'count', 'source'}; {'error': ...} on failure.",
            demo_commands=[
                {"command": 'execution = tool.execute(query="CVE-2021-44228")', "description": "Log4Shell advisory."},
                {"command": 'execution = tool.execute(affects="lodash@4.17.20", ecosystem="npm")',
                 "description": "Advisories affecting an installed version."},
                {"command": 'execution = tool.execute(ecosystem="pip", severity="critical", '
                            'published=">=2025-01-01", per_page=10)',
                 "description": "Recent critical Python advisories."},
            ],
            user_metadata={
                "limitation": "Unauthenticated GitHub allows 60 requests/hour per IP (GITHUB_TOKEN raises it). The "
                              "API has no free-text search; filter by package, ecosystem, CWE, severity or date. "
                              "One page of results only. The OSV fallback has no CVSS scores (vectors only).",
                "best_practice": "Give ecosystem together with affects; use the first_patched versions to pick an "
                                 "upgrade target.",
            },
        )

    def execute(self, query: str = "", ghsa_id: str = "", cve_id: str = "", ecosystem: str = "", affects: str = "",
                severity: str = "", cwes: str = "", published: str = "", sort: str = "published",
                per_page: int = 5) -> Dict[str, Any]:
        query = str(query or "").strip()[:200]
        ghsa = (_GHSA.search(str(ghsa_id or "")) or _GHSA.search(query))
        cve = (_CVE.search(str(cve_id or "")) or _CVE.search(query))
        affects = str(affects or "").strip()[:200]
        if query and not ghsa and not cve and not affects:
            m = re.fullmatch(r"(\S+?)(?:@|\s+)(v?\d[\w.+-]*)", query)
            affects = f"{m.group(1)}@{m.group(2)}" if m else query
        params: Dict[str, Any] = {"per_page": _bounded(per_page, 5, 1, 20)}
        if ghsa:
            params["ghsa_id"] = "GHSA" + ghsa.group(0)[4:].lower()
        if cve:
            params["cve_id"] = cve.group(0).upper()
        eco = str(ecosystem or "").strip().lower()
        if eco:
            eco = _ECO_ALIASES.get(eco, eco)
            if eco not in _ECOSYSTEMS:
                return error_result(f"Unknown ecosystem '{ecosystem}'. Use one of: {', '.join(_ECOSYSTEMS)}.")
            params["ecosystem"] = eco
        if affects:
            params["affects"] = affects
        sev = str(severity or "").strip().lower().replace("moderate", "medium")
        if sev:
            if sev not in _SEVERITIES:
                return error_result("severity must be low, medium, high or critical.")
            params["severity"] = sev
        cwe_list = _cwe_ids(cwes, 10)
        if cwe_list:
            params["cwes"] = ",".join(str(c) for c in cwe_list)
        published = str(published or "").strip().replace(" ", "")
        if published:
            if not re.fullmatch(r"[<>]?=?\d{4}-\d{2}-\d{2}(\.\.\d{4}-\d{2}-\d{2})?", published):
                return error_result("published must be a date or range like '>=2024-01-01' or "
                                    "'2024-01-01..2024-06-30'.")
            params["published"] = published
        sort = str(sort or "published").strip().lower()
        if sort not in ("published", "updated", "epss_percentage", "epss_percentile"):
            sort = "published"
        params["sort"] = sort
        if len(params) == 2:
            return error_result("Give a GHSA or CVE id, a package (affects='lodash@4.17.20'), or filters such as "
                                "ecosystem and severity.")
        id_lookup = bool(ghsa or cve)
        try:
            data = http_get(GITHUB_ADVISORIES, params=params, headers=_github_headers(), cache_ttl=900)
            if not isinstance(data, list):
                raise ToolError("api.github.com returned an unexpected answer.")
        except ToolError as exc:
            return self._fallback(params, f"GitHub failed: {exc}", id_lookup)
        if not data and id_lookup:
            return self._fallback(params, "GitHub has no advisory with that id", id_lookup)
        advisories = [_format_github(a, detailed=len(data) == 1) for a in data if isinstance(a, dict)]
        return {"filters": params, "count": len(advisories), "advisories": advisories,
                "source": "GitHub Advisory Database (api.github.com/advisories)"}

    def _fallback(self, params: Dict[str, Any], reason: str, id_lookup: bool) -> Dict[str, Any]:
        reason = reason.rstrip(".")
        if time_left(30) < 5:
            return error_result(f"{reason}; no time left for the OSV fallback.")
        if id_lookup:
            vid = params.get("ghsa_id") or params.get("cve_id")
            try:
                vuln = http_get(f"{OSV_API}/vulns/{vid}", cache_ttl=900)
                alias = next((a for a in vuln.get("aliases") or [] if a.startswith("GHSA")), None)
                if not vid.startswith("GHSA") and alias and time_left(30) > 8:
                    try:  # the GHSA record has package-level ranges; the CVE record often only git commits
                        vuln = http_get(f"{OSV_API}/vulns/{alias}", cache_ttl=900)
                    except ToolError:
                        pass
            except ToolError as exc:
                return error_result(f"{reason}; OSV fallback: {exc}")
            return {"filters": params, "count": 1, "advisories": [_format_osv(vuln, detailed=True)],
                    "source": "OSV.dev (fallback)", "note": reason}
        affects = params.get("affects", "")
        if not affects or "ecosystem" not in params:
            return error_result(f"{reason}. The OSV fallback needs a package and ecosystem (affects=..., "
                                "ecosystem=...); try again later or set GITHUB_TOKEN.")
        name, _, version = affects.rpartition("@") if affects.rfind("@") > 0 else (affects, "", "")
        body: Dict[str, Any] = {"package": {"name": name, "ecosystem": _ECOSYSTEMS[params["ecosystem"]]}}
        if version:
            body["version"] = version
        try:
            data = http_post(f"{OSV_API}/query", json_body=body)
        except ToolError as exc:
            return error_result(f"{reason}; OSV fallback: {exc}")
        vulns, seen = [], set()
        for vuln in sorted(data.get("vulns") or [], key=lambda v: v.get("published", ""), reverse=True):
            ids = {vuln.get("id")} | set(vuln.get("aliases") or [])
            if ids & seen:
                continue
            seen |= ids
            item = _format_osv(vuln, detailed=False)
            if params.get("severity") and item.get("severity", "").replace("moderate", "medium") != params["severity"]:
                continue
            vulns.append(item)
        vulns = vulns[: params["per_page"]]
        return {"filters": params, "count": len(vulns), "advisories": vulns, "source": "OSV.dev (fallback)",
                "note": reason}
