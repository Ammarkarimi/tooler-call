"""OpenAI's hosted code interpreter, shared by the tools that run code (Python, Code_Runner, Diagram_Generator).

The code runs in an isolated container on OpenAI's side with no internet access, never on this machine.
One container is kept per run (keyed by the run's output folder) and reused while it is alive:
OpenAI bills containers per session, and runs must not see each other's files.
"""

from __future__ import annotations

import os
import re
import threading
import time
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, List, Optional, Tuple

from ..engine import USAGE, is_reasoning_model

CONTAINER_IDLE = 15 * 60          # OpenAI expires idle containers after 20 minutes
SANDBOX_MODEL_FALLBACK = "gpt-4.1-mini"
# Model that drives the sandbox for the engineering tools (Code_Runner, Diagram_Generator): it follows the
# step-by-step instructions far more reliably than gpt-4o. TOOLER_SANDBOX_MODEL overrides it ("run" = run's model).
SANDBOX_MODEL = "gpt-5.4-mini"
IMAGE_NAME = re.compile(r"[\w.-]{1,80}\.(png|jpe?g|gif|webp)", re.IGNORECASE)
SANDBOX_LINK = re.compile(r"\[([^\]]*)\]\(sandbox:[^)]*\)")

_containers: Dict[str, Tuple[str, float]] = {}
_containers_lock = threading.Lock()


def engineering_models(run_model: Optional[str]) -> List[str]:
    """Models to try, in order, for the engineering tools' sandbox."""
    wanted = (os.getenv("TOOLER_SANDBOX_MODEL") or SANDBOX_MODEL).strip()
    models = [run_model] if wanted.lower() == "run" else [wanted, run_model]
    return [m for m in dict.fromkeys(models) if m]


def openai_client(timeout: float) -> Any:
    from openai import OpenAI

    return OpenAI(max_retries=2, timeout=timeout)


def container_key(output_dir: str) -> str:
    return os.path.abspath(output_dir)


def reusable_container(key: str) -> Optional[str]:
    now = time.monotonic()
    with _containers_lock:
        for other, (_, used) in list(_containers.items()):
            if now - used > CONTAINER_IDLE:
                del _containers[other]
        entry = _containers.get(key)
        return entry[0] if entry else None


def remember_container(key: str, container_id: Optional[str]) -> None:
    if container_id:
        with _containers_lock:
            _containers[key] = (container_id, time.monotonic())


def forget_container(key: str) -> None:
    with _containers_lock:
        _containers.pop(key, None)


def ensure_container(client: Any, key: str) -> str:
    """The run's container, created now if there is none (needed to upload files before the code runs)."""
    existing = reusable_container(key)
    if existing:
        return existing
    container = client.containers.create(name=f"tooler-{abs(hash(key)) % 10 ** 8}",
                                         expires_after={"anchor": "last_active_at", "minutes": 20})
    remember_container(key, container.id)
    return container.id


def upload(client: Any, container_id: str, name: str, data: bytes) -> str:
    """Put a file into the container; returns its path there (OpenAI adds a random prefix to the name)."""
    created = client.containers.files.create(container_id=container_id, file=(name, data))
    return getattr(created, "path", None) or f"/mnt/data/{name}"


@dataclass
class SandboxRun:
    model: str = ""
    cells: List[str] = field(default_factory=list)       # code that ran, in order
    outputs: List[str] = field(default_factory=list)     # printed output of each cell ("" if none)
    answer: str = ""
    container_id: Optional[str] = None
    citations: List[Tuple[str, str, str]] = field(default_factory=list)  # (container_id, file_id, filename)
    error: Optional[str] = None
    finished: bool = True        # False: the model never gave its final answer (see done_marker)

    @property
    def logs(self) -> str:
        return "\n".join(o for o in self.outputs if o)


def _respond(client: Any, model: str, instructions: str, prompt: Any, container: Any,
             previous_response_id: Optional[str] = None) -> Any:
    kwargs: Dict[str, Any] = {}
    if not is_reasoning_model(model):
        kwargs["temperature"] = 0
    if previous_response_id:
        kwargs["previous_response_id"] = previous_response_id
    return client.responses.create(
        model=model,
        instructions=instructions,
        input=prompt,
        tools=[{"type": "code_interpreter", "container": container}],
        tool_choice="auto" if previous_response_id else "required",
        include=["code_interpreter_call.outputs"],
        **kwargs,
    )


def _collect(response: Any, run: SandboxRun) -> None:
    usage = getattr(response, "usage", None)
    if usage is not None:
        USAGE.add(run.model, getattr(usage, "input_tokens", 0) or 0, getattr(usage, "output_tokens", 0) or 0)
    for item in getattr(response, "output", None) or []:
        kind = getattr(item, "type", "")
        if kind == "code_interpreter_call":
            run.container_id = getattr(item, "container_id", None) or run.container_id
            if getattr(item, "code", None):
                run.cells.append(item.code.strip())
                run.outputs.append("\n".join(out.logs.strip() for out in getattr(item, "outputs", None) or []
                                             if getattr(out, "type", "") == "logs" and getattr(out, "logs", None)))
        elif kind == "message":
            for part in getattr(item, "content", None) or []:
                for note in getattr(part, "annotations", None) or []:
                    if getattr(note, "type", "") == "container_file_citation":
                        run.citations.append((note.container_id, note.file_id, note.filename))
    answer = (getattr(response, "output_text", "") or "").strip()
    run.answer = SANDBOX_LINK.sub(r"\1", answer)  # links that only work inside the sandbox


def run_in_sandbox(client: Any, key: str, model: Any, instructions: str, prompt: Any,
                   container: Optional[str] = None, done_marker: Optional[str] = None, max_rounds: int = 4,
                   remaining: Optional[Callable[[], float]] = None) -> SandboxRun:
    """Let the model write and run code in the run's container.

    ``model`` is a model or a list to try in order (a key may not have the first, or a model may not support the
    code interpreter); the fallback model is tried last. The first model runs in the run's container (or
    ``container``), later attempts in a new one. With ``done_marker``, the model must start its final message with it;
    until it does (models sometimes stop after a step or two), the conversation is continued, up to
    ``max_rounds`` responses, and the answer is the text after the marker.
    """
    models = [m for m in dict.fromkeys((list(model) if isinstance(model, (list, tuple)) else [model])
                                       + [SANDBOX_MODEL_FALLBACK]) if m]
    remaining = remaining or (lambda: 1e9)
    attempts: List[Tuple[str, Any]] = []
    reuse = container or reusable_container(key)
    if reuse:
        attempts.append((models[0], reuse))
    attempts += [(m, {"type": "auto"}) for m in models]
    response, last_error = None, None
    run = SandboxRun()
    for attempt_model, box in attempts:
        try:
            response = _respond(client, attempt_model, instructions, prompt, box)
            run.model = attempt_model
            break
        except Exception as exc:  # expired container, unsupported model, ...
            last_error = exc
            if isinstance(box, str):
                forget_container(key)
    if response is None:
        run.error = f"The sandbox failed: {type(last_error).__name__}: {last_error}"
        return run
    _collect(response, run)
    rounds = 1
    while done_marker and done_marker not in run.answer and rounds < max_rounds and remaining() > 12:
        try:
            response = _respond(client, run.model, instructions,
                                f"Continue: do the remaining steps now. When everything is done, start your final "
                                f"message with {done_marker}", run.container_id or {"type": "auto"},
                                previous_response_id=response.id)
        except Exception:
            break
        _collect(response, run)
        rounds += 1
    if done_marker:
        if done_marker in run.answer:
            run.answer = run.answer.rsplit(done_marker, 1)[1].strip()
        else:
            run.finished = False
    remember_container(key, run.container_id)
    return run


def save_images(client: Any, run: SandboxRun, output_dir: str, limit: int = 4) -> List[str]:
    """Download images the code produced into the run's folder (the apps show them)."""
    saved: List[str] = []
    seen = set()
    for container_id, file_id, filename in run.citations:
        name = os.path.basename(filename or "")
        if len(saved) >= limit or name in seen or not IMAGE_NAME.fullmatch(name):
            continue
        seen.add(name)
        try:
            data = client.containers.files.content.retrieve(file_id, container_id=container_id).read()
        except Exception:
            continue
        if not data or len(data) > 10 * 1024 * 1024:
            continue
        os.makedirs(output_dir, exist_ok=True)
        path = os.path.join(output_dir, name)
        with open(path, "wb") as handle:
            handle.write(data)
        saved.append(path)
    return saved


def find_container_file(client: Any, container_id: str, pattern: str) -> Optional[Tuple[str, str]]:
    """(file_id, path) of the newest file in the container whose path matches ``pattern``."""
    try:
        files = list(client.containers.files.list(container_id=container_id, order="desc", limit=50))
    except Exception:
        return None
    regex = re.compile(pattern, re.IGNORECASE)
    for entry in files:
        path = getattr(entry, "path", "") or ""
        if regex.search(path):
            return entry.id, path
    return None
