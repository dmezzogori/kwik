"""The header that says who may keep an answer of the API, where the route has not said it."""

from __future__ import annotations

from typing import TYPE_CHECKING, Final

from starlette._utils import get_route_path
from starlette.datastructures import MutableHeaders

if TYPE_CHECKING:
    from starlette.types import ASGIApp, Message, Receive, Scope, Send

# Where a request says that its answer is one of the API, for the answer to an error that nobody caught.
_STATE_KEY: Final = "_kwik_cache_control"


class CacheControlMiddleware:
    """Send ``Cache-Control`` with each answer below a path, unless the answer has the header."""

    def __init__(self, app: ASGIApp, *, path: str, value: str) -> None:
        """Wrap `app`."""
        self.app = app
        self.path = path
        self.value = value

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        """Look at the start of each answer."""
        # Before the application, since a mount in it changes what the path is.
        path = get_route_path(scope) if scope["type"] == "http" else None
        if path is None or not (path == self.path or path.startswith(f"{self.path}/")):
            await self.app(scope, receive, send)
            return

        async def send_with_header(message: Message) -> None:
            if message["type"] == "http.response.start":
                message.setdefault("headers", [])
                MutableHeaders(scope=message).setdefault("Cache-Control", self.value)
            await send(message)

        scope.setdefault("state", {})[_STATE_KEY] = self.value
        await self.app(scope, receive, send_with_header)


def cache_headers(scope: Scope) -> dict[str, str]:
    """Return the header for an answer that does not go through the middleware."""
    value = scope.get("state", {}).get(_STATE_KEY)
    return {} if value is None else {"Cache-Control": value}
