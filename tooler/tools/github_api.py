"""GitHub access for GitHub_Tool: repository names, the REST API, and code snapshots.

* The REST API (``api.github.com``) answers questions about issues, pull
  requests, commits, releases, Actions and users. Without a token GitHub allows
  60 requests an hour per IP address; a free token (``GITHUB_TOKEN``) raises
  that to 5,000.
* Code is read from one archive of the repository (``codeload.github.com``),
  streamed and kept in memory. That costs no API requests, however many files
  are read, and needs no disk.

Only fixed GitHub and OSV hosts are contacted, and owner and repository names
are validated, so the tool cannot be pointed at other servers.
"""

from __future__ import annotations

import os
import re
import tarfile
import threading
import time
from collections import OrderedDict
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, Iterator, List, Optional, Tuple
from urllib.parse import quote

import requests

API = "https://api.github.com"
CODELOAD = "https://codeload.github.com"
RAW = "https://raw.githubusercontent.com"
WEB = "https://github.com"
USER_AGENT = "tooler-call/0.1 (GitHub_Tool; research prototype)"

OWNER_RE = re.compile(r"^[A-Za-z0-9](?:[A-Za-z0-9-]{0,38})$")
NAME_RE = re.compile(r"^[A-Za-z0-9._-]{1,100}$")
URL_RE = re.compile(r"(?:https?://)?(?:www\.)?github\.com[/:]([A-Za-z0-9-]{1,39})/([A-Za-z0-9._-]{1,100})", re.I)

# Snapshot limits: a repository archive is read until one of these is reached.
MAX_ARCHIVE_BYTES = 80 * 1024 * 1024      # compressed bytes downloaded
MAX_TEXT_FILE = 512 * 1024                # larger files are listed but not read
MAX_TEXT_TOTAL = 48 * 1024 * 1024         # text kept in memory per snapshot
MAX_FILES = 60000
VENDORED_RE = re.compile(r"(^|/)(node_modules|bower_components|vendor|third_party|thirdparty|\.venv|venv|"
                         r"site-packages|__pycache__|\.git|\.tox|\.mypy_cache|Pods)/")


class GitHubError(Exception):
    """A GitHub request failed; the message is written for the agent reading it."""

    def __init__(self, message: str, status: int = 0) -> None:
        super().__init__(message)
        self.status = status


def parse_repo(text: Any) -> Optional[Tuple[str, str]]:
    """``owner/name``, any github.com URL inside the repository, or a git remote -> ``(owner, name)``."""
    if not isinstance(text, str) or not text.strip():
        return None
    value = text.strip()
    match = URL_RE.search(value)
    if match:
        owner, name = match.group(1), match.group(2)
    else:
        match = re.fullmatch(r"([A-Za-z0-9-]{1,39})/([A-Za-z0-9._-]{1,100})/?", value)
        if not match:
            return None
        owner, name = match.group(1), match.group(2)
    name = re.sub(r"\.git$", "", name, flags=re.I)
    if not OWNER_RE.match(owner) or not NAME_RE.match(name) or name in (".", ".."):
        return None
    return owner, name


def find_repo_url(text: str) -> Optional[Tuple[str, str]]:
    """The first github.com repository URL in free text (bare ``a/b`` is too ambiguous to guess)."""
    for match in URL_RE.finditer(text or ""):
        found = parse_repo(match.group(0))
        if found and found[0].lower() not in ("orgs", "topics", "search", "settings", "marketplace", "features"):
            return found
    return None


def allow_private() -> bool:
    return os.getenv("TOOLER_GITHUB_ALLOW_PRIVATE", "").strip().lower() in ("1", "true", "yes")


# --------------------------------------------------------------------------- #
# REST API
# --------------------------------------------------------------------------- #
class GitHubClient:
    """Small GitHub REST client: JSON in, readable errors out, request count and rate limit tracked."""

    def __init__(self, token: Optional[str] = None, time_left: Optional[Callable[[], float]] = None) -> None:
        self.token = token if token is not None else (os.getenv("GITHUB_TOKEN") or os.getenv("GH_TOKEN") or None)
        self.time_left = time_left or (lambda: 60.0)
        self.session = requests.Session()
        self.session.headers.update({"User-Agent": USER_AGENT})
        self.calls = 0
        self.rate: Dict[str, int] = {}
        self._repos: Dict[Tuple[str, str], Dict[str, Any]] = {}

    def _timeout(self, cap: float = 20.0) -> float:
        return max(3.0, min(cap, self.time_left() - 2.0))

    def _api_headers(self, accept: Optional[str] = None) -> Dict[str, str]:
        # The token goes only to api.github.com (requests drops it on redirects to other hosts).
        headers = {"Accept": accept or "application/vnd.github+json", "X-GitHub-Api-Version": "2022-11-28"}
        if self.token:
            headers["Authorization"] = f"Bearer {self.token}"
        return headers

    def _note_rate(self, response: requests.Response) -> None:
        for key in ("limit", "remaining", "reset"):
            value = response.headers.get(f"x-ratelimit-{key}")
            if value and value.isdigit():
                self.rate[key] = int(value)

    def _error(self, response: requests.Response) -> GitHubError:
        status = response.status_code
        try:
            message = str(response.json().get("message") or "")
        except Exception:
            message = response.text[:200]
        if status in (403, 429) and (self.rate.get("remaining") == 0 or "rate limit" in message.lower()):
            reset = self.rate.get("reset") or 0
            minutes = max(1, int((reset - time.time()) // 60) + 1) if reset else None
            limit = self.rate.get("limit") or (5000 if self.token else 60)
            text = f"GitHub API rate limit reached ({limit} requests per hour"
            text += " for this token)." if self.token else " without a token)."
            if minutes:
                text += f" It resets in about {minutes} min."
            if not self.token:
                text += " A free GITHUB_TOKEN raises the limit to 5,000 per hour."
            return GitHubError(text, status)
        if status == 404:
            return GitHubError("Not found on GitHub: the repository, issue, user or file does not exist, or it is "
                               "private.", 404)
        if status == 401:
            return GitHubError("GitHub rejected the token (401): check GITHUB_TOKEN.", 401)
        if status == 409 and "empty" in message.lower():
            return GitHubError("The repository is empty.", 409)
        if status == 422 and "search" in response.url:
            return GitHubError(f"GitHub could not run that search: {message}", 422)
        return GitHubError(f"GitHub API error {status}: {message or response.reason}", status)

    def get(self, path: str, params: Optional[Dict[str, Any]] = None, accept: Optional[str] = None,
            text: bool = False) -> Any:
        if self.time_left() < 3:
            raise GitHubError("Out of time for more GitHub requests.")
        response = self.session.get(API + path, params=params, headers=self._api_headers(accept),
                                    timeout=self._timeout())
        self.calls += 1
        self._note_rate(response)
        if response.status_code >= 400:
            raise self._error(response)
        return response.text if text else response.json()

    # ------------------------------------------------------------------ repositories
    def repo(self, owner: str, name: str) -> Dict[str, Any]:
        """Repository metadata (cached); refuses private repositories unless allowed."""
        key = (owner.lower(), name.lower())
        if key not in self._repos:
            data = self.get(f"/repos/{owner}/{name}")
            if data.get("private") and not allow_private():
                raise GitHubError("This repository is private. GitHub_Tool only reads public repositories "
                                  "(set TOOLER_GITHUB_ALLOW_PRIVATE=1 on a server only you use to change that).", 403)
            self._repos[key] = data
        return self._repos[key]

    def known_repo(self, owner: str, name: str) -> Optional[Dict[str, Any]]:
        return self._repos.get((owner.lower(), name.lower()))


# --------------------------------------------------------------------------- #
# Snapshots: every file of a repository at one commit, from one archive
# --------------------------------------------------------------------------- #
@dataclass
class RepoFile:
    path: str
    size: int
    text: Optional[str] = None      # None: binary, too large, vendored, or over the snapshot's text budget
    binary: bool = False


@dataclass
class Snapshot:
    owner: str
    name: str
    ref: str
    commit: Optional[str] = None
    files: Dict[str, RepoFile] = field(default_factory=dict)
    truncated: bool = False         # the archive was not read to the end
    reason: str = ""
    bytes_read: int = 0

    @property
    def full_name(self) -> str:
        return f"{self.owner}/{self.name}"

    def blob_url(self, path: str, line: int = 0) -> str:
        ref = self.commit or self.ref
        url = f"{WEB}/{self.owner}/{self.name}/blob/{quote(ref, safe='/')}/{quote(path, safe='/')}"
        return url + (f"#L{line}" if line else "")

    def text_files(self) -> Iterator[RepoFile]:
        return (f for f in self.files.values() if f.text is not None)

    def read(self, path: str) -> Optional[str]:
        entry = self.files.get(path.strip("/"))
        return entry.text if entry else None


class _LimitedReader:
    """File-like view of a streamed HTTP body that stops after ``limit`` bytes."""

    def __init__(self, raw: Any, limit: int) -> None:
        self.raw, self.limit, self.count = raw, limit, 0

    def read(self, size: int = -1) -> bytes:
        if self.count >= self.limit:
            raise _ArchiveTooLarge()
        if size is None or size < 0 or size > self.limit - self.count:
            size = self.limit - self.count
        data = self.raw.read(size)
        self.count += len(data)
        return data


class _ArchiveTooLarge(Exception):
    pass


def _archive_response(client: GitHubClient, owner: str, name: str, ref: str) -> requests.Response:
    if client.token:  # the API endpoint also works for private repositories; it redirects to codeload
        url = f"{API}/repos/{owner}/{name}/tarball/{quote(ref, safe='/')}"
        headers = client._api_headers()
        client.calls += 1
    else:  # costs no API request
        url = f"{CODELOAD}/{owner}/{name}/tar.gz/{quote(ref, safe='/')}"
        headers = {}
    response = client.session.get(url, headers=headers, stream=True, timeout=(10, client._timeout(60)))
    if response.status_code == 404:
        response.close()
        raise GitHubError(f"Could not download {owner}/{name} at '{ref}': the repository or ref does not exist, "
                          "or it is private.", 404)
    if response.status_code >= 400:
        response.close()
        raise GitHubError(f"Could not download {owner}/{name}: HTTP {response.status_code}.", response.status_code)
    return response


def download_snapshot(client: GitHubClient, owner: str, name: str, ref: str = "HEAD",
                      max_archive_bytes: int = MAX_ARCHIVE_BYTES) -> Snapshot:
    """Stream the repository archive and keep its text files in memory (nothing is written to disk)."""
    snapshot = Snapshot(owner, name, ref)
    response = _archive_response(client, owner, name, ref)
    reader = _LimitedReader(response.raw, max_archive_bytes)
    kept = 0
    try:
        with tarfile.open(fileobj=reader, mode="r|gz") as archive:
            for count, member in enumerate(archive):
                if snapshot.commit is None:
                    comment = (archive.pax_headers or {}).get("comment", "")
                    if re.fullmatch(r"[0-9a-f]{40}", comment):
                        snapshot.commit = comment
                if count % 200 == 0 and client.time_left() < 12:
                    snapshot.truncated, snapshot.reason = True, "stopped early to stay within the time limit"
                    break
                if not member.isfile() or "/" not in member.name:
                    continue
                path = member.name.split("/", 1)[1]
                if not path:
                    continue
                if len(snapshot.files) >= MAX_FILES:
                    snapshot.truncated, snapshot.reason = True, f"more than {MAX_FILES} files"
                    break
                entry = RepoFile(path, member.size)
                snapshot.files[path] = entry
                if member.size > MAX_TEXT_FILE or VENDORED_RE.search(path) or kept + member.size > MAX_TEXT_TOTAL:
                    continue
                handle = archive.extractfile(member)
                data = handle.read() if handle is not None else b""
                if b"\0" in data[:8192]:
                    entry.binary = True
                    continue
                entry.text = data.decode("utf-8", errors="replace")
                kept += len(data)
    except _ArchiveTooLarge:
        snapshot.truncated, snapshot.reason = True, f"archive larger than {max_archive_bytes // (1024 * 1024)} MB"
    except (tarfile.TarError, EOFError, OSError, requests.RequestException) as exc:
        if not snapshot.files:
            raise GitHubError(f"Could not read the archive of {owner}/{name}: {exc}") from exc
        snapshot.truncated, snapshot.reason = True, f"download interrupted ({type(exc).__name__})"
    finally:
        response.close()
    snapshot.bytes_read = reader.count
    return snapshot


class SnapshotCache:
    """A few recent snapshots, shared by tool calls in this process (one run often asks several times)."""

    def __init__(self, size: int = 3, ttl: float = 600.0) -> None:
        self.size, self.ttl = size, ttl
        self._items: "OrderedDict[Tuple[str, str, str], Tuple[Snapshot, float]]" = OrderedDict()
        self._lock = threading.Lock()
        self._loading: Dict[Tuple[str, str, str], threading.Lock] = {}

    def get(self, client: GitHubClient, owner: str, name: str, ref: str = "HEAD") -> Snapshot:
        key = (owner.lower(), name.lower(), ref)
        with self._lock:
            loader = self._loading.setdefault(key, threading.Lock())
        with loader:  # one download per repository at a time
            with self._lock:
                hit = self._items.get(key)
                if hit and time.monotonic() - hit[1] < self.ttl:
                    self._items.move_to_end(key)
                    return hit[0]
            snapshot = download_snapshot(client, owner, name, ref)
            with self._lock:
                self._items[key] = (snapshot, time.monotonic())
                self._items.move_to_end(key)
                while len(self._items) > self.size:
                    self._items.popitem(last=False)
            return snapshot

    def peek(self, owner: str, name: str, ref: str) -> Optional[Snapshot]:
        """A cached snapshot, without downloading."""
        with self._lock:
            hit = self._items.get((owner.lower(), name.lower(), ref))
            return hit[0] if hit and time.monotonic() - hit[1] < self.ttl else None

    def clear(self) -> None:
        with self._lock:
            self._items.clear()


SNAPSHOTS = SnapshotCache()


def fetch_raw_file(client: GitHubClient, owner: str, name: str, ref: str, path: str) -> Optional[str]:
    """One file without downloading the archive (raw.githubusercontent.com costs no API requests)."""
    url = f"{RAW}/{owner}/{name}/{quote(ref, safe='/')}/{quote(path.strip('/'), safe='/')}"
    response = client.session.get(url, timeout=client._timeout())
    if response.status_code == 404:
        return None
    if response.status_code >= 400:
        raise GitHubError(f"Could not read {path}: HTTP {response.status_code}.", response.status_code)
    return response.content[:MAX_TEXT_FILE].decode("utf-8", errors="replace")


def list_matching(paths: List[str], pattern: str) -> List[str]:
    """Paths under a folder or matching a glob (``src``, ``src/``, ``*.py``, ``src/**/*.ts``)."""
    import fnmatch

    pattern = (pattern or "").strip().strip("/")
    if not pattern:
        return paths
    if any(ch in pattern for ch in "*?["):
        return [p for p in paths if fnmatch.fnmatch(p, pattern) or fnmatch.fnmatch(os.path.basename(p), pattern)]
    return [p for p in paths if p == pattern or p.startswith(pattern + "/")]
