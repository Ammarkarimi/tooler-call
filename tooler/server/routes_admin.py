"""Admin endpoints: setup/login, secrets, settings, tool runner, usage, benchmarks and jobs."""

from __future__ import annotations

import concurrent.futures
import contextvars
import functools
import inspect
import time
from typing import Annotated, Any, Dict, List, Literal, Optional, Union

from fastapi import APIRouter, Body, Depends, Query, Request
from fastapi.responses import FileResponse
from pydantic import BaseModel, ConfigDict, Field, TypeAdapter, ValidationError

from .. import benchmarks
from ..toolbox import Toolbox, registered_tools
from ..utils import make_json_serializable_truncated
from . import secrets as secrets_mod
from .auth import TokenInfo, hash_password
from .deps import ServerContext, client_id, get_ctx, require_admin, require_admin_q
from .errors import ApiError, not_found, validation_error
from .routes_public import file_response
from .secrets import SECRET_SPECS
from .storage import ensure_dir, file_url, find_images, is_hex_id, new_id, safe_join
from .usage import usage_report
from .validation import clamp, require_api_key, resolve_model, resolve_tools

router = APIRouter()
admin = [Depends(require_admin)]


# --------------------------------------------------------------------------- #
# Setup, login, password
# --------------------------------------------------------------------------- #
class SetupRequest(BaseModel):
    setup_code: str = Field(max_length=64)
    password: str = Field(min_length=8, max_length=256)


class LoginRequest(BaseModel):
    password: str = Field(max_length=256)


class PasswordChange(BaseModel):
    current_password: str = Field(max_length=256)
    new_password: str = Field(min_length=8, max_length=256)


@router.get("/api/admin/status")
def admin_status(ctx: ServerContext = Depends(get_ctx)) -> Dict[str, Any]:
    return ctx.auth.status()


@router.post("/api/admin/setup")
def admin_setup(body: SetupRequest, request: Request, ctx: ServerContext = Depends(get_ctx)) -> Dict[str, Any]:
    token, info = ctx.auth.setup(body.setup_code, body.password, client_id(request))
    return info.public(token)


@router.post("/api/admin/login")
def admin_login(body: LoginRequest, request: Request, ctx: ServerContext = Depends(get_ctx)) -> Dict[str, Any]:
    token, info = ctx.auth.login(body.password, client_id(request))
    return info.public(token)


@router.get("/api/admin/me")
def admin_me(info: TokenInfo = Depends(require_admin)) -> Dict[str, Any]:
    return info.public()


@router.post("/api/admin/password", dependencies=admin)
def admin_password(body: PasswordChange, request: Request, ctx: ServerContext = Depends(get_ctx)) -> Dict[str, Any]:
    token, info = ctx.auth.change_password(body.current_password, body.new_password, client_id(request))
    return info.public(token)


# --------------------------------------------------------------------------- #
# Secrets
# --------------------------------------------------------------------------- #
class SecretUpdate(BaseModel):
    model_config = ConfigDict(populate_by_name=True)

    value: str = Field(max_length=1024)
    check: bool = Field(True, alias="validate")


def _secret_name(name: str) -> str:
    if name not in SECRET_SPECS:
        raise not_found(f"Unknown secret. Known: {', '.join(SECRET_SPECS)}.")
    return name


@router.get("/api/admin/secrets", dependencies=admin)
def list_secrets(ctx: ServerContext = Depends(get_ctx)) -> List[Dict[str, Any]]:
    return [ctx.store.secret_status(name) for name in SECRET_SPECS]


@router.put("/api/admin/secrets/{name}", dependencies=admin)
def put_secret(name: str, body: SecretUpdate, ctx: ServerContext = Depends(get_ctx)) -> Dict[str, Any]:
    name = _secret_name(name)
    value = body.value.strip()
    if not value:
        raise ApiError(422, "validation_error", "value: must not be empty")
    if any(c.isspace() for c in value) or not value.isprintable():
        raise ApiError(422, "validation_error", "value: must be a single line without spaces")
    if name == "OPENAI_API_KEY" and body.check:
        result = secrets_mod.check_openai_key(value)
        if not result.ok:
            message = result.message if result.rejected else (
                f"Could not verify the key: {result.message} Save it without checking to store it anyway.")
            raise ApiError(400, "invalid_api_key", message)
        ctx.store.set_secret(name, value)
        ctx.store.record_test(name, True, result.message)
    else:
        ctx.store.set_secret(name, value)
    return ctx.store.secret_status(name)


@router.delete("/api/admin/secrets/{name}", dependencies=admin)
def delete_secret(name: str, ctx: ServerContext = Depends(get_ctx)) -> Dict[str, Any]:
    name = _secret_name(name)
    ctx.store.delete_secret(name)
    return ctx.store.secret_status(name)


@router.post("/api/admin/secrets/OPENAI_API_KEY/test", dependencies=admin)
def test_openai_key(ctx: ServerContext = Depends(get_ctx)) -> Dict[str, Any]:
    value = ctx.store.secret_value("OPENAI_API_KEY")
    if not value:
        return {"ok": False, "message": "No OpenAI API key is configured.", "latency_ms": 0, "models": []}
    result = secrets_mod.check_openai_key(value)
    ctx.store.record_test("OPENAI_API_KEY", result.ok, result.message)
    return result.public()


# --------------------------------------------------------------------------- #
# Settings
# --------------------------------------------------------------------------- #
class ModelPrice(BaseModel):
    input_per_million: float = Field(ge=0, le=100000)
    output_per_million: float = Field(ge=0, le=100000)


class SettingsPatch(BaseModel):
    model_config = ConfigDict(extra="ignore")

    app_name: Optional[str] = Field(None, min_length=1, max_length=80)
    default_model: Optional[str] = Field(None, min_length=1, max_length=200)
    allowed_models: Optional[List[Annotated[str, Field(min_length=1, max_length=200)]]] = Field(None, max_length=100)
    default_tools: Optional[List[str]] = Field(None, max_length=100)
    disabled_tools: Optional[List[str]] = Field(None, max_length=100)
    max_steps_default: Optional[int] = Field(None, ge=1, le=50)
    max_steps_cap: Optional[int] = Field(None, ge=1, le=50)
    max_time_default: Optional[int] = Field(None, ge=10, le=3600)
    max_time_cap: Optional[int] = Field(None, ge=10, le=3600)
    tool_timeout: Optional[int] = Field(None, ge=5, le=600)
    max_concurrent_runs: Optional[int] = Field(None, ge=1, le=16)
    share_verifier_feedback: Optional[bool] = None
    user_access: Optional[Literal["open", "code"]] = None
    access_code: Optional[str] = Field(None, min_length=4, max_length=200)
    pricing: Optional[Dict[str, ModelPrice]] = Field(None, max_length=200)


@router.get("/api/admin/settings", dependencies=admin)
def get_settings(ctx: ServerContext = Depends(get_ctx)) -> Dict[str, Any]:
    return ctx.store.admin_view()


@router.patch("/api/admin/settings", dependencies=admin)
def patch_settings(body: SettingsPatch, ctx: ServerContext = Depends(get_ctx)) -> Dict[str, Any]:
    patch = body.model_dump(exclude_unset=True)
    if patch.get("access_code") is not None:
        patch["access_code"] = patch["access_code"].strip()
    return ctx.store.update(patch, hash_access_code=hash_password)


# --------------------------------------------------------------------------- #
# Try a tool
# --------------------------------------------------------------------------- #
class ToolRunRequest(BaseModel):
    arguments: Dict[str, Any] = Field(default_factory=dict)
    image_id: Optional[str] = Field(None, max_length=200)
    model: Optional[str] = Field(None, max_length=200)


@router.post("/api/admin/tools/{name}/run", dependencies=admin)
def run_tool(name: str, body: ToolRunRequest, ctx: ServerContext = Depends(get_ctx)) -> Dict[str, Any]:
    cls = registered_tools().get(name)
    if cls is None:
        raise not_found(f"Unknown tool: {name}")
    available, reason = ctx.catalog.availability(name, respect_disabled=False)
    if not available:
        raise ApiError(400, "unknown_tool", f"{name} is not available: {reason}")
    if getattr(cls, "require_llm_engine", False):
        require_api_key(ctx.store)
    cfg = ctx.store.config()
    model = (body.model or "").strip() or cfg["default_model"]
    arguments = dict(body.arguments)
    if body.image_id:
        image = ctx.uploads.resolve_image(body.image_id)
        if image is None:
            raise ApiError(400, "invalid_image", "Unknown image. Upload it again.")
        arguments["image"] = str(image)
    toolbox = Toolbox([name], model_string=model)
    if name not in toolbox.available_tools:
        raise ApiError(400, "unknown_tool", f"{name} is not available: {toolbox.unavailable.get(name)}")
    tool = toolbox.create(name)
    try:
        inspect.signature(tool.execute).bind(**arguments)
    except TypeError as exc:
        raise ApiError(400, "bad_request", f"Invalid arguments for {name}: {exc}") from None

    run_id = new_id()
    out_dir = ensure_dir(ctx.data_dir / "tool_runs" / run_id)
    tool.set_custom_output_dir(str(out_dir))
    timeout = int(cfg["tool_timeout"])
    pool = concurrent.futures.ThreadPoolExecutor(max_workers=1)
    start = time.monotonic()
    result: Any = None
    error: Optional[str] = None
    try:
        future = pool.submit(contextvars.copy_context().run, functools.partial(tool.execute, **arguments))
        result = make_json_serializable_truncated(future.result(timeout=timeout))
    except concurrent.futures.TimeoutError:
        error = f"The tool did not finish within {timeout} seconds."
    except Exception as exc:
        error = ctx.store.scrub(f"{type(exc).__name__}: {exc}")[:2000]
    finally:
        pool.shutdown(wait=False)
    elapsed_ms = int((time.monotonic() - start) * 1000)
    files = [file_url(f"/api/admin/tool-runs/{run_id}/files", out_dir, p) for p in find_images(out_dir)]
    return {"ok": error is None, "result": result, "error": error, "elapsed_ms": elapsed_ms, "files": files}


@router.get("/api/admin/tool-runs/{run_id}/files/{path:path}", dependencies=[Depends(require_admin_q)])
def tool_run_file(run_id: str, path: str, ctx: ServerContext = Depends(get_ctx)) -> FileResponse:
    resolved = safe_join(ctx.data_dir / "tool_runs" / run_id, path) if is_hex_id(run_id) else None
    if resolved is None:
        raise not_found("File not found.")
    return file_response(resolved)


# --------------------------------------------------------------------------- #
# Usage
# --------------------------------------------------------------------------- #
@router.get("/api/admin/usage", dependencies=admin)
def usage(days: int = Query(30, ge=1, le=366), ctx: ServerContext = Depends(get_ctx)) -> Dict[str, Any]:
    return usage_report(ctx.runs.records(), ctx.jobs.records(), days, ctx.store.get("pricing"))


# --------------------------------------------------------------------------- #
# Benchmarks and jobs
# --------------------------------------------------------------------------- #
TASK_INFO = {
    "gameof24": ("Game of 24", "Combine four numbers with +, -, *, / and parentheses to make 24. "
                               "Answers are checked exactly."),
    "medqa": ("MedQA", "Multiple-choice questions from US medical licensing exams."),
    "mmlu-pro": ("MMLU-Pro", "Harder multiple-choice questions (up to 10 options) across many subjects."),
}


@functools.lru_cache(maxsize=None)
def _task_size(task: str) -> int:
    return len(benchmarks.load_examples(task, "all"))


@router.get("/api/admin/benchmarks", dependencies=admin)
def list_benchmarks() -> List[Dict[str, Any]]:
    result = []
    for name, spec in benchmarks.TASKS.items():
        title, description = TASK_INFO.get(name, (name, ""))
        total = _task_size(name)
        result.append({"task": name, "title": title, "description": description,
                       "num_validation": min(benchmarks.VALIDATION_SIZE, total),
                       "num_test": max(0, total - benchmarks.VALIDATION_SIZE),
                       "official_tools": list(spec.official_tools)})
    return result


class _JobCommon(BaseModel):
    model_config = ConfigDict(extra="ignore")

    task: str = Field(max_length=50)
    model: Optional[str] = Field(None, max_length=200)
    workers: int = Field(2, ge=1, le=8)
    max_steps: Optional[int] = None
    max_time: Optional[float] = None


class BenchmarkJobRequest(_JobCommon):
    kind: Literal["benchmark"]
    method: Literal["zero_shot", "cot", "octotools", "gpt_functions"]
    split: Literal["validation", "test"] = "validation"
    n: int = Field(ge=1, le=200)
    tools: Optional[List[str]] = None


class OptimizeJobRequest(_JobCommon):
    kind: Literal["optimize"]
    candidates: List[str] = Field(min_length=1, max_length=50)
    base_tools: Optional[List[str]] = None
    n: int = Field(ge=1, le=100)


JobRequest = TypeAdapter(Annotated[Union[BenchmarkJobRequest, OptimizeJobRequest], Field(discriminator="kind")])


@router.post("/api/admin/jobs", status_code=201, dependencies=admin)
def create_job(body: Dict[str, Any] = Body(...), ctx: ServerContext = Depends(get_ctx)) -> Dict[str, Any]:
    if not ctx.hosting.jobs:
        raise ApiError(400, "not_available",
                       "Benchmark and optimization jobs run for a long time, which this hosting does not allow. "
                       "Run them with `tooler serve` on your own machine or server, or with the command line.")
    try:
        req = JobRequest.validate_python(body)
    except ValidationError as exc:
        raise validation_error(exc) from None
    if req.task not in benchmarks.TASKS:
        raise ApiError(400, "bad_request", f"Unknown task '{req.task}'. Choose one of: {', '.join(benchmarks.TASKS)}.")
    require_api_key(ctx.store)
    cfg = ctx.store.config()
    params: Dict[str, Any] = {
        "task": req.task, "model": resolve_model(req.model, cfg), "workers": req.workers, "n": req.n,
        "max_steps": clamp(req.max_steps, cfg["max_steps_default"], 1, cfg["max_steps_cap"]),
        "max_time": clamp(req.max_time, cfg["max_time_default"], 10, cfg["max_time_cap"]),
    }
    if isinstance(req, BenchmarkJobRequest):
        tools = req.tools if req.tools else benchmarks.TASKS[req.task].official_tools
        params.update({"method": req.method, "split": req.split, "tools": resolve_tools(tools, ctx.catalog, respect_disabled=False)})
    else:
        base = resolve_tools(req.base_tools or ["Generalist_Solution_Generator_Tool"], ctx.catalog, respect_disabled=False)
        candidates = [t for t in resolve_tools(req.candidates, ctx.catalog, respect_disabled=False) if t not in base]
        if not candidates:
            raise ApiError(400, "bad_request", "Choose at least one candidate tool that is not in the base toolset.")
        params.update({"base_tools": base, "candidates": candidates})
    return ctx.jobs.create(req.kind, params)


@router.get("/api/admin/jobs", dependencies=admin)
def list_jobs(ctx: ServerContext = Depends(get_ctx)) -> List[Dict[str, Any]]:
    return ctx.jobs.list()


@router.get("/api/admin/jobs/{job_id}", dependencies=admin)
def get_job(job_id: str, ctx: ServerContext = Depends(get_ctx)) -> Dict[str, Any]:
    return ctx.jobs.detail(ctx.jobs.get(job_id))


@router.post("/api/admin/jobs/{job_id}/cancel", dependencies=admin)
def cancel_job(job_id: str, ctx: ServerContext = Depends(get_ctx)) -> Dict[str, Any]:
    return ctx.jobs.cancel(job_id)
