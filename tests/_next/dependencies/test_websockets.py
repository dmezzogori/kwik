"""WebSocket routes of a `Kwik` application, with and without kwik's dependencies."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

import pytest
from fastapi import APIRouter, WebSocket
from sqlalchemy import delete, select

from kwik._next.applications import Kwik
from kwik._next.auth import InMemoryAuthSessionStore, open_session
from kwik._next.dependencies import (  # noqa: TC001 - FastAPI resolves endpoint annotations at runtime
    AuthSessions,
    Session,
    Settings,
)
from kwik._next.security import authenticate_from_token
from kwik.database import create_async_session
from kwik.models import Role
from tests._next.support import running
from tests.shared import marker_name

if TYPE_CHECKING:
    from collections.abc import Mapping

    from fastapi import FastAPI
    from sqlalchemy.ext.asyncio import AsyncEngine
    from starlette.requests import HTTPConnection
    from starlette.types import Message

    from kwik.models import User
    from kwik.settings import BaseKwikSettings

SOCKET_PATH = "/socket"
NORMAL_CLOSURE = 1000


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
