"""
A request that gets no database connection answers 503, and the log says so in one line.

Either no connection of the pool is free in time, or PostgreSQL gives none. A connection that is lost later is another
matter: what the request has written may be there or not.
"""

from __future__ import annotations

from http import HTTPStatus
from typing import TYPE_CHECKING
from uuid import uuid4

import pytest
from fastapi import APIRouter, FastAPI, Request, Response
from fastapi.responses import JSONResponse
from sqlalchemy import make_url, text
from sqlalchemy.exc import DBAPIError, OperationalError, SQLAlchemyError
from sqlalchemy.exc import TimeoutError as PoolTimeoutError
from starlette.testclient import TestClient, WebSocketDenialResponse

from kwik.applications import Kwik
from kwik.dependencies import Session  # noqa: TC001 - FastAPI resolves endpoint annotations at runtime
from kwik.exceptions import operational_error_handler, pool_timeout_handler
from kwik.testing.client import KwikClient
from tests.support import running

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator, Callable

    from sqlalchemy.ext.asyncio import AsyncEngine

    from kwik.settings import BaseKwikSettings

ONE_CONNECTION = {"POSTGRES_POOL_SIZE": 1, "POSTGRES_MAX_OVERFLOW": 0, "POSTGRES_POOL_TIMEOUT": 0.1}
POOL_MESSAGE = "QueuePool limit of size 1 overflow 0 reached"
ANSWERED = "Answered with 503"
BUSY = {"detail": "The server is busy, try again later"}
# Nothing listens on it, and only root could.
CLOSED_PORT = 1
KNOWN_PASSWORD = "a-password-that-no-log-shows"
END_OWN_CONNECTION = text("SELECT pg_terminate_backend(pg_backend_pid())")
END_CONNECTION = text("SELECT pg_terminate_backend(:pid)")
OWN_PID = text("SELECT pg_backend_pid()")

router = APIRouter()


@router.get("/number")
async def read_number(session: Session) -> int:
    """Send one statement."""
    return await session.scalar(text("SELECT 1"))


@router.websocket("/socket")
async def read_before_accepting(session: Session) -> None:
    """Send one statement before the socket is accepted."""
    await session.execute(text("SELECT 1"))


async def test_a_starved_request_answers_503(settings: BaseKwikSettings, loguru_messages: list[str]) -> None:
    """The client is told when to come back, and the next request finds the connection that came back."""
    app = Kwik(settings=settings.model_copy(update=ONE_CONNECTION), api_router=router).app
    path = f"{settings.API_V1_STR}/number"
    async with running(app), KwikClient(app) as client:
        loguru_messages.clear()
        async with app.state.SessionLocal() as holder:
            await holder.execute(text("SELECT 1"))
            starved = await client.get(path)
        served = await client.get(path)

    assert starved.status_code == HTTPStatus.SERVICE_UNAVAILABLE
    assert int(starved.headers["Retry-After"]) > 0
    # What the pool looks like is for the log.
    assert starved.json() == BUSY
    assert served.status_code == HTTPStatus.OK
    lines = [line for message in loguru_messages for line in message.splitlines() if ANSWERED in line]
    assert len(lines) == 1
    assert f"GET {path}" in lines[0]
    assert POOL_MESSAGE in lines[0]
    assert "Traceback" not in "".join(loguru_messages)


@pytest.fixture
async def refused_role(engine: AsyncEngine) -> AsyncGenerator[str, None]:
    """Return the name of a role, with the known password, that may have no connection at all."""
    name = f"kwik_test_{uuid4().hex}"
    async with engine.begin() as connection:
        await connection.execute(text(f"CREATE ROLE {name} LOGIN PASSWORD '{KNOWN_PASSWORD}' CONNECTION LIMIT 0"))
    try:
        yield name
    finally:
        async with engine.begin() as connection:
            await connection.execute(text(f"DROP ROLE {name}"))


def connecting_with(settings: BaseKwikSettings, **parts: str | int) -> BaseKwikSettings:
    """Return `settings` with other parts in the URL of the database, and with the known password in it."""
    url = make_url(settings.SQLALCHEMY_DATABASE_URI).set(**{"password": KNOWN_PASSWORD, **parts})
    return settings.model_copy(update={"SQLALCHEMY_DATABASE_URI": url.render_as_string(hide_password=False)})


async def assert_no_connection(settings: BaseKwikSettings, reason: str, messages: list[str]) -> None:
    """Assert that a request with these settings answers 503, and that one line of the log says `reason`."""
    app = Kwik(settings=settings, api_router=router).app
    path = f"{settings.API_V1_STR}/number"
    async with running(app), KwikClient(app) as client:
        messages.clear()
        response = await client.get(path)

    assert response.status_code == HTTPStatus.SERVICE_UNAVAILABLE
    assert int(response.headers["Retry-After"]) > 0
    assert response.json() == BUSY
    lines = [line for message in messages for line in message.splitlines() if ANSWERED in line]
    assert len(lines) == 1
    assert "ERROR" in lines[0]
    assert f"No database connection for GET {path}: " in lines[0]
    assert reason in lines[0]
    assert "Traceback" not in "".join(messages)
    assert KNOWN_PASSWORD not in "".join(messages)


async def test_a_server_that_is_full_answers_503(
    settings: BaseKwikSettings, refused_role: str, loguru_messages: list[str]
) -> None:
    """PostgreSQL refuses the connection, as when it has as many as it takes."""
    refused = connecting_with(settings, username=refused_role)

    await assert_no_connection(refused, f'too many connections for role "{refused_role}"', loguru_messages)


async def test_a_server_that_is_not_there_answers_503(settings: BaseKwikSettings, loguru_messages: list[str]) -> None:
    """The text of libpq has several lines, and the log has one."""
    unreachable = connecting_with(settings, port=CLOSED_PORT)

    await assert_no_connection(unreachable, "Connection refused Is the server running", loguru_messages)


async def test_a_wrong_password_answers_503(settings: BaseKwikSettings, loguru_messages: list[str]) -> None:
    """The error of the connection has no code that would tell it from the others, only a text for people."""
    await assert_no_connection(connecting_with(settings), "password authentication failed", loguru_messages)


async def test_a_connection_that_is_lost_stays_an_error(settings: BaseKwikSettings, engine: AsyncEngine) -> None:
    """Nobody knows what the server has done: during a statement, and at the commit, whose error names no statement."""
    lossy = APIRouter()

    @lossy.get("/statement")
    async def lose_it_in_a_statement(session: Session) -> None:
        await session.execute(END_OWN_CONNECTION)

    @lossy.get("/commit")
    async def lose_it_before_the_commit(session: Session) -> None:
        pid = await session.scalar(OWN_PID)
        async with engine.connect() as other:
            await other.execute(END_CONNECTION, {"pid": pid})

    app = Kwik(settings=settings, api_router=lossy).app
    async with running(app), KwikClient(app) as client:
        for path, statement in (("statement", str(END_OWN_CONNECTION)), ("commit", None)):
            with pytest.raises(OperationalError) as caught:
                await client.get(f"{settings.API_V1_STR}/{path}")
            assert caught.value.statement == statement

            quiet = client.sibling(raise_server_exceptions=False)
            assert (await quiet.get(f"{settings.API_V1_STR}/{path}")).status_code == HTTPStatus.INTERNAL_SERVER_ERROR


def answer(_request: Request, exc: SQLAlchemyError) -> JSONResponse:
    """Answer an error as an application may, with the name of its class."""
    return JSONResponse(type(exc).__name__, status_code=HTTPStatus.IM_A_TEAPOT)


async def answer_async(request: Request, exc: SQLAlchemyError) -> JSONResponse:
    """Answer an error in a coroutine function."""
    return answer(request, exc)


@pytest.mark.parametrize(
    ("error_class", "handler"),
    [(OperationalError, answer_async), (DBAPIError, answer), (SQLAlchemyError, answer_async)],
)
async def test_a_handler_of_the_application_answers_instead(
    settings: BaseKwikSettings, error_class: type[SQLAlchemyError], handler: Callable[..., object]
) -> None:
    """Also one for a wider class, which got every error of the database that has no handler of its own."""
    app = Kwik(settings=connecting_with(settings, port=CLOSED_PORT), api_router=router).app
    app.add_exception_handler(error_class, handler)

    async with running(app), KwikClient(app) as client:
        response = await client.get(f"{settings.API_V1_STR}/number")

    assert response.status_code == HTTPStatus.IM_A_TEAPOT
    assert response.json() == OperationalError.__name__


async def test_a_handler_for_every_exception_gets_what_nobody_answers(settings: BaseKwikSettings) -> None:
    """One for `Exception` does not get a connection that was refused."""
    app = Kwik(settings=connecting_with(settings, port=CLOSED_PORT), api_router=router).app
    app.add_exception_handler(Exception, answer_async)

    async with running(app), KwikClient(app) as client:
        response = await client.get(f"{settings.API_V1_STR}/number")

    assert response.status_code == HTTPStatus.SERVICE_UNAVAILABLE


@pytest.mark.parametrize("error_class", [OperationalError, SQLAlchemyError])
async def test_a_handler_of_the_application_can_call_that_of_kwik(
    settings: BaseKwikSettings, error_class: type[SQLAlchemyError], loguru_messages: list[str]
) -> None:
    """As one does that answers some errors itself and leaves the rest."""
    calls: list[SQLAlchemyError] = []

    async def leave_it_to_kwik(request: Request, exc: OperationalError) -> Response:
        calls.append(exc)
        return await operational_error_handler(request, exc)

    app = Kwik(settings=connecting_with(settings, port=CLOSED_PORT), api_router=router).app
    app.add_exception_handler(error_class, leave_it_to_kwik)

    async with running(app), KwikClient(app) as client:
        response = await client.get(f"{settings.API_V1_STR}/number")

    assert response.status_code == HTTPStatus.SERVICE_UNAVAILABLE
    assert len(calls) == 1
    assert len([message for message in loguru_messages if ANSWERED in message]) == 1


def test_a_websocket_is_refused_the_same_way() -> None:
    """Before it is accepted, a socket can take an HTTP answer."""
    socket_app = FastAPI(exception_handlers={PoolTimeoutError: pool_timeout_handler})

    @socket_app.websocket("/socket")
    async def refuse() -> None:
        raise PoolTimeoutError(POOL_MESSAGE)

    with (
        TestClient(socket_app) as client,
        pytest.raises(WebSocketDenialResponse) as caught,
        client.websocket_connect("/socket"),
    ):
        pass

    assert caught.value.status_code == HTTPStatus.SERVICE_UNAVAILABLE


def test_a_websocket_without_a_connection_keeps_its_error(
    settings: BaseKwikSettings, loguru_messages: list[str]
) -> None:
    """The error goes on to the server, whose log has its traceback."""
    app = Kwik(settings=connecting_with(settings, port=CLOSED_PORT), api_router=router).app

    with (
        TestClient(app) as client,
        pytest.raises(OperationalError),
        client.websocket_connect(f"{settings.API_V1_STR}/socket"),
    ):
        pass

    assert not [message for message in loguru_messages if ANSWERED in message]
