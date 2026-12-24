"""Shared helpers for the extra tool cards in this package.

Every module in ``tooler/tools/extra`` uses these instead of its own copies:

* :func:`http_get` / :func:`http_post`: requests to fixed public APIs, with a timeout that fits the tool call's
  time budget, a short in-memory cache for GETs, and errors raised as :class:`ToolError` with a readable message.
* :func:`fetch_public_url`: fetches a URL a *user or model* supplied. It refuses non-HTTP(S) schemes and hosts that
  resolve to private, loopback, link-local or reserved addresses (on every redirect hop), and caps the body size.
* :func:`ask_llm`: one call to the solver's OpenAI model, optionally with a Pydantic response schema.
* :func:`error_result` and :func:`clip`: a uniform error shape and text trimming for results.

Tools return plain JSON-serializable data (dicts, lists, strings). They never raise to the executor: catch
:class:`ToolError` (and other expected failures) in ``execute`` and return ``error_result(...)``.
"""

from __future__ import annotations

import http.cookiejar
import ipaddress
import json
import socket
import threading
import time
from typing import Any, Dict, Iterable, List, Mapping, Optional, Tuple, Type, Union
from urllib.parse import urljoin, urlsplit

import requests

from ..base import time_left

USER_AGENT = "tooler-call/0.1 (research prototype; +https://tooler-call.vercel.app)"

# The categories the apps group tools by. Every tool sets ``tool_category`` to one of these.
CATEGORIES = [
    "Software engineering",
    "Packages",
    "Security",
    "Web",
    "Research",
    "Knowledge",
    "Data",
    "Math",
    "Text",
    "Geo & weather",
    "Finance",
    "Vision",
    "General",
]

DEFAULT_TIMEOUT = 15.0
MAX_BODY_BYTES = 2_000_000

class _NoCookies(http.cookiejar.DefaultCookiePolicy):
    """One session serves every user's requests, so it must not carry cookies from one call to the next."""

    def set_ok(self, cookie, request):  # noqa: D401 - cookiejar API
        return False

    def return_ok(self, cookie, request):
        return False


_session = requests.Session()
_session.headers.update({"User-Agent": USER_AGENT})
_session.cookies.set_policy(_NoCookies())
_cache: Dict[str, Tuple[float, Any]] = {}
_cache_lock = threading.Lock()


class ToolError(Exception):
    """An expected failure with a message that can be shown to the model as is."""


def error_result(message: str, **extra: Any) -> Dict[str, Any]:
    """The shape every extra tool uses to report a failure: ``{"error": message, ...}``."""
    return {"error": message, **extra}


def clip(text: Any, limit: int = 4000) -> str:
    """``text`` as a string of at most ``limit`` characters, marking the cut."""
    text = "" if text is None else str(text)
    return text if len(text) <= limit else text[: max(0, limit - 1)].rstrip() + "…"


def request_timeout(timeout: Optional[float] = None) -> float:
    """A per-request timeout that leaves the tool call two seconds to format its result."""
    wanted = timeout or DEFAULT_TIMEOUT
    return max(1.0, min(wanted, time_left(wanted + 2.0) - 2.0))


def _cache_key(method: str, url: str, params: Optional[Mapping[str, Any]], headers: Optional[Mapping[str, str]],
               as_json: bool) -> str:
    return json.dumps([method, url, sorted((params or {}).items()), sorted((headers or {}).items()), as_json],
                      default=str)


def _cache_get(key: str) -> Any:
    with _cache_lock:
        hit = _cache.get(key)
        if hit and hit[0] > time.monotonic():
            return hit[1]
        if hit:
            _cache.pop(key, None)
    return None


def _cache_put(key: str, value: Any, ttl: float) -> None:
    if ttl <= 0:
        return
    with _cache_lock:
        if len(_cache) > 512:  # keep the cache small on a serverless instance
            for old in sorted(_cache, key=lambda k: _cache[k][0])[:128]:
                _cache.pop(old, None)
        _cache[key] = (time.monotonic() + ttl, value)


def clear_cache() -> None:
    """Forget cached responses (tests call this between cases)."""
    with _cache_lock:
        _cache.clear()


def _describe_http_error(response: requests.Response, url: str) -> str:
    host = urlsplit(url).netloc
    if response.status_code == 404:
        return f"Not found ({host} answered 404)."
    if response.status_code == 429:
        return f"{host} is rate limiting requests (429). Try again in a minute."
    if response.status_code in (401, 403):
        return f"{host} refused the request ({response.status_code})."
    if response.status_code >= 500:
        return f"{host} had a server error ({response.status_code}). Try again later."
    snippet = clip(response.text, 200).replace("\n", " ")
    return f"{host} answered {response.status_code}: {snippet}"


def http_get(url: str, params: Optional[Mapping[str, Any]] = None, headers: Optional[Mapping[str, str]] = None,
             timeout: Optional[float] = None, as_json: bool = True, cache_ttl: float = 300.0,
             ok_statuses: Iterable[int] = (200,)) -> Any:
    """GET a fixed public API endpoint and return its JSON (or text with ``as_json=False``).

    Raises :class:`ToolError` on timeouts, connection failures, other statuses than ``ok_statuses`` and bad JSON.
    Successful responses are cached for ``cache_ttl`` seconds (0 turns the cache off).
    """
    key = _cache_key("GET", url, params, headers, as_json)
    cached = _cache_get(key)
    if cached is not None:
        return cached
    try:
        response = _session.get(url, params=params, headers=dict(headers or {}), timeout=request_timeout(timeout))
    except requests.Timeout:
        raise ToolError(f"{urlsplit(url).netloc} did not answer in time.") from None
    except requests.RequestException as exc:
        raise ToolError(f"Could not reach {urlsplit(url).netloc}: {type(exc).__name__}.") from None
    if response.status_code not in tuple(ok_statuses):
        raise ToolError(_describe_http_error(response, url))
    if as_json:
        try:
            value = response.json()
        except ValueError:
            raise ToolError(f"{urlsplit(url).netloc} did not return JSON.") from None
    else:
        value = response.text
    _cache_put(key, value, cache_ttl)
    return value


def http_post(url: str, data: Any = None, json_body: Any = None, headers: Optional[Mapping[str, str]] = None,
              timeout: Optional[float] = None, as_json: bool = True, ok_statuses: Iterable[int] = (200,)) -> Any:
    """POST to a fixed public API endpoint (form ``data`` or ``json_body``); same errors as :func:`http_get`."""
    try:
        response = _session.post(url, data=data, json=json_body, headers=dict(headers or {}),
                                 timeout=request_timeout(timeout))
    except requests.Timeout:
        raise ToolError(f"{urlsplit(url).netloc} did not answer in time.") from None
    except requests.RequestException as exc:
        raise ToolError(f"Could not reach {urlsplit(url).netloc}: {type(exc).__name__}.") from None
    if response.status_code not in tuple(ok_statuses):
        raise ToolError(_describe_http_error(response, url))
    if not as_json:
        return response.text
    try:
        return response.json()
    except ValueError:
        raise ToolError(f"{urlsplit(url).netloc} did not return JSON.") from None


# --------------------------------------------------------------------------- #
# URLs supplied by users or models
# --------------------------------------------------------------------------- #
def _resolve(host: str) -> List[str]:
    try:
        return sorted({info[4][0] for info in socket.getaddrinfo(host, None)})
    except socket.gaierror:
        raise ToolError(f"The host {host} could not be resolved.") from None


def is_public_address(address: str) -> bool:
    ip = ipaddress.ip_address(address.split("%", 1)[0])
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped:
        ip = ip.ipv4_mapped
    return not (ip.is_private or ip.is_loopback or ip.is_link_local or ip.is_reserved or ip.is_multicast
                or ip.is_unspecified)


def check_public_url(url: str) -> str:
    """``url`` if it is http(s) and its host resolves only to public addresses; raises :class:`ToolError` otherwise."""
    url = (url or "").strip()
    if not url:
        raise ToolError("No URL was given.")
    if "://" not in url:
        url = "https://" + url
    parts = urlsplit(url)
    if parts.scheme not in ("http", "https"):
        raise ToolError(f"Only http and https URLs are supported, not {parts.scheme}.")
    host = parts.hostname
    if not host:
        raise ToolError(f"{url} has no host name.")
    if host.lower() in ("localhost",) or host.lower().endswith((".local", ".internal", ".localhost")):
        raise ToolError("Local and internal hosts cannot be fetched.")
    for address in _resolve(host):
        if not is_public_address(address):
            raise ToolError("That host resolves to a private or reserved address, which cannot be fetched.")
    return url


class FetchResult:
    """What :func:`fetch_public_url` returns."""

    def __init__(self, url: str, status: int, headers: Dict[str, str], body: bytes, redirects: List[Dict[str, Any]],
                 elapsed_ms: int, truncated: bool) -> None:
        self.url = url
        self.status = status
        self.headers = headers
        self.body = body
        self.redirects = redirects
        self.elapsed_ms = elapsed_ms
        self.truncated = truncated

    def text(self, limit: Optional[int] = None) -> str:
        encoding = "utf-8"
        content_type = self.headers.get("content-type", "")
        if "charset=" in content_type:
            encoding = content_type.split("charset=", 1)[1].split(";", 1)[0].strip() or "utf-8"
        text = self.body.decode(encoding, errors="replace")
        return text if limit is None else clip(text, limit)


def fetch_public_url(url: str, method: str = "GET", headers: Optional[Mapping[str, str]] = None,
                     max_bytes: int = MAX_BODY_BYTES, max_redirects: int = 5,
                     timeout: Optional[float] = None) -> FetchResult:
    """Fetch a user- or model-supplied URL safely: every hop is checked with :func:`check_public_url`.

    Returns a :class:`FetchResult` for any HTTP status (callers decide what a 404 means). Raises :class:`ToolError`
    for refused URLs, too many redirects, timeouts and connection failures.
    """
    method = method.upper()
    if method not in ("GET", "HEAD"):
        raise ToolError("Only GET and HEAD requests are supported.")
    current = check_public_url(url)
    redirects: List[Dict[str, Any]] = []
    started = time.monotonic()
    for _ in range(max_redirects + 1):
        try:
            response = _session.request(method, current, headers=dict(headers or {}), allow_redirects=False,
                                        stream=True, timeout=request_timeout(timeout))
        except requests.Timeout:
            raise ToolError(f"{urlsplit(current).netloc} did not answer in time.") from None
        except requests.exceptions.SSLError:
            raise ToolError(f"The TLS certificate of {urlsplit(current).netloc} could not be verified.") from None
        except requests.RequestException as exc:
            raise ToolError(f"Could not reach {urlsplit(current).netloc}: {type(exc).__name__}.") from None
        if response.is_redirect or response.status_code in (301, 302, 303, 307, 308):
            location = response.headers.get("location")
            response.close()
            if not location:
                break
            target = urljoin(current, location)
            redirects.append({"status": response.status_code, "from": current, "to": target})
            current = check_public_url(target)
            if response.status_code == 303:
                method = "GET"
            continue
        body = b""
        truncated = False
        if method != "HEAD":
            chunks: List[bytes] = []
            size = 0
            for chunk in response.iter_content(65536):
                chunks.append(chunk)
                size += len(chunk)
                if size >= max_bytes:
                    truncated = True
                    break
            body = b"".join(chunks)[:max_bytes]
        response.close()
        return FetchResult(current, response.status_code, {k.lower(): v for k, v in response.headers.items()},
                           body, redirects, int((time.monotonic() - started) * 1000), truncated)
    raise ToolError(f"More than {max_redirects} redirects starting at {url}.")


# --------------------------------------------------------------------------- #
# LLM calls
# --------------------------------------------------------------------------- #
def ask_llm(model_string: Optional[str], prompt: str, schema: Optional[Type[Any]] = None,
            system_prompt: Optional[str] = None, max_tokens: int = 3000) -> Union[str, Any]:
    """One text-only call to the solver's model. With ``schema`` (a Pydantic model) the parsed object comes back;
    if the model refuses or the output cannot be parsed, a string comes back instead, so check with ``isinstance``.
    """
    from ...engine import create_llm_engine

    engine = create_llm_engine(model_string, is_multimodal=False)
    return engine(prompt, response_format=schema, max_tokens=max_tokens, system_prompt=system_prompt)
