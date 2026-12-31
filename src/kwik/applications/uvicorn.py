"""Uvicorn worker configuration for Kwik framework."""

import signal
from typing import TYPE_CHECKING, Any, ClassVar

from uvicorn_worker import UvicornWorker

if TYPE_CHECKING:
    from types import FrameType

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
        itself while it serves.

        Uvicorn drops the requests that run when a SIGINT comes while it stops, as with Ctrl-C twice. So a SIGQUIT has
        no effect on a worker that a SIGINT of its own, as from the first Ctrl-C, has stopped. The other way round,
        when each process gets a SIGINT in turn, that of the worker is the first one that it gets, and has no effect.

        Whether the worker stops already is known only from uvicorn's server, whose method handles SIGINT. Without such
        a server there the SIGQUIT has no effect either, and gunicorn waits for the requests and kills the worker.
        """
        super().handle_exit(sig, frame)
        if sig != signal.SIGQUIT:
            return
        stop_or_force = signal.getsignal(signal.SIGINT)
        if getattr(getattr(stop_or_force, "__self__", None), "should_exit", True):
            return

        def ignore_the_first(*_: object) -> None:
            signal.signal(signal.SIGINT, stop_or_force)

        signal.signal(signal.SIGINT, ignore_the_first)
        signal.raise_signal(signal.SIGTERM)
