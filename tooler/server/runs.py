"""Background agent runs: queueing, live messages, cancellation and persistence.

Each run executes :func:`tooler.solver.construct_solver` + ``solve`` in its own
thread. At most ``max_concurrent_runs`` run at once; the rest wait in a FIFO
queue. Every agent message is turned into a ``RunMessage`` and pushed to the
event-stream subscribers; ``runs/<id>/run.json`` is rewritten on every status
change, at most once a second while messages arrive, and at the end.
"""

from __future__ import annotations

import asyncio
import logging
import os
import shutil
import threading
import time
from collections import deque
from dataclasses import dataclass, field, fields
from pathlib import Path
from typing import Any, Deque, Dict, List, Optional, Set, Tuple

from ..conversation import ROLE_TEAM, Conversation, Message
from ..engine import USAGE
from ..solver import SolveCancelled, construct_solver
from ..utils import make_json_serializable_truncated
from .errors import ApiError, not_found
from .media import EXAMPLES_DIR, UploadStore, image_url
from .settings import SettingsStore
from .storage import (ensure_dir, file_url, find_images, iso, new_id, now_iso, parse_iso, preview, read_json,
                      utc_now, write_json)
from .usage import per_model, totals

log = logging.getLogger("tooler.server")

TERMINAL = ("completed", "failed", "cancelled")
STOPPED_MESSAGE = "The server stopped before this run finished."
PERSIST_INTERVAL = 1.0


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
    final_output: Optional[str] = None
    direct_output: Optional[str] = None
    memory: Dict[str, Any] = field(default_factory=dict)
    execution_time: Optional[float] = None
    # Runtime state (not persisted).
    cancel_event: threading.Event = field(default_factory=threading.Event, repr=False, compare=False)
    revision: int = field(default=0, compare=False)
    seen_files: Set[str] = field(default_factory=set, repr=False, compare=False)
    last_persist: float = field(default=0.0, compare=False)

    RUNTIME = ("cancel_event", "revision", "seen_files", "last_persist")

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


class RunManager:
    def __init__(self, data_dir: Path, store: SettingsStore, uploads: UploadStore) -> None:
        self.dir = ensure_dir(data_dir / "runs")
        self.store = store
        self.uploads = uploads
        self._runs: Dict[str, Run] = {}
        self._queue: Deque[str] = deque()
        self._active = 0
        self._shutting_down = False
        self._lock = threading.RLock()
        self._subscribers: Dict[str, Set[Tuple[asyncio.AbstractEventLoop, asyncio.Event]]] = {}
        # Agents see absolute paths (they need them); what we store and show uses short labels.
        labels = {}
        for folder, label in ((data_dir, "tooler-data"), (EXAMPLES_DIR, "examples")):
            for form in {str(folder), os.path.abspath(folder), str(Path(folder).resolve())}:
                labels[form.rstrip(os.sep) + os.sep] = label + "/"
        self._path_labels = sorted(labels.items(), key=lambda item: len(item[0]), reverse=True)
        self._load()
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

    def _persist(self, run: Run) -> None:
        run.last_persist = time.monotonic()
        try:
            write_json(self.run_dir(run.id) / "run.json", run.record())
        except OSError as exc:  # keep the run going; the next write may succeed
            log.error("Could not save run %s: %s", run.id, exc)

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
                "final_output": run.final_output, "direct_output": run.direct_output, "memory": run.memory,
                "execution_time": run.execution_time, "usage_by_model": per_model(run.usage_by_model, pricing),
            })
            return body

    def get(self, run_id: str) -> Run:
        with self._lock:
            run = self._runs.get(run_id)
        if run is None:
            raise not_found("Run not found.")
        return run

    def list(self, limit: int = 50, offset: int = 0, status: Optional[str] = None,
             q: Optional[str] = None) -> Tuple[List[Dict[str, Any]], int]:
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
               max_time: int, share_verifier_feedback: bool, source: str) -> Dict[str, Any]:
        now = utc_now()
        run = Run(id=new_id(), question=question, image_id=image_id, model=model, tools=list(tools),
                  max_steps=max_steps, max_time=max_time, share_verifier_feedback=share_verifier_feedback,
                  source=source, created_at=iso(now) or "", created_ts=now.timestamp())
        ensure_dir(self.run_dir(run.id))
        with self._lock:
            if self._shutting_down:
                raise ApiError(503, "unavailable", "The server is shutting down.")
            self._runs[run.id] = run
            self._queue.append(run.id)
            self._persist(run)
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
                self._active += 1
                run.status = "running"
                run.started_at = now_iso()
                self._persist(run)
                self._changed(run)
                threading.Thread(target=self._work, args=(run,), name=f"tooler-run-{run.id}", daemon=True).start()

    def cancel(self, run_id: str) -> Dict[str, Any]:
        with self._lock:
            run = self.get(run_id)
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
        with self._lock:
            run = self.get(run_id)
            if run.status not in TERMINAL:
                raise ApiError(409, "conflict", "The run is still in progress. Cancel it first.")
            del self._runs[run.id]
            self._changed(run)
        shutil.rmtree(self.run_dir(run.id), ignore_errors=True)

    def shutdown(self) -> None:
        """Stop accepting work: queued runs fail now, running runs stop before their next agent turn."""
        with self._lock:
            self._shutting_down = True
            while self._queue:
                run = self._runs.get(self._queue.popleft())
                if run is not None and run.status == "queued":
                    self._fail(run, STOPPED_MESSAGE)
            for run in self._runs.values():
                if run.status == "running":
                    run.cancel_event.set()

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
            if self._shutting_down:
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
        self._persist(run)
        self._changed(run)


def _text(value: Any) -> Optional[str]:
    return None if value is None else str(value)

