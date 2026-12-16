"""Serving the built web apps (SPA fallback rules) and HTML security headers."""

from __future__ import annotations

from pathlib import Path

from fastapi import FastAPI
from fastapi.responses import FileResponse, HTMLResponse, Response
from starlette.datastructures import MutableHeaders
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from .errors import not_found
from .storage import safe_join

STATIC_DIR = Path(__file__).resolve().parent / "static"

CSP = ("default-src 'self'; script-src 'self'; style-src 'self' 'unsafe-inline'; img-src 'self' data: blob:; "
       "font-src 'self' data:; connect-src 'self'; object-src 'none'; base-uri 'self'; form-action 'self'; "
       "frame-ancestors 'none'")

NOT_BUILT = """<!doctype html>
<html lang="en"><head><meta charset="utf-8"><title>Tooler</title>
<meta name="viewport" content="width=device-width, initial-scale=1">
<style>body{font:16px/1.5 system-ui,sans-serif;max-width:40rem;margin:4rem auto;padding:0 1rem;color:#222}
code,pre{background:#f3f3f3;border-radius:4px;padding:.1rem .3rem}pre{padding:.8rem}</style></head>
<body><h1>Tooler server is running</h1>
<p>The web apps have not been built yet. Build them once with Node.js 20+:</p>
<pre>cd web &amp;&amp; npm install &amp;&amp; npm run build</pre>
<p>Then reload this page. The API is available under <code>/api</code>
(for example <a href="/api/health">/api/health</a>).</p></body></html>
"""

ASSET_CACHE = "public, max-age=31536000, immutable"


class SecurityHeadersMiddleware:
    """Adds nosniff/referrer headers to every response and a CSP to HTML pages."""

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        async def send_with_headers(message: Message) -> None:
            if message["type"] == "http.response.start":
                headers = MutableHeaders(scope=message)
                headers.setdefault("X-Content-Type-Options", "nosniff")
                headers.setdefault("Referrer-Policy", "same-origin")
                if headers.get("content-type", "").startswith("text/html"):
                    headers.setdefault("Content-Security-Policy", CSP)
                    headers.setdefault("X-Frame-Options", "DENY")
            await send(message)

        await self.app(scope, receive, send_with_headers)


def install_static(app: FastAPI, static_dir: Path) -> None:
    """Register the catch-all routes; call after every API router is included."""

    @app.api_route("/api/{path:path}", methods=["GET", "HEAD", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"],
                   include_in_schema=False)
    def unknown_api(path: str) -> Response:
        raise not_found("Unknown API endpoint.")

    @app.api_route("/{path:path}", methods=["GET", "HEAD"], include_in_schema=False)
    def spa(path: str) -> Response:
        if path:
            file = safe_join(static_dir, path)
            if file is not None:
                cache = ASSET_CACHE if path.startswith("assets/") else (
                    "no-cache" if file.suffix == ".html" else "public, max-age=3600")
                return FileResponse(file, headers={"Cache-Control": cache})
        last = path.rstrip("/").rsplit("/", 1)[-1] if path.rstrip("/") else ""
        if "." in last:
            raise not_found("File not found.")
        is_admin = path == "admin" or path.startswith("admin/")
        index = static_dir / ("admin/index.html" if is_admin else "index.html")
        if index.is_file():
            return FileResponse(index, media_type="text/html", headers={"Cache-Control": "no-cache"})
        return HTMLResponse(NOT_BUILT, headers={"Cache-Control": "no-cache"})


def static_built(static_dir: Path) -> bool:
    return (static_dir / "index.html").is_file()
