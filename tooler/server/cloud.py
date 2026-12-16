"""Shared storage and hosting limits for serverless deployments (Vercel).

A normal ``tooler serve`` process keeps everything in its data folder. On Vercel
the app runs in short-lived function instances: each has only a temporary
``/tmp``, instances come and go, and several can serve the same site at once.
So the state that must outlive an instance (settings and auth, the token
signing key, runs and uploads) is also written to a *remote* store, a private
Vercel Blob store, and every instance keeps its data folder as a local cache.

:class:`Remote` is that store's small interface; :class:`BlobRemote` talks to
Vercel Blob and :class:`DirRemote` uses a folder (tests, local trials).
:class:`Hosting` says which limits apply where the app runs.
"""

from __future__ import annotations

import logging
import os
import threading
import time
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import Awaitable, Callable, List, NamedTuple, Optional
from urllib.parse import quote

from .storage import write_atomic

log = logging.getLogger("tooler.server")


class RemoteItem(NamedTuple):
    key: str
    uploaded_at: float
    size: int


class Remote:
    """A flat key/value store of bytes; keys look like ``runs/<id>/run.json``."""

    def get(self, key: str) -> Optional[bytes]:
        """The current bytes, or ``None`` if the key does not exist."""
        raise NotImplementedError

    def put(self, key: str, data: bytes, *, content_type: str = "application/octet-stream",
            overwrite: bool = True) -> bool:
        """Store ``data``; with ``overwrite=False`` return ``False`` (and keep the old value) if the key exists."""
        raise NotImplementedError

    def list(self, prefix: str) -> List[RemoteItem]:
        raise NotImplementedError

    def delete(self, keys: List[str]) -> None:
        raise NotImplementedError

    def describe(self) -> str:
        return type(self).__name__


def check_key(key: str) -> str:
    parts = key.split("/")
    if not key or key.startswith("/") or any(p in ("", ".", "..") for p in parts) or "\\" in key or "\x00" in key:
        raise ValueError(f"Invalid storage key: {key!r}")
    return key


class DirRemote(Remote):
    """A folder that stands in for the remote store (several app instances can share it)."""

    def __init__(self, root: os.PathLike | str) -> None:
        self.root = Path(root)
        self.root.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()

    def _path(self, key: str) -> Path:
        return self.root / PurePosixPath(check_key(key))

    def get(self, key: str) -> Optional[bytes]:
        try:
            return self._path(key).read_bytes()
        except (FileNotFoundError, IsADirectoryError, NotADirectoryError):
            return None

    def put(self, key: str, data: bytes, *, content_type: str = "application/octet-stream",
            overwrite: bool = True) -> bool:
        path = self._path(key)
        with self._lock:
            if not overwrite and path.exists():
                return False
            write_atomic(path, bytes(data))
        return True

    def list(self, prefix: str) -> List[RemoteItem]:
        items = []
        for path in self.root.rglob("*"):
            if path.is_file() and not path.name.startswith("."):
                key = path.relative_to(self.root).as_posix()
                if key.startswith(prefix):
                    stat = path.stat()
                    items.append(RemoteItem(key, stat.st_mtime, stat.st_size))
        return sorted(items)

    def delete(self, keys: List[str]) -> None:
        for key in keys:
            try:
                self._path(key).unlink()
            except FileNotFoundError:
                pass

    def describe(self) -> str:
        return f"folder {self.root}"


class BlobRemote(Remote):
    """A private Vercel Blob store, through the ``vercel-blob`` SDK.

    Credentials come from ``BLOB_READ_WRITE_TOKEN`` (set when the store is
    connected to the project). Reads ask for ``cache=0`` so they come from the
    origin, not the CDN cache: settings and runs change and must not be stale.
    """

    def __init__(self, prefix: str = "tooler/") -> None:
        from vercel.blob import sync as blob  # optional dependency, present on Vercel

        self._blob = blob
        self.prefix = prefix if not prefix or prefix.endswith("/") else prefix + "/"
        self._store_id: Optional[str] = None

    def _full(self, key: str) -> str:
        return self.prefix + check_key(key)

    def _fresh_url(self, key: str) -> Optional[str]:
        if self._store_id is None:
            try:
                from vercel.blob._internal.credentials import default_sync_credentials

                self._store_id = default_sync_credentials().store_id
            except Exception as exc:  # pragma: no cover - depends on the SDK's internals
                log.warning("Blob store id unavailable (%s); reads may be served from the cache.", exc)
                self._store_id = ""
        if not self._store_id:
            return None
        return (f"https://{self._store_id.lower()}.private.blob.vercel-storage.com/"
                f"{quote(self._full(key), safe='/')}?cache=0")

    def get(self, key: str) -> Optional[bytes]:
        target = self._fresh_url(key) or self._full(key)
        try:
            return self._blob.get_blob(target, access="private").body
        except self._blob.BlobNotFoundError:
            return None

    def put(self, key: str, data: bytes, *, content_type: str = "application/octet-stream",
            overwrite: bool = True) -> bool:
        try:
            self._blob.put_blob(self._full(key), bytes(data), access="private", content_type=content_type,
                                allow_overwrite=overwrite, cache_control_max_age=60)
        except self._blob.BlobError as exc:
            if not overwrite and "exist" in str(exc).lower():
                return False
            raise
        return True

    def list(self, prefix: str) -> List[RemoteItem]:
        items = []
        for entry in self._blob.query_blobs(prefix=self.prefix + prefix):
            key = entry.pathname[len(self.prefix):]
            uploaded = getattr(entry, "uploaded_at", None)
            stamp = uploaded.timestamp() if hasattr(uploaded, "timestamp") else 0.0
            items.append(RemoteItem(key, stamp, int(getattr(entry, "size", 0) or 0)))
        return items

    def delete(self, keys: List[str]) -> None:
        for start in range(0, len(keys), 1000):
            batch = [self._full(k) for k in keys[start:start + 1000]]
            if batch:
                self._blob.delete_blob(batch if len(batch) > 1 else batch[0])

    def describe(self) -> str:
        return "Vercel Blob (private)"


def create_if_absent(remote: Remote, key: str, make: Callable[[], bytes]) -> bytes:
    """The value at ``key``, creating it with ``make()`` first if needed; every instance ends up with the same one."""
    current = remote.get(key)
    if current:
        return current
    candidate = make()
    if remote.put(key, candidate, content_type="text/plain", overwrite=False):
        return candidate
    for _ in range(5):  # someone else created it first
        current = remote.get(key)
        if current:
            return current
        time.sleep(0.3)
    raise RuntimeError(f"Could not read {key} from the shared storage.")


# --------------------------------------------------------------------------- #
# Hosting limits
# --------------------------------------------------------------------------- #
@dataclass(frozen=True)
class Hosting:
    """Where the app runs and what that allows.

    ``max_time`` / ``tool_timeout`` cap the run settings so a run (and its last
    tool call) ends inside the function's time limit; ``jobs`` says whether
    benchmark and optimization jobs (which run for a long time) are offered.
    """

    name: str = "server"
    jobs: bool = True
    max_time: Optional[int] = None
    tool_timeout: Optional[int] = None

    @property
    def serverless(self) -> bool:
        return self.name != "server"

    def public(self) -> dict:
        return {"name": self.name, "jobs": self.jobs, "max_time": self.max_time}


SERVER = Hosting()


def vercel_hosting(max_duration: int) -> Hosting:
    """Limits for a Vercel function allowed to run ``max_duration`` seconds."""
    tool_timeout = 60
    # Leave room for the step that is running at the deadline (one tool call plus a few model calls).
    max_time = max(30, max_duration - tool_timeout - 45)
    return Hosting(name="vercel", jobs=False, max_time=max_time, tool_timeout=tool_timeout)


def keep_alive(make_awaitable: Callable[[], Awaitable[object]]) -> bool:
    """Ask the Vercel runtime to keep this invocation alive until the awaitable finishes.

    Uses the per-request ``wait_until`` hook that the runtime installs when the
    ``vercel-cache`` package is present. Returns ``False`` (and creates nothing)
    when not running on Vercel.
    """
    try:
        from vercel.cache.context import get_context
    except ImportError:
        return False
    callback = get_context().wait_until
    if callback is None:
        return False
    callback(make_awaitable())
    return True


def invocation_deadline() -> Optional[float]:
    """The current Vercel invocation's deadline (epoch seconds), if the runtime gives one."""
    try:
        from vercel_runtime import get_deadline  # type: ignore[import-not-found]
    except ImportError:
        return None
    try:
        value = get_deadline()
    except Exception:  # pragma: no cover
        return None
    return value.timestamp() if value is not None else None
