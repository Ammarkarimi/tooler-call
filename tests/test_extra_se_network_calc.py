import json

import pytest

from tooler.tools.extra import se_network_calc as m
from tooler.tools.extra._common import CATEGORIES

TOOLS = [m.CIDR_Calculator_Tool, m.HTTP_Status_Reference_Tool, m.URL_Parser_Tool]


@pytest.mark.parametrize("cls", TOOLS)
def test_cards(cls):
    tool = cls()
    card = tool.get_metadata()
    assert card["tool_name"] == cls.__name__
    assert cls.tool_category == "Software engineering" and cls.tool_category in CATEGORIES
    assert cls.load_with_all is False and not getattr(cls, "require_llm_engine", False)
    assert card["demo_commands"] and all("tool.execute(" in d["command"] for d in card["demo_commands"])
    assert card["input_types"] and card["output_type"]


# ----------------------------------------------------------------------------- CIDR_Calculator_Tool
def test_cidr_info_ipv4_non_strict_host():
    out = m.CIDR_Calculator_Tool().execute(cidr="192.168.1.10/24")
    assert out["network"] == "192.168.1.0/24" and out["broadcast_address"] == "192.168.1.255"
    assert out["netmask"] == "255.255.255.0" and out["wildcard_mask"] == "0.0.0.255"
    assert (out["first_usable"], out["last_usable"], out["usable_hosts"]) == ("192.168.1.1", "192.168.1.254", 254)
    assert out["address_type"]["type"] == "private" and out["address_type"]["internet_routable"] is False
    assert out["reverse_dns"]["zones"] == ["1.168.192.in-addr.arpa"]
    assert out["host_address"] == "192.168.1.10" and any("non-strict" in n for n in out["notes"])


def test_cidr_info_netmask_form_and_ipv6():
    tool = m.CIDR_Calculator_Tool()
    assert tool.execute(cidr="10.0.0.0 255.0.0.0")["network"] == "10.0.0.0/8"
    v6 = tool.execute(action="details", cidr="2001:db8::/32")
    assert v6["version"] == 6 and v6["total_addresses_power"] == "2^96"
    assert v6["last_address"] == "2001:db8:ffff:ffff:ffff:ffff:ffff:ffff"
    assert isinstance(v6["total_addresses"], str)  # too big for a JSON number
    json.dumps(v6)


def test_cidr_contains_split_summarize():
    tool = m.CIDR_Calculator_Tool()
    out = tool.execute(action="contains", cidr="10.0.0.0/8", ip="10.20.30.40, 11.0.0.1")
    assert [r["contains"] for r in out["results"]] == [True, False] and out["all_contained"] is False
    split = tool.execute(action="subnets", cidr="10.0.0.0/24", new_prefix="26")
    assert split["subnet_count"] == 4 and split["subnets"][1]["network"] == "10.0.0.64/26"
    assert tool.execute(action="split", cidr="10.0.0.0/24", hosts="50")["new_prefix"] == 26
    big = tool.execute(action="split", cidr="10.0.0.0/8", new_prefix=30)
    assert big["subnet_count"] == 4194304 and len(big["subnets"]) <= m.MAX_LIST
    assert len(json.dumps(big)) <= m.BUDGET + 200
    merged = tool.execute(action="merge", networks="10.0.0.0/25, 10.0.0.128/25, 10.0.1.0/24")
    assert merged["summarized"] == ["10.0.0.0/23"]


def test_cidr_overlaps_free_and_range():
    tool = m.CIDR_Calculator_Tool()
    out = tool.execute(action="overlaps", networks=["vpc=10.0.0.0/16", "a=10.0.1.0/24", "b=172.16.0.0/12"])
    assert out["overlap_count"] == 1 and out["conflict_free"] is False
    assert out["overlaps"][0]["overlap"] == "10.0.1.0/24" and "vpc" in out["overlaps"][0]["a"]
    free = tool.execute(action="free", cidr="10.0.0.0/24", networks="10.0.0.0/26", new_prefix=26)
    assert free["free_blocks"] == ["10.0.0.64/26", "10.0.0.128/25"] and free["available_count"] == 3
    rng = tool.execute(action="range_to_cidr", first="10.0.0.0", last="10.0.0.10")
    assert rng["cidrs"] == ["10.0.0.0/29", "10.0.0.8/31", "10.0.0.10/32"] and rng["total_addresses"] == 11
    assert tool.execute(cidr="10.0.0.0 - 10.0.0.255")["cidrs"] == ["10.0.0.0/24"]


def test_cidr_errors():
    tool = m.CIDR_Calculator_Tool()
    assert "not a valid" in tool.execute(cidr="not-an-ip")["error"]
    assert "Unknown action" in tool.execute(action="bogus", cidr="10.0.0.0/8")["error"]
    assert "error" in tool.execute(cidr="")
    assert "error" in tool.execute(action="split", cidr="10.0.0.0/24", new_prefix="16")
    assert "not a valid" in tool.execute(action="contains", cidr="10.0.0.0/8", ip="nope")["results"][0]["error"]


# ----------------------------------------------------------------------------- HTTP_Status_Reference_Tool
def test_http_status_codes():
    tool = m.HTTP_Status_Reference_Tool()
    status = tool.execute(code="429")["status"]
    assert status["name"] == "Too Many Requests" and status["reference"] == "RFC 6585 §4"
    assert status["fault"].startswith("client") and "Retry-After" in status["retryable"]
    for code in (418, 419, 420, 444, 449, 451, 499, 509, 520, 527, 598, 599, 103, 308, 421, 511):
        assert tool.execute(code=code)["status"]["code"] == code
    assert "Cloudflare" in tool.execute(code=520)["status"]["registry"]
    assert [s["code"] for s in tool.execute(code="404, 503")["statuses"]] == [404, 503]
    assert tool.execute(code="4xx")["class"].startswith("4xx")
    assert tool.execute(query="5xx")["class"].startswith("5xx")  # a class given as query


def test_http_search_headers_and_raw_block():
    tool = m.HTTP_Status_Reference_Tool()
    codes = [c["code"] for c in tool.execute(query="rate limit")["matches"]["status_codes"]]
    assert 429 in codes
    assert tool.execute(header="cache-control")["header"]["name"] == "Cache-Control"
    raw = ("HTTP/1.1 200 OK\nAccess-Control-Allow-Origin: *\nAccess-Control-Allow-Credentials: true\n"
           "Authorization: Bearer " + "abcd" * 4 + "\nSet-Cookie: sid=1")
    out = tool.execute(raw_headers=raw)
    assert out["message_type"] == "response" and out["status"]["code"] == 200 and out["header_count"] == 4
    values = {h["name"]: h["value"] for h in out["headers"]}
    assert values["Authorization"] == "Bearer ***" and values["Set-Cookie"] == "sid=***"
    assert "Strict-Transport-Security" in out["missing_security_headers"]
    assert any("Access-Control-Allow-Origin" in w for w in out["warnings"])
    assert tool.execute(query=raw)["header_count"] == 4  # a header block passed as query


def test_http_errors():
    tool = m.HTTP_Status_Reference_Tool()
    assert "between 100 and 599" in tool.execute(code="999")["error"]
    assert "Give code=" in tool.execute()["error"]
    assert "error" in tool.execute(code="404", limit="many")


# ----------------------------------------------------------------------------- URL_Parser_Tool
def test_url_parse_masks_password_and_keeps_repeats():
    out = m.URL_Parser_Tool().execute(url="HTTPS://user:" + "pw" * 3 + "@Example.COM:443/a/./b/../c?b=2&a=1&a=3#frag")
    assert out["scheme"] == "https" and out["host"] == "example.com" and out["port"] == 443
    assert out["userinfo"] == {"username": "user", "password": "***"} and "pwpwpw" not in json.dumps(out)
    assert out["query_params"] == [["b", "2"], ["a", "1"], ["a", "3"]] and out["repeated_keys"] == ["a"]
    assert out["path_segments"] == ["a", ".", "b", "..", "c"] and out["fragment"] == "frag"
    assert any("Password in the URL" in h["hint"] for h in out["safety"]["hints"])
    normalized = m.URL_Parser_Tool().execute(url="https://u:" + "pw" * 3 + "@h.example/", action="normalize")
    assert "pwpwpw" not in json.dumps(normalized) and normalized["normalized"] == "https://u:***@h.example/"


def test_url_normalize():
    tool = m.URL_Parser_Tool()
    out = tool.execute(url="HTTPS://Example.COM:443/a/./b/../c?utm_source=x&b=2&a=1&fbclid=z#frag", action="normalise")
    assert out["normalized"] == "https://example.com/a/c?a=1&b=2#frag"
    assert out["removed_params"] == ["utm_source", "fbclid"] and out["changed"] is True
    kept = tool.execute(url="http://example.com:80/?utm_source=x&b=1", action="normalize", strip_tracking="false",
                        remove_fragment="yes")
    assert kept["normalized"] == "http://example.com/?b=1&utm_source=x"


def test_url_build_encode_decode_idn():
    tool = m.URL_Parser_Tool()
    built = tool.execute(action="build", parts={"scheme": "https", "host": "api.example.com", "path": "/v1/items",
                                                "query": {"q": "a b", "tag": ["x", "y"]}, "fragment": "top"})
    assert built["url"] == "https://api.example.com/v1/items?q=a%20b&tag=x&tag=y#top"
    assert tool.execute(action="encode", text="a b&c/d")["result"] == "a%20b%26c%2Fd"
    assert tool.execute(action="unquote", text="a%20b%26c")["result"] == "a b&c"
    assert tool.execute(action="idn", text="münchen.de")["ascii"] == "xn--mnchen-3ya.de"
    assert tool.execute(action="punycode", text="xn--mnchen-3ya.de")["unicode"] == "münchen.de"


def test_url_safety_hints():
    tool = m.URL_Parser_Tool()
    out = tool.execute(url="http://192.168.0.1/login?next=https://evil.example", action="safety")
    hints = " ".join(h["hint"] for h in out["hints"])
    assert out["risk"] == "high" and "IP-address host" in hints and "open-redirect" in hints
    assert tool.execute(url="javascript:alert(1)", action="check")["risk"] == "high"
    homograph = tool.execute(url="https://\u0430pple.com/", action="safety")
    assert any("imitates 'apple.com'" in h["hint"] for h in homograph["hints"])
    long_url = tool.execute(url="https://example.com/?" + "a=1&" * 1000, action="safety")
    assert long_url["risk"] != "none"
    assert tool.execute(url="https://example.com/docs", action="safety")["risk"] == "none"


def test_url_errors():
    tool = m.URL_Parser_Tool()
    assert "Give a URL" in tool.execute(url="")["error"]
    assert "Unknown action" in tool.execute(url="https://x.example", action="nope")["error"]
    assert "must be a dict" in tool.execute(action="build", parts="not a dict")["error"]
    assert "error" in tool.execute(url="https://example.com/" + "a" * 70000)
