"""WebSocket routes of a `Kwik` application, with and without kwik's dependencies."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

import pytest
from fastapi import APIRouter, Depends, WebSocket
from sqlalchemy import delete, select

from kwik.applications import Kwik
from kwik.auth import InMemoryAuthSessionStore, open_session
from kwik.database import create_async_session
from kwik.dependencies import (  # noqa: TC001 - FastAPI resolves endpoint annotations at runtime
    AuthSessions,
    Session,
    Settings,
    UserContext,
)
from kwik.dependencies.api_key import verify_api_key
from kwik.dependencies.token import get_token
from kwik.dependencies.users import _get_current_user
from kwik.models import Role
from kwik.routers import ApiKeyRouter, AuthenticatedRouter
from kwik.security import authenticate_from_token
from tests.shared import marker_name
from tests.support import running

if TYPE_CHECKING:
    from collections.abc import Callable, Mapping

    from fastapi import FastAPI
    from sqlalchemy.ext.asyncio import AsyncEngine
    from starlette.requests import HTTPConnection
    from starlette.types import Message

    from kwik.models import User
    from kwik.settings import BaseKwikSettings

SOCKET_PATH = "/socket"
NORMAL_CLOSURE = 1000
GUARDED_PREFIX = "/guarded"
INNER_PREFIX = "/inner"
WAY_OUT = "plain APIRouter, without these dependencies, and authenticate with kwik.security.authenticate_from_token"
WAY_OUT_GUIDE = "https://davide.mezzogori.com/kwik/writing-endpoints/#websockets"


async def converse(app: FastAPI, path: str, *texts: str) -> list[Message]:
    """Open a WebSocket at `path`, send each of `texts` and leave; return what the application sent."""
    incoming: list[Message] = [
        {"type": "websocket.connect"},
        *({"type": "websocket.receive", "text": sent} for sent in texts),
        {"type": "websocket.disconnect", "code": NORMAL_CLOSURE},
    ]
    outgoing: list[Message] = []

    async def receive() -> Message:
        return incoming.pop(0)

    async def send(message: Message) -> None:
        outgoing.append(dict(message))

    scope: Mapping[str, Any] = {
        "type": "websocket",
        "asgi": {"version": "3.0", "spec_version": "2.3"},
        "http_version": "1.1",
        "scheme": "ws",
        "path": path,
        "raw_path": path.encode(),
        "query_string": b"",
        "root_path": "",
        "headers": [(b"host", b"testserver")],
        "client": ("testclient", 50000),
        "server": ("testserver", 80),
        "subprotocols": [],
        "state": {},
    }
    await app(dict(scope), receive, send)
    return outgoing


def texts_of(messages: list[Message]) -> list[str]:
    """Return the texts among `messages`."""
    return [message["text"] for message in messages if message["type"] == "websocket.send"]


async def test_socket_without_dependencies(settings: BaseKwikSettings) -> None:
    """A route that uses nothing of kwik answers, on the router and on the application itself."""
    router = APIRouter()

    @router.websocket(SOCKET_PATH)
    async def echo(websocket: WebSocket) -> None:
        await websocket.accept()
        await websocket.send_text(await websocket.receive_text())

    kwik = Kwik(settings=settings, api_router=router)
    kwik.app.websocket(SOCKET_PATH)(echo)

    async with running(kwik.app):
        for path in (f"{settings.API_V1_STR}{SOCKET_PATH}", SOCKET_PATH):
            assert texts_of(await converse(kwik.app, path, "hello")) == ["hello"]


async def test_socket_with_session_and_settings(
    settings: BaseKwikSettings, engine: AsyncEngine, admin_user: User
) -> None:
    """A route can use the database session and the settings, and what it wrote is committed when it returns."""
    name = marker_name()
    router = APIRouter()

    @router.websocket(SOCKET_PATH)
    async def add_role(websocket: WebSocket, session: Session, settings: Settings) -> None:
        await websocket.accept()
        session.add(Role(name=await websocket.receive_text(), is_active=True, creator_user_id=admin_user.id))
        await session.flush()
        await websocket.send_text(settings.PROJECT_NAME)

    kwik = Kwik(settings=settings, api_router=router)
    try:
        async with running(kwik.app):
            messages = await converse(kwik.app, f"{settings.API_V1_STR}{SOCKET_PATH}", name)
            assert texts_of(messages) == [settings.PROJECT_NAME]
            assert kwik.app.state.SessionLocal.kw["bind"].pool.checkedout() == 0
        async with create_async_session(engine) as other:
            assert await other.scalar(select(Role.name).where(Role.name == name)) == name
    finally:
        async with create_async_session(engine) as cleanup:
            await cleanup.execute(delete(Role).where(Role.name == name))
            await cleanup.commit()


@pytest.mark.parametrize("by_factory", [False, True], ids=["store", "factory"])
async def test_socket_authenticates_from_a_token(
    settings: BaseKwikSettings,
    admin_user: User,
    *,
    by_factory: bool,
) -> None:
    """A route gets the auth session store, and authenticates with a token that the client sends."""
    store = InMemoryAuthSessionStore()
    connections: list[HTTPConnection | None] = []
    router = APIRouter()

    def make_store(connection: HTTPConnection | None, *_: object) -> InMemoryAuthSessionStore:
        connections.append(connection)
        return store

    @router.websocket(SOCKET_PATH)
    async def who_am_i(websocket: WebSocket, session: Session, settings: Settings, store: AuthSessions) -> None:
        await websocket.accept()
        token = await websocket.receive_text()
        user = await authenticate_from_token(token=token, settings=settings, session=session, store=store)
        await websocket.send_text(user.email)

    kwik = (
        Kwik(settings=settings, api_router=router, auth_session_store_factory=make_store)
        if by_factory
        else Kwik(settings=settings, api_router=router, auth_session_store=store)
    )
    token = (await open_session(user_id=admin_user.id, settings=settings, store=store)).access_token
    path = f"{settings.API_V1_STR}{SOCKET_PATH}"
    async with running(kwik.app):
        assert texts_of(await converse(kwik.app, path, token)) == [admin_user.email]
    assert [type(connection) for connection in connections] == ([WebSocket] if by_factory else [])


async def greet(websocket: WebSocket) -> None:
    """Accept the socket and send one text."""
    await websocket.accept()
    await websocket.send_text("hello")


async def check_ticket(websocket: WebSocket) -> None:
    """Take the place of a check that needs a WebSocket."""


async def greet_over_http() -> str:
    """Return one text."""
    return "hello"


def by_decorator(router: APIRouter) -> str:
    """Declare `greet` with the decorator, and return its path."""
    router.websocket(SOCKET_PATH)(greet)
    return SOCKET_PATH


def by_method(router: APIRouter) -> str:
    """Declare `greet` with the method behind the decorator, and return its path."""
    router.add_api_websocket_route(path=SOCKET_PATH, endpoint=greet)
    return SOCKET_PATH


def by_inclusion(router: APIRouter) -> str:
    """Include a router that includes one with `greet`, and return the path of `greet`."""
    innermost, inner = APIRouter(), APIRouter()
    innermost.websocket(SOCKET_PATH)(greet)
    inner.include_router(innermost, prefix=INNER_PREFIX)
    router.include_router(inner, prefix=INNER_PREFIX)
    return f"{INNER_PREFIX}{INNER_PREFIX}{SOCKET_PATH}"


@pytest.mark.parametrize("make_router", [AuthenticatedRouter, ApiKeyRouter])
class TestSocketsOnRoutersThatAuthenticate:
    """The two routers authenticate HTTP requests; a WebSocket route on them says so, and names the way."""

    @pytest.mark.parametrize("declare", [by_decorator, by_method, by_inclusion])
    async def test_the_declaration_warns_and_the_connection_fails(
        self,
        settings: BaseKwikSettings,
        loguru_messages: list[str],
        make_router: type[AuthenticatedRouter | ApiKeyRouter],
        declare: Callable[[APIRouter], str],
    ) -> None:
        """One warning names the route, its function and the router; the error of a connection names the route."""
        router = make_router(GUARDED_PREFIX)

        path = f"{GUARDED_PREFIX}{declare(router)}"

        (warning,) = loguru_messages
        assert "WARNING" in warning
        for part in (f" {path} ", f"{__name__}.greet", make_router.__name__, WAY_OUT, WAY_OUT_GUIDE):
            assert part in warning
        path = f"{settings.API_V1_STR}{path}"
        app = Kwik(settings=settings, api_router=router).app
        async with running(app):
            with pytest.raises(TypeError, match=f"WebSocket {path} .* need an HTTP request") as refused:
                await converse(app, path)
        assert WAY_OUT in str(refused.value)
        assert WAY_OUT_GUIDE in str(refused.value)

    async def test_a_socket_works_when_the_authentication_is_replaced(
        self, settings: BaseKwikSettings, make_router: type[AuthenticatedRouter | ApiKeyRouter]
    ) -> None:
        """An override that needs no HTTP request, as tests have them, leaves nothing that refuses the connection."""
        router = make_router(GUARDED_PREFIX)
        by_decorator(router)
        app = Kwik(settings=settings, api_router=router).app
        app.dependency_overrides = dict.fromkeys((get_token, _get_current_user, verify_api_key), lambda: None)

        async with running(app):
            messages = await converse(app, f"{settings.API_V1_STR}{GUARDED_PREFIX}{SOCKET_PATH}")

        assert texts_of(messages) == ["hello"]

    def test_other_routes_do_not_warn(
        self, loguru_messages: list[str], make_router: type[AuthenticatedRouter | ApiKeyRouter]
    ) -> None:
        """Neither an HTTP route, included or not, nor a socket on a plain router beside them."""
        router, inner, plain = make_router(GUARDED_PREFIX), APIRouter(), APIRouter()
        for each in (router, inner):
            each.get("/http")(greet_over_http)
        router.include_router(inner)
        by_decorator(plain)
        plain.include_router(router)

        assert loguru_messages == []


def test_a_router_with_dependencies_of_its_own_does_not_warn(loguru_messages: list[str]) -> None:
    """A subclass can authenticate in another way, which works for a WebSocket too."""

    class TicketRouter(AuthenticatedRouter):
        def __init__(self, prefix: str) -> None:
            super().__init__(prefix)
            self.dependencies = [Depends(check_ticket)]

    router = TicketRouter(GUARDED_PREFIX)
    by_decorator(router)
    by_inclusion(router)

    assert loguru_messages == []


async def test_a_socket_that_asks_for_the_user_gets_the_same_error(settings: BaseKwikSettings) -> None:
    """The dependencies that authenticate need an HTTP request on a plain router too."""
    router = APIRouter()

    @router.websocket(SOCKET_PATH)
    async def own_name(websocket: WebSocket, context: UserContext) -> None:
        await websocket.send_text(context.user.name)

    app = Kwik(settings=settings, api_router=router).app
    async with running(app):
        with pytest.raises(TypeError, match=WAY_OUT):
            await converse(app, f"{settings.API_V1_STR}{SOCKET_PATH}")
