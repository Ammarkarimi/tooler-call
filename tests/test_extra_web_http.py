import json

import pytest

from tooler.tools.extra import web_http
from tooler.tools.extra._common import CATEGORIES, FetchResult, ToolError, clear_cache
from tooler.tools.extra.web_http import HTTP_Request_Tool, Link_Checker_Tool, Page_Metadata_Tool


@pytest.fixture(autouse=True)
def _clean():
    clear_cache()
    yield
    clear_cache()


def result(url, status=200, headers=None, body=b"", redirects=None, truncated=False):
    return FetchResult(url, status, {k.lower(): v for k, v in (headers or {}).items()}, body, redirects or [], 12,
                       truncated)


def install(monkeypatch, handler):
    calls = []

    def fake(url, method="GET", headers=None, max_bytes=2_000_000, max_redirects=5, timeout=None):
        calls.append({"url": url, "method": method, "headers": dict(headers or {})})
        return handler(url, method, headers or {})

    monkeypatch.setattr(web_http, "fetch_public_url", fake)
    return calls


@pytest.mark.parametrize("cls", [HTTP_Request_Tool, Link_Checker_Tool, Page_Metadata_Tool])
def test_cards(cls):
    tool = cls()
    assert tool.tool_name == cls.__name__
    assert tool.tool_category == "Web" and tool.tool_category in CATEGORIES
    assert cls.load_with_all is False
    assert tool.demo_commands and all(d["command"].startswith("execution = tool.execute(") for d in tool.demo_commands)
    assert tool.user_metadata["limitation"] and tool.user_metadata["best_practice"]


# --------------------------------------------------------------------------- #
# HTTP_Request_Tool
# --------------------------------------------------------------------------- #
def test_http_json_with_caching_and_header_filtering(monkeypatch):
    payload = {"name": "cpython", "stars": 60000, "topics": ["python"]}
    body = json.dumps(payload).encode()
    calls = install(monkeypatch, lambda url, method, headers: result(
        "https://api.example.com/repos/x", headers={
            "Content-Type": "application/json; charset=utf-8", "Cache-Control": "public, max-age=3600",
            "ETag": 'W/"abc"', "Vary": "Accept-Encoding", "Content-Encoding": "gzip", "Content-Length": "40",
            "Age": "120", "CF-Cache-Status": "HIT", "Set-Cookie": "sid=1; Secure; HttpOnly; SameSite=Lax"},
        body=body, redirects=[{"status": 301, "from": "http://api.example.com/repos/x",
                               "to": "https://api.example.com/repos/x"}]))
    out = HTTP_Request_Tool().execute(
        url="http://api.example.com/repos/x",
        headers={"Accept": "application/json", "Cookie": "a=b", "X-Custom": "1"}, expect_status="2xx")
    assert calls[0]["headers"] == {"Accept": "application/json"}
    assert any("Refused Cookie" in n for n in out["request_notes"])
    assert any("Ignored X-Custom" in n for n in out["request_notes"])
    assert out["status"] == 200 and out["reason"] == "OK"
    assert out["redirect_chain"][0]["status"] == 301
    assert out["expectation"] == {"expected": ["2xx"], "actual": 200, "met": True}
    assert "1 h" in out["caching"]["summary"] and out["caching"]["etag_weak"] is True
    assert out["caching"]["cdn_and_server"]["cf-cache-status"] == "HIT"
    assert any("Age" in n for n in out["caching"]["notes"])
    assert out["compression"]["content_encoding"] == "gzip" and out["compression"]["compressed_bytes"] == 40
    preview = out["body_preview"]
    assert preview["kind"] == "json" and preview["top_level"]["keys"] == ["name", "stars", "topics"]
    assert '"stars": 60000' in preview["pretty"]
    assert out["set_cookies"] == [{"name": "sid", "secure": True, "httponly": True, "samesite": "lax"}]
    assert "set-cookie" not in out["headers"]


def test_http_head_html_text_and_binary(monkeypatch):
    png = b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR" + (640).to_bytes(4, "big") + (480).to_bytes(4, "big") + b"\x00" * 20
    pages = {
        "https://a.example/page": ({"Content-Type": "text/html"},
                                   b"<html><head><title> Hello  page </title><script>var x=1;</script></head>"
                                   b"<body><h1>Welcome</h1><p>Some text.</p></body></html>"),
        "https://a.example/logo.png": ({"Content-Type": "image/png"}, png),
        "https://a.example/notes.txt": ({"Content-Type": "text/plain"}, b"plain words " * 300),
    }

    def handler(url, method, headers):
        hdrs, body = pages[url]
        return result(url, headers=hdrs, body=b"" if method == "HEAD" else body)

    calls = install(monkeypatch, handler)
    tool = HTTP_Request_Tool()
    out = tool.execute(url="https://a.example/page", method="head", expect_status=404)
    assert calls[-1]["method"] == "HEAD" and out["body_preview"]["kind"] == "none"
    assert out["expectation"]["met"] is False
    html = tool.execute(url="https://a.example/page")["body_preview"]
    assert html["kind"] == "html" and html["title"] == "Hello page"
    assert "Welcome" in html["first_text"] and "var x" not in html["first_text"]
    binary = tool.execute(url="https://a.example/logo.png")["body_preview"]
    assert binary["kind"] == "binary" and binary["detected"] == "PNG image"
    assert binary["dimensions"] == {"width": 640, "height": 480}
    text = tool.execute(url="https://a.example/notes.txt")
    assert text["body_preview"]["kind"] == "text"
    assert "not compressed" in text["compression"]["note"]
    assert "No validator" in text["caching"]["notes"][0]


def test_http_header_string_and_no_store(monkeypatch):
    calls = install(monkeypatch, lambda url, method, headers: result(
        url, status=304, headers={"Cache-Control": "no-store", "Vary": "*"}))
    out = HTTP_Request_Tool().execute(url="https://a.example/x",
                                      headers="If-None-Match: \"v1\"\nAuthorization: Bearer secret",
                                      expect_status=[200, "304"])
    assert calls[0]["headers"] == {"If-None-Match": '"v1"'}
    assert any("Refused Authorization" in n for n in out["request_notes"])
    assert out["expectation"]["met"] is True and out["reason"] == "Not Modified"
    assert "no-store" in out["caching"]["summary"]
    assert any("Vary: *" in n for n in out["caching"]["notes"])


def test_http_errors_and_size(monkeypatch):
    tool = HTTP_Request_Tool()
    assert "error" in tool.execute(url="")
    assert "Only GET and HEAD" in tool.execute(url="https://a.example", method="POST")["error"]

    def boom(url, method, headers):
        raise ToolError("The host nowhere.example could not be resolved.")

    install(monkeypatch, boom)
    assert "could not be resolved" in tool.execute(url="https://nowhere.example")["error"]

    big = json.dumps([{"id": i, "text": "x" * 200} for i in range(500)]).encode()
    many = {f"X-Header-{i}": "v" * 250 for i in range(35)}
    install(monkeypatch, lambda url, method, headers: result(
        url, headers={"Content-Type": "application/json", **many}, body=big))
    out = tool.execute(url="https://a.example/big")
    assert len(json.dumps(out)) <= 8200
    assert out["body_preview"]["top_level"] == {"type": "array", "length": 500}


# --------------------------------------------------------------------------- #
# Link_Checker_Tool
# --------------------------------------------------------------------------- #
PAGE = b"""<html><head><base href="https://site.example/docs/">
<link rel="stylesheet" href="http://cdn.example/style.css">
<link rel="preconnect" href="https://fonts.example">
<link rel="canonical" href="https://site.example/docs/"></head>
<body>
<a href="ok">Working</a> <a href="ok#section">Same, with fragment</a>
<a href="/missing">Missing page</a>
<a href="https://nohead.example/">No HEAD</a>
<a href="http://old.example/">Old site</a>
<a href="#top">Top</a> <a href="mailto:a@b.c">Mail</a> <a href="tel:123">Call</a>
<a href="javascript:void(0)">JS</a>
<a href="https://gone.example/"><img src="https://site.example/logo.png" alt="Logo link"></a>
<img src="http://site.example/insecure.jpg" alt="">
<script src="/app.js"></script>
</body></html>"""


def link_handler(url, method, headers):
    if url == "https://site.example/docs/page":
        return result(url, headers={"Content-Type": "text/html; charset=utf-8"}, body=PAGE)
    if url == "https://site.example/missing":
        return result(url, status=404)
    if url == "https://nohead.example/":
        return result(url, status=405 if method == "HEAD" else 200)
    if url == "http://old.example/":
        return result("https://old.example/", redirects=[{"status": 301, "from": url, "to": "https://old.example/"}])
    if url == "https://gone.example/":
        raise ToolError("The host gone.example could not be resolved.")
    return result(url)


def test_link_checker_reports_broken_redirects_and_mixed_content(monkeypatch):
    calls = install(monkeypatch, link_handler)
    out = Link_Checker_Tool().execute(url="https://site.example/docs/page")
    counts = out["counts"]
    # style.css, canonical, ok, missing, nohead, old, gone, logo.png, insecure.jpg, app.js
    assert counts["unique_links"] == 10 and counts["checked"] == 10
    assert counts["skipped"]["fragment"] == 1 and counts["skipped"]["mailto"] == 1
    assert counts["skipped"]["tel"] == 1 and counts["skipped"]["javascript"] == 1
    assert counts["skipped"]["resource hint (preconnect/dns-prefetch)"] == 1
    assert counts["internal"] == 6 and counts["external"] == 4
    broken = {b["url"]: b for b in out["broken"]}
    assert set(broken) == {"https://site.example/missing", "https://gone.example/"}
    assert broken["https://site.example/missing"]["status"] == 404
    assert broken["https://site.example/missing"]["text"] == "Missing page"
    assert broken["https://gone.example/"]["text"] == "Logo link" and "resolved" in broken["https://gone.example/"]["error"]
    assert any(c["url"] == "https://nohead.example/" and c["method"] == "GET" for c in calls)
    assert out["redirects"][0]["url"] == "http://old.example/" and out["redirects"][0]["https_upgrade"] is True
    assert {m["url"] for m in out["mixed_content"]} == {"http://cdn.example/style.css",
                                                         "http://site.example/insecure.jpg"}
    assert out["insecure_http_links"]["count"] == 1
    assert "2 broken" in out["summary"]


def test_link_checker_limits_and_budget(monkeypatch):
    install(monkeypatch, link_handler)
    out = Link_Checker_Tool().execute(url="https://site.example/docs/page", max_links="2", include_external="no")
    assert out["counts"]["checked"] == 2
    assert out["not_checked"]["over_max_links"]["count"] == 4
    assert out["not_checked"]["external_excluded"] == 4

    monkeypatch.setattr(web_http, "time_left", lambda default: 4.5)
    out = Link_Checker_Tool().execute(url="https://site.example/docs/page")
    assert out["counts"]["checked"] == 0 and out["not_checked"]["time_budget"]["count"] == 10


def test_link_checker_errors(monkeypatch):
    tool = Link_Checker_Tool()
    assert "error" in tool.execute(url=" ")
    install(monkeypatch, lambda url, method, headers: result(url, status=404))
    assert "answered 404" in tool.execute(url="https://site.example/x")["error"]
    install(monkeypatch, lambda url, method, headers: result(url, headers={"Content-Type": "application/pdf"},
                                                             body=b"%PDF-1.7"))
    assert "not an HTML page" in tool.execute(url="https://site.example/doc.pdf")["error"]


# --------------------------------------------------------------------------- #
# Page_Metadata_Tool
# --------------------------------------------------------------------------- #
GOOD = """<!doctype html><html lang="en"><head><meta charset="utf-8">
<title>Python Packaging Guide for Beginners and Experts</title>
<meta name="description" content="Learn how to package, version and publish Python projects with modern tools, step by step.">
<meta name="viewport" content="width=device-width, initial-scale=1">
<link rel="canonical" href="/guide/">
<meta property="og:title" content="Packaging Guide"><meta property="og:image" content="https://site.example/og.png">
<meta name="twitter:card" content="summary_large_image">
<link rel="alternate" hreflang="de" href="/de/guide/">
<link rel="icon" href="/favicon.svg" sizes="any"><link rel="manifest" href="/site.webmanifest">
<script type="application/ld+json">{"@context": "https://schema.org", "@graph": [
  {"@type": "Article", "headline": "Guide"}, {"@type": ["BreadcrumbList"]}]}</script>
<script type="application/ld+json">{not json}</script>
</head><body><h1>Packaging</h1><h2>Install</h2><h3>pip</h3>
<p>Packaging Python projects isn't hard.</p>
<img src="/a.png" alt="Diagram"><img src="/b.png"><img src="/c.png" alt="">
<a href="/guide/next">Next</a><a href="https://pypi.org" rel="nofollow">PyPI</a><a href="#x">x</a>
</body></html>"""

BAD = """<html><head><title>Short</title><title>Two</title>
<meta name="description" content="Too short.">
<meta name="viewport" content="width=device-width, maximum-scale=1.0"></head>
<body><h1>A</h1><h1>B</h1><h4>deep</h4></body></html>"""


def test_metadata_good_page(monkeypatch):
    install(monkeypatch, lambda url, method, headers: result(
        "https://site.example/guide/", headers={"Content-Type": "text/html"}, body=GOOD.encode()))
    out = Page_Metadata_Tool().execute(url="site.example/guide/")
    assert out["title"]["length"] == len("Python Packaging Guide for Beginners and Experts")
    assert out["canonical"] == "https://site.example/guide/"
    assert out["lang"] == "en" and out["charset"] == {"value": "utf-8", "source": "meta charset"}
    assert out["open_graph"]["og:image"] == "https://site.example/og.png"
    assert out["twitter"] == {"twitter:card": "summary_large_image"}
    assert out["json_ld"][0]["types"] == ["Article", "BreadcrumbList"] and out["json_ld"][1]["valid"] is False
    assert out["hreflang"] == [{"lang": "de", "href": "https://site.example/de/guide/"}]
    assert out["icons"]["manifest"] == "https://site.example/site.webmanifest"
    assert out["icons"]["icons"][0]["sizes"] == "any"
    assert [h["level"] for h in out["headings"]["outline"]] == [1, 2, 3]
    assert out["images"]["missing_alt"] == 1 and out["images"]["empty_alt_decorative"] == 1
    assert out["images"]["missing_alt_examples"] == ["https://site.example/b.png"]
    assert out["links"] == {"internal": 1, "external": 1, "nofollow": 1}
    assert out["word_count"] == 11  # h1-h3 (3) + paragraph (5) + link texts (3)
    status = {c["check"]: c["status"] for c in out["checks"]}
    for check in ("title", "title_length", "meta_description", "description_length", "h1", "canonical",
                  "indexable", "og_image", "lang", "viewport", "zoom_allowed"):
        assert status[check] == "pass", check
    assert status["image_alt"] == "warn" and status["json_ld_valid"] == "warn"


def test_metadata_bad_page_checks(monkeypatch):
    install(monkeypatch, lambda url, method, headers: result(
        url, headers={"Content-Type": "text/html", "X-Robots-Tag": "noindex, nofollow"}, body=BAD.encode()))
    out = Page_Metadata_Tool().execute(url="https://site.example/bad")
    checks = {c["check"]: c for c in out["checks"]}
    assert checks["title_length"]["status"] == "warn" and "Lengthen" in checks["title_length"]["fix"]
    assert checks["single_title"]["status"] == "warn"
    assert checks["description_length"]["status"] == "warn"
    assert checks["h1"]["status"] == "warn" and "single <h1>" in checks["h1"]["fix"]
    assert checks["canonical"]["status"] == "warn" and checks["og_image"]["status"] == "warn"
    assert checks["indexable"]["status"] == "warn" and out["robots"]["noindex"] is True
    assert checks["lang"]["status"] == "warn" and checks["zoom_allowed"]["status"] == "warn"
    assert checks["heading_order"]["status"] == "info"
    assert "need attention" in out["summary"]


def test_metadata_errors(monkeypatch):
    assert "error" in Page_Metadata_Tool().execute(url="")

    def refuse(url, method, headers):
        raise ToolError("That host resolves to a private or reserved address, which cannot be fetched.")

    install(monkeypatch, refuse)
    assert "private" in Page_Metadata_Tool().execute(url="http://10.0.0.1")["error"]
    install(monkeypatch, lambda url, method, headers: result(url, headers={"Content-Type": "application/json"},
                                                             body=b"{}"))
    assert "HTTP_Request_Tool" in Page_Metadata_Tool().execute(url="https://api.example/x")["error"]
