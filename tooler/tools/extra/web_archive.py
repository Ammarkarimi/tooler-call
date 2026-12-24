"""Web archive and crawl metadata: Wayback Machine captures, robots.txt and sitemaps, RSS/Atom feeds.

* Wayback_Machine_Tool asks the Internet Archive (no key): the availability API for the capture closest to a date and
  the CDX API for capture lists. The CDX server is slow for big sites, so a list reads at most 2,000 captures and
  the per-year counts cover only those (the result says when it is partial).
* Robots_Sitemap_Tool fetches a site's robots.txt and sitemaps (user-supplied hosts, through ``fetch_public_url``)
  and evaluates rules as Google does (RFC 9309: most specific user-agent group, longest match, Allow wins ties).
* RSS_Feed_Reader_Tool reads RSS 2.0, RSS 1.0 (RDF), Atom and JSON Feed, discovering the feed from an HTML page.

XML is parsed with xml.etree only after refusing any DOCTYPE (so no ENTITY declarations: billion-laughs guard);
gzip bodies are decompressed with a size cap.
"""

from __future__ import annotations

import email.utils
import json
import re
import time
import warnings
import xml.etree.ElementTree as ET
import zlib
from collections import Counter
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import urljoin, urlsplit

from bs4 import BeautifulSoup

from ..base import BaseTool, time_left
from ._common import ToolError, clip, error_result, fetch_public_url, http_get

AVAILABILITY_API = "https://archive.org/wayback/available"
CDX_API = "https://web.archive.org/cdx/search/cdx"
WAYBACK = "https://web.archive.org/web"
SAMPLE_CAP = 2000
BUDGET = 22.0
MAX_XML_BYTES = 20_000_000
TIP = "To read a snapshot's text, pass its snapshot_url to URL_Text_Extractor_Tool."
AI_BOTS = ["GPTBot", "ChatGPT-User", "OAI-SearchBot", "ClaudeBot", "anthropic-ai", "Google-Extended", "CCBot",
           "PerplexityBot", "Bytespider", "Applebot-Extended"]
ATOM = "http://www.w3.org/2005/Atom"
DC = "http://purl.org/dc/elements/1.1/"
CONTENT = "http://purl.org/rss/1.0/modules/content/"
RSS1 = "http://purl.org/rss/1.0/"
RDF = "http://www.w3.org/1999/02/22-rdf-syntax-ns#"
FEED_TYPES = ("application/rss+xml", "application/atom+xml", "application/rdf+xml", "application/feed+json")


# --------------------------------------------------------------------------- #
# Small shared helpers
# --------------------------------------------------------------------------- #
def _as_int(value: Any, default: int, low: int, high: int) -> int:
    try:
        if isinstance(value, str):
            match = re.search(r"-?\d+", value)
            value = int(match.group()) if match else default
        number = default if value is None else int(value)
    except (TypeError, ValueError):
        number = default
    return max(low, min(number, high))


def _as_bool(value: Any, default: bool = False) -> bool:
    if isinstance(value, bool):
        return value
    if value is None or value == "":
        return default
    text = str(value).strip().lower()
    if text in ("1", "true", "yes", "y", "on"):
        return True
    if text in ("0", "false", "no", "n", "off", "none"):
        return False
    return default


def _as_list(value: Any, max_items: int) -> List[str]:
    if value is None or value == "":
        return []
    if isinstance(value, str):
        text = value.strip()
        if text.startswith("["):
            try:
                value = json.loads(text)
            except ValueError:
                value = text.strip("[]")
        if isinstance(value, str):
            value = re.split(r"[,\n]", value)
    if not isinstance(value, (list, tuple, set)):
        value = [value]
    out: List[str] = []
    for item in value:
        item = str(item).strip().strip("'\"").strip()
        if item and item not in out:
            out.append(item)
    return out[:max_items]


def _fit(result: Dict[str, Any], key: str, max_chars: int = 8000) -> Dict[str, Any]:
    """Drop entries from the end of ``result[key]`` until the JSON fits in ``max_chars``."""
    items = result.get(key)
    if not isinstance(items, list) or not items:
        return result
    dropped = 0
    while items:
        size = len(json.dumps(result, ensure_ascii=False, default=str))
        if size <= max_chars:
            break
        per_item = max(1, size // max(1, len(items) + 4))
        cut = max(1, min(len(items), (size - max_chars) // per_item))
        del items[-cut:]
        dropped += cut
    if dropped:
        result["note"] = (result.get("note", "") + f" {dropped} more {key} were left out to keep the result short.").strip()
    return result


def _budget(started: float) -> float:
    return min(time_left(BUDGET), BUDGET - (time.monotonic() - started))


def _iso(dt: Optional[datetime]) -> Optional[str]:
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ") if dt else None


_ISO_RE = re.compile(r"^(\d{4})-?(\d{2})-?(\d{2})(?:[T\s]+(\d{1,2}):?(\d{2})(?::?(\d{2})(?:[.,](\d+))?)?)?\s*"
                     r"(Z|UTC|GMT|[+-]\d{2}(?::?\d{2})?)?$", re.I)


def _parse_date(value: Any) -> Optional[datetime]:
    """RFC 822 and ISO 8601 dates (and 'YYYY' / 'YYYY-MM') as aware UTC datetimes; None if unreadable."""
    text = str(value or "").strip()
    if not text or len(text) > 80:
        return None
    try:
        partial = re.fullmatch(r"(\d{4})(?:-(\d{1,2}))?", text)
        if partial:
            return datetime(int(partial.group(1)), int(partial.group(2) or 1), 1, tzinfo=timezone.utc)
        match = _ISO_RE.match(text)
        if match:
            y, mo, d, h, mi, s, frac, tz = match.groups()
            dt = datetime(int(y), int(mo), int(d), int(h or 0), int(mi or 0), int(s or 0),
                          int((frac or "0")[:6].ljust(6, "0")))
            offset = timezone.utc
            if tz and tz.upper() not in ("Z", "UTC", "GMT"):
                digits = tz[1:].replace(":", "")
                delta = timedelta(hours=int(digits[:2]), minutes=int(digits[2:4] or 0))
                offset = timezone(delta if tz[0] == "+" else -delta)
            return dt.replace(tzinfo=offset).astimezone(timezone.utc)
        dt = email.utils.parsedate_to_datetime(text)
    except (TypeError, ValueError, IndexError, OverflowError):
        return None
    if dt is None:
        return None
    return (dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)).astimezone(timezone.utc)


def _html_text(markup: Any, limit: int) -> str:
    text = str(markup or "")
    if "<" in text or "&" in text:
        with warnings.catch_warnings():
            warnings.simplefilter("ignore")
            text = BeautifulSoup(text[:300_000], "html.parser").get_text(" ")
    return clip(re.sub(r"\s+", " ", text).strip(), limit)


def _check_prolog(text: str) -> None:
    """Refuse a DOCTYPE (the only place ENTITY declarations can live) before the root element."""
    i, n = 0, len(text)
    while i < n:
        while i < n and text[i] in " \t\r\n\ufeff":
            i += 1
        if text.startswith("<?", i):
            end = text.find("?>", i + 2)
        elif text.startswith("<!--", i):
            end = text.find("-->", i + 4)
        elif text.startswith("<!", i):
            raise ToolError("The document declares a DOCTYPE or entities, which are refused for safety.")
        else:
            return
        if end < 0:
            return
        i = end + 2 if text.startswith("<?", i) else end + 3


def _strip_encoding(text: str) -> str:
    head, rest = text[:300], text[300:]
    return re.sub(r"^(\s*<\?xml[^>]*?)\s+encoding\s*=\s*[\"'][^\"']*[\"']", r"\1", head, count=1) + rest


def _parse_xml(text: str) -> ET.Element:
    _check_prolog(text)
    try:
        return ET.fromstring(_strip_encoding(text.lstrip("\ufeff")))
    except ET.ParseError as exc:
        raise ToolError(f"The document is not well-formed XML ({exc}).") from None


def _decode(body: bytes, content_type: str = "") -> str:
    if body.startswith(b"\xef\xbb\xbf"):
        return body[3:].decode("utf-8", "replace")
    if body.startswith((b"\xff\xfe", b"\xfe\xff")):
        return body.decode("utf-16", "replace")
    match = re.match(rb"\s*<\?xml[^>]{0,200}?encoding=[\"']([A-Za-z0-9._-]{1,40})[\"']", body[:300])
    encoding = match.group(1).decode() if match else None
    if not encoding and "charset=" in content_type:
        encoding = content_type.split("charset=", 1)[1].split(";", 1)[0].strip().strip("\"'")
    try:
        return body.decode(encoding or "utf-8", "replace")
    except LookupError:
        return body.decode("utf-8", "replace")


def _gunzip(body: bytes) -> Tuple[bytes, bool]:
    """``body`` decompressed if it is gzip (capped at MAX_XML_BYTES), and whether it was cut short."""
    if not body.startswith(b"\x1f\x8b"):
        return body, False
    inflater = zlib.decompressobj(16 + zlib.MAX_WBITS)
    try:
        out = inflater.decompress(body, MAX_XML_BYTES)
    except zlib.error:
        raise ToolError("The gzip file is corrupt.") from None
    return out, not inflater.eof


def _local(tag: Any) -> str:
    return tag.rsplit("}", 1)[-1] if isinstance(tag, str) else ""


def _ns(tag: Any) -> str:
    return tag[1:].split("}", 1)[0] if isinstance(tag, str) and tag.startswith("{") else ""


def _kids(el: Optional[ET.Element], name: str, ns: Optional[str] = None) -> List[ET.Element]:
    if el is None:
        return []
    return [c for c in el if _local(c.tag) == name and (ns is None or _ns(c.tag) == ns)]


def _ftext(el: Optional[ET.Element], name: str, ns: Optional[str] = None) -> str:
    found = _kids(el, name, ns)
    return "".join(found[0].itertext()).strip() if found else ""


def _origin(url: str) -> str:
    parts = urlsplit(url if "://" in url else "https://" + url)
    if parts.scheme not in ("http", "https") or not parts.netloc:
        raise ToolError(f"{url!r} is not an http(s) URL or domain.")
    return f"{parts.scheme}://{parts.netloc}"


# --------------------------------------------------------------------------- #
# Wayback Machine
# --------------------------------------------------------------------------- #
COLLAPSE = {"none": None, "digest": "digest", "yearly": "timestamp:4", "monthly": "timestamp:6",
            "daily": "timestamp:8", "urlkey": "urlkey"}
COLLAPSE_ALIASES = {"no": "none", "false": "none", "off": "none", "changes": "digest", "year": "yearly",
                    "month": "monthly", "day": "daily", "unique": "urlkey", "urls": "urlkey", "unique_urls": "urlkey"}
MATCH_TYPES = {"exact": "exact", "url": "exact", "prefix": "prefix", "path": "prefix", "host": "host",
               "domain": "domain", "subdomains": "domain"}


def _wayback_ts(value: Any, what: str) -> str:
    """'2015', '2015-06-01', '2015/6/1 12:00', '20150601' -> up to 14 digits ('' when empty)."""
    text = str(int(value) if isinstance(value, (int, float)) else (value or "")).strip()
    if not text:
        return ""
    parts = re.findall(r"\d+", text[:40])
    if not parts or (len(parts) > 1 and len(parts[0]) != 4):
        raise ToolError(f"Could not read {what}={text!r}; use YYYYMMDD, YYYY-MM-DD or YYYY.")
    digits = (parts[0] + "".join(p.zfill(2)[:2] for p in parts[1:6]))[:14]
    year = int(digits[:4])
    if len(digits) < 4 or not 1990 <= year <= datetime.now(timezone.utc).year + 1 or \
            (len(digits) >= 6 and not 1 <= int(digits[4:6]) <= 12):
        raise ToolError(f"Could not read {what}={text!r}; use YYYYMMDD, YYYY-MM-DD or YYYY.")
    return digits


def _ts_dt(ts: str) -> Optional[datetime]:
    padded = (ts + "19700101000000"[len(ts):])[:14]
    try:
        return datetime.strptime(padded, "%Y%m%d%H%M%S").replace(tzinfo=timezone.utc)
    except ValueError:
        return None


def _snapshot(row: Dict[str, str], with_original: bool = True) -> Dict[str, Any]:
    ts, original = row.get("timestamp", ""), row.get("original", "")
    item: Dict[str, Any] = {"timestamp": _iso(_ts_dt(ts)) or ts}
    if with_original:
        item["original"] = original
    if row.get("statuscode") not in (None, "", "-"):
        item["status"] = row["statuscode"]
    if row.get("mimetype") not in (None, "", "-", "text/html"):
        item["mimetype"] = row["mimetype"]
    item["snapshot_url"] = f"{WAYBACK}/{ts}/{original}"
    return item


def _cdx(params: Dict[str, str], timeout: float) -> List[Dict[str, str]]:
    text = http_get(CDX_API, params=params, as_json=False, cache_ttl=1800, timeout=timeout)
    if not text.strip():
        return []
    try:
        data = json.loads(text)
    except ValueError:
        raise ToolError("The Wayback CDX server did not return JSON.") from None
    if not isinstance(data, list) or not data:
        return []
    header = data[0] if data and isinstance(data[0], list) and "timestamp" in data[0] else params["fl"].split(",")
    rows = data[1:] if data[0] == header else data
    return [dict(zip(header, row, strict=False)) for row in rows if isinstance(row, list)]


def _friendly(message: str, closest: bool = False) -> str:
    if "in time" in message or "Could not reach" in message or "timeout" in message:
        if closest:
            return "The Wayback Machine did not answer in time (it is often overloaded). Try again in a minute."
        return ("The Wayback Machine did not answer in time (its CDX server is slow for big sites). Narrow the "
                "query with from_date/to_date or match_type='exact', lower the limit, or use action='closest'.")
    if "(403)" in message:
        return message + " The site may be excluded from the Wayback Machine."
    return message


class Wayback_Machine_Tool(BaseTool):
    tool_category = "Web"
    load_with_all = False

    def __init__(self) -> None:
        super().__init__(
            tool_name="Wayback_Machine_Tool",
            tool_description="Finds archived copies of a web page in the Internet Archive's Wayback Machine: the "
                             "capture closest to a date (action='closest'), or a capture history (action="
                             "'snapshots') with first and last capture, captures per year and snapshot URLs, for "
                             "one URL or everything under a prefix, host or domain. It returns links, not page text: "
                             "pass a snapshot_url to URL_Text_Extractor_Tool to read it.",
            tool_version="1.0.0",
            input_types={
                "url": "str - The page or site, e.g. 'example.com/about' (a web.archive.org/web/... link also works).",
                "action": "str - 'closest' (one capture near `timestamp`), 'snapshots' (capture list and stats) or "
                          "'auto' (default: closest when a timestamp is given, else snapshots).",
                "timestamp": "str - Target date for 'closest', e.g. '2015', '2015-06-01' or '20150601'.",
                "from_date": "str - Earliest capture date for 'snapshots' (YYYY, YYYY-MM-DD).",
                "to_date": "str - Latest capture date for 'snapshots'.",
                "match_type": "str - 'exact' (default), 'prefix' (all URLs starting with url), 'host' or 'domain' "
                              "(host and subdomains).",
                "limit": "int - Snapshots to list (default 10, at most 50).",
                "collapse": "str - 'digest' (default: skip unchanged copies), 'none', 'yearly', 'monthly', 'daily', "
                            "or 'urlkey' (one row per distinct URL; useful with prefix/domain).",
                "status": "str - Only captures with this HTTP status (default '200'; '3xx' or 'any' also work).",
                "order": "str - 'oldest' (default) or 'newest' first.",
            },
            output_type="dict - closest: {'available', 'snapshot': {'timestamp', 'status', 'snapshot_url', 'raw_url'}, "
                        "...}; snapshots: {'first_capture', 'last_capture', 'captures_per_year', 'snapshots': [...], "
                        "'complete', ...}; {'error': ...} on failure.",
            demo_commands=[
                {"command": 'execution = tool.execute(url="nytimes.com", timestamp="2001-09-11")',
                 "description": "The capture of the New York Times front page closest to 11 September 2001."},
                {"command": 'execution = tool.execute(url="example.com", action="snapshots", collapse="yearly")',
                 "description": "Capture history of example.com: first/last capture and one snapshot per year."},
                {"command": 'execution = tool.execute(url="example.com/blog/", match_type="prefix", '
                            'collapse="urlkey", limit=30)',
                 "description": "Distinct archived URLs under example.com/blog/."},
            ],
            user_metadata={
                "limitation": "Lists read at most 2,000 captures, so per-year counts for heavily archived sites are "
                              "partial ('complete': false). With prefix/host/domain the rows are ordered by URL, not "
                              "time. The CDX server can be slow or time out. Some sites are excluded from the archive.",
                "best_practice": "Use action='closest' with a timestamp for 'what did this page say in 2015'; then "
                                 "read the snapshot_url (or raw_url, without the Wayback banner) with "
                                 "URL_Text_Extractor_Tool. Narrow lists with from_date/to_date.",
            },
        )

    def execute(self, url: str = "", action: str = "auto", timestamp: str = "", from_date: str = "",
                to_date: str = "", match_type: str = "exact", limit: int = 10, collapse: str = "digest",
                status: str = "200", order: str = "oldest") -> Dict[str, Any]:
        started = time.monotonic()
        target = str(url or "").strip()
        if not target:
            return error_result("Give a URL or domain, e.g. url='example.com'.")
        if len(target) > 2000 or re.search(r"\s", target):
            return error_result("The URL must be a single address of at most 2,000 characters.")
        try:
            match_key = MATCH_TYPES.get(str(match_type or "exact").strip().lower())
            if not match_key:
                raise ToolError("match_type must be one of exact, prefix, host, domain.")
            wayback = re.match(r"^(?:https?://)?(?:web\.)?archive\.org/web/(\d{1,14})[a-z_]*/(.+)$", target, re.I)
            if wayback:
                target = wayback.group(2)
                timestamp = timestamp or wayback.group(1)
            if target.startswith("*."):
                target, match_key = target[2:], "domain"
            if target.endswith("*"):
                target = target.rstrip("*")
                match_key = "prefix" if match_key == "exact" else match_key
            if match_key in ("host", "domain"):
                target = urlsplit(target if "://" in target else "http://" + target).hostname or target
            ts = _wayback_ts(timestamp, "timestamp")
            from_ts, to_ts = _wayback_ts(from_date, "from_date"), _wayback_ts(to_date, "to_date")
            status_text = str(status if status not in (None, "") else "200").strip().lower()
            if status_text in ("any", "all", "none", "*"):
                status_filter = None
            elif re.fullmatch(r"[1-5]\d\d", status_text):
                status_filter = f"statuscode:{status_text}"
            elif re.fullmatch(r"[1-5]xx", status_text):
                status_filter = f"statuscode:{status_text[0]}.."
            else:
                raise ToolError("status must be a code like '200', a class like '3xx', or 'any'.")
            collapse_text = str(collapse or "digest").strip().lower()
            collapse_key = COLLAPSE_ALIASES.get(collapse_text, collapse_text)
            if collapse_key not in COLLAPSE:
                raise ToolError("collapse must be one of " + ", ".join(COLLAPSE) + ".")
        except ToolError as exc:
            return error_result(str(exc))
        action = str(action or "auto").strip().lower()
        if action in ("auto", ""):
            action = "closest" if ts and not (from_ts or to_ts) and match_key == "exact" else "snapshots"
        if action in ("list", "history", "cdx", "captures"):
            action = "snapshots"
        if action not in ("closest", "snapshots"):
            return error_result("action must be 'closest', 'snapshots' or 'auto'.")
        if action == "closest":
            return self._closest(target, ts, status_filter, started)
        newest = str(order or "").strip().lower() in ("newest", "latest", "desc", "recent")
        return self._snapshots(target, match_key, from_ts, to_ts, _as_int(limit, 10, 1, 50), collapse_key,
                               status_filter, status_text, newest, started)

    def _closest(self, target: str, ts: str, status_filter: Optional[str], started: float) -> Dict[str, Any]:
        params = {"url": target}
        if ts:  # a full 14-digit stamp: the API answers partial ones ('201006') less reliably
            params["timestamp"] = ts + "00000101000000"[len(ts):]
        found: Optional[Dict[str, str]] = None
        problem = ""
        try:
            # Not cached: the API answers 200 with {"error": {"code": "timeout"}} when its index is slow, and a
            # cached copy of that would hide the capture for the cache's lifetime. Retry once on that answer.
            data = http_get(AVAILABILITY_API, params=params, cache_ttl=0, timeout=10)
            if isinstance((data or {}).get("error"), dict) and _budget(started) > 14:
                data = http_get(AVAILABILITY_API, params=params, cache_ttl=0, timeout=10)
            closest = ((data or {}).get("archived_snapshots") or {}).get("closest") or {}
            if closest.get("timestamp") and closest.get("url") and closest.get("available", True):
                original = re.sub(r"^https?://web\.archive\.org/web/\d+[a-z_]*/", "", closest["url"])
                found = {"timestamp": closest["timestamp"], "original": original,
                         "statuscode": str(closest.get("status", ""))}
            elif isinstance((data or {}).get("error"), dict):  # e.g. {"code": "timeout", ...} from its index
                problem = f"The availability API reported: {data['error'].get('message') or data['error']}"
        except ToolError as exc:
            problem = str(exc)
        if found is None and _budget(started) > 7:  # the availability API misses some captures; ask CDX
            base = {"url": target, "output": "json", "fl": "timestamp,original,statuscode,mimetype"}
            if status_filter:
                base["filter"] = status_filter
            queries = [dict(base, to=ts, limit="-1", fastLatest="true"), dict(base, **{"from": ts, "limit": "1"})] \
                if ts else [dict(base, limit="-1", fastLatest="true")]
            candidates = []
            for query in queries:
                if _budget(started) < 4:
                    break
                try:
                    candidates += _cdx(query, timeout=min(8.0, _budget(started) - 2))
                except ToolError as exc:
                    problem = problem or str(exc)
            reference = (_ts_dt(ts) if ts else None) or datetime.now(timezone.utc)
            if candidates:
                found = min(candidates, key=lambda r: abs(
                    ((_ts_dt(r.get("timestamp", "")) or reference) - reference).total_seconds()))
        result: Dict[str, Any] = {"url": target, "requested": _iso(_ts_dt(ts)) if ts else "latest"}
        if found is None:
            if problem:
                return error_result(_friendly(problem, closest=True), url=target)
            result.update(available=False, note="No capture was found. The page may never have been archived; try "
                                                "action='snapshots' with match_type='prefix', or status='any'.")
            return result
        snap = _snapshot(found)
        snap["raw_url"] = f"{WAYBACK}/{found['timestamp']}id_/{found['original']}"
        result.update(available=True, snapshot=snap)
        when, wanted = _ts_dt(found["timestamp"]), _ts_dt(ts) if ts else None
        if when and wanted:
            result["difference_days"] = round(abs((when - wanted).total_seconds()) / 86400, 1)
        result.update(tip=TIP + " raw_url gives the archived page without the Wayback banner.",
                      source=AVAILABILITY_API)
        return result

    def _snapshots(self, target: str, match_key: str, from_ts: str, to_ts: str, limit: int, collapse_key: str,
                   status_filter: Optional[str], status_text: str, newest: bool, started: float) -> Dict[str, Any]:
        base = {"url": target, "output": "json", "fl": "timestamp,original,statuscode,mimetype"}
        if match_key != "exact":
            base["matchType"] = match_key
        if status_filter:
            base["filter"] = status_filter
        if COLLAPSE[collapse_key]:
            base["collapse"] = COLLAPSE[collapse_key]
        if from_ts:
            base["from"] = from_ts
        if to_ts:
            base["to"] = to_ts
        if newest:
            base["fastLatest"] = "true"
        rows: Optional[List[Dict[str, str]]] = None
        sample, problem = SAMPLE_CAP, ""
        for attempt, timeout in ((SAMPLE_CAP, 14.0), (limit, 8.0)):
            if attempt != SAMPLE_CAP and _budget(started) < 9:
                break
            try:
                rows = _cdx(dict(base, limit=str(-attempt if newest else attempt)), timeout=timeout)
                sample = attempt
                break
            except ToolError as exc:
                problem = str(exc)
                if "in time" not in problem and "Could not reach" not in problem:
                    break
        if rows is None:
            return error_result(_friendly(problem), url=target)
        filters = {"match_type": match_key, "status": status_text if status_filter else "any",
                   "collapse": collapse_key, "from": from_ts or None, "to": to_ts or None}
        result: Dict[str, Any] = {"url": target, "filters": {k: v for k, v in filters.items() if v}}
        if not rows:
            result.update(captures_read=0, snapshots=[], note="No captures match. The URL may never have been "
                          "archived, or the filters exclude every capture; try match_type='prefix' or status='any'.")
            return result
        complete = len(rows) < sample
        by_time = sorted(rows, key=lambda r: r.get("timestamp", ""))
        first, last = by_time[0], by_time[-1]
        if not complete and match_key == "exact" and _budget(started) > 6:  # fetch the other end of the history
            try:
                end = _cdx(dict(base, limit="1" if newest else "-1", fastLatest="true"),
                           timeout=min(6.0, _budget(started) - 2))
                if end:
                    first, last = (end[0], last) if newest else (first, end[-1])
            except ToolError:
                pass
        shown = (list(reversed(rows[-limit:])) if newest else rows[:limit])
        with_original = match_key != "exact"
        result.update(
            captures_read=len(rows), complete=complete,
            first_capture=_snapshot(first, with_original), last_capture=_snapshot(last, with_original),
            captures_per_year=dict(sorted(Counter(r.get("timestamp", "")[:4] for r in rows).items())),
            snapshots=[_snapshot(r, with_original) for r in shown],
        )
        notes = []
        if not complete:
            notes.append(f"Only the {'last' if newest else 'first'} {sample} captures were read, so "
                         "captures_per_year is partial; narrow with from_date/to_date for full counts.")
        if with_original:
            notes.append("Rows are ordered by URL, then time.")
        if collapse_key != "none":
            notes.append(f"Counts are after collapse='{collapse_key}'.")
        result.update(note=" ".join(notes), tip=TIP, source=CDX_API)
        return _fit(result, "snapshots")


# --------------------------------------------------------------------------- #
# robots.txt and sitemaps
# --------------------------------------------------------------------------- #
ROBOTS_KEYS = {"user-agent": "user-agent", "useragent": "user-agent", "allow": "allow", "disallow": "disallow",
               "dissallow": "disallow", "dissalow": "disallow", "disalow": "disallow", "diasllow": "disallow",
               "disallaw": "disallow", "crawl-delay": "crawl-delay", "crawldelay": "crawl-delay",
               "sitemap": "sitemap", "site-map": "sitemap"}


def parse_robots(text: str) -> Tuple[List[Dict[str, Any]], List[str]]:
    """robots.txt -> (groups [{'user_agents', 'rules': [(kind, pattern, line)], 'crawl_delay'}], sitemap URLs)."""
    groups: List[Dict[str, Any]] = []
    sitemaps: List[str] = []
    current: Optional[Dict[str, Any]] = None
    in_agents = False
    for number, raw in enumerate(text.splitlines()[:20000], 1):
        line = raw.split("#", 1)[0].strip()
        if ":" not in line:
            continue
        key, value = line.split(":", 1)
        key = ROBOTS_KEYS.get(re.sub(r"[\s_]", "", key.strip().lower()), "")
        value = value.strip()
        if key == "user-agent":
            if current is None or not in_agents:
                current = {"user_agents": [], "rules": [], "crawl_delay": None}
                groups.append(current)
            if value:
                current["user_agents"].append(value)
            in_agents = True
        elif key == "sitemap":
            if value and len(sitemaps) < 200:
                sitemaps.append(value)
        elif key:
            in_agents = False
            if current is None:
                continue  # rules before any user-agent line belong to no group
            if key == "crawl-delay":
                current["crawl_delay"] = value
            elif value and len(value) <= 2000 and len(current["rules"]) < 5000:
                current["rules"].append((key, value, number))
    return groups, sitemaps


def _escape(text: str) -> str:
    """Google's normalization: percent-encode non-ASCII characters and upper-case existing %xx escapes."""
    encoded = "".join(ch if ord(ch) < 128 else "".join(f"%{b:02X}" for b in ch.encode("utf-8")) for ch in text)
    return re.sub(r"%[0-9a-fA-F]{2}", lambda m: m.group(0).upper(), encoded)


def rule_matches(path: str, pattern: str) -> bool:
    """robots.txt pattern match from the start of ``path``: '*' is any sequence, a final '$' anchors the end."""
    if "*" not in pattern:
        return path == pattern[:-1] if pattern.endswith("$") else path.startswith(pattern)
    positions = [0]
    for index, char in enumerate(pattern):
        if char == "$" and index == len(pattern) - 1:
            return positions[-1] == len(path)
        if char == "*":
            positions = list(range(positions[0], len(path) + 1))
        else:
            positions = [p + 1 for p in positions if p < len(path) and path[p] == char]
            if not positions:
                return False
    return True


def _token(agent: str) -> str:
    match = re.match(r"[A-Za-z_-]+", agent.strip())
    return match.group(0).lower() if match else ""


def select_groups(groups: List[Dict[str, Any]], user_agent: str) -> Tuple[List[Dict[str, Any]], Optional[str]]:
    """The groups that apply to ``user_agent`` (all groups naming the most specific match, else '*')."""
    agent = user_agent.strip()
    if agent != "*":
        if re.search(r"[\s/;()]", agent):  # a full User-Agent string: find a bot token named in it
            named = {_token(a) for g in groups for a in g["user_agents"]} | {b.lower() for b in AI_BOTS + [
                "Googlebot", "Bingbot", "Applebot", "DuckDuckBot", "YandexBot", "Baiduspider"]}
            hits = [n for n in named if n and re.search(rf"(?<![\w-]){re.escape(n)}(?![\w-])", agent, re.I)]
            token = max(hits, key=len) if hits else _token(agent)
        else:
            token = _token(agent)
        candidates = [token]
        while "-" in candidates[-1]:  # Googlebot-Image falls back to the Googlebot group
            candidates.append(candidates[-1].rsplit("-", 1)[0])
        for candidate in candidates:
            matched = [g for g in groups if any(_token(a) == candidate for a in g["user_agents"])]
            if candidate and matched:
                return matched, candidate
    star = [g for g in groups if any(a.strip().startswith("*") for a in g["user_agents"])]
    return (star, "*") if star else ([], None)


def evaluate(groups: List[Dict[str, Any]], path: str) -> Tuple[bool, Optional[str]]:
    """(allowed, deciding rule) by longest match; Allow wins ties; no matching rule means allowed."""
    if path == "/robots.txt":
        return True, "robots.txt itself is always allowed"
    path = _escape(path)
    best: Dict[str, Tuple[int, Optional[str]]] = {"allow": (-1, None), "disallow": (-1, None)}
    for group in groups:
        for kind, pattern, line in group["rules"]:
            escaped = _escape(pattern)
            if len(escaped) > best[kind][0] and rule_matches(path, escaped):
                best[kind] = (len(escaped), f"{kind.capitalize()}: {pattern} (line {line})")
    if best["disallow"][0] > best["allow"][0]:
        return False, best["disallow"][1]
    return True, best["allow"][1]


def _check_path(text: str) -> str:
    text = text.strip()
    if "://" in text:
        parts = urlsplit(text)
        text = (parts.path or "/") + (f"?{parts.query}" if parts.query else "")
    text = text.split("#", 1)[0]
    return clip(text if text.startswith("/") else "/" + text, 2048)


def read_sitemap(url: str, limit: int, contains: str = "", newest_first: bool = False) -> Dict[str, Any]:
    response = fetch_public_url(url, max_bytes=8_000_000, headers={"Accept": "application/xml,text/xml,*/*;q=0.5"})
    if response.status != 200:
        raise ToolError(f"{response.url} answered HTTP {response.status}.")
    body, cut = _gunzip(response.body)
    partial = response.truncated or cut
    text = _decode(body, response.headers.get("content-type", "")).lstrip("\ufeff \t\r\n")
    entries: List[Tuple[str, str]] = []
    kind = "text"
    if not text.startswith("<"):
        entries = [(line.strip(), "") for line in text.splitlines()[:50000] if line.strip().startswith("http")]
    else:
        _check_prolog(text)
        parser = ET.XMLPullParser(events=("start", "end"))
        root = ""
        try:
            for start in range(0, len(text), 65536):
                parser.feed(_strip_encoding(text[start:start + 65536]) if start == 0 else text[start:start + 65536])
                for event, el in parser.read_events():
                    name = _local(el.tag)
                    if event == "start":
                        root = root or name
                    elif name in ("url", "sitemap") and len(entries) < 50000:
                        entries.append((_ftext(el, "loc"), _ftext(el, "lastmod")))
                        el.clear()
            parser.close()
        except ET.ParseError as exc:
            if not entries and not partial:
                raise ToolError(f"The sitemap is not well-formed XML ({exc}).") from None
            partial = True
        if root in ("rss", "feed", "RDF"):
            raise ToolError("That is a news feed, not a sitemap; read it with RSS_Feed_Reader_Tool.")
        if root not in ("urlset", "sitemapindex"):
            raise ToolError(f"That is not a sitemap (root element <{root or '?'}>).")
        kind = root
    dates = [d for d in (_parse_date(m) for _, m in entries if m) if d]
    if kind == "sitemapindex":
        contains = ""  # the filter applies to page URLs, not to the child sitemaps of an index
    selected = [e for e in entries if e[0] and (not contains or contains.lower() in e[0].lower())]
    if newest_first:
        selected.sort(key=lambda e: _parse_date(e[1]) or datetime.min.replace(tzinfo=timezone.utc), reverse=True)
    result: Dict[str, Any] = {"url": response.url, "type": kind, "count": len(entries),
                              "with_lastmod": sum(1 for _, m in entries if m),
                              "newest_lastmod": _iso(max(dates)) if dates else None,
                              "oldest_lastmod": _iso(min(dates)) if dates else None}
    if contains:
        result["matching"] = len(selected)
    if partial:
        result["partial"] = True
    key = "sitemaps" if kind == "sitemapindex" else "urls"
    result[key] = [{"loc": loc, **({"lastmod": mod[:25]} if mod else {})} for loc, mod in selected[:limit]]
    return result


class Robots_Sitemap_Tool(BaseTool):
    tool_category = "Web"
    load_with_all = False

    def __init__(self) -> None:
        super().__init__(
            tool_name="Robots_Sitemap_Tool",
            tool_description="Reads a site's robots.txt and answers whether given paths may be crawled by a user "
                             "agent (Googlebot, GPTBot, '*' ...), showing the rule that decides as Google evaluates "
                             "it, lists the declared sitemaps, and optionally reads a sitemap (index, .xml.gz or text) "
                             "to list its URLs with lastmod. Not for page content (URL_Text_Extractor_Tool) or past "
                             "versions (Wayback_Machine_Tool).",
            tool_version="1.0.0",
            input_types={
                "url": "str - Site or page, e.g. 'example.com' or 'https://example.com/blog/post' (its path is "
                       "checked when `path` is empty). A sitemap URL here is read directly.",
                "path": "str|list - Path(s) or URL(s) to check, e.g. '/private/' or ['/a', '/b?x=1'] (up to 20).",
                "user_agent": "str|list - Crawler name(s) (default '*'), e.g. 'Googlebot' or 'GPTBot,CCBot'; 'ai' "
                              "checks common AI crawlers.",
                "fetch_sitemap": "bool - Also read the first sitemap listed in robots.txt (or /sitemap.xml).",
                "sitemap_url": "str - A specific sitemap to read (implies fetch_sitemap).",
                "limit": "int - Sitemap URLs to list (default 50, at most 200).",
                "contains": "str - Only list sitemap URLs containing this text, e.g. '/blog/'.",
                "sort": "str - 'document' (default) or 'newest' (sitemap URLs by lastmod, newest first).",
            },
            output_type="dict - {'robots_url', 'status', 'sitemaps', 'groups_applied', 'checks': [{'user_agent', "
                        "'path', 'allowed', 'rule'}], 'sitemap': {'count', 'urls': [{'loc', 'lastmod'}], ...}}; "
                        "{'error': ...} on failure.",
            demo_commands=[
                {"command": 'execution = tool.execute(url="nytimes.com", user_agent="ai")',
                 "description": "Does the New York Times block AI crawlers from its home page?"},
                {"command": 'execution = tool.execute(url="https://www.python.org", path=["/psf/", "/search/"], '
                            'user_agent="Googlebot")',
                 "description": "Check two paths for Googlebot and show the deciding rules."},
                {"command": 'execution = tool.execute(url="python.org", fetch_sitemap=True, contains="/downloads/")',
                 "description": "List download pages from python.org's sitemap."},
            ],
            user_metadata={
                "limitation": "Evaluates rules like Google (RFC 9309); other crawlers may differ (e.g. some honour "
                              "Crawl-delay, which Google ignores). robots.txt is advisory and says nothing about "
                              "terms of use. A sitemap index lists child sitemaps; only the first child is read.",
                "best_practice": "Give full URLs or paths with their query string. To read another child of a sitemap "
                                 "index, pass it as sitemap_url.",
            },
        )

    def execute(self, url: str = "", path: Any = "", user_agent: Any = "*", fetch_sitemap: Any = False,
                sitemap_url: str = "", limit: int = 50, contains: str = "", sort: str = "document",
                paths: Any = None) -> Dict[str, Any]:
        started = time.monotonic()
        url, sitemap_url = str(url or "").strip(), str(sitemap_url or "").strip()
        if not url and not sitemap_url:
            return error_result("Give a site or URL, e.g. url='example.com'.")
        checks_wanted = [_check_path(p) for p in (_as_list(path, 20) + _as_list(paths, 20))[:20]]
        agents: List[str] = []
        for agent in _as_list(user_agent, 12) or ["*"]:
            for name in (AI_BOTS if agent.lower() in ("ai", "ai-bots", "ai bots", "ai crawlers") else [agent]):
                if name not in agents:
                    agents.append(name)
        agents = agents[:12]
        limit = _as_int(limit, 50, 1, 200)
        contains = str(contains or "").strip()[:200]
        newest = str(sort or "").strip().lower() in ("newest", "lastmod", "recent", "latest")
        if url and re.search(r"sitemap[^/]*\.(xml|xml\.gz|txt)$|\.xml\.gz$", urlsplit(
                url if "://" in url else "https://" + url).path, re.I) and not sitemap_url:
            sitemap_url = url
            if not checks_wanted:
                url = ""
        want_sitemap = _as_bool(fetch_sitemap) or bool(sitemap_url) or bool(contains)
        result: Dict[str, Any] = {}
        sitemaps: List[str] = []
        if url:
            try:
                origin = _origin(url)
                if not checks_wanted:
                    checks_wanted = [_check_path(url if "://" in url else "https://" + url)]
                robots_url = origin + "/robots.txt"
                try:
                    response = fetch_public_url(robots_url, max_bytes=512_000, headers={"Accept": "text/plain,*/*"})
                except ToolError:
                    if "://" in url or _budget(started) < 8:
                        raise
                    origin = origin.replace("https://", "http://", 1)  # no scheme given: try plain http once
                    robots_url = origin + "/robots.txt"
                    response = fetch_public_url(robots_url, max_bytes=512_000, headers={"Accept": "text/plain,*/*"})
            except ToolError as exc:
                return error_result(f"Could not read robots.txt: {exc}")
            result.update(self._robots(response, robots_url, agents, checks_wanted))
            sitemaps = result.get("sitemaps", [])
            if want_sitemap and not sitemap_url:
                sitemap_url = sitemaps[0] if sitemaps else origin + "/sitemap.xml"
        if want_sitemap and sitemap_url:
            if result and _budget(started) < 6:
                result["sitemap"] = {"url": sitemap_url, "error": "Not read: the time for this call ran out."}
            else:
                try:
                    sitemap = read_sitemap(sitemap_url, limit, contains, newest)
                    if sitemap["type"] == "sitemapindex" and sitemap["sitemaps"] and _budget(started) > 8:
                        child = read_sitemap(sitemap["sitemaps"][0]["loc"], limit, contains, newest)
                        sitemap["first_child"] = child
                except ToolError as exc:
                    if not result:
                        return error_result(f"Could not read the sitemap {sitemap_url}: {exc}")
                    sitemap = {"url": sitemap_url, "error": str(exc)}
                result["sitemap"] = sitemap
                if not url:
                    result["source"] = sitemap.get("url", sitemap_url)
        result = _fit(result, "checks")
        listing = result.get("sitemap", {}).get("first_child") or result.get("sitemap", {})
        if "urls" in listing:
            budget = 8000 - len(json.dumps({k: v for k, v in result.items() if k != "sitemap"}, default=str))
            _fit(listing, "urls", max(1500, budget - 600))
        return result

    def _robots(self, response: Any, robots_url: str, agents: List[str], paths: List[str]) -> Dict[str, Any]:
        out: Dict[str, Any] = {"robots_url": response.url, "status": response.status}
        groups: List[Dict[str, Any]] = []
        mode = "rules"
        if 200 <= response.status < 300:
            text = response.body.decode("utf-8", "replace")
            groups, sitemaps = parse_robots(text)
            out["sitemaps"] = [urljoin(response.url, s) for s in sitemaps][:25]
            out["groups"] = len(groups)
            out["user_agents_named"] = sorted({a for g in groups for a in g["user_agents"]}, key=str.lower)[:40]
            if re.match(r"\s*(<!doctype html|<html)", text[:500], re.I):
                out["warning"] = "robots.txt is an HTML page, so it holds no rules."
        elif response.status == 429 or response.status >= 500:
            mode = "unreachable"
            out["note"] = (f"robots.txt answered {response.status}: under RFC 9309 crawlers must assume everything "
                           "is disallowed until it can be read.")
        else:
            mode = "none"
            out["note"] = f"robots.txt answered {response.status}, so crawlers may fetch everything."
        applied: Dict[str, Dict[str, Any]] = {}
        checks = []
        for agent in agents:
            chosen, label = select_groups(groups, agent)
            if mode == "rules" and label:
                entry = applied.setdefault(label, {"used_by": [], "rules": [
                    f"{k.capitalize()}: {p}" for g in chosen for k, p, _ in g["rules"]][:25],
                    "rule_count": sum(len(g["rules"]) for g in chosen)})
                entry["used_by"].append(agent)
                delay = next((g["crawl_delay"] for g in chosen if g["crawl_delay"]), None)
                if delay:
                    entry["crawl_delay"] = delay
            for path in paths:
                if mode == "rules":
                    allowed, rule = evaluate(chosen, path)
                    rule = rule or ("no rule matches" if label else "no group applies to this user agent")
                else:
                    allowed, rule = mode == "none", f"robots.txt status {response.status}"
                checks.append({"user_agent": agent, "path": path, "allowed": allowed, "rule": rule,
                               **({"group": label} if mode == "rules" else {})})
        if applied:
            out["groups_applied"] = applied
        out["checks"] = checks
        out["source"] = robots_url
        return out


# --------------------------------------------------------------------------- #
# RSS / Atom / JSON Feed
# --------------------------------------------------------------------------- #
def _parse_since(value: Any) -> Optional[datetime]:
    text = str(value).strip().lower()
    match = re.fullmatch(r"(\d{1,4})\s*(h|hours?|d|days?|w|weeks?|mo|months?|y|years?|min|minutes?)(\s+ago)?", text)
    now = datetime.now(timezone.utc)
    if match:
        n, unit = int(match.group(1)), match.group(2)
        hours = {"h": 1, "d": 24, "w": 168, "mo": 720, "y": 8760, "mi": 1 / 60}[
            unit[:2] if unit.startswith(("mo", "mi")) else unit[0]]
        return now - timedelta(hours=n * hours)
    if text in ("today", "yesterday"):
        midnight = now.replace(hour=0, minute=0, second=0, microsecond=0)
        return midnight - timedelta(days=1 if text == "yesterday" else 0)
    return _parse_date(value)


def _atom_link(el: ET.Element, base: str) -> str:
    links = [link for link in _kids(el, "link") if _ns(link.tag) in (ATOM, "http://purl.org/atom/ns#")]
    for link in links:
        if link.get("rel", "alternate") == "alternate" and link.get("href"):
            return urljoin(base, link.get("href", "").strip())
    return urljoin(base, links[0].get("href", "").strip()) if links and links[0].get("href") else ""


def _parse_xml_feed(text: str, base: str) -> Tuple[Dict[str, Any], List[Dict[str, Any]]]:
    root = _parse_xml(text)
    name = _local(root.tag).lower()
    raw: List[Dict[str, Any]] = []
    if name == "feed":
        ns = _ns(root.tag)
        base = urljoin(base, root.get("{http://www.w3.org/XML/1998/namespace}base", ""))
        feed_author = _ftext(_kids(root, "author", ns)[0], "name", ns) if _kids(root, "author", ns) else ""
        info = {"format": "Atom", "title": _ftext(root, "title", ns), "link": _atom_link(root, base),
                "description": _ftext(root, "subtitle", ns) or _ftext(root, "tagline", ns),
                "updated": _ftext(root, "updated", ns) or _ftext(root, "modified", ns)}
        for entry in _kids(root, "entry", ns):
            authors = [_ftext(a, "name", ns) for a in _kids(entry, "author", ns)]
            raw.append({"title": _ftext(entry, "title", ns), "link": _atom_link(entry, base),
                        "published": _ftext(entry, "published", ns) or _ftext(entry, "issued", ns),
                        "updated": _ftext(entry, "updated", ns) or _ftext(entry, "modified", ns),
                        "author": ", ".join(a for a in authors if a) or feed_author,
                        "categories": [c.get("term") or c.get("label") or "" for c in _kids(entry, "category", ns)],
                        "summary": _ftext(entry, "summary", ns) or _ftext(entry, "content", ns)})
        return info, raw
    if name == "rss":
        ns, channel = "", (_kids(root, "channel", "") or [root])[0]
        items = _kids(channel, "item", "") or _kids(root, "item", "")
        info = {"format": f"RSS {root.get('version', '2.0')}"}
    elif name == "rdf":
        ns, channel = RSS1, (_kids(root, "channel", RSS1) or [root])[0]
        items = _kids(root, "item", RSS1) or _kids(channel, "item", RSS1)
        info = {"format": "RSS 1.0 (RDF)"}
    else:
        raise ToolError(f"That XML document is not a feed (root element <{_local(root.tag)}>).")
    info.update(title=_ftext(channel, "title", ns), link=_ftext(channel, "link", ns),
                description=_ftext(channel, "description", ns),
                updated=_ftext(channel, "lastBuildDate", ns) or _ftext(channel, "pubDate", ns)
                or _ftext(channel, "date", DC))
    for item in items:
        link = _ftext(item, "link", ns) or _atom_link(item, base) or item.get(f"{{{RDF}}}about", "")
        guid = _kids(item, "guid", ns)
        if not link and guid and guid[0].get("isPermaLink", "true") != "false":
            link = (guid[0].text or "").strip()
        enclosure = _kids(item, "enclosure", ns)
        entry = {"title": _ftext(item, "title", ns), "link": urljoin(base, link) if link else "",
                 "published": _ftext(item, "pubDate", ns) or _ftext(item, "date", DC),
                 "updated": _ftext(item, "updated", ATOM) or _ftext(item, "modified", DC),
                 "author": _ftext(item, "author", ns) or ", ".join("".join(c.itertext()).strip()
                                                                   for c in _kids(item, "creator", DC)),
                 "categories": ["".join(c.itertext()).strip() for c in _kids(item, "category", ns) +
                                _kids(item, "subject", DC)],
                 "summary": _ftext(item, "description", ns) or _ftext(item, "encoded", CONTENT)}
        if enclosure and enclosure[0].get("url"):
            entry["enclosure"] = {k: enclosure[0].get(k) for k in ("url", "type", "length") if enclosure[0].get(k)}
        raw.append(entry)
    return info, raw


def _parse_json_feed(text: str) -> Tuple[Dict[str, Any], List[Dict[str, Any]]]:
    try:
        data = json.loads(text)
    except ValueError:
        raise ToolError("That document is not valid JSON.") from None
    if not isinstance(data, dict) or not isinstance(data.get("items"), list):
        raise ToolError("That JSON document is not a JSON Feed (no 'items').")
    info = {"format": "JSON Feed", "title": data.get("title", ""), "link": data.get("home_page_url", ""),
            "description": data.get("description", ""), "updated": ""}
    raw = []
    for item in data["items"][:1000]:
        if not isinstance(item, dict):
            continue
        authors = item.get("authors") or ([item["author"]] if isinstance(item.get("author"), dict) else [])
        raw.append({"title": item.get("title", ""), "link": item.get("url") or item.get("external_url") or "",
                    "published": item.get("date_published", ""), "updated": item.get("date_modified", ""),
                    "author": ", ".join(str(a.get("name", "")) for a in authors if isinstance(a, dict)),
                    "categories": [str(t) for t in item.get("tags") or [] if t],
                    "summary": item.get("summary") or item.get("content_text") or item.get("content_html") or ""})
    return info, raw


def _discover_feeds(markup: str, base: str) -> List[Dict[str, str]]:
    soup = BeautifulSoup(markup[:600_000], "html.parser")
    found: List[Dict[str, str]] = []
    for link in soup.find_all("link", href=True):
        rel = link.get("rel") or []
        rels = [r.lower() for r in (rel if isinstance(rel, list) else str(rel).split())]
        kind = (link.get("type") or "").lower().split(";")[0].strip()
        href = urljoin(base, str(link["href"]).strip())
        if "alternate" in rels and kind in FEED_TYPES and all(f["url"] != href for f in found):
            found.append({"url": href, "type": kind, "title": clip(link.get("title", ""), 120)})
    found.sort(key=lambda f: f["type"] == "application/feed+json")
    return found[:8]


class RSS_Feed_Reader_Tool(BaseTool):
    tool_category = "Web"
    load_with_all = False

    def __init__(self) -> None:
        super().__init__(
            tool_name="RSS_Feed_Reader_Tool",
            tool_description="Reads the latest entries of an RSS 2.0, RSS 1.0 (RDF), Atom or JSON Feed: title, link, "
                             "date, author, categories and a plain-text summary, newest first, with keyword and date "
                             "filters. Give the feed URL or a web page that links to its feed (found from <link "
                             "rel='alternate'>). For a page's full text use URL_Text_Extractor_Tool.",
            tool_version="1.0.0",
            input_types={
                "url": "str - Feed URL, e.g. 'https://hnrss.org/frontpage', or a site/blog page that links a feed.",
                "limit": "int - Entries to return (default 10, at most 50).",
                "keyword": "str - Only entries whose title, summary or categories contain this text (comma-separated "
                           "for any of several).",
                "since": "str - Only entries published on or after this date ('2024-05-01') or within a span "
                         "('7d', '24h', '2 weeks').",
                "summary_chars": "int - Maximum summary length per entry (default 300, at most 2000; 0 for none).",
            },
            output_type="dict - {'feed': {'title', 'link', 'description', 'updated', 'format', 'url'}, 'entries': "
                        "[{'title', 'link', 'published', 'author', 'categories', 'summary'}], 'total_entries', "
                        "'matching_entries', ...}; {'error': ...} on failure.",
            demo_commands=[
                {"command": 'execution = tool.execute(url="https://hnrss.org/frontpage", limit=5)',
                 "description": "The five newest stories on the Hacker News front page."},
                {"command": 'execution = tool.execute(url="https://blog.python.org", keyword="release", since="30d")',
                 "description": "Python blog posts about releases from the last 30 days (feed found from the page)."},
            ],
            user_metadata={
                "limitation": "Shows only what the feed currently holds (often the last 10-50 posts); older posts "
                              "need the site's archive or Wayback_Machine_Tool. Entries without dates are listed last "
                              "and dropped by `since`. Summaries are clipped plain text.",
                "best_practice": "Pass the site's home page if you do not know the feed URL. Read a full article by "
                                 "passing its link to URL_Text_Extractor_Tool.",
            },
        )

    def execute(self, url: str = "", limit: int = 10, keyword: str = "", since: str = "",
                summary_chars: int = 300) -> Dict[str, Any]:
        url = str(url or "").strip()
        if not url:
            return error_result("Give a feed or page URL, e.g. url='https://hnrss.org/frontpage'.")
        limit = _as_int(limit, 10, 1, 50)
        summary_chars = _as_int(summary_chars, 300, 0, 2000)
        keywords = [k.lower() for k in _as_list(keyword, 10)]
        since_dt = _parse_since(since) if str(since or "").strip() else None
        if str(since or "").strip() and since_dt is None:
            return error_result(f"Could not read since={since!r}; use a date like '2024-05-01' or a span like '7d'.")
        headers = {"Accept": "application/rss+xml, application/atom+xml, application/feed+json, application/xml;"
                             "q=0.9, text/xml;q=0.9, text/html;q=0.5, */*;q=0.3"}
        discovered: List[Dict[str, str]] = []
        try:
            response = fetch_public_url(url, max_bytes=4_000_000, headers=headers)
            for _ in range(2):
                if response.status != 200:
                    raise ToolError(f"{response.url} answered HTTP {response.status}.")
                body, _cut = _gunzip(response.body)
                text = _decode(body, response.headers.get("content-type", ""))
                head = text[:3000].lstrip("\ufeff \t\r\n").lower()
                ctype = response.headers.get("content-type", "").lower()
                is_feed = re.search(r"<(rss|feed|rdf:rdf)[\s>]", head) is not None
                if head.startswith(("{", "[")):
                    info, raw = _parse_json_feed(text)
                    break
                if not is_feed and (re.search(r"<html[\s>]", head) or ("html" in ctype and "xml" not in ctype)):
                    if discovered:
                        raise ToolError("The discovered feed link points to an HTML page, not a feed.")
                    discovered = _discover_feeds(text, response.url)
                    if not discovered:
                        raise ToolError("No RSS/Atom feed is linked from that page. Try the site's /feed, /rss.xml "
                                        "or /atom.xml, or pass the feed URL itself.")
                    response = fetch_public_url(discovered[0]["url"], max_bytes=4_000_000, headers=headers)
                    continue
                info, raw = _parse_xml_feed(text, response.url)
                break
        except ToolError as exc:
            return error_result(str(exc), **({"discovered_feeds": discovered} if discovered else {}))
        return self._format(info, raw, response.url, limit, keywords, since_dt, summary_chars, discovered)

    @staticmethod
    def _format(info: Dict[str, Any], raw: List[Dict[str, Any]], feed_url: str, limit: int, keywords: List[str],
                since_dt: Optional[datetime], summary_chars: int, discovered: List[Dict[str, str]]) -> Dict[str, Any]:
        prepared = []
        for entry in raw:
            published, updated = _parse_date(entry.get("published")), _parse_date(entry.get("updated"))
            summary = _html_text(entry.get("summary"), 20000)
            title = _html_text(entry.get("title"), 300)
            categories = [_html_text(c, 60) for c in entry.get("categories", []) if c][:8]
            if keywords:
                blob = " ".join([title, summary, " ".join(categories)]).lower()
                if not any(k in blob for k in keywords):
                    continue
            when = published or updated
            if since_dt and (when is None or when < since_dt):
                continue
            prepared.append((when, title, summary, categories, published, updated, entry))
        dated = sorted((p for p in prepared if p[0]), key=lambda p: p[0], reverse=True)
        chosen = (dated + [p for p in prepared if not p[0]])[:limit]
        per_entry = min(summary_chars, max(80, 5000 // max(1, len(chosen))))
        entries = []
        for _when, title, summary, categories, published, updated, entry in chosen:
            item: Dict[str, Any] = {"title": title, "link": entry.get("link", "")}
            if published or entry.get("published"):
                item["published"] = _iso(published) or clip(entry.get("published"), 40)
            if updated and updated != published:
                item["updated"] = _iso(updated)
            if entry.get("author"):
                item["author"] = clip(_html_text(entry["author"], 120), 120)
            if categories:
                item["categories"] = categories
            if summary_chars and summary:
                item["summary"] = clip(summary, per_entry)
            if entry.get("enclosure"):
                item["enclosure"] = entry["enclosure"]
            entries.append(item)
        updated_dt = _parse_date(info.get("updated"))
        feed = {"title": _html_text(info.get("title"), 200), "link": info.get("link", ""),
                "description": _html_text(info.get("description"), 300),
                "updated": _iso(updated_dt) or clip(info.get("updated") or "", 40), "format": info.get("format"),
                "url": feed_url}
        result: Dict[str, Any] = {"feed": {k: v for k, v in feed.items() if v}, "total_entries": len(raw),
                                  "matching_entries": len(prepared), "returned": len(entries), "entries": entries}
        filters = {"keyword": ", ".join(keywords), "since": _iso(since_dt)}
        if any(filters.values()):
            result["filters"] = {k: v for k, v in filters.items() if v}
        if discovered:
            result["discovered_feeds"] = discovered[:5]
        result["source"] = feed_url
        return _fit(result, "entries")
