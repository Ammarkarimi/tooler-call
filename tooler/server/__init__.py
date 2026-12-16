"""HTTP server for the Tooler web apps (``tooler serve``). See docs/API.md."""

from .app import create_app

__all__ = ["create_app"]
