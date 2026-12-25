"""
Plain routes of Starlette on the routers that authenticate: they work, but nothing authenticates them.

`route`, `websocket_route` and the methods behind them come from Starlette, and what they declare runs no dependency.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

import pytest
from fastapi import APIRouter, Depends, FastAPI, WebSocket
from fastapi.responses import PlainTextResponse
from starlette.testclient import TestClient

from kwik.applications import Kwik
from kwik.routers import ApiKeyRouter, AuthenticatedRouter

if TYPE_CHECKING:
    from collections.abc import Callable

    from starlette.requests import Request

    from kwik.settings import BaseKwikSettings

    type Declare = Callable[[APIRouter], str]
    type MakeRouter = type[AuthenticatedRouter | ApiKeyRouter]

GUARDED_PREFIX = "/guarded"
INNER_PREFIX = "/inner"
OWN_PREFIX = "/own"
PATH = "/plain"
GREETING = "hello"
UNPROTECTED = "has no authentication"
GUIDE = "https://davide.mezzogori.com/kwik/writing-endpoints/"
HTTP_WAY = f"decorators of the router, such as get and post, see {GUIDE}#router"
SOCKET_WAY = "plain APIRouter, without these dependencies, and authenticate with kwik.security.authenticate_from_token"


async def greet(_request: Request) -> PlainTextResponse:
    """Answer without looking at the request."""
    return PlainTextResponse(GREETING)


async def greet_socket(websocket: WebSocket) -> None:
    """Accept the socket and send one text."""
    await websocket.accept()
    await websocket.send_text(GREETING)
    await websocket.close()


async def check_ticket() -> None:
    """Take the place of an authentication of the application."""


def http_by_decorator(router: APIRouter) -> str:
    """Declare `greet`, and return the path at which it answers."""
    router.route(PATH)(greet)
    return PATH


def http_by_method(router: APIRouter) -> str:
    """Declare `greet` with the method behind the decorator."""
    router.add_route(path=PATH, endpoint=greet, methods=["GET"])
    return PATH


def http_by_inclusion(router: APIRouter) -> str:
    """Include a router that includes one with `greet`; the path has the prefixes of what includes it, not its own."""
    innermost, inner = APIRouter(prefix=OWN_PREFIX), APIRouter()
    http_by_decorator(innermost)
    inner.include_router(innermost, prefix=INNER_PREFIX)
    router.include_router(inner, prefix=INNER_PREFIX)
    return f"{router.prefix}{INNER_PREFIX}{INNER_PREFIX}{PATH}"


def socket_by_decorator(router: APIRouter) -> str:
    """Declare `greet_socket`, and return the path at which it answers."""
    router.websocket_route(PATH)(greet_socket)
    return PATH


def socket_by_method(router: APIRouter) -> str:
    """Declare `greet_socket` with the method behind the decorator."""
    router.add_websocket_route(path=PATH, endpoint=greet_socket)
    return PATH


def socket_by_inclusion(router: APIRouter) -> str:
    """Include a router with `greet_socket`."""
    inner = APIRouter()
    socket_by_method(inner)
    router.include_router(inner, prefix=INNER_PREFIX)
    return f"{router.prefix}{INNER_PREFIX}{PATH}"


HTTP = (http_by_decorator, http_by_method, http_by_inclusion)
SOCKETS = (socket_by_decorator, socket_by_method, socket_by_inclusion)


def answer(router: APIRouter, path: str, declare: Declare) -> str:
    """Return what the route says to a client without a token or key."""
    app = FastAPI()
    app.include_router(router)
    client = TestClient(app)
    if declare in HTTP:
        return client.get(path).text
    with client.websocket_connect(path) as socket:
        return socket.receive_text()


@pytest.mark.parametrize("make_router", [AuthenticatedRouter, ApiKeyRouter])
@pytest.mark.parametrize("declare", [*HTTP, *SOCKETS])
def test_a_plain_route_warns_and_works_as_before(
    loguru_messages: list[str], make_router: MakeRouter, declare: Declare
) -> None:
    """One warning names the route, its function and the router, and says what is missing and what to do."""
    router = make_router(GUARDED_PREFIX)

    path = declare(router)

    (warning,) = loguru_messages
    assert "WARNING" in warning
    endpoint, way = (greet, HTTP_WAY) if declare in HTTP else (greet_socket, SOCKET_WAY)
    for part in (f" {path} ", f"{__name__}.{endpoint.__name__}", make_router.__name__, UNPROTECTED, "prefix", way):
        assert part in warning
    assert answer(router, path, declare) == GREETING


def test_a_router_with_dependencies_of_its_own_warns_too(loguru_messages: list[str]) -> None:
    """The route runs none, so it does not matter which they are."""

    class TicketRouter(AuthenticatedRouter):
        def __init__(self, prefix: str) -> None:
            super().__init__(prefix)
            self.dependencies = [Depends(check_ticket)]

    http_by_decorator(TicketRouter(GUARDED_PREFIX))

    (warning,) = loguru_messages
    assert UNPROTECTED in warning


def test_a_router_without_dependencies_does_not_warn(loguru_messages: list[str]) -> None:
    """There is nothing that the route could miss."""

    class OpenRouter(AuthenticatedRouter):
        def __init__(self, prefix: str) -> None:
            super().__init__(prefix)
            self.dependencies = []

    router = OpenRouter(GUARDED_PREFIX)
    http_by_decorator(router)
    socket_by_inclusion(router)

    assert loguru_messages == []


@pytest.mark.parametrize("make_router", [AuthenticatedRouter, ApiKeyRouter])
def test_what_fastapi_adds_does_not_warn(
    settings: BaseKwikSettings, loguru_messages: list[str], make_router: MakeRouter
) -> None:
    """The routes of the documentation are plain ones of the application, and a mounted one stands for itself."""
    router = make_router(GUARDED_PREFIX)
    router.get(PATH)(check_ticket)
    router.mount("/mounted", FastAPI())
    outer = make_router("/outer")
    outer.include_router(router)

    app = Kwik(settings=settings.model_copy(update={"EXPOSE_DOCS": True}), api_router=outer).app
    app.include_router(router)
    app.add_route(PATH, greet)

    assert app.docs_url is not None
    assert [message for message in loguru_messages if UNPROTECTED in message] == []
