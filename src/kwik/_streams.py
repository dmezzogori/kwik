"""The header by which nginx passes a stream on as it comes."""

from __future__ import annotations

from typing import TYPE_CHECKING, Final

from starlette.datastructures import MutableHeaders

if TYPE_CHECKING:
    from starlette.types import ASGIApp, Message, Receive, Scope, Send

# What a client reads while it comes. Not every stream is: nginx takes a download from the application as fast as it can
# and hands it on at the pace of the client, so the request ends sooner, and gives its database connection back.
_READ_AS_THEY_COME: Final = {"text/event-stream", "application/jsonl", "application/x-ndjson"}


class StreamHintMiddleware:
    """Send ``X-Accel-Buffering: no`` with event streams and JSON lines, unless the route has set the header."""

    def __init__(self, app: ASGIApp) -> None:
        """Wrap `app`."""
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        """Look at the start of each response, and at nothing else."""
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        async def send_with_hint(message: Message) -> None:
            if message["type"] == "http.response.start":
                headers = MutableHeaders(scope=message)
                media_type = headers.get("content-type", "").partition(";")[0].strip().lower()
                if media_type in _READ_AS_THEY_COME:
                    headers.setdefault("X-Accel-Buffering", "no")
            await send(message)

        await self.app(scope, receive, send_with_hint)
