"""The app for Vercel (serverless hosting).

Vercel loads ``app`` from this module (``[tool.vercel] entrypoint`` in
``pyproject.toml``). Function instances only have a temporary ``/tmp``, so the
app keeps its state in the private Vercel Blob store connected to the project
(``BLOB_READ_WRITE_TOKEN``) and limits runs to the function's time limit.

Environment variables:

* ``BLOB_READ_WRITE_TOKEN`` - set by Vercel when a Blob store is connected (required).
* ``TOOLER_SETUP_CODE`` - optional admin setup code (else one is created in the store).
* ``TOOLER_ADMIN_PASSWORD`` / ``TOOLER_SECRET_KEY`` - optional, as for ``tooler serve``.
* ``TOOLER_MAX_DURATION`` - the function's ``maxDuration`` in seconds (default 300, as in ``vercel.json``).
* ``TOOLER_BLOB_PREFIX`` - folder in the store (default ``tooler/``).

The Python tool always runs its code in OpenAI's code interpreter here (``TOOLER_PYTHON_RUNNER`` is
ignored): code run in the function could read ``BLOB_READ_WRITE_TOKEN``.
"""

from __future__ import annotations

import logging
import os

from fastapi import FastAPI
from fastapi.responses import JSONResponse

from .app import create_app
from .cloud import BlobRemote, vercel_hosting

logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")
# One line per HTTP call (every Blob read and write, every OpenAI retry) drowns the useful lines.
for _noisy in ("httpx", "httpcore", "openai"):
    logging.getLogger(_noisy).setLevel(logging.WARNING)

STORAGE_MISSING = ("This deployment has no storage. Connect a private Vercel Blob store to the project "
                   "(Storage > Create > Blob, access: private), then redeploy.")


def storage_missing_app() -> FastAPI:
    fallback = FastAPI(docs_url=None, redoc_url=None, openapi_url=None)

    @fallback.api_route("/{path:path}", methods=["GET", "HEAD", "POST", "PUT", "PATCH", "DELETE"])
    def missing(path: str) -> JSONResponse:
        return JSONResponse({"error": {"code": "unavailable", "message": STORAGE_MISSING}}, status_code=503)

    return fallback


def build() -> FastAPI:
    if not (os.environ.get("BLOB_READ_WRITE_TOKEN") or os.environ.get("BLOB_STORE_ID")):
        logging.getLogger("tooler.server").error(STORAGE_MISSING)
        return storage_missing_app()
    max_duration = int(os.environ.get("TOOLER_MAX_DURATION") or 300)
    data_dir = os.environ.get("TOOLER_HOME") or "/tmp/tooler-data"
    remote = BlobRemote(prefix=os.environ.get("TOOLER_BLOB_PREFIX") or "tooler/")
    return create_app(data_dir, load_env=False, remote=remote, hosting=vercel_hosting(max_duration))


app = build()
