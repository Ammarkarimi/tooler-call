"""FastAPI application factory for ``tooler serve`` (contract: docs/API.md).

Run with ``tooler serve`` or ``uvicorn tooler.server.app:create_app --factory``.
"""

from __future__ import annotations

import logging
import os
import re
from contextlib import asynccontextmanager
from pathlib import Path
from typing import AsyncIterator, Optional

import anyio
from fastapi import FastAPI
from starlette.types import ASGIApp, Receive, Scope, Send

from .. import __version__
from ..tools.python_code_generator import set_default_runner
from . import routes_admin, routes_public, routes_runs
from .auth import Auth
from .catalog import ToolCatalog
from .cloud import SERVER, Hosting, Remote
from .deps import ServerContext
from .errors import install_error_handlers
from .jobs import JobManager
from .media import UploadStore
from .runs import RunManager
from .settings import SettingsStore
from .spa import STATIC_DIR, SecurityHeadersMiddleware, install_static, static_built
from .storage import ensure_dir

log = logging.getLogger("tooler.server")


class RedactTokens(logging.Filter):
    """Hide ``?token=`` values in access-log lines."""

    pattern = re.compile(r"(token=)[^&\s]+")

    def filter(self, record: logging.LogRecord) -> bool:
        if isinstance(record.args, tuple):
            record.args = tuple(self.pattern.sub(r"\1***", a) if isinstance(a, str) else a for a in record.args)
        return True


def _redact_access_log() -> None:
    access = logging.getLogger("uvicorn.access")
    if not any(isinstance(f, RedactTokens) for f in access.filters):
        access.addFilter(RedactTokens())


class SharedSettingsRefresh:
    """Before an API request, pick up settings another instance saved (shared store only, throttled)."""

    def __init__(self, app: ASGIApp, ctx: ServerContext) -> None:
        self.app = app
        self.ctx = ctx

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] == "http" and scope.get("path", "").startswith("/api/") and self.ctx.store.refresh_due():
            await anyio.to_thread.run_sync(self.ctx.store.refresh)
        await self.app(scope, receive, send)


def default_data_dir() -> Path:
    return Path(os.getenv("TOOLER_HOME") or ".tooler_data")


def _load_dotenv() -> None:
    try:
        from dotenv import find_dotenv, load_dotenv
    except ImportError:  # pragma: no cover - python-dotenv is a dependency
        return
    path = find_dotenv(usecwd=True)
    if path:
        load_dotenv(path)


def create_app(data_dir: Optional[str | os.PathLike] = None, *, static_dir: Optional[str | os.PathLike] = None,
               public_url: Optional[str] = None, load_env: bool = True, remote: Optional[Remote] = None,
               hosting: Hosting = SERVER) -> FastAPI:
    """Build the server app.

    ``data_dir`` defaults to ``$TOOLER_HOME`` or ``./.tooler_data``; ``static_dir``
    to the bundled ``tooler/server/static``. With ``public_url`` (or
    ``$TOOLER_PUBLIC_URL``, set by ``tooler serve``) the app prints its URLs and
    the admin setup link at startup. ``load_env`` reads ``.env`` like the CLI.
    ``remote`` is a shared store for serverless hosting (then ``data_dir`` is
    only a cache) and ``hosting`` its limits; see :mod:`tooler.server.hosted`.
    """
    if load_env:
        _load_dotenv()
    _redact_access_log()
    # Web users' questions make the model write code: run it in OpenAI's sandbox, not on this server
    # (TOOLER_PYTHON_RUNNER=local overrides that; on serverless hosting the sandbox is the only option).
    set_default_runner("sandbox", force=hosting.serverless)
    data = ensure_dir(Path(data_dir) if data_dir is not None else default_data_dir()).resolve()
    try:
        data.chmod(0o700)
    except OSError:
        pass
    store = SettingsStore(data, remote, hosting)
    uploads = UploadStore(data, remote)
    ctx = ServerContext(
        data_dir=data,
        static_dir=Path(static_dir).resolve() if static_dir is not None else STATIC_DIR,
        public_url=(public_url or os.getenv("TOOLER_PUBLIC_URL") or None),
        store=store,
        auth=Auth(store, data, remote),
        catalog=ToolCatalog(lambda: store.get("disabled_tools")),
        uploads=uploads,
        runs=RunManager(data, store, uploads, remote),
        jobs=JobManager(data, store),
        hosting=hosting,
        remote=remote,
    )

    @asynccontextmanager
    async def lifespan(_: FastAPI) -> AsyncIterator[None]:
        if ctx.public_url:
            print_banner(ctx)
        yield
        ctx.shutdown()

    app = FastAPI(title="Tooler", version=__version__, lifespan=lifespan, docs_url=None, redoc_url=None,
                  openapi_url="/api/openapi.json")
    app.state.ctx = ctx
    install_error_handlers(app)
    app.add_middleware(SecurityHeadersMiddleware)
    if remote is not None:
        app.add_middleware(SharedSettingsRefresh, ctx=ctx)
    app.include_router(routes_public.router)
    app.include_router(routes_runs.router)
    app.include_router(routes_admin.router)
    install_static(app, ctx.static_dir)
    return app


def print_banner(ctx: ServerContext) -> None:
    url = (ctx.public_url or "").rstrip("/")
    lines = ["", f"Tooler {__version__} is running.", f"  App:   {url}/", f"  Admin: {url}/admin/",
             f"  Data:  {ctx.data_dir}"]
    if not static_built(ctx.static_dir):
        lines.append("  The web apps are not built yet: cd web && npm install && npm run build")
    if ctx.auth.setup_required and ctx.auth.setup_code:
        lines += ["", f"Tooler admin setup: open {url}/admin/setup?code={ctx.auth.setup_code}",
                  f"  (the code is also in {ctx.auth.setup_code_path})"]
    if not ctx.store.api_key_configured():
        lines.append("  No OpenAI API key yet: add one in the admin app (API keys).")
    print("\n".join(lines) + "\n", flush=True)
