"""Tests for tooler/tools/extra/sec_web.py (no network: fetch_public_url, sockets and TLS are faked)."""

import json
import socket
import ssl
from datetime import datetime, timezone

import pytest

from tooler.tools.extra import sec_web
from tooler.tools.extra._common import CATEGORIES, FetchResult, ToolError

LEAF_RSA_PEM = """-----BEGIN CERTIFICATE-----
MIIELjCCAxagAwIBAgIGChssPU5fMA0GCSqGSIb3DQEBCwUAMEUxCzAJBgNVBAYT
AlVTMRkwFwYDVQQKDBBFeGFtcGxlIFRlc3QgUEtJMRswGQYDVQQDDBJFeGFtcGxl
IFRlc3QgQ0EgUjEwHhcNMjYwNjAxMDAwMDAwWhcNMjYxMjMxMjM1OTU5WjBTMQsw
CQYDVQQGEwJVUzEVMBMGA1UECgwMRXhhbXBsZSBDb3JwMRMwEQYDVQQLDApTw6lj
dXJpdMOpMRgwFgYDVQQDDA93d3cuZXhhbXBsZS5jb20wggEiMA0GCSqGSIb3DQEB
AQUAA4IBDwAwggEKAoIBAQDMC0oHd7c6KuDswqXcbOGDlztgSlxgglTS9zUfDTMg
qkrbCLRPmbaZA8jurJWJBzwDE2tPYKgOUW+0+DtT7ZkOh8fE6T74Zi2ognUI9eBY
UiRaltcpWUioLMLV/AHeyPHjD5fNPKQXqi2z3e3LtccEpsS0gtNr2rrfQdqFqEfQ
1emLJ2HfsIoVYELrgRYEAJfx1nVWkfZll8VjP2S+vL26BswTDxNvOVdwJDVngTey
arhTTxMqEJ6TFJrBDS7l0EX1u/19qvKR6zHHnENPQTY4+L1wMxcUGiwV2QuCdfNd
0FFLmKwZK/tzUVt8KOs1r4q52gUbk3dnyM9SdTR+jZEHAgMBAAGjggEUMIIBEDBA
BgNVHREEOTA3gg93d3cuZXhhbXBsZS5jb22CC2V4YW1wbGUuY29tghEqLmFwaS5l
eGFtcGxlLmNvbYcEXbjXDjAMBgNVHRMBAf8EAjAAMB0GA1UdJQQWMBQGCCsGAQUF
BwMBBggrBgEFBQcDAjBqBggrBgEFBQcBAQReMFwwKAYIKwYBBQUHMAGGHGh0dHA6
Ly9vY3NwLmV4YW1wbGUtcGtpLnRlc3QwMAYIKwYBBQUHMAKGJGh0dHA6Ly9jZXJ0
cy5leGFtcGxlLXBraS50ZXN0L3IxLmRlcjAzBgNVHR8ELDAqMCigJqAkhiJodHRw
Oi8vY3JsLmV4YW1wbGUtcGtpLnRlc3QvcjEuY3JsMA0GCSqGSIb3DQEBCwUAA4IB
AQAsIVTVV6jG3J4QCmKfCMB1DD5ckbpf5hYEng1qxU/yZYof+B9eSV6dY4ejnNX3
RthvBWN0Q83R+cPhB4iEf0kuOJoQYTHEsd8tc6gQGJ5hZ3iKckxcMmHp/TzMLOXM
dvcztsgR2k+EhnpIhtIV0x944XnYpJ30gX5Y5XM88/AA8GsCEwoeJFluwkULAfT4
nSvFEjI1hUHnk9mjeVti7BSCTExxYTVTK7HDFnpjwIxUJjGIMjtmneOO9p/oS8Qq
nqBii/F49BSm/1JkkrR66IvHCJHUqMSGXoFsueD9liCbuMGNYqZPQDxy+GJfO5z4
qiM+kib1QtXcmnlAHIg7L0I2
-----END CERTIFICATE-----
"""
SELF_SIGNED_EC_PEM = """-----BEGIN CERTIFICATE-----
MIIBjDCCATKgAwIBAgICEJIwCgYIKoZIzj0EAwIwNTEYMBYGA1UECgwPU2VsZiBT
aWduZWQgTHRkMRkwFwYDVQQDDBBzZWxmLmV4YW1wbGUub3JnMCAXDTIwMDEwMTAw
MDAwMFoYDzIwNTEwNjAxMDAwMDAwWjA1MRgwFgYDVQQKDA9TZWxmIFNpZ25lZCBM
dGQxGTAXBgNVBAMMEHNlbGYuZXhhbXBsZS5vcmcwWTATBgcqhkjOPQIBBggqhkjO
PQMBBwNCAARWdJo9sFKGzDXIMv3N2bxZe5KOmvtTHOZfZX1v8Pj6smfVOQGN5Idd
msIRUOjg2Qu0V28S23E9j9S7XrQT5kYbozAwLjAbBgNVHREEFDASghBzZWxmLmV4
YW1wbGUub3JnMA8GA1UdEwEB/wQFMAMBAf8wCgYIKoZIzj0EAwIDSAAwRQIgIqCO
djesNCamr7PXr8lB7oYdDZ/NoByLkE7cm/JcjRgCIQDr1n92p+bOvndUPgetJJHz
L0KTW22Eksf1J1Jaur49+w==
-----END CERTIFICATE-----
"""
LEAF_DER = ssl.PEM_cert_to_DER_cert(LEAF_RSA_PEM)
SELF_DER = ssl.PEM_cert_to_DER_cert(SELF_SIGNED_EC_PEM)
NOW = datetime(2026, 12, 1, tzinfo=timezone.utc)


@pytest.fixture(autouse=True)
def fixed_now(monkeypatch):
    monkeypatch.setattr(sec_web, "_utcnow", lambda: NOW)
    sec_web._CT_CACHE.clear()
    yield
    sec_web._CT_CACHE.clear()


def fetch(url, status=200, headers=None, body=b"", redirects=None):
    return FetchResult(url, status, {k.lower(): v for k, v in (headers or {}).items()}, body, redirects or [], 5,
                       False)


@pytest.mark.parametrize("cls", [sec_web.Security_Headers_Tool, sec_web.TLS_Certificate_Tool,
                                 sec_web.Certificate_Transparency_Tool])
def test_cards(cls):
    tool = cls()
    assert tool.tool_name == cls.__name__
    assert tool.tool_category == "Security" and tool.tool_category in CATEGORIES
    assert cls.load_with_all is False and not cls.require_llm_engine
    assert tool.demo_commands and all(d["command"].startswith("execution = tool.execute(") for d in tool.demo_commands)
    assert tool.user_metadata["limitation"] and tool.input_types


# --------------------------------------------------------------------------- #
# Security headers
# --------------------------------------------------------------------------- #
STRONG = {
    "Strict-Transport-Security": "max-age=63072000; includeSubDomains; preload",
    "Content-Security-Policy": "default-src 'self'; script-src 'nonce-abc' 'strict-dynamic'; object-src 'none'; "
                               "base-uri 'self'; frame-ancestors 'none'",
    "X-Content-Type-Options": "nosniff",
    "Referrer-Policy": "strict-origin-when-cross-origin",
    "Permissions-Policy": "camera=(), microphone=()",
    "Cross-Origin-Opener-Policy": "same-origin",
    "Cross-Origin-Embedder-Policy": "require-corp",
    "Cross-Origin-Resource-Policy": "same-origin",
    "Set-Cookie": "__Host-sid=abc; Path=/; Secure; HttpOnly; SameSite=Lax",
    "Server": "nginx",
}


def test_strong_headers_get_a_plus():
    report = sec_web.grade_headers("https://example.com/", 200, STRONG,
                                   redirect_check={"status": "redirects", "detail": "301"})
    assert report["grade"] == "A+" and report["score"] == 100
    assert all(c["status"] in ("pass", "info") for c in report["breakdown"])
    assert report["cookies"][0] == {"name": "__Host-sid", "secure": True, "httponly": True, "samesite": "Lax",
                                    "domain": None, "issues": []}
    assert "abc" not in json.dumps(report["cookies"])  # cookie values are never returned


def test_weak_headers_fail_with_recommendations():
    headers = {
        "Content-Security-Policy": "script-src 'self' 'unsafe-inline' 'unsafe-eval' https:",
        "X-Frame-Options": "ALLOW-FROM https://a.example",
        "Referrer-Policy": "unsafe-url",
        "Set-Cookie": "sid=1; Expires=Wed, 21 Oct 2026 07:28:00 GMT; Path=/, pref=dark, "
                      "__Host-x=1; Domain=example.com; Secure",
        "Server": "Apache/2.4.41 (Ubuntu)", "X-Powered-By": "PHP/8.1.2",
        "Access-Control-Allow-Origin": sec_web.PROBE_ORIGIN, "Access-Control-Allow-Credentials": "true",
        "X-XSS-Protection": "1; mode=block",
    }
    report = sec_web.grade_headers("https://example.com/", 200, headers,
                                   redirect_check={"status": "no_redirect", "detail": "no"})
    checks = {c["check"]: c for c in report["breakdown"]}
    assert report["grade"] in ("D", "F")
    assert checks["Strict-Transport-Security"]["points"] == 0
    csp_issues = " ".join(report["csp"]["issues"])
    assert "unsafe-inline" in csp_issues and "unsafe-eval" in csp_issues and "https:" in csp_issues
    assert "base-uri" in csp_issues and "object-src" in csp_issues
    assert checks["Clickjacking protection"]["points"] == 2
    assert checks["Referrer-Policy"]["points"] == 0
    assert checks["CORS"]["points"] == 0 and "Reflects any Origin" in checks["CORS"]["detail"]
    assert "Apache/2.4.41" in checks["Information leaks"]["detail"] and checks["Information leaks"]["points"] == 1
    assert [c["name"] for c in report["cookies"]] == ["sid", "pref", "__Host-x"]
    assert any("__Host-" in i for i in report["cookies"][2]["issues"])
    assert report["recommendations"][0]["priority"] == "high"
    assert any(r["header"].startswith("Strict-Transport-Security: max-age=63072000") for r in report["recommendations"])
    assert any("X-XSS-Protection" in n for n in report["notes"])


def test_csp_semantics():
    nonce = sec_web.analyze_csp(sec_web.parse_csp("script-src 'nonce-x' 'unsafe-inline'; default-src 'none'"))
    assert "unsafe-inline" not in nonce["script"] and nonce["object_none"]
    # two policies: the second restricts scripts, so the first's unsafe-inline is not effective
    two = sec_web.analyze_csp(sec_web.parse_csp("script-src 'unsafe-inline' *, script-src 'self'"))
    assert two["script"] == {}
    none = sec_web.analyze_csp(sec_web.parse_csp("frame-ancestors 'self'"))
    assert "unsafe-inline" in none["script"] and none["points"] < 10
    meta = sec_web.analyze_csp(sec_web.parse_csp("default-src 'self'; frame-ancestors 'none'"), via_meta=True)
    assert not meta["frame_ancestors"] and any("meta" in i for i in meta["issues"])


def test_report_only_and_meta_and_plain_http():
    ro = sec_web.grade_headers("https://a.example/", 200, {"Content-Security-Policy-Report-Only": "default-src 'self'"})
    assert next(c for c in ro["breakdown"] if c["check"] == "Content-Security-Policy")["points"] == 2
    html = '<html><head><meta http-equiv="Content-Security-Policy" content="default-src \'self\'"></head></html>'
    meta = sec_web.grade_headers("https://a.example/", 200, {}, body_text=html)
    assert meta["csp"]["source"] == "meta tag"
    plain = sec_web.grade_headers("http://a.example/", 200, dict(STRONG))
    assert plain["https"] is False and plain["grade"] in ("C", "D", "F")
    assert any("capped at C" in n for n in plain["notes"]) or plain["grade"] != "B"


def test_hsts_and_cookie_parsing():
    assert sec_web.parse_hsts("max-age=300") == {"max_age": 300, "include_subdomains": False, "preload": False}
    assert sec_web.parse_hsts('max-age="31536000"; includeSubDomains')["max_age"] == 31536000
    short = sec_web.grade_headers("https://a.example/", 200, {"Strict-Transport-Security": "max-age=0"})
    assert next(c for c in short["breakdown"] if c["check"] == "Strict-Transport-Security")["points"] == 0
    cookie = sec_web.analyze_cookie("a=1; SameSite=None", https=True)
    assert cookie["samesite"] == "None" and any("SameSite=None" in i for i in cookie["issues"])


def test_headers_execute(monkeypatch):
    calls = []

    def fake_fetch(url, method="GET", headers=None, max_bytes=0, max_redirects=5, timeout=None):
        calls.append((url, method, headers))
        if url.startswith("http://"):
            return fetch("https://example.com/", status=200, redirects=[
                {"status": 301, "from": url, "to": "https://example.com/"}])
        return fetch("https://example.com/", headers=STRONG, body=b"<html></html>")

    monkeypatch.setattr(sec_web, "fetch_public_url", fake_fetch)
    out = sec_web.Security_Headers_Tool().execute(url="example.com")
    assert out["grade"] == "A+" and out["final_url"] == "https://example.com/"
    assert calls[0] == ("https://example.com", "GET", {"Origin": sec_web.PROBE_ORIGIN})
    assert calls[1][0] == "http://example.com/" and calls[1][1] == "HEAD"
    assert "redirects (301)" in next(c for c in out["breakdown"] if c["check"] == "HTTP to HTTPS redirect")["detail"]
    assert len(json.dumps(out)) < 9000
    calls.clear()
    out = sec_web.Security_Headers_Tool().execute(url="https://example.com", check_http_redirect="false")
    assert len(calls) == 1


def test_headers_errors(monkeypatch):
    assert "error" in sec_web.Security_Headers_Tool().execute(url="")

    def refuse(url, **kw):
        raise ToolError("The TLS certificate of bad.example could not be verified.")

    monkeypatch.setattr(sec_web, "fetch_public_url", refuse)
    out = sec_web.Security_Headers_Tool().execute(url="https://bad.example")
    assert "TLS_Certificate_Tool" in out["error"]


def test_http_redirect_unreachable(monkeypatch):
    def fake_fetch(url, **kw):
        if url.startswith("http://"):
            raise ToolError("a.example did not answer in time.")
        return fetch(url, headers=STRONG)

    monkeypatch.setattr(sec_web, "fetch_public_url", fake_fetch)
    out = sec_web.Security_Headers_Tool().execute(url="https://a.example/")
    check = next(c for c in out["breakdown"] if c["check"] == "HTTP to HTTPS redirect")
    assert check["status"] == "info" and check["points"] == 5


# --------------------------------------------------------------------------- #
# TLS certificate
# --------------------------------------------------------------------------- #
def test_parse_certificate_rsa():
    cert = sec_web.parse_certificate(LEAF_DER)
    assert cert["subject"] == {"C": "US", "O": "Example Corp", "OU": "Sécurité", "CN": "www.example.com"}
    assert cert["issuer"]["CN"] == "Example Test CA R1"
    assert cert["serial_number"] == "0A1B2C3D4E5F"
    assert cert["dns_names"] == ["www.example.com", "example.com", "*.api.example.com"]
    assert cert["ip_addresses"] == ["93.184.215.14"]
    assert cert["not_after"] == datetime(2026, 12, 31, 23, 59, 59, tzinfo=timezone.utc)
    assert cert["public_key"] == {"type": "RSA", "bits": 2048}
    assert cert["signature_algorithm"] == "sha256WithRSAEncryption"
    assert cert["ocsp_urls"] == ["http://ocsp.example-pki.test"]
    assert cert["ca_issuer_urls"] == ["http://certs.example-pki.test/r1.der"]
    assert cert["crl_urls"] == ["http://crl.example-pki.test/r1.crl"]
    assert cert["extended_key_usage"] == ["serverAuth", "clientAuth"] and cert["is_ca"] is False


def test_parse_certificate_ec_generalized_time():
    cert = sec_web.parse_certificate(SELF_DER)
    assert cert["public_key"] == {"type": "EC", "curve": "P-256", "bits": 256}
    assert cert["signature_algorithm"] == "ecdsa-with-SHA256" and cert["is_ca"] is True
    assert cert["not_after"].year == 2051 and cert["serial_number"] == "1092"
    with pytest.raises(ValueError):
        sec_web.parse_certificate(LEAF_DER[:100])


def test_hostname_matching():
    names = ["www.example.com", "*.api.example.com"]
    assert sec_web.hostname_matches("WWW.example.com.", names, [])
    assert sec_web.hostname_matches("v1.api.example.com", names, [])
    assert not sec_web.hostname_matches("a.b.api.example.com", names, [])
    assert not sec_web.hostname_matches("api.example.com", names, [])
    assert sec_web.hostname_matches("93.184.215.14", names, ["93.184.215.14"])


def fake_resolver(address="93.184.215.14"):
    def getaddrinfo(host, port, *args, **kwargs):
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (address, port))]
    return getaddrinfo


def test_tls_execute_verified(monkeypatch):
    monkeypatch.setattr(sec_web.socket, "getaddrinfo", fake_resolver())
    seen = {}

    def handshake(family, sockaddr, hostname, context, timeout):
        seen.update(sockaddr=sockaddr, hostname=hostname, verify=context.verify_mode)
        return {"der": LEAF_DER, "version": "TLSv1.3", "cipher": ("TLS_AES_256_GCM_SHA384", "TLSv1.3", 256),
                "chain": [LEAF_DER, SELF_DER]}

    monkeypatch.setattr(sec_web, "_tls_handshake", handshake)
    out = sec_web.TLS_Certificate_Tool().execute(host="https://www.example.com/path", port="443")
    assert seen == {"sockaddr": ("93.184.215.14", 443), "hostname": "www.example.com", "verify": ssl.CERT_REQUIRED}
    assert out["verified"] and out["verification_error"] is None and out["hostname_match"]
    assert out["tls_version"] == "TLSv1.3" and out["cipher"]["bits"] == 256
    assert out["certificate"]["days_until_expiry"] == 30
    assert out["chain"][0]["subject"] == "self.example.org"
    assert "protocols" not in out and len(json.dumps(out)) < 8000


def test_tls_execute_expired_unverified(monkeypatch):
    monkeypatch.setattr(sec_web.socket, "getaddrinfo", fake_resolver())
    monkeypatch.setattr(sec_web, "_utcnow", lambda: datetime(2027, 2, 1, tzinfo=timezone.utc))

    def handshake(family, sockaddr, hostname, context, timeout):
        if context.verify_mode == ssl.CERT_REQUIRED:
            exc = ssl.SSLCertVerificationError(1, "certificate verify failed")
            exc.verify_code, exc.verify_message = 10, "certificate has expired"
            raise exc
        return {"der": LEAF_DER, "version": "TLSv1.2", "cipher": ("ECDHE-RSA-AES128-GCM-SHA256", "TLSv1.2", 128),
                "chain": []}

    monkeypatch.setattr(sec_web, "_tls_handshake", handshake)
    out = sec_web.TLS_Certificate_Tool().execute(host="other.example.com:8443")
    assert out["port"] == 8443 and out["verified"] is False
    assert out["verification_error"]["kind"] == "expired"
    assert out["hostname_match"] is False
    assert out["certificate"]["days_until_expiry"] < 0
    assert out["warnings"][0].startswith("Not trusted") and any("Expired" in w for w in out["warnings"])


def test_tls_protocol_probe(monkeypatch):
    monkeypatch.setattr(sec_web.socket, "getaddrinfo", fake_resolver())

    def handshake(family, sockaddr, hostname, context, timeout):
        if context.maximum_version in (ssl.TLSVersion.TLSv1, ssl.TLSVersion.TLSv1_1):
            raise ssl.SSLError(1, "[SSL: TLSV1_ALERT_PROTOCOL_VERSION] tlsv1 alert protocol version")
        version = "TLSv1.2" if context.maximum_version == ssl.TLSVersion.TLSv1_2 else "TLSv1.3"
        return {"der": LEAF_DER, "version": version, "cipher": ("X", version, 128), "chain": []}

    monkeypatch.setattr(sec_web, "_tls_handshake", handshake)
    out = sec_web.TLS_Certificate_Tool().execute(host="www.example.com", check_protocols=True)
    protocols = out["protocols"]
    assert protocols["TLSv1.2"] == "accepted" and protocols["TLSv1.3"] == "accepted"
    assert protocols["TLSv1.0"] in ("rejected", "not testable (disabled in the local OpenSSL)",
                                    "not testable (not supported by the local OpenSSL)")


def test_tls_errors(monkeypatch):
    tool = sec_web.TLS_Certificate_Tool()
    assert "error" in tool.execute(host="")
    assert "Local" in tool.execute(host="localhost")["error"]
    assert "not a valid" in tool.execute(host="bad host!")["error"]
    monkeypatch.setattr(sec_web.socket, "getaddrinfo", fake_resolver("10.0.0.5"))
    assert "private" in tool.execute(host="intranet.example.com")["error"]
    monkeypatch.setattr(sec_web.socket, "getaddrinfo", fake_resolver())

    def refused(*args):
        raise ConnectionRefusedError()

    monkeypatch.setattr(sec_web, "_tls_handshake", refused)
    assert "refused" in tool.execute(host="www.example.com", port=8443)["error"]

    def not_tls(*args):
        raise ssl.SSLError(1, "wrong version number")

    monkeypatch.setattr(sec_web, "_tls_handshake", not_tls)
    assert "handshake" in tool.execute(host="www.example.com")["error"]


def test_tls_handshake_uses_socket_and_context(monkeypatch):
    events = []

    class FakeSocket:
        def __init__(self, family, kind):
            events.append(("socket", family))

        def settimeout(self, value):
            events.append(("timeout", value))

        def connect(self, addr):
            events.append(("connect", addr))

        def close(self):
            events.append("close")

    class FakeTLS:
        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

        def getpeercert(self, binary_form=False):
            return LEAF_DER

        def version(self):
            return "TLSv1.3"

        def cipher(self):
            return ("TLS_AES_128_GCM_SHA256", "TLSv1.3", 128)

        def get_unverified_chain(self):
            return [LEAF_DER]

    class FakeContext:
        def wrap_socket(self, sock, server_hostname=None):
            events.append(("wrap", server_hostname))
            return FakeTLS()

    monkeypatch.setattr(sec_web.socket, "socket", FakeSocket)
    info = sec_web._tls_handshake(socket.AF_INET, ("93.184.215.14", 443), "www.example.com", FakeContext(), 4.0)
    assert info["der"] == LEAF_DER and info["chain"] == [LEAF_DER]
    assert events == [("socket", socket.AF_INET), ("timeout", 4.0), ("connect", ("93.184.215.14", 443)),
                      ("wrap", "www.example.com"), "close"]


# --------------------------------------------------------------------------- #
# Certificate Transparency
# --------------------------------------------------------------------------- #
def ct_row(cid, names, not_before, not_after, issuer="C=US, O=Let's Encrypt, CN=R11", serial=None):
    return {"id": cid, "issuer_ca_id": 1, "issuer_name": issuer, "common_name": names.split("\n")[0],
            "name_value": names, "entry_timestamp": not_before + "T01:00:00.123", "not_before": not_before + "T00:00:00",
            "not_after": not_after + "T00:00:00", "serial_number": serial or f"{cid:x}"}


ROWS = [
    ct_row(1, "example.com\nwww.example.com", "2026-11-20", "2027-02-18"),
    ct_row(2, "*.example.com\nexample.com", "2026-06-01", "2026-08-30"),
    ct_row(3, "api.example.com\nmail@example.com\nnot-example.org", "2025-01-01", "2025-04-01",
           issuer='C=US, O="DigiCert, Inc.", CN=DigiCert TLS RSA SHA256 2020 CA1'),
    ct_row(4, "api.example.com", "2026-11-25", "2027-02-23", serial="1"),  # same serial+issuer as row 1
]


def test_summarize_ct():
    summary = sec_web.summarize_ct("example.com", ROWS, 200, NOW)
    assert summary["certificates"] == 3  # row 4 duplicates row 1 (issuer + serial)
    assert summary["subdomains"] == ["api.example.com", "example.com", "www.example.com"]
    assert summary["wildcards"] == ["*.example.com"]
    assert summary["valid"] == 1 and summary["expired"] == 2
    assert summary["issuers"][0] == {"issuer": "Let's Encrypt (R11)", "certificates": 2}
    assert summary["issuers"][1]["issuer"] == "DigiCert, Inc. (DigiCert TLS RSA SHA256 2020 CA1)"
    assert summary["recently_issued"]["count"] == 1 and summary["recently_issued"]["latest"][0]["id"] == 1
    assert summary["earliest"]["id"] == 3 and summary["latest"]["url"] == "https://crt.sh/?id=1"
    assert sec_web.summarize_ct("example.com", ROWS, 1, NOW)["subdomains"] == ["example.com"]


def test_json_prefix_parser():
    body = json.dumps(ROWS).encode()
    assert sec_web.parse_json_array_prefix(body, 10) == (ROWS, False)
    rows, capped = sec_web.parse_json_array_prefix(body, 2)
    assert len(rows) == 2 and capped
    rows, capped = sec_web.parse_json_array_prefix(body[:-40], 10)
    assert len(rows) == 3 and capped
    assert sec_web.parse_json_array_prefix(b"[]", 10) == ([], False)
    with pytest.raises(ToolError):
        sec_web.parse_json_array_prefix(b"<html>502 Bad Gateway</html>", 10)


def test_normalize_domain():
    assert sec_web.normalize_domain("https://*.Example.COM/path") == "example.com"
    assert sec_web.normalize_domain("%.bücher.de") == "xn--bcher-kva.de"
    for bad in ("", "localhost", "1.2.3.4", "a b.com"):
        with pytest.raises(ToolError):
            sec_web.normalize_domain(bad)


def test_ct_execute(monkeypatch):
    urls = []

    def fake_fetch(url, method="GET", headers=None, max_bytes=0, max_redirects=5, timeout=None):
        urls.append(url)
        rows = ROWS[:2] if "%25." in url else ROWS[2:3]
        return fetch(url, body=json.dumps(rows).encode())

    monkeypatch.setattr(sec_web, "fetch_public_url", fake_fetch)
    tool = sec_web.Certificate_Transparency_Tool()
    out = tool.execute(domain="Example.com", limit="50")
    assert sorted(urls) == ["https://crt.sh/?q=%25.example.com&output=json&deduplicate=Y",
                            "https://crt.sh/?q=example.com&output=json&deduplicate=Y"]
    assert out["domain"] == "example.com" and out["certificates"] == 3 and out["rows_read"] == 3
    assert out["source"] == "https://crt.sh/?q=%25.example.com" and not out["results_capped"]
    tool.execute(domain="example.com", limit=50)  # cached
    assert len(urls) == 2
    out = tool.execute(domain="example.com", include_subdomains="no", include_expired=False)
    assert urls[-1].endswith("exclude=expired") and "%25" not in urls[-1]


def test_ct_failures(monkeypatch):
    def down(url, **kw):
        if "%25." in url:
            raise ToolError("crt.sh did not answer in time.")
        return fetch(url, status=502, body=b"<html>502</html>")

    monkeypatch.setattr(sec_web, "fetch_public_url", down)
    out = sec_web.Certificate_Transparency_Tool().execute(domain="example.com")
    assert "Try again" in out["error"] and out["detail"]

    def half(url, **kw):
        if "%25." in url:
            raise ToolError("crt.sh did not answer in time.")
        return fetch(url, body=json.dumps(ROWS[:1]).encode())

    monkeypatch.setattr(sec_web, "fetch_public_url", half)
    out = sec_web.Certificate_Transparency_Tool().execute(domain="example.com")
    assert out["certificates"] == 1 and any("failed" in n for n in out["notes"])
    assert "error" in sec_web.Certificate_Transparency_Tool().execute(domain="not a domain")


def test_ct_output_is_bounded(monkeypatch):
    rows = [ct_row(i, f"host-number-{i:04d}.department.example.com", "2026-11-01", "2027-01-30")
            for i in range(1, 600)]

    def fake_fetch(url, **kw):
        return fetch(url, body=json.dumps(rows).encode())

    monkeypatch.setattr(sec_web, "fetch_public_url", fake_fetch)
    out = sec_web.Certificate_Transparency_Tool().execute(domain="example.com", limit=300)
    assert len(json.dumps(out)) <= 9000 and out["subdomain_count"] == 599
    assert any("Listing" in n for n in out["notes"])
