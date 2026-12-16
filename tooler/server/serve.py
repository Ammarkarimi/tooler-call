"""Running the app with uvicorn (``tooler serve``)."""

from __future__ import annotations

import threading
from types import FrameType
from typing import Optional

import uvicorn
from uvicorn.supervisors import ChangeReload

# Set on the first stop signal; open event streams end instead of holding up the shutdown.
STOPPING = threading.Event()


class Server(uvicorn.Server):
    """uvicorn server that tells the app it is stopping as soon as a signal arrives."""

    def handle_exit(self, sig: int, frame: Optional[FrameType]) -> None:
        STOPPING.set()
        super().handle_exit(sig, frame)


def serve(host: str = "127.0.0.1", port: int = 8000, reload: bool = False) -> int:
    """Serve ``create_app()`` (as a factory, so ``--reload`` works) until interrupted."""
    config = uvicorn.Config("tooler.server.app:create_app", factory=True, host=host, port=port, reload=reload,
                            log_level="info", timeout_graceful_shutdown=5)
    server = Server(config)
    try:
        if config.should_reload:
            ChangeReload(config, target=server.run, sockets=[config.bind_socket()]).run()
        else:
            server.run()
    except KeyboardInterrupt:
        pass
    return 0 if server.started or config.should_reload else 1
