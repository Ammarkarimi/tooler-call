"""StackOverflow_Search_Tool: questions and their best answers from Stack Overflow (Stack Exchange API 2.3).

No key is needed: without one Stack Exchange allows 300 requests a day per IP address. A free app key
(``STACKEXCHANGE_KEY``, from stackapps.com) raises that to 10,000. One search costs two requests (questions, then
their answers); results are cached for an hour.

Content on Stack Overflow is licensed CC BY-SA: every answer comes back with its author and link for attribution.
"""

from __future__ import annotations

import html
import math
import os
import re
import threading
import time
from typing import Any, Dict, List, Optional, Tuple

import requests
from bs4 import BeautifulSoup, NavigableString, Tag

from .base import BaseTool, time_left
from .github_api import USER_AGENT

API = "https://api.stackexchange.com/2.3"
SITES = {"stackoverflow", "serverfault", "superuser", "askubuntu", "unix", "dba", "security", "softwareengineering",
         "codereview", "devops", "datascience", "stats", "math", "webapps", "android", "apple", "gis", "tex"}
LICENSE = "CC BY-SA 4.0: credit the author and link to the post when reusing it."
MAX_RESULTS = 5
ANSWER_CHARS = 2500
QUESTION_CHARS = 700
CACHE_TTL = 3600.0

# Parts of error messages that only match one machine: paths, line numbers, addresses, ids, quoted values.
NOISE = [
    re.compile(r"File \"[^\"]+\", line \d+(, in \S+)?"),
    re.compile(r"(?:[A-Za-z]:)?(?:[\\/][\w.@~+-]+){2,}(?::\d+(?::\d+)?)?"),  # paths, with :line:col
    re.compile(r"\b0x[0-9a-fA-F]{4,}\b"),
    re.compile(r"\b[0-9a-f]{12,}\b"),
    re.compile(r"\b\d{5,}\b"),
    re.compile(r"\bline \d+\b"),
    re.compile(r"\bat \S+\(\S*\)"),  # JavaScript/Java stack frames
]
TRACEBACK_HEAD = re.compile(r"^\s*(Traceback \(most recent call last\):|at\s|File \"|\^+\s*$|~+\s*$)")
WORD = re.compile(r"[\w#+.'-]+")


def clean_query(text: str, max_words: int = 18) -> str:
    """The searchable part of a question or error: the error line of a traceback, without local details."""
    lines = [line.strip() for line in (text or "").strip().splitlines() if line.strip()]
    if len(lines) > 3:
        # A pasted traceback: the last line names the error; frames and source lines only add noise.
        meaningful = [line for line in lines if not TRACEBACK_HEAD.match(line)]
        errors = [line for line in meaningful if re.match(r"^[\w.]*(Error|Exception|Warning)\b|^error\b", line, re.I)]
        lines = errors[-1:] or meaningful[-1:] or lines[-1:]
    query = " ".join(lines)
    for pattern in NOISE:
        query = pattern.sub(" ", query)
    query = re.sub(r"(['\"`])[^'\"`]{25,}\1", " ", query)  # long quoted values (data, not the error)
    words = WORD.findall(query)[:max_words]
    while words and words[-1].lower() in ("at", "in", "on", "from", "of", "to", "the", "a"):
        words.pop()
    return " ".join(words).strip(" .")


def html_to_text(markup: str, limit: int) -> str:
    """Stack Exchange HTML as plain text, keeping code blocks fenced and trimming prose before code."""
    soup = BeautifulSoup(markup or "", "html.parser")
    parts: List[str] = []

    def inline(node: Any) -> str:
        if isinstance(node, NavigableString):
            return str(node)
        if not isinstance(node, Tag):
            return ""
        if node.name == "code":
            return f"`{node.get_text()}`"
        if node.name == "a" and node.get("href") and node.get_text(strip=True):
            text = "".join(inline(child) for child in node.children)
            href = node["href"]
            return text if text.strip() == href else f"{text} ({href})"
        if node.name == "br":
            return "\n"
        if node.name == "img":
            return f"[image: {node.get('alt') or node.get('src', '')}]"
        return "".join(inline(child) for child in node.children)

    def block(node: Any) -> None:
        if isinstance(node, NavigableString):
            if node.strip():
                parts.append(node.strip())
            return
        if not isinstance(node, Tag):
            return
        if node.name == "pre":
            parts.append("```\n" + node.get_text().rstrip("\n") + "\n```")
        elif node.name in ("ul", "ol"):
            items = [f"{f'{i}.' if node.name == 'ol' else '-'} " + " ".join(inline(item).split())
                     for i, item in enumerate(node.find_all("li", recursive=False), 1)]
            if items:
                parts.append("\n".join(items))
        elif node.name == "blockquote":
            text = " ".join(inline(node).split())
            if text:
                parts.append("> " + text)
        elif node.name in ("p", "h1", "h2", "h3", "h4", "h5", "h6"):
            text = re.sub(r"[ \t]+", " ", inline(node)).strip()
            if text:
                parts.append(("**" + text + "**") if node.name.startswith("h") else text)
        elif node.name == "hr":
            parts.append("---")
        elif node.name in ("div", "section", "table", "tbody"):
            for child in node.children:
                block(child)
        else:
            text = " ".join(inline(node).split())
            if text:
                parts.append(text)

    for child in soup.children:
        block(child)
    text = "\n\n".join(parts)
    if len(text) <= limit:
        return text
    cut = text[:limit]
    if cut.count("```") % 2:  # ends inside a code block: keep its whole lines and close it
        return cut[:cut.rfind("\n")].rstrip() + "\n# …\n```\n…"
    return cut.rstrip() + "\n…"


class StackExchange:
    """GETs to the Stack Exchange API with a key if configured, an hour of caching, and its error format."""

    _cache: Dict[str, Tuple[float, Any]] = {}
    _lock = threading.Lock()
    _backoff_until = 0.0

    def __init__(self, remaining, session: Optional[requests.Session] = None) -> None:
        self.remaining = remaining
        self.session = session or requests.Session()
        self.session.headers.update({"User-Agent": USER_AGENT, "Accept": "application/json"})
        self.key = os.getenv("STACKEXCHANGE_KEY") or None
        self.quota_remaining: Optional[int] = None

    def get(self, path: str, **params: Any) -> Dict[str, Any]:
        params = {k: v for k, v in params.items() if v not in (None, "")}
        cache_key = path + "?" + "&".join(f"{k}={params[k]}" for k in sorted(params))
        with self._lock:
            hit = self._cache.get(cache_key)
            if hit and time.monotonic() - hit[0] < CACHE_TTL:
                return hit[1]
            wait = StackExchange._backoff_until - time.monotonic()
        if wait > 0:
            if wait > min(10.0, self.remaining() - 5):
                raise RuntimeError(f"Stack Exchange asked clients to wait {wait:.0f} s before the next request.")
            time.sleep(wait)
        if self.remaining() < 3:
            raise requests.Timeout("out of time")
        if self.key:
            params["key"] = self.key
        response = self.session.get(API + path, params=params, timeout=max(2.0, min(15.0, self.remaining() - 2)))
        try:
            data = response.json()
        except ValueError:
            response.raise_for_status()
            raise RuntimeError(f"Stack Exchange returned HTTP {response.status_code} without JSON.") from None
        if data.get("backoff"):
            with self._lock:
                StackExchange._backoff_until = time.monotonic() + float(data["backoff"])
        if "quota_remaining" in data:
            self.quota_remaining = data["quota_remaining"]
        if data.get("error_id"):
            message = data.get("error_message") or data.get("error_name") or "unknown error"
            if data.get("error_name") in ("throttle_violation", "quota_exceeded") or data.get("error_id") == 502:
                hint = "" if self.key else (" Without a key the limit is 300 requests a day per server; a free "
                                            "STACKEXCHANGE_KEY raises it to 10,000.")
                raise RuntimeError(f"Stack Exchange rate limit: {message}.{hint}")
            if data.get("error_name") == "bad_parameter" and "key" in message.lower():
                raise RuntimeError("STACKEXCHANGE_KEY was rejected by Stack Exchange; check it in Settings.")
            raise RuntimeError(f"Stack Exchange error: {message}")
        with self._lock:
            if len(self._cache) > 500:
                self._cache.clear()
            self._cache[cache_key] = (time.monotonic(), data)
        return data


class StackOverflow_Search_Tool(BaseTool):
    tool_category = "Software engineering"
    load_with_all = False

    def __init__(self, model_string: Optional[str] = None) -> None:
        super().__init__(
            tool_name="StackOverflow_Search_Tool",
            tool_description=(
                "Searches Stack Overflow for questions matching a programming question or an error message (a "
                "pasted traceback works) and returns the best matches with their accepted and top-voted answers, "
                "including code, vote counts, authors and links. Use it to find known causes and fixes for errors "
                "and how-to answers for languages, libraries and tools."),
            tool_version="1.0.0",
            input_types={
                "query": "str - The question, error message or traceback to search for.",
                "tags": "str - Comma-separated tags that must all apply, e.g. 'python,pandas' (optional).",
                "max_results": f"int - Number of questions to return, 1 to {MAX_RESULTS} (optional, default 3).",
                "site": "str - Another Stack Exchange site such as 'serverfault' or 'superuser' (optional).",
            },
            output_type=("dict - {'query': the search used, 'results': [{'title', 'link', 'score', 'tags', "
                         "'answer_count', 'question', 'answers': [{'accepted', 'score', 'author', 'link', "
                         "'text'}]}], 'license'}."),
            demo_commands=[
                {"command": "execution = tool.execute(query=\"TypeError: 'NoneType' object is not subscriptable\", "
                            "tags='python')",
                 "description": "Find the usual causes of a Python error."},
                {"command": "execution = tool.execute(query='How to undo the last git commit but keep the changes')",
                 "description": "A how-to question."},
            ],
            user_metadata={
                "limitations": [
                    "Answers can be outdated: check the answer date and the library version it assumes.",
                    "Stack Exchange allows 300 searches' worth of requests a day per server without a key.",
                ],
                "best_practices": [
                    "Give the error type and message, not the whole log; add a language or library tag.",
                    "Prefer accepted or high-scoring answers, and say which answer a fix comes from.",
                ],
            },
            model_string=model_string,
        )

    def execute(self, query: str = "", tags: str = "", max_results: Any = 3, site: str = "") -> Dict[str, Any]:
        cleaned = clean_query(query)
        if not cleaned:
            return {"error": "Give a question or error message to search for."}
        try:
            count = max(1, min(MAX_RESULTS, int(max_results or 3)))
        except (TypeError, ValueError):
            count = 3
        site = (site or "stackoverflow").strip().lower().replace(".com", "").replace(".stackexchange", "")
        if site not in SITES:
            return {"error": f"Unknown site '{site}'. Use one of: {', '.join(sorted(SITES))}."}
        tag_list = [t.strip().lower().replace(" ", "-") for t in re.split(r"[,;]", tags or "") if t.strip()][:5]
        deadline = time.monotonic() + max(8.0, min(time_left(40.0) - 2.0, 40.0))
        api = StackExchange(lambda: deadline - time.monotonic())
        notes: List[str] = []
        try:
            questions, used = self._search(api, cleaned, tag_list, site, count, notes)
            if not questions:
                return {"query": used, "results": [], "site": site,
                        "notes": notes + ["No matching questions. Try fewer words or different tags."]}
            answers = self._answers(api, [q["question_id"] for q in questions], site)
        except (requests.RequestException, RuntimeError) as exc:
            return {"query": cleaned, "error": str(exc)}
        results = []
        for question in questions:
            chosen = self._pick_answers(answers.get(question["question_id"], []), question.get("accepted_answer_id"))
            results.append({
                "title": html.unescape(question.get("title", "")),
                "link": question.get("link"),
                "score": question.get("score", 0),
                "tags": question.get("tags", []),
                "answer_count": question.get("answer_count", 0),
                "asked": _date(question.get("creation_date")),
                "question": html_to_text(question.get("body", ""), QUESTION_CHARS),
                "answers": [{
                    "accepted": bool(a.get("is_accepted")),
                    "score": a.get("score", 0),
                    "author": html.unescape((a.get("owner") or {}).get("display_name", "unknown")),
                    "answered": _date(a.get("creation_date")),
                    "last_edited": _date(a.get("last_edit_date")),
                    "link": f"https://{_host(site)}/a/{a['answer_id']}",
                    "text": html_to_text(a.get("body", ""), ANSWER_CHARS),
                } for a in chosen],
            })
        output: Dict[str, Any] = {"query": used, "site": site, "results": results, "license": LICENSE}
        if tag_list:
            output["tags"] = tag_list
        if api.quota_remaining is not None and api.quota_remaining < 50:
            notes.append(f"Only {api.quota_remaining} Stack Exchange requests are left today for this server.")
        if notes:
            output["notes"] = notes
        return output

    @staticmethod
    def _search(api: StackExchange, query: str, tags: List[str], site: str, count: int,
                notes: List[str]) -> Tuple[List[Dict[str, Any]], str]:
        common = {"site": site, "filter": "withbody", "pagesize": min(10, count * 3)}
        tagged = ";".join(tags)
        attempts = [query]
        words = query.split()
        if len(words) > 8:
            attempts.append(" ".join(words[:8]))
        for attempt in attempts:
            data = api.get("/search/advanced", q=attempt, tagged=tagged, order="desc", sort="relevance", **common)
            items = data.get("items") or []
            if items:
                if attempt != query:
                    notes.append(f"No results for the full query; searched for '{attempt}'.")
                return _rank(items)[:count], attempt
        # Last resort: questions whose titles look like the query.
        data = api.get("/similar", title=query[:150], tagged=tagged, order="desc", sort="relevance", **common)
        items = data.get("items") or []
        if items:
            notes.append("No direct matches; these questions have similar titles.")
        return _rank(items)[:count], query

    @staticmethod
    def _answers(api: StackExchange, ids: List[int], site: str) -> Dict[int, List[Dict[str, Any]]]:
        data = api.get(f"/questions/{';'.join(str(i) for i in ids)}/answers", site=site, filter="withbody",
                       order="desc", sort="votes", pagesize=100)
        grouped: Dict[int, List[Dict[str, Any]]] = {}
        for answer in data.get("items") or []:
            grouped.setdefault(answer["question_id"], []).append(answer)
        return grouped

    @staticmethod
    def _pick_answers(answers: List[Dict[str, Any]], accepted_id: Optional[int]) -> List[Dict[str, Any]]:
        """The accepted answer and the top-voted one (if different), else the two top-voted."""
        ranked = sorted(answers, key=lambda a: -a.get("score", 0))
        accepted = [a for a in ranked if a.get("answer_id") == accepted_id or a.get("is_accepted")][:1]
        others = [a for a in ranked if a not in accepted and a.get("score", 0) >= 0]
        if accepted:
            return accepted + [a for a in others[:1] if a.get("score", 0) > accepted[0].get("score", 0)]
        return others[:2]


def _rank(items: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """Relevance order, adjusted so well-answered, high-scoring questions beat near-identical unanswered ones."""
    def key(pair: Tuple[int, Dict[str, Any]]) -> float:
        position, question = pair
        answered = bool(question.get("accepted_answer_id")) or bool(question.get("is_answered"))
        votes = math.log2(1 + max(0, question.get("score", 0)))
        return position - 1.2 * votes - (2.0 if answered else 0.0) + (6.0 if not question.get("answer_count") else 0)
    return [q for _, q in sorted(enumerate(items), key=key)]


def _date(timestamp: Any) -> Optional[str]:
    if not timestamp:
        return None
    return time.strftime("%Y-%m-%d", time.gmtime(int(timestamp)))


def _host(site: str) -> str:
    return f"{site}.com" if site in ("stackoverflow", "serverfault", "superuser", "askubuntu") \
        else f"{site}.stackexchange.com"


__all__ = ["StackOverflow_Search_Tool", "clean_query", "html_to_text"]
