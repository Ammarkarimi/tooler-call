"""Web security checks: HTTP security headers, TLS certificates and Certificate Transparency logs.

* :class:`Security_Headers_Tool` fetches one page (GET, first 32 KB, through :func:`fetch_public_url`) and grades its
  security headers A+ to F: HSTS, Content-Security-Policy, framing, MIME sniffing, Referrer-Policy,
  Permissions-Policy, cross-origin policies, cookie flags, CORS, version leaks and the HTTP to HTTPS redirect. It sends
  an ``Origin: https://cors-check.invalid`` header to see whether the server reflects arbitrary origins.
* :class:`TLS_Certificate_Tool` opens a TLS connection with the standard library (``socket`` + ``ssl``) to a host that
  resolves only to public addresses and reports the certificate (decoded by a small built-in DER parser), the
  negotiated protocol and cipher and any verification error; optionally which TLS versions the server accepts.
* :class:`Certificate_Transparency_Tool` searches crt.sh for certificates logged for a domain and summarizes the
  subdomains, issuers and validity. crt.sh is free and needs no key, but it is slow and often overloaded (502/timeouts);
  at most 2,000 rows per query are read and successful answers are cached for an hour.

No API keys are needed. Each call sends one to a handful of ordinary requests (no scanning).
"""

from __future__ import annotations

import contextvars
import hashlib
import ipaddress
import json
import re
import socket
import ssl
import threading
import time
import warnings
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional, Sequence, Tuple
from urllib.parse import quote, urlsplit

from bs4 import BeautifulSoup

from ..base import BaseTool, time_left
from ._common import ToolError, clip, error_result, fetch_public_url, is_public_address

PROBE_ORIGIN = "https://cors-check.invalid"
ONE_YEAR = 31_536_000
HALF_YEAR = 15_768_000


def _utcnow() -> datetime:
    """The current time (tests replace this)."""
    return datetime.now(timezone.utc)


def _as_bool(value: Any, default: bool) -> bool:
    if value is None or value == "":
        return default
    if isinstance(value, str):
        return value.strip().lower() not in ("false", "0", "no", "off", "none")
    return bool(value)


def _as_int(value: Any, default: int, low: int, high: int) -> int:
    try:
        number = int(float(str(value).strip())) if value not in (None, "") else default
    except (TypeError, ValueError):
        number = default
    return max(low, min(number, high))


# =========================================================================== #
# Security headers
# =========================================================================== #
ECHOED_HEADERS = [
    "strict-transport-security", "content-security-policy", "content-security-policy-report-only",
    "x-content-type-options", "x-frame-options", "referrer-policy", "permissions-policy", "feature-policy",
    "cross-origin-opener-policy", "cross-origin-embedder-policy", "cross-origin-resource-policy",
    "access-control-allow-origin", "access-control-allow-credentials", "x-xss-protection", "server",
    "x-powered-by", "x-aspnet-version", "x-aspnetmvc-version", "x-generator", "x-backend-server",
]
LEAK_HEADERS = ["x-powered-by", "x-aspnet-version", "x-aspnetmvc-version", "x-generator", "x-backend-server"]
GOOD_REFERRER = {"no-referrer", "same-origin", "strict-origin", "strict-origin-when-cross-origin"}
OK_REFERRER = {"origin", "origin-when-cross-origin"}
WEAK_REFERRER = {"no-referrer-when-downgrade", "unsafe-url"}
GRADES = [(95, "A+"), (85, "A"), (70, "B"), (55, "C"), (40, "D"), (0, "F")]
GRADE_ORDER = [g for _, g in GRADES]
# A token that starts a new cookie in a comma-joined Set-Cookie header ("a=1; Path=/, b=2").
_COOKIE_SPLIT = re.compile(r",\s*(?=[!#$%&'*+\-.^_`|~0-9A-Za-z]+=)")
_VERSION = re.compile(r"\d+\.\d+")
CSP_FALLBACK = {"script-src": ["script-src", "default-src"], "object-src": ["object-src", "default-src"],
                "style-src": ["style-src", "default-src"]}
BROAD_SOURCES = {"*", "http:", "https:", "data:"}


def parse_csp(value: str) -> List[Dict[str, List[str]]]:
    """A CSP header as a list of policies (comma-separated), each ``{directive: [sources]}``."""
    policies: List[Dict[str, List[str]]] = []
    for policy_text in clip(value or "", 20000).split(","):
        directives: Dict[str, List[str]] = {}
        for part in policy_text.split(";"):
            tokens = part.strip().split()
            if not tokens:
                continue
            name = tokens[0].lower()
            if name not in directives:  # browsers ignore repeated directives
                directives[name] = tokens[1:]
        if directives:
            policies.append(directives)
    return policies


def _effective(policy: Dict[str, List[str]], directive: str) -> Optional[List[str]]:
    for name in CSP_FALLBACK.get(directive, [directive]):
        if name in policy:
            return policy[name]
    return None


def _script_weaknesses(sources: Sequence[str]) -> Dict[str, List[str]]:
    """What one script-src list allows: unsafe-inline (unless nonces/hashes cancel it), unsafe-eval, broad sources."""
    low = [s.lower() for s in sources]
    if low == ["'none'"]:
        return {}
    nonce_or_hash = any(s.startswith(("'nonce-", "'sha256-", "'sha384-", "'sha512-")) for s in low)
    strict_dynamic = "'strict-dynamic'" in low
    weak: Dict[str, List[str]] = {}
    if "'unsafe-inline'" in low and not nonce_or_hash and not strict_dynamic:
        weak["unsafe-inline"] = ["'unsafe-inline'"]
    if "'unsafe-eval'" in low:
        weak["unsafe-eval"] = ["'unsafe-eval'"]
    broad = [s for s in sources if s.lower() in BROAD_SOURCES or s.lower().startswith("http://")]
    if broad and not strict_dynamic:
        weak["broad"] = broad[:5]
    return weak


def analyze_csp(policies: List[Dict[str, List[str]]], via_meta: bool = False) -> Dict[str, Any]:
    """Checks on the enforced policies. A weakness counts only if every policy that restricts scripts has it."""
    restricting = [p for p in policies if _effective(p, "script-src") is not None]
    issues: List[str] = []
    if not restricting:
        script = {"unsafe-inline": ["(no script-src or default-src)"], "unsafe-eval": [], "broad": []}
        issues.append("No script-src or default-src: scripts from anywhere are allowed, so the policy does not stop XSS.")
    else:
        per_policy = [_script_weaknesses(_effective(p, "script-src") or []) for p in restricting]
        script = {key: per_policy[0][key] for key in ("unsafe-inline", "unsafe-eval", "broad")
                  if all(key in w for w in per_policy)}
        if "unsafe-inline" in script:
            issues.append("script-src allows 'unsafe-inline' without nonces or hashes: injected inline scripts run.")
        if "unsafe-eval" in script:
            issues.append("script-src allows 'unsafe-eval' (eval(), new Function()).")
        if "broad" in script:
            issues.append(f"script-src allows broad or insecure sources: {', '.join(script['broad'])}.")
    object_none = any([s.lower() for s in (_effective(p, "object-src") or [])] == ["'none'"] for p in policies)
    base_uri = any("base-uri" in p for p in policies)
    frame_ancestors = (not via_meta) and any("frame-ancestors" in p for p in policies)
    if not object_none:
        issues.append("object-src is not 'none' (directly or through default-src): plugins can load.")
    if not base_uri:
        issues.append("No base-uri: an injected <base> tag can redirect relative script URLs.")
    if not frame_ancestors:
        issues.append("frame-ancestors is ignored in a <meta> CSP." if via_meta and any("frame-ancestors" in p for p in policies)
                      else "No frame-ancestors: framing is not controlled by CSP.")
    if not any("default-src" in p for p in policies):
        issues.append("No default-src: directives you did not list (connect-src, img-src, ...) are unrestricted.")
    style = [p for p in policies if _effective(p, "style-src") is not None]
    if style and all("'unsafe-inline'" in [s.lower() for s in (_effective(p, "style-src") or [])] for p in style):
        issues.append("style-src allows 'unsafe-inline' (common; lower risk than scripts).")
    points = 6
    points += 0 if "unsafe-inline" in script else 5
    points += 0 if "unsafe-eval" in script else 3
    points += 0 if "broad" in script else 2
    points += 2 if object_none else 0
    points += 1 if base_uri else 0
    points += 1 if frame_ancestors else 0
    return {"points": points, "script": script, "object_none": object_none, "base_uri": base_uri,
            "frame_ancestors": frame_ancestors, "issues": issues}


def parse_hsts(value: str) -> Dict[str, Any]:
    first = (value or "").split(",")[0]
    max_age: Optional[int] = None
    include = preload = False
    for part in first.split(";"):
        key, _, val = part.strip().partition("=")
        key = key.strip().lower()
        if key == "max-age":
            try:
                max_age = int(val.strip().strip('"'))
            except ValueError:
                max_age = None
        elif key == "includesubdomains":
            include = True
        elif key == "preload":
            preload = True
    return {"max_age": max_age, "include_subdomains": include, "preload": preload}


def split_set_cookie(value: str) -> List[str]:
    """Split a Set-Cookie header that ``requests`` joined with ', ' (dates in Expires contain commas too)."""
    return [part.strip() for part in _COOKIE_SPLIT.split(value or "") if part.strip()]


def analyze_cookie(text: str, https: bool) -> Dict[str, Any]:
    parts = text.split(";")
    name = parts[0].split("=", 1)[0].strip()
    attrs: Dict[str, str] = {}
    for part in parts[1:]:
        key, _, val = part.strip().partition("=")
        attrs[key.strip().lower()] = val.strip()
    secure, httponly = "secure" in attrs, "httponly" in attrs
    samesite = attrs.get("samesite", "").capitalize() or None
    issues: List[str] = []
    if not secure:
        issues.append("no Secure flag" + ("" if https else " (the site is not HTTPS)"))
    if not httponly:
        issues.append("no HttpOnly (readable by JavaScript)")
    if samesite is None:
        issues.append("no SameSite (browsers default to Lax)")
    elif samesite == "None" and not secure:
        issues.append("SameSite=None without Secure is rejected by browsers")
    lowered = name.lower()
    if lowered.startswith("__host-") and (not secure or attrs.get("path") != "/" or "domain" in attrs):
        issues.append("__Host- prefix needs Secure, Path=/ and no Domain")
    elif lowered.startswith("__secure-") and not secure:
        issues.append("__Secure- prefix needs Secure")
    return {"name": clip(name, 60), "secure": secure, "httponly": httponly, "samesite": samesite,
            "domain": attrs.get("domain") or None, "issues": issues}


def _meta_csp(body_text: str) -> List[str]:
    if "http-equiv" not in body_text.lower():
        return []
    soup = BeautifulSoup(body_text, "html.parser")
    found = []
    for meta in soup.find_all("meta"):
        if str(meta.get("http-equiv", "")).strip().lower() == "content-security-policy" and meta.get("content"):
            found.append(str(meta.get("content")))
    return found[:3]


def _check(name: str, points: float, maximum: int, detail: str, status: Optional[str] = None) -> Dict[str, Any]:
    points = max(0, min(round(points), maximum))
    if status is None:
        status = "pass" if points == maximum else "fail" if points == 0 else "warn"
    return {"check": name, "points": points, "max": maximum, "status": status, "detail": detail}


def _rec(priority: str, action: str, header: str, why: str) -> Dict[str, str]:
    return {"priority": priority, "action": action, "header": header, "why": why}


def grade_headers(final_url: str, status: int, headers: Dict[str, str], body_text: str = "",
                  redirect_check: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    """Score the security headers of one response (lower-cased header names). Pure function, no network."""
    h = {k.lower(): str(v) for k, v in headers.items()}
    https = final_url.lower().startswith("https://")
    checks: List[Dict[str, Any]] = []
    recs: List[Dict[str, str]] = []
    notes: List[str] = []
    caps: List[Tuple[str, str]] = []

    # HTTPS and redirect ---------------------------------------------------- #
    checks.append(_check("HTTPS", 5 if https else 0, 5, "The page is served over HTTPS." if https
                         else "The final page is plain HTTP: traffic can be read and changed in transit."))
    if not https:
        caps.append(("C", "not served over HTTPS"))
        recs.append(_rec("high", "change", "Serve the site over HTTPS and redirect http:// with a 301",
                         "Without TLS no other header can be trusted."))
    rc = redirect_check or {"status": "not_checked", "detail": "Not checked."}
    rc_points = {"redirects": 5, "unreachable": 5, "not_checked": 5, "no_redirect": 0}.get(rc["status"], 0)
    checks.append(_check("HTTP to HTTPS redirect", rc_points, 5, rc["detail"],
                         status="info" if rc["status"] in ("not_checked", "unreachable") else None))
    if rc["status"] == "no_redirect" and https:
        recs.append(_rec("high", "change", "Redirect http:// to https:// with 301 on the same host",
                         "Visitors who type the bare domain stay on unencrypted HTTP."))

    # HSTS ------------------------------------------------------------------ #
    hsts_raw = h.get("strict-transport-security")
    hsts_rec = "Strict-Transport-Security: max-age=63072000; includeSubDomains; preload"
    if not https:
        checks.append(_check("Strict-Transport-Security", 0, 20, "HSTS only works on HTTPS responses."))
    elif not hsts_raw:
        checks.append(_check("Strict-Transport-Security", 0, 20, "Missing: browsers may still try plain HTTP first."))
        recs.append(_rec("high", "add", hsts_rec, "Forces HTTPS for every later visit (add preload once the whole "
                                                  "domain, subdomains included, is HTTPS-only)."))
    else:
        hsts = parse_hsts(hsts_raw)
        age = hsts["max_age"]
        if age is None:
            points, detail = 0, "Invalid: no readable max-age."
        elif age <= 0:
            points, detail = 0, "max-age=0 turns HSTS off."
        else:
            points = 15 if age >= ONE_YEAR else 10 if age >= HALF_YEAR else 5
            points += (3 if hsts["include_subdomains"] else 0) + (2 if hsts["preload"] else 0)
            detail = (f"max-age={age} ({age // 86400} days)"
                      f"{', includeSubDomains' if hsts['include_subdomains'] else ''}"
                      f"{', preload' if hsts['preload'] else ''}.")
            if hsts["preload"] and not (age >= ONE_YEAR and hsts["include_subdomains"]):
                detail += " preload is set but the preload list needs max-age >= 31536000 and includeSubDomains."
        checks.append(_check("Strict-Transport-Security", points, 20, detail))
        if points < 20:
            recs.append(_rec("high" if points < 15 else "low", "change", hsts_rec,
                             "Use at least one year, cover subdomains, and add preload when ready."))

    # CSP ------------------------------------------------------------------- #
    csp_raw = h.get("content-security-policy", "")
    csp_ro = h.get("content-security-policy-report-only", "")
    meta = _meta_csp(body_text) if not csp_raw else []
    csp_info: Dict[str, Any] = {"source": None}
    strict_csp = ("Content-Security-Policy: default-src 'self'; script-src 'nonce-{RANDOM}' 'strict-dynamic'; "
                  "object-src 'none'; base-uri 'self'; frame-ancestors 'self'; form-action 'self'")
    if csp_raw or meta:
        via_meta = not csp_raw
        policies = parse_csp(csp_raw) if csp_raw else [p for m in meta for p in parse_csp(m)]
        result = analyze_csp(policies, via_meta=via_meta)
        csp_info = {"source": "meta tag" if via_meta else "header", "policies": len(policies),
                    "directives": {name: clip(" ".join(sources), 160) for name, sources in
                                   list(policies[0].items())[:20]} if policies else {},
                    "issues": result["issues"]}
        checks.append(_check("Content-Security-Policy", result["points"], 20,
                             ("Enforced via <meta>. " if via_meta else "Enforced. ")
                             + (" ".join(result["issues"][:3]) or "Strong policy.")))
        if "unsafe-inline" in result["script"] or "broad" in result["script"]:
            recs.append(_rec("high", "change", "Content-Security-Policy: script-src 'nonce-{RANDOM}' "
                             "'strict-dynamic'; object-src 'none'; base-uri 'self'",
                             "Replace 'unsafe-inline' and broad sources with a fresh nonce per response."))
        if "unsafe-eval" in result["script"]:
            recs.append(_rec("medium", "change", "Remove 'unsafe-eval' from script-src",
                             "eval() turns injected strings into code."))
        missing = [d for d, ok in (("object-src 'none'", result["object_none"]), ("base-uri 'self'", result["base_uri"]),
                                   ("frame-ancestors 'self'", result["frame_ancestors"])) if not ok]
        if missing:
            recs.append(_rec("medium", "add", "Add to the CSP: " + "; ".join(missing),
                             "Closes plugin, <base> injection and framing gaps."))
    elif csp_ro:
        policies = parse_csp(csp_ro)
        result = analyze_csp(policies)
        csp_info = {"source": "report-only header", "policies": len(policies), "issues": result["issues"]}
        checks.append(_check("Content-Security-Policy", 2, 20, "Only Content-Security-Policy-Report-Only: violations "
                                                              "are reported but nothing is blocked."))
        recs.append(_rec("high", "change", "Rename Content-Security-Policy-Report-Only to Content-Security-Policy "
                         "once the reports are clean", "A report-only policy does not stop attacks."))
    else:
        checks.append(_check("Content-Security-Policy", 0, 20, "Missing: nothing limits what scripts can run (XSS)."))
        recs.append(_rec("high", "add", strict_csp, "Start as Content-Security-Policy-Report-Only to find what "
                                                    "breaks, then enforce it."))

    # MIME sniffing ---------------------------------------------------------- #
    xcto = h.get("x-content-type-options", "")
    if xcto.split(",")[0].strip().lower() == "nosniff":
        checks.append(_check("X-Content-Type-Options", 5, 5, "nosniff."))
    else:
        checks.append(_check("X-Content-Type-Options", 0, 5, f"Invalid value '{clip(xcto, 40)}'." if xcto
                             else "Missing: browsers may guess content types (MIME sniffing)."))
        recs.append(_rec("medium", "add", "X-Content-Type-Options: nosniff", "Stops MIME-type confusion attacks."))

    # Framing ----------------------------------------------------------------- #
    xfo = h.get("x-frame-options", "")
    header_policies = parse_csp(csp_raw) if csp_raw else []
    ancestors = next((p["frame-ancestors"] for p in header_policies if "frame-ancestors" in p), None)
    xfo_tokens = {t.strip().lower() for t in xfo.split(",") if t.strip()}
    if ancestors is not None:
        wide = any(s in ("*", "http:", "https:") for s in ancestors)
        checks.append(_check("Clickjacking protection", 3 if wide else 10, 10,
                             f"CSP frame-ancestors {clip(' '.join(ancestors), 120)}"
                             + (" allows any site to frame the page." if wide else ".")
                             + (" (X-Frame-Options is ignored when frame-ancestors is set.)" if xfo else "")))
    elif xfo_tokens and xfo_tokens <= {"deny", "sameorigin"}:
        checks.append(_check("Clickjacking protection", 10, 10, f"X-Frame-Options: {clip(xfo, 40)}."))
    elif any(t.startswith("allow-from") for t in xfo_tokens):
        checks.append(_check("Clickjacking protection", 2, 10, "X-Frame-Options ALLOW-FROM is not supported by "
                                                               "modern browsers."))
        recs.append(_rec("medium", "change", "Content-Security-Policy: frame-ancestors 'self' https://partner.example",
                         "frame-ancestors replaces ALLOW-FROM."))
    else:
        checks.append(_check("Clickjacking protection", 0, 10, f"Invalid X-Frame-Options '{clip(xfo, 40)}'." if xfo
                             else "No X-Frame-Options or CSP frame-ancestors: other sites can frame the page."))
        recs.append(_rec("medium", "add", "Content-Security-Policy: frame-ancestors 'self' (or X-Frame-Options: "
                         "SAMEORIGIN)", "Prevents clickjacking."))

    # Referrer-Policy ---------------------------------------------------------- #
    ref_tokens = [t.strip().lower() for t in h.get("referrer-policy", "").split(",") if t.strip()]
    known = [t for t in ref_tokens if t in GOOD_REFERRER | OK_REFERRER | WEAK_REFERRER | {"no-referrer"}]
    ref = known[-1] if known else None  # the last value the browser understands wins
    if ref in GOOD_REFERRER:
        checks.append(_check("Referrer-Policy", 5, 5, f"{ref}."))
    elif ref in OK_REFERRER:
        checks.append(_check("Referrer-Policy", 3, 5, f"{ref}: the origin is sent even to HTTP pages."))
    elif ref in WEAK_REFERRER:
        checks.append(_check("Referrer-Policy", 1 if ref == "no-referrer-when-downgrade" else 0, 5,
                             f"{ref}: full URLs (paths, query strings) leak to other sites."))
        recs.append(_rec("medium", "change", "Referrer-Policy: strict-origin-when-cross-origin",
                         "Stops URLs with tokens or private paths leaking to third parties."))
    else:
        checks.append(_check("Referrer-Policy", 3, 5, "Missing or unrecognized: browsers default to "
                                                      "strict-origin-when-cross-origin."))
        recs.append(_rec("low", "add", "Referrer-Policy: strict-origin-when-cross-origin",
                         "Makes the policy explicit for every browser."))

    # Permissions-Policy -------------------------------------------------------- #
    perm = h.get("permissions-policy", "")
    if perm:
        features = [p.split("=", 1)[0].strip() for p in perm.split(",") if "=" in p]
        open_features = [p.split("=", 1)[0].strip() for p in perm.split(",") if "=" in p and "*" in p.split("=", 1)[1]]
        detail = f"Sets {len(features)} feature(s)."
        if open_features:
            detail += f" Allowed for every origin: {', '.join(open_features[:6])}."
        checks.append(_check("Permissions-Policy", 5 if not open_features else 4, 5, detail))
    elif h.get("feature-policy"):
        checks.append(_check("Permissions-Policy", 2, 5, "Only the deprecated Feature-Policy header is set."))
        recs.append(_rec("low", "change", "Permissions-Policy: camera=(), microphone=(), geolocation=(), payment=()",
                         "Feature-Policy was replaced by Permissions-Policy."))
    else:
        checks.append(_check("Permissions-Policy", 0, 5, "Missing: embedded content may ask for camera, microphone, "
                                                         "location and other features."))
        recs.append(_rec("low", "add", "Permissions-Policy: camera=(), microphone=(), geolocation=(), payment=(), usb=()",
                         "Turns off powerful browser features the site does not use."))

    # Cross-origin policies ------------------------------------------------------ #
    coop = h.get("cross-origin-opener-policy", "").split(";")[0].strip().lower()
    coep = h.get("cross-origin-embedder-policy", "").split(";")[0].strip().lower()
    corp = h.get("cross-origin-resource-policy", "").strip().lower()
    points = {"same-origin": 3, "same-origin-allow-popups": 2, "noopener-allow-popups": 2}.get(coop, 0)
    points += 1 if coep in ("require-corp", "credentialless") else 0
    points += 1 if corp in ("same-origin", "same-site") else 0
    checks.append(_check("Cross-origin isolation", points, 5,
                         f"COOP: {coop or 'missing'}; COEP: {coep or 'missing'}; CORP: {corp or 'missing'}."))
    if coop not in ("same-origin", "same-origin-allow-popups", "noopener-allow-popups"):
        recs.append(_rec("low", "add", "Cross-Origin-Opener-Policy: same-origin",
                         "Isolates the window from cross-origin popups (XS-Leaks, Spectre). Use "
                         "same-origin-allow-popups if you rely on OAuth or payment popups."))
    if not corp:
        recs.append(_rec("low", "add", "Cross-Origin-Resource-Policy: same-origin",
                         "Stops other sites from embedding this response (relax to same-site or cross-origin for "
                         "public assets)."))

    # Cookies ---------------------------------------------------------------- #
    cookies = [analyze_cookie(c, https) for c in split_set_cookie(h.get("set-cookie", ""))][:20]
    if not cookies:
        checks.append(_check("Cookies", 10, 10, "No cookies are set on this response.", status="info"))
    else:
        points = 10
        if any(not c["secure"] for c in cookies):
            points -= 4
        if any(not c["httponly"] for c in cookies):
            points -= 2
        if any(c["samesite"] is None for c in cookies):
            points -= 2
        if any(any("prefix" in i or "SameSite=None" in i for i in c["issues"]) for c in cookies):
            points -= 3
        flagged = [c["name"] for c in cookies if c["issues"]]
        checks.append(_check("Cookies", points, 10, f"{len(cookies)} cookie(s); with issues: "
                             f"{', '.join(flagged[:6]) or 'none'}."))
        if flagged:
            recs.append(_rec("medium", "change", "Set-Cookie: __Host-session=...; Path=/; Secure; HttpOnly; "
                             "SameSite=Lax", "Secure keeps cookies off HTTP, HttpOnly hides them from scripts, "
                                             "SameSite limits CSRF."))

    # CORS --------------------------------------------------------------------- #
    acao = h.get("access-control-allow-origin", "").strip()
    acac = h.get("access-control-allow-credentials", "").strip().lower() == "true"
    if acao and acao.rstrip("/") == PROBE_ORIGIN:
        if acac:
            checks.append(_check("CORS", 0, 5, "Reflects any Origin with Access-Control-Allow-Credentials: true: any "
                                               "site can read authenticated responses."))
            caps.append(("D", "CORS reflects arbitrary origins with credentials"))
            recs.append(_rec("high", "fix", "Access-Control-Allow-Origin: https://app.example (an allowlist, never the "
                             "request's Origin echoed back)", "Origin reflection with credentials leaks user data."))
        else:
            checks.append(_check("CORS", 2, 5, "Reflects any Origin (without credentials)."))
            recs.append(_rec("medium", "fix", "Access-Control-Allow-Origin: <allowlisted origin>",
                             "Echoing the Origin header lets any site read the response."))
    elif acao == "null":
        checks.append(_check("CORS", 2, 5, "Access-Control-Allow-Origin: null can be sent by sandboxed iframes of any "
                                           "site."))
    elif acao == "*" and acac:
        checks.append(_check("CORS", 3, 5, "Allow-Origin * with Allow-Credentials true: browsers refuse this, which "
                                           "suggests a misconfiguration."))
    elif acao == "*":
        checks.append(_check("CORS", 5, 5, "Access-Control-Allow-Origin: * (fine for public, unauthenticated data).",
                             status="info"))
    else:
        checks.append(_check("CORS", 5, 5, f"Allow-Origin: {clip(acao, 60)}." if acao else "No CORS headers "
                                                                                           "(same-origin only)."))

    # Information leaks ----------------------------------------------------------- #
    leaks = []
    server = h.get("server", "")
    if server and _VERSION.search(server):
        leaks.append(f"Server: {clip(server, 60)}")
    leaks += [f"{name}: {clip(h[name], 60)}" for name in LEAK_HEADERS if h.get(name)]
    checks.append(_check("Information leaks", 5 - 2 * len(leaks), 5, "Reveals " + "; ".join(leaks) + "."
                         if leaks else "No version numbers or framework names in the headers."))
    if leaks:
        recs.append(_rec("low", "remove", ", ".join(item.split(":")[0] for item in leaks) + " (or strip versions)",
                         "Version banners help attackers pick exploits."))
    if h.get("x-xss-protection") and not h["x-xss-protection"].strip().startswith("0"):
        notes.append("X-XSS-Protection is obsolete (and its filter caused leaks); modern advice is to send 0 or omit "
                     "it and rely on CSP.")

    score = sum(c["points"] for c in checks)
    grade = next(g for threshold, g in GRADES if score >= threshold)
    for cap, reason in caps:
        if GRADE_ORDER.index(grade) < GRADE_ORDER.index(cap):
            grade = cap
            notes.append(f"Grade capped at {cap}: {reason}.")
    if status >= 400:
        notes.append(f"The page answered {status}; error pages often send fewer headers than real pages.")
    order = {"high": 0, "medium": 1, "low": 2}
    recs.sort(key=lambda r: order.get(r["priority"], 3))
    echoed = {name: clip(h[name], 400 if "content-security" in name else 160) for name in ECHOED_HEADERS if h.get(name)}
    return {"grade": grade, "score": score, "max_score": 100, "https": https, "breakdown": checks,
            "recommendations": recs[:12], "csp": csp_info, "cookies": cookies[:10], "headers": echoed,
            "notes": notes}


def _http_redirect_check(original_url: str, result: Any, enabled: bool) -> Dict[str, Any]:
    """Does plain http:// redirect to https://? Uses the main fetch's redirects when the input was http://."""
    parts = urlsplit(original_url)
    if parts.scheme == "http":
        hops = result.redirects
        if result.url.lower().startswith("https://"):
            first = hops[0]["to"] if hops else result.url
            detail = f"http:// redirects ({hops[0]['status'] if hops else '?'}) to {clip(first, 100)}."
            if hops and not hops[0]["to"].lower().startswith("https://"):
                detail += " The first hop stays on HTTP; redirect to https:// on the same host first."
            return {"status": "redirects", "detail": detail}
        return {"status": "no_redirect", "detail": "http:// serves the page without redirecting to HTTPS."}
    if not enabled:
        return {"status": "not_checked", "detail": "Not checked (check_http_redirect=False)."}
    if time_left(30.0) < 10:
        return {"status": "not_checked", "detail": "Not checked: not enough time left."}
    http_url = f"http://{parts.netloc}{parts.path or '/'}"
    try:
        probe = fetch_public_url(http_url, method="HEAD", max_redirects=3, timeout=6)
        if probe.status in (400, 405, 501) and not probe.redirects:
            probe = fetch_public_url(http_url, method="GET", max_bytes=1024, max_redirects=3, timeout=6)
    except ToolError as exc:
        return {"status": "unreachable", "detail": f"Plain HTTP did not answer ({clip(str(exc), 120)}); nothing is "
                                                   "served without TLS."}
    if probe.url.lower().startswith("https://"):
        first = probe.redirects[0] if probe.redirects else {"status": "?", "to": probe.url}
        detail = f"http:// redirects ({first['status']}) to {clip(first['to'], 100)}."
        if not first["to"].lower().startswith("https://"):
            detail += " The first hop stays on HTTP."
        return {"status": "redirects", "detail": detail}
    return {"status": "no_redirect", "detail": f"http:// answers {probe.status} without redirecting to HTTPS."}


class Security_Headers_Tool(BaseTool):
    tool_category = "Security"
    load_with_all = False

    def __init__(self) -> None:
        super().__init__(
            tool_name="Security_Headers_Tool",
            tool_description="Fetches a web page and grades its HTTP security headers A+ to F: HSTS, "
                             "Content-Security-Policy (unsafe-inline, unsafe-eval, wildcards, missing directives), "
                             "X-Frame-Options/frame-ancestors, X-Content-Type-Options, Referrer-Policy, "
                             "Permissions-Policy, COOP/COEP/CORP, cookie flags, CORS origin reflection, version leaks "
                             "and the HTTP to HTTPS redirect, with the exact header values to add. For the TLS "
                             "certificate itself use TLS_Certificate_Tool.",
            tool_version="1.0.0",
            input_types={
                "url": "str - The page to check, e.g. 'https://example.com' (https:// is assumed without a scheme).",
                "check_http_redirect": "bool - Also request the http:// version to see if it redirects to HTTPS "
                                       "(default True).",
            },
            output_type="dict - {'grade': 'A+'..'F', 'score': 0-100, 'breakdown': [{'check', 'points', 'max', "
                        "'status', 'detail'}], 'recommendations': [{'priority', 'action', 'header', 'why'}], 'csp': "
                        "{...}, 'cookies': [...], 'headers': {...}, 'final_url', 'status', 'source'}; {'error': ...} "
                        "on failure.",
            demo_commands=[
                {"command": 'execution = tool.execute(url="https://github.com")',
                 "description": "Grade the security headers of github.com."},
                {"command": 'execution = tool.execute(url="example.com/login", check_http_redirect=False)',
                 "description": "Grade a login page without checking the plain-HTTP redirect."},
            ],
            user_metadata={
                "limitation": "Grades one response (the URL after redirects); other pages, API routes and logged-in "
                              "pages can send different headers. A CSP in a <meta> tag is read from the first 32 KB "
                              "of HTML only. It does not test for vulnerabilities, only for missing defenses.",
                "best_practice": "Pass the main page or a login page. Read 'recommendations' first (sorted by "
                                 "priority). Pair with TLS_Certificate_Tool for the certificate and "
                                 "Certificate_Transparency_Tool for subdomains.",
            },
        )

    def execute(self, url: str = "", check_http_redirect: bool = True) -> Dict[str, Any]:
        url = (url or "").strip()
        if not url:
            return error_result("Give a URL, e.g. url='https://example.com'.")
        if len(url) > 2000:
            return error_result("That URL is too long (over 2,000 characters).")
        if "://" not in url:
            url = "https://" + url
        try:
            result = fetch_public_url(url, headers={"Origin": PROBE_ORIGIN}, max_bytes=32768, timeout=10)
        except ToolError as exc:
            message = str(exc)
            if "TLS certificate" in message:
                message += " Use TLS_Certificate_Tool to see why."
            return error_result(message)
        try:
            body = result.text() if "html" in result.headers.get("content-type", "").lower() else ""
        except LookupError:  # unknown charset name
            body = result.body.decode("utf-8", errors="replace")
        redirect = _http_redirect_check(url, result, _as_bool(check_http_redirect, True))
        report = grade_headers(result.url, result.status, result.headers, body, redirect)
        return {"url": url, "final_url": result.url, "status": result.status,
                "redirects": [{"status": r["status"], "to": clip(r["to"], 150)} for r in result.redirects][:5],
                **report, "source": f"HTTP response headers of {clip(result.url, 200)}"}


# =========================================================================== #
# TLS certificates: a small DER (X.509) reader, standard library only
# =========================================================================== #
NAME_OIDS = {"2.5.4.3": "CN", "2.5.4.6": "C", "2.5.4.7": "L", "2.5.4.8": "ST", "2.5.4.10": "O", "2.5.4.11": "OU",
             "2.5.4.5": "serialNumber", "1.2.840.113549.1.9.1": "emailAddress", "2.5.4.97": "organizationIdentifier",
             "1.3.6.1.4.1.311.60.2.1.3": "jurisdictionC", "2.5.4.15": "businessCategory"}
SIG_OIDS = {"1.2.840.113549.1.1.4": "md5WithRSAEncryption", "1.2.840.113549.1.1.5": "sha1WithRSAEncryption",
            "1.2.840.113549.1.1.11": "sha256WithRSAEncryption", "1.2.840.113549.1.1.12": "sha384WithRSAEncryption",
            "1.2.840.113549.1.1.13": "sha512WithRSAEncryption", "1.2.840.113549.1.1.10": "rsassaPss",
            "1.2.840.10045.4.1": "ecdsa-with-SHA1", "1.2.840.10045.4.3.2": "ecdsa-with-SHA256",
            "1.2.840.10045.4.3.3": "ecdsa-with-SHA384", "1.2.840.10045.4.3.4": "ecdsa-with-SHA512",
            "1.3.101.112": "Ed25519", "1.3.101.113": "Ed448"}
CURVES = {"1.2.840.10045.3.1.7": ("P-256", 256), "1.3.132.0.34": ("P-384", 384), "1.3.132.0.35": ("P-521", 521)}
EKU_OIDS = {"1.3.6.1.5.5.7.3.1": "serverAuth", "1.3.6.1.5.5.7.3.2": "clientAuth", "1.3.6.1.5.5.7.3.3": "codeSigning",
            "1.3.6.1.5.5.7.3.4": "emailProtection", "1.3.6.1.5.5.7.3.9": "OCSPSigning"}


def _tlv(data: bytes, pos: int) -> Tuple[int, int, int]:
    """(tag, start of value, end of value) of the DER element at ``pos``."""
    if pos + 2 > len(data):
        raise ValueError("truncated DER")
    tag, length = data[pos], data[pos + 1]
    pos += 2
    if tag & 0x1F == 0x1F:
        raise ValueError("unsupported DER tag")
    if length & 0x80:
        count = length & 0x7F
        if not 0 < count <= 4 or pos + count > len(data):
            raise ValueError("bad DER length")
        length = int.from_bytes(data[pos:pos + count], "big")
        pos += count
    if pos + length > len(data):
        raise ValueError("truncated DER")
    return tag, pos, pos + length


def _children(data: bytes, start: int, end: int) -> List[Tuple[int, int, int]]:
    items, pos = [], start
    while pos < end:
        item = _tlv(data, pos)
        if item[2] > end:
            raise ValueError("DER element overruns its parent")
        items.append(item)
        pos = item[2]
        if len(items) > 5000:
            raise ValueError("too many DER elements")
    return items


def _oid(raw: bytes) -> str:
    values, value = [], 0
    for byte in raw:
        value = (value << 7) | (byte & 0x7F)
        if not byte & 0x80:
            values.append(value)
            value = 0
    if not values:
        return ""
    first = 0 if values[0] < 40 else 1 if values[0] < 80 else 2
    return ".".join(str(v) for v in [first, values[0] - 40 * first] + values[1:])


def _string(tag: int, raw: bytes) -> str:
    if tag == 0x1E:
        return raw.decode("utf-16-be", errors="replace")
    if tag == 0x1C:
        return raw.decode("utf-32-be", errors="replace")
    if tag == 0x14:
        return raw.decode("latin-1")
    return raw.decode("utf-8", errors="replace")


def _name(data: bytes, start: int, end: int) -> Dict[str, str]:
    out: Dict[str, str] = {}
    for _, rdn_start, rdn_end in _children(data, start, end):
        for _, attr_start, attr_end in _children(data, rdn_start, rdn_end):
            parts = _children(data, attr_start, attr_end)
            if len(parts) < 2:
                continue
            key = NAME_OIDS.get(_oid(data[parts[0][1]:parts[0][2]]), _oid(data[parts[0][1]:parts[0][2]]))
            value = _string(parts[1][0], data[parts[1][1]:parts[1][2]])
            out[key] = f"{out[key]}; {value}" if key in out else value
    return out


def _time(tag: int, raw: bytes) -> datetime:
    text = raw.decode("ascii").rstrip("Z").split(".")[0]
    if tag == 0x17:  # UTCTime: YYMMDDHHMM[SS]
        year, rest = int(text[:2]), text[2:]
        year += 2000 if year < 50 else 1900
    else:  # GeneralizedTime: YYYYMMDDHHMM[SS]
        year, rest = int(text[:4]), text[4:]
    second = int(rest[8:10]) if len(rest) >= 10 else 0
    return datetime(year, int(rest[0:2]), int(rest[2:4]), int(rest[4:6]), int(rest[6:8]), second, tzinfo=timezone.utc)


def _uris(data: bytes, start: int, end: int, depth: int = 0) -> List[str]:
    """Every URI GeneralName ([6] IA5String) inside a DER structure."""
    found: List[str] = []
    for tag, s, e in _children(data, start, end):
        if tag == 0x86:
            found.append(data[s:e].decode("ascii", errors="replace"))
        elif tag & 0x20 and depth < 6:
            found += _uris(data, s, e, depth + 1)
    return found


def _public_key(data: bytes, start: int, end: int) -> Dict[str, Any]:
    alg, bits = _children(data, start, end)[:2]
    alg_parts = _children(data, alg[1], alg[2])
    oid = _oid(data[alg_parts[0][1]:alg_parts[0][2]])
    if oid in ("1.2.840.113549.1.1.1", "1.2.840.113549.1.1.10"):
        key = data[bits[1] + 1:bits[2]]  # skip the BIT STRING's unused-bits byte
        _, s, e = _tlv(key, 0)
        modulus = _children(key, s, e)[0]
        return {"type": "RSA", "bits": int.from_bytes(key[modulus[1]:modulus[2]], "big").bit_length()}
    if oid == "1.2.840.10045.2.1":
        curve_oid = _oid(data[alg_parts[1][1]:alg_parts[1][2]]) if len(alg_parts) > 1 and alg_parts[1][0] == 0x06 else ""
        name, size = CURVES.get(curve_oid, (curve_oid or "unknown", 0))
        return {"type": "EC", "curve": name, "bits": size}
    if oid in ("1.3.101.112", "1.3.101.113"):
        return {"type": "Ed25519" if oid.endswith("112") else "Ed448", "bits": 256 if oid.endswith("112") else 456}
    return {"type": oid, "bits": None}


def parse_certificate(der: bytes) -> Dict[str, Any]:
    """The fields of a DER-encoded X.509 certificate that matter for a TLS check."""
    _, s, e = _tlv(der, 0)
    top = _children(der, s, e)
    tbs = _children(der, top[0][1], top[0][2])
    sig_alg = _children(der, top[1][1], top[1][2])[0]
    i, version = 0, 1
    if tbs[0][0] == 0xA0:
        inner = _children(der, tbs[0][1], tbs[0][2])[0]
        version = int.from_bytes(der[inner[1]:inner[2]], "big") + 1
        i = 1
    serial = der[tbs[i][1]:tbs[i][2]].lstrip(b"\x00") or b"\x00"
    validity = _children(der, tbs[i + 3][1], tbs[i + 3][2])
    cert: Dict[str, Any] = {
        "version": version,
        "serial_number": serial.hex().upper(),
        "issuer": _name(der, tbs[i + 2][1], tbs[i + 2][2]),
        "subject": _name(der, tbs[i + 4][1], tbs[i + 4][2]),
        "not_before": _time(validity[0][0], der[validity[0][1]:validity[0][2]]),
        "not_after": _time(validity[1][0], der[validity[1][1]:validity[1][2]]),
        "signature_algorithm": SIG_OIDS.get(_oid(der[sig_alg[1]:sig_alg[2]]), _oid(der[sig_alg[1]:sig_alg[2]])),
        "public_key": _public_key(der, tbs[i + 5][1], tbs[i + 5][2]),
        "dns_names": [], "ip_addresses": [], "ocsp_urls": [], "ca_issuer_urls": [], "crl_urls": [],
        "is_ca": False, "extended_key_usage": [], "embedded_scts": 0,
        "sha256_fingerprint": hashlib.sha256(der).hexdigest().upper(),
    }
    ext_wrapper = next((t for t in tbs[i + 6:] if t[0] == 0xA3), None)
    if ext_wrapper:
        _, es, ee = _children(der, ext_wrapper[1], ext_wrapper[2])[0]
        for _, xs, xe in _children(der, es, ee):
            parts = _children(der, xs, xe)
            oid = _oid(der[parts[0][1]:parts[0][2]])
            octet = parts[2] if len(parts) > 2 and parts[1][0] == 0x01 else parts[1]
            value = der[octet[1]:octet[2]]
            try:
                _read_extension(cert, oid, value)
            except (ValueError, IndexError):
                continue  # one odd extension should not hide the rest
    return cert


def _read_extension(cert: Dict[str, Any], oid: str, value: bytes) -> None:
    if oid == "2.5.29.17":  # subjectAltName
        _, s, e = _tlv(value, 0)
        for tag, gs, ge in _children(value, s, e):
            if tag == 0x82:
                cert["dns_names"].append(value[gs:ge].decode("ascii", errors="replace"))
            elif tag == 0x87 and ge - gs in (4, 16):
                cert["ip_addresses"].append(str(ipaddress.ip_address(value[gs:ge])))
    elif oid == "1.3.6.1.5.5.7.1.1":  # authorityInfoAccess
        _, s, e = _tlv(value, 0)
        for _, ds, de in _children(value, s, e):
            method, location = _children(value, ds, de)[:2]
            if location[0] != 0x86:
                continue
            url = value[location[1]:location[2]].decode("ascii", errors="replace")
            kind = _oid(value[method[1]:method[2]])
            if kind == "1.3.6.1.5.5.7.48.1":
                cert["ocsp_urls"].append(url)
            elif kind == "1.3.6.1.5.5.7.48.2":
                cert["ca_issuer_urls"].append(url)
    elif oid == "2.5.29.31":  # cRLDistributionPoints
        cert["crl_urls"] = _uris(value, 0, len(value))[:5]
    elif oid == "2.5.29.19":  # basicConstraints
        _, s, e = _tlv(value, 0)
        parts = _children(value, s, e)
        cert["is_ca"] = bool(parts and parts[0][0] == 0x01 and value[parts[0][1]] != 0)
    elif oid == "2.5.29.37":  # extKeyUsage
        _, s, e = _tlv(value, 0)
        cert["extended_key_usage"] = [EKU_OIDS.get(_oid(value[a:b]), _oid(value[a:b])) for _, a, b in
                                      _children(value, s, e)][:8]
    elif oid == "1.3.6.1.4.1.11129.2.4.2":  # embedded SCT list (TLS-encoded inside an OCTET STRING)
        _, s, e = _tlv(value, 0)
        inner, pos, count = value[s:e], 2, 0
        while pos + 2 <= len(inner) and count < 50:
            pos += 2 + int.from_bytes(inner[pos:pos + 2], "big")
            count += 1
        cert["embedded_scts"] = count


def hostname_matches(hostname: str, dns_names: Sequence[str], ip_addresses: Sequence[str]) -> bool:
    """RFC 6125 matching: exact names, or a wildcard in the leftmost label covering exactly one label."""
    try:
        return str(ipaddress.ip_address(hostname)) in {str(ipaddress.ip_address(a)) for a in ip_addresses}
    except ValueError:
        pass
    host = hostname.lower().rstrip(".")
    for name in dns_names:
        name = name.lower().rstrip(".")
        if name == host:
            return True
        if name.startswith("*.") and host.endswith(name[1:]):
            label = host[: -len(name) + 1]
            if label and "." not in label:
                return True
    return False


VERIFY_KINDS = {
    10: ("expired", "The certificate has expired."),
    9: ("not_yet_valid", "The certificate is not valid yet (its start date is in the future)."),
    18: ("self_signed", "The certificate is self-signed: no trusted certificate authority vouches for it."),
    19: ("self_signed_in_chain", "The chain ends in a self-signed root that is not trusted (a private or test CA)."),
    20: ("unknown_ca", "The issuer is not trusted, or the server does not send its intermediate certificate."),
    21: ("unknown_ca", "The issuer is not trusted, or the server does not send its intermediate certificate."),
    2: ("unknown_ca", "The issuing certificate could not be found (missing intermediate certificate)."),
    23: ("revoked", "The certificate has been revoked."),
    24: ("invalid_ca", "A certificate in the chain is not allowed to act as a CA."),
    62: ("hostname_mismatch", "The certificate is not valid for this host name."),
    64: ("hostname_mismatch", "The certificate is not valid for this IP address."),
}
PROTOCOLS = [("TLSv1.0", "TLSv1", "TLSv1"), ("TLSv1.1", "TLSv1_1", "TLSv1.1"), ("TLSv1.2", "TLSv1_2", "TLSv1.2"),
             ("TLSv1.3", "TLSv1_3", "TLSv1.3")]
_HOSTNAME = re.compile(r"^(?=.{1,253}$)([a-z0-9_]([a-z0-9_-]{0,61}[a-z0-9_])?\.)*[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?$")


def describe_verify_error(exc: ssl.SSLCertVerificationError) -> Dict[str, Any]:
    code = getattr(exc, "verify_code", None)
    message = str(getattr(exc, "verify_message", "") or exc)
    kind, explanation = VERIFY_KINDS.get(code or -1, (None, None))
    if kind is None:
        lowered = message.lower()
        kind, explanation = next(((k, e) for word, (k, e) in (
            ("expired", VERIFY_KINDS[10]), ("self-signed", VERIFY_KINDS[18]), ("self signed", VERIFY_KINDS[18]),
            ("hostname", VERIFY_KINDS[62]), ("issuer", VERIFY_KINDS[20])) if word in lowered),
            ("verification_failed", "The certificate could not be verified."))
    return {"kind": kind, "code": code, "openssl_message": clip(message, 200), "explanation": explanation}


def _tls_handshake(family: int, sockaddr: Tuple[Any, ...], server_hostname: str, context: ssl.SSLContext,
                   timeout: float) -> Dict[str, Any]:
    """Connect to ``sockaddr`` (an address already checked to be public) and complete a TLS handshake."""
    sock = socket.socket(family, socket.SOCK_STREAM)
    try:
        sock.settimeout(timeout)
        sock.connect(sockaddr)
        with context.wrap_socket(sock, server_hostname=server_hostname) as tls:
            chain: List[bytes] = []
            getter = getattr(tls, "get_unverified_chain", None)  # Python 3.13+
            if getter is not None:
                try:
                    chain = [bytes(c) for c in (getter() or [])]
                except (ssl.SSLError, ValueError, TypeError):
                    chain = []
            return {"der": tls.getpeercert(binary_form=True) or b"", "version": tls.version(),
                    "cipher": tls.cipher(), "chain": chain}
    finally:
        sock.close()


def _verified_context() -> ssl.SSLContext:
    context = ssl.create_default_context()
    try:  # add Mozilla's roots (shipped with requests) in case the system store is thin
        import certifi

        context.load_verify_locations(certifi.where())
    except (ImportError, OSError, ssl.SSLError):
        pass
    return context


def _unverified_context() -> ssl.SSLContext:
    context = ssl.create_default_context()
    context.check_hostname = False
    context.verify_mode = ssl.CERT_NONE
    return context


def _probe_protocol(family: int, sockaddr: Tuple[Any, ...], hostname: str, attr: str, expected: str,
                    timeout: float) -> str:
    version = getattr(ssl.TLSVersion, attr, None)
    if version is None or (attr == "TLSv1" and not ssl.HAS_TLSv1) or (attr == "TLSv1_1" and not ssl.HAS_TLSv1_1) \
            or (attr == "TLSv1_3" and not ssl.HAS_TLSv1_3):
        return "not testable (not supported by the local OpenSSL)"
    try:
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
        context.check_hostname = False
        context.verify_mode = ssl.CERT_NONE
        with warnings.catch_warnings():  # TLSVersion.TLSv1/TLSv1_1 are deprecated, which is the point of the test
            warnings.simplefilter("ignore", DeprecationWarning)
            context.minimum_version = version
            context.maximum_version = version
        if attr in ("TLSv1", "TLSv1_1"):
            context.set_ciphers("ALL:@SECLEVEL=0")  # OpenSSL 3 refuses old protocols at the default level
    except (ValueError, ssl.SSLError):
        return "not testable (disabled in the local OpenSSL)"
    try:
        info = _tls_handshake(family, sockaddr, hostname, context, timeout)
    except ssl.SSLError as exc:
        reason = str(getattr(exc, "reason", "") or exc).upper()
        if "NO_PROTOCOLS_AVAILABLE" in reason or "NO_CIPHERS_AVAILABLE" in reason:
            return "not testable (disabled in the local OpenSSL)"
        return "rejected"
    except (ConnectionResetError, ConnectionAbortedError, BrokenPipeError):
        return "rejected (connection closed)"
    except (socket.timeout, TimeoutError):
        return "no answer (timeout)"
    except OSError:
        return "connection failed"
    return "accepted" if info.get("version") == expected else f"negotiated {info.get('version')}"


def _parse_target(host: str, port: Any) -> Tuple[str, int]:
    text = (host or "").strip()
    if not text:
        raise ToolError("Give a host name, e.g. host='example.com'.")
    if len(text) > 300:
        raise ToolError("That host name is too long.")
    parts = urlsplit(text if "://" in text else "//" + text)
    try:
        parsed_port = parts.port
    except ValueError:
        raise ToolError("The port in that host is not a number between 1 and 65535.") from None
    hostname = (parts.hostname or "").rstrip(".")
    if not hostname:
        raise ToolError(f"Could not read a host name from {clip(text, 80)}.")
    try:
        ipaddress.ip_address(hostname)
        is_ip = True
    except ValueError:
        is_ip = False
    if not is_ip:
        try:
            hostname = hostname.encode("idna").decode("ascii").lower()
        except UnicodeError:
            raise ToolError(f"{clip(hostname, 80)} is not a valid host name.") from None
        if not _HOSTNAME.match(hostname):
            raise ToolError(f"{clip(hostname, 80)} is not a valid host name.")
        if hostname == "localhost" or hostname.endswith((".local", ".internal", ".localhost")):
            raise ToolError("Local and internal hosts cannot be checked.")
    return hostname, parsed_port or _as_int(port, 443, 1, 65535)


def _resolve_public(hostname: str, port: int) -> List[Tuple[int, Tuple[Any, ...]]]:
    try:
        infos = socket.getaddrinfo(hostname, port, type=socket.SOCK_STREAM)
    except socket.gaierror:
        raise ToolError(f"The host {hostname} could not be resolved.") from None
    targets: List[Tuple[int, Tuple[Any, ...]]] = []
    for family, _, _, _, sockaddr in infos:
        if not is_public_address(str(sockaddr[0])):
            raise ToolError("That host resolves to a private or reserved address, which cannot be checked.")
        if (family, sockaddr) not in targets:
            targets.append((family, sockaddr))
    if not targets:
        raise ToolError(f"The host {hostname} has no addresses.")
    targets.sort(key=lambda t: 0 if t[0] == socket.AF_INET else 1)  # IPv4 first: IPv6 routes are often missing
    return targets


def _cert_summary(cert: Dict[str, Any], now: datetime) -> Dict[str, Any]:
    names = cert["dns_names"]
    return {
        "subject": cert["subject"], "issuer": cert["issuer"],
        "subject_alt_names": names[:50] + cert["ip_addresses"][:10],
        "san_count": len(names) + len(cert["ip_addresses"]),
        "serial_number": cert["serial_number"],
        "not_before": cert["not_before"].isoformat(), "not_after": cert["not_after"].isoformat(),
        "days_until_expiry": (cert["not_after"] - now).days,
        "validity_days": (cert["not_after"] - cert["not_before"]).days,
        "self_signed": cert["subject"] == cert["issuer"],
        "is_ca": cert["is_ca"],
        "signature_algorithm": cert["signature_algorithm"], "public_key": cert["public_key"],
        "extended_key_usage": cert["extended_key_usage"], "embedded_scts": cert["embedded_scts"],
        "ocsp_urls": cert["ocsp_urls"][:3], "ca_issuer_urls": cert["ca_issuer_urls"][:3],
        "crl_urls": cert["crl_urls"][:3], "sha256_fingerprint": cert["sha256_fingerprint"],
    }


def _cert_warnings(cert: Dict[str, Any], now: datetime, hostname_ok: bool, tls_version: Optional[str]) -> List[str]:
    warnings = []
    days = (cert["not_after"] - now).days
    if cert["not_after"] < now:
        warnings.append(f"Expired {-days} day(s) ago ({cert['not_after'].date()}).")
    elif days < 14:
        warnings.append(f"Expires in {days} day(s): renew now.")
    elif days < 30:
        warnings.append(f"Expires in {days} days.")
    if cert["not_before"] > now:
        warnings.append("Not valid yet.")
    if not hostname_ok:
        warnings.append("The certificate does not cover the host name." + ("" if cert["dns_names"] else
                                                                           " It has no subjectAltName at all."))
    if cert["subject"] == cert["issuer"]:
        warnings.append("Self-signed.")
    signature = str(cert["signature_algorithm"]).lower()
    if "sha1" in signature or "md5" in signature:
        warnings.append(f"Weak signature algorithm {cert['signature_algorithm']}.")
    key = cert["public_key"]
    if key.get("type") == "RSA" and (key.get("bits") or 0) < 2048:
        warnings.append(f"RSA key of only {key.get('bits')} bits (use at least 2048).")
    if cert["not_before"] >= datetime(2020, 9, 1, tzinfo=timezone.utc) and \
            (cert["not_after"] - cert["not_before"]).days > 398 and not cert["is_ca"]:
        warnings.append("Valid for more than 398 days: public browsers reject such new certificates.")
    if tls_version in ("TLSv1", "TLSv1.1", "SSLv3"):
        warnings.append(f"Negotiated the outdated {tls_version}.")
    return warnings


class TLS_Certificate_Tool(BaseTool):
    tool_category = "Security"
    load_with_all = False

    def __init__(self) -> None:
        super().__init__(
            tool_name="TLS_Certificate_Tool",
            tool_description="Connects to a public host over TLS and reports its certificate: subject, issuer, "
                             "subjectAltNames, serial, validity and days until expiry, hostname match, key and "
                             "signature algorithm, OCSP/CA issuer URLs, the negotiated TLS version and cipher, and a "
                             "plain-language verification error (expired, self-signed, hostname mismatch, unknown "
                             "CA). Optionally tests which TLS versions (1.0-1.3) the server accepts. For HTTP "
                             "headers use Security_Headers_Tool; for every certificate ever issued for a domain use "
                             "Certificate_Transparency_Tool.",
            tool_version="1.0.0",
            input_types={
                "host": "str - Host name or URL, e.g. 'example.com', 'https://example.com:8443/'.",
                "port": "int - TCP port (default 443; a port in 'host' wins).",
                "check_protocols": "bool - Also try TLS 1.0, 1.1, 1.2 and 1.3 handshakes and report which the server "
                                   "accepts (default False; four extra connections).",
            },
            output_type="dict - {'host', 'port', 'address', 'verified': bool, 'verification_error': {'kind', "
                        "'explanation', ...} or None, 'tls_version', 'cipher', 'hostname_match', 'certificate': "
                        "{'subject', 'issuer', 'subject_alt_names', 'not_after', 'days_until_expiry', ...}, 'chain', "
                        "'protocols', 'warnings'}; {'error': ...} on failure.",
            demo_commands=[
                {"command": 'execution = tool.execute(host="github.com")',
                 "description": "Check github.com's certificate and when it expires."},
                {"command": 'execution = tool.execute(host="expired.badssl.com")',
                 "description": "See how an expired certificate is reported."},
                {"command": 'execution = tool.execute(host="example.com", port=443, check_protocols=True)',
                 "description": "Also check whether old TLS 1.0/1.1 handshakes are accepted."},
            ],
            user_metadata={
                "limitation": "Checks the one address it connects to (IPv4 first); other servers behind the same name "
                              "may differ. Trust is judged against this machine's CA store; revocation (OCSP/CRL) "
                              "is not checked. If the network intercepts TLS (a corporate or sandbox proxy), the "
                              "certificate shown is the proxy's. TLS 1.0/1.1 tests depend on the local OpenSSL and "
                              "may be reported as not testable.",
                "best_practice": "Read 'warnings' and 'verification_error' first. Pair with Security_Headers_Tool "
                                 "(HSTS, redirects) for a full HTTPS review.",
            },
        )

    def execute(self, host: str = "", port: int = 443, check_protocols: bool = False) -> Dict[str, Any]:
        try:
            hostname, port = _parse_target(host, port)
            targets = _resolve_public(hostname, port)
        except ToolError as exc:
            return error_result(str(exc))
        timeout = max(2.0, min(8.0, time_left(20.0) - 3.0))
        family, sockaddr = targets[0]
        verification_error = None
        try:
            info = _tls_handshake(family, sockaddr, hostname, _verified_context(), timeout)
        except ssl.SSLCertVerificationError as exc:
            verification_error = describe_verify_error(exc)
            try:
                info = _tls_handshake(family, sockaddr, hostname, _unverified_context(), timeout)
            except (ssl.SSLError, OSError) as exc2:
                return error_result(f"Certificate verification failed ({verification_error['explanation']}) and a "
                                    f"second, unverified handshake also failed: {clip(exc2, 150)}",
                                    verification_error=verification_error)
        except ssl.SSLError as exc:
            reason = getattr(exc, "reason", None) or clip(exc, 150)
            return error_result(f"The TLS handshake with {hostname}:{port} failed ({reason}). The port may not speak "
                                "TLS, or the server only offers protocols or ciphers this client refuses.")
        except (socket.timeout, TimeoutError):
            return error_result(f"{hostname}:{port} did not answer in time.")
        except ConnectionRefusedError:
            return error_result(f"{hostname}:{port} refused the connection (nothing listens on that port).")
        except OSError as exc:
            return error_result(f"Could not connect to {hostname}:{port}: {clip(exc, 150)}")

        now = _utcnow()
        try:
            cert = parse_certificate(info["der"])
        except (ValueError, IndexError, UnicodeDecodeError) as exc:
            return error_result(f"Connected, but the certificate could not be decoded: {exc}.",
                                tls_version=info.get("version"))
        hostname_ok = hostname_matches(hostname, cert["dns_names"], cert["ip_addresses"])
        cipher = info.get("cipher") or (None, None, None)
        chain = []
        for der in (info.get("chain") or [])[1:5]:
            try:
                item = parse_certificate(der)
            except (ValueError, IndexError, UnicodeDecodeError):
                continue
            chain.append({"subject": item["subject"].get("CN") or item["subject"].get("O"),
                          "issuer": item["issuer"].get("CN") or item["issuer"].get("O"),
                          "not_after": item["not_after"].date().isoformat(),
                          "signature_algorithm": item["signature_algorithm"]})
        result: Dict[str, Any] = {
            "host": hostname, "port": port, "address": str(sockaddr[0]),
            "verified": verification_error is None, "verification_error": verification_error,
            "tls_version": info.get("version"),
            "cipher": {"name": cipher[0], "protocol": cipher[1], "bits": cipher[2]},
            "hostname_match": hostname_ok,
            "certificate": _cert_summary(cert, now),
            "chain": chain,
            "warnings": _cert_warnings(cert, now, hostname_ok, info.get("version")),
        }
        if verification_error:
            result["warnings"].insert(0, f"Not trusted: {verification_error['explanation']}")
        if _as_bool(check_protocols, False):
            protocols: Dict[str, str] = {}
            for label, attr, expected in PROTOCOLS:
                if time_left(30.0) < 8:
                    protocols[label] = "skipped (out of time)"
                    continue
                protocols[label] = _probe_protocol(family, sockaddr, hostname, attr, expected, min(timeout, 5.0))
            result["protocols"] = protocols
            legacy = [p for p in ("TLSv1.0", "TLSv1.1") if protocols.get(p) == "accepted"]
            if legacy:
                result["warnings"].append(f"Accepts deprecated {' and '.join(legacy)} (disable them; RFC 8996).")
            if any(protocols.get(p, "").startswith("not testable") for p in ("TLSv1.0", "TLSv1.1")):
                result["protocols_note"] = "This machine's OpenSSL cannot offer TLS 1.0/1.1, so their support is unknown."
        result["source"] = f"TLS handshake with {hostname}:{port}"
        return result


# =========================================================================== #
# Certificate Transparency (crt.sh)
# =========================================================================== #
CRT_SH = "https://crt.sh/"
CT_MAX_ROWS = 2000
CT_MAX_BYTES = 4_000_000
CT_CACHE_TTL = 3600.0
_CT_CACHE: Dict[str, Tuple[float, Tuple[List[Dict[str, Any]], bool]]] = {}
_CT_LOCK = threading.Lock()
_DOMAIN = re.compile(r"^(?=.{4,253}$)([a-z0-9_]([a-z0-9_-]{0,61}[a-z0-9])?\.)+[a-z0-9-]{2,63}$")
_ISSUER_PART = re.compile(r'(?:^|,\s*)(O|CN)=("(?:[^"]|"")*"|[^,]*)')


def parse_json_array_prefix(body: bytes, max_rows: int) -> Tuple[List[Dict[str, Any]], bool]:
    """The objects at the start of a JSON array, stopping at ``max_rows`` or a cut-off body. Returns (rows, capped)."""
    text = body.decode("utf-8", errors="replace").lstrip()
    if not text.startswith("["):
        raise ToolError("crt.sh returned an error page instead of JSON (it is probably overloaded). Try again in a "
                        "minute.")
    decoder = json.JSONDecoder()
    rows: List[Dict[str, Any]] = []
    pos, size = 1, len(text)
    while len(rows) < max_rows:
        while pos < size and text[pos] in " \t\r\n,":
            pos += 1
        if pos >= size:
            return rows, True
        if text[pos] == "]":
            return rows, False
        try:
            item, pos = decoder.raw_decode(text, pos)
        except ValueError:
            return rows, True
        if isinstance(item, dict):
            rows.append(item)
    rest = text[pos:].lstrip(" \t\r\n,")
    return rows, not rest.startswith("]")


def _crtsh_query(query: str, include_expired: bool, timeout: float) -> Tuple[List[Dict[str, Any]], bool]:
    url = f"{CRT_SH}?q={quote(query, safe='')}&output=json&deduplicate=Y" + ("" if include_expired
                                                                            else "&exclude=expired")
    now = time.monotonic()
    with _CT_LOCK:
        hit = _CT_CACHE.get(url)
        if hit and hit[0] > now:
            return hit[1]
    result = fetch_public_url(url, headers={"Accept": "application/json"}, max_bytes=CT_MAX_BYTES, timeout=timeout)
    if result.status != 200:
        if result.status == 429:
            raise ToolError("crt.sh is rate limiting requests (429). Wait a minute and try again.")
        raise ToolError(f"crt.sh answered {result.status} (it is often overloaded). Try again in a minute.")
    rows, capped = parse_json_array_prefix(result.body, CT_MAX_ROWS)
    capped = capped or result.truncated
    with _CT_LOCK:
        if len(_CT_CACHE) > 32:
            _CT_CACHE.clear()
        _CT_CACHE[url] = (now + CT_CACHE_TTL, (rows, capped))
    return rows, capped


def _ct_time(value: Any) -> Optional[datetime]:
    text = str(value or "").strip()
    if not text:
        return None
    try:
        parsed = datetime.fromisoformat(text.replace("Z", "").split(".")[0])
    except ValueError:
        return None
    return parsed.replace(tzinfo=timezone.utc) if parsed.tzinfo is None else parsed


def issuer_label(issuer_name: str) -> str:
    parts = {key: val.strip('"').replace('""', '"') for key, val in _ISSUER_PART.findall(issuer_name or "")}
    if parts.get("O") and parts.get("CN"):
        return f"{parts['O']} ({parts['CN']})"
    return parts.get("O") or parts.get("CN") or clip(issuer_name or "unknown", 80)


def normalize_domain(text: str) -> str:
    domain = (text or "").strip().lower()
    if "://" in domain:
        domain = urlsplit(domain).hostname or ""
    domain = domain.split("/")[0].split("?")[0].split(":")[0].strip(".")
    while domain.startswith(("*.", "%.")):
        domain = domain[2:]
    try:
        ipaddress.ip_address(domain)
        raise ToolError("Give a domain name, not an IP address (CT logs index names).")
    except ValueError:
        pass
    try:
        domain = domain.encode("idna").decode("ascii")
    except UnicodeError:
        raise ToolError(f"{clip(text, 80)} is not a valid domain name.") from None
    if not _DOMAIN.match(domain):
        raise ToolError(f"{clip(text, 80)} is not a valid domain name; give one like 'example.com'.")
    return domain


def summarize_ct(domain: str, rows: List[Dict[str, Any]], limit: int, now: datetime) -> Dict[str, Any]:
    certs: Dict[Any, Dict[str, Any]] = {}
    for row in rows:
        key = (row.get("issuer_ca_id"), row.get("serial_number")) if row.get("serial_number") else row.get("id")
        if key not in certs:
            certs[key] = row
    names: Dict[str, datetime] = {}
    wildcards: Dict[str, datetime] = {}
    issuers: Dict[str, int] = {}
    valid = expired = 0
    recent: List[Tuple[datetime, Dict[str, Any]]] = []
    dated: List[Tuple[datetime, Dict[str, Any]]] = []
    epoch = datetime(1970, 1, 1, tzinfo=timezone.utc)
    for row in certs.values():
        not_before, not_after = _ct_time(row.get("not_before")), _ct_time(row.get("not_after"))
        seen = not_before or _ct_time(row.get("entry_timestamp")) or epoch
        label = issuer_label(str(row.get("issuer_name", "")))
        issuers[label] = issuers.get(label, 0) + 1
        if not_after and not_after < now:
            expired += 1
        elif not_after:
            valid += 1
        if not_before:
            dated.append((not_before, row))
            if not_before >= now - timedelta(days=30):
                recent.append((not_before, row))
        raw_names = str(row.get("name_value", "")).split("\n") + [str(row.get("common_name") or "")]
        for raw in raw_names[:500]:
            name = raw.strip().lower().rstrip(".")
            if not name or "@" in name or " " in name:
                continue
            if not (name == domain or name.endswith("." + domain) or name == "*." + domain):
                continue
            target = wildcards if name.startswith("*.") else names
            if seen > target.get(name, epoch):
                target[name] = seen
            elif name not in target:
                target[name] = seen
    newest = sorted(names, key=lambda n: names[n], reverse=True)[:limit]

    def brief(row: Dict[str, Any]) -> Dict[str, Any]:
        row_names = [n.strip() for n in str(row.get("name_value", "")).split("\n") if n.strip()]
        return {"id": row.get("id"), "common_name": clip(row.get("common_name"), 80),
                "names": [clip(n, 80) for n in row_names[:4]] + ([f"+{len(row_names) - 4} more"]
                                                                if len(row_names) > 4 else []),
                "issuer": issuer_label(str(row.get("issuer_name", ""))),
                "not_before": str(row.get("not_before", ""))[:10], "not_after": str(row.get("not_after", ""))[:10],
                "url": f"https://crt.sh/?id={row.get('id')}"}

    dated.sort(key=lambda item: item[0])
    recent.sort(key=lambda item: item[0], reverse=True)
    return {
        "certificates": len(certs), "valid": valid, "expired": expired,
        "subdomain_count": len(names),
        "subdomains": sorted(newest),
        "wildcards": sorted(wildcards)[:30],
        "issuers": [{"issuer": k, "certificates": v} for k, v in
                    sorted(issuers.items(), key=lambda kv: kv[1], reverse=True)[:10]],
        "recently_issued": {"days": 30, "count": len(recent), "latest": [brief(r) for _, r in recent[:8]]},
        "earliest": brief(dated[0][1]) if dated else None,
        "latest": brief(dated[-1][1]) if dated else None,
    }


class Certificate_Transparency_Tool(BaseTool):
    tool_category = "Security"
    load_with_all = False

    def __init__(self) -> None:
        super().__init__(
            tool_name="Certificate_Transparency_Tool",
            tool_description="Searches Certificate Transparency logs (crt.sh, no key) for TLS certificates issued for "
                             "a domain and its subdomains: unique subdomains discovered (wildcards listed apart), "
                             "issuers with counts, certificates issued in the last 30 days, valid vs expired counts "
                             "and the earliest and latest certificate. Use it for subdomain discovery or to spot "
                             "unexpected certificates; for the certificate a server presents now use "
                             "TLS_Certificate_Tool.",
            tool_version="1.0.0",
            input_types={
                "domain": "str - The registered domain, e.g. 'example.com' (a URL or '*.example.com' is accepted).",
                "include_subdomains": "bool - Also search *.domain (default True); False searches the exact name only.",
                "include_expired": "bool - Include expired certificates (default True); False makes the query lighter.",
                "limit": "int - Maximum subdomains to list, most recently seen first (default 200, at most 300).",
            },
            output_type="dict - {'domain', 'certificates', 'valid', 'expired', 'subdomain_count', 'subdomains': "
                        "[...], 'wildcards': [...], 'issuers': [{'issuer', 'certificates'}], 'recently_issued': "
                        "{'count', 'latest': [...]}, 'earliest', 'latest', 'results_capped', 'source'}; {'error': ...} "
                        "on failure.",
            demo_commands=[
                {"command": 'execution = tool.execute(domain="python.org")',
                 "description": "Find subdomains and issuers of python.org from CT logs."},
                {"command": 'execution = tool.execute(domain="example.com", include_expired=False, limit=50)',
                 "description": "Only currently valid certificates, listing 50 subdomains."},
            ],
            user_metadata={
                "limitation": "crt.sh is slow and often overloaded: calls can take 20+ seconds or fail (retry later). "
                              "At most 2,000 rows per query are read, so very large domains are summarized from a "
                              "sample ('results_capped': true). CT only shows names that got public certificates; "
                              "names covered only by a wildcard stay hidden, and listed names may no longer exist.",
                "best_practice": "Use the registered domain (example.com, not www.example.com). For big domains set "
                                 "include_expired=False. Check found hosts with TLS_Certificate_Tool or "
                                 "Security_Headers_Tool.",
            },
        )

    def execute(self, domain: str = "", include_subdomains: bool = True, include_expired: bool = True,
                limit: int = 200) -> Dict[str, Any]:
        try:
            domain = normalize_domain(domain)
        except ToolError as exc:
            return error_result(str(exc))
        limit = _as_int(limit, 200, 1, 300)
        include_expired = _as_bool(include_expired, True)
        queries = [domain] + ([f"%.{domain}"] if _as_bool(include_subdomains, True) else [])
        timeout = max(5.0, min(25.0, time_left(40.0) - 6.0))
        outcomes: Dict[str, Any] = {}
        with ThreadPoolExecutor(max_workers=len(queries)) as pool:
            futures = {q: pool.submit(contextvars.copy_context().run, _crtsh_query, q, include_expired, timeout)
                       for q in queries}
            for query, future in futures.items():
                try:
                    outcomes[query] = future.result()
                except ToolError as exc:
                    outcomes[query] = exc
        failures = {q: str(v) for q, v in outcomes.items() if isinstance(v, Exception)}
        if len(failures) == len(queries):
            detail = next(iter(failures.values()))
            return error_result("crt.sh could not be queried; it is often slow or overloaded. Try again in a minute"
                                + ("" if not include_expired else ", or pass include_expired=False for a lighter query")
                                + ".", detail=detail, source="https://crt.sh")
        rows: List[Dict[str, Any]] = []
        capped = False
        for value in outcomes.values():
            if not isinstance(value, Exception):
                rows += value[0]
                capped = capped or value[1]
        summary = summarize_ct(domain, rows, limit, _utcnow())
        notes = []
        if failures:
            notes += [f"Query {q!r} failed: {msg}" for q, msg in failures.items()]
        if capped:
            notes.append(f"crt.sh returned more than {CT_MAX_ROWS} rows; the counts describe the rows read, not all "
                         "certificates.")
        if summary["subdomain_count"] > len(summary["subdomains"]):
            notes.append(f"Listing {len(summary['subdomains'])} of {summary['subdomain_count']} names (the most "
                         "recently seen).")
        if not rows:
            notes.append("No certificates found in CT logs for this name.")
        result = {"domain": domain, **summary, "rows_read": len(rows), "results_capped": capped,
                  "include_expired": include_expired, "notes": notes,
                  "source": f"https://crt.sh/?q={quote('%.' + domain if len(queries) > 1 else domain, safe='')}"}
        while len(json.dumps(result, default=str)) > 9000 and len(result["subdomains"]) > 20:
            result["subdomains"] = result["subdomains"][: len(result["subdomains"]) * 3 // 4]
            result["notes"] = [n for n in notes if not n.startswith("Listing")] + [
                f"Listing {len(result['subdomains'])} of {summary['subdomain_count']} names to keep the result short."]
        return result
