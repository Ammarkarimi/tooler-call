"""Web debugging tools for public URLs: one HTTP request, a page's link check, and a page's SEO/social metadata.

* HTTP_Request_Tool: one GET or HEAD request with a few allow-listed request headers; status, redirects, timing,
  headers, a caching and compression analysis, and a preview of the body.
* Link_Checker_Tool: fetches an HTML page, extracts its links and resources, and checks up to 60 of them
  concurrently (HEAD, then GET when a server rejects HEAD) within the call's time budget.
* Page_Metadata_Tool: fetches an HTML page and reports its title, description, canonical, robots, OpenGraph and
  Twitter tags, JSON-LD, hreflang, headings, images without alt text and link counts, with checks and fixes.

No key is needed: the tools talk to the target site directly. Every URL goes through ``fetch_public_url``, which
refuses private, loopback and reserved addresses on every redirect hop and caps bodies at 2 MB. Cookies and
``Authorization`` headers are never sent, so pages behind a login cannot be inspected. Pages are parsed as served:
content that JavaScript adds after load is not seen.
"""

from __future__ import annotations

import contextvars
import json
import re
import struct
import time
from concurrent.futures import ThreadPoolExecutor
from concurrent.futures import wait as wait_futures
from http import HTTPStatus
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import urldefrag, urljoin, urlsplit

import requests
from bs4 import BeautifulSoup, Tag

from ..base import BaseTool, time_left
from ._common import FetchResult, ToolError, clip, error_result, fetch_public_url

RESULT_CHARS = 8000
PAGE_BYTES = 1_500_000  # HTML pages parsed by the link checker and the metadata tool
HTML_PREVIEW_BYTES = 300_000

ALLOWED_HEADERS = {name.lower(): name for name in (
    "Accept", "Accept-Language", "User-Agent", "If-None-Match", "If-Modified-Since", "Range", "Cache-Control")}
REFUSED_HEADERS = {"cookie", "authorization", "proxy-authorization", "host"}
CDN_HEADERS = ("cache-status", "x-cache", "x-cache-hits", "cf-cache-status", "x-vercel-cache", "x-served-by",
               "x-fastly-request-id", "cdn-cache-control", "surrogate-control", "via", "server", "x-powered-by")
TEXT_TYPES = ("text/", "javascript", "ecmascript", "xml", "csv", "yaml", "x-www-form-urlencoded", "graphql")
SKIP_SCHEMES = ("mailto:", "tel:", "javascript:", "data:", "sms:", "about:", "blob:", "file:", "callto:",
                "whatsapp:", "geo:", "intent:")
LINK_ATTRS = (("a", "href"), ("img", "src"), ("script", "src"), ("link", "href"), ("iframe", "src"),
              ("source", "src"))
RESOURCE_HINTS = {"preconnect", "dns-prefetch"}
# <link> relations that make the browser load the target as part of the page (so http targets are mixed content).
SUBRESOURCE_RELS = {"stylesheet", "icon", "apple-touch-icon", "mask-icon", "preload", "modulepreload", "manifest",
                    "prefetch", "prerender"}
LINK_ATTR = dict(LINK_ATTRS)
INVISIBLE_TAGS = ("script", "style", "noscript", "template", "svg", "head", "iframe", "object")

MAGIC = (
    (b"\x89PNG\r\n\x1a\n", "PNG image"),
    (b"\xff\xd8\xff", "JPEG image"),
    (b"GIF87a", "GIF image"),
    (b"GIF89a", "GIF image"),
    (b"%PDF-", "PDF document"),
    (b"PK\x03\x04", "ZIP archive (or an Office/JAR/APK file)"),
    (b"\x1f\x8b", "gzip-compressed data"),
    (b"\x00asm", "WebAssembly module"),
    (b"ID3", "MP3 audio"),
    (b"OggS", "Ogg media"),
    (b"wOFF", "WOFF font"),
    (b"wOF2", "WOFF2 font"),
    (b"\x00\x00\x01\x00", "ICO icon"),
    (b"BM", "BMP image"),
)


# --------------------------------------------------------------------------- #
# Shared helpers
# --------------------------------------------------------------------------- #
def _int(value: Any, default: int, low: int, high: int) -> int:
    try:
        number = int(float(str(value).strip())) if value not in (None, "") else default
    except (TypeError, ValueError):
        number = default
    return max(low, min(number, high))


def _media_type(headers: Dict[str, str]) -> str:
    return headers.get("content-type", "").split(";", 1)[0].strip().lower()


def _charset(headers: Dict[str, str]) -> Optional[str]:
    match = re.search(r"charset=[\"']?([\w.:-]+)", headers.get("content-type", ""), re.I)
    return match.group(1) if match else None


def _decode(body: bytes, headers: Dict[str, str]) -> str:
    try:
        return body.decode(_charset(headers) or "utf-8", errors="replace")
    except LookupError:  # an unknown charset name
        return body.decode("utf-8", errors="replace")


def _looks_like_html(body: bytes, media_type: str) -> bool:
    if "html" in media_type:
        return True
    head = body[:1024].lstrip().lower()
    return (not media_type or media_type == "text/plain") and head.startswith((b"<!doctype html", b"<html"))


def _soup(body: bytes, headers: Dict[str, str]) -> BeautifulSoup:
    return BeautifulSoup(body, "html.parser", from_encoding=_charset(headers))


def _text(node: Any, limit: int = 120) -> str:
    return clip(re.sub(r"\s+", " ", node.get_text(" ", strip=True) if isinstance(node, Tag) else str(node or "")
                       ).strip(), limit)


def _host(url: str) -> str:
    host = (urlsplit(url).hostname or "").lower()
    return host[4:] if host.startswith("www.") else host


def _rel(tag: Tag) -> List[str]:
    rel = tag.get("rel") or []
    if isinstance(rel, str):
        rel = rel.split()
    return [r.lower() for r in rel]


def _base_url(soup: BeautifulSoup, page_url: str) -> str:
    base = soup.find("base", href=True)
    return urljoin(page_url, base["href"].strip()) if isinstance(base, Tag) else page_url


def _resolve_link(raw: str, base: str) -> Tuple[Optional[str], Optional[str]]:
    """(absolute URL without fragment, None) or (None, reason it is skipped)."""
    raw = (raw or "").strip()
    if not raw:
        return None, "empty"
    lowered = raw.lower()
    if raw.startswith("#"):
        return None, "fragment"
    for scheme in SKIP_SCHEMES:
        if lowered.startswith(scheme):
            return None, scheme.rstrip(":")
    absolute = urldefrag(urljoin(base, raw))[0]
    scheme = urlsplit(absolute).scheme.lower()
    if scheme not in ("http", "https"):
        return None, scheme or "invalid"
    return absolute, None


def _fetch_page(url: str, timeout: float) -> Tuple[Optional[FetchResult], Optional[Dict[str, Any]]]:
    """Fetch an HTML page; (result, None) or (None, error_result)."""
    try:
        page = fetch_public_url(url, method="GET", max_bytes=PAGE_BYTES, timeout=timeout)
    except ToolError as exc:
        return None, error_result(str(exc), url=url)
    if page.status >= 400:
        return None, error_result(f"{page.url} answered {page.status} {_reason(page.status)}; there is no page to "
                                  "analyze. Use HTTP_Request_Tool to inspect the response.", status=page.status,
                                  final_url=page.url)
    media_type = _media_type(page.headers)
    if not _looks_like_html(page.body, media_type):
        return None, error_result(f"{page.url} is not an HTML page (content type: {media_type or 'none'}). Use "
                                  "HTTP_Request_Tool to inspect it.", status=page.status, final_url=page.url)
    return page, None


def _reason(status: int) -> str:
    try:
        return HTTPStatus(status).phrase
    except ValueError:
        return "Unknown status"


def _shrink_to_fit(result: Dict[str, Any], limit: int = RESULT_CHARS,
                   protect: Tuple[str, ...] = ("summary",)) -> Dict[str, Any]:
    """Halve the largest list or string (two levels deep) until the JSON form fits in ``limit`` characters.

    Keys in ``protect`` are shortened only when nothing else is left to shorten.
    """
    shortened: List[str] = []
    for _ in range(40):
        if len(json.dumps(result, default=str, ensure_ascii=False)) <= limit:
            break
        best: Optional[Tuple[int, Any, Any, str]] = None
        for key, value in sorted(result.items(), key=lambda kv: kv[0] in protect):
            if best is not None and key in protect:
                break
            candidates = [(result, key, key, value)]
            if isinstance(value, dict):
                candidates += [(value, sub, f"{key}.{sub}", item) for sub, item in value.items()]
            for container, ckey, path, item in candidates:
                if isinstance(item, (list, str)) and path != "truncated_fields":
                    size = len(json.dumps(item, default=str, ensure_ascii=False))
                    if (isinstance(item, list) and len(item) > 1) or (isinstance(item, str) and len(item) > 80):
                        if best is None or size > best[0]:
                            best = (size, container, ckey, path)
        if best is None:
            break
        _, container, ckey, path = best
        item = container[ckey]
        container[ckey] = item[: max(1, len(item) // 2)] if isinstance(item, list) else clip(item, len(item) // 2)
        if path.split(".", 1)[0] not in shortened:
            shortened.append(path.split(".", 1)[0])
    if shortened:
        result["truncated_fields"] = shortened
    return result


# --------------------------------------------------------------------------- #
# HTTP_Request_Tool helpers
# --------------------------------------------------------------------------- #
def _parse_headers(headers: Any) -> Tuple[Dict[str, str], List[str]]:
    """The allow-listed request headers and notes about the ones that were dropped."""
    notes: List[str] = []
    if headers in (None, "", {}, []):
        return {}, notes
    pairs: List[Tuple[str, Any]] = []
    if isinstance(headers, str):
        text = headers.strip()
        if text.startswith("{"):
            try:
                headers = json.loads(text)
            except ValueError:
                return {}, ["The headers string is not valid JSON; give a dict or 'Name: value' lines."]
        else:
            for line in text.splitlines()[:30]:
                if ":" in line:
                    name, value = line.split(":", 1)
                    pairs.append((name, value))
                elif line.strip():
                    notes.append(f"Ignored header line without a colon: {clip(line.strip(), 60)}")
    if isinstance(headers, dict):
        pairs = list(headers.items())[:30]
    elif isinstance(headers, list):
        for item in headers[:30]:
            if isinstance(item, dict) and "name" in item:
                pairs.append((item.get("name"), item.get("value", "")))
            elif isinstance(item, str) and ":" in item:
                pairs.append(tuple(item.split(":", 1)))  # type: ignore[arg-type]
    clean: Dict[str, str] = {}
    for name, value in pairs:
        name = str(name or "").strip()
        lowered = name.lower()
        value = "" if value is None else str(value).strip()
        if not name:
            continue
        if lowered in REFUSED_HEADERS:
            notes.append(f"Refused {name}: credentials, cookies and Host overrides are never sent by this tool.")
        elif lowered not in ALLOWED_HEADERS:
            notes.append(f"Ignored {name}: only {', '.join(ALLOWED_HEADERS.values())} can be set.")
        elif "\r" in value or "\n" in value or len(value) > 1000:
            notes.append(f"Ignored {name}: the value has line breaks or is longer than 1000 characters.")
        else:
            clean[ALLOWED_HEADERS[lowered]] = value
    return clean, notes


def _parse_expect(expect: Any) -> Optional[List[str]]:
    if expect in (None, "", []):
        return None
    items = expect if isinstance(expect, (list, tuple, set)) else re.split(r"[,\s|]+", str(expect))
    patterns = []
    for item in items:
        text = str(item).strip().lower()
        if re.fullmatch(r"\d{3}", text) or re.fullmatch(r"\d(xx|\*\*)", text):
            patterns.append(text.replace("**", "xx"))
        elif re.fullmatch(r"\d{3}\.0", text):
            patterns.append(text[:3])
    return patterns or None


def _status_matches(status: int, patterns: List[str]) -> bool:
    code = str(status)
    return any(code == p or (p.endswith("xx") and code[0] == p[0]) for p in patterns)


def _duration(seconds: int) -> str:
    for unit, size in (("d", 86400), ("h", 3600), ("min", 60)):
        if seconds >= size and seconds % size == 0 or seconds >= size * 2:
            return f"{round(seconds / size, 1):g} {unit}"
    return f"{seconds} s"


def _cache_analysis(headers: Dict[str, str], status: int) -> Dict[str, Any]:
    raw = headers.get("cache-control", "")
    directives: Dict[str, Any] = {}
    for part in raw.split(","):
        if part.strip():
            key, _, value = part.strip().partition("=")
            value = value.strip().strip('"')
            directives[key.strip().lower()] = int(value) if value.isdigit() else (value or True)
    etag = headers.get("etag")
    analysis: Dict[str, Any] = {
        "cache_control": raw or None,
        "etag": etag,
        "etag_weak": bool(etag and etag.startswith("W/")) if etag else None,
        "last_modified": headers.get("last-modified"),
        "age": headers.get("age"),
        "expires": headers.get("expires"),
        "vary": headers.get("vary"),
    }
    cdn = {name: clip(headers[name], 120) for name in CDN_HEADERS if name in headers}
    if cdn:
        analysis["cdn_and_server"] = cdn
    notes: List[str] = []
    max_age = directives.get("max-age") if isinstance(directives.get("max-age"), int) else None
    s_maxage = directives.get("s-maxage") if isinstance(directives.get("s-maxage"), int) else None
    if "no-store" in directives:
        summary = "Not stored by any cache (no-store)."
    elif "no-cache" in directives:
        summary = "Caches may store it but must revalidate with the server before every reuse (no-cache)."
    elif max_age is not None or s_maxage is not None:
        parts = []
        if max_age is not None:
            parts.append(f"fresh for {_duration(max_age)} (max-age)" if max_age else
                         "stale immediately (max-age=0), so every reuse needs revalidation")
        if "private" in directives:
            parts.append("only the browser may store it (private)")
        elif s_maxage is not None:
            parts.append(f"shared caches/CDNs may keep it {_duration(s_maxage)} (s-maxage)")
        elif "public" in directives:
            parts.append("shared caches may store it too (public)")
        summary = "Cacheable: " + "; ".join(parts) + "."
    elif headers.get("expires"):
        summary = f"Fresh until {headers['expires']} (Expires; Cache-Control max-age is preferred)."
    elif headers.get("last-modified"):
        summary = ("No explicit freshness: caches may apply heuristic freshness based on Last-Modified "
                   "(often 10% of its age). Set Cache-Control to control it.")
    else:
        summary = "No caching headers: caches will generally not reuse this response."
    if not etag and not headers.get("last-modified") and "no-store" not in directives:
        notes.append("No validator (ETag or Last-Modified): clients cannot revalidate with a cheap 304 and must "
                     "download the full body again.")
    if status == 304:
        notes.append("304 Not Modified: the validator you sent (If-None-Match/If-Modified-Since) still matches.")
    vary = (headers.get("vary") or "").lower()
    if "*" in vary:
        notes.append("Vary: * makes the response effectively uncacheable by shared caches.")
    for name in ("cookie", "user-agent"):
        if name in vary:
            notes.append(f"Vary includes {name}, which splits caches into many variants and lowers hit rates.")
    if "immutable" in directives and (max_age or 0) < 86400:
        notes.append("immutable only helps with a long max-age (for versioned assets, a year is common).")
    if headers.get("set-cookie") and ("public" in directives or s_maxage):
        notes.append("The response sets a cookie but is publicly cacheable: a shared cache could hand one "
                     "visitor's cookie to others. Mark it private or drop the cookie.")
    if headers.get("age", "").strip().isdigit():
        notes.append(f"Served from a cache; the stored copy is {_duration(int(headers['age'].strip()))} old (Age).")
    for key in ("stale-while-revalidate", "stale-if-error", "must-revalidate", "proxy-revalidate"):
        if key in directives:
            value = directives[key]
            notes.append(f"{key}{'=' + _duration(value) if isinstance(value, int) else ''} is set.")
    analysis["summary"] = summary
    if notes:
        analysis["notes"] = notes
    return analysis


def _compression(headers: Dict[str, str], received: int, media_type: str, method: str,
                 truncated: bool = False) -> Dict[str, Any]:
    encoding = headers.get("content-encoding", "").strip().lower() or None
    info: Dict[str, Any] = {
        "content_encoding": encoding or "none",
        "accept_encoding_sent": getattr(requests.utils, "DEFAULT_ACCEPT_ENCODING", "gzip, deflate"),
        "vary_accept_encoding": "accept-encoding" in (headers.get("vary") or "").lower(),
    }
    length = headers.get("content-length", "").strip()
    if encoding and length.isdigit() and received and method == "GET" and not truncated:
        info["compressed_bytes"] = int(length)
        info["decompressed_bytes"] = received
        info["saving_percent"] = round(100 * (1 - int(length) / received), 1)
    compressible = any(t in media_type for t in TEXT_TYPES + ("json", "svg"))
    if not encoding and compressible and received > 1500:
        info["note"] = ("This text response is not compressed; enabling gzip or brotli would make it much smaller "
                        "(the client offered: " + info["accept_encoding_sent"] + ").")
    elif encoding and not info["vary_accept_encoding"]:
        info["note"] = "Compressed but without Vary: Accept-Encoding; shared caches might serve it to clients " \
                       "that cannot decode it."
    return info


def _image_size(body: bytes) -> Optional[Dict[str, int]]:
    try:
        if body.startswith(b"\x89PNG\r\n\x1a\n") and body[12:16] == b"IHDR":
            width, height = struct.unpack(">II", body[16:24])
            return {"width": width, "height": height}
        if body.startswith((b"GIF87a", b"GIF89a")):
            width, height = struct.unpack("<HH", body[6:10])
            return {"width": width, "height": height}
    except struct.error:
        return None
    return None


def _detect_binary(body: bytes) -> Optional[str]:
    for magic, label in MAGIC:
        if body.startswith(magic):
            return label
    if body[:4] == b"RIFF" and body[8:12] == b"WEBP":
        return "WebP image"
    if body[4:8] == b"ftyp":
        return "MP4/QuickTime media"
    return None


def _body_preview(fetched: FetchResult, method: str, media_type: str) -> Dict[str, Any]:
    body = fetched.body
    if method == "HEAD":
        return {"kind": "none", "note": "HEAD request: the server sends no body."}
    if not body:
        return {"kind": "empty", "bytes": 0}
    preview: Dict[str, Any] = {"bytes": len(body)}
    if fetched.truncated:
        preview["truncated_at_bytes"] = len(body)
    head = body[:2048]
    label = _detect_binary(head)
    is_text = any(t in media_type for t in TEXT_TYPES + ("json",))
    if not is_text and (media_type or label or b"\x00" in head):
        preview.update({"kind": "binary", "media_type": media_type or None,
                        "detected": label or "unknown binary format"})
        size = _image_size(body)
        if size:
            preview["dimensions"] = size
        return preview
    text = _decode(body, fetched.headers)
    stripped = text.lstrip()
    if "json" in media_type or (media_type in ("", "text/plain") and stripped[:1] in ("{", "[")):
        try:
            value = json.loads(text)
        except ValueError as exc:
            if "json" in media_type:
                preview.update({"kind": "text", "note": f"Declared as JSON but does not parse: {clip(exc, 120)}",
                                "text": clip(text, 1500)})
                return preview
        else:
            preview["kind"] = "json"
            if isinstance(value, dict):
                preview["top_level"] = {"type": "object", "keys": list(value)[:25], "key_count": len(value)}
            elif isinstance(value, list):
                preview["top_level"] = {"type": "array", "length": len(value)}
            else:
                preview["top_level"] = {"type": type(value).__name__}
            preview["pretty"] = clip(json.dumps(value, indent=2, ensure_ascii=False), 2500)
            return preview
    if _looks_like_html(body, media_type):
        soup = _soup(body[:HTML_PREVIEW_BYTES], fetched.headers)
        title = soup.find("title")
        title_text = _text(title, 200) if title is not None else None
        description = soup.find("meta", attrs={"name": re.compile(r"^description$", re.I)})
        description_text = description.get("content") if isinstance(description, Tag) else None
        for tag in soup(INVISIBLE_TAGS):
            tag.decompose()
        preview.update({"kind": "html", "title": title_text})
        if description_text:
            preview["meta_description"] = clip(str(description_text).strip(), 300)
        preview["first_text"] = clip(re.sub(r"\s+", " ", soup.get_text(" ", strip=True)), 700)
        return preview
    preview.update({"kind": "text", "text": clip(text, 1800)})
    return preview


def _summarize_cookies(headers: Dict[str, str]) -> Optional[List[Dict[str, Any]]]:
    raw = headers.get("set-cookie")
    if not raw:
        return None
    cookies = []
    # requests joins several Set-Cookie headers with ", "; split only where a new name=value starts.
    for item in re.split(r",\s*(?=[^;,=\s]+=)", raw)[:10]:
        name = item.split("=", 1)[0].strip()
        attrs = item.lower()
        same_site = re.search(r"samesite=(\w+)", attrs)
        cookies.append({"name": clip(name, 60), "secure": "secure" in attrs, "httponly": "httponly" in attrs,
                        "samesite": same_site.group(1) if same_site else None})
    return cookies


class HTTP_Request_Tool(BaseTool):
    tool_category = "Web"
    load_with_all = False

    def __init__(self) -> None:
        super().__init__(
            tool_name="HTTP_Request_Tool",
            tool_description="Makes one GET or HEAD request to a public URL for API or website debugging and reports "
                             "the status, redirect chain, timing, response headers, a caching and compression "
                             "analysis, and a body preview (pretty JSON, HTML title and first text, text, or a "
                             "description of binary data). To read a whole page's text use "
                             "URL_Text_Extractor_Tool; for SEO metadata use Page_Metadata_Tool.",
            tool_version="1.0.0",
            input_types={
                "url": "str - The public http(s) URL, e.g. 'https://api.github.com/repos/python/cpython'.",
                "method": "str - 'GET' (default) or 'HEAD'. Other methods are not supported.",
                "headers": "dict - Optional request headers; only Accept, Accept-Language, User-Agent, "
                           "If-None-Match, If-Modified-Since, Range and Cache-Control are sent (Cookie, "
                           "Authorization and Host are refused). 'Name: value' lines are accepted too.",
                "expect_status": "int|str|list - Optional expected status, e.g. 200, '2xx' or [200, 304]; the "
                                 "result says whether it was met.",
            },
            output_type="dict - {'status', 'reason', 'final_url', 'redirect_chain', 'elapsed_ms', 'content_type', "
                        "'content_length', 'headers', 'caching': {...}, 'compression': {...}, 'body_preview': {...}, "
                        "'expectation'?, 'request_notes'?}; {'error': ...} on failure.",
            demo_commands=[
                {"command": 'execution = tool.execute(url="https://api.github.com/repos/python/cpython")',
                 "description": "Inspect a JSON API response: status, rate-limit and caching headers, pretty body."},
                {"command": 'execution = tool.execute(url="http://github.com", method="HEAD", '
                            'expect_status="2xx")',
                 "description": "Follow the redirect chain from http to https and check the final status."},
                {"command": 'execution = tool.execute(url="https://www.python.org/static/img/python-logo.png", '
                            'headers={"If-None-Match": "\\"abc123\\""})',
                 "description": "Test conditional requests and caching for a static asset."},
            ],
            user_metadata={
                "limitation": "Only GET and HEAD to public addresses; no request body, cookies or authentication. "
                              "Bodies over 2 MB are cut. The client accepts gzip/deflate and decompresses the body, "
                              "so sizes are reported for both forms when the server sends Content-Length. Elapsed "
                              "time includes redirects and is measured from this server, not the user's browser.",
                "best_practice": "Use HEAD to check status and headers cheaply, GET to see the body. Pass "
                                 "expect_status to turn the call into a check. To read a page's text use "
                                 "URL_Text_Extractor_Tool; to check all links on a page use Link_Checker_Tool.",
            },
        )

    def execute(self, url: str = "", method: str = "GET", headers: Any = None,
                expect_status: Any = None) -> Dict[str, Any]:
        url = (url or "").strip()
        if not url:
            return error_result("Give a URL, e.g. url='https://api.github.com'.")
        method = (method or "GET").strip().upper()
        if method not in ("GET", "HEAD"):
            return error_result(f"Only GET and HEAD are supported, not {method}.")
        request_headers, notes = _parse_headers(headers)
        patterns = _parse_expect(expect_status)
        if expect_status not in (None, "", []) and patterns is None:
            notes.append(f"Ignored expect_status={clip(expect_status, 40)!s}: give a code like 200, '2xx' or "
                         "[200, 304].")
        try:
            fetched = fetch_public_url(url, method=method, headers=request_headers,
                                       timeout=max(2.0, min(15.0, time_left(20.0) - 3.0)))
        except ToolError as exc:
            return error_result(str(exc), url=url)
        media_type = _media_type(fetched.headers)
        declared = fetched.headers.get("content-length", "").strip()
        response_headers = {name: clip(value, 300) for name, value in list(fetched.headers.items())[:40]
                            if name != "set-cookie"}
        result: Dict[str, Any] = {
            "url": url,
            "method": method,
            "status": fetched.status,
            "reason": _reason(fetched.status),
            "final_url": fetched.url,
            "redirect_chain": fetched.redirects,
            "elapsed_ms": fetched.elapsed_ms,
            "content_type": fetched.headers.get("content-type"),
            "content_length": {
                "header": int(declared) if declared.isdigit() else None,
                "received_bytes": len(fetched.body) if method == "GET" else None,
                "truncated": fetched.truncated,
            },
        }
        if request_headers:
            result["request_headers_sent"] = request_headers
        if patterns is not None:
            met = _status_matches(fetched.status, patterns)
            result["expectation"] = {"expected": patterns, "actual": fetched.status, "met": met}
        if fetched.status == 206 or fetched.headers.get("content-range"):
            result["range"] = {"content_range": fetched.headers.get("content-range"),
                               "accept_ranges": fetched.headers.get("accept-ranges")}
        cookies = _summarize_cookies(fetched.headers)
        if cookies:
            result["set_cookies"] = cookies
        result["caching"] = _cache_analysis(fetched.headers, fetched.status)
        result["compression"] = _compression(fetched.headers, len(fetched.body), media_type, method,
                                             fetched.truncated)
        result["body_preview"] = _body_preview(fetched, method, media_type)
        result["headers"] = response_headers
        if notes:
            result["request_notes"] = notes
        result["source"] = fetched.url
        return _shrink_to_fit(result)


# --------------------------------------------------------------------------- #
# Link_Checker_Tool
# --------------------------------------------------------------------------- #
DEFAULT_LINKS = 30
MAX_LINKS = 60
WORKERS = 8
LINK_TIMEOUT = 8.0
CHECK_SECONDS = 18.0
BLOCKING_STATUSES = {401, 403, 429, 999}
FINAL_ERRORS = ("could not be resolved", "private", "internal", "did not answer in time", "TLS",
                "redirects starting at", "Only http")


def _extract_links(soup: BeautifulSoup, page_url: str) -> Tuple[List[Dict[str, Any]], Dict[str, int]]:
    base = _base_url(soup, page_url)
    found: Dict[str, Dict[str, Any]] = {}
    skipped: Dict[str, int] = {}
    for tag in soup.find_all([name for name, _ in LINK_ATTRS]):
        attr = LINK_ATTR.get(tag.name)
        if not attr or not tag.has_attr(attr):
            continue
        if tag.name == "link" and set(_rel(tag)) & RESOURCE_HINTS:
            skipped["resource hint (preconnect/dns-prefetch)"] = skipped.get(
                "resource hint (preconnect/dns-prefetch)", 0) + 1
            continue
        absolute, reason = _resolve_link(str(tag.get(attr)), base)
        if absolute is None:
            skipped[reason or "invalid"] = skipped.get(reason or "invalid", 0) + 1
            continue
        if absolute in found:
            found[absolute]["occurrences"] += 1
            continue
        if tag.name == "a":
            text = _text(tag, 80)
            if not text:
                img = tag.find("img", alt=True)
                text = clip(img["alt"], 80) if isinstance(img, Tag) else clip(tag.get("aria-label") or
                                                                              tag.get("title") or "", 80)
        elif tag.name == "img":
            text = clip(tag.get("alt") or "", 80)
        elif tag.name == "link":
            text = "rel=" + " ".join(_rel(tag))
        else:
            text = clip(tag.get("title") or "", 80)
        found[absolute] = {"url": absolute, "element": tag.name, "attribute": attr, "text": str(text),
                           "line": getattr(tag, "sourceline", None), "occurrences": 1,
                           "subresource": tag.name != "a" and (tag.name != "link" or
                                                               bool(set(_rel(tag)) & SUBRESOURCE_RELS))}
    return list(found.values()), skipped


def _check_link(url: str, deadline: float) -> Dict[str, Any]:
    remaining = deadline - time.monotonic()
    if remaining < 1.0:
        return {"state": "not_checked"}
    head_status: Optional[int] = None
    try:
        response = fetch_public_url(url, method="HEAD", timeout=min(LINK_TIMEOUT, remaining))
        head_status = response.status
        if response.status < 400:
            return {"state": "ok", "status": response.status, "final_url": response.url,
                    "redirects": response.redirects, "method": "HEAD"}
    except ToolError as exc:
        if any(marker in str(exc) for marker in FINAL_ERRORS):
            return {"state": "error", "error": str(exc), "method": "HEAD"}
    # Some servers reject or mishandle HEAD: confirm with a small GET.
    remaining = deadline - time.monotonic()
    if remaining < 1.0:
        if head_status is not None:
            return {"state": "ok" if head_status < 400 else "broken", "status": head_status, "method": "HEAD"}
        return {"state": "not_checked"}
    method = f"GET (after HEAD {head_status or 'failed'})"
    try:
        response = fetch_public_url(url, method="GET", max_bytes=16_384, timeout=min(LINK_TIMEOUT, remaining))
    except ToolError as exc:
        return {"state": "error", "error": str(exc), "method": method}
    return {"state": "ok" if response.status < 400 else "broken", "status": response.status,
            "final_url": response.url, "redirects": response.redirects, "method": method}


class Link_Checker_Tool(BaseTool):
    tool_category = "Web"
    load_with_all = False

    def __init__(self) -> None:
        super().__init__(
            tool_name="Link_Checker_Tool",
            tool_description="Fetches a public HTML page, extracts its links and resources (a, img, script, link, "
                             "iframe, source), and checks up to 60 of them concurrently, reporting broken links "
                             "(4xx/5xx/errors) with their element and text, redirects, mixed content and "
                             "internal/external counts. For a single URL's status and headers use "
                             "HTTP_Request_Tool; to read a page's text use URL_Text_Extractor_Tool.",
            tool_version="1.0.0",
            input_types={
                "url": "str - The public page URL, e.g. 'https://example.com/docs/'.",
                "max_links": f"int - How many unique links to check (default {DEFAULT_LINKS}, at most {MAX_LINKS}), "
                             "in document order.",
                "include_external": "bool - Check links to other hosts too (default True); False checks only "
                                    "same-site links.",
            },
            output_type="dict - {'page': {...}, 'counts': {...}, 'broken': [{'url', 'status'|'error', 'element', "
                        "'text', 'line'}], 'redirects': [...], 'mixed_content': [...], 'not_checked': {...}, "
                        "'summary': str}; {'error': ...} on failure.",
            demo_commands=[
                {"command": 'execution = tool.execute(url="https://docs.python.org/3/")',
                 "description": "Check the first 30 links and resources of the Python docs home page."},
                {"command": 'execution = tool.execute(url="https://example.com/blog/post", max_links=60, '
                            'include_external=False)',
                 "description": "Check up to 60 same-site links on a blog post."},
            ],
            user_metadata={
                "limitation": "Checks at most 60 links per call within about 20 seconds; the rest are reported as "
                              "not checked. Links added by JavaScript are not seen. Sites with bot protection may "
                              "answer 401/403/429/999 to automated checks although the link works in a browser; "
                              "those are flagged as possibly blocked. srcset images are not checked.",
                "best_practice": "Run it on a few key pages rather than a whole site; use include_external=False "
                                 "for a site's own broken links, then HTTP_Request_Tool on a broken URL for details.",
            },
        )

    def execute(self, url: str = "", max_links: Any = DEFAULT_LINKS, include_external: Any = True) -> Dict[str, Any]:
        url = (url or "").strip()
        if not url:
            return error_result("Give a page URL, e.g. url='https://example.com'.")
        max_links = _int(max_links, DEFAULT_LINKS, 1, MAX_LINKS)
        if isinstance(include_external, str):
            include_external = include_external.strip().lower() not in ("false", "0", "no", "off")
        elif include_external is None:
            include_external = True
        started = time.monotonic()
        deadline = started + max(0.0, min(CHECK_SECONDS, time_left(30.0) - 4.0))
        page, error = _fetch_page(url, timeout=max(2.0, min(10.0, deadline - started)))
        if error:
            return error
        assert page is not None
        soup = _soup(page.body, page.headers)
        links, skipped = _extract_links(soup, page.url)
        page_host = _host(page.url)
        https_page = urlsplit(page.url).scheme == "https"
        internal = [link for link in links if _host(link["url"]) == page_host]
        mixed = [{"url": link["url"], "element": link["element"], "line": link["line"]} for link in links
                 if https_page and link["subresource"] and link["url"].startswith("http://")]
        insecure_anchors = [link["url"] for link in links
                            if https_page and link["element"] == "a" and link["url"].startswith("http://")]
        candidates = links if include_external else internal
        to_check = candidates[:max_links]
        over_limit = candidates[max_links:]

        results: Dict[str, Dict[str, Any]] = {}
        pool = ThreadPoolExecutor(max_workers=WORKERS)
        futures = {pool.submit(contextvars.copy_context().run, _check_link, link["url"], deadline): link["url"]
                   for link in to_check}
        done, pending = wait_futures(futures, timeout=max(0.0, deadline - time.monotonic()) + 0.5)
        pool.shutdown(wait=False, cancel_futures=True)
        for future in done:
            try:
                results[futures[future]] = future.result()
            except Exception as exc:  # a bug in one check must not lose the others
                results[futures[future]] = {"state": "error", "error": f"{type(exc).__name__}: {clip(exc, 120)}"}
        for future in pending:
            results[futures[future]] = {"state": "not_checked"}

        broken: List[Dict[str, Any]] = []
        redirects: List[Dict[str, Any]] = []
        out_of_time: List[str] = []
        ok = 0
        for link in to_check:
            outcome = results.get(link["url"], {"state": "not_checked"})
            state = outcome["state"]
            if state == "not_checked":
                out_of_time.append(link["url"])
                continue
            if state == "ok":
                ok += 1
            else:
                entry = {"url": link["url"], "element": link["element"], "text": link["text"], "line": link["line"]}
                if "status" in outcome:
                    entry["status"] = outcome["status"]
                    entry["reason"] = _reason(outcome["status"])
                    if outcome["status"] in BLOCKING_STATUSES:
                        entry["note"] = "May be bot protection or rate limiting; check it in a browser."
                if "error" in outcome:
                    entry["error"] = outcome["error"]
                entry["checked_with"] = outcome.get("method")
                broken.append(entry)
            if outcome.get("redirects"):
                hops = outcome["redirects"]
                redirects.append({"url": link["url"], "final_url": outcome.get("final_url"),
                                  "first_status": hops[0]["status"], "hops": len(hops), "element": link["element"],
                                  "https_upgrade": link["url"].startswith("http://") and
                                  str(outcome.get("final_url", "")).startswith("https://")})
        checked = len(to_check) - len(out_of_time)
        result: Dict[str, Any] = {
            "page": {"url": url, "final_url": page.url, "status": page.status, "elapsed_ms": page.elapsed_ms,
                     "truncated": page.truncated},
            "counts": {
                "unique_links": len(links),
                "internal": len(internal),
                "external": len(links) - len(internal),
                "by_element": {name: sum(1 for link in links if link["element"] == name)
                               for name, _ in LINK_ATTRS if any(link["element"] == name for link in links)},
                "skipped": skipped,
                "checked": checked,
                "ok": ok,
                "broken": len(broken),
                "redirected": len(redirects),
            },
            "broken": broken,
            "redirects": redirects[:20],
            "mixed_content": mixed[:20],
        }
        if insecure_anchors:
            result["insecure_http_links"] = {"count": len(insecure_anchors), "examples": insecure_anchors[:5]}
        not_checked: Dict[str, Any] = {}
        if out_of_time:
            not_checked["time_budget"] = {"count": len(out_of_time), "examples": out_of_time[:10]}
        if over_limit:
            not_checked["over_max_links"] = {"count": len(over_limit),
                                             "examples": [link["url"] for link in over_limit[:5]]}
        if not include_external and len(links) > len(internal):
            not_checked["external_excluded"] = len(links) - len(internal)
        if not_checked:
            result["not_checked"] = not_checked
        parts = [f"Checked {checked} of {len(links)} unique links on {page.url}: {len(broken)} broken, "
                 f"{len(redirects)} redirected."]
        if mixed:
            parts.append(f"{len(mixed)} resources load over http on an https page (mixed content).")
        if out_of_time:
            parts.append(f"{len(out_of_time)} were not checked before the time budget ran out.")
        if over_limit:
            parts.append(f"{len(over_limit)} more were over max_links={max_links}.")
        result["summary"] = " ".join(parts)
        result["source"] = page.url
        return _shrink_to_fit(result, protect=("summary", "counts", "page"))


# --------------------------------------------------------------------------- #
# Page_Metadata_Tool
# --------------------------------------------------------------------------- #
JSONLD_BYTES = 200_000


def _meta_content(soup: BeautifulSoup, **attrs: Any) -> Optional[str]:
    tag = soup.find("meta", attrs={key: re.compile(rf"^{re.escape(value)}$", re.I) for key, value in attrs.items()})
    if isinstance(tag, Tag) and tag.get("content") is not None:
        return str(tag.get("content")).strip()
    return None


def _prefixed_meta(soup: BeautifulSoup, prefix: str) -> Tuple[Dict[str, Any], int]:
    values: Dict[str, Any] = {}
    count = 0
    for tag in soup.find_all("meta"):
        key = str(tag.get("property") or tag.get("name") or "").strip().lower()
        if not key.startswith(prefix) or tag.get("content") is None:
            continue
        count += 1
        content = clip(str(tag.get("content")).strip(), 300)
        if key in values:
            existing = values[key]
            values[key] = (existing if isinstance(existing, list) else [existing]) + [content]
            values[key] = values[key][:5]
        elif len(values) < 30:
            values[key] = content
    return values, count


def _jsonld_types(value: Any, out: List[str], depth: int = 0) -> None:
    if depth > 8 or len(out) >= 40:
        return
    if isinstance(value, dict):
        kind = value.get("@type")
        for item in kind if isinstance(kind, list) else [kind]:
            if isinstance(item, str) and item not in out:
                out.append(item)
        for key, item in value.items():
            if isinstance(item, (dict, list)) and key != "@context":
                _jsonld_types(item, out, depth + 1)
    elif isinstance(value, list):
        for item in value[:200]:
            _jsonld_types(item, out, depth + 1)


def _jsonld_blocks(soup: BeautifulSoup) -> List[Dict[str, Any]]:
    blocks: List[Dict[str, Any]] = []
    scripts = [s for s in soup.find_all("script")
               if str(s.get("type") or "").split(";", 1)[0].strip().lower() == "application/ld+json"]
    for script in scripts[:10]:
        raw = (script.string if script.string is not None else script.get_text()) or ""
        if len(raw) > JSONLD_BYTES:
            blocks.append({"valid": False, "error": f"Block larger than {JSONLD_BYTES // 1000} kB; not parsed."})
            continue
        raw = re.sub(r"^\s*(<!--|//\s*<!\[CDATA\[|<!\[CDATA\[)", "", raw)
        raw = re.sub(r"(-->|//\s*\]\]>|\]\]>)\s*$", "", raw)
        try:
            value = json.loads(raw, strict=False)
        except ValueError as exc:
            blocks.append({"valid": False, "error": clip(f"Invalid JSON: {exc}", 160)})
            continue
        types: List[str] = []
        _jsonld_types(value, types)
        block: Dict[str, Any] = {"valid": True, "types": types}
        first = value[0] if isinstance(value, list) and value else value
        if isinstance(first, dict):
            for key in ("name", "headline"):
                if isinstance(first.get(key), str):
                    block[key] = clip(first[key], 120)
            if isinstance(first.get("@context"), str):
                block["context"] = clip(first["@context"], 80)
        blocks.append(block)
    if len(scripts) > 10:
        blocks.append({"note": f"{len(scripts) - 10} more JSON-LD blocks not parsed."})
    return blocks


def _check(check_id: str, ok: bool, message: str, fix: str = "", level: str = "warn") -> Dict[str, Any]:
    entry: Dict[str, Any] = {"check": check_id, "status": "pass" if ok else level, "detail": message}
    if not ok and fix:
        entry["fix"] = fix
    return entry


def _zoom_blocked(viewport: Optional[str]) -> Optional[str]:
    text = (viewport or "").replace(" ", "").lower()
    if re.search(r"user-scalable=(no|0)\b", text):
        return "The viewport disables zooming (user-scalable=no)."
    match = re.search(r"maximum-scale=(\d*\.?\d+)", text)
    if match and float(match.group(1)) < 2:
        return f"The viewport limits zoom to maximum-scale={match.group(1)}."
    return None


def _same_page(a: str, b: str) -> bool:
    def norm(url: str) -> str:
        parts = urlsplit(url)
        return f"{_host(url)}{parts.path.rstrip('/') or '/'}?{parts.query}"
    return norm(a) == norm(b)


class Page_Metadata_Tool(BaseTool):
    tool_category = "Web"
    load_with_all = False

    def __init__(self) -> None:
        super().__init__(
            tool_name="Page_Metadata_Tool",
            tool_description="Fetches a public HTML page and extracts its SEO, social and accessibility metadata: "
                             "title and meta description (with lengths), canonical, robots meta and X-Robots-Tag, "
                             "lang, viewport, charset, OpenGraph and Twitter card tags, JSON-LD types, hreflang, "
                             "favicon/manifest, h1-h3 outline, images without alt, word and link counts, plus checks "
                             "with fixes. To read the page's text use URL_Text_Extractor_Tool; to check its links "
                             "use Link_Checker_Tool.",
            tool_version="1.0.0",
            input_types={
                "url": "str - The public page URL, e.g. 'https://www.python.org/about/'.",
            },
            output_type="dict - {'final_url', 'status', 'title': {'text', 'length'}, 'meta_description', "
                        "'canonical', 'robots', 'lang', 'viewport', 'charset', 'open_graph', 'twitter', 'json_ld', "
                        "'hreflang', 'icons', 'headings', 'images', 'word_count', 'links', 'checks': [{'check', "
                        "'status', 'detail', 'fix'?}], 'summary'}; {'error': ...} on failure.",
            demo_commands=[
                {"command": 'execution = tool.execute(url="https://www.python.org/about/")',
                 "description": "Audit the title, description, social tags and headings of a page."},
                {"command": 'execution = tool.execute(url="https://example.com/blog/my-post")',
                 "description": "Check a blog post's OpenGraph image, JSON-LD Article data and canonical URL."},
            ],
            user_metadata={
                "limitation": "Reads the HTML as served (no JavaScript), so tags that a single-page app adds in "
                              "the browser are missing. Length checks are common guidelines, not search-engine "
                              "rules. JSON-LD is parsed and its @type values listed, not validated against "
                              "schema.org. Pages over 1.5 MB are cut.",
                "best_practice": "Use it to audit one page's search and sharing metadata; follow the 'fix' of each "
                                 "non-passing check. Pair with Link_Checker_Tool for broken links and "
                                 "HTTP_Request_Tool for headers and caching; to read the text use "
                                 "URL_Text_Extractor_Tool.",
            },
        )

    def execute(self, url: str = "") -> Dict[str, Any]:
        url = (url or "").strip()
        if not url:
            return error_result("Give a page URL, e.g. url='https://example.com'.")
        page, error = _fetch_page(url, timeout=max(2.0, min(15.0, time_left(20.0) - 4.0)))
        if error:
            return error
        assert page is not None
        soup = _soup(page.body, page.headers)
        final_url = page.url
        base = _base_url(soup, final_url)

        titles = soup.find_all("title")
        title = _text(titles[0], 300) if titles else ""
        description = _meta_content(soup, name="description")
        canonicals = [urljoin(base, str(tag.get("href")).strip()) for tag in soup.find_all("link", href=True)
                      if "canonical" in _rel(tag)]
        robots: Dict[str, str] = {}
        for name in ("robots", "googlebot", "bingbot"):
            value = _meta_content(soup, name=name)
            if value is not None:
                robots[name] = value
        x_robots = page.headers.get("x-robots-tag")
        html_tag = soup.find("html")
        lang = str(html_tag.get("lang") or "").strip() if isinstance(html_tag, Tag) else ""
        viewport = _meta_content(soup, name="viewport")
        charset_tag = soup.find("meta", charset=True)
        if isinstance(charset_tag, Tag):
            charset = {"value": str(charset_tag.get("charset")), "source": "meta charset"}
        elif (equiv := _meta_content(soup, **{"http-equiv": "content-type"})) and "charset=" in equiv.lower():
            charset = {"value": equiv.lower().split("charset=", 1)[1].strip(), "source": "meta http-equiv"}
        elif _charset(page.headers):
            charset = {"value": _charset(page.headers), "source": "Content-Type header"}
        else:
            charset = {"value": None, "source": "not declared"}
        open_graph, og_count = _prefixed_meta(soup, "og:")
        twitter, _ = _prefixed_meta(soup, "twitter:")
        json_ld = _jsonld_blocks(soup)
        hreflang = [{"lang": str(tag.get("hreflang")), "href": urljoin(base, str(tag.get("href")).strip())}
                    for tag in soup.find_all("link", href=True, hreflang=True) if "alternate" in _rel(tag)]
        icons = [{"rel": " ".join(_rel(tag)), "href": urljoin(base, str(tag.get("href")).strip()),
                  **({"sizes": str(tag.get("sizes"))} if tag.get("sizes") else {})}
                 for tag in soup.find_all("link", href=True) if any("icon" in r for r in _rel(tag))][:8]
        manifest = next((urljoin(base, str(tag.get("href")).strip()) for tag in soup.find_all("link", href=True)
                         if "manifest" in _rel(tag)), None)

        heading_counts = {f"h{level}": len(soup.find_all(f"h{level}")) for level in range(1, 7)}
        outline = [{"level": int(tag.name[1]), "text": _text(tag, 120)}
                   for tag in soup.find_all(["h1", "h2", "h3"])[:40]]
        levels = [int(tag.name[1]) for tag in soup.find_all(["h1", "h2", "h3", "h4", "h5", "h6"])]
        skipped_levels = sorted({f"h{a} → h{b}" for a, b in zip(levels, levels[1:], strict=False) if b > a + 1})

        images = soup.find_all("img")
        no_alt = [img for img in images if not img.has_attr("alt")]
        empty_alt = sum(1 for img in images if img.has_attr("alt") and not str(img.get("alt")).strip())

        page_host = _host(final_url)
        internal = external = nofollow = 0
        for tag in soup.find_all("a", href=True):
            absolute, _ = _resolve_link(str(tag.get("href")), base)
            if absolute is None:
                continue
            if _host(absolute) == page_host:
                internal += 1
            else:
                external += 1
            if "nofollow" in _rel(tag):
                nofollow += 1

        body = soup.body or soup
        for tag in body(INVISIBLE_TAGS):
            tag.decompose()
        word_count = len(re.findall(r"\w+(?:['’-]\w+)*", body.get_text(" ", strip=True)))

        robots_text = " ".join(list(robots.values()) + [x_robots or ""]).lower()
        noindex = "noindex" in robots_text or re.search(r"(^|[\s,:])none($|[\s,])", robots_text) is not None
        h1 = heading_counts["h1"]
        title_len = len(title)
        desc_len = len(description or "")
        zoom_problem = _zoom_blocked(viewport)
        checks = [
            _check("status", page.status == 200, f"HTTP {page.status} {_reason(page.status)}.",
                   "Serve indexable pages with 200; redirected or error pages are dropped from search."),
            _check("title", bool(title), "Title present." if title else "No <title>.",
                   "Add a unique <title> of 30-60 characters that names the page's topic.", level="fail"),
            _check("title_length", not title or 30 <= title_len <= 60,
                   f"Title is {title_len} characters (guideline 30-60).",
                   "Shorten the title to about 60 characters so it is not cut in results."
                   if title_len > 60 else "Lengthen the title to 30-60 characters with descriptive keywords."),
            _check("single_title", len(titles) <= 1, f"{len(titles)} <title> elements.",
                   "Keep exactly one <title> in <head>."),
            _check("meta_description", bool(description), "Meta description present." if description else
                   "No meta description.", "Add <meta name=\"description\" content=\"...\"> with a 70-160 "
                   "character summary of the page.", level="fail"),
            _check("description_length", not description or 70 <= desc_len <= 160,
                   f"Description is {desc_len} characters (guideline 70-160).",
                   "Trim the description to about 160 characters." if desc_len > 160 else
                   "Expand the description to 70-160 characters."),
            _check("h1", h1 == 1, f"{h1} <h1> element(s).",
                   "Add one <h1> that states the page's main topic." if h1 == 0 else
                   "Use a single <h1> and turn the others into <h2>.", level="fail" if h1 == 0 else "warn"),
            _check("canonical", len(canonicals) == 1, f"{len(canonicals)} canonical link(s).",
                   "Add <link rel=\"canonical\" href=\"<preferred URL>\"> to consolidate duplicate URLs."
                   if not canonicals else "Keep a single rel=canonical; several are ignored by search engines."),
            _check("indexable", not noindex, "noindex is set (meta robots or X-Robots-Tag)." if noindex else
                   "No noindex directive.", "Remove noindex from the robots meta tag / X-Robots-Tag header if "
                   "this page should appear in search results."),
            _check("og_image", "og:image" in open_graph, "og:image present." if "og:image" in open_graph else
                   "No og:image.", "Add <meta property=\"og:image\" content=\"https://.../1200x630.png\"> so "
                   "shared links show a preview image."),
            _check("lang", bool(lang), f"<html lang=\"{lang}\">." if lang else "No lang attribute on <html>.",
                   "Add <html lang=\"en\"> (or the page's language) for screen readers and search engines."),
            _check("viewport", bool(viewport), "Viewport meta present." if viewport else "No viewport meta.",
                   "Add <meta name=\"viewport\" content=\"width=device-width, initial-scale=1\"> for mobile."),
            _check("zoom_allowed", zoom_problem is None,
                   zoom_problem or ("Viewport allows zooming." if viewport else "No viewport to check."),
                   "Remove user-scalable=no and any maximum-scale below 2 so people can zoom (WCAG 1.4.4)."),
            _check("image_alt", not no_alt, f"{len(no_alt)} of {len(images)} images have no alt attribute.",
                   "Add alt text describing each image, or alt=\"\" for purely decorative ones."),
        ]
        if canonicals and len(canonicals) == 1 and not _same_page(canonicals[0], final_url):
            checks.append({"check": "canonical_target", "status": "info",
                           "detail": f"The canonical points to another URL: {canonicals[0]}."})
        if any(not block.get("valid", True) for block in json_ld):
            checks.append(_check("json_ld_valid", False, "A JSON-LD block does not parse.",
                                 "Fix the JSON syntax in <script type=\"application/ld+json\"> (validate it with "
                                 "a JSON linter or Google's Rich Results Test)."))
        if skipped_levels:
            checks.append({"check": "heading_order", "status": "info",
                           "detail": f"Heading levels skip: {', '.join(skipped_levels[:5])}."})

        problems = [c for c in checks if c["status"] in ("warn", "fail")]
        result: Dict[str, Any] = {
            "url": url,
            "final_url": final_url,
            "status": page.status,
            "title": {"text": title or None, "length": title_len},
            "meta_description": {"text": clip(description, 400) if description else None, "length": desc_len},
            "canonical": canonicals[0] if len(canonicals) == 1 else (canonicals[:3] or None),
            "robots": {"meta": robots or None, "x_robots_tag": x_robots, "noindex": noindex},
            "lang": lang or None,
            "viewport": viewport,
            "charset": charset,
            "open_graph": open_graph,
            "twitter": twitter,
            "json_ld": json_ld,
            "hreflang": hreflang[:20],
            "icons": {"icons": icons, "manifest": manifest},
            "headings": {"counts": heading_counts, "outline": outline},
            "images": {"total": len(images), "missing_alt": len(no_alt), "empty_alt_decorative": empty_alt,
                       "missing_alt_examples": [clip(urljoin(base, str(img.get("src") or "")), 160)
                                                for img in no_alt[:5]]},
            "word_count": word_count,
            "links": {"internal": internal, "external": external, "nofollow": nofollow},
            "checks": checks,
            "summary": (f"{len(problems)} of {len(checks)} checks need attention"
                        + (": " + ", ".join(c["check"] for c in problems) if problems else "") + "."),
            "note": "To read the page's text use URL_Text_Extractor_Tool.",
            "source": final_url,
        }
        if og_count == 0:
            result["open_graph"] = {}
        if page.truncated:
            result["truncated_page"] = f"Only the first {PAGE_BYTES // 1_000_000} MB of the page was read."
        return _shrink_to_fit(result, protect=("summary", "checks", "title", "meta_description"))
