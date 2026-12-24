"""Developer-community sources: Hacker News, DEV Community and GitLab.com, read-only and without keys.

* :class:`Hacker_News_Tool` searches Hacker News through the Algolia HN Search API (hn.algolia.com, free, no key)
  and reads one item with its top comments. Comment ranking comes from the official HN Firebase API
  (hacker-news.firebaseio.com); when that is unreachable the comments keep Algolia's chronological order.
* :class:`Dev_To_Tool` lists and reads DEV Community (dev.to) articles through the public Forem API (no key).
  The public API has no full-text search: filter by tag, author or "top of the last N days".
* :class:`GitLab_Tool` reads public GitLab.com projects through the REST API v4 without a token. GitLab.com rate
  limits unauthenticated requests per IP (project search most strictly); an optional ``GITLAB_TOKEN`` (a personal
  access token with ``read_api``) raises the limits and is sent as ``PRIVATE-TOKEN`` only when set.

Responses are cached for a few minutes; every result carries a ``source`` URL.
"""

from __future__ import annotations

import html
import os
import re
import time
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import parse_qs, quote, urlsplit

from bs4 import BeautifulSoup

from ..base import BaseTool, time_left
from ._common import ToolError, clip, error_result, http_get

HN_API = "https://hn.algolia.com/api/v1"
HN_FIREBASE = "https://hacker-news.firebaseio.com/v0"
HN_ITEM_URL = "https://news.ycombinator.com/item?id={}"
DEV_API = "https://dev.to/api"
GITLAB = "https://gitlab.com"
GITLAB_API = "https://gitlab.com/api/v4"

MAX_HTML_INPUT = 20_000


# --------------------------------------------------------------------------- #
# Small helpers
# --------------------------------------------------------------------------- #
def _int(value: Any, default: int, low: int, high: int) -> int:
    """``value`` as an int in [low, high]; sloppy strings such as '10', '10.0' or ' 7 ' are accepted."""
    try:
        number = int(float(str(value).strip())) if value not in (None, "") else default
    except (TypeError, ValueError):
        number = default
    return max(low, min(number, high))


def _float(value: Any, default: float = 0.0) -> float:
    try:
        return float(str(value).strip()) if value not in (None, "") else default
    except (TypeError, ValueError):
        return default


def _str_list(value: Any) -> List[str]:
    """A list from a list, a tuple or a comma-separated string, with blanks removed."""
    if value is None:
        return []
    if isinstance(value, (list, tuple, set)):
        items = [str(item) for item in value]
    else:
        items = str(value).split(",")
    return [item.strip() for item in items if item and item.strip()]


def html_to_text(markup: Any, limit: int = 1000) -> str:
    """HN/GitLab-style HTML (``<p>`` separators, links, code) as plain text of at most ``limit`` characters."""
    if not markup:
        return ""
    markup = str(markup)[:MAX_HTML_INPUT]
    markup = re.sub(r"(?i)<p\s*/?>", "\n\n", markup)
    markup = re.sub(r"(?i)<br\s*/?>", "\n", markup)
    text = BeautifulSoup(markup, "html.parser").get_text()
    text = html.unescape(text)
    text = re.sub(r"[ \t]+", " ", text)
    text = re.sub(r"\n\s*\n+", "\n\n", text).strip()
    return clip(text, limit)


def _iso_from_epoch(seconds: Any) -> Optional[str]:
    try:
        return datetime.fromtimestamp(int(seconds), tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    except (TypeError, ValueError, OverflowError, OSError):
        return None


# --------------------------------------------------------------------------- #
# Hacker News
# --------------------------------------------------------------------------- #
HN_TAG = re.compile(r"^(story|comment|ask_hn|show_hn|poll|pollopt|job|front_page|author_[A-Za-z0-9_-]{1,40}|"
                    r"story_\d{1,12})$")
HN_TAG_ALIASES = {"stories": "story", "comments": "comment", "ask": "ask_hn", "ask hn": "ask_hn",
                  "show": "show_hn", "show hn": "show_hn", "jobs": "job", "polls": "poll", "frontpage": "front_page",
                  "front page": "front_page"}


def _hn_item_id(value: Any) -> Optional[int]:
    text = str(value or "").strip()
    if not text:
        return None
    if text.isdigit():
        return int(text)
    if "://" in text or "ycombinator.com" in text:
        query = parse_qs(urlsplit(text if "://" in text else "https://" + text).query)
        ids = query.get("id") or []
        if ids and ids[0].isdigit():
            return int(ids[0])
    return None


def _hn_hit(hit: Dict[str, Any], text_chars: int) -> Dict[str, Any]:
    item_id = hit.get("objectID") or hit.get("story_id")
    tags = hit.get("_tags") or []
    if "comment" in tags or (hit.get("comment_text") and not hit.get("title")):
        result = {
            "type": "comment",
            "id": item_id,
            "author": hit.get("author"),
            "created_at": hit.get("created_at"),
            "text": html_to_text(hit.get("comment_text"), text_chars),
            "story_id": hit.get("story_id"),
            "story_title": hit.get("story_title"),
            "story_url": hit.get("story_url"),
            "points": hit.get("points"),
            "hn_url": HN_ITEM_URL.format(item_id),
        }
    else:
        kind = next((t for t in ("ask_hn", "show_hn", "poll", "job") if t in tags), "story")
        result = {
            "type": kind,
            "id": item_id,
            "title": hit.get("title"),
            "url": hit.get("url") or HN_ITEM_URL.format(item_id),
            "points": hit.get("points"),
            "num_comments": hit.get("num_comments"),
            "author": hit.get("author"),
            "created_at": hit.get("created_at"),
            "hn_url": HN_ITEM_URL.format(item_id),
        }
        if hit.get("story_text"):
            result["text"] = html_to_text(hit.get("story_text"), min(text_chars, 300))
    return {key: value for key, value in result.items() if value not in (None, "")}


def _count_comments(node: Dict[str, Any]) -> int:
    total = 0
    stack = list(node.get("children") or [])
    while stack:
        child = stack.pop()
        if child.get("text") or child.get("author"):
            total += 1
        stack.extend(child.get("children") or [])
    return total


class Hacker_News_Tool(BaseTool):
    tool_category = "Web"
    load_with_all = False

    def __init__(self) -> None:
        super().__init__(
            tool_name="Hacker_News_Tool",
            tool_description=(
                "Searches Hacker News (news.ycombinator.com) stories and comments through the free Algolia HN "
                "Search API, lists the current front page, or reads one item with its top comments as plain text. "
                "Use it for what developers on HN say about a product, library, company or event, launch "
                "discussions (Show HN/Ask HN) and popular stories of the last days; for articles on dev.to use "
                "Dev_To_Tool, for Q&A on errors use StackOverflow_Search_Tool."),
            tool_version="1.0.0",
            input_types={
                "action": "str - 'search' (default), 'front_page' or 'item'.",
                "query": "str - Search words for 'search', e.g. 'sqlite wasm'. May be empty with tags/filters.",
                "tags": "str|list - Algolia tags ANDed together: story (default for search), comment, ask_hn, "
                        "show_hn, poll, job, front_page, author_<name>, story_<id>.",
                "author": "str - Only items by this HN username (adds the author_<name> tag).",
                "sort": "str - 'relevance' (default; popularity-weighted) or 'date' (newest first).",
                "since_days": "float - Only items from the last N days (0 = any time).",
                "min_points": "int - Only stories with at least this many points (0 = no filter).",
                "limit": "int - Results for search/front_page (default 10, at most 20).",
                "page": "int - Result page for search, starting at 0.",
                "item_id": "str|int - For 'item': an HN item id or a news.ycombinator.com/item?id=... URL.",
                "comments_limit": "int - For 'item': comments to return (default 10, at most 20).",
                "depth": "int - For 'item': reply levels under each top-level comment (default 1, at most 3).",
            },
            output_type=("dict - search/front_page: {'action', 'query', 'total_hits', 'results': [{'type', 'id', "
                         "'title', 'url', 'points', 'num_comments', 'author', 'created_at', 'hn_url'} or comment "
                         "hits with 'text' and 'story_title'], 'source'}; item: {'item': {...}, 'comments': "
                         "[{'id', 'author', 'depth', 'text', 'created_at', 'replies'}], 'total_comments', 'source'}; "
                         "{'error': ...} on failure."),
            demo_commands=[
                {"command": 'execution = tool.execute(query="rust async runtime", since_days=30, min_points=50)',
                 "description": "Popular HN stories about Rust async runtimes from the last month."},
                {"command": 'execution = tool.execute(action="front_page", limit=10)',
                 "description": "The stories on the HN front page right now."},
                {"command": 'execution = tool.execute(query="Postgres", tags="show_hn", sort="date")',
                 "description": "The newest Show HN launches mentioning Postgres."},
                {"command": 'execution = tool.execute(query="htmx", tags="comment", limit=5)',
                 "description": "Comments that discuss htmx."},
                {"command": 'execution = tool.execute(action="item", item_id="https://news.ycombinator.com/item?id=22238335", comments_limit=8)',
                 "description": "Read one discussion with its eight top comments."},
            ],
            user_metadata={
                "limitation": ("Read-only. Algolia's index can lag HN by a few minutes and 'relevance' mixes text "
                               "match with points, so check dates. Comment text is clipped; deleted or dead "
                               "comments are skipped. Points and comment counts change over time."),
                "best_practice": ("Use short keyword queries (product or library names), add since_days and "
                                  "min_points to find notable recent discussions, then call action='item' on the "
                                  "most relevant id to read what commenters say. Use sort='date' for the latest "
                                  "mentions."),
            },
        )

    def execute(self, action: str = "search", query: str = "", tags: Any = None, author: str = "",
                sort: str = "relevance", since_days: Any = 0, min_points: Any = 0, limit: Any = 10,
                page: Any = 0, item_id: Any = "", comments_limit: Any = 10, depth: Any = 1) -> Dict[str, Any]:
        action = (action or "search").strip().lower().replace("-", "_").replace(" ", "_")
        if action in ("frontpage", "front", "top"):
            action = "front_page"
        if action in ("story", "comments", "thread", "get"):
            action = "item"
        if action not in ("search", "front_page", "item"):
            return error_result("action must be 'search', 'front_page' or 'item'.")
        if action == "item" or (action == "search" and not query and _hn_item_id(item_id)):
            return self._item(item_id or query, comments_limit, depth)
        return self._search(action, query, tags, author, sort, since_days, min_points, limit, page)

    # ------------------------------------------------------------------ #
    def _search(self, action: str, query: Any, tags: Any, author: str, sort: str, since_days: Any,
                min_points: Any, limit: Any, page: Any) -> Dict[str, Any]:
        query = clip(" ".join(str(query or "").split()), 300)
        limit = _int(limit, 10, 1, 20)
        page = _int(page, 0, 0, 50)
        tag_list: List[str] = []
        for tag in _str_list(tags):
            tag = HN_TAG_ALIASES.get(tag.lower(), tag)
            tag = tag if tag.startswith("author_") else tag.lower()
            if not HN_TAG.match(tag):
                return error_result(f"Unknown tag {tag!r}. Use story, comment, ask_hn, show_hn, poll, job, "
                                    "front_page, author_<name> or story_<id>.")
            if tag not in tag_list:
                tag_list.append(tag)
        author = (author or "").strip().lstrip("@")
        if author:
            if not re.fullmatch(r"[A-Za-z0-9_-]{1,40}", author):
                return error_result("author must be an HN username (letters, digits, '_' or '-').")
            tag_list.append(f"author_{author}")
        if action == "front_page":
            tag_list = ["front_page"] + [t for t in tag_list if t != "front_page"]
        elif not any(t in ("story", "comment", "ask_hn", "show_hn", "poll", "pollopt", "job", "front_page")
                     for t in tag_list):
            tag_list.insert(0, "story")
        if action == "search" and not query and tag_list == ["story"] and not since_days and not min_points:
            return error_result("Give a query, tags or filters (since_days, min_points), or use "
                                "action='front_page'.")

        filters: List[str] = []
        days = _float(since_days)
        if days > 0:
            filters.append(f"created_at_i>{int(time.time() - days * 86400)}")
        points = _int(min_points, 0, 0, 100_000)
        if points > 0:
            filters.append(f"points>={points}")

        by_date = str(sort or "").strip().lower() in ("date", "new", "newest", "recent", "latest", "by_date")
        endpoint = f"{HN_API}/search_by_date" if by_date and action == "search" else f"{HN_API}/search"
        params: Dict[str, Any] = {"tags": ",".join(tag_list), "hitsPerPage": limit, "page": page}
        if query:
            params["query"] = query
        if filters:
            params["numericFilters"] = ",".join(filters)
        try:
            data = http_get(endpoint, params=params, cache_ttl=120 if action == "front_page" else 300)
        except ToolError as exc:
            return error_result(str(exc))
        if not isinstance(data, dict):
            return error_result("The HN Search API returned an unexpected response.")
        text_chars = max(200, min(600, 6000 // limit))
        results = [_hn_hit(hit, text_chars) for hit in (data.get("hits") or [])[:limit] if isinstance(hit, dict)]
        output: Dict[str, Any] = {
            "action": action,
            "query": query,
            "tags": params["tags"],
            "sort": "date" if by_date and action == "search" else "relevance",
            "total_hits": data.get("nbHits"),
            "page": page,
            "results": results,
            "source": f"{endpoint} (Algolia HN Search API)",
        }
        if filters:
            output["filters"] = params["numericFilters"]
        if not results:
            output["note"] = "No matches. Try fewer or different words, another tag, or a longer since_days."
        return output

    # ------------------------------------------------------------------ #
    def _item(self, item_ref: Any, comments_limit: Any, depth: Any) -> Dict[str, Any]:
        item_id = _hn_item_id(item_ref)
        if item_id is None:
            return error_result("Give item_id as an HN id (e.g. 8863) or a news.ycombinator.com/item?id=... URL.")
        comments_limit = _int(comments_limit, 10, 0, 20)
        depth = _int(depth, 1, 0, 3)
        try:
            data = http_get(f"{HN_API}/items/{item_id}", cache_ttl=300)
        except ToolError as exc:
            return error_result(str(exc))
        if not isinstance(data, dict) or data.get("id") is None:
            return error_result(f"HN item {item_id} was not found.")

        children = [c for c in (data.get("children") or []) if isinstance(c, dict)]
        ranked = False
        if children and comments_limit and time_left(30) > 8:
            # The official API lists top-level replies in HN's ranking order; Algolia's are chronological.
            try:
                official = http_get(f"{HN_FIREBASE}/item/{item_id}.json", cache_ttl=300, timeout=5)
                kids = official.get("kids") if isinstance(official, dict) else None
                if isinstance(kids, list) and kids:
                    rank = {kid: i for i, kid in enumerate(kids)}
                    children.sort(key=lambda c: rank.get(c.get("id"), len(rank)))
                    ranked = True
            except ToolError:
                pass

        text_chars = max(200, min(700, 5000 // max(1, comments_limit)))
        comments: List[Dict[str, Any]] = []

        def visit(node: Dict[str, Any], level: int) -> None:
            if len(comments) >= comments_limit:
                return
            if not (node.get("text") and node.get("author")):
                return  # deleted or dead
            comments.append({
                "id": node.get("id"),
                "author": node.get("author"),
                "depth": level,
                "created_at": node.get("created_at"),
                "text": html_to_text(node.get("text"), text_chars),
                "replies": len(node.get("children") or []),
            })
            if level < depth:
                for reply in [r for r in (node.get("children") or []) if isinstance(r, dict)][:2]:
                    visit(reply, level + 1)

        for child in children:
            if len(comments) >= comments_limit:
                break
            visit(child, 0)

        item = {
            "id": data.get("id"),
            "type": data.get("type"),
            "title": data.get("title"),
            "url": data.get("url"),
            "author": data.get("author"),
            "points": data.get("points"),
            "created_at": data.get("created_at") or _iso_from_epoch(data.get("created_at_i")),
            "text": html_to_text(data.get("text"), 1500) or None,
            "parent_id": data.get("parent_id") if data.get("type") == "comment" else None,
            "story_id": data.get("story_id") if data.get("type") == "comment" else None,
            "hn_url": HN_ITEM_URL.format(data.get("id")),
        }
        if data.get("type") == "poll":
            item["options"] = [{"text": html_to_text(o.get("text"), 200), "points": o.get("points")}
                               for o in (data.get("options") or [])[:20] if isinstance(o, dict)]
        return {
            "action": "item",
            "item": {key: value for key, value in item.items() if value not in (None, "", [])},
            "total_comments": _count_comments(data),
            "top_level_comments": len(children),
            "comments": comments,
            "comment_order": "HN ranking" if ranked else "chronological",
            "comment_link": HN_ITEM_URL.format("<comment id>"),
            "source": f"{HN_API}/items/{item_id}",
        }


# --------------------------------------------------------------------------- #
# DEV Community (Forem API)
# --------------------------------------------------------------------------- #
DEV_NAME = re.compile(r"^[A-Za-z0-9_.-]{1,100}$")
DEV_TAG = re.compile(r"^[A-Za-z0-9]{1,40}$")


def _dev_article_ref(value: Any) -> Tuple[Optional[str], Optional[str]]:
    """``(api_path, None)`` for an article id, 'username/slug' or dev.to URL; ``(None, error)`` otherwise."""
    text = str(value or "").strip()
    if not text:
        return None, "Give article as an id (e.g. 1234567), 'username/slug' or a https://dev.to/... URL."
    if text.isdigit():
        return f"{DEV_API}/articles/{text}", None
    if "://" in text or text.lower().startswith(("dev.to/", "www.dev.to/")):
        parts = urlsplit(text if "://" in text else "https://" + text)
        if (parts.hostname or "").lower() not in ("dev.to", "www.dev.to"):
            return None, "Only dev.to article URLs are supported."
        text = parts.path
    pieces = [p for p in text.strip("/").split("/") if p]
    if len(pieces) == 2 and all(DEV_NAME.match(p) for p in pieces):
        return f"{DEV_API}/articles/{quote(pieces[0])}/{quote(pieces[1])}", None
    return None, "article must be an id, 'username/slug' or a dev.to article URL like https://dev.to/user/slug."


def _dev_tags(article: Dict[str, Any]) -> List[str]:
    # The list endpoint has tag_list as a list and tags as a string; the single-article endpoint swaps them.
    for key in ("tag_list", "tags"):
        value = article.get(key)
        if isinstance(value, list):
            return [str(tag) for tag in value]
    return _str_list(article.get("tags") or article.get("tag_list"))


def _dev_summary(article: Dict[str, Any], description_chars: int = 200) -> Dict[str, Any]:
    user = article.get("user") if isinstance(article.get("user"), dict) else {}
    organization = article.get("organization") if isinstance(article.get("organization"), dict) else {}
    result = {
        "id": article.get("id"),
        "title": article.get("title"),
        "url": article.get("url"),
        "author": user.get("name"),
        "username": user.get("username"),
        "organization": organization.get("name"),
        "tags": _dev_tags(article),
        "reactions": article.get("public_reactions_count", article.get("positive_reactions_count")),
        "comments": article.get("comments_count"),
        "reading_time_minutes": article.get("reading_time_minutes"),
        "published_at": article.get("published_at") or article.get("published_timestamp"),
        "description": clip(" ".join(str(article.get("description") or "").split()), description_chars),
    }
    return {key: value for key, value in result.items() if value not in (None, "", [])}


def _strip_front_matter(markdown: str) -> str:
    if markdown.startswith("---"):
        end = markdown.find("\n---", 3)
        if 0 < end < 5000:
            return markdown[end + 4:].lstrip("\n")
    return markdown


class Dev_To_Tool(BaseTool):
    tool_category = "Web"
    load_with_all = False

    def __init__(self) -> None:
        super().__init__(
            tool_name="Dev_To_Tool",
            tool_description=(
                "Lists DEV Community (dev.to) articles by tag, author or popularity (top of the last N days) and "
                "reads one article's Markdown body, through the free public Forem API. Use it for developer "
                "tutorials, opinions and write-ups on a technology; it cannot full-text search (filter by tag "
                "instead). For Hacker News discussions use Hacker_News_Tool."),
            tool_version="1.0.0",
            input_types={
                "action": "str - 'articles' (default; list) or 'article' (read one).",
                "tag": "str - A tag such as 'python' or 'webdev'; several comma-separated tags match any of them.",
                "username": "str - Only articles by this DEV user or organization, e.g. 'ben'.",
                "top": "int - Most popular articles of the last N days, e.g. 7 (0 = newest instead).",
                "state": "str - Optional 'fresh' or 'rising' feed instead of the default.",
                "per_page": "int - Articles to list (default 10, at most 20).",
                "page": "int - Page number for the list, starting at 1.",
                "article": "str|int - For 'article': an id, 'username/slug' or a https://dev.to/user/slug URL.",
                "body_chars": "int - For 'article': characters of Markdown body to return (default 4000, at most "
                              "6000).",
            },
            output_type=("dict - articles: {'articles': [{'id', 'title', 'url', 'author', 'username', 'tags', "
                         "'reactions', 'comments', 'reading_time_minutes', 'published_at', 'description'}], "
                         "'source'}; article: {'article': {... plus 'body_markdown', 'truncated'}, 'source'}; "
                         "{'error': ...} on failure."),
            demo_commands=[
                {"command": 'execution = tool.execute(tag="rust", top=7, per_page=5)',
                 "description": "The five most popular #rust articles of the past week."},
                {"command": 'execution = tool.execute(username="ben", per_page=5)',
                 "description": "The latest articles by the user 'ben'."},
                {"command": 'execution = tool.execute(action="article", article="https://dev.to/devteam/'
                            'top-7-featured-dev-posts-of-the-week-2k7n")',
                 "description": "Read one article's Markdown body."},
            ],
            user_metadata={
                "limitation": ("Public, read-only data; no full-text search, comments or drafts. Article bodies are "
                               "clipped. Reaction counts change over time; posts are community-written, so check "
                               "claims elsewhere."),
                "best_practice": ("Pick one specific tag (lowercase, no '#') and use top=7 or top=30 for notable "
                                  "posts, then read the most relevant with action='article' and its id."),
            },
        )

    def execute(self, action: str = "articles", tag: Any = "", username: str = "", top: Any = 0,
                state: str = "", per_page: Any = 10, page: Any = 1, article: Any = "",
                body_chars: Any = 4000) -> Dict[str, Any]:
        action = (action or "articles").strip().lower()
        if action in ("list", "search", "feed", "latest", "top"):
            action = "articles"
        if action in ("read", "get", "body", "post"):
            action = "article"
        if action not in ("articles", "article"):
            return error_result("action must be 'articles' (list) or 'article' (read one).")
        if action == "article" or (article and not tag and not username):
            return self._article(article, body_chars)
        return self._list(tag, username, top, state, per_page, page)

    def _list(self, tag: Any, username: str, top: Any, state: str, per_page: Any, page: Any) -> Dict[str, Any]:
        params: Dict[str, Any] = {"per_page": _int(per_page, 10, 1, 20), "page": _int(page, 1, 1, 100)}
        tags = [t.lstrip("#").lower() for t in _str_list(tag)]
        for item in tags:
            if not DEV_TAG.match(item):
                return error_result(f"Tag {item!r} is not valid: DEV tags are letters and digits only, e.g. "
                                    "'javascript'.")
        if len(tags) == 1:
            params["tag"] = tags[0]
        elif tags:
            params["tags"] = ",".join(tags[:5])
        username = (username or "").strip().lstrip("@")
        if username:
            if not DEV_NAME.match(username):
                return error_result("username must be a DEV username, e.g. 'ben'.")
            params["username"] = username
        days = _int(top, 0, 0, 3650)
        if days:
            params["top"] = days
        state = (state or "").strip().lower()
        if state:
            if state not in ("fresh", "rising"):
                return error_result("state must be 'fresh' or 'rising' (or empty).")
            params["state"] = state
        try:
            data = http_get(f"{DEV_API}/articles", params=params, cache_ttl=300)
        except ToolError as exc:
            return error_result(str(exc))
        if not isinstance(data, list):
            return error_result("The DEV API returned an unexpected response.")
        articles = [_dev_summary(item) for item in data[: params["per_page"]] if isinstance(item, dict)]
        output: Dict[str, Any] = {
            "action": "articles",
            "filters": {k: v for k, v in params.items() if k not in ("per_page",)},
            "count": len(articles),
            "articles": articles,
            "source": f"{DEV_API}/articles",
        }
        if not articles:
            output["note"] = "No articles matched. Check the tag or username spelling, or drop a filter."
        return output

    def _article(self, article: Any, body_chars: Any) -> Dict[str, Any]:
        endpoint, problem = _dev_article_ref(article)
        if problem or not endpoint:
            return error_result(problem or "Invalid article reference.")
        limit = _int(body_chars, 4000, 200, 6000)
        try:
            data = http_get(endpoint, cache_ttl=600)
        except ToolError as exc:
            return error_result(str(exc))
        if not isinstance(data, dict) or data.get("id") is None:
            return error_result("The DEV API returned no article for that reference.")
        body = _strip_front_matter(str(data.get("body_markdown") or ""))
        summary = _dev_summary(data, 400)
        summary.update({
            "canonical_url": data.get("canonical_url") if data.get("canonical_url") != data.get("url") else None,
            "body_markdown": clip(body, limit),
            "body_chars": len(body),
            "truncated": len(body) > limit,
        })
        return {
            "action": "article",
            "article": {key: value for key, value in summary.items() if value is not None},
            "source": endpoint,
        }


# --------------------------------------------------------------------------- #
# GitLab.com
# --------------------------------------------------------------------------- #
GITLAB_PATH = re.compile(r"^[A-Za-z0-9_.][A-Za-z0-9_.\-]*(/[A-Za-z0-9_.][A-Za-z0-9_.\-]*){1,20}$")
GITLAB_REF = re.compile(r"^[A-Za-z0-9_.\-/+@]{1,200}$")
GITLAB_ACTIONS = ("search", "project", "tree", "file", "issues", "merge_requests", "releases", "commits")
GITLAB_ACTION_ALIASES = {"repo": "project", "info": "project", "ls": "tree", "list": "tree", "files": "tree",
                         "read": "file", "blob": "file", "raw": "file", "issue": "issues", "mrs": "merge_requests",
                         "mr": "merge_requests", "merge_request": "merge_requests", "pulls": "merge_requests",
                         "release": "releases", "tags": "releases", "commit": "commits", "log": "commits",
                         "history": "commits", "find": "search"}


def parse_gitlab_project(value: Any) -> Dict[str, Any]:
    """Split a project reference into ``{'project', 'ref', 'path', 'kind'}``.

    Accepts a numeric id, 'group/subgroup/name', or a gitlab.com URL (project, /-/tree/<ref>/<path>,
    /-/blob/<ref>/<path>, /-/issues, /-/merge_requests, /-/releases, /-/commits). Raises :class:`ToolError`.
    """
    text = str(value or "").strip()
    if not text:
        raise ToolError("Give project as 'group/name' (e.g. 'gitlab-org/gitlab-runner'), a numeric id or a "
                        "gitlab.com URL.")
    if text.isdigit():
        return {"project": text, "ref": "", "path": "", "kind": ""}
    lowered = text.lower()
    if "github.com" in lowered:
        raise ToolError("That is a GitHub repository; use GitHub_Tool for github.com.")
    ref, path, kind = "", "", ""
    if "://" in text or lowered.startswith(("gitlab.com/", "www.gitlab.com/")):
        parts = urlsplit(text if "://" in text else "https://" + text)
        if (parts.hostname or "").lower() not in ("gitlab.com", "www.gitlab.com"):
            raise ToolError("Only public projects on gitlab.com are supported (not self-hosted GitLab).")
        text = parts.path
    text = text.strip("/")
    if text.endswith(".git"):
        text = text[:-4]
    if "/-/" in text:
        text, rest = text.split("/-/", 1)
        segments = [s for s in rest.split("/") if s]
        if segments:
            kind = segments[0]
            if kind in ("tree", "blob", "raw", "commits") and len(segments) > 1:
                ref = segments[1]
                path = "/".join(segments[2:])
    if not GITLAB_PATH.match(text) or ".." in text:
        raise ToolError(f"{text!r} is not a GitLab project path like 'group/name'.")
    return {"project": text, "ref": ref, "path": path, "kind": kind}


def _gitlab_kind_action(kind: str) -> str:
    return {"tree": "tree", "blob": "file", "raw": "file", "issues": "issues", "work_items": "issues",
            "merge_requests": "merge_requests", "releases": "releases", "tags": "releases",
            "commits": "commits"}.get(kind, "")


def _gitlab_since(value: Any) -> Tuple[Optional[str], Optional[str]]:
    """An ISO 8601 timestamp from '30' / '30d' (days ago) or a date; ``(None, error)`` if unreadable."""
    text = str(value or "").strip()
    if not text:
        return None, None
    match = re.fullmatch(r"(\d{1,5})\s*d?(ays?)?", text.lower())
    if match:
        moment = datetime.now(timezone.utc) - timedelta(days=int(match.group(1)))
        return moment.strftime("%Y-%m-%dT%H:%M:%SZ"), None
    try:
        moment = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return None, "since must be a date like '2024-05-01' or a number of days like '30'."
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=timezone.utc)
    return moment.strftime("%Y-%m-%dT%H:%M:%SZ"), None


def _user(value: Any) -> Optional[str]:
    return value.get("username") if isinstance(value, dict) else None


class GitLab_Tool(BaseTool):
    tool_category = "Software engineering"
    load_with_all = False

    def __init__(self) -> None:
        super().__init__(
            tool_name="GitLab_Tool",
            tool_description=(
                "Reads public GitLab.com projects through the GitLab REST API v4 without a token: search projects, "
                "project overview (description, stars, forks, languages, license, open issues, last activity), "
                "list a directory, read a file, and list issues, merge requests, releases or commits. Accepts "
                "'group/name', numeric ids and gitlab.com URLs. For github.com repositories use GitHub_Tool."),
            tool_version="1.0.0",
            input_types={
                "action": "str - search, project (default), tree, file, issues, merge_requests, releases or "
                          "commits. Inferred from a /-/blob/, /-/tree/, /-/issues ... URL when omitted.",
                "project": "str - 'group/subgroup/name', a numeric project id or a gitlab.com URL.",
                "query": "str - For 'search': words to find projects by name/description, e.g. 'inkscape'.",
                "path": "str - For tree/file/commits: a path in the repository, e.g. 'docs' or 'README.md'.",
                "ref": "str - Branch, tag or commit for tree/file/commits (default: the default branch).",
                "state": "str - issues: opened (default), closed, all; merge_requests: also merged.",
                "labels": "str|list - For issues/merge_requests: only items with all these labels.",
                "search": "str - For issues/merge_requests: words in the title or description.",
                "since": "str - For commits: a date ('2024-05-01') or days ago ('30').",
                "limit": "int - Items to list (default 10, at most 20; tree: at most 100).",
                "file_chars": "int - For 'file': characters to return (default 6000, at most 7000).",
            },
            output_type=("dict - search: {'projects': [...]}; project: {'project': {'path', 'description', "
                         "'stars', 'forks', 'languages', 'license', 'open_issues', 'default_branch', "
                         "'last_activity_at', 'web_url', ...}}; tree: {'entries': [{'name', 'type', 'path'}]}; "
                         "file: {'content', 'truncated', ...}; issues/merge_requests/releases/commits: {'items': "
                         "[...]}; always with 'source'; {'error': ...} on failure."),
            demo_commands=[
                {"command": 'execution = tool.execute(action="project", project="gitlab-org/gitlab-runner")',
                 "description": "Overview of the GitLab Runner project."},
                {"command": 'execution = tool.execute(action="search", query="inkscape")',
                 "description": "Find GitLab.com projects named like Inkscape, most starred first."},
                {"command": 'execution = tool.execute(action="tree", project="inkscape/inkscape", path="src")',
                 "description": "List the src directory."},
                {"command": 'execution = tool.execute(project="https://gitlab.com/gitlab-org/gitlab-runner/-/blob/'
                            'main/README.md")',
                 "description": "Read a file from a gitlab.com blob URL."},
                {"command": 'execution = tool.execute(action="issues", project="gitlab-org/gitlab-runner", '
                            'search="docker timeout", state="all", limit=5)',
                 "description": "Issues about Docker timeouts."},
                {"command": 'execution = tool.execute(action="commits", project="gitlab-org/gitlab-runner", '
                            'since="14")',
                 "description": "Commits of the last two weeks on the default branch."},
            ],
            user_metadata={
                "limitation": ("Read-only and gitlab.com only (no self-hosted instances, no private projects "
                               "without GITLAB_TOKEN). Unauthenticated requests are rate limited per IP, project "
                               "search most strictly; some fields (e.g. repository size) need a token. Files are "
                               "clipped; binary files are not shown."),
                "best_practice": ("Start with action='project' to learn the default branch and languages, then "
                                  "'tree' and 'file' to read code. Pass a full gitlab.com URL when you have one. "
                                  "Optional GITLAB_TOKEN (read_api) raises the rate limits."),
            },
        )

    # ------------------------------------------------------------------ #
    def execute(self, action: str = "", project: Any = "", query: str = "", path: str = "", ref: str = "",
                state: str = "", labels: Any = None, search: str = "", since: Any = "", limit: Any = None,
                file_chars: Any = 6000) -> Dict[str, Any]:
        action = (action or "").strip().lower().replace("-", "_").replace(" ", "_")
        action = GITLAB_ACTION_ALIASES.get(action, action)
        if action and action not in GITLAB_ACTIONS:
            return error_result(f"Unknown action {action!r}. Use one of: {', '.join(GITLAB_ACTIONS)}.")
        if action == "search" or (not action and query and not project):
            return self._search(query or search, limit)

        try:
            parsed = parse_gitlab_project(project)
        except ToolError as exc:
            return error_result(str(exc))
        action = action or _gitlab_kind_action(parsed["kind"]) or "project"
        ref = (ref or parsed["ref"] or "").strip()
        path = (path or parsed["path"] or "").strip().strip("/")
        if ref and not GITLAB_REF.match(ref):
            return error_result("ref must be a branch, tag or commit name.")
        if len(path) > 500 or ".." in path.split("/"):
            return error_result("path must be a relative path inside the repository.")
        base = f"{GITLAB_API}/projects/{quote(parsed['project'], safe='')}"
        try:
            if action == "project":
                return self._project(base, parsed["project"])
            if action == "tree":
                return self._tree(base, parsed["project"], path, ref, limit)
            if action == "file":
                return self._file(base, parsed["project"], path, ref, file_chars)
            if action in ("issues", "merge_requests"):
                return self._issues(action, base, parsed["project"], state, labels, search or query, limit)
            if action == "releases":
                return self._releases(base, parsed["project"], limit)
            return self._commits(base, parsed["project"], path, ref, since, limit)
        except ToolError as exc:
            return error_result(self._explain(str(exc)))

    # ------------------------------------------------------------------ #
    @staticmethod
    def _headers() -> Dict[str, str]:
        token = os.getenv("GITLAB_TOKEN", "").strip()
        return {"PRIVATE-TOKEN": token} if token else {}

    def _explain(self, message: str) -> str:
        if "429" in message and not self._headers():
            return message + (" GitLab.com limits unauthenticated requests; a GITLAB_TOKEN (read_api) raises the "
                              "limit.")
        if "404" in message:
            return message + (" Check the project path ('group/name'), ref and file path; private projects are "
                              "not visible.")
        return message

    def _get(self, url: str, params: Optional[Dict[str, Any]] = None, as_json: bool = True,
             cache_ttl: float = 300) -> Any:
        return http_get(url, params=params, headers=self._headers(), as_json=as_json, cache_ttl=cache_ttl)

    def _search(self, query: Any, limit: Any) -> Dict[str, Any]:
        query = " ".join(str(query or "").split())[:100]
        if len(query) < 2:
            return error_result("Give query (at least 2 characters) to search GitLab.com projects.")
        limit = _int(limit, 10, 1, 20)
        params = {"search": query, "order_by": "star_count", "sort": "desc", "per_page": limit, "simple": "true"}
        try:
            data = self._get(f"{GITLAB_API}/projects", params=params, cache_ttl=600)
        except ToolError as exc:
            return error_result(self._explain(str(exc)))
        if not isinstance(data, list):
            return error_result("GitLab returned an unexpected response.")
        projects = []
        for item in data[:limit]:
            if not isinstance(item, dict):
                continue
            projects.append({key: value for key, value in {
                "path": item.get("path_with_namespace"),
                "id": item.get("id"),
                "description": clip(" ".join(str(item.get("description") or "").split()), 200),
                "stars": item.get("star_count"),
                "forks": item.get("forks_count"),
                "last_activity_at": item.get("last_activity_at"),
                "default_branch": item.get("default_branch"),
                "topics": item.get("topics") or None,
                "web_url": item.get("web_url"),
            }.items() if value not in (None, "")})
        output: Dict[str, Any] = {"action": "search", "query": query, "count": len(projects), "projects": projects,
                                  "source": f"{GITLAB_API}/projects?search=..."}
        if not projects:
            output["note"] = "No public GitLab.com projects matched; try a shorter or different name."
        return output

    def _project(self, base: str, name: str) -> Dict[str, Any]:
        data = self._get(base, params={"license": "true"}, cache_ttl=600)
        if not isinstance(data, dict) or data.get("id") is None:
            raise ToolError("GitLab returned an unexpected response for the project.")
        notes: List[str] = []
        languages: Any = None
        open_issues: Any = data.get("open_issues_count")
        try:
            languages = self._get(f"{base}/languages", cache_ttl=3600)
        except ToolError as exc:
            notes.append(f"languages unavailable: {exc}")
        if open_issues is None and data.get("issues_enabled", True) is not False and time_left(30) > 6:
            try:
                stats = self._get(f"{base}/issues_statistics", cache_ttl=600)
                open_issues = ((stats or {}).get("statistics") or {}).get("counts", {}).get("opened")
            except (ToolError, AttributeError) as exc:
                notes.append(f"issue count unavailable: {exc}")
        license_info = data.get("license") if isinstance(data.get("license"), dict) else {}
        namespace = data.get("namespace") if isinstance(data.get("namespace"), dict) else {}
        project = {
            "id": data.get("id"),
            "path": data.get("path_with_namespace") or name,
            "name": data.get("name"),
            "namespace": namespace.get("full_path"),
            "description": clip(" ".join(str(data.get("description") or "").split()), 600),
            "web_url": data.get("web_url"),
            "stars": data.get("star_count"),
            "forks": data.get("forks_count"),
            "open_issues": open_issues,
            "default_branch": data.get("default_branch"),
            "languages": languages if isinstance(languages, dict) and languages else None,
            "license": license_info.get("name") or license_info.get("key"),
            "topics": data.get("topics") or data.get("tag_list") or None,
            "visibility": data.get("visibility"),
            "archived": data.get("archived"),
            "created_at": data.get("created_at"),
            "last_activity_at": data.get("last_activity_at"),
            "readme_url": data.get("readme_url"),
            "http_url_to_repo": data.get("http_url_to_repo"),
            "forked_from": (data.get("forked_from_project") or {}).get("path_with_namespace")
            if isinstance(data.get("forked_from_project"), dict) else None,
        }
        output: Dict[str, Any] = {"action": "project",
                                  "project": {k: v for k, v in project.items() if v not in (None, "", [])},
                                  "source": base}
        if notes:
            output["notes"] = notes
        return output

    def _tree(self, base: str, name: str, path: str, ref: str, limit: Any) -> Dict[str, Any]:
        per_page = _int(limit, 100, 1, 100)
        params: Dict[str, Any] = {"per_page": per_page}
        if path:
            params["path"] = path
        if ref:
            params["ref"] = ref
        data = self._get(f"{base}/repository/tree", params=params)
        if not isinstance(data, list):
            raise ToolError("GitLab returned an unexpected response for the tree.")
        entries = [{"name": e.get("name"), "type": "dir" if e.get("type") == "tree" else
                    ("submodule" if e.get("type") == "commit" else "file"), "path": e.get("path")}
                   for e in data if isinstance(e, dict)]
        entries.sort(key=lambda e: (e["type"] != "dir", str(e["name"]).lower()))
        output: Dict[str, Any] = {"action": "tree", "project": name, "ref": ref or "(default branch)",
                                  "path": path or "/", "count": len(entries), "entries": entries,
                                  "source": f"{base}/repository/tree"}
        if not entries:
            output["note"] = "Empty: the path may be a file (use action='file') or not exist on this ref."
        elif len(entries) >= per_page:
            output["note"] = f"Only the first {per_page} entries are listed."
        return output

    def _file(self, base: str, name: str, path: str, ref: str, file_chars: Any) -> Dict[str, Any]:
        if not path:
            raise ToolError("Give path, the file to read, e.g. path='README.md' (use action='tree' to list files).")
        limit = _int(file_chars, 6000, 200, 7000)
        params = {"ref": ref} if ref else None
        content = self._get(f"{base}/repository/files/{quote(path, safe='')}/raw", params=params, as_json=False,
                            cache_ttl=600)
        content = str(content or "")
        web_ref = ref or "HEAD"
        output: Dict[str, Any] = {"action": "file", "project": name, "path": path, "ref": ref or "(default branch)",
                                  "web_url": f"{GITLAB}/{name}/-/blob/{web_ref}/{path}"}
        if "\x00" in content[:8000]:
            output.update({"binary": True, "size_chars": len(content),
                           "note": "This looks like a binary file; its content is not shown."})
        else:
            output.update({"content": clip(content, limit), "size_chars": len(content),
                           "lines": content.count("\n") + (1 if content and not content.endswith("\n") else 0),
                           "truncated": len(content) > limit})
        output["source"] = f"{base}/repository/files/.../raw"
        return output

    def _issues(self, action: str, base: str, name: str, state: Any, labels: Any, search: Any,
                limit: Any) -> Dict[str, Any]:
        limit = _int(limit, 10, 1, 20)
        state = (str(state or "").strip().lower() or "opened")
        aliases = {"open": "opened", "close": "closed", "merge": "merged", "any": "all"}
        state = aliases.get(state, state)
        allowed = ("opened", "closed", "all") if action == "issues" else ("opened", "closed", "merged", "locked",
                                                                          "all")
        if state not in allowed:
            return error_result(f"state must be one of: {', '.join(allowed)}.")
        params: Dict[str, Any] = {"per_page": limit, "order_by": "updated_at", "sort": "desc"}
        if state != "all":
            params["state"] = state
        label_list = _str_list(labels)[:10]
        if label_list:
            params["labels"] = ",".join(label_list)
        search = " ".join(str(search or "").split())[:200]
        if search:
            params["search"] = search
        data = self._get(f"{base}/{action}", params=params, cache_ttl=180)
        if not isinstance(data, list):
            raise ToolError("GitLab returned an unexpected response.")
        items = []
        for item in data[:limit]:
            if not isinstance(item, dict):
                continue
            entry = {
                "iid": item.get("iid"),
                "title": item.get("title"),
                "state": item.get("state"),
                "author": _user(item.get("author")),
                "labels": item.get("labels") or None,
                "created_at": item.get("created_at"),
                "updated_at": item.get("updated_at"),
                "comments": item.get("user_notes_count"),
                "upvotes": item.get("upvotes") or None,
                "web_url": item.get("web_url"),
                "description": clip(" ".join(str(item.get("description") or "").split()), 200),
            }
            if action == "merge_requests":
                entry.update({"source_branch": item.get("source_branch"), "target_branch": item.get("target_branch"),
                              "draft": item.get("draft") or None, "merged_at": item.get("merged_at")})
            else:
                entry["closed_at"] = item.get("closed_at")
            items.append({k: v for k, v in entry.items() if v not in (None, "", [])})
        output: Dict[str, Any] = {"action": action, "project": name, "state": state, "count": len(items),
                                  "items": items, "source": f"{base}/{action}"}
        if search:
            output["search"] = search
        if label_list:
            output["labels"] = label_list
        if not items:
            output["note"] = "Nothing matched; try state='all', fewer labels or other search words."
        return output

    def _releases(self, base: str, name: str, limit: Any) -> Dict[str, Any]:
        limit = _int(limit, 10, 1, 20)
        data = self._get(f"{base}/releases", params={"per_page": limit}, cache_ttl=600)
        if not isinstance(data, list):
            raise ToolError("GitLab returned an unexpected response for releases.")
        body_chars = max(200, min(800, 6000 // limit))
        items = []
        for item in data[:limit]:
            if not isinstance(item, dict):
                continue
            links = item.get("_links") if isinstance(item.get("_links"), dict) else {}
            items.append({k: v for k, v in {
                "tag_name": item.get("tag_name"),
                "name": item.get("name") if item.get("name") != item.get("tag_name") else None,
                "released_at": item.get("released_at"),
                "author": _user(item.get("author")),
                "upcoming": item.get("upcoming_release") or None,
                "notes": clip(str(item.get("description") or "").strip(), body_chars),
                "web_url": links.get("self"),
            }.items() if v not in (None, "")})
        output: Dict[str, Any] = {"action": "releases", "project": name, "count": len(items), "items": items,
                                  "source": f"{base}/releases"}
        if not items:
            output["note"] = "This project has no GitLab releases; tags may still exist."
        return output

    def _commits(self, base: str, name: str, path: str, ref: str, since: Any, limit: Any) -> Dict[str, Any]:
        limit = _int(limit, 10, 1, 20)
        params: Dict[str, Any] = {"per_page": limit}
        if ref:
            params["ref_name"] = ref
        if path:
            params["path"] = path
        since_iso, problem = _gitlab_since(since)
        if problem:
            return error_result(problem)
        if since_iso:
            params["since"] = since_iso
        data = self._get(f"{base}/repository/commits", params=params, cache_ttl=180)
        if not isinstance(data, list):
            raise ToolError("GitLab returned an unexpected response for commits.")
        items = [{k: v for k, v in {
            "sha": item.get("short_id"),
            "title": clip(item.get("title"), 200),
            "author": item.get("author_name"),
            "date": item.get("authored_date") or item.get("created_at"),
            "web_url": item.get("web_url"),
        }.items() if v not in (None, "")} for item in data[:limit] if isinstance(item, dict)]
        output: Dict[str, Any] = {"action": "commits", "project": name, "ref": ref or "(default branch)",
                                  "count": len(items), "items": items, "source": f"{base}/repository/commits"}
        if path:
            output["path"] = path
        if since_iso:
            output["since"] = since_iso
        if not items:
            output["note"] = "No commits matched; check ref, path or since."
        return output
