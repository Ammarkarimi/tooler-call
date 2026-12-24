"""DNS records, e-mail authentication posture and registration data, over public HTTPS APIs (no key needed).

* DNS_Lookup_Tool: DNS records through the DNS-over-HTTPS JSON APIs of Cloudflare (cloudflare-dns.com) with
  Google Public DNS (dns.google) as the fallback, or both at once for a propagation check. Reverse (PTR) lookups
  for IP addresses, TTLs, the DNSSEC AD flag and explained response codes (NXDOMAIN, SERVFAIL, ...).
* Email_Security_Tool: a domain's MX, SPF (with a recursive count of DNS-lookup mechanisms against the limit of 10),
  DMARC, DKIM on common selectors, MTA-STS (record and the HTTPS policy file), TLS-RPT and BIMI, graded A-F with
  concrete DNS fixes. It uses the same DoH helper as the DNS tool.
* RDAP_Lookup_Tool: registration data (RDAP, RFC 9083) for domains, IP networks and ASNs through rdap.org, which
  redirects to the registry's own RDAP server (IANA bootstrap); optionally the registrar's RDAP record as well.

Limits worth knowing: answers come from public recursive resolvers, cached for up to the record's TTL, not from the
authoritative servers. DKIM selectors cannot be listed, so only common (and given) selectors are tried. Some ccTLD
registries (e.g. .de) run no public RDAP service. Registrant contact data is usually redacted. Internationalized
domain names are converted to punycode with Python's ``idna`` codec (IDNA 2003); organizational domains are
approximated without the Public Suffix List.
"""

from __future__ import annotations

import base64
import contextvars
import ipaddress
import json
import re
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from typing import Any, Callable, Dict, Iterator, List, Optional, Sequence, Tuple
from urllib.parse import urlsplit

from ..base import BaseTool, time_left
from ._common import ToolError, clip, error_result, fetch_public_url, http_get

RESULT_CHARS = 8000
DOH_TIMEOUT = 8.0
DNS_CACHE_TTL = 60.0
EMAIL_CACHE_TTL = 120.0
RDAP_CACHE_TTL = 3600.0
WORKERS = 8

RESOLVERS: Dict[str, Tuple[str, Optional[Dict[str, str]]]] = {
    "cloudflare": ("https://cloudflare-dns.com/dns-query", {"accept": "application/dns-json"}),
    "google": ("https://dns.google/resolve", None),
}
RESOLVER_ALIASES = {"cloudflare": "cloudflare", "cf": "cloudflare", "1.1.1.1": "cloudflare", "1.0.0.1": "cloudflare",
                    "cloudflare-dns.com": "cloudflare", "google": "google", "8.8.8.8": "google",
                    "8.8.4.4": "google", "dns.google": "google", "": "cloudflare"}

RR_TYPES = {"A": 1, "NS": 2, "CNAME": 5, "SOA": 6, "PTR": 12, "MX": 15, "TXT": 16, "AAAA": 28, "SRV": 33,
            "NAPTR": 35, "DS": 43, "DNSKEY": 48, "TLSA": 52, "SVCB": 64, "HTTPS": 65, "CAA": 257}
TYPE_NAMES = {number: name for name, number in RR_TYPES.items()}
TYPE_NAMES.update({39: "DNAME", 46: "RRSIG", 47: "NSEC", 50: "NSEC3"})
SUPPORTED_TYPES = ["A", "AAAA", "CNAME", "MX", "TXT", "NS", "SOA", "CAA", "SRV", "PTR", "DS", "DNSKEY", "HTTPS",
                   "SVCB", "TLSA", "NAPTR"]
DEFAULT_TYPES = ["A", "AAAA", "MX", "NS", "TXT"]
MAX_RECORDS = 25

RCODES = {
    0: ("NOERROR", "The query succeeded."),
    1: ("FORMERR", "The resolver could not understand the query (format error)."),
    2: ("SERVFAIL", "The resolver could not get a valid answer: the domain's name servers are unreachable or "
                    "misconfigured, or DNSSEC validation failed (a broken chain of trust looks like this)."),
    3: ("NXDOMAIN", "The name does not exist in DNS (no records of any type), e.g. a typo, an unregistered or "
                    "expired domain, or a deleted subdomain."),
    4: ("NOTIMP", "The name server does not support this kind of query."),
    5: ("REFUSED", "The name server refused to answer (policy), often a lame or misconfigured delegation."),
}
DNSSEC_ALGORITHMS = {1: "RSAMD5 (deprecated)", 3: "DSA (deprecated)", 5: "RSASHA1 (deprecated)",
                     6: "DSA-NSEC3-SHA1 (deprecated)", 7: "RSASHA1-NSEC3-SHA1 (deprecated)", 8: "RSASHA256",
                     10: "RSASHA512", 12: "ECC-GOST (deprecated)", 13: "ECDSAP256SHA256", 14: "ECDSAP384SHA384",
                     15: "ED25519", 16: "ED448"}
DS_DIGESTS = {1: "SHA-1 (deprecated)", 2: "SHA-256", 4: "SHA-384"}

_LABEL = re.compile(r"^[a-z0-9_](?:[a-z0-9_-]{0,61}[a-z0-9_])?$")
_DOTS = str.maketrans({"\u3002": ".", "\uff0e": ".", "\uff61": "."})
_TXT_PART = re.compile(r'"((?:[^"\\]|\\.)*)"')
_ESCAPE = re.compile(r"\\(\d{3}|.)", re.S)
# Second-level labels under two-letter ccTLDs that are public suffixes (co.uk, com.au, ...): a heuristic in place
# of the Public Suffix List, used to find the organizational (registered) domain.
_CC_SECOND_LEVEL = {"co", "com", "net", "org", "gov", "edu", "ac", "or", "ne", "go", "gob", "nic", "ltd", "plc",
                    "sch", "mil", "nom", "gen", "biz", "info", "int"}


# --------------------------------------------------------------------------- #
# Input helpers
# --------------------------------------------------------------------------- #
def normalize_domain(value: Any, min_labels: int = 1) -> str:
    """``value`` as a lower-case ASCII (punycode) domain name; URLs and e-mail addresses give their host.

    Raises :class:`ToolError` with a message the model can act on when the name is not valid.
    """
    text = str(value or "").strip().translate(_DOTS)
    if not text:
        raise ToolError("Give a domain name, e.g. 'example.com'.")
    if len(text) > 400:
        raise ToolError("That domain name is too long (at most 253 characters).")
    if "://" in text:
        text = urlsplit(text).hostname or ""
    elif "@" in text:
        text = text.rsplit("@", 1)[1]
    text = text.split("/", 1)[0].split("?", 1)[0]
    if text.count(":") == 1:  # host:port (an IPv6 address has more colons)
        text = text.split(":", 1)[0]
    text = text.strip().rstrip(".").lower()
    if not text:
        raise ToolError(f"'{clip(value, 80)}' contains no domain name; give e.g. 'example.com'.")
    labels: List[str] = []
    for label in text.split("."):
        if not label:
            raise ToolError(f"'{clip(value, 80)}' has an empty label (two dots in a row).")
        if not label.isascii():
            try:
                label = label.encode("idna").decode("ascii")
            except UnicodeError:
                raise ToolError(f"'{clip(label, 70)}' is not a valid internationalized domain label.") from None
        if not _LABEL.match(label):
            raise ToolError(f"'{clip(label, 70)}' is not a valid DNS label: use letters, digits and hyphens, at most "
                            "63 characters, not starting or ending with a hyphen.")
        labels.append(label)
    name = ".".join(labels)
    if len(name) > 253:
        raise ToolError("That domain name is longer than 253 characters.")
    if len(labels) < min_labels:
        raise ToolError(f"'{clip(value, 80)}' is not a full domain name; give e.g. 'example.com'.")
    if labels[-1].isdigit():
        raise ToolError(f"'{clip(value, 80)}' is neither a valid IP address nor a domain name.")
    return name


def parse_ip(value: Any) -> Optional[ipaddress._BaseAddress]:
    """``value`` as an IP address (brackets and IPv6 zone ids removed), or None."""
    text = str(value or "").strip().strip("[]").split("%", 1)[0]
    try:
        return ipaddress.ip_address(text)
    except ValueError:
        return None


def organizational_domain(domain: str) -> str:
    """The registered domain of ``domain`` (``www.bbc.co.uk`` -> ``bbc.co.uk``), approximated without the PSL."""
    labels = domain.split(".")
    if len(labels) <= 2:
        return domain
    if len(labels[-1]) == 2 and labels[-2] in _CC_SECOND_LEVEL:
        return ".".join(labels[-3:])
    return ".".join(labels[-2:])


def _as_bool(value: Any) -> bool:
    if isinstance(value, str):
        return value.strip().lower() in ("1", "true", "yes", "y", "on")
    return bool(value)


def _as_list(value: Any) -> List[str]:
    if value is None:
        return []
    if isinstance(value, str):
        return [part for part in re.split(r"[\s,;]+", value.strip()) if part]
    if isinstance(value, (list, tuple, set)):
        out: List[str] = []
        for item in value:
            out.extend(_as_list(item) if isinstance(item, str) else [str(item)])
        return out
    return [str(value)]


def _parallel(calls: Sequence[Callable[[], Any]]) -> List[Any]:
    """Run ``calls`` concurrently and return their results in order; a raised exception becomes the result.

    Each call runs in a copy of the caller's context, so the tool call's deadline (``time_left``) applies.
    """
    def safe(call: Callable[[], Any]) -> Any:
        try:
            return call()
        except Exception as exc:  # reported per call by the caller
            return exc

    if len(calls) <= 1:
        return [safe(call) for call in calls]
    with ThreadPoolExecutor(max_workers=min(WORKERS, len(calls))) as pool:
        futures = [pool.submit(contextvars.copy_context().run, safe, call) for call in calls]
        return [future.result() for future in futures]


def _fits(result: Dict[str, Any]) -> bool:
    return len(json.dumps(result, default=str)) <= RESULT_CHARS


# --------------------------------------------------------------------------- #
# DNS over HTTPS
# --------------------------------------------------------------------------- #
def doh_query(name: str, rtype: str, resolver: str = "cloudflare", cache_ttl: float = DNS_CACHE_TTL) -> Dict[str, Any]:
    """The raw JSON answer of one resolver's DoH JSON API for ``name``/``rtype``."""
    url, headers = RESOLVERS[resolver]
    data = http_get(url, params={"name": name, "type": rtype}, headers=headers, timeout=DOH_TIMEOUT,
                    cache_ttl=cache_ttl)
    if not isinstance(data, dict) or not isinstance(data.get("Status"), int):
        raise ToolError(f"{urlsplit(url).netloc} returned an unexpected DNS answer.")
    return data


def doh_with_fallback(name: str, rtype: str, resolver: str = "cloudflare",
                      cache_ttl: float = DNS_CACHE_TTL) -> Tuple[str, Dict[str, Any]]:
    """(resolver used, raw answer): the preferred resolver first, the other one if it fails."""
    errors: List[str] = []
    for candidate in [resolver] + [other for other in RESOLVERS if other != resolver]:
        try:
            return candidate, doh_query(name, rtype, candidate, cache_ttl)
        except ToolError as exc:
            errors.append(str(exc))
    raise ToolError(f"DNS lookup of {name} ({rtype}) failed on both resolvers: " + " / ".join(errors))


def _unescape(text: str) -> str:
    """DNS presentation-format escapes (``\\"``, ``\\\\``, ``\\DDD`` bytes) undone."""
    out = bytearray()
    pos = 0
    for match in _ESCAPE.finditer(text):
        out += text[pos:match.start()].encode("utf-8")
        token = match.group(1)
        out += bytes([int(token) & 0xFF]) if token.isdigit() else token.encode("utf-8")
        pos = match.end()
    out += text[pos:].encode("utf-8")
    return out.decode("utf-8", errors="replace")


def txt_text(data: str) -> str:
    """A TXT record's text: Cloudflare's quoted character-strings joined (as SPF/DKIM read them); Google's as is."""
    data = (data or "").strip()
    if data.startswith('"'):
        parts = _TXT_PART.findall(data[:20000])
        if parts:
            return "".join(_unescape(part) for part in parts)
    return data


def _strip_dot(name: Any) -> str:
    name = str(name or "")
    return name[:-1] if name.endswith(".") and len(name) > 1 else name


def clean_rdata(rtype: str, data: Any) -> str:
    if rtype == "TXT":
        return txt_text(str(data or ""))
    return " ".join(_strip_dot(token) for token in str(data or "").split())


def _describe_record(rtype: str, data: str) -> Optional[Any]:
    """Parsed fields or a short explanation for record types whose data is hard to read."""
    fields = data.split()
    try:
        if rtype == "SOA" and len(fields) >= 7:
            mailbox = fields[1]
            email = mailbox.replace(".", "@", 1) if "\\." not in mailbox else mailbox
            return {"primary_ns": fields[0], "admin_email": email, "serial": int(fields[2]),
                    "refresh": int(fields[3]), "retry": int(fields[4]), "expire": int(fields[5]),
                    "negative_ttl": int(fields[6])}
        if rtype == "DS" and len(fields) >= 4:
            return (f"key tag {fields[0]}, {DNSSEC_ALGORITHMS.get(int(fields[1]), 'algorithm ' + fields[1])}, "
                    f"{DS_DIGESTS.get(int(fields[2]), 'digest type ' + fields[2])} digest")
        if rtype == "DNSKEY" and len(fields) >= 4:
            role = {257: "KSK (key-signing key)", 256: "ZSK (zone-signing key)"}.get(int(fields[0]), "flags " + fields[0])
            return f"{role}, {DNSSEC_ALGORITHMS.get(int(fields[2]), 'algorithm ' + fields[2])}"
    except ValueError:
        return None
    return None


def parse_answer(data: Dict[str, Any], rtype: str) -> Dict[str, Any]:
    """A DoH JSON answer as {'status', 'records': [{'data', 'ttl'}], 'cname_chain', 'ad', 'notes', 'zone'}."""
    status = data.get("Status")
    code = RCODES.get(status, (f"RCODE{status}", ""))[0]
    records: List[Dict[str, Any]] = []
    chain: List[str] = []
    for answer in data.get("Answer") or []:
        if not isinstance(answer, dict):
            continue
        atype = TYPE_NAMES.get(answer.get("type"), str(answer.get("type")))
        value = clean_rdata(atype, answer.get("data"))
        if atype == rtype:
            records.append({"data": value, "ttl": answer.get("TTL")})
        elif atype in ("CNAME", "DNAME"):
            chain.append(f"{_strip_dot(answer.get('name'))} -> {value}")
    if rtype == "MX":
        def preference(record: Dict[str, Any]) -> int:
            head = record["data"].split(" ", 1)[0]
            return int(head) if head.isdigit() else 65536
        records.sort(key=preference)
    notes: List[str] = []
    comment = data.get("Comment")
    for text in ([comment] if isinstance(comment, str) else comment if isinstance(comment, list) else []):
        if isinstance(text, str) and text and not text.startswith("Response from"):
            notes.append(clip(text, 300))
    for ede in data.get("extended_dns_errors") or []:
        if isinstance(ede, dict) and ede.get("extra_text") and not any(ede["extra_text"] in n for n in notes):
            notes.append(clip(f"EDE({ede.get('info_code')}): {ede['extra_text']}", 300))
    zone = None
    for authority in data.get("Authority") or []:
        if isinstance(authority, dict) and authority.get("type") == RR_TYPES["SOA"]:
            zone = _strip_dot(authority.get("name"))
    return {"status": code, "records": records, "cname_chain": chain, "ad": bool(data.get("AD")),
            "truncated": bool(data.get("TC")), "notes": notes, "zone": zone}


def lookup(name: str, rtype: str, cache_ttl: float = EMAIL_CACHE_TTL) -> Dict[str, Any]:
    """Parsed answer for ``name``/``rtype`` from Cloudflare, falling back to Google."""
    _, data = doh_with_fallback(name, rtype, "cloudflare", cache_ttl)
    return parse_answer(data, rtype)


def _compare_key(rtype: str, data: str) -> str:
    if rtype == "TXT":
        return data
    if rtype in ("DNSKEY", "DS", "TLSA"):
        return re.sub(r"\s+", "", data).lower()
    return data.lower()


# --------------------------------------------------------------------------- #
# DNS_Lookup_Tool
# --------------------------------------------------------------------------- #
class DNS_Lookup_Tool(BaseTool):
    tool_category = "Web"
    load_with_all = False

    def __init__(self) -> None:
        super().__init__(
            tool_name="DNS_Lookup_Tool",
            tool_description="Looks up a domain's DNS records (A, AAAA, CNAME, MX, TXT, NS, SOA, CAA, SRV, PTR, DS, "
                             "DNSKEY, HTTPS, SVCB, TLSA, NAPTR) or an IP address's reverse (PTR) name through "
                             "DNS-over-HTTPS (Cloudflare, with Google as fallback), with TTLs, the DNSSEC validation "
                             "(AD) flag and explained response codes such as NXDOMAIN and SERVFAIL. compare=True asks "
                             "both resolvers and reports differences (a propagation check). For SPF/DMARC/DKIM "
                             "grading use Email_Security_Tool; for registrar and expiry dates use RDAP_Lookup_Tool.",
            tool_version="1.0.0",
            input_types={
                "name": "str - Domain or host name, e.g. 'example.com' or 'münchen.de' (URLs and e-mail addresses "
                        "are reduced to their host), or an IP address for a reverse (PTR) lookup.",
                "types": "list[str] | str - Record types, e.g. ['MX', 'TXT'] or 'A,AAAA' (default A, AAAA, MX, NS, "
                         "TXT; 'ALL' for every supported type). Ignored for an IP address (PTR only).",
                "ip": "str - An IPv4 or IPv6 address for a reverse (PTR) lookup (instead of name).",
                "compare": "bool - Query both Cloudflare and Google and report differences (default False).",
                "resolver": "str - 'cloudflare' (default) or 'google'; the other one is used if it fails.",
            },
            output_type="dict - {'name', 'query_name', 'resolver', 'results': [{'type', 'status', 'records': "
                        "[{'data', 'ttl', 'info'?}], 'cname_chain'?, 'note'?}], 'dnssec': {'ad_flag', 'meaning'}, "
                        "'status_meanings', 'source'}; with compare=True each result has 'match' and, when they "
                        "differ, per-resolver records and 'only_cloudflare'/'only_google'; {'error': ...} on failure.",
            demo_commands=[
                {"command": 'execution = tool.execute(name="example.com")',
                 "description": "A, AAAA, MX, NS and TXT records of example.com."},
                {"command": 'execution = tool.execute(name="github.com", types=["MX", "TXT", "CAA"])',
                 "description": "Mail servers, TXT records (SPF, verifications) and allowed certificate authorities."},
                {"command": 'execution = tool.execute(ip="8.8.8.8")',
                 "description": "Reverse (PTR) lookup of an IP address."},
                {"command": 'execution = tool.execute(name="www.example.org", types="A,AAAA,CNAME", compare=True)',
                 "description": "Check whether a DNS change has propagated to both Cloudflare and Google."},
                {"command": 'execution = tool.execute(name="cloudflare.com", types="DS,DNSKEY")',
                 "description": "Inspect the DNSSEC delegation and keys of a zone."},
            ],
            user_metadata={
                "limitation": "Answers come from public recursive resolvers' caches (up to the TTL old), not directly "
                              "from the authoritative name servers, so internal or split-horizon names are not "
                              "visible. compare=True checks two resolvers, not every resolver worldwide. AD=false "
                              "does not prove a zone is unsigned (query DS to check). No zone transfers or ANY queries.",
                "best_practice": "Ask only for the types you need (e.g. types='MX'). Right after a DNS change use "
                                 "compare=True: differences normally disappear within the old record's TTL. NXDOMAIN "
                                 "with a CNAME chain means a dangling CNAME (subdomain-takeover risk). Use "
                                 "Email_Security_Tool to interpret SPF/DMARC/DKIM TXT records.",
            },
        )

    def execute(self, name: str = "", types: Any = None, ip: str = "", compare: Any = False,
                resolver: str = "cloudflare") -> Dict[str, Any]:
        try:
            return self._run(name, types, ip, compare, resolver)
        except ToolError as exc:
            return error_result(str(exc))
        except Exception as exc:  # never raise to the executor
            return error_result(f"DNS lookup failed unexpectedly ({type(exc).__name__}: {clip(exc, 200)}).")

    # ------------------------------------------------------------------ #
    def _run(self, name: Any, types: Any, ip: Any, compare: Any, resolver: Any) -> Dict[str, Any]:
        target = str(ip or name or "").strip()
        if not target:
            return error_result("Give a domain name (name='example.com') or an IP address (ip='8.8.8.8').")
        resolver_key = RESOLVER_ALIASES.get(str(resolver or "").strip().lower())
        if resolver_key is None:
            return error_result(f"Unknown resolver '{clip(resolver, 40)}': use 'cloudflare' or 'google'.")
        compare = _as_bool(compare)
        notes: List[str] = []
        address = parse_ip(target)
        if address is not None:
            qname = address.reverse_pointer
            wanted = ["PTR"]
            if types and [t.upper() for t in _as_list(types)] != ["PTR"]:
                notes.append("An IP address only has a reverse (PTR) name; give a host name for other record types.")
        else:
            qname = normalize_domain(target)
            wanted = self._types(types)
        cache_ttl = 0.0 if compare else DNS_CACHE_TTL
        resolvers = list(RESOLVERS) if compare else [resolver_key]
        jobs: List[Tuple[str, str]] = [(rtype, r) for rtype in wanted for r in resolvers]
        if compare:
            calls = [lambda t=rtype, r=r: (r, doh_query(qname, t, r, cache_ttl)) for rtype, r in jobs]
        else:
            calls = [lambda t=rtype, r=r: doh_with_fallback(qname, t, r, cache_ttl) for rtype, r in jobs]
        outcomes = dict(zip(jobs, _parallel(calls), strict=True))

        result: Dict[str, Any] = {"name": target if address is not None else qname, "query_name": qname}
        if address is None and qname != target.lower().rstrip("."):
            result["input"] = clip(target, 120)
        result["resolver"] = "cloudflare+google" if compare else resolver_key
        parsed_all: List[Dict[str, Any]] = []
        rows: List[Dict[str, Any]] = []
        used: List[str] = []
        for rtype in wanted:
            if compare:
                per = {}
                for r in resolvers:
                    outcome = outcomes[(rtype, r)]
                    per[r] = outcome if isinstance(outcome, Exception) else parse_answer(outcome[1], rtype)
                row = self._compare_row(rtype, per)
                parsed_all.extend(p for p in per.values() if isinstance(p, dict))
            else:
                outcome = outcomes[(rtype, resolver_key)]
                if isinstance(outcome, Exception):
                    rows.append({"type": rtype, "error": clip(outcome, 400)})
                    continue
                used.append(outcome[0])
                parsed = parse_answer(outcome[1], rtype)
                parsed_all.append(parsed)
                row = self._row(rtype, parsed, qname)
            rows.append(row)
        if not parsed_all:
            errors = [row.get("error") or "" for row in rows]
            return error_result(f"DNS lookup of {qname} failed: {errors[0] if errors else 'no answer'}")
        if not compare and any(r != resolver_key for r in used):
            notes.append(f"{resolver_key} did not answer; the other resolver was used for some types.")
        result["results"] = rows
        result["dnssec"] = self._dnssec(parsed_all)
        meanings = {p["status"]: RCODES[s][1] for p in parsed_all for s in RCODES
                    if RCODES[s][0] == p["status"] and s != 0}
        if meanings:
            result["status_meanings"] = meanings
        if compare:
            result["summary"] = self._compare_summary(rows)
        if notes:
            result["notes"] = notes
        result["source"] = ", ".join(RESOLVERS[r][0] for r in (resolvers if compare else sorted(set(used))))
        return self._shrink(result)

    @staticmethod
    def _types(types: Any) -> List[str]:
        wanted = [t.upper() for t in _as_list(types)]
        if not wanted:
            return list(DEFAULT_TYPES)
        if "ALL" in wanted or "ANY" in wanted:
            return list(SUPPORTED_TYPES)
        unknown = [t for t in wanted if t not in RR_TYPES]
        if unknown:
            raise ToolError(f"Unsupported record type(s) {', '.join(clip(t, 12) for t in unknown[:5])}; use any of "
                            f"{', '.join(SUPPORTED_TYPES)}.")
        return list(dict.fromkeys(wanted))

    @staticmethod
    def _records(rtype: str, parsed: Dict[str, Any]) -> List[Dict[str, Any]]:
        out = []
        for record in parsed["records"][:MAX_RECORDS]:
            data = record["data"]
            entry: Dict[str, Any] = {"data": clip(data, 600 if rtype == "TXT" else 300), "ttl": record["ttl"]}
            info = _describe_record(rtype, data)
            if info:
                entry["info"] = info
            out.append(entry)
        return out

    def _row(self, rtype: str, parsed: Dict[str, Any], qname: str) -> Dict[str, Any]:
        row: Dict[str, Any] = {"type": rtype, "status": parsed["status"], "records": self._records(rtype, parsed)}
        if len(parsed["records"]) > MAX_RECORDS:
            row["more_records"] = len(parsed["records"]) - MAX_RECORDS
        if parsed["cname_chain"]:
            row["cname_chain"] = parsed["cname_chain"][:8]
        note = self._note(rtype, parsed, qname)
        if note:
            row["note"] = note
        if parsed["notes"]:
            row["resolver_notes"] = parsed["notes"][:3]
        if parsed["truncated"]:
            row["truncated"] = True
        return row

    @staticmethod
    def _note(rtype: str, parsed: Dict[str, Any], qname: str) -> Optional[str]:
        status, records = parsed["status"], parsed["records"]
        if status == "NXDOMAIN" and parsed["cname_chain"]:
            target = parsed["cname_chain"][-1].split(" -> ")[-1]
            return (f"Dangling CNAME: {qname} points to {target}, which does not exist. If that target was a "
                    "deleted cloud resource, someone else could claim it (subdomain takeover); remove the CNAME.")
        if status == "NOERROR" and not records:
            return (f"No {rtype} records: the name exists but has no records of this type (NODATA)"
                    + (" at this name; NS records live at the zone apex" if rtype == "NS" and parsed["zone"]
                       and parsed["zone"] != qname else "") + ".")
        if rtype == "MX" and len(records) == 1 and records[0]["data"].endswith(" ."):
            return "Null MX (RFC 7505): this domain declares that it accepts no e-mail."
        if rtype == "CNAME" and records:
            return "A name with a CNAME can have no other records; queries for it follow the target."
        return None

    def _compare_row(self, rtype: str, per: Dict[str, Any]) -> Dict[str, Any]:
        cf, gg = per.get("cloudflare"), per.get("google")
        if isinstance(cf, Exception) or isinstance(gg, Exception):
            row: Dict[str, Any] = {"type": rtype, "match": None}
            for key, value in (("cloudflare", cf), ("google", gg)):
                row[key] = ({"error": clip(value, 300)} if isinstance(value, Exception)
                            else {"status": value["status"], "records": self._records(rtype, value)})
            return row
        cf_keys = {_compare_key(rtype, r["data"]): r["data"] for r in cf["records"]}
        gg_keys = {_compare_key(rtype, r["data"]): r["data"] for r in gg["records"]}
        match = cf["status"] == gg["status"] and set(cf_keys) == set(gg_keys)
        if match:
            row = {"type": rtype, "match": True, "status": cf["status"], "records": self._records(rtype, cf)}
            if cf["cname_chain"]:
                row["cname_chain"] = cf["cname_chain"][:8]
            return row
        return {"type": rtype, "match": False,
                "cloudflare": {"status": cf["status"], "records": self._records(rtype, cf)},
                "google": {"status": gg["status"], "records": self._records(rtype, gg)},
                "only_cloudflare": [clip(cf_keys[k], 300) for k in cf_keys if k not in gg_keys][:10],
                "only_google": [clip(gg_keys[k], 300) for k in gg_keys if k not in cf_keys][:10]}

    @staticmethod
    def _compare_summary(rows: List[Dict[str, Any]]) -> str:
        differ = [row["type"] for row in rows if row.get("match") is False]
        failed = [row["type"] for row in rows if row.get("match") is None]
        ttls = [rec.get("ttl") or 0 for row in rows for part in (row, row.get("cloudflare") or {}, row.get("google") or {})
                if isinstance(part, dict) for rec in part.get("records", [])]
        if not differ and not failed:
            return f"All {len(rows)} record type(s) match between Cloudflare and Google."
        text = ""
        if differ:
            text = (f"{len(differ)} of {len(rows)} record type(s) differ between Cloudflare and Google: "
                    f"{', '.join(differ)}. Resolvers cache answers for up to the TTL, so right after a change the "
                    f"old data can persist for up to {max(ttls, default=0)} s (the largest TTL seen); differences "
                    "that last longer point to inconsistent authoritative name servers or geo/round-robin answers.")
        if failed:
            text += (" " if text else "") + f"Could not compare {', '.join(failed)}: one resolver failed."
        return text

    @staticmethod
    def _dnssec(parsed_all: List[Dict[str, Any]]) -> Dict[str, Any]:
        ad = any(p["ad"] for p in parsed_all)
        failed = [n for p in parsed_all if p["status"] == "SERVFAIL" for n in p["notes"]
                  if re.search(r"dnssec|dnskey|rrsig|\bDS\b|signature", n, re.I)]
        if failed:
            return {"ad_flag": ad, "meaning": "DNSSEC validation failed (SERVFAIL): the zone's signatures or its DS "
                                              "record at the parent are broken, so validating resolvers refuse to "
                                              "answer. " + clip(failed[0], 200)}
        if ad:
            return {"ad_flag": True, "meaning": "The answers are DNSSEC-signed and were validated by the resolver "
                                                "(AD flag set): the zone's chain of trust is intact."}
        return {"ad_flag": False, "meaning": "Not DNSSEC-validated (AD flag not set): the zone is most likely not "
                                             "signed (query types='DS' to check the delegation)."}

    @staticmethod
    def _shrink(result: Dict[str, Any]) -> Dict[str, Any]:
        if _fits(result):
            return result
        for limit, count in ((200, 10), (120, 5), (80, 3)):
            for row in result["results"]:
                for part in (row, row.get("cloudflare"), row.get("google")):
                    if isinstance(part, dict) and part.get("records"):
                        dropped = len(part["records"]) - count
                        part["records"] = [{**rec, "data": clip(rec["data"], limit)} for rec in part["records"][:count]]
                        if dropped > 0:
                            part["more_records"] = part.get("more_records", 0) + dropped
            result["truncated"] = "Long records were shortened to fit the result; ask for fewer types to see more."
            if _fits(result):
                break
        return result


# --------------------------------------------------------------------------- #
# Email_Security_Tool
# --------------------------------------------------------------------------- #
DKIM_SELECTORS = ["default", "google", "selector1", "selector2", "k1", "s1", "s2", "mail", "dkim", "smtp",
                  "mandrill", "everlytickey1"]
MAX_SELECTORS = 20
SPF_LOOKUP_LIMIT = 10
SPF_MAX_DOMAINS = 40
SPF_MECHANISM = re.compile(r"^([+\-~?]?)(all|include|a|mx|ptr|ip4|ip6|exists)(?=$|[:/])(.*)$", re.I)
ALL_MEANINGS = {
    "+all": "Passes mail from ANY server on the internet: SPF gives no protection and helps spoofers.",
    "?all": "Neutral for servers that are not listed: receivers treat them as if there were no SPF record.",
    "~all": "Soft fail for servers that are not listed: receivers accept but mark them; fine together with an "
            "enforcing DMARC policy.",
    "-all": "Hard fail for servers that are not listed: the strictest setting.",
}
DMARC_POLICIES = {
    "none": "Monitoring only: receivers deliver mail that fails DMARC as usual (no protection yet).",
    "quarantine": "Mail that fails DMARC goes to spam/junk.",
    "reject": "Mail that fails DMARC is refused: the strongest protection against spoofing.",
}
MX_PROVIDERS = [
    ("google.com", "Google Workspace"), ("googlemail.com", "Google Workspace"),
    ("outlook.com", "Microsoft 365"), ("pphosted.com", "Proofpoint"), ("ppe-hosted.com", "Proofpoint"),
    ("mimecast.com", "Mimecast"), ("messagelabs.com", "Broadcom Email Security.cloud"),
    ("zoho.com", "Zoho Mail"), ("zoho.eu", "Zoho Mail"), ("protonmail.ch", "Proton Mail"),
    ("yahoodns.net", "Yahoo"), ("icloud.com", "iCloud Mail"), ("secureserver.net", "GoDaddy"),
    ("mailgun.org", "Mailgun"), ("amazonaws.com", "Amazon SES/WorkMail"), ("barracudanetworks.com", "Barracuda"),
    ("messagingengine.com", "Fastmail"), ("mx.cloudflare.net", "Cloudflare Email Routing"),
    ("iphmx.com", "Cisco Secure Email"), ("ovh.net", "OVHcloud"), ("yandex.net", "Yandex 360"),
    ("mailbox.org", "mailbox.org"), ("hornetsecurity.com", "Hornetsecurity"),
]
SPF_INCLUDES = {"Google Workspace": "include:_spf.google.com", "Microsoft 365": "include:spf.protection.outlook.com",
                "Zoho Mail": "include:zohomail.com", "Proton Mail": "include:_spf.protonmail.ch",
                "Fastmail": "include:spf.messagingengine.com"}
GRADES = ["A", "B", "C", "D", "F"]


def _tags(record: str) -> Dict[str, str]:
    """``k=v; k=v`` tag lists (DMARC, DKIM, MTA-STS, TLS-RPT, BIMI) as a dict with lower-case keys."""
    tags: Dict[str, str] = {}
    for part in record[:5000].split(";"):
        key, sep, value = part.partition("=")
        if sep and key.strip():
            tags.setdefault(key.strip().lower(), value.strip())
    return tags


def _starts_with_version(text: str, version: str) -> bool:
    return re.match(rf"^\s*v\s*=\s*{version}\s*(;|$)", text, re.I) is not None


def is_spf(text: str) -> bool:
    return re.match(r"^v=spf1(\s|$)", text.strip(), re.I) is not None


def parse_spf(record: str) -> Dict[str, Any]:
    """Mechanisms, modifiers, problems (permerror causes) and the number of DNS-lookup terms of one SPF record."""
    out: Dict[str, Any] = {"includes": [], "redirect": None, "all": None, "ip4": 0, "ip6": 0, "lookup_terms": 0,
                           "uses_ptr": False, "macros": False, "problems": [], "warnings": []}
    terms = record.split()
    if len(terms) > 80:
        out["warnings"].append(f"The record has {len(terms)} terms; only the first 80 were checked.")
    after_all: List[str] = []
    for term in terms[1:81]:
        match = SPF_MECHANISM.match(term)
        if out["all"] and (match or term.lower().startswith("redirect=")):
            after_all.append(term)
            continue
        if match:
            qualifier, mechanism, rest = match.group(1) or "+", match.group(2).lower(), match.group(3)
            argument = rest[1:] if rest.startswith(":") else ""
            if "%{" in rest:
                out["macros"] = True
            if mechanism == "all":
                if rest:
                    out["problems"].append(f"'{clip(term, 60)}': 'all' takes no argument.")
                out["all"] = qualifier + "all"
            elif mechanism in ("include", "exists"):
                if not argument:
                    out["problems"].append(f"'{clip(term, 60)}' needs a domain, e.g. include:_spf.example.com.")
                    continue
                out["lookup_terms"] += 1
                if mechanism == "include":
                    out["includes"].append(argument)
                    if qualifier == "+" and argument.lower() in ("all", "+all"):
                        out["problems"].append(f"'{clip(term, 60)}' is not a valid include.")
            elif mechanism in ("a", "mx", "ptr"):
                out["lookup_terms"] += 1
                if mechanism == "ptr":
                    out["uses_ptr"] = True
            else:  # ip4 / ip6
                value = argument
                try:
                    network = ipaddress.ip_network(value, strict=False)
                    if network.version != (4 if mechanism == "ip4" else 6):
                        raise ValueError
                    out[mechanism] += 1
                except ValueError:
                    out["problems"].append(f"'{clip(term, 60)}' is not a valid {mechanism} address or range.")
        elif "=" in term:
            key, _, value = term.partition("=")
            key = key.lower()
            if key == "redirect":
                if out["redirect"] or not value:
                    out["problems"].append("redirect= must appear once, with a domain.")
                out["redirect"] = value or None
            elif key not in ("exp",) and not re.match(r"^[a-z][a-z0-9_.-]*$", key):
                out["problems"].append(f"'{clip(term, 60)}' is not a valid modifier.")
        else:
            out["problems"].append(f"Unknown term '{clip(term, 60)}' (receivers return permerror).")
    if after_all:
        out["warnings"].append(f"Terms after '{out['all']}' are never evaluated: {clip(' '.join(after_all), 120)}")
    if out["redirect"]:
        out["lookup_terms"] += 1
    if out["macros"]:
        out["warnings"].append("The record uses SPF macros (%{...}); their lookups cannot be followed here.")
    return out


def _spf_children(parsed: Dict[str, Any]) -> List[str]:
    targets = list(parsed["includes"]) + ([parsed["redirect"]] if parsed["redirect"] else [])
    out = []
    for target in targets:
        if "%{" in target:
            continue
        try:
            out.append(normalize_domain(target))
        except ToolError:
            continue
    return out


def _fetch_spf(domain: str) -> Dict[str, Any]:
    answer = lookup(domain, "TXT")
    return {"status": answer["status"], "spf": [r["data"] for r in answer["records"] if is_spf(r["data"])]}


def analyze_spf(domain: str, root_texts: List[str]) -> Dict[str, Any]:
    """SPF record of ``domain`` (from its TXT texts), with includes followed to count DNS lookups."""
    records = [text for text in root_texts if is_spf(text)]
    if not records:
        return {"found": False}
    result: Dict[str, Any] = {"found": True, "record": clip(records[0], 600)}
    problems: List[str] = []
    warnings: List[str] = []
    if len(records) > 1:
        problems.append(f"{len(records)} SPF records were found: receivers return permerror, so SPF fails for all "
                        "mail. Merge them into one record.")
    root = parse_spf(records[0])
    problems += root["problems"]
    warnings += root["warnings"]
    nodes: Dict[str, Dict[str, Any]] = {domain: {"parsed": root}}
    frontier = _spf_children(root)
    incomplete = False
    depth = 0
    while frontier:
        todo = [d for d in dict.fromkeys(frontier) if d not in nodes]
        depth += 1
        if not todo:
            break
        if depth > 10 or len(nodes) + len(todo) > SPF_MAX_DOMAINS or time_left(30) < 10:
            incomplete = True
            break
        fetched = _parallel([lambda d=d: _fetch_spf(d) for d in todo])
        frontier = []
        for target, outcome in zip(todo, fetched, strict=True):
            if isinstance(outcome, Exception):
                nodes[target] = {"error": clip(outcome, 200)}
                warnings.append(f"Could not look up the SPF record of {target}: {clip(outcome, 150)}")
            elif not outcome["spf"]:
                nodes[target] = {"missing": outcome["status"]}
                problems.append(f"{target} (included or redirected to) has no SPF record ({outcome['status']}): "
                                "receivers return permerror.")
            else:
                parsed = parse_spf(outcome["spf"][0])
                nodes[target] = {"parsed": parsed}
                if len(outcome["spf"]) > 1:
                    problems.append(f"{target} has {len(outcome['spf'])} SPF records (permerror).")
                problems += [f"{target}: {p}" for p in parsed["problems"]]
                if parsed["all"] == "+all":
                    problems.append(f"The included record of {target} ends with +all, so the include matches every "
                                    "server on the internet.")
                frontier.extend(_spf_children(parsed))

    memo: Dict[str, int] = {}
    visiting: set = set()

    def count(name: str) -> int:
        nonlocal incomplete
        if name in memo:
            return memo[name]
        node = nodes.get(name)
        if node is None:
            incomplete = True
            return 0
        parsed = node.get("parsed")
        if not parsed:
            return 0
        visiting.add(name)
        total = parsed["lookup_terms"]
        for child in _spf_children(parsed):
            if child in visiting:
                problems.append(f"SPF include loop: {name} includes {child} again (permerror).")
                continue
            total += count(child)
        visiting.discard(name)
        memo[name] = total
        return total

    lookups = count(domain)
    if lookups > SPF_LOOKUP_LIMIT:
        problems.append(f"{lookups} DNS lookups are needed but SPF allows at most {SPF_LOOKUP_LIMIT}: receivers return "
                        "permerror, so SPF fails for all mail.")
    elif lookups >= SPF_LOOKUP_LIMIT - 1:
        warnings.append(f"{lookups} of {SPF_LOOKUP_LIMIT} DNS lookups used: one more include breaks SPF.")
    if root["uses_ptr"]:
        warnings.append("The 'ptr' mechanism is deprecated (slow and unreliable); list ip4/ip6 ranges instead.")
    if not root["all"] and not root["redirect"]:
        warnings.append("No 'all' mechanism and no redirect: servers that are not listed get a neutral result.")
    tree = [{"domain": name, "lookups": node["parsed"]["lookup_terms"],
             **({"includes": _spf_children(node["parsed"])[:8]} if _spf_children(node["parsed"]) else {})}
            if node.get("parsed") else {"domain": name, "error": node.get("error") or f"no SPF ({node.get('missing')})"}
            for name, node in list(nodes.items())[:15]]
    all_term = root["all"] or ("(from redirect)" if root["redirect"] else None)
    result.update({
        "valid": not problems,
        "all": all_term,
        "all_meaning": ALL_MEANINGS.get(root["all"] or "", "No 'all' term: unlisted servers get a neutral result."
                                        if not root["redirect"] else "The redirected record decides."),
        "dns_lookups": lookups,
        "lookup_limit": SPF_LOOKUP_LIMIT,
        "includes": root["includes"][:15],
        "ip4_ranges": root["ip4"],
        "ip6_ranges": root["ip6"],
        "lookup_tree": tree,
    })
    if root["redirect"]:
        result["redirect"] = root["redirect"]
        redirected = nodes.get(normalize_domain(root["redirect"])) if "%{" not in root["redirect"] else None
        if redirected and redirected.get("parsed"):
            result["effective_all"] = redirected["parsed"]["all"]
    if incomplete:
        warnings.append("Not every include could be followed (too many, too deep, or out of time); the lookup count "
                        "is a lower bound.")
    result["problems"] = problems[:12]
    result["warnings"] = warnings[:8]
    return result


def analyze_dmarc(texts: List[str]) -> Dict[str, Any]:
    records = [text for text in texts if _starts_with_version(text, "DMARC1")]
    if not records:
        return {"found": False}
    tags = _tags(records[0])
    problems: List[str] = []
    warnings: List[str] = []
    if len(records) > 1:
        problems.append(f"{len(records)} DMARC records were found: receivers ignore DMARC entirely. Keep one.")
    policy = tags.get("p", "").lower()
    rua = [u.strip() for u in tags.get("rua", "").split(",") if u.strip()]
    ruf = [u.strip() for u in tags.get("ruf", "").split(",") if u.strip()]
    if policy not in DMARC_POLICIES:
        problems.append("The p= tag is missing or invalid (use none, quarantine or reject)"
                        + ("; receivers treat it as p=none because rua= is set." if rua else "."))
        policy = "none" if rua else policy
    subdomain_policy = tags.get("sp", policy).lower()
    if subdomain_policy not in DMARC_POLICIES:
        problems.append(f"sp={clip(tags.get('sp'), 20)} is not valid (use none, quarantine or reject).")
        subdomain_policy = policy
    pct_text = tags.get("pct", "100")
    try:
        pct = int(pct_text)
        if not 0 <= pct <= 100:
            raise ValueError
    except ValueError:
        problems.append(f"pct={clip(pct_text, 20)} is not a number from 0 to 100.")
        pct = 100
    for uri in rua + ruf:
        if not re.match(r"^mailto:[^@\s]+@[^@\s]+\.[^@\s]+$", uri, re.I):
            warnings.append(f"'{clip(uri, 80)}' is not a valid mailto: report address.")
    for key in ("adkim", "aspf"):
        if tags.get(key, "r").lower() not in ("r", "s"):
            problems.append(f"{key}={clip(tags.get(key), 10)} is not valid (use r or s).")
    if ruf:
        warnings.append("ruf= (forensic reports) is set; most large receivers no longer send them.")
    return {"found": True, "record": clip(records[0], 400), "policy": policy,
            "meaning": DMARC_POLICIES.get(policy, "No valid policy."), "subdomain_policy": subdomain_policy,
            "pct": pct, "rua": rua[:5], "ruf": ruf[:3],
            "dkim_alignment": "strict" if tags.get("adkim", "r").lower() == "s" else "relaxed",
            "spf_alignment": "strict" if tags.get("aspf", "r").lower() == "s" else "relaxed",
            "valid": not problems, "problems": problems, "warnings": warnings}


def _der_header(buf: bytes, pos: int) -> Tuple[int, int, int]:
    tag, length = buf[pos], buf[pos + 1]
    pos += 2
    if length & 0x80:
        size = length & 0x7F
        if not 0 < size <= 4:
            raise ValueError("bad DER length")
        length = int.from_bytes(buf[pos:pos + size], "big")
        pos += size
    if pos + length > len(buf):
        raise ValueError("truncated DER")
    return tag, pos, length


def rsa_key_bits(key_b64: str) -> Optional[int]:
    """The modulus size of a base64 RSA public key (SubjectPublicKeyInfo or PKCS#1), or None if unreadable."""
    key = re.sub(r"\s+", "", key_b64 or "")
    try:
        der = base64.b64decode(key + "=" * (-len(key) % 4))
        tag, pos, _ = _der_header(der, 0)
        if tag != 0x30:
            return None
        tag, inner, length = _der_header(der, pos)
        if tag == 0x30:  # SubjectPublicKeyInfo: AlgorithmIdentifier, then a BIT STRING holding RSAPublicKey
            tag, pos, _ = _der_header(der, inner + length)
            if tag != 0x03:
                return None
            tag, pos, _ = _der_header(der, pos + 1)
            if tag != 0x30:
                return None
            tag, inner, length = _der_header(der, pos)
        if tag != 0x02:
            return None
        return int.from_bytes(der[inner:inner + length], "big").bit_length()
    except (ValueError, IndexError):
        return None


def analyze_dkim_selector(selector: str, answer: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    """The DKIM key published at one selector, or None if there is none."""
    for record in answer["records"]:
        tags = _tags(record["data"])
        if "p" not in tags or tags.get("v", "DKIM1").upper() != "DKIM1":
            continue
        key_type = tags.get("k", "rsa").lower()
        key = re.sub(r"\s+", "", tags["p"])
        entry: Dict[str, Any] = {"selector": selector, "key_type": key_type}
        if not key:
            entry["revoked"] = True
        elif key_type == "rsa":
            entry["key_bits"] = rsa_key_bits(key)
        elif key_type == "ed25519":
            entry["key_bits"] = 256
        if "y" in tags.get("t", "").lower().split(":"):
            entry["testing"] = True
        if answer["cname_chain"]:
            entry["delegated_to"] = answer["cname_chain"][-1].split(" -> ")[-1]
        return entry
    return None


def _mx_matches(host: str, pattern: str) -> bool:
    host, pattern = host.lower().rstrip("."), pattern.lower().rstrip(".")
    if pattern.startswith("*."):
        suffix = pattern[1:]
        head = host[: -len(suffix)] if host.endswith(suffix) else ""
        return bool(head) and "." not in head
    return host == pattern


def analyze_mta_sts(domain: str, texts: List[str], mx_hosts: List[str]) -> Dict[str, Any]:
    records = [text for text in texts if _starts_with_version(text, "STSv1")]
    if not records:
        return {"found": False}
    tags = _tags(records[0])
    problems: List[str] = []
    warnings: List[str] = []
    if len(records) > 1:
        problems.append("More than one _mta-sts record: senders ignore MTA-STS.")
    if not re.fullmatch(r"[A-Za-z0-9]{1,32}", tags.get("id", "")):
        problems.append("The id= tag is missing or invalid (1-32 letters and digits, changed on each policy update).")
    url = f"https://mta-sts.{domain}/.well-known/mta-sts.txt"
    result: Dict[str, Any] = {"found": True, "record": clip(records[0], 200), "policy_url": url}
    if time_left(30) < 8:
        warnings.append("The policy file was not fetched (out of time).")
        result.update(problems=problems, warnings=warnings, valid=False)
        return result
    try:
        page = fetch_public_url(url, max_bytes=64_000, max_redirects=2, timeout=8)
    except ToolError as exc:
        problems.append(f"The policy file could not be fetched: {clip(exc, 200)} Senders then ignore MTA-STS.")
        result.update(problems=problems, warnings=warnings, valid=False)
        return result
    if page.redirects:
        problems.append("The policy URL redirects; RFC 8461 forbids redirects, so senders ignore the policy.")
    if page.status != 200:
        problems.append(f"The policy URL answered HTTP {page.status} instead of 200.")
        result.update(problems=problems, warnings=warnings, valid=False)
        return result
    if "text/plain" not in page.headers.get("content-type", "").lower():
        warnings.append(f"The policy is served as '{clip(page.headers.get('content-type', 'no type'), 60)}', not "
                        "text/plain.")
    fields: Dict[str, List[str]] = {}
    for line in page.text(64_000).splitlines()[:200]:
        key, sep, value = line.partition(":")
        if sep:
            fields.setdefault(key.strip().lower(), []).append(value.strip())
    mode = (fields.get("mode") or [""])[0].lower()
    patterns = fields.get("mx", [])
    max_age_text = (fields.get("max_age") or [""])[0]
    if (fields.get("version") or [""])[0] != "STSv1":
        problems.append("The policy lacks 'version: STSv1'.")
    if mode not in ("enforce", "testing", "none"):
        problems.append("The policy's mode must be enforce, testing or none.")
    if mode in ("enforce", "testing") and not patterns:
        problems.append("The policy lists no mx: lines.")
    try:
        max_age = int(max_age_text)
        if max_age < 86400:
            warnings.append(f"max_age is {max_age} s; RFC 8461 suggests weeks (e.g. 604800 or more).")
    except ValueError:
        max_age = None
        problems.append("The policy's max_age is missing or not a number.")
    uncovered = [host for host in mx_hosts if not any(_mx_matches(host, p) for p in patterns)]
    if uncovered and mode in ("enforce", "testing"):
        problems.append(f"MX host(s) not covered by the policy's mx: lines: {', '.join(uncovered[:5])}"
                        + (" (senders will refuse to deliver to them)." if mode == "enforce" else "."))
    result.update({"mode": mode or None, "max_age": max_age, "mx_patterns": patterns[:10],
                   "valid": not problems, "problems": problems, "warnings": warnings})
    return result


def analyze_tls_rpt(texts: List[str]) -> Dict[str, Any]:
    records = [text for text in texts if _starts_with_version(text, "TLSRPTv1")]
    if not records:
        return {"found": False}
    rua = [u.strip() for u in _tags(records[0]).get("rua", "").split(",") if u.strip()]
    problems = [] if rua else ["The record has no rua= (where reports are sent)."]
    if len(records) > 1:
        problems.append("More than one TLS-RPT record.")
    return {"found": True, "record": clip(records[0], 200), "rua": rua[:4], "valid": not problems,
            "problems": problems}


def analyze_bimi(texts: List[str]) -> Dict[str, Any]:
    records = [text for text in texts if _starts_with_version(text, "BIMI1")]
    if not records:
        return {"found": False}
    tags = _tags(records[0])
    logo, certificate = tags.get("l", ""), tags.get("a", "")
    problems = []
    if logo and not logo.lower().startswith("https://"):
        problems.append("The logo (l=) must be an https:// URL to an SVG Tiny PS file.")
    return {"found": True, "record": clip(records[0], 300), "logo": clip(logo, 200) or None,
            "certificate": clip(certificate, 200) or None, "valid": not problems, "problems": problems}


def _mx_hosts(answer: Dict[str, Any]) -> Tuple[List[Dict[str, Any]], bool]:
    hosts: List[Dict[str, Any]] = []
    for record in answer["records"]:
        parts = record["data"].split()
        if len(parts) == 2 and parts[0].isdigit():
            hosts.append({"preference": int(parts[0]), "host": parts[1].lower()})
    null_mx = len(hosts) == 1 and hosts[0]["host"] in (".", "")
    return hosts, null_mx


def _provider(hosts: List[Dict[str, Any]]) -> Optional[str]:
    for entry in hosts:
        for suffix, name in MX_PROVIDERS:
            if entry["host"] == suffix or entry["host"].endswith("." + suffix):
                return name
    return None


class Email_Security_Tool(BaseTool):
    tool_category = "Security"
    load_with_all = False

    def __init__(self) -> None:
        super().__init__(
            tool_name="Email_Security_Tool",
            tool_description="Audits a domain's e-mail authentication and transport security from public DNS: MX, "
                             "SPF (syntax, qualifiers, recursive DNS-lookup count against the limit of 10), DMARC "
                             "(policy, pct, reports, alignment), DKIM (common selectors plus given ones, key size), "
                             "MTA-STS (record, HTTPS policy, MX coverage), TLS-RPT and BIMI, with an A-F grade and "
                             "concrete DNS fixes. It does not send or inspect e-mail; for raw DNS records use "
                             "DNS_Lookup_Tool.",
            tool_version="1.0.0",
            input_types={
                "domain": "str - The mail domain, e.g. 'example.com' (an e-mail address or URL is reduced to its "
                          "domain).",
                "selectors": "list[str] | str - Extra DKIM selectors to try, e.g. ['s2048'] (the s= tag of a "
                             "message's DKIM-Signature header). Common selectors (default, google, selector1, "
                             "selector2, k1, s1, s2, mail, dkim, smtp, mandrill, everlytickey1) are always tried.",
            },
            output_type="dict - {'domain', 'grade' ('A'-'F'), 'score' (0-100), 'summary', 'mx', 'spf', 'dmarc', "
                        "'dkim', 'mta_sts', 'tls_rpt', 'bimi', 'fixes': [{'priority', 'issue', 'fix'}], 'source'}; "
                        "{'error': ...} on failure.",
            demo_commands=[
                {"command": 'execution = tool.execute(domain="example.com")',
                 "description": "Grade the e-mail authentication of example.com."},
                {"command": 'execution = tool.execute(domain="jane@contoso.com", selectors=["s2048", "pm"])',
                 "description": "Check the domain of an address, also trying two DKIM selectors seen in its mail."},
            ],
            user_metadata={
                "limitation": "DKIM selectors cannot be enumerated: a domain may sign with a selector not tried here, "
                              "so 'not found' does not prove DKIM is off. Only DNS policy is checked, not whether real "
                              "mail passes (that needs a received message's Authentication-Results header). DMARC "
                              "inheritance uses an approximate organizational domain (no Public Suffix List). The "
                              "grade is a heuristic.",
                "best_practice": "Pass the selector from a real message's DKIM-Signature (s=) when you have one. "
                                 "After publishing fixes, re-run later (answers are cached for 2 minutes here and for "
                                 "the TTL by resolvers). Use DNS_Lookup_Tool for raw records and RDAP_Lookup_Tool for "
                                 "the registrar.",
            },
        )

    def execute(self, domain: str = "", selectors: Any = None) -> Dict[str, Any]:
        try:
            return self._run(domain, selectors)
        except ToolError as exc:
            return error_result(str(exc))
        except Exception as exc:  # never raise to the executor
            return error_result(f"The e-mail security check failed unexpectedly ({type(exc).__name__}: "
                                f"{clip(exc, 200)}).")

    # ------------------------------------------------------------------ #
    def _run(self, domain_input: Any, selectors_input: Any) -> Dict[str, Any]:
        if parse_ip(domain_input) is not None:
            return error_result("Give a domain name, not an IP address (e.g. domain='example.com').")
        domain = normalize_domain(domain_input, min_labels=2)
        selectors, skipped = self._selectors(selectors_input, domain)
        jobs: Dict[str, Tuple[str, str]] = {
            "mx": (domain, "MX"), "txt": (domain, "TXT"), "dmarc": (f"_dmarc.{domain}", "TXT"),
            "mta_sts": (f"_mta-sts.{domain}", "TXT"), "tls_rpt": (f"_smtp._tls.{domain}", "TXT"),
            "bimi": (f"default._bimi.{domain}", "TXT"),
        }
        for selector in selectors:
            jobs[f"dkim:{selector}"] = (f"{selector}._domainkey.{domain}", "TXT")
        answers = dict(zip(jobs, _parallel([lambda n=n, t=t: lookup(n, t) for n, t in jobs.values()]), strict=True))
        if isinstance(answers["txt"], Exception) and isinstance(answers["mx"], Exception):
            return error_result(f"DNS lookups for {domain} failed: {clip(answers['txt'], 300)}")
        base = answers["txt"] if not isinstance(answers["txt"], Exception) else answers["mx"]
        if base["status"] == "NXDOMAIN":
            return error_result(f"{domain} does not exist in DNS (NXDOMAIN); check the spelling.")

        def texts(key: str) -> List[str]:
            answer = answers.get(key)
            return [] if isinstance(answer, Exception) or answer is None else [r["data"] for r in answer["records"]]

        errors = [f"{jobs[k][0]} {jobs[k][1]}" for k, v in answers.items() if isinstance(v, Exception)]
        mx_answer = answers["mx"] if not isinstance(answers["mx"], Exception) else {"records": []}
        hosts, null_mx = _mx_hosts(mx_answer)
        mx: Dict[str, Any] = {"records": hosts[:10], "null_mx": null_mx}
        provider = _provider(hosts)
        if provider:
            mx["provider"] = provider
        if null_mx:
            mx["meaning"] = "Null MX (RFC 7505): the domain accepts no e-mail."
        elif not hosts:
            mx["meaning"] = "No MX records: the domain receives no e-mail (it may still send)."

        spf = analyze_spf(domain, texts("txt"))
        dmarc = analyze_dmarc(texts("dmarc"))
        if not dmarc["found"]:
            org = organizational_domain(domain)
            if org != domain:
                try:
                    inherited = analyze_dmarc([r["data"] for r in lookup(f"_dmarc.{org}", "TXT")["records"]])
                except ToolError:
                    inherited = {"found": False}
                if inherited["found"]:
                    dmarc = inherited
                    dmarc["inherited_from"] = org
                    dmarc["policy"] = dmarc["subdomain_policy"]
                    dmarc["meaning"] = (f"No record at _dmarc.{domain}; the organizational domain's subdomain policy "
                                        f"applies. " + DMARC_POLICIES.get(dmarc["policy"], ""))
        found_keys = []
        for selector in selectors:
            answer = answers.get(f"dkim:{selector}")
            if isinstance(answer, dict):
                entry = analyze_dkim_selector(selector, answer)
                if entry:
                    found_keys.append(entry)
        dkim: Dict[str, Any] = {"found": bool(found_keys), "keys": found_keys, "selectors_checked": selectors}
        if skipped:
            dkim["selectors_skipped"] = skipped
        if not found_keys:
            dkim["note"] = ("No DKIM key on the selectors tried. The domain may use another selector: find it in the "
                            "s= tag of a received message's DKIM-Signature header and pass it as selectors=[...].")
        mx_names = [] if null_mx else [entry["host"] for entry in hosts]
        mta_sts = analyze_mta_sts(domain, texts("mta_sts"), mx_names)
        tls_rpt = analyze_tls_rpt(texts("tls_rpt"))
        bimi = analyze_bimi(texts("bimi"))

        score, grade, fixes = self._grade(domain, hosts, null_mx, provider, spf, dmarc, dkim, mta_sts, tls_rpt, bimi)
        result: Dict[str, Any] = {
            "domain": domain, "grade": grade, "score": score,
            "summary": self._summary(spf, dmarc, dkim, mta_sts, tls_rpt, bimi, null_mx, hosts),
            "mx": mx, "spf": spf, "dmarc": dmarc, "dkim": dkim, "mta_sts": mta_sts, "tls_rpt": tls_rpt,
            "bimi": bimi, "fixes": fixes,
        }
        if errors:
            result["lookup_errors"] = errors[:8]
        result["source"] = ("DNS over HTTPS (cloudflare-dns.com, fallback dns.google)"
                            + ("; MTA-STS policy over HTTPS" if mta_sts.get("policy_url") else ""))
        return self._shrink(result)

    @staticmethod
    def _selectors(value: Any, domain: str) -> Tuple[List[str], List[str]]:
        chosen: List[str] = []
        skipped: List[str] = []
        for raw in _as_list(value) + DKIM_SELECTORS:
            text = raw.strip().lower()
            text = text.split("._domainkey", 1)[0]
            try:
                selector = normalize_domain(text)
                if len(f"{selector}._domainkey.{domain}") > 253:
                    raise ToolError("too long")
            except ToolError:
                skipped.append(clip(raw, 40))
                continue
            if selector not in chosen:
                chosen.append(selector)
        if len(chosen) > MAX_SELECTORS:
            skipped += chosen[MAX_SELECTORS:]
            chosen = chosen[:MAX_SELECTORS]
        return chosen, skipped[:10]

    @staticmethod
    def _summary(spf: Dict[str, Any], dmarc: Dict[str, Any], dkim: Dict[str, Any], mta_sts: Dict[str, Any],
                 tls_rpt: Dict[str, Any], bimi: Dict[str, Any], null_mx: bool, hosts: List[Dict[str, Any]]) -> str:
        parts = []
        if spf["found"]:
            parts.append(f"SPF {'ok' if spf['valid'] else 'broken'} ({spf.get('all') or 'no all'}, "
                         f"{spf['dns_lookups']}/{SPF_LOOKUP_LIMIT} lookups)")
        else:
            parts.append("no SPF")
        if dmarc["found"]:
            parts.append(f"DMARC p={dmarc['policy'] or 'invalid'}" + (f" pct={dmarc['pct']}" if dmarc["pct"] != 100
                                                                      else ""))
        else:
            parts.append("no DMARC")
        if dkim["found"]:
            keys = ", ".join(f"{k['selector']}" + (f" {k['key_bits']}-bit" if k.get("key_bits") else "")
                             + (" revoked" if k.get("revoked") else "") for k in dkim["keys"][:3])
            parts.append(f"DKIM found ({keys})")
        else:
            parts.append("DKIM not found on common selectors")
        if not null_mx and hosts:
            parts.append(f"MTA-STS {mta_sts.get('mode') or ('broken' if mta_sts['found'] else 'none')}")
            parts.append(f"TLS-RPT {'yes' if tls_rpt['found'] else 'no'}")
        parts.append(f"BIMI {'yes' if bimi['found'] else 'no'}")
        return "; ".join(parts) + "."

    @staticmethod
    def _grade(domain: str, hosts: List[Dict[str, Any]], null_mx: bool, provider: Optional[str],
               spf: Dict[str, Any], dmarc: Dict[str, Any], dkim: Dict[str, Any], mta_sts: Dict[str, Any],
               tls_rpt: Dict[str, Any], bimi: Dict[str, Any]) -> Tuple[int, str, List[Dict[str, str]]]:
        fixes: List[Dict[str, str]] = []
        cap = "A"
        points = 0
        possible = 0
        receives = bool(hosts) and not null_mx
        report = f"mailto:dmarc-reports@{domain}"

        def fix(priority: str, issue: str, how: str) -> None:
            fixes.append({"priority": priority, "issue": issue, "fix": how})

        def limit(letter: str) -> None:
            nonlocal cap
            cap = max(cap, letter, key=GRADES.index)

        # SPF: 25 points
        possible += 25
        include = SPF_INCLUDES.get(provider or "", "include:<your mail provider's SPF domain>")
        if not spf["found"]:
            limit("C")
            if null_mx:
                fix("high", "No SPF record.", f'Publish TXT at {domain}: "v=spf1 -all" (this domain sends no mail).')
            else:
                fix("high", "No SPF record: anyone can claim to send from this domain.",
                    f'Publish one TXT record at {domain}: "v=spf1 {include} ~all" listing every service that sends '
                    "your mail; tighten to -all once all senders are listed.")
        elif not spf["valid"]:
            limit("C")
            points += 5
            fix("high", "SPF is broken (permerror): " + clip(spf["problems"][0], 200),
                "Fix the record so receivers can evaluate it: one v=spf1 record, valid terms, at most 10 DNS lookups "
                "(remove unused includes or replace includes with ip4:/ip6: ranges).")
        else:
            points += 10
            qualifier = spf.get("effective_all") or spf.get("all")
            if qualifier == "-all":
                points += 15
            elif qualifier == "~all":
                points += 13
            elif qualifier == "+all":
                limit("F")
                fix("high", "SPF ends with +all, which authorizes every server on the internet.",
                    "Replace +all with ~all (or -all) after listing your real senders.")
            else:
                points += 3
                fix("medium", f"SPF ends with {qualifier or 'no all term'}: unlisted servers are not failed.",
                    "End the SPF record with ~all (or -all).")
        if spf.get("found") and spf.get("dns_lookups", 0) in (SPF_LOOKUP_LIMIT - 1, SPF_LOOKUP_LIMIT):
            fix("low", f"SPF uses {spf['dns_lookups']} of {SPF_LOOKUP_LIMIT} DNS lookups.",
                "Remove includes you no longer use before adding new senders.")

        # DMARC: 35 points
        possible += 35
        if not dmarc["found"] or not dmarc.get("policy"):
            limit("D")
            fix("high", "No valid DMARC record: spoofed mail using this domain is not rejected.",
                f'Publish TXT at _dmarc.{domain}: "v=DMARC1; p=none; rua={report}" to collect reports, then move to '
                "p=quarantine and p=reject once your legitimate mail passes.")
        else:
            policy = dmarc["policy"]
            points += {"reject": 25, "quarantine": 20}.get(policy, 8)
            if policy == "none":
                limit("C")
                fix("high" if not null_mx else "medium", "DMARC p=none only monitors; spoofed mail is still delivered.",
                    f'Move to enforcement: "v=DMARC1; p=quarantine; rua={report}", then p=reject, after the reports '
                    "show your senders pass SPF or DKIM alignment.")
            elif null_mx and policy != "reject":
                fix("medium", "This domain sends no mail but its DMARC policy is not reject.",
                    f'Use "v=DMARC1; p=reject" at _dmarc.{domain}.')
            points += 5 if dmarc["pct"] == 100 else 2
            if dmarc["pct"] != 100:
                fix("medium", f"DMARC pct={dmarc['pct']} applies the policy to only part of the failing mail.",
                    "Raise pct to 100 (or remove the pct tag).")
            if dmarc["rua"]:
                points += 5
            else:
                fix("medium", "DMARC has no rua= address, so you get no aggregate reports.",
                    f"Add rua={report} (or a DMARC reporting service's address).")
            if policy in ("quarantine", "reject") and dmarc["subdomain_policy"] == "none":
                fix("low", "sp=none leaves subdomains unprotected.", "Remove sp=none or set sp=quarantine/reject.")
            for problem in dmarc.get("problems", [])[:2]:
                fix("medium", "DMARC: " + problem, "Correct the DMARC record syntax.")

        if not null_mx:
            # DKIM: 20 points
            possible += 20
            usable = [k for k in dkim["keys"] if not k.get("revoked")]
            if usable:
                bits = [k.get("key_bits") or 0 for k in usable if k["key_type"] == "rsa"]
                if any(k["key_type"] == "ed25519" for k in usable) or (bits and max(bits) >= 2048):
                    points += 20
                elif bits and max(bits) >= 1024:
                    points += 14
                    fix("medium", "The DKIM key is 1024-bit.", "Rotate to a 2048-bit DKIM key at your mail provider.")
                elif bits and max(bits) > 0:
                    points += 5
                    limit("C")
                    fix("high", f"The DKIM key is only {max(bits)}-bit and can be forged.",
                        "Rotate to a 2048-bit DKIM key now.")
                else:
                    points += 14
                if any(k.get("testing") for k in usable):
                    fix("low", "A DKIM key is in testing mode (t=y).", "Remove t=y once signing works.")
            else:
                fix("medium", "No DKIM key found on common selectors.",
                    "Turn on DKIM signing at your mail provider and publish its key; if signing is already on, re-run "
                    "with selectors=['<the s= value from a DKIM-Signature header>'].")

        if receives:
            # MTA-STS: 10 points, TLS-RPT: 5 points
            possible += 15
            if mta_sts["found"] and mta_sts.get("valid") and mta_sts.get("mode") == "enforce":
                points += 10
            elif mta_sts["found"] and mta_sts.get("valid") and mta_sts.get("mode") == "testing":
                points += 6
                fix("low", "MTA-STS is in testing mode.", "Switch the policy to 'mode: enforce' once TLS-RPT reports "
                                                          "show no failures.")
            elif mta_sts["found"]:
                points += 2
                fix("medium", "MTA-STS is published but not working: "
                    + clip((mta_sts.get("problems") or ["mode is none"])[0], 200),
                    f"Serve a valid policy at https://mta-sts.{domain}/.well-known/mta-sts.txt (version: STSv1, mode, "
                    "mx: lines for every MX host, max_age) and change the id= in the _mta-sts record.")
            else:
                fix("low", "No MTA-STS: inbound mail can be downgraded to unencrypted SMTP.",
                    f'Publish TXT at _mta-sts.{domain}: "v=STSv1; id=1" and a policy at https://mta-sts.{domain}/'
                    ".well-known/mta-sts.txt with 'mode: testing', then 'mode: enforce'.")
            if tls_rpt["found"] and tls_rpt["valid"]:
                points += 5
            else:
                fix("low", "No TLS-RPT: you get no reports about failed TLS deliveries.",
                    f'Publish TXT at _smtp._tls.{domain}: "v=TLSRPTv1; rua=mailto:tls-reports@{domain}".')

        if not null_mx:
            # BIMI: 5 points (optional brand logo)
            possible += 5
            enforcing = dmarc.get("found") and dmarc.get("policy") in ("quarantine", "reject") and dmarc.get("pct") == 100
            if bimi["found"] and bimi["valid"]:
                points += 5
                if not enforcing:
                    fix("low", "BIMI is published but DMARC is not enforcing at pct=100, so no logo is shown.",
                        "Use p=quarantine or p=reject with pct=100.")
            elif enforcing:
                fix("low", "No BIMI record (optional brand logo in inboxes).",
                    f'Publish TXT at default._bimi.{domain}: "v=BIMI1; l=https://<your site>/logo.svg; a=<VMC/CMC '
                    'certificate URL>" (Gmail and Apple Mail need the certificate).')

        score = round(100 * points / possible) if possible else 0
        grade = next((letter for letter, floor in zip(GRADES, (90, 75, 60, 40, 0), strict=True) if score >= floor), "F")
        grade = max(grade, cap, key=GRADES.index)
        order = {"high": 0, "medium": 1, "low": 2}
        fixes.sort(key=lambda item: order[item["priority"]])
        return score, grade, fixes[:12]

    @staticmethod
    def _shrink(result: Dict[str, Any]) -> Dict[str, Any]:
        if _fits(result):
            return result
        result["spf"].pop("lookup_tree", None)
        for key in ("spf", "dmarc", "mta_sts", "bimi", "tls_rpt"):
            if result[key].get("record"):
                result[key]["record"] = clip(result[key]["record"], 160)
        if not _fits(result):
            result["fixes"] = result["fixes"][:6]
            result["dkim"]["selectors_checked"] = len(result["dkim"]["selectors_checked"])
        return result


# --------------------------------------------------------------------------- #
# RDAP_Lookup_Tool
# --------------------------------------------------------------------------- #
RDAP_BASE = "https://rdap.org"
RDAP_HEADERS = {"accept": "application/rdap+json, application/json"}
EPP_STATUSES = {
    "ok": "Normal state: no pending operations or locks.",
    "active": "Registered and active, with no restrictions reported.",
    "inactive": "No name servers are delegated, so the domain does not resolve.",
    "clientTransferProhibited": "Registrar lock: transfers to another registrar are refused until the owner unlocks "
                                "the domain (normal protection against hijacking).",
    "clientDeleteProhibited": "The registrar blocks deletion of the domain.",
    "clientUpdateProhibited": "The registrar blocks changes to contacts and name servers until it is unlocked.",
    "clientRenewProhibited": "The registrar blocks renewal (often a dispute or an account problem).",
    "clientHold": "The registrar has suspended the domain: it is removed from DNS and does not resolve (unpaid, "
                  "abuse, dispute or unverified contact details).",
    "serverTransferProhibited": "The registry refuses transfers (registry lock, a dispute, or a recent "
                                "registration or transfer).",
    "serverDeleteProhibited": "The registry blocks deletion (registry lock).",
    "serverUpdateProhibited": "The registry blocks changes (registry lock).",
    "serverRenewProhibited": "The registry blocks renewal.",
    "serverHold": "The registry has suspended the domain: it does not resolve (legal or policy action).",
    "pendingCreate": "The registration is being processed.",
    "pendingDelete": "The domain will be deleted within days and then released for anyone to register.",
    "pendingRenew": "A renewal is being processed.",
    "pendingRestore": "A restore from the redemption period is being processed.",
    "pendingTransfer": "A transfer to another registrar is in progress.",
    "pendingUpdate": "An update is being processed.",
    "addPeriod": "Grace period after the first registration (usually 5 days).",
    "autoRenewPeriod": "Grace period after an automatic renewal at expiry (up to 45 days): the owner can still "
                       "cancel or renew at the registrar.",
    "renewPeriod": "Grace period after an explicit renewal.",
    "transferPeriod": "Grace period after a transfer between registrars.",
    "redemptionPeriod": "The domain expired or was deleted and is in redemption (about 30 days): only the previous "
                        "owner can restore it, usually for a fee; it does not resolve.",
    "locked": "Locked against changes.",
    "transferProhibited": "Transfers are not allowed.",
    "updateProhibited": "Changes are not allowed.",
    "deleteProhibited": "Deletion is not allowed.",
    "renewProhibited": "Renewal is not allowed.",
    "validated": "The registry has validated this object's data.",
    "proxy": "The contact is a privacy/proxy service, not the real holder.",
    "private": "The data is private and not published.",
    "removed": "Some data was removed from the response.",
    "obscured": "Some data was altered or obscured in the response.",
    "associated": "The object is in use by another object (e.g. a name server used by domains).",
}
_STATUS_KEYS = {key.lower(): key for key in EPP_STATUSES}
_REDACTED = re.compile(r"redact|privacy|data protected|not disclosed|withheld|gdpr|non-public|statutory masking",
                       re.I)
RIR_NAMES = {"rdap.arin.net": "ARIN", "rdap.db.ripe.net": "RIPE NCC", "rdap.apnic.net": "APNIC",
             "rdap.lacnic.net": "LACNIC", "rdap.afrinic.net": "AFRINIC"}


def explain_status(status: Any) -> Dict[str, str]:
    text = str(status or "").strip()
    key = _STATUS_KEYS.get(re.sub(r"[\s_-]+", "", text).lower())
    if key:
        return {"status": key, "meaning": EPP_STATUSES[key]}
    return {"status": clip(text, 60), "meaning": "Not a standard EPP/RDAP status."}


def parse_date(value: Any) -> Optional[datetime]:
    match = re.match(r"^(\d{4})-(\d{2})-(\d{2})(?:[T ](\d{2}):(\d{2})(?::(\d{2}))?(?:\.\d+)?)?\s*(Z|[+-]\d{2}:?\d{2})?",
                     str(value or "").strip())
    if not match:
        return None
    year, month, day, hour, minute, second, zone = match.groups()
    offset = timezone.utc
    if zone and zone != "Z":
        sign = 1 if zone[0] == "+" else -1
        digits = zone[1:].replace(":", "")
        offset = timezone(sign * timedelta(hours=int(digits[:2]), minutes=int(digits[2:4] or 0)))
    try:
        return datetime(int(year), int(month), int(day), int(hour or 0), int(minute or 0), int(second or 0),
                        tzinfo=offset)
    except ValueError:
        return None


def _events(data: Dict[str, Any]) -> Dict[str, str]:
    out: Dict[str, str] = {}
    for event in data.get("events") or []:
        if isinstance(event, dict) and event.get("eventAction") and event.get("eventDate"):
            out.setdefault(str(event["eventAction"]).lower(), str(event["eventDate"]))
    return out


def _date_only(value: Optional[str]) -> Optional[str]:
    parsed = parse_date(value)
    return parsed.astimezone(timezone.utc).strftime("%Y-%m-%d") if parsed else None


def _walk_entities(data: Dict[str, Any], depth: int = 0) -> Iterator[Dict[str, Any]]:
    """Entities breadth-first: the top level first, then nested ones (abuse contacts often sit inside)."""
    level = [e for e in data.get("entities") or [] if isinstance(e, dict)]
    while level and depth < 4:
        yield from level
        level = [child for e in level for child in e.get("entities") or [] if isinstance(child, dict)]
        depth += 1


def _with_role(data: Dict[str, Any], role: str) -> List[Dict[str, Any]]:
    return [e for e in _walk_entities(data) if role in [str(r).lower() for r in e.get("roles") or []]]


def vcard(entity: Dict[str, Any]) -> Dict[str, Any]:
    """The useful jCard fields of an RDAP entity: name, organization, email, phone, country, address, url."""
    out: Dict[str, Any] = {}
    array = entity.get("vcardArray")
    if not (isinstance(array, list) and len(array) >= 2 and isinstance(array[1], list)):
        return out
    for prop in array[1]:
        if not (isinstance(prop, list) and len(prop) >= 4):
            continue
        name, params, value = str(prop[0]).lower(), prop[1] if isinstance(prop[1], dict) else {}, prop[3]
        if isinstance(value, list) and name != "adr":
            value = " ".join(str(v) for v in value if v)
        if name == "fn" and value:
            out.setdefault("name", clip(value, 120))
        elif name == "org" and value:
            out.setdefault("organization", clip(value, 120))
        elif name == "email" and value:
            out.setdefault("email", clip(value, 120))
        elif name == "tel" and value:
            out.setdefault("phone", clip(str(value).replace("tel:", ""), 40))
        elif name == "url" and value:
            out.setdefault("url", clip(value, 200))
        elif name == "adr":
            country = params.get("cc")
            if not country and isinstance(value, list) and len(value) >= 7 and value[6]:
                country = value[6]
            if country:
                out.setdefault("country", clip(country, 60))
            label = params.get("label")
            if label:
                out.setdefault("address", clip(" ".join(str(label).split()), 200))
            elif isinstance(value, list) and any(value):
                out.setdefault("address", clip(", ".join(str(v) for v in value if v and not isinstance(v, list)), 200))
    return out


def _contact(entity: Optional[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
    if not entity:
        return None
    card = vcard(entity)
    contact = {key: card[key] for key in ("email", "phone") if card.get(key)}
    return contact or None


def _abuse(data: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    for entity in _with_role(data, "abuse"):
        contact = _contact(entity)
        if contact:
            return contact
    return None


def _registrant(data: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    for entity in _with_role(data, "registrant"):
        card = vcard(entity)
        out = {key: card[key] for key in ("name", "organization", "country") if card.get(key)}
        redacted = any(_REDACTED.search(str(v)) for v in card.values()) or not (card.get("name") or
                                                                               card.get("organization"))
        out = {k: v for k, v in out.items() if not _REDACTED.search(str(v))}
        out["redacted"] = redacted
        return out
    return None


class RDAP_Lookup_Tool(BaseTool):
    tool_category = "Web"
    load_with_all = False

    def __init__(self) -> None:
        super().__init__(
            tool_name="RDAP_Lookup_Tool",
            tool_description="Looks up registration data via RDAP (the successor of WHOIS) through rdap.org, which "
                             "redirects to the authoritative registry. For a domain: registrar, registration, expiry "
                             "and last-changed dates with days until expiry, EPP statuses explained (e.g. "
                             "clientTransferProhibited), name servers, DNSSEC delegation and abuse contact. For an IP "
                             "address or CIDR: network range, name, country, organization and abuse contact. For an "
                             "ASN (e.g. 'AS13335'): name and holder. For DNS records use DNS_Lookup_Tool.",
            tool_version="1.0.0",
            input_types={
                "query": "str - A domain ('example.com'; subdomains and URLs are reduced to the registered domain), "
                         "a public IP address or CIDR ('8.8.8.8', '2606:4700::/32'), or an ASN ('AS13335' or "
                         "'13335').",
                "follow_registrar": "bool - For domains whose registry links a registrar RDAP record (e.g. .com, "
                                    ".net), also read it for the registrant's organization/country (default True).",
            },
            output_type="dict - domain: {'type': 'domain', 'domain', 'registrar', 'registered', 'expires', "
                        "'days_until_expiry', 'last_changed', 'statuses': [{'status', 'meaning'}], 'nameservers', "
                        "'dnssec', 'abuse_contact', 'registrant', 'warnings', 'source'}; ip: {'type': 'ip', "
                        "'network': {'name', 'handle', 'range', 'cidr', ...}, 'country', 'organization', "
                        "'abuse_contact', ...}; asn: {'type': 'asn', 'asn', 'name', 'organization', 'country'?, "
                        "...}; {'error': ...} on failure.",
            demo_commands=[
                {"command": 'execution = tool.execute(query="example.com")',
                 "description": "Registrar, expiry date, statuses and name servers of example.com."},
                {"command": 'execution = tool.execute(query="8.8.8.8")',
                 "description": "Which organization holds an IP address's network, and its abuse contact."},
                {"command": 'execution = tool.execute(query="AS13335")',
                 "description": "Holder of an autonomous system number."},
            ],
            user_metadata={
                "limitation": "Registrant names, e-mails and addresses are usually redacted (GDPR, ICANN policy); "
                              "the registrar's abuse contact is what is published. Some ccTLD registries (e.g. .de) "
                              "run no RDAP service and cannot be looked up here. Subdomains are reduced to the "
                              "registered domain with a heuristic (no Public Suffix List). Private and reserved IPs "
                              "and ASNs have no registration.",
                "best_practice": "Use it to check who registered a domain or holds an IP range, when a domain "
                                 "expires, and where to report abuse. Pair with DNS_Lookup_Tool (current records) "
                                 "and Email_Security_Tool (mail authentication).",
            },
        )

    def execute(self, query: str = "", follow_registrar: Any = True) -> Dict[str, Any]:
        try:
            return self._run(query, _as_bool(follow_registrar))
        except ToolError as exc:
            return error_result(str(exc))
        except Exception as exc:  # never raise to the executor
            return error_result(f"RDAP lookup failed unexpectedly ({type(exc).__name__}: {clip(exc, 200)}).")

    # ------------------------------------------------------------------ #
    def _run(self, query: Any, follow_registrar: bool) -> Dict[str, Any]:
        text = str(query or "").strip()
        if not text:
            return error_result("Give a domain ('example.com'), an IP address ('8.8.8.8') or an ASN ('AS13335').")
        if len(text) > 300:
            return error_result("The query is too long; give one domain, IP address or ASN.")
        asn_match = re.fullmatch(r"(?:AS)?\s*(\d{1,10})", text, re.I)
        if asn_match:
            return self._asn(int(asn_match.group(1)))
        network = self._network(text)
        if network is not None:
            return self._ip(network)
        return self._domain(text, follow_registrar)

    @staticmethod
    def _network(text: str) -> Optional[Any]:
        candidate = text.strip().strip("[]")
        try:
            if "/" in candidate:
                return ipaddress.ip_network(candidate, strict=False)
            return ipaddress.ip_address(candidate.split("%", 1)[0])
        except ValueError:
            return None

    @staticmethod
    def _fetch(path: str, missing: str) -> Dict[str, Any]:
        """RDAP JSON from rdap.org (following its redirect to the registry); ToolError with a clear message."""
        body = http_get(f"{RDAP_BASE}/{path}", headers=RDAP_HEADERS, as_json=False, ok_statuses=(200, 404),
                        cache_ttl=RDAP_CACHE_TTL)
        if not str(body or "").strip():
            raise ToolError(missing)
        try:
            data = json.loads(body)
        except ValueError:
            raise ToolError("The RDAP server did not return JSON.") from None
        if not isinstance(data, dict):
            raise ToolError("The RDAP server returned an unexpected answer.")
        if "errorCode" in data and "objectClassName" not in data:
            title = " ".join(str(x) for x in [data.get("title")] + list(data.get("description") or []) if x)
            if "no rdap service" in title.lower():
                raise ToolError("NO_SERVICE")
            if str(data.get("errorCode")) == "404":
                raise ToolError(missing)
            raise ToolError(f"The RDAP server answered {data.get('errorCode')}: {clip(title, 200)}")
        return data

    @staticmethod
    def _source(data: Dict[str, Any], fallback: str) -> str:
        for link in data.get("links") or []:
            if isinstance(link, dict) and link.get("rel") == "self" and link.get("href"):
                return str(link["href"])
        return fallback

    # Domains ----------------------------------------------------------- #
    def _domain(self, text: str, follow_registrar: bool) -> Dict[str, Any]:
        domain = normalize_domain(text, min_labels=2)
        registered = organizational_domain(domain)
        candidates = [registered] + ([domain] if registered != domain else [])
        tld = domain.rsplit(".", 1)[-1]
        data = None
        looked_up = registered
        for candidate in candidates:
            try:
                data = self._fetch(f"domain/{candidate}", "NOT_FOUND")
                looked_up = candidate
                break
            except ToolError as exc:
                if str(exc) == "NO_SERVICE":
                    return error_result(f"No RDAP service is registered for .{tld} (IANA bootstrap), so this registry "
                                        "cannot be queried here; it may only offer WHOIS or a web lookup.")
                if str(exc) != "NOT_FOUND":
                    raise
        if data is None:
            return error_result(f"The .{tld} registry has no record of {registered}: it is probably not registered "
                                "(available), or the registry withholds it.", domain=registered)
        events = _events(data)
        result: Dict[str, Any] = {"query": clip(text, 120), "type": "domain",
                                  "domain": str(data.get("ldhName") or looked_up).lower()}
        if looked_up != domain:
            result["note"] = f"RDAP covers registered domains, so {looked_up} was looked up for {domain}."
        if data.get("unicodeName") and str(data["unicodeName"]).lower() != result["domain"]:
            result["unicode_name"] = data["unicodeName"]
        registrars = _with_role(data, "registrar")
        if registrars:
            card = vcard(registrars[0])
            registrar: Dict[str, Any] = {"name": card.get("name") or card.get("organization")}
            for public_id in registrars[0].get("publicIds") or []:
                if isinstance(public_id, dict) and "iana" in str(public_id.get("type", "")).lower():
                    registrar["iana_id"] = public_id.get("identifier")
            if card.get("url"):
                registrar["url"] = card["url"]
            result["registrar"] = registrar
        expires = events.get("expiration") or events.get("registrar expiration")
        result["registered"] = _date_only(events.get("registration"))
        result["expires"] = _date_only(expires)
        expiry = parse_date(expires)
        warnings: List[str] = []
        if expiry:
            days = (expiry - datetime.now(timezone.utc)).days
            result["days_until_expiry"] = days
            if days < 0:
                warnings.append(f"Expired {-days} days ago: the domain may be in its grace or redemption period.")
            elif days <= 30:
                warnings.append(f"Expires in {days} days: renew it soon.")
        result["last_changed"] = _date_only(events.get("last changed"))
        statuses = [explain_status(s) for s in (data.get("status") or [])[:12]]
        result["statuses"] = statuses
        names = {s["status"] for s in statuses}
        for status in ("clientHold", "serverHold", "redemptionPeriod", "pendingDelete", "inactive"):
            if status in names:
                warnings.append(f"{status}: {EPP_STATUSES[status]}")
        if names and not names & {"clientTransferProhibited", "serverTransferProhibited", "transferProhibited"} \
                and not names & {"redemptionPeriod", "pendingDelete"}:
            warnings.append("No transfer lock (clientTransferProhibited) is set; ask the registrar to lock the domain.")
        result["nameservers"] = [str(ns.get("ldhName", "")).lower().rstrip(".") for ns in (data.get("nameservers") or [])[:13]
                                 if isinstance(ns, dict) and ns.get("ldhName")]
        result["dnssec"] = self._dnssec(data.get("secureDNS"))
        abuse = _abuse(data)
        registrant = _registrant(data)
        related = self._registrar_link(data)
        if related:
            result["registrar_rdap"] = {"url": related}
            if follow_registrar and time_left(30) > 10:
                try:
                    extra = self._registrar_record(related)
                    result["registrar_rdap"]["fetched"] = True
                    registrant = _registrant(extra) or registrant
                    abuse = abuse or _abuse(extra)
                except ToolError as exc:
                    result["registrar_rdap"]["error"] = clip(exc, 200)
        if abuse:
            result["abuse_contact"] = abuse
        if not registrant or registrant.get("redacted"):
            note = ("Registrant contact data is redacted or not published (normal under GDPR and ICANN's "
                    "registration data policy). To reach the holder, use the registrar's abuse contact or its web "
                    "contact form.")
            result["registrant"] = {**{k: v for k, v in (registrant or {}).items() if k != "redacted"}, "note": note}
        else:
            result["registrant"] = {k: v for k, v in registrant.items() if k != "redacted"}
        redacted = [clip((item.get("name") or {}).get("type") or (item.get("name") or {}).get("description"), 60)
                    for item in data.get("redacted") or [] if isinstance(item, dict) and item.get("name")]
        if redacted:
            result["redacted_fields"] = redacted[:8]
        if warnings:
            result["warnings"] = warnings
        result["source"] = self._source(data, f"{RDAP_BASE}/domain/{looked_up}")
        return result

    @staticmethod
    def _dnssec(secure: Any) -> Dict[str, Any]:
        if not isinstance(secure, dict):
            return {"signed": None, "meaning": "The registry did not report DNSSEC data."}
        signed = bool(secure.get("delegationSigned"))
        out: Dict[str, Any] = {"signed": signed}
        ds = []
        for item in (secure.get("dsData") or [])[:4]:
            if isinstance(item, dict):
                ds.append({"key_tag": item.get("keyTag"),
                           "algorithm": DNSSEC_ALGORITHMS.get(item.get("algorithm"), item.get("algorithm")),
                           "digest_type": DS_DIGESTS.get(item.get("digestType"), item.get("digestType"))})
        if ds:
            out["ds"] = ds
        out["meaning"] = ("The parent zone holds a DS record: DNSSEC is enabled for this domain." if signed else
                          "The delegation is not signed: DNSSEC is not enabled at the registry.")
        return out

    @staticmethod
    def _registrar_link(data: Dict[str, Any]) -> Optional[str]:
        own = RDAP_Lookup_Tool._source(data, "")
        for link in data.get("links") or []:
            if not isinstance(link, dict) or link.get("rel") != "related":
                continue
            href = str(link.get("href") or "")
            kind = str(link.get("type") or "")
            if href.startswith("https://") and href != own and ("rdap" in kind or "/domain/" in href.lower()):
                return href
        return None

    @staticmethod
    def _registrar_record(url: str) -> Dict[str, Any]:
        page = fetch_public_url(url, headers={"accept": "application/rdap+json"}, max_bytes=1_000_000, timeout=8)
        if page.status != 200:
            raise ToolError(f"The registrar's RDAP server answered HTTP {page.status}.")
        try:
            data = json.loads(page.text())
        except ValueError:
            raise ToolError("The registrar's RDAP server did not return JSON.") from None
        if not isinstance(data, dict):
            raise ToolError("The registrar's RDAP server returned an unexpected answer.")
        return data

    # IP networks ------------------------------------------------------- #
    def _ip(self, network: Any) -> Dict[str, Any]:
        is_net = isinstance(network, (ipaddress.IPv4Network, ipaddress.IPv6Network))
        address = network.network_address if is_net else network
        if not address.is_global or address.is_multicast:
            return error_result(f"{network} is a special-purpose address (private, loopback, link-local, multicast, "
                                "documentation, carrier-grade NAT or reserved). It is not registered to an "
                                "organization, so RDAP has no record; look up a public address instead.")
        path = f"ip/{network.network_address}/{network.prefixlen}" if is_net else f"ip/{network}"
        data = self._fetch(path, f"No registry has a record of {network}.")
        events = _events(data)
        start, end = data.get("startAddress"), data.get("endAddress")
        cidrs = []
        for item in data.get("cidr0_cidrs") or []:
            if isinstance(item, dict) and item.get("length") is not None:
                prefix = item.get("v4prefix") or item.get("v6prefix")
                if prefix:
                    cidrs.append(f"{prefix}/{item['length']}")
        if not cidrs and start and end:
            try:
                cidrs = [str(n) for n in ipaddress.summarize_address_range(ipaddress.ip_address(start),
                                                                            ipaddress.ip_address(end))][:8]
            except (ValueError, TypeError):
                cidrs = []
        registrant = (_with_role(data, "registrant") or [None])[0]
        card = vcard(registrant) if registrant else {}
        source = self._source(data, f"{RDAP_BASE}/{path}")
        result: Dict[str, Any] = {
            "query": str(network), "type": "ip",
            "network": {"name": data.get("name"), "handle": data.get("handle"),
                        "range": f"{start} - {end}" if start and end else None, "cidr": cidrs[:8],
                        "type": data.get("type"), "ip_version": data.get("ipVersion"),
                        "parent_handle": data.get("parentHandle")},
            "country": data.get("country") or card.get("country"),
            "organization": card.get("organization") or card.get("name"),
        }
        if card.get("address"):
            result["organization_address"] = card["address"]
        origin = data.get("arin_originas0_originautnums")
        if origin:
            result["origin_asns"] = [f"AS{n}" for n in origin[:6]]
        abuse = _abuse(data)
        if abuse:
            result["abuse_contact"] = abuse
        result["statuses"] = [explain_status(s)["status"] for s in (data.get("status") or [])[:6]]
        result["registered"] = _date_only(events.get("registration"))
        result["last_changed"] = _date_only(events.get("last changed"))
        result["registry"] = RIR_NAMES.get(urlsplit(source).netloc, urlsplit(source).netloc or None)
        result["source"] = source
        return result

    # ASNs -------------------------------------------------------------- #
    def _asn(self, asn: int) -> Dict[str, Any]:
        if not 0 < asn < 4294967295:
            return error_result(f"AS{asn} is not a valid ASN (1 to 4294967294).")
        if 64512 <= asn <= 65534 or 4200000000 <= asn <= 4294967294 or asn in (23456, 65535) \
                or 64496 <= asn <= 64511 or 65536 <= asn <= 65551:
            return error_result(f"AS{asn} is a private-use, documentation or reserved ASN; it is not registered to "
                                "an organization.")
        data = self._fetch(f"autnum/{asn}", f"No registry has a record of AS{asn}: it is probably unallocated.")
        events = _events(data)
        registrant = (_with_role(data, "registrant") or [None])[0]
        card = vcard(registrant) if registrant else {}
        source = self._source(data, f"{RDAP_BASE}/autnum/{asn}")
        result: Dict[str, Any] = {"query": f"AS{asn}", "type": "asn", "asn": asn, "handle": data.get("handle"),
                                  "name": data.get("name"),
                                  "organization": card.get("organization") or card.get("name")}
        if data.get("startAutnum") and data.get("endAutnum") and data["startAutnum"] != data["endAutnum"]:
            result["block"] = f"AS{data['startAutnum']} - AS{data['endAutnum']}"
        country = data.get("country") or card.get("country")
        if country:
            result["country"] = country
        if card.get("address"):
            result["organization_address"] = card["address"]
        abuse = _abuse(data)
        if abuse:
            result["abuse_contact"] = abuse
        result["statuses"] = [explain_status(s)["status"] for s in (data.get("status") or [])[:6]]
        result["registered"] = _date_only(events.get("registration"))
        result["last_changed"] = _date_only(events.get("last changed"))
        result["registry"] = RIR_NAMES.get(urlsplit(source).netloc, urlsplit(source).netloc or None)
        result["source"] = source
        return result
