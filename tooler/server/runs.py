"""Background agent runs: queueing, live messages, cancellation and persistence.

Each run executes :func:`tooler.solver.construct_solver` + ``solve`` in its own
thread. At most ``max_concurrent_runs`` run at once; the rest wait in a FIFO
queue. Every agent message is turned into a ``RunMessage`` and pushed to the
event-stream subscribers; ``runs/<id>/run.json`` is rewritten on every status
change, at most once a second while messages arrive, and at the end.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import shutil
import threading
import time
from collections import deque
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field, fields
from pathlib import Path
from typing import Any, Callable, ClassVar, Deque, Dict, List, Optional, Set, Tuple

from ..conversation import ROLE_TEAM, Conversation, Message
from ..engine import USAGE
from ..solver import SolveCancelled, construct_solver
from ..utils import make_json_serializable_truncated
from .cloud import Remote
from .errors import ApiError, not_found
from .media import EXAMPLES_DIR, UploadStore, image_url
from .settings import SettingsStore
from .storage import (content_type_for, ensure_dir, file_url, find_images, is_hex_id, iso, new_id, now_iso,
                      parse_iso, preview, read_json, safe_join, safe_relpath, utc_now, write_atomic)
from .usage import per_model, totals

log = logging.getLogger("tooler.server")

TERMINAL = ("completed", "failed", "cancelled")
STOPPED_MESSAGE = "The server stopped before this run finished."
DEADLINE_MESSAGE = ("The run reached the hosting time limit and was stopped. "
                    "Try fewer steps or a simpler question.")
PERSIST_INTERVAL = 1.0

# Shared-store timings (seconds).
REMOTE_INTERVAL = 6.0      # upload progress of a running run at most this often
HEARTBEAT = 20.0           # re-upload a running run when nothing changed for this long
STALE_AFTER = 75.0         # a running run not updated for this long has lost its instance
FOREIGN_POLL = 2.0         # how often a viewer re-reads a run another instance executes
INDEX_INTERVAL = 15.0      # how often the run list is re-read from the store
CANCEL_POLL = 3.0          # how often the executing instance checks for a cancel request
DEADLINE_MARGIN = 25.0     # stop a run this long before its function's deadline
TICK_INTERVAL = 5.0        # housekeeping (heartbeats, deadlines) runs this often
# "Never happened" for time.monotonic() stamps. Not 0.0: on a freshly started serverless instance the
# monotonic clock itself can be only a few seconds old, so 0.0 would look like "just now".
NEVER = float("-inf")


class CancelSignal(threading.Event):
    """A cancel flag that can also be raised from another instance (a marker in the shared store)."""

    def __init__(self, remote_check: Optional[Callable[[], bool]] = None) -> None:
        super().__init__()
        self._remote_check = remote_check
        self._last_check = NEVER

    def is_set(self) -> bool:
        if super().is_set():
            return True
        if self._remote_check is not None and time.monotonic() - self._last_check >= CANCEL_POLL:
            self._last_check = time.monotonic()
            try:
                if self._remote_check():
                    self.set()
                    return True
            except Exception as exc:  # the store is unreachable: keep running
                log.warning("Could not check for a cancel request: %s", exc)
        return False


@dataclass
class Run:
    id: str
    question: str
    image_id: Optional[str]
    model: str
    tools: List[str]
    max_steps: int
    max_time: int
    share_verifier_feedback: bool
    source: str
    created_at: str
    created_ts: float
    status: str = "queued"
    started_at: Optional[str] = None
    finished_at: Optional[str] = None
    current_step: int = 0
    current_role: Optional[str] = None
    step_count: int = 0
    answer_preview: Optional[str] = None
    error: Optional[str] = None
    usage_by_model: Dict[str, Dict[str, int]] = field(default_factory=dict)
    messages: List[Dict[str, Any]] = field(default_factory=list)
    query_analysis: Optional[str] = None
    routed_tools: List[str] = field(default_factory=list)  # the tool router's shortlist, when it ran
    final_output: Optional[str] = None
    direct_output: Optional[str] = None
    memory: Dict[str, Any] = field(default_factory=dict)
    execution_time: Optional[float] = None
    updated_ts: float = 0.0
    # Runtime state (not persisted).
    cancel_event: threading.Event = field(default_factory=threading.Event, repr=False, compare=False)
    revision: int = field(default=0, compare=False)
    seen_files: Set[str] = field(default_factory=set, repr=False, compare=False)
    last_persist: float = field(default=NEVER, compare=False)
    owned: bool = field(default=True, compare=False)          # executed by this instance
    fetched_at: float = field(default=NEVER, compare=False)   # last read from the shared store
    remote_stamp: float = field(default=0.0, compare=False)   # store timestamp of the copy we have
    last_upload: float = field(default=0.0, compare=False)    # last upload to the shared store
    deadline: Optional[float] = field(default=None, compare=False)
    deadline_hit: bool = field(default=False, compare=False)
    done: threading.Event = field(default_factory=threading.Event, repr=False, compare=False)

    RUNTIME = ("cancel_event", "revision", "seen_files", "last_persist", "owned", "fetched_at", "remote_stamp",
               "last_upload", "deadline", "deadline_hit", "done")
    PERSISTED: ClassVar[Tuple[str, ...]] = ()

    def record(self) -> Dict[str, Any]:
        return {f.name: getattr(self, f.name) for f in fields(self) if f.name not in self.RUNTIME}

    @classmethod
    def from_record(cls, record: Dict[str, Any]) -> "Run":
        known = {f.name for f in fields(cls)} - set(cls.RUNTIME)
        data = {key: value for key, value in record.items() if key in known}
        if "created_ts" not in data:
            created = parse_iso(data.get("created_at"))
            data["created_ts"] = created.timestamp() if created else 0.0
        return cls(**data)

    def update_from(self, other: "Run") -> None:
        """Copy the persisted fields of ``other`` (a newer copy of this run) onto this object."""
        for name in self.PERSISTED:
            setattr(self, name, getattr(other, name))


Run.PERSISTED = tuple(f.name for f in fields(Run) if f.name not in Run.RUNTIME)


def describe_error(exc: BaseException) -> str:
    """A short, user-facing description of why a run failed."""
    try:
        import openai

        if isinstance(exc, openai.AuthenticationError):
            return "OpenAI rejected the API key (HTTP 401). Ask the admin to check the key."
        if isinstance(exc, openai.PermissionDeniedError):
            return "OpenAI refused the request (HTTP 403). The key may not have access to this model."
        if isinstance(exc, openai.NotFoundError):
            return "OpenAI does not know this model, or the key cannot use it (HTTP 404)."
        if isinstance(exc, openai.RateLimitError):
            return "OpenAI rate limit or quota exceeded (HTTP 429)."
        if isinstance(exc, openai.APIConnectionError):
            return "Could not reach the OpenAI API."
    except ImportError:  # pragma: no cover
        pass
    text = f"{type(exc).__name__}: {exc}".strip()
    return text if len(text) <= 500 else text[:497] + "..."


class Uploader:
    """Uploads run records and files to the shared store from one background thread.

    ``enqueue`` keeps only the newest bytes per key. Urgent items go out at
    once; the rest at most every ``REMOTE_INTERVAL`` seconds per key. Every few
    seconds the loop also calls ``tick`` (heartbeats, deadlines).
    """

    def __init__(self, remote: Remote, tick: Callable[[], None], on_put: Callable[[str], None]) -> None:
        self.remote = remote
        self._tick = tick
        self._on_put = on_put
        self._cond = threading.Condition()
        self._pending: Dict[str, Tuple[bytes, str, bool]] = {}
        self._inflight: Set[str] = set()
        self._last_put: Dict[str, float] = {}
        self._stopped = False
        self._thread = threading.Thread(target=self._loop, name="tooler-uploader", daemon=True)
        self._thread.start()

    def enqueue(self, key: str, data: bytes, content_type: str = "application/json", urgent: bool = False) -> None:
        with self._cond:
            old = self._pending.get(key)
            self._pending[key] = (data, content_type, urgent or bool(old and old[2]))
            self._cond.notify_all()

    def flush(self, prefix: str, timeout: float = 30.0) -> bool:
        """Send everything under ``prefix`` now; wait until it is stored. ``False`` on timeout."""
        end = time.monotonic() + timeout
        with self._cond:
            for key, (data, content_type, _) in list(self._pending.items()):
                if key.startswith(prefix):
                    self._pending[key] = (data, content_type, True)
            self._cond.notify_all()
            while any(k.startswith(prefix) for k in list(self._pending) + list(self._inflight)):
                left = end - time.monotonic()
                if left <= 0:
                    return False
                self._cond.wait(left)
        return True

    def pending(self, key: str) -> bool:
        with self._cond:
            return key in self._pending or key in self._inflight

    def stop(self) -> None:
        with self._cond:
            self._stopped = True
            self._cond.notify_all()

    def _due(self, now: float) -> Tuple[List[str], float]:
        due, wait = [], TICK_INTERVAL
        for key, (_, _, urgent) in self._pending.items():
            left = 0.0 if urgent else self._last_put.get(key, NEVER) + REMOTE_INTERVAL - now
            if left <= 0:
                due.append(key)
            else:
                wait = min(wait, left)
        return due, wait

    def _loop(self) -> None:
        next_tick = 0.0
        while True:
            with self._cond:
                while True:
                    if self._stopped and not self._pending:
                        return
                    now = time.monotonic()
                    if now >= next_tick:
                        break
                    due, wait = self._due(now)
                    if due:
                        break
                    self._cond.wait(min(wait, next_tick - now))
            if time.monotonic() >= next_tick:
                next_tick = time.monotonic() + TICK_INTERVAL
                try:
                    self._tick()
                except Exception:
                    log.exception("Run housekeeping failed")
            with self._cond:
                due, _ = self._due(time.monotonic())
                batch = [(key, *self._pending.pop(key)[:2]) for key in due]
                self._inflight.update(key for key, _, _ in batch)
            for key, data, content_type in batch:
                try:
                    self.remote.put(key, data, content_type=content_type)
                    self._on_put(key)
                except Exception as exc:
                    log.warning("Could not save %s to the shared store: %s", key, exc)
                with self._cond:
                    self._last_put[key] = time.monotonic()
                    self._inflight.discard(key)
                    self._cond.notify_all()


def record_key(run_id: str) -> str:
    return f"runs/{run_id}/run.json"


def cancel_key(run_id: str) -> str:
    return f"runs/{run_id}/cancel"


def file_key(run_id: str, relpath: str) -> str:
    return f"runs/{run_id}/files/{relpath}"


class RunManager:
    def __init__(self, data_dir: Path, store: SettingsStore, uploads: UploadStore,
                 remote: Optional[Remote] = None) -> None:
        self.dir = ensure_dir(data_dir / "runs")
        self.store = store
        self.uploads = uploads
        self.remote = remote
        self._runs: Dict[str, Run] = {}
        self._queue: Deque[str] = deque()
        self._active = 0
        self._shutting_down = False
        self._lock = threading.RLock()
        self._index_lock = threading.Lock()
        self._index_synced = NEVER
        self._subscribers: Dict[str, Set[Tuple[asyncio.AbstractEventLoop, asyncio.Event]]] = {}
        # Agents see absolute paths (they need them); what we store and show uses short labels.
        labels = {}
        for folder, label in ((data_dir, "tooler-data"), (EXAMPLES_DIR, "examples")):
            for form in {str(folder), os.path.abspath(folder), str(Path(folder).resolve())}:
                labels[form.rstrip(os.sep) + os.sep] = label + "/"
        self._path_labels = sorted(labels.items(), key=lambda item: len(item[0]), reverse=True)
        self._uploader: Optional[Uploader] = None
        if remote is None:
            self._load()
        else:  # the shared store is the source of truth; the local folder is only a cache
            self._uploader = Uploader(remote, self._housekeeping, self._uploaded)
        store.on_change.append(self.dispatch)

    # ------------------------------------------------------------------ persistence
    def _load(self) -> None:
        for path in sorted(self.dir.glob("*/run.json")):
            try:
                run = Run.from_record(read_json(path))
            except Exception as exc:
                log.warning("Skipping unreadable run %s: %s", path.parent.name, exc)
                continue
            if run.id != path.parent.name:
                continue
            if run.status not in TERMINAL:
                self._fail(run, STOPPED_MESSAGE)
            self._runs[run.id] = run

    def run_dir(self, run_id: str) -> Path:
        return self.dir / run_id

    def _persist(self, run: Run, urgent: bool = False) -> None:
        run.last_persist = time.monotonic()
        run.updated_ts = time.time()
        data = json.dumps(run.record(), indent=2, ensure_ascii=False, default=str).encode("utf-8")
        try:
            write_atomic(self.run_dir(run.id) / "run.json", data)
        except OSError as exc:  # keep the run going; the next write may succeed
            log.error("Could not save run %s: %s", run.id, exc)
        if self._uploader is not None and run.owned:
            self._uploader.enqueue(record_key(run.id), data, urgent=urgent)

    def _uploaded(self, key: str) -> None:
        parts = key.split("/")
        if len(parts) == 3 and parts[2] == "run.json":
            with self._lock:
                run = self._runs.get(parts[1])
                if run is not None:
                    run.last_upload = time.monotonic()

    def _housekeeping(self) -> None:
        """Heartbeats for runs this instance executes, and stopping runs near their function's deadline."""
        now, wall = time.monotonic(), time.time()
        with self._lock:
            for run in self._runs.values():
                if not run.owned or run.status in TERMINAL:
                    continue
                if run.status == "running" and run.deadline and wall > run.deadline - DEADLINE_MARGIN \
                        and not run.deadline_hit:
                    run.deadline_hit = True
                    run.cancel_event.set()
                if now - max(run.last_upload, run.last_persist) >= HEARTBEAT:
                    self._persist(run, urgent=True)

    # ------------------------------------------------------------------ shared store (other instances' runs)
    def _read_remote(self, run_id: str) -> Optional[Run]:
        assert self.remote is not None
        raw = self.remote.get(record_key(run_id))
        if raw is None:
            return None
        try:
            run = Run.from_record(json.loads(raw))
        except Exception as exc:
            log.warning("Skipping unreadable run %s in the shared store: %s", run_id, exc)
            return None
        if run.id != run_id:
            return None
        run.owned = False
        run.fetched_at = time.monotonic()
        return run

    def _adopt(self, fresh: Run, stamp: Optional[float] = None) -> Run:
        """Add or update another instance's run from a fresh copy (call with the lock held)."""
        current = self._runs.get(fresh.id)
        if current is None:
            fresh.remote_stamp = stamp or 0.0
            self._runs[fresh.id] = fresh
            current = fresh
        elif not current.owned:
            changed = (fresh.updated_ts, len(fresh.messages), fresh.status) != \
                      (current.updated_ts, len(current.messages), current.status)
            current.fetched_at = fresh.fetched_at
            if stamp:
                current.remote_stamp = stamp
            if changed:
                current.update_from(fresh)
                self._changed(current)
        self._settle_if_stale(current)
        return current

    def _settle_if_stale(self, run: Run) -> None:
        """Mark another instance's run failed when its heartbeat stopped (call with the lock held)."""
        if run.owned or run.status in TERMINAL or time.time() - run.updated_ts < STALE_AFTER:
            return
        self._fail(run, STOPPED_MESSAGE)
        if self.remote is not None:
            try:
                self.remote.put(record_key(run.id), json.dumps(run.record(), ensure_ascii=False,
                                                               default=str).encode("utf-8"),
                                content_type="application/json")
            except Exception as exc:
                log.warning("Could not save run %s: %s", run.id, exc)

    def is_foreign(self, run_id: str) -> bool:
        """True for a run that another instance executes (follow it by polling)."""
        with self._lock:
            run = self._runs.get(run_id)
            return bool(self.remote is not None and run is not None and not run.owned and run.status not in TERMINAL)

    def refresh(self, run_id: str, max_age: float = FOREIGN_POLL) -> None:
        """Re-read another instance's unfinished run if our copy is older than ``max_age`` seconds."""
        with self._lock:
            run = self._runs.get(run_id)
            if run is None or run.owned or run.status in TERMINAL or self.remote is None:
                return
            if time.monotonic() - run.fetched_at < max_age:
                return
            run.fetched_at = time.monotonic()  # one reader at a time
        fresh = self._read_remote(run_id)
        with self._lock:
            if fresh is None:  # deleted elsewhere
                run = self._runs.get(run_id)
                if run is not None and not run.owned:
                    del self._runs[run_id]
                    self._changed(run)
                return
            self._adopt(fresh)

    def sync_index(self, force: bool = False) -> None:
        """Bring the run list up to date with the shared store (at most every ``INDEX_INTERVAL`` seconds)."""
        if self.remote is None or (not force and time.monotonic() - self._index_synced < INDEX_INTERVAL):
            return
        with self._index_lock:
            if not force and time.monotonic() - self._index_synced < INDEX_INTERVAL:
                return
            try:
                items = self.remote.list("runs/")
            except Exception as exc:
                log.warning("Could not list runs in the shared store: %s", exc)
                return
            stamps: Dict[str, float] = {}
            for item in items:
                parts = item.key.split("/")
                if len(parts) == 3 and parts[2] == "run.json" and is_hex_id(parts[1]):
                    stamps[parts[1]] = item.uploaded_at
            with self._lock:
                wanted = [rid for rid, stamp in stamps.items()
                          if rid not in self._runs or (not self._runs[rid].owned
                                                       and stamp > self._runs[rid].remote_stamp + 1e-3)]
            if wanted:
                with ThreadPoolExecutor(max_workers=8) as pool:
                    fetched = list(pool.map(self._read_remote, wanted))
            else:
                fetched = []
            with self._lock:
                for run in fetched:
                    if run is not None:
                        self._adopt(run, stamps.get(run.id))
                for rid, run in list(self._runs.items()):  # deleted on another instance
                    if rid in stamps or run.status not in TERMINAL:
                        continue
                    # Our own runs count only once their final state was stored (else it is just not there yet).
                    if not run.owned or (run.last_upload > 0 and run.done.is_set()
                                         and self._uploader is not None
                                         and not self._uploader.pending(record_key(rid))):
                        del self._runs[rid]
                        self._changed(run)
            self._index_synced = time.monotonic()

    def fetch_file(self, run_id: str, relpath: str) -> Optional[Path]:
        """A run's file from the local cache, else from the shared store."""
        local = None if relpath == "run.json" else safe_join(self.run_dir(run_id), relpath)
        if local is not None or self.remote is None or safe_relpath(relpath) is None or relpath == "run.json":
            return local
        data = self.remote.get(file_key(run_id, relpath))
        if data is None:
            return None
        target = self.run_dir(run_id) / relpath
        write_atomic(target, data)
        return safe_join(self.run_dir(run_id), relpath)

    def wait_settled(self, run_id: str, timeout: float) -> None:
        """Block until the run ends and its final state is in the shared store (keeps a function alive)."""
        with self._lock:
            run = self._runs.get(run_id)
        if run is None:
            return
        run.done.wait(timeout)
        if self._uploader is not None:
            self._uploader.flush(f"runs/{run_id}/", timeout=30.0)

    # ------------------------------------------------------------------ change notification
    def subscribe(self, run_id: str, loop: asyncio.AbstractEventLoop, event: asyncio.Event) -> None:
        with self._lock:
            self._subscribers.setdefault(run_id, set()).add((loop, event))

    def unsubscribe(self, run_id: str, loop: asyncio.AbstractEventLoop, event: asyncio.Event) -> None:
        with self._lock:
            subscribers = self._subscribers.get(run_id)
            if subscribers:
                subscribers.discard((loop, event))
                if not subscribers:
                    self._subscribers.pop(run_id, None)

    def _changed(self, run: Run) -> None:
        run.revision += 1
        for loop, event in list(self._subscribers.get(run.id, ())):
            try:
                loop.call_soon_threadsafe(event.set)
            except RuntimeError:  # the subscriber's loop is closed
                self._subscribers.get(run.id, set()).discard((loop, event))

    # ------------------------------------------------------------------ views
    def summary(self, run: Run, pricing: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        pricing = pricing if pricing is not None else self.store.get("pricing")
        return {
            "id": run.id, "status": run.status, "question": run.question, "image_id": run.image_id, "image_url": image_url(run.image_id),
            "model": run.model, "tools": list(run.tools), "max_steps": run.max_steps, "max_time": run.max_time,
            "source": run.source, "created_at": run.created_at, "started_at": run.started_at,
            "finished_at": run.finished_at, "current_step": run.current_step, "current_role": run.current_role,
            "step_count": run.step_count, "message_count": len(run.messages), "answer_preview": run.answer_preview,
            "error": run.error, "usage": totals(run.usage_by_model, pricing),
        }

    def detail(self, run: Run) -> Dict[str, Any]:
        pricing = self.store.get("pricing")
        with self._lock:
            body = self.summary(run, pricing)
            body.update({
                "messages": list(run.messages), "query_analysis": run.query_analysis,
                "routed_tools": list(run.routed_tools),
                "final_output": run.final_output, "direct_output": run.direct_output, "memory": run.memory,
                "execution_time": run.execution_time, "usage_by_model": per_model(run.usage_by_model, pricing),
            })
            return body

    def get(self, run_id: str) -> Run:
        with self._lock:
            run = self._runs.get(run_id)
        if self.remote is not None and is_hex_id(run_id):
            if run is None:
                fresh = self._read_remote(run_id)
                if fresh is not None:
                    with self._lock:
                        run = self._adopt(fresh)
            elif not run.owned and run.status not in TERMINAL:
                self.refresh(run_id)
        if run is None:
            raise not_found("Run not found.")
        return run

    def list(self, limit: int = 50, offset: int = 0, status: Optional[str] = None,
             q: Optional[str] = None) -> Tuple[List[Dict[str, Any]], int]:
        self.sync_index()
        pricing = self.store.get("pricing")
        needle = (q or "").strip().lower()
        with self._lock:
            runs = sorted(self._runs.values(), key=lambda r: (r.created_ts, r.id), reverse=True)
            if status:
                runs = [r for r in runs if r.status == status]
            if needle:
                runs = [r for r in runs if needle in r.question.lower()]
            return [self.summary(r, pricing) for r in runs[offset:offset + limit]], len(runs)

    def records(self) -> List[Dict[str, Any]]:
        """Plain dicts of every run (for the usage report)."""
        self.sync_index()
        with self._lock:
            return [run.record() for run in self._runs.values()]

    def events_since(self, run_id: str, after: int) -> Optional[Tuple[List[Dict[str, Any]], Dict[str, Any], int, bool]]:
        """(messages with index > after, summary, revision, finished) or ``None`` if the run is gone."""
        pricing = self.store.get("pricing")
        with self._lock:
            run = self._runs.get(run_id)
            if run is None:
                return None
            return (run.messages[max(after + 1, 0):], self.summary(run, pricing), run.revision,
                    run.status in TERMINAL)

    def transcript(self, run: Run) -> str:
        with self._lock:
            messages = list(run.messages)
            meta = [f"- **Question:** {run.question}", f"- **Model:** {run.model}",
                    f"- **Tools:** {', '.join(run.tools)}", f"- **Status:** {run.status}",
                    f"- **Created:** {run.created_at}"]
        conversation = Conversation()
        conversation.messages = [Message(step=m["step"], sender=m["sender"], recipient=m["recipient"], kind=m["kind"],
                                         content=m["content"], data=m.get("data") or {}, timestamp=m["timestamp"])
                                 for m in messages]
        body = conversation.to_markdown(title=f"Tooler run {run.id}")
        title, _, rest = body.partition("\n")
        return "\n".join([title, "", *meta, rest])

    # ------------------------------------------------------------------ lifecycle
    def create(self, *, question: str, image_id: Optional[str], model: str, tools: List[str], max_steps: int,
               max_time: int, share_verifier_feedback: bool, source: str,
               deadline: Optional[float] = None) -> Dict[str, Any]:
        """Queue a run. ``deadline`` (epoch seconds) is when the hosting function that executes it is stopped."""
        now = utc_now()
        run = Run(id=new_id(), question=question, image_id=image_id, model=model, tools=list(tools),
                  max_steps=max_steps, max_time=max_time, share_verifier_feedback=share_verifier_feedback,
                  source=source, created_at=iso(now) or "", created_ts=now.timestamp(), deadline=deadline)
        if self.remote is not None:
            remote, key = self.remote, cancel_key(run.id)
            run.cancel_event = CancelSignal(lambda: remote.get(key) is not None)
        ensure_dir(self.run_dir(run.id))
        with self._lock:
            if self._shutting_down:
                raise ApiError(503, "unavailable", "The server is shutting down.")
            self._runs[run.id] = run
            self._queue.append(run.id)
            self._persist(run, urgent=True)
        self.dispatch()
        with self._lock:
            return self.summary(run)

    def dispatch(self) -> None:
        """Start queued runs while there is a free slot."""
        limit = int(self.store.get("max_concurrent_runs"))
        with self._lock:
            while not self._shutting_down and self._active < limit and self._queue:
                run = self._runs.get(self._queue.popleft())
                if run is None or run.status != "queued":
                    continue
                if run.cancel_event.is_set():  # cancelled from another instance while it waited
                    self._post_system(run, "cancelled", "The run was cancelled before it started.")
                    self._finish(run, "cancelled")
                    continue
                self._active += 1
                run.status = "running"
                run.started_at = now_iso()
                self._persist(run, urgent=True)
                self._changed(run)
                threading.Thread(target=self._work, args=(run,), name=f"tooler-run-{run.id}", daemon=True).start()

    def cancel(self, run_id: str) -> Dict[str, Any]:
        run = self.get(run_id)
        if not run.owned and self.remote is not None and run.status not in TERMINAL:
            # Another instance executes it: leave a cancel request it checks before each agent turn.
            self.remote.put(cancel_key(run.id), b"cancel", content_type="text/plain")
            with self._lock:
                return self.summary(run)
        with self._lock:
            if run.status in TERMINAL:
                raise ApiError(409, "conflict", f"The run has already finished ({run.status}).")
            if run.status == "queued":
                try:
                    self._queue.remove(run.id)
                except ValueError:
                    pass
                self._post_system(run, "cancelled", "The run was cancelled before it started.")
                self._finish(run, "cancelled")
            else:
                run.cancel_event.set()
            return self.summary(run)

    def delete(self, run_id: str) -> None:
        run = self.get(run_id)
        with self._lock:
            if run.status not in TERMINAL:
                raise ApiError(409, "conflict", "The run is still in progress. Cancel it first.")
            self._runs.pop(run.id, None)
            self._changed(run)
        shutil.rmtree(self.run_dir(run.id), ignore_errors=True)
        if self.remote is not None:
            if self._uploader is not None:
                self._uploader.flush(f"runs/{run.id}/", timeout=10.0)
            keys = [item.key for item in self.remote.list(f"runs/{run.id}/")]
            self.remote.delete(sorted(set(keys) | {record_key(run.id)}))

    def shutdown(self) -> None:
        """Stop accepting work: queued runs fail now, running runs stop before their next agent turn."""
        with self._lock:
            self._shutting_down = True
            while self._queue:
                run = self._runs.get(self._queue.popleft())
                if run is not None and run.status == "queued":
                    self._fail(run, STOPPED_MESSAGE)
            for run in self._runs.values():
                if run.status == "running" and run.owned:
                    run.cancel_event.set()
        if self._uploader is not None:
            self._uploader.stop()

    def active_count(self) -> int:
        with self._lock:
            return self._active

    # ------------------------------------------------------------------ worker
    def _work(self, run: Run) -> None:
        scope = None
        try:
            image_path = self.uploads.resolve_image(run.image_id) if run.image_id else None
            if run.image_id and image_path is None:
                raise FileNotFoundError("The image for this run no longer exists.")
            cfg = self.store.config()
            with USAGE.track() as scope:
                solver = construct_solver(
                    run.model, run.tools, output_types="final,direct", max_steps=run.max_steps,
                    max_time=run.max_time, root_cache_dir=str(self.run_dir(run.id) / "cache"), verbose=False,
                    share_verifier_feedback=run.share_verifier_feedback, tool_timeout=int(cfg["tool_timeout"]),
                    listeners=[lambda message: self._on_message(run, message, scope)])
                result = solver.solve(run.question, str(image_path) if image_path else None,
                                      cancel_event=run.cancel_event)
            self._complete(run, result)
        except SolveCancelled as exc:
            self._cancelled(run, exc.partial)
        except Exception as exc:
            log.warning("Run %s failed: %s", run.id, type(exc).__name__)
            with self._lock:
                if scope is not None:
                    run.usage_by_model = scope.snapshot()
                self._fail(run, self.store.scrub(describe_error(exc)))
        finally:
            with self._lock:
                self._active -= 1
            self.dispatch()

    def _redact(self, value: Any) -> Any:
        """Replace server folder paths in agent output with ``tooler-data/`` and ``examples/``."""
        if isinstance(value, str):
            for prefix, label in self._path_labels:
                value = value.replace(prefix, label)
            return value
        if isinstance(value, dict):
            return {key: self._redact(item) for key, item in value.items()}
        if isinstance(value, list):
            return [self._redact(item) for item in value]
        return value

    def _on_message(self, run: Run, message: Message, scope: Any) -> None:
        try:
            files: List[str] = []
            if message.kind == "result":
                base = self.run_dir(run.id)
                new = [p for p in find_images(base) if str(p) not in run.seen_files]
                run.seen_files.update(str(p) for p in new)
                files = [file_url(f"/api/runs/{run.id}/files", base, p) for p in new]
                if self._uploader is not None:
                    for path in new:
                        self._uploader.enqueue(file_key(run.id, path.relative_to(base).as_posix()),
                                               path.read_bytes(), content_type_for(path), urgent=True)
            usage = scope.snapshot() if scope is not None else None
            data = self._redact(make_json_serializable_truncated(message.data or {}, 20000))
            with self._lock:
                run.messages.append({
                    "index": len(run.messages), "step": int(message.step), "sender": message.sender,
                    "recipient": message.recipient, "team": ROLE_TEAM.get(message.sender, "System"),
                    "kind": message.kind, "content": self._redact(message.content), "data": data,
                    "timestamp": float(message.timestamp), "files": files,
                })
                run.current_step = int(message.step)
                run.current_role = message.sender
                run.step_count = max(run.step_count, int(message.step))
                if message.kind == "analysis" and isinstance(data.get("query_analysis"), str):
                    run.query_analysis = data["query_analysis"]
                if message.kind == "routing" and isinstance(data.get("tools"), list):
                    run.routed_tools = [str(name) for name in data["tools"]]
                if usage is not None:
                    run.usage_by_model = usage
                self._changed(run)
                if time.monotonic() - run.last_persist >= PERSIST_INTERVAL:
                    self._persist(run)
        except Exception:  # a listener must never break the agents
            log.exception("Could not record a message for run %s", run.id)

    def _complete(self, run: Run, result: Dict[str, Any]) -> None:
        with self._lock:
            run.step_count = int(result.get("step_count") or run.step_count)
            if result.get("query_analysis") is not None:
                run.query_analysis = self._redact(str(result["query_analysis"]))
            run.final_output = self._redact(_text(result.get("final_output")))
            run.direct_output = self._redact(_text(result.get("direct_output")))
            run.memory = self._redact(make_json_serializable_truncated(result.get("memory") or {}, 20000))
            run.execution_time = result.get("execution_time")
            run.usage_by_model = result.get("usage") or run.usage_by_model
            run.answer_preview = preview(run.direct_output or run.final_output)
            self._finish(run, "completed")

    def _cancelled(self, run: Run, partial: Dict[str, Any]) -> None:
        with self._lock:
            run.memory = self._redact(make_json_serializable_truncated(partial.get("memory") or {}, 20000))
            run.execution_time = partial.get("execution_time")
            run.usage_by_model = partial.get("usage") or run.usage_by_model
            if run.deadline_hit:
                self._fail(run, DEADLINE_MESSAGE)
            elif self._shutting_down:
                self._fail(run, STOPPED_MESSAGE)
            else:
                self._finish(run, "cancelled")

    def _post_system(self, run: Run, kind: str, content: str) -> None:
        run.messages.append({
            "index": len(run.messages), "step": run.current_step, "sender": "System", "recipient": "User",
            "team": "System", "kind": kind, "content": content, "data": {}, "timestamp": time.time(), "files": [],
        })

    def _fail(self, run: Run, error: str) -> None:
        self._post_system(run, "error", error)
        run.error = error
        self._finish(run, "failed")

    def _finish(self, run: Run, status: str) -> None:
        run.status = status
        run.finished_at = now_iso()
        run.current_role = None
        self._persist(run, urgent=True)
        self._changed(run)
        run.done.set()


def _text(value: Any) -> Optional[str]:
    return None if value is None else str(value)

