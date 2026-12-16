"""Background benchmark and toolset-optimization jobs for the admin app."""

from __future__ import annotations

import logging
import threading
import time
from dataclasses import dataclass, field, fields
from pathlib import Path
from typing import Any, Dict, List, Optional

from ..benchmarks import load_examples
from ..engine import USAGE
from .errors import ApiError, not_found
from .settings import SettingsStore
from .storage import ensure_dir, iso, new_id, now_iso, parse_iso, preview, read_json, utc_now, write_json
from .usage import totals

log = logging.getLogger("tooler.server")

TERMINAL = ("completed", "failed", "cancelled")
STOPPED_MESSAGE = "The server stopped before this job finished."
MAX_LOG_LINES = 2000
PERSIST_INTERVAL = 1.0


@dataclass
class Job:
    id: str
    kind: str
    params: Dict[str, Any]
    created_at: str
    created_ts: float
    status: str = "queued"
    started_at: Optional[str] = None
    finished_at: Optional[str] = None
    progress: Dict[str, int] = field(default_factory=lambda: {"done": 0, "total": 0})
    accuracy: Optional[float] = None
    error: Optional[str] = None
    usage_by_model: Dict[str, Dict[str, int]] = field(default_factory=dict)
    results: List[Dict[str, Any]] = field(default_factory=list)
    summary: Optional[Dict[str, Any]] = None
    log: List[str] = field(default_factory=list)
    # Runtime state (not persisted).
    stop_event: threading.Event = field(default_factory=threading.Event, repr=False, compare=False)
    last_persist: float = field(default=float("-inf"), compare=False)

    RUNTIME = ("stop_event", "last_persist")

    def record(self) -> Dict[str, Any]:
        return {f.name: getattr(self, f.name) for f in fields(self) if f.name not in self.RUNTIME}

    @classmethod
    def from_record(cls, record: Dict[str, Any]) -> "Job":
        known = {f.name for f in fields(cls)} - set(cls.RUNTIME)
        data = {key: value for key, value in record.items() if key in known}
        if "created_ts" not in data:
            created = parse_iso(data.get("created_at"))
            data["created_ts"] = created.timestamp() if created else 0.0
        return cls(**data)


class JobManager:
    def __init__(self, data_dir: Path, store: SettingsStore) -> None:
        self.dir = ensure_dir(data_dir / "jobs")
        self.store = store
        self._jobs: Dict[str, Job] = {}
        self._lock = threading.RLock()
        self._shutting_down = False
        for path in sorted(self.dir.glob("*/job.json")):
            try:
                job = Job.from_record(read_json(path))
            except Exception as exc:
                log.warning("Skipping unreadable job %s: %s", path.parent.name, exc)
                continue
            if job.id != path.parent.name:
                continue
            if job.status not in TERMINAL:
                job.error = STOPPED_MESSAGE
                self._log(job, STOPPED_MESSAGE)
                self._finish(job, "failed")
            self._jobs[job.id] = job

    # ------------------------------------------------------------------ views
    def public(self, job: Job, pricing: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        pricing = pricing if pricing is not None else self.store.get("pricing")
        with self._lock:
            return {
                "id": job.id, "kind": job.kind, "status": job.status, "params": dict(job.params),
                "created_at": job.created_at, "started_at": job.started_at, "finished_at": job.finished_at,
                "progress": dict(job.progress), "accuracy": job.accuracy, "error": job.error,
                "usage": totals(job.usage_by_model, pricing),
            }

    def detail(self, job: Job) -> Dict[str, Any]:
        with self._lock:
            body = self.public(job)
            body.update({"results": [dict(r) for r in job.results], "summary": job.summary, "log": list(job.log)})
            return body

    def get(self, job_id: str) -> Job:
        with self._lock:
            job = self._jobs.get(job_id)
        if job is None:
            raise not_found("Job not found.")
        return job

    def list(self) -> List[Dict[str, Any]]:
        pricing = self.store.get("pricing")
        with self._lock:
            jobs = sorted(self._jobs.values(), key=lambda j: (j.created_ts, j.id), reverse=True)
            return [self.public(job, pricing) for job in jobs]

    def records(self) -> List[Dict[str, Any]]:
        with self._lock:
            return [job.record() for job in self._jobs.values()]

    # ------------------------------------------------------------------ lifecycle
    def create(self, kind: str, params: Dict[str, Any]) -> Dict[str, Any]:
        now = utc_now()
        job = Job(id=new_id(), kind=kind, params=params, created_at=iso(now) or "", created_ts=now.timestamp())
        ensure_dir(self.dir / job.id)
        with self._lock:
            if self._shutting_down:
                raise ApiError(503, "unavailable", "The server is shutting down.")
            self._jobs[job.id] = job
            self._persist(job)
        threading.Thread(target=self._work, args=(job,), name=f"tooler-job-{job.id}", daemon=True).start()
        return self.public(job)

    def cancel(self, job_id: str) -> Dict[str, Any]:
        with self._lock:
            job = self.get(job_id)
            if job.status in TERMINAL:
                raise ApiError(409, "conflict", f"The job has already finished ({job.status}).")
            if not job.stop_event.is_set():
                job.stop_event.set()
                self._log(job, "Cancel requested: finishing the examples in progress.")
                self._persist(job)
            return self.public(job)

    def shutdown(self) -> None:
        with self._lock:
            self._shutting_down = True
            for job in self._jobs.values():
                if job.status not in TERMINAL:
                    job.stop_event.set()

    # ------------------------------------------------------------------ worker
    def _work(self, job: Job) -> None:
        with self._lock:
            if job.stop_event.is_set():
                self._finish(job, "cancelled")
                return
            job.status = "running"
            job.started_at = now_iso()
            self._persist(job)
        scope = None
        try:
            with USAGE.track() as scope:
                if job.kind == "benchmark":
                    self._benchmark(job, scope)
                else:
                    self._optimize(job, scope)
            with self._lock:
                job.usage_by_model = scope.snapshot()
                if self._shutting_down and job.stop_event.is_set():
                    job.error = STOPPED_MESSAGE
                    self._finish(job, "failed")
                elif job.stop_event.is_set():
                    self._log(job, "Cancelled.")
                    self._finish(job, "cancelled")
                else:
                    self._finish(job, "completed")
        except Exception as exc:
            log.warning("Job %s failed: %s", job.id, type(exc).__name__)
            with self._lock:
                if scope is not None:
                    job.usage_by_model = scope.snapshot()
                job.error = self.store.scrub(f"{type(exc).__name__}: {exc}")[:500]
                self._log(job, f"Failed: {job.error}")
                self._finish(job, "failed")

    def _progress(self, job: Job, scope: Any, label: Optional[str] = None):
        def callback(record: Dict[str, Any]) -> None:
            try:
                error = record.get("error")
                error = self.store.scrub(str(error))[:500] if error else None
                pid = str(record.get("pid"))
                if label is not None:
                    pid = f"{pid} [{label(record)}]"
                correct = None if error else bool(record.get("correct"))
                mark = "error: " + error[:120] if error else ("correct" if correct else "wrong")
                with self._lock:
                    job.progress["done"] += 1
                    job.results.append({"pid": pid, "correct": correct,
                                        "answer_preview": preview(record.get("response"), tail=True), "error": error})
                    self._log(job, f"[{job.progress['done']}/{job.progress['total']}] pid={pid}: {mark}"
                                   f" ({record.get('seconds', 0)}s)")
                    job.usage_by_model = scope.snapshot()
                    if time.monotonic() - job.last_persist >= PERSIST_INTERVAL:
                        self._persist(job)
            except Exception:
                log.exception("Could not record progress for job %s", job.id)
        return callback

    def _benchmark(self, job: Job, scope: Any) -> None:
        from ..benchmarks.runner import run_benchmark

        p = job.params
        examples = load_examples(p["task"], p["split"], p["n"])
        with self._lock:
            job.progress["total"] = len(examples)
            self._log(job, f"Benchmark {p['task']} with {p['method']} on {len(examples)} {p['split']} examples "
                           f"({p['model']}, {p['workers']} workers).")
            self._persist(job)
        out = run_benchmark(p["task"], p["method"], p["tools"], model=p["model"], split=p["split"],
                            examples=examples, out_dir=str(self.dir / job.id / "outputs"), workers=p["workers"],
                            max_steps=p["max_steps"], max_time=p["max_time"], verbose=False,
                            progress_callback=self._progress(job, scope), should_stop=job.stop_event.is_set,
                            cache_dir=str(self.dir / job.id / "cache"))
        summary = dict(out["summary"])
        summary["usage"] = scope.snapshot()
        with self._lock:
            job.summary = summary
            job.accuracy = summary["accuracy"] if summary.get("n") else None
            self._log(job, f"Accuracy {summary['accuracy']}% ({summary['correct']}/{summary['n']}).")

    def _optimize(self, job: Job, scope: Any) -> None:
        from ..benchmarks.runner import run_benchmark
        from ..optimizer import optimize_toolset

        p = job.params
        base = list(p["base_tools"])
        candidates = [t for t in p["candidates"] if t not in base]
        examples = load_examples(p["task"], "validation", p["n"])
        with self._lock:
            job.progress["total"] = len(examples) * (1 + len(candidates))
            self._log(job, f"Toolset optimization for {p['task']} on {len(examples)} validation examples: "
                           f"base {base}, {len(candidates)} candidates ({p['model']}).")
            self._persist(job)

        def label(record: Dict[str, Any]) -> str:
            added = [t for t in record.get("tools") or [] if t not in base]
            return "base" if not added else "+" + "+".join(added)

        common = dict(model=p["model"], workers=p["workers"], max_steps=p["max_steps"], max_time=p["max_time"],
                      verbose=False, progress_callback=self._progress(job, scope, label),
                      should_stop=job.stop_event.is_set, cache_dir=str(self.dir / job.id / "cache"))
        report = optimize_toolset(p["task"], candidates, base_tools=base, n=p["n"],
                                  out_dir=str(self.dir / job.id / "outputs"), **common)
        accuracy: Optional[float] = None
        optimized = report.get("optimized_toolset")
        if optimized is not None and not report.get("stopped_early"):
            added = [t for t in optimized if t not in base]
            if not added:
                accuracy = report.get("baseline_accuracy")
            elif len(added) == 1:
                accuracy = report.get("tool_accuracies", {}).get(added[0])
            elif not job.stop_event.is_set():
                # D* combines several tools: measure it once so the job reports its real accuracy.
                with self._lock:
                    job.progress["total"] += len(examples)
                    self._log(job, f"Evaluating the optimized toolset {optimized}.")
                result = run_benchmark(p["task"], "octotools", optimized, examples=examples,
                                       out_dir=str(self.dir / job.id / "outputs" / "optimized"), **common)
                if not result["summary"].get("stopped_early"):
                    accuracy = result["summary"]["accuracy"]
                    report["optimized_accuracy"] = accuracy
        with self._lock:
            job.summary = {**report, "usage": scope.snapshot()}
            job.accuracy = accuracy
            if optimized is not None:
                self._log(job, f"Optimized toolset: {optimized}"
                               + (f" (accuracy {accuracy}%)." if accuracy is not None else "."))

    # ------------------------------------------------------------------ helpers
    def _log(self, job: Job, line: str) -> None:
        job.log.append(f"{now_iso()} {line}")
        if len(job.log) > MAX_LOG_LINES:
            del job.log[: len(job.log) - MAX_LOG_LINES]

    def _persist(self, job: Job) -> None:
        job.last_persist = time.monotonic()
        try:
            write_json(self.dir / job.id / "job.json", job.record())
        except OSError as exc:
            log.error("Could not save job %s: %s", job.id, exc)

    def _finish(self, job: Job, status: str) -> None:
        job.status = status
        job.finished_at = now_iso()
        self._persist(job)
