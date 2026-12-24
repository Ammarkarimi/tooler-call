import gzip
import json

import pytest

from tooler.tools.extra import _common, web_archive
from tooler.tools.extra._common import CATEGORIES, FetchResult, ToolError
from tooler.tools.extra.web_archive import (RSS_Feed_Reader_Tool, Robots_Sitemap_Tool, Wayback_Machine_Tool,
                                            evaluate, parse_robots, rule_matches, select_groups)


@pytest.fixture(autouse=True)
def _clear():
    _common.clear_cache()
    yield
    _common.clear_cache()


def page(url, body, status=200, ctype="text/html; charset=utf-8", truncated=False):
    data = body.encode("utf-8") if isinstance(body, str) else body
    return FetchResult(url, status, {"content-type": ctype}, data, [], 5, truncated)


def install_fetch(monkeypatch, pages):
    calls = []

    def fake(url, **kwargs):
        calls.append(url)
        if url not in pages:
            raise ToolError(f"Could not reach {url}: ConnectionError.")
        value = pages[url]
        return value if isinstance(value, FetchResult) else page(url, value)

    monkeypatch.setattr(web_archive, "fetch_public_url", fake)
    return calls


@pytest.mark.parametrize("cls", [Wayback_Machine_Tool, Robots_Sitemap_Tool, RSS_Feed_Reader_Tool])
def test_cards(cls):
    tool = cls()
    assert tool.tool_name == cls.__name__
    assert tool.tool_category in CATEGORIES and tool.tool_category == "Web"
    assert cls.load_with_all is False
    assert tool.demo_commands and all("execution = tool.execute(" in d["command"] for d in tool.demo_commands)
    assert tool.user_metadata["limitation"] and tool.user_metadata["best_practice"]


# --------------------------------------------------------------------------- #
# Wayback
# --------------------------------------------------------------------------- #
CDX_HEADER = ["timestamp", "original", "statuscode", "mimetype"]


def test_wayback_closest(monkeypatch):
    seen = []

    def fake(url, params=None, **kw):
        seen.append((url, params))
        return {"url": "example.com", "archived_snapshots": {"closest": {
            "status": "200", "available": True, "timestamp": "20150102000131",
            "url": "http://web.archive.org/web/20150102000131/http://example.com/"}}}

    monkeypatch.setattr(web_archive, "http_get", fake)
    out = Wayback_Machine_Tool().execute(url="example.com", timestamp="2015-01-01")
    assert seen[0][0] == web_archive.AVAILABILITY_API and seen[0][1]["timestamp"] == "20150101000000"
    assert out["available"] is True
    assert out["snapshot"]["snapshot_url"] == "https://web.archive.org/web/20150102000131/http://example.com/"
    assert out["snapshot"]["raw_url"].endswith("20150102000131id_/http://example.com/")
    assert out["snapshot"]["timestamp"] == "2015-01-02T00:01:31Z"
    assert out["difference_days"] == 1.0


def test_wayback_closest_falls_back_to_cdx(monkeypatch):
    def fake(url, params=None, **kw):
        if url == web_archive.AVAILABILITY_API:
            return {"archived_snapshots": {}}
        if params.get("limit") == "-1":
            return json.dumps([CDX_HEADER, ["20140601000000", "http://example.com/", "200", "text/html"]])
        return json.dumps([CDX_HEADER, ["20150301000000", "http://example.com/", "200", "text/html"]])

    monkeypatch.setattr(web_archive, "http_get", fake)
    out = Wayback_Machine_Tool().execute(url="example.com", timestamp="20150201")
    assert out["available"] is True and out["snapshot"]["timestamp"].startswith("2015-03-01")


def test_wayback_snapshots_stats(monkeypatch):
    rows = [CDX_HEADER] + [[f"{y}0{m}01120000", "http://example.com/", "200", "text/html"]
                           for y in (2010, 2011, 2012) for m in (1, 2)]
    captured = {}

    def fake(url, params=None, **kw):
        captured.update(params)
        return json.dumps(rows)

    monkeypatch.setattr(web_archive, "http_get", fake)
    out = Wayback_Machine_Tool().execute(url="example.com", limit="3", collapse="monthly", from_date="2010")
    assert captured["collapse"] == "timestamp:6" and captured["from"] == "2010"
    assert captured["filter"] == "statuscode:200" and "matchType" not in captured
    assert out["complete"] is True and out["captures_read"] == 6
    assert out["captures_per_year"] == {"2010": 2, "2011": 2, "2012": 2}
    assert out["first_capture"]["timestamp"] == "2010-01-01T12:00:00Z"
    assert out["last_capture"]["timestamp"] == "2012-02-01T12:00:00Z"
    assert len(out["snapshots"]) == 3 and "original" not in out["snapshots"][0]
    assert "URL_Text_Extractor_Tool" in out["tip"]


def test_wayback_newest_and_prefix(monkeypatch):
    captured = {}

    def fake(url, params=None, **kw):
        captured.update(params)
        return json.dumps([CDX_HEADER, ["20200101000000", "http://example.com/a", "200", "text/html"],
                           ["20210101000000", "http://example.com/b", "200", "text/html"]])

    monkeypatch.setattr(web_archive, "http_get", fake)
    out = Wayback_Machine_Tool().execute(url="example.com/blog/*", order="newest", status="any", collapse="urlkey")
    assert captured["matchType"] == "prefix" and captured["url"] == "example.com/blog/"
    assert captured["limit"].startswith("-") and "filter" not in captured and captured["collapse"] == "urlkey"
    assert out["snapshots"][0]["original"] == "http://example.com/b"


def test_wayback_domain_and_empty(monkeypatch):
    captured = {}

    def fake(url, params=None, **kw):
        captured.update(params)
        return ""

    monkeypatch.setattr(web_archive, "http_get", fake)
    out = Wayback_Machine_Tool().execute(url="https://sub.example.com/x", match_type="domain")
    assert captured["url"] == "sub.example.com" and captured["matchType"] == "domain"
    assert out["captures_read"] == 0 and "No captures" in out["note"]


def test_wayback_timeout_is_friendly(monkeypatch):
    def fake(url, params=None, **kw):
        raise ToolError("web.archive.org did not answer in time.")

    monkeypatch.setattr(web_archive, "http_get", fake)
    out = Wayback_Machine_Tool().execute(url="example.com", action="snapshots")
    assert "error" in out and "from_date" in out["error"]


def test_wayback_input_errors():
    tool = Wayback_Machine_Tool()
    assert "error" in tool.execute(url="")
    assert "error" in tool.execute(url="example.com", timestamp="next week")
    assert "error" in tool.execute(url="example.com", match_type="fuzzy")
    assert "error" in tool.execute(url="example.com", action="snapshots", collapse="weekly")
    assert "error" in tool.execute(url="example.com", action="snapshots", status="ok")


# --------------------------------------------------------------------------- #
# robots.txt
# --------------------------------------------------------------------------- #
ROBOTS = """# comment
User-agent: *
Disallow: /private/
Allow: /private/public$
Crawl-delay: 5

User-agent: Googlebot
User-agent: Bingbot
Disallow: /nogoogle
Allow: /

User-agent: GPTBot
Disallow: /

Sitemap: https://example.com/sitemap_index.xml
Sitemap: /news-sitemap.xml
"""


@pytest.mark.parametrize("allow,disallow,path,expected", [
    ("/p", "/", "/page", True),
    ("/folder", "/folder", "/folder/page", True),
    ("/page", "/*.htm", "/page.htm", False),
    ("/page", "/*.ph", "/page.php5", True),
    ("/$", "/", "/", True),
    ("/$", "/", "/page.htm", False),
])
def test_google_precedence_examples(allow, disallow, path, expected):
    groups, _ = parse_robots(f"User-agent: *\nAllow: {allow}\nDisallow: {disallow}\n")
    assert evaluate(groups, path)[0] is expected


def test_rule_matching_and_groups():
    assert rule_matches("/fish.php?id=1", "/*.php") and not rule_matches("/fish.php?id=1", "/*.php$")
    assert rule_matches("/a/b/c", "/a*c$") and not rule_matches("/x", "/a*")
    groups, sitemaps = parse_robots(ROBOTS)
    assert len(groups) == 3 and groups[1]["user_agents"] == ["Googlebot", "Bingbot"]
    assert sitemaps == ["https://example.com/sitemap_index.xml", "/news-sitemap.xml"]
    assert select_groups(groups, "googlebot")[1] == "googlebot"
    assert select_groups(groups, "Googlebot-Image")[1] == "googlebot"
    assert select_groups(groups, "Mozilla/5.0 (compatible; GPTBot/1.0; +https://openai.com/gptbot)")[1] == "gptbot"
    assert select_groups(groups, "SomeBot")[1] == "*"


def test_robots_tool_checks(monkeypatch):
    install_fetch(monkeypatch, {"https://example.com/robots.txt": page("https://example.com/robots.txt", ROBOTS,
                                                                       ctype="text/plain")})
    out = Robots_Sitemap_Tool().execute(url="example.com", path="/private/x, /private/public",
                                        user_agent=["*", "Googlebot", "GPTBot"])
    checks = {(c["user_agent"], c["path"]): c for c in out["checks"]}
    assert checks[("*", "/private/x")]["allowed"] is False
    assert "Disallow: /private/" in checks[("*", "/private/x")]["rule"]
    assert checks[("*", "/private/public")]["allowed"] is True
    assert checks[("Googlebot", "/private/x")]["allowed"] is True
    assert checks[("GPTBot", "/private/public")]["allowed"] is False
    assert out["groups_applied"]["*"]["crawl_delay"] == "5"
    assert "https://example.com/news-sitemap.xml" in out["sitemaps"]


def test_robots_missing_and_server_error(monkeypatch):
    install_fetch(monkeypatch, {"https://a.com/robots.txt": page("https://a.com/robots.txt", "nope", status=404),
                                "https://b.com/robots.txt": page("https://b.com/robots.txt", "err", status=503)})
    tool = Robots_Sitemap_Tool()
    out = tool.execute(url="https://a.com/some/page?q=1", user_agent="ai")
    assert all(c["allowed"] for c in out["checks"]) and out["checks"][0]["path"] == "/some/page?q=1"
    assert len({c["user_agent"] for c in out["checks"]}) == len(web_archive.AI_BOTS)
    out = tool.execute(url="https://b.com")
    assert out["checks"][0]["allowed"] is False and "RFC 9309" in out["note"]
    assert "error" in tool.execute(url="https://c.com")
    assert "error" in tool.execute(url="")


SITEMAP_INDEX = """<?xml version="1.0" encoding="UTF-8"?>
<sitemapindex xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">
  <sitemap><loc>https://example.com/post-sitemap.xml.gz</loc><lastmod>2024-05-01</lastmod></sitemap>
  <sitemap><loc>https://example.com/page-sitemap.xml</loc></sitemap>
</sitemapindex>"""
URLSET = """<?xml version="1.0" encoding="UTF-8"?>
<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">
  <url><loc>https://example.com/blog/old</loc><lastmod>2020-01-01</lastmod></url>
  <url><loc>https://example.com/blog/new</loc><lastmod>2024-04-30T10:00:00+02:00</lastmod></url>
  <url><loc>https://example.com/about</loc></url>
</urlset>"""


def test_sitemap_index_with_gzip_child(monkeypatch):
    install_fetch(monkeypatch, {
        "https://example.com/robots.txt": page("https://example.com/robots.txt", ROBOTS, ctype="text/plain"),
        "https://example.com/sitemap_index.xml": page("https://example.com/sitemap_index.xml", SITEMAP_INDEX,
                                                      ctype="application/xml"),
        "https://example.com/post-sitemap.xml.gz": page("https://example.com/post-sitemap.xml.gz",
                                                        gzip.compress(URLSET.encode()), ctype="application/x-gzip"),
    })
    out = Robots_Sitemap_Tool().execute(url="example.com", fetch_sitemap="yes", contains="/blog/", sort="newest")
    sitemap = out["sitemap"]
    assert sitemap["type"] == "sitemapindex" and sitemap["count"] == 2
    child = sitemap["first_child"]
    assert child["type"] == "urlset" and child["count"] == 3 and child["matching"] == 2
    assert [u["loc"] for u in child["urls"]] == ["https://example.com/blog/new", "https://example.com/blog/old"]
    assert child["newest_lastmod"] == "2024-04-30T08:00:00Z"


def test_sitemap_direct_text_and_guard(monkeypatch):
    evil = '<?xml version="1.0"?><!DOCTYPE lolz [<!ENTITY lol "lol">]><urlset><url><loc>&lol;</loc></url></urlset>'
    install_fetch(monkeypatch, {
        "https://x.com/sitemap.txt": page("https://x.com/sitemap.txt", "https://x.com/a\nhttps://x.com/b\n",
                                          ctype="text/plain"),
        "https://x.com/sitemap.xml": page("https://x.com/sitemap.xml", evil, ctype="application/xml"),
    })
    tool = Robots_Sitemap_Tool()
    out = tool.execute(url="https://x.com/sitemap.txt", limit=1)
    assert out["sitemap"]["type"] == "text" and out["sitemap"]["count"] == 2 and len(out["sitemap"]["urls"]) == 1
    out = tool.execute(sitemap_url="https://x.com/sitemap.xml")
    assert "error" in out and "DOCTYPE" in out["error"]


# --------------------------------------------------------------------------- #
# Feeds
# --------------------------------------------------------------------------- #
RSS = """<?xml version="1.0" encoding="ISO-8859-1"?>
<rss version="2.0" xmlns:dc="http://purl.org/dc/elements/1.1/"
     xmlns:content="http://purl.org/rss/1.0/modules/content/" xmlns:atom="http://www.w3.org/2005/Atom">
<channel>
  <title>Example News</title><link>https://news.example.com/</link><description>All the news</description>
  <atom:link href="https://news.example.com/feed" rel="self"/>
  <lastBuildDate>Tue, 07 May 2024 10:00:00 GMT</lastBuildDate>
  <item><title>Older post</title><link>https://news.example.com/older</link>
    <pubDate>Mon, 01 Jan 2024 08:00:00 +0100</pubDate><dc:creator>Ann</dc:creator>
    <category>Python</category><description>&lt;p&gt;Hello &lt;b&gt;world&lt;/b&gt;&lt;/p&gt;</description></item>
  <item><title>Newer release post</title><guid>https://news.example.com/newer</guid>
    <pubDate>Mon, 06 May 2024 09:30:00 EST</pubDate>
    <content:encoded><![CDATA[<!DOCTYPE html><div>Full <i>release</i> notes</div>]]></content:encoded>
    <enclosure url="https://news.example.com/ep.mp3" type="audio/mpeg" length="123"/></item>
  <item><title>Undated</title><link>https://news.example.com/undated</link></item>
</channel></rss>"""

ATOM_FEED = """<feed xmlns="http://www.w3.org/2005/Atom"><title type="html">Dev &amp;lt;Blog&amp;gt;</title>
<link href="https://dev.example.org/"/><updated>2024-05-02T00:00:00Z</updated>
<author><name>Team</name></author>
<entry><title>First</title><link rel="alternate" href="/posts/1"/><published>2024-05-01T12:00:00+02:00</published>
<updated>2024-05-02T00:00:00Z</updated><category term="ai"/><summary>Short summary</summary></entry>
<entry><title>Second</title><link href="https://dev.example.org/posts/2"/><updated>2024-04-01T00:00:00Z</updated>
<content type="html">&lt;p&gt;Body&lt;/p&gt;</content></entry></feed>"""

RDF_FEED = """<?xml version="1.0"?><rdf:RDF xmlns:rdf="http://www.w3.org/1999/02/22-rdf-syntax-ns#"
 xmlns="http://purl.org/rss/1.0/" xmlns:dc="http://purl.org/dc/elements/1.1/">
<channel rdf:about="https://r.example/"><title>RDF Feed</title><link>https://r.example/</link></channel>
<item rdf:about="https://r.example/1"><title>One</title><dc:date>2023-03-04</dc:date><dc:subject>x</dc:subject></item>
</rdf:RDF>"""


def test_rss_feed(monkeypatch):
    install_fetch(monkeypatch, {"https://news.example.com/feed": page(
        "https://news.example.com/feed", RSS.encode("latin-1"), ctype="application/rss+xml")})
    out = RSS_Feed_Reader_Tool().execute(url="https://news.example.com/feed")
    assert out["feed"]["title"] == "Example News" and out["feed"]["format"] == "RSS 2.0"
    assert out["feed"]["updated"] == "2024-05-07T10:00:00Z"
    titles = [e["title"] for e in out["entries"]]
    assert titles == ["Newer release post", "Older post", "Undated"]
    newer, older = out["entries"][0], out["entries"][1]
    assert newer["link"] == "https://news.example.com/newer" and newer["published"] == "2024-05-06T14:30:00Z"
    assert newer["summary"] == "Full release notes" and newer["enclosure"]["type"] == "audio/mpeg"
    assert older["published"] == "2024-01-01T07:00:00Z" and older["author"] == "Ann"
    assert older["summary"] == "Hello world" and older["categories"] == ["Python"]


def test_rss_filters_and_coercion(monkeypatch):
    install_fetch(monkeypatch, {"https://news.example.com/feed": page(
        "https://news.example.com/feed", RSS, ctype="application/rss+xml")})
    tool = RSS_Feed_Reader_Tool()
    out = tool.execute(url="https://news.example.com/feed", keyword="RELEASE, python", limit="1")
    assert out["matching_entries"] == 2 and out["returned"] == 1
    out = tool.execute(url="https://news.example.com/feed", since="2024-03-01")
    assert [e["title"] for e in out["entries"]] == ["Newer release post"]
    assert "error" in tool.execute(url="https://news.example.com/feed", since="whenever")
    assert "error" in tool.execute(url="")


def test_atom_and_rdf(monkeypatch):
    install_fetch(monkeypatch, {"https://dev.example.org/atom.xml": page(
        "https://dev.example.org/atom.xml", ATOM_FEED, ctype="application/atom+xml"),
        "https://r.example/rss": page("https://r.example/rss", RDF_FEED, ctype="application/rdf+xml")})
    tool = RSS_Feed_Reader_Tool()
    out = tool.execute(url="https://dev.example.org/atom.xml", summary_chars=0)
    assert out["feed"]["title"] == "Dev <Blog>" and out["feed"]["format"] == "Atom"
    first = out["entries"][0]
    assert first["link"] == "https://dev.example.org/posts/1" and first["published"] == "2024-05-01T10:00:00Z"
    assert first["author"] == "Team" and first["categories"] == ["ai"] and "summary" not in first
    assert out["entries"][1]["updated"] == "2024-04-01T00:00:00Z" and "published" not in out["entries"][1]
    out = tool.execute(url="https://r.example/rss")
    assert out["feed"]["format"] == "RSS 1.0 (RDF)"
    assert out["entries"][0]["link"] == "https://r.example/1" and out["entries"][0]["categories"] == ["x"]


def test_feed_discovery_from_html(monkeypatch):
    html = ('<html><head><link rel="alternate" type="application/atom+xml" title="Atom" href="/atom.xml">'
            '<link rel="stylesheet" href="/s.css"></head><body>Hi</body></html>')
    calls = install_fetch(monkeypatch, {
        "https://dev.example.org/": page("https://dev.example.org/", html),
        "https://dev.example.org/atom.xml": page("https://dev.example.org/atom.xml", ATOM_FEED,
                                                 ctype="application/atom+xml"),
        "https://plain.example/": page("https://plain.example/", "<html><body>No feed</body></html>")})
    tool = RSS_Feed_Reader_Tool()
    out = tool.execute(url="https://dev.example.org/")
    assert calls[-1] == "https://dev.example.org/atom.xml" and out["discovered_feeds"][0]["title"] == "Atom"
    assert out["source"] == "https://dev.example.org/atom.xml" and out["returned"] == 2
    assert "No RSS/Atom feed" in tool.execute(url="https://plain.example/")["error"]


def test_feed_guard_json_and_errors(monkeypatch):
    evil = '<?xml version="1.0"?><!DOCTYPE r [<!ENTITY a "aaaa">]><rss><channel><title>&a;</title></channel></rss>'
    jsonfeed = json.dumps({"version": "https://jsonfeed.org/version/1.1", "title": "JF", "items": [
        {"id": "1", "url": "https://j.example/1", "title": "J1", "content_text": "text", "tags": ["t"],
         "date_published": "2024-02-03T04:05:06Z", "authors": [{"name": "Jo"}]}]})
    install_fetch(monkeypatch, {
        "https://e.example/feed": page("https://e.example/feed", evil, ctype="application/xml"),
        "https://j.example/feed.json": page("https://j.example/feed.json", jsonfeed, ctype="application/feed+json"),
        "https://g.example/feed": page("https://g.example/feed", "gone", status=410),
        "https://n.example/x.xml": page("https://n.example/x.xml", "<note><b>x</b></note>", ctype="text/xml")})
    tool = RSS_Feed_Reader_Tool()
    assert "DOCTYPE" in tool.execute(url="https://e.example/feed")["error"]
    out = tool.execute(url="https://j.example/feed.json")
    assert out["feed"]["format"] == "JSON Feed" and out["entries"][0]["author"] == "Jo"
    assert "410" in tool.execute(url="https://g.example/feed")["error"]
    assert "not a feed" in tool.execute(url="https://n.example/x.xml")["error"]
    assert "error" in tool.execute(url="https://unknown.example/feed")


def test_wayback_closest_reports_index_timeout(monkeypatch):
    def fake(url, params=None, **kw):
        if url == web_archive.AVAILABILITY_API:
            return {"archived_snapshots": {}, "error": {"code": "timeout", "message": "client timeout at 5.0 seconds"}}
        raise ToolError("Could not reach web.archive.org: ConnectionError.")

    monkeypatch.setattr(web_archive, "http_get", fake)
    out = Wayback_Machine_Tool().execute(url="example.com", timestamp=2015)
    assert "error" in out and "Try again" in out["error"]


def test_wayback_closest_retries_index_timeout_uncached(monkeypatch):
    answers = [{"archived_snapshots": {}, "error": {"code": "timeout", "message": "client timeout at 5.0 seconds"}},
               {"archived_snapshots": {"closest": {"status": "200", "available": True, "timestamp": "20150102000131",
                                                   "url": "http://web.archive.org/web/20150102000131/http://example.com/"}}}]
    ttls = []

    def fake(url, params=None, **kw):
        assert url == web_archive.AVAILABILITY_API
        ttls.append(kw.get("cache_ttl"))
        return answers.pop(0)

    monkeypatch.setattr(web_archive, "http_get", fake)
    out = Wayback_Machine_Tool().execute(url="example.com", timestamp="2015-01-01")
    assert out["available"] is True and out["snapshot"]["timestamp"].startswith("2015-01-02")
    assert ttls == [0, 0]
