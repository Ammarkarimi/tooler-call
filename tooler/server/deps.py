"""The per-app service container and the FastAPI auth dependencies."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Optional

from fastapi import Request

from .auth import Auth, TokenInfo
from .catalog import ToolCatalog
from .cloud import SERVER, Hosting, Remote
from .errors import ApiError
from .jobs import JobManager
from .media import UploadStore
from .runs import RunManager
from .settings import SettingsStore


@dataclass
class ServerContext:
    data_dir: Path
    static_dir: Path
    public_url: Optional[str]
    store: SettingsStore
    auth: Auth
    catalog: ToolCatalog
    uploads: UploadStore
    runs: RunManager
    jobs: JobManager
    hosting: Hosting = SERVER
    remote: Optional[Remote] = None

    def shutdown(self) -> None:
        self.runs.shutdown()
        self.jobs.shutdown()


def get_ctx(request: Request) -> ServerContext:
    return request.app.state.ctx


def client_id(request: Request) -> str:
    return request.client.host if request.client else "unknown"


def _token(request: Request, allow_query: bool) -> Optional[str]:
    header = request.headers.get("authorization", "")
    if header[:7].lower() == "bearer ":
        return header[7:].strip() or None
    if allow_query:
        return request.query_params.get("token") or None
    return None


def _user(request: Request, allow_query: bool) -> Optional[TokenInfo]:
    ctx = get_ctx(request)
    info = ctx.auth.verify(_token(request, allow_query))
    if info is not None:
        return info
    if ctx.store.get("user_access") == "open":
        return None
    raise ApiError(401, "unauthorized", "An access code is required. Sign in with the code from your admin.")


def _admin(request: Request, allow_query: bool) -> TokenInfo:
    ctx = get_ctx(request)
    token = _token(request, allow_query)
    info = ctx.auth.verify(token)
    if info is None:
        message = "Sign in as admin." if not token else "Your admin session has expired. Sign in again."
        raise ApiError(401, "unauthorized", message)
    if info.role != "admin":
        raise ApiError(403, "forbidden", "This needs an admin token.")
    return info


def require_user(request: Request) -> Optional[TokenInfo]:
    """User endpoints: open access, or a user/admin token when ``user_access`` is ``"code"``."""
    return _user(request, allow_query=False)


def require_user_q(request: Request) -> Optional[TokenInfo]:
    """Like :func:`require_user`, also accepting ``?token=`` (images, downloads, event streams)."""
    return _user(request, allow_query=True)


def require_admin(request: Request) -> TokenInfo:
    return _admin(request, allow_query=False)


def require_admin_q(request: Request) -> TokenInfo:
    return _admin(request, allow_query=True)
