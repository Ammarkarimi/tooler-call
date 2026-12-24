import base64
import json

import pytest

from tooler.tools.extra import _common, sec_dns
from tooler.tools.extra._common import CATEGORIES, FetchResult, ToolError

TYPES = sec_dns.RR_TYPES


def doh(answers=(), status=0, ad=False, authority=(), comment=None):
    data = {"Status": status, "TC": False, "AD": ad,
            "Answer": [{"name": n, "type": TYPES.get(t, t), "TTL": ttl, "data": d} for n, t, d, ttl in answers]}
    if authority:
        data["Authority"] = [{"name": n, "type": 6, "TTL": 300, "data": d} for n, d in authority]
    if comment:
        data["Comment"] = comment
    return data


def der(tag, content):
    size = len(content)
    head = bytes([size]) if size < 128 else bytes([0x80 | ((size.bit_length() + 7) // 8)]) + size.to_bytes(
        (size.bit_length() + 7) // 8, "big")
    return bytes([tag]) + head + content


def rsa_spki(bits):
    modulus = ((1 << (bits - 1)) | 1).to_bytes(bits // 8, "big")
    key = der(0x30, der(0x02, b"\x00" + modulus) + der(0x02, b"\x01\x00\x01"))
    alg = der(0x30, der(0x06, bytes.fromhex("2a864886f70d010101")) + der(0x05, b""))
    return base64.b64encode(der(0x30, alg + der(0x03, b"\x00" + key))).decode()


GITHUB_1024 = ("MIGfMA0GCSqGSIb3DQEBAQUAA4GNADCBiQKBgQCxZC/z2cK+2s1f/ktzSDSeFzkfIHrjwtGFsfKMAYvKaXjPVNzKykpbXBkX5nB7dVUTF"
               "ttda7aROr2iSrIseQ27Ui+4rUZVzgFanE8RaXhYM9n5wPKNv8GtLJk7JgcsYZ7ErgID4uW2sEYyV/dnRYw6rDzOaeRKkKELTUfJI5ebLQ"
               "IDAQAB")


@pytest.fixture(autouse=True)
def _clear():
    _common.clear_cache()
    yield
    _common.clear_cache()


def install_dns(monkeypatch, zone, google=None, cloudflare_fails=False, calls=None):
    """zone: {(name, type): doh dict}; google: an optional different zone for dns.google."""
    def fake(url, params=None, headers=None, **kw):
        if calls is not None:
            calls.append((url, params))
        is_google = "dns.google" in url
        if cloudflare_fails and not is_google:
            raise ToolError("cloudflare-dns.com did not answer in time.")
        table = google if (is_google and google is not None) else zone
        return table.get((params["name"], params["type"]), doh(status=3))
    monkeypatch.setattr(sec_dns, "http_get", fake)


@pytest.mark.parametrize("cls", [sec_dns.DNS_Lookup_Tool, sec_dns.Email_Security_Tool, sec_dns.RDAP_Lookup_Tool])
def test_cards(cls):
    tool = cls()
    assert tool.tool_name == cls.__name__
    assert tool.tool_category in CATEGORIES
    assert cls.load_with_all is False
    assert tool.demo_commands and all("execution = tool.execute(" in d["command"] for d in tool.demo_commands)
    assert tool.user_metadata["limitation"] and tool.input_types


def test_normalize_domain():
    assert sec_dns.normalize_domain("München.DE.") == "xn--mnchen-3ya.de"
    assert sec_dns.normalize_domain("https://www.Example.com:8443/path?q=1") == "www.example.com"
    assert sec_dns.normalize_domain("jane@contoso.com") == "contoso.com"
    assert sec_dns.normalize_domain("_dmarc.example.com") == "_dmarc.example.com"
    for bad in ("", "exa mple.com", "-bad.com", "a..b", "x" * 64 + ".com"):
        with pytest.raises(ToolError):
            sec_dns.normalize_domain(bad)
    with pytest.raises(ToolError):
        sec_dns.normalize_domain("localhost", min_labels=2)
    assert sec_dns.organizational_domain("www.bbc.co.uk") == "bbc.co.uk"
    assert sec_dns.organizational_domain("a.b.example.com") == "example.com"


def test_txt_text_joins_and_unescapes():
    assert sec_dns.txt_text('"v=spf1 include:a.com " "-all"') == "v=spf1 include:a.com -all"
    assert sec_dns.txt_text('"say \\"hi\\" caf\\195\\169"') == 'say "hi" café'
    assert sec_dns.txt_text("v=spf1 -all") == "v=spf1 -all"


def test_dns_default_types(monkeypatch):
    zone = {
        ("example.com", "A"): doh([("example.com", "A", "93.184.215.14", 300)], ad=True),
        ("example.com", "AAAA"): doh([], authority=[("example.com", "ns. host. 1 2 3 4 5")]),
        ("example.com", "MX"): doh([("example.com", "MX", "20 b.mx.example.com.", 60),
                                    ("example.com", "MX", "10 a.mx.example.com.", 60)]),
        ("example.com", "NS"): doh([("example.com", "NS", "ns1.example.net.", 86400)]),
        ("example.com", "TXT"): doh([("example.com", "TXT", '"v=spf1 " "-all"', 300)]),
    }
    install_dns(monkeypatch, zone)
    out = sec_dns.DNS_Lookup_Tool().execute(name="Example.com")
    rows = {row["type"]: row for row in out["results"]}
    assert [r["data"] for r in rows["MX"]["records"]] == ["10 a.mx.example.com", "20 b.mx.example.com"]
    assert rows["TXT"]["records"][0]["data"] == "v=spf1 -all"
    assert rows["AAAA"]["records"] == [] and "NODATA" in rows["AAAA"]["note"]
    assert out["dnssec"]["ad_flag"] is True
    assert out["source"].startswith("https://cloudflare-dns.com")


def test_dns_types_coercion_soa_and_errors(monkeypatch):
    zone = {("example.org", "SOA"): doh([("example.org", "SOA", "ns1.x.net. admin.example.org. 7 3600 600 86400 300",
                                          3600)]),
            ("example.org", "CAA"): doh([("example.org", "CAA", '0 issue "letsencrypt.org"', 300)])}
    install_dns(monkeypatch, zone)
    tool = sec_dns.DNS_Lookup_Tool()
    out = tool.execute(name="example.org", types="soa, caa")
    soa = out["results"][0]["records"][0]["info"]
    assert soa["admin_email"] == "admin@example.org" and soa["serial"] == 7
    assert "error" in tool.execute(name="example.org", types="BOGUS")
    assert "error" in tool.execute(name="")
    assert "error" in tool.execute(name="example.org", resolver="quad9")


def test_dns_reverse_lookup(monkeypatch):
    calls = []
    zone = {("8.8.8.8.in-addr.arpa", "PTR"): doh([("8.8.8.8.in-addr.arpa", "PTR", "dns.google.", 3600)])}
    install_dns(monkeypatch, zone, calls=calls)
    out = sec_dns.DNS_Lookup_Tool().execute(ip="8.8.8.8", types="A")
    assert out["query_name"] == "8.8.8.8.in-addr.arpa"
    assert out["results"][0]["records"][0]["data"] == "dns.google"
    assert out["notes"] and len(calls) == 1


def test_dns_nxdomain_and_dangling_cname(monkeypatch):
    zone = {("old.example.com", "A"): doh([("old.example.com", "CNAME", "gone.azurewebsites.net.", 300)], status=3)}
    install_dns(monkeypatch, zone)
    out = sec_dns.DNS_Lookup_Tool().execute(name="old.example.com", types=["A"])
    row = out["results"][0]
    assert row["status"] == "NXDOMAIN" and "Dangling CNAME" in row["note"]
    assert "NXDOMAIN" in out["status_meanings"]


def test_dns_servfail_dnssec(monkeypatch):
    zone = {("dnssec-failed.org", "A"): doh(status=2, comment=["EDE(9): DNSKEY Missing for dnssec-failed.org."])}
    install_dns(monkeypatch, zone)
    out = sec_dns.DNS_Lookup_Tool().execute(name="dnssec-failed.org", types="A")
    assert out["results"][0]["status"] == "SERVFAIL"
    assert "validation failed" in out["dnssec"]["meaning"]


def test_dns_fallback_to_google(monkeypatch):
    zone = {("example.com", "A"): doh([("example.com.", "A", "1.2.3.4", 60)])}
    install_dns(monkeypatch, zone, cloudflare_fails=True)
    out = sec_dns.DNS_Lookup_Tool().execute(name="example.com", types="A")
    assert out["results"][0]["records"][0]["data"] == "1.2.3.4"
    assert "dns.google" in out["source"] and out["notes"]


def test_dns_compare(monkeypatch):
    cf = {("example.com", "A"): doh([("example.com", "A", "1.1.1.1", 300)]),
          ("example.com", "MX"): doh([("example.com", "MX", "10 mx.example.com.", 300)])}
    gg = {("example.com", "A"): doh([("example.com.", "A", "2.2.2.2", 3600)]),
          ("example.com", "MX"): doh([("example.com.", "MX", "10 MX.example.com.", 100)])}
    install_dns(monkeypatch, cf, google=gg)
    out = sec_dns.DNS_Lookup_Tool().execute(name="example.com", types="A,MX", compare="true")
    rows = {row["type"]: row for row in out["results"]}
    assert rows["MX"]["match"] is True
    assert rows["A"]["match"] is False
    assert rows["A"]["only_cloudflare"] == ["1.1.1.1"] and rows["A"]["only_google"] == ["2.2.2.2"]
    assert "1 of 2" in out["summary"] and "3600" in out["summary"]


# --------------------------------------------------------------------------- #
# Email_Security_Tool
# --------------------------------------------------------------------------- #
def txt(name, *texts):
    return doh([(name, "TXT", f'"{t}"', 300) for t in texts])


def install_email(monkeypatch, zone, policy=None):
    install_dns(monkeypatch, zone)
    fetched = []

    def fake_fetch(url, **kw):
        fetched.append(url)
        if policy is None:
            raise ToolError("The host mta-sts.example.com could not be resolved.")
        return FetchResult(url, 200, {"content-type": "text/plain"}, policy.encode(), [], 5, False)
    monkeypatch.setattr(sec_dns, "fetch_public_url", fake_fetch)
    return fetched


def test_email_strong_posture(monkeypatch):
    d = "example.com"
    zone = {
        (d, "MX"): doh([(d, "MX", "1 smtp.google.com.", 300)]),
        (d, "TXT"): txt(d, "google-site-verification=x", "v=spf1 include:_spf.google.com ~all"),
        ("_spf.google.com", "TXT"): txt("_spf.google.com", "v=spf1 include:_netblocks.google.com "
                                                           "include:_netblocks2.google.com ~all"),
        ("_netblocks.google.com", "TXT"): txt("_netblocks.google.com", "v=spf1 ip4:35.190.247.0/24 ~all"),
        ("_netblocks2.google.com", "TXT"): txt("_netblocks2.google.com", "v=spf1 ip6:2001:4860:4000::/36 ~all"),
        (f"_dmarc.{d}", "TXT"): txt(f"_dmarc.{d}", "v=DMARC1; p=reject; rua=mailto:dmarc@example.com"),
        (f"google._domainkey.{d}", "TXT"): txt(f"google._domainkey.{d}", f"v=DKIM1; k=rsa; p={rsa_spki(2048)}"),
        (f"_mta-sts.{d}", "TXT"): txt(f"_mta-sts.{d}", "v=STSv1; id=20240101"),
        (f"_smtp._tls.{d}", "TXT"): txt(f"_smtp._tls.{d}", "v=TLSRPTv1; rua=mailto:tls@example.com"),
        (f"default._bimi.{d}", "TXT"): txt(f"default._bimi.{d}", "v=BIMI1; l=https://example.com/logo.svg"),
    }
    policy = "version: STSv1\nmode: enforce\nmx: smtp.google.com\nmx: *.aspmx.l.google.com\nmax_age: 604800\n"
    fetched = install_email(monkeypatch, zone, policy)
    out = sec_dns.Email_Security_Tool().execute(domain="ops@Example.com")
    assert out["grade"] == "A" and out["score"] >= 95, out
    assert out["mx"]["provider"] == "Google Workspace"
    assert out["spf"]["valid"] and out["spf"]["dns_lookups"] == 3 and out["spf"]["all"] == "~all"
    assert out["dmarc"]["policy"] == "reject"
    assert out["dkim"]["keys"] == [{"selector": "google", "key_type": "rsa", "key_bits": 2048}]
    assert out["mta_sts"]["mode"] == "enforce" and out["mta_sts"]["valid"]
    assert fetched == ["https://mta-sts.example.com/.well-known/mta-sts.txt"]
    assert not [f for f in out["fixes"] if f["priority"] == "high"]
    assert len(json.dumps(out)) <= sec_dns.RESULT_CHARS


def test_email_weak_posture(monkeypatch):
    d = "weak.example"
    includes = " ".join(f"include:s{i}.weak.example" for i in range(6))
    zone = {
        (d, "MX"): doh([(d, "MX", "10 mx.weak.example.", 300)]),
        (d, "TXT"): txt(d, f"v=spf1 a mx {includes} +all"),
        **{(f"s{i}.weak.example", "TXT"): txt(f"s{i}.weak.example", "v=spf1 include:deep.weak.example -all")
           for i in range(6)},
        ("deep.weak.example", "TXT"): txt("deep.weak.example", "v=spf1 ip4:192.0.2.1 -all"),
        (f"selector1._domainkey.{d}", "TXT"): txt(f"selector1._domainkey.{d}", f"v=DKIM1; p={GITHUB_1024}"),
    }
    install_email(monkeypatch, zone)
    out = sec_dns.Email_Security_Tool().execute(domain=d, selectors="custom1, bad selector!")
    assert out["grade"] == "F"
    assert out["spf"]["dns_lookups"] == 14 and not out["spf"]["valid"]
    assert any("at most 10" in p for p in out["spf"]["problems"])
    assert out["dmarc"] == {"found": False}
    assert out["dkim"]["keys"][0]["key_bits"] == 1024
    assert out["dkim"]["selectors_checked"][0] == "custom1" and out["dkim"]["selectors_skipped"]
    issues = " ".join(f["issue"] for f in out["fixes"])
    assert "DMARC" in issues and "1024" in issues
    assert out["fixes"][0]["priority"] == "high"


def test_email_multiple_spf_dmarc_inherited_and_missing_include(monkeypatch):
    d = "mail.example.org"
    zone = {
        (d, "MX"): doh([(d, "MX", "10 mx.example.org.", 300)]),
        (d, "TXT"): txt(d, "v=spf1 include:missing.example.org -all", "v=spf1 -all"),
        ("_dmarc.example.org", "TXT"): txt("_dmarc.example.org", "v=DMARC1; p=reject; sp=quarantine; pct=50"),
        ("missing.example.org", "TXT"): doh(status=0),
    }
    install_email(monkeypatch, zone)
    out = sec_dns.Email_Security_Tool().execute(domain=d)
    problems = " ".join(out["spf"]["problems"])
    assert "2 SPF records" in problems and "missing.example.org" in problems
    assert out["dmarc"]["inherited_from"] == "example.org" and out["dmarc"]["policy"] == "quarantine"
    assert out["dmarc"]["pct"] == 50
    assert out["grade"] in ("C", "D", "F")


def test_email_errors(monkeypatch):
    install_email(monkeypatch, {})
    tool = sec_dns.Email_Security_Tool()
    assert "NXDOMAIN" in tool.execute(domain="nothing-here.example")["error"]
    assert "error" in tool.execute(domain="")
    assert "error" in tool.execute(domain="192.0.2.1")


def test_parsers():
    assert sec_dns.rsa_key_bits(GITHUB_1024) == 1024
    assert sec_dns.rsa_key_bits(rsa_spki(4096)) == 4096
    assert sec_dns.rsa_key_bits("not base64!") is None
    spf = sec_dns.parse_spf("v=spf1 ip4:300.1.1.1 ptr foo -all mx")
    assert len(spf["problems"]) == 2 and spf["uses_ptr"] and spf["warnings"]
    assert sec_dns._mx_matches("a.mx.example.net", "*.mx.example.net")
    assert not sec_dns._mx_matches("a.b.mx.example.net", "*.mx.example.net")


# --------------------------------------------------------------------------- #
# RDAP_Lookup_Tool
# --------------------------------------------------------------------------- #
VERISIGN = {
    "objectClassName": "domain", "ldhName": "GOOGLE.COM",
    "links": [{"rel": "self", "href": "https://rdap.verisign.com/com/v1/domain/google.com"},
              {"rel": "related", "href": "https://rdap.markmonitor.com/rdap/domain/GOOGLE.COM",
               "type": "application/rdap+json"}],
    "status": ["client delete prohibited", "client transfer prohibited", "server update prohibited"],
    "entities": [{"roles": ["registrar"], "publicIds": [{"type": "IANA Registrar ID", "identifier": "292"}],
                  "vcardArray": ["vcard", [["version", {}, "text", "4.0"], ["fn", {}, "text", "MarkMonitor Inc."]]],
                  "entities": [{"roles": ["abuse"], "vcardArray": ["vcard", [
                      ["tel", {"type": "voice"}, "uri", "tel:+1.2086851750"],
                      ["email", {}, "text", "abusecomplaints@markmonitor.com"]]]}]}],
    "events": [{"eventAction": "registration", "eventDate": "1997-09-15T04:00:00Z"},
               {"eventAction": "expiration", "eventDate": "2999-09-14T04:00:00Z"},
               {"eventAction": "last changed", "eventDate": "2019-09-09T15:39:04Z"}],
    "secureDNS": {"delegationSigned": True, "dsData": [{"keyTag": 2371, "algorithm": 13, "digestType": 2}]},
    "nameservers": [{"ldhName": "NS1.GOOGLE.COM"}, {"ldhName": "NS2.GOOGLE.COM"}],
}
MARKMONITOR = {"objectClassName": "domain", "entities": [{"roles": ["registrant"], "vcardArray": ["vcard", [
    ["fn", {}, "text", "REDACTED REGISTRANT"], ["org", {}, "text", "Google LLC"],
    ["adr", {"cc": "US"}, "text", ["", "", "REDACTED FOR PRIVACY", "", "CA", "", ""]]]]}]}
ARIN_IP = {
    "objectClassName": "ip network", "handle": "NET-8-8-8-0-2", "name": "GOGL", "startAddress": "8.8.8.0",
    "endAddress": "8.8.8.255", "ipVersion": "v4", "type": "DIRECT ALLOCATION", "status": ["active"],
    "cidr0_cidrs": [{"v4prefix": "8.8.8.0", "length": 24}],
    "links": [{"rel": "self", "href": "https://rdap.arin.net/registry/ip/8.8.8.0"}],
    "entities": [{"roles": ["registrant"], "vcardArray": ["vcard", [
        ["fn", {}, "text", "Google LLC"], ["adr", {"label": "1600 Amphitheatre Parkway\nMountain View\nCA"}, "text",
                                          ["", "", "", "", "", "", ""]]]],
        "entities": [{"roles": ["abuse"], "vcardArray": ["vcard", [
            ["email", {}, "text", "network-abuse@google.com"], ["tel", {}, "text", "+1-650-253-0000"]]]}]}],
    "events": [{"eventAction": "registration", "eventDate": "2023-12-28T17:24:33-05:00"}],
}
RIPE_AS = {
    "objectClassName": "autnum", "handle": "AS3333", "name": "RIPE-NCC-AS", "startAutnum": 3333, "endAutnum": 3333,
    "links": [{"rel": "self", "href": "https://rdap.db.ripe.net/autnum/3333"}],
    "entities": [{"roles": ["registrant"], "vcardArray": ["vcard", [
        ["fn", {}, "text", "RIPE NCC"], ["adr", {"label": "P.O. Box 10096\nAmsterdam\nNETHERLANDS"}, "text",
                                         ["", "", "", "", "", "", ""]]]]},
        {"roles": ["abuse"], "vcardArray": ["vcard", [["email", {"type": "abuse"}, "text", "abuse@ripe.net"]]]}],
}
NO_SERVICE = {"errorCode": 404, "title": "No RDAP service is available for this resource"}


def install_rdap(monkeypatch, routes, registrar=None):
    seen = []

    def fake(url, params=None, headers=None, **kw):
        seen.append(url)
        if url not in routes:
            return ""
        value = routes[url]
        if isinstance(value, Exception):
            raise value
        return json.dumps(value)
    monkeypatch.setattr(sec_dns, "http_get", fake)

    def fake_fetch(url, **kw):
        if registrar is None:
            raise ToolError("Could not reach rdap.markmonitor.com: ConnectionError.")
        return FetchResult(url, 200, {"content-type": "application/rdap+json"}, json.dumps(registrar).encode(), [],
                           5, False)
    monkeypatch.setattr(sec_dns, "fetch_public_url", fake_fetch)
    return seen


def test_rdap_domain(monkeypatch):
    seen = install_rdap(monkeypatch, {"https://rdap.org/domain/google.com": VERISIGN}, registrar=MARKMONITOR)
    out = sec_dns.RDAP_Lookup_Tool().execute(query="https://www.google.com/search")
    assert seen == ["https://rdap.org/domain/google.com"] and "note" in out
    assert out["domain"] == "google.com" and out["registrar"] == {"name": "MarkMonitor Inc.", "iana_id": "292"}
    assert out["registered"] == "1997-09-15" and out["days_until_expiry"] > 300
    assert out["statuses"][1]["status"] == "clientTransferProhibited" and "lock" in out["statuses"][1]["meaning"]
    assert out["nameservers"] == ["ns1.google.com", "ns2.google.com"]
    assert out["dnssec"]["signed"] is True and out["dnssec"]["ds"][0]["algorithm"] == "ECDSAP256SHA256"
    assert out["abuse_contact"] == {"email": "abusecomplaints@markmonitor.com", "phone": "+1.2086851750"}
    assert out["registrant"]["organization"] == "Google LLC" and out["registrant"]["country"] == "US"
    assert "redacted" in out["registrant"]["note"]
    assert out["source"] == "https://rdap.verisign.com/com/v1/domain/google.com"


def test_rdap_domain_registrar_unreachable_and_errors(monkeypatch):
    install_rdap(monkeypatch, {"https://rdap.org/domain/google.com": VERISIGN,
                               "https://rdap.org/domain/denic.de": NO_SERVICE,
                               "https://rdap.org/domain/ratelimited.com": ToolError("rdap.org is rate limiting.")})
    tool = sec_dns.RDAP_Lookup_Tool()
    out = tool.execute(query="google.com")
    assert "error" in out["registrar_rdap"] and "redacted" in out["registrant"]["note"]
    assert "No RDAP service" in tool.execute(query="denic.de")["error"]
    assert "not registered" in tool.execute(query="free-name-zq81.com")["error"]
    assert "rate limiting" in tool.execute(query="ratelimited.com")["error"]
    assert "error" in tool.execute(query="")


def test_rdap_ip_and_asn(monkeypatch):
    install_rdap(monkeypatch, {"https://rdap.org/ip/8.8.8.8": ARIN_IP, "https://rdap.org/autnum/3333": RIPE_AS})
    tool = sec_dns.RDAP_Lookup_Tool()
    ip = tool.execute(query="8.8.8.8")
    assert ip["network"]["cidr"] == ["8.8.8.0/24"] and ip["network"]["range"] == "8.8.8.0 - 8.8.8.255"
    assert ip["organization"] == "Google LLC" and ip["registry"] == "ARIN"
    assert ip["abuse_contact"]["email"] == "network-abuse@google.com"
    asn = tool.execute(query="as3333")
    assert asn["name"] == "RIPE-NCC-AS" and asn["organization"] == "RIPE NCC" and asn["registry"] == "RIPE NCC"
    assert "NETHERLANDS" in asn["organization_address"] and asn["abuse_contact"] == {"email": "abuse@ripe.net"}
    assert "special-purpose" in tool.execute(query="10.1.2.3")["error"]
    assert "private-use" in tool.execute(query="AS64512")["error"]


def test_status_and_dates():
    assert sec_dns.explain_status("redemption period")["status"] == "redemptionPeriod"
    assert sec_dns.explain_status("clientHold")["status"] == "clientHold"
    assert sec_dns.parse_date("2026-08-19T14:34:18-04:00").utcoffset().total_seconds() == -4 * 3600
    assert sec_dns.parse_date("garbage") is None
