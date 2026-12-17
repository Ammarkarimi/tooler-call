"""Public and user endpoints: health, config, user sign-in, tools, examples, uploads."""

from __future__ import annotations

from pathlib import Path
from typing import Any, Dict, Optional

from fastapi import APIRouter, Depends, Request
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import FileResponse
from pydantic import BaseModel, Field
from starlette.datastructures import UploadFile

from .. import __version__
from ..tools.python_code_generator import current_runner
from .deps import ServerContext, client_id, get_ctx, require_user, require_user_q
from .errors import ApiError, not_found
from .media import MAX_UPLOAD_BYTES, example_image_path, example_list
from .storage import content_type_for

router = APIRouter()


def file_response(path: Path, cache: str = "private, max-age=3600") -> FileResponse:
    """Serve a stored file: images inline, anything else as a download; never rendered as a page."""
    media_type = content_type_for(path)
    headers = {"Cache-Control": cache, "Content-Security-Policy": "default-src 'none'; sandbox"}
    if not media_type.startswith("image/"):
        media_type = "application/octet-stream"
        headers["Content-Disposition"] = f'attachment; filename="{path.name}"'
    return FileResponse(path, media_type=media_type, headers=headers)


@router.get("/api/health")
def health(ctx: ServerContext = Depends(get_ctx)) -> Dict[str, Any]:
    return {"ok": True, "version": __version__, "hosting": ctx.hosting.public()}


@router.get("/api/config")
def config(ctx: ServerContext = Depends(get_ctx)) -> Dict[str, Any]:
    cfg = ctx.store.config()
    return {
        "app_name": cfg["app_name"],
        "version": __version__,
        "api_key_configured": ctx.store.api_key_configured(),
        "user_access": cfg["user_access"],
        "admin_setup_required": ctx.auth.setup_required,
        "default_model": cfg["default_model"],
        "models": cfg["allowed_models"],
        "default_tools": ctx.catalog.available_names(cfg["default_tools"]),
        "tools": ctx.catalog.summaries(),
        "limits": {"max_steps_default": cfg["max_steps_default"], "max_steps_cap": cfg["max_steps_cap"],
                   "max_time_default": cfg["max_time_default"], "max_time_cap": cfg["max_time_cap"]},
        "share_verifier_feedback": cfg["share_verifier_feedback"],
        "python_runner": current_runner(),
    }


class UserLogin(BaseModel):
    access_code: str = Field("", max_length=256)


@router.post("/api/auth/user")
def user_login(body: UserLogin, request: Request, ctx: ServerContext = Depends(get_ctx)) -> Dict[str, Any]:
    token, info = ctx.auth.user_login(body.access_code, client_id(request))
    return info.public(token)


@router.get("/api/tools", dependencies=[Depends(require_user)])
def tools(ctx: ServerContext = Depends(get_ctx)) -> Any:
    return ctx.catalog.cards(ctx.store.get("default_tools"))


@router.get("/api/examples", dependencies=[Depends(require_user)])
def examples(ctx: ServerContext = Depends(get_ctx)) -> Any:
    return example_list(lambda name: ctx.catalog.availability(name)[0])


@router.get("/api/examples/{image_id}/image", dependencies=[Depends(require_user_q)])
def example_image(image_id: str) -> FileResponse:
    path = example_image_path(image_id)
    if path is None:
        raise not_found("Example image not found.")
    return file_response(path, cache="public, max-age=86400")


@router.post("/api/uploads", status_code=201, dependencies=[Depends(require_user)])
async def upload(request: Request) -> Dict[str, Any]:
    ctx: ServerContext = request.app.state.ctx
    length = request.headers.get("content-length", "")
    if length.isdigit() and int(length) > MAX_UPLOAD_BYTES + 64 * 1024:
        raise ApiError(413, "too_large", "Images must be at most 10 MB.")
    if not request.headers.get("content-type", "").startswith("multipart/form-data"):
        raise ApiError(400, "bad_request", "Send the image as multipart/form-data in a field named 'file'.")
    form = await request.form(max_files=1, max_fields=10)
    try:
        file: Optional[Any] = form.get("file")
        if not isinstance(file, UploadFile):
            raise ApiError(400, "bad_request", "Send the image in a multipart field named 'file'.")
        data = await file.read(MAX_UPLOAD_BYTES + 1)
        return await run_in_threadpool(ctx.uploads.save, data, file.filename)
    finally:
        await form.close()


@router.get("/api/uploads/{upload_id}", dependencies=[Depends(require_user_q)])
def get_upload(upload_id: str, ctx: ServerContext = Depends(get_ctx)) -> FileResponse:
    path = ctx.uploads.path(upload_id)
    if path is None:
        raise not_found("Upload not found.")
    return file_response(path, cache="private, max-age=86400")
