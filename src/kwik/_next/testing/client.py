"""An async HTTP client that calls an ASGI application in process, for tests."""

from __future__ import annotations

import inspect
from typing import TYPE_CHECKING, Any

import httpx2

if TYPE_CHECKING:
    from collections.abc import Callable

    from starlette.types import ASGIApp

BASE_URL = "http://testserver"
USER_AGENT = "testclient"
CLIENT_ADDRESS = ("testclient", 50000)


class KwikClient(httpx2.AsyncClient):
    """
    An `httpx2.AsyncClient` that sends its requests to an ASGI application, in the same process and event loop.

    The client does not run the application's lifespan; use `LifespanTask` for that. The base URL is
    ``http://testserver``, redirects are followed, and the ``user-agent`` header is ``testclient`` unless given.
    With ``raise_server_exceptions`` set, an exception the application raises propagates out of the request; without
    it, the request returns the 500 response.

    Hooks that the test helpers register run around every `send`: each in ``_before_request`` receives the request
    before it is sent, and each in ``_after_response`` receives the response once it arrived. A hook may be a
    function or a coroutine function.
    """

    def __init__(
        self,
        app: ASGIApp,
        *,
        raise_server_exceptions: bool = True,
        client_address: tuple[str, int] = CLIENT_ADDRESS,
        **kwargs: Any,  # noqa: ANN401 - forwarded to `httpx2.AsyncClient`, whose arguments they are
    ) -> None:
        """
        Create a client for `app`.

        Parameters
        ----------
        app : ASGIApp
            The application the requests go to.
        raise_server_exceptions : bool
            Whether an exception the application raises propagates out of the request.
        client_address : tuple[str, int]
            The client address the application sees.
        **kwargs
            Further arguments of `httpx2.AsyncClient`; they override the defaults.

        """
        self._app = app
        self._before_request: list[Callable[[httpx2.Request], object]] = []
        self._after_response: list[Callable[[httpx2.Response], object]] = []
        kwargs.setdefault("base_url", BASE_URL)
        kwargs.setdefault("follow_redirects", True)
        kwargs.setdefault(
            "transport",
            httpx2.ASGITransport(app=app, client=client_address, raise_app_exceptions=raise_server_exceptions),
        )
        headers = httpx2.Headers({"user-agent": USER_AGENT})
        headers.update(kwargs.pop("headers", None) or {})
        super().__init__(headers=headers, **kwargs)

    @property
    def app(self) -> ASGIApp:
        """The application the requests go to."""
        return self._app

    async def send(
        self,
        request: httpx2.Request,
        **kwargs: Any,  # noqa: ANN401 - forwarded to `httpx2.AsyncClient.send`, whose arguments they are
    ) -> httpx2.Response:
        """Send `request`, running the hooks before it and after the response."""
        for before in self._before_request:
            await _call(before, request)
        response = await super().send(request, **kwargs)
        for after in self._after_response:
            await _call(after, response)
        return response


async def _call(hook: Callable[[Any], object], argument: object) -> None:
    """Call `hook` with `argument`, and await what it returns when that is awaitable."""
    result = hook(argument)
    if inspect.isawaitable(result):
        await result
