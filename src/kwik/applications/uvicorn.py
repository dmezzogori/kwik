"""Uvicorn worker configuration for Kwik framework."""

import signal
from types import FrameType
from typing import Any, ClassVar

from uvicorn_worker import UvicornWorker

GRACEFUL_SHUTDOWN_MARGIN = 5
"""Seconds left between uvicorn's shutdown deadline and gunicorn's SIGKILL.

Covers the cleanup that cancelled tasks run (for example a stream's shielded lease
release) and the lifespan shutdown."""


class KwikUvicornWorker(UvicornWorker):
    """Uvicorn worker with optimized configuration for HTTP tools and WebSocket support."""

    CONFIG_KWARGS: ClassVar[dict[str, str | bool]] = {
        "http": "httptools",
        "ws": "websockets-sansio",
        "proxy_headers": True,
    }

    def __init__(self, *args: Any, **kwargs: Any) -> None:  # noqa: ANN401
        """
        Build the worker and bound uvicorn's graceful shutdown by gunicorn's.

        Without a bound, uvicorn waits on open streaming responses until gunicorn
        SIGKILLs the worker after ``graceful_timeout``, and the streams' cleanup
        never runs. Deriving the value from gunicorn's keeps the two in step,
        whatever ``graceful_timeout`` the application configures.
        """
        super().__init__(*args, **kwargs)
        self.config.timeout_graceful_shutdown = max(int(self.cfg.graceful_timeout) - GRACEFUL_SHUTDOWN_MARGIN, 1)

    def handle_exit(self, sig: int, frame: FrameType | None) -> None:
        """
        Stop on SIGQUIT as on SIGTERM.

        Gunicorn's master sends its workers SIGQUIT when it gets SIGINT or SIGQUIT itself. ``UvicornWorker`` calls
        this method then, which only marks the worker as stopped: uvicorn does not look at that mark, and gunicorn
        would kill the worker after ``graceful_timeout``, before the shutdown of the lifespan. Uvicorn handles SIGTERM
        itself while it serves. It is not SIGINT that is raised, since a second one makes uvicorn drop the requests
        that run, and in a terminal Ctrl-C has sent the worker one already.
        """
        super().handle_exit(sig, frame)
        if sig == signal.SIGQUIT:
            signal.raise_signal(signal.SIGTERM)
