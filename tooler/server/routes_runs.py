"""Run endpoints: create, list, inspect, stream (SSE), cancel, files, transcript, delete."""

from __future__ import annotations

import asyncio
import json
from typing import Any, AsyncIterator, Dict, List, Literal, Optional

from fastapi import APIRouter, Depends, Query, Request, Response
from fastapi.responses import FileResponse, StreamingResponse
from pydantic import BaseModel, Field
from starlette.concurrency import run_in_threadpool

from .cloud import invocation_deadline, keep_alive
from .deps import ServerContext, get_ctx, require_admin, require_user, require_user_q
from .errors import ApiError, not_found
from .routes_public import file_response
from .runs import FOREIGN_POLL, RunManager
from .serve import STOPPING
from .validation import clamp, require_api_key, resolve_model, resolve_tools

router = APIRouter()

PING_INTERVAL = 15.0
RUN_STATUSES = ("queued", "running", "completed", "failed", "cancelled")


class CreateRunRequest(BaseModel):
    question: str = Field(min_length=1, max_length=8000)
    image_id: Optional[str] = Field(None, max_length=200)
    model: Optional[str] = Field(None, max_length=200)
    tools: Optional[List[str]] = Field(None, max_length=256)
    max_steps: Optional[int] = None
    max_time: Optional[float] = None
    share_verifier_feedback: Optional[bool] = None
    source: Literal["app", "admin"] = "app"


@router.post("/api/runs", status_code=201, dependencies=[Depends(require_user)])
async def create_run(body: CreateRunRequest, ctx: ServerContext = Depends(get_ctx)) -> Dict[str, Any]:
    deadline = invocation_deadline()
    summary = await run_in_threadpool(_create_run, body, ctx, deadline)
    if ctx.hosting.serverless:
        # The run executes in this function after the response: keep the invocation alive until it ends.
        run_id, limit = summary["id"], float(summary["max_time"]) + 120.0
        keep_alive(lambda: asyncio.to_thread(ctx.runs.wait_settled, run_id, limit))
    return summary


def _create_run(body: CreateRunRequest, ctx: ServerContext, deadline: Optional[float]) -> Dict[str, Any]:
    question = body.question.strip()
    if not question:
        raise ApiError(422, "validation_error", "question: must not be empty")
    require_api_key(ctx.store)
    cfg = ctx.store.config()
    model = resolve_model(body.model, cfg)
    if body.tools is None:
        tools = ctx.catalog.available_names(cfg["default_tools"])
        if not tools:
            raise ApiError(400, "bad_request", "None of the default tools is available. Choose tools explicitly.")
    else:
        tools = resolve_tools(body.tools, ctx.catalog)
    image_id = (body.image_id or "").strip() or None
    if image_id and ctx.uploads.resolve_image(image_id) is None:
        raise ApiError(400, "invalid_image", "Unknown image. Upload it again.")
    return ctx.runs.create(
        question=question, image_id=image_id, model=model, tools=tools,
        max_steps=clamp(body.max_steps, cfg["max_steps_default"], 1, cfg["max_steps_cap"]),
        max_time=clamp(body.max_time, cfg["max_time_default"], 10, cfg["max_time_cap"]),
        share_verifier_feedback=(cfg["share_verifier_feedback"] if body.share_verifier_feedback is None
                                 else body.share_verifier_feedback),
        source=body.source, deadline=deadline)


@router.get("/api/runs", dependencies=[Depends(require_user)])
def list_runs(limit: int = Query(50, ge=1, le=200), offset: int = Query(0, ge=0), status: Optional[str] = None,
              q: Optional[str] = Query(None, max_length=500), ctx: ServerContext = Depends(get_ctx)) -> Dict[str, Any]:
    if status and status not in RUN_STATUSES:
        raise ApiError(422, "validation_error", f"status: must be one of {', '.join(RUN_STATUSES)}")
    items, total = ctx.runs.list(limit, offset, status or None, q)
    return {"items": items, "total": total}


@router.get("/api/runs/{run_id}", dependencies=[Depends(require_user)])
def get_run(run_id: str, ctx: ServerContext = Depends(get_ctx)) -> Dict[str, Any]:
    return ctx.runs.detail(ctx.runs.get(run_id))


@router.post("/api/runs/{run_id}/cancel", dependencies=[Depends(require_user)])
def cancel_run(run_id: str, ctx: ServerContext = Depends(get_ctx)) -> Dict[str, Any]:
    return ctx.runs.cancel(run_id)


@router.delete("/api/runs/{run_id}", status_code=204, dependencies=[Depends(require_admin)])
def delete_run(run_id: str, ctx: ServerContext = Depends(get_ctx)) -> Response:
    ctx.runs.delete(run_id)
    return Response(status_code=204)


@router.get("/api/runs/{run_id}/files/{path:path}", dependencies=[Depends(require_user_q)])
def run_file(run_id: str, path: str, ctx: ServerContext = Depends(get_ctx)) -> FileResponse:
    ctx.runs.get(run_id)
    resolved = ctx.runs.fetch_file(run_id, path)
    if resolved is None:
        raise not_found("File not found.")
    return file_response(resolved)


@router.get("/api/runs/{run_id}/transcript.md", dependencies=[Depends(require_user_q)])
def transcript(run_id: str, ctx: ServerContext = Depends(get_ctx)) -> Response:
    text = ctx.runs.transcript(ctx.runs.get(run_id))
    return Response(text, media_type="text/markdown; charset=utf-8",
                    headers={"Content-Disposition": f'attachment; filename="tooler-run-{run_id}.md"',
                             "Cache-Control": "no-cache"})


# --------------------------------------------------------------------------- #
# Server-Sent Events
# --------------------------------------------------------------------------- #
def sse(event: str, data: Any, event_id: Optional[int] = None) -> str:
    head = f"event: {event}\n" + (f"id: {event_id}\n" if event_id is not None else "")
    return head + f"data: {json.dumps(data, ensure_ascii=False, default=str)}\n\n"


async def event_stream(runs: RunManager, run_id: str, after: int) -> AsyncIterator[str]:
    """Replay messages with index > after, then follow the run live until it ends.

    Worker threads only set an ``asyncio.Event`` (via ``call_soon_threadsafe``);
    the stream always reads from the run's message list, tracking the last index
    sent, so replay and live delivery have no gaps and no duplicates.
    """
    loop = asyncio.get_running_loop()
    wake = asyncio.Event()
    runs.subscribe(run_id, loop, wake)
    sent = after
    status_revision: Optional[int] = None
    last_write = loop.time()
    try:
        while not STOPPING.is_set():
            wake.clear()
            snapshot = runs.events_since(run_id, sent)
            if snapshot is None:  # deleted while streaming
                return
            messages, summary, revision, finished = snapshot
            for message in messages:
                yield sse("message", message, message["index"])
                sent = message["index"]
                last_write = loop.time()
            if finished:
                yield sse("done", summary)
                return
            if revision != status_revision:
                status_revision = revision
                yield sse("status", summary)
                last_write = loop.time()
            # Wake on changes; check now and then whether the server is stopping, and keep the connection alive.
            # A run that another instance executes is followed by re-reading it from the shared store.
            while not wake.is_set() and not STOPPING.is_set():
                try:
                    await asyncio.wait_for(wake.wait(), timeout=min(1.0, PING_INTERVAL))
                except asyncio.TimeoutError:
                    if runs.is_foreign(run_id):
                        await run_in_threadpool(runs.refresh, run_id, FOREIGN_POLL)
                    if loop.time() - last_write >= PING_INTERVAL:
                        yield ": ping\n\n"
                        last_write = loop.time()
    finally:
        runs.unsubscribe(run_id, loop, wake)


@router.get("/api/runs/{run_id}/events", dependencies=[Depends(require_user_q)])
def run_events(run_id: str, request: Request, after: int = -1,
               ctx: ServerContext = Depends(get_ctx)) -> StreamingResponse:
    ctx.runs.get(run_id)
    last_event_id = request.headers.get("last-event-id", "")
    if last_event_id.strip().lstrip("-").isdigit():  # EventSource's own reconnect
        after = max(after, int(last_event_id))
    return StreamingResponse(event_stream(ctx.runs, run_id, max(after, -1)), media_type="text/event-stream",
                             headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})
