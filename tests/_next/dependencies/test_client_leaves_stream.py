"""What the request's session does when the client leaves a streaming response, and with a session that broke in it."""

from __future__ import annotations

import asyncio
from http import HTTPStatus
from typing import TYPE_CHECKING, Any

import pytest
from fastapi import APIRouter
from fastapi.responses import StreamingResponse
from sqlalchemy import delete, event, select, text
from sqlalchemy.exc import DBAPIError, PendingRollbackError

from kwik._next.applications import Kwik
from kwik._next.dependencies import Session  # noqa: TC001 - FastAPI resolves endpoint annotations at runtime
from kwik._next.testing.client import KwikClient
from kwik.database import create_async_session
from kwik.models import Role
from tests._next.support import running
from tests.shared import marker_name

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator

    from fastapi import FastAPI
    from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession
    from starlette.types import Message

    from kwik.models import User
    from kwik.settings import BaseKwikSettings

STREAM_PATH = "/stream"
SLOW_STATEMENT = "SELECT pg_sleep(30)"
# The connection of a client that left is closed, but the server may go on with the statement, and a later test that
# clones the database would be refused. This ends it, and waits for that for up to 10 seconds.
END_SLOW_STATEMENT = text(
    "SELECT pg_terminate_backend(pid, 10000) FROM pg_stat_activity "
    "WHERE datname = current_database() AND query = :statement"
).bindparams(statement=SLOW_STATEMENT)
LEFT_LINE = "what was not committed before may be lost"


def pool_connections(app: FastAPI) -> int:
    """Return how many connections of the application's pool are in use."""
    return app.state.SessionLocal.kw["bind"].pool.checkedout()


async def read_until_the_slow_statement(app: FastAPI, path: str) -> list[Message]:
    """Request `path` and leave once the application runs `SLOW_STATEMENT`; return what it had sent."""
    sent: list[Message] = []
    is_slow = asyncio.Event()
    unread: list[Message] = [{"type": "http.request", "body": b"", "more_body": False}]

    def on_statement(_connection: object, _cursor: object, statement: str, *_: object) -> None:
        if statement == SLOW_STATEMENT:
            is_slow.set()

    async def receive() -> Message:
        if unread:
            return unread.pop()
        await is_slow.wait()
        return {"type": "http.disconnect"}

    async def send(message: Message) -> None:
        sent.append(message)

    scope: dict[str, Any] = {
        "type": "http",
        "asgi": {"version": "3.0", "spec_version": "2.3"},
        "http_version": "1.1",
        "method": "GET",
        "scheme": "http",
        "path": path,
        "raw_path": path.encode(),
        "query_string": b"",
        "root_path": "",
        "headers": [(b"host", b"testserver")],
        "client": ("testclient", 50000),
        "server": ("testserver", 80),
        "state": {},
    }
    engine = app.state.SessionLocal.kw["bind"].sync_engine
    event.listen(engine, "before_cursor_execute", on_statement)
    try:
        await app(scope, receive, send)
    finally:
        event.remove(engine, "before_cursor_execute", on_statement)
    return sent


async def test_client_that_leaves_during_a_statement_is_no_error(
    settings: BaseKwikSettings, engine: AsyncEngine, admin_user: User, loguru_messages: list[str]
) -> None:
    """The session is rolled back with one line in the log, and what the stream had committed itself is kept."""
    kept, lost = marker_name(), marker_name()
    router = APIRouter()

    @router.get(STREAM_PATH)
    async def stream(session: Session) -> StreamingResponse:
        async def body() -> AsyncGenerator[bytes, None]:
            session.add(Role(name=kept, is_active=True, creator_user_id=admin_user.id))
            await session.commit()
            session.add(Role(name=lost, is_active=True, creator_user_id=admin_user.id))
            await session.flush()
            yield b"x"
            await session.execute(text(SLOW_STATEMENT))

        return StreamingResponse(body())

    kwik = Kwik(settings=settings, api_router=router)
    try:
        async with running(kwik.app):
            loguru_messages.clear()
            sent = await read_until_the_slow_statement(kwik.app, f"{settings.API_V1_STR}{STREAM_PATH}")
            assert pool_connections(kwik.app) == 0
            assert [message.get("body") for message in sent] == [None, b"x"]
            assert len(loguru_messages) == 1, loguru_messages
            assert LEFT_LINE in loguru_messages[0]
            assert STREAM_PATH in loguru_messages[0]
        async with create_async_session(engine) as other:
            names = (await other.scalars(select(Role.name).where(Role.name.in_([kept, lost])))).all()
        assert names == [kept]
    finally:
        async with create_async_session(engine) as cleanup:
            await cleanup.execute(END_SLOW_STATEMENT)
            await cleanup.execute(delete(Role).where(Role.name.in_([kept, lost])))
            await cleanup.commit()


async def break_session(session: AsyncSession) -> None:
    """Leave `session` as a statement does whose error the application ignores: it needs a rollback."""
    session.add(Role(name="no creator", is_active=True, creator_user_id=0))
    with pytest.raises(DBAPIError):
        await session.flush()


async def test_session_that_broke_before_the_response_is_an_error(settings: BaseKwikSettings) -> None:
    """An endpoint that ignores a failed statement does not get away with a success."""
    router = APIRouter()

    @router.get(STREAM_PATH)
    async def endpoint(session: Session) -> dict[str, bool]:
        await break_session(session)
        return {"ok": True}

    kwik = Kwik(settings=settings, api_router=router)
    async with running(kwik.app), KwikClient(kwik.app, raise_server_exceptions=False) as client:
        response = await client.get(f"{settings.API_V1_STR}{STREAM_PATH}")
        assert response.status_code == HTTPStatus.INTERNAL_SERVER_ERROR
        assert pool_connections(kwik.app) == 0


async def test_stream_that_uses_a_broken_session_raises_its_error(settings: BaseKwikSettings) -> None:
    """Only the error of the last commit is kept from the server; one that the body itself raises reaches it."""
    router = APIRouter()

    @router.get(STREAM_PATH)
    async def stream(session: Session) -> StreamingResponse:
        async def body() -> AsyncGenerator[bytes, None]:
            await break_session(session)
            yield b"x"
            await session.execute(text("SELECT 1"))

        return StreamingResponse(body())

    kwik = Kwik(settings=settings, api_router=router)
    async with running(kwik.app), KwikClient(kwik.app) as client:
        with pytest.raises(PendingRollbackError):
            await client.get(f"{settings.API_V1_STR}{STREAM_PATH}")
        assert pool_connections(kwik.app) == 0
