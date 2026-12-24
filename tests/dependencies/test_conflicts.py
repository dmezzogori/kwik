"""A request that conflicts with other data in the database answers 409, unless somebody catches the error."""

from __future__ import annotations

import asyncio
from http import HTTPStatus
from typing import TYPE_CHECKING

import pytest
from fastapi import APIRouter, FastAPI, Request, WebSocket
from fastapi.responses import JSONResponse
from sqlalchemy import delete, text
from sqlalchemy.exc import DBAPIError, IntegrityError, SQLAlchemyError
from sqlalchemy.orm.exc import StaleDataError
from starlette.testclient import TestClient, WebSocketDenialResponse

from kwik.applications import Kwik
from kwik.dependencies import Session  # noqa: TC001 - FastAPI resolves endpoint annotations at runtime
from kwik.exceptions import integrity_error_handler, stale_data_error_handler
from kwik.models import Role, UserRole
from kwik.testing.client import KwikClient
from tests.crud.models_for_tests import Parent
from tests.support import admin_headers_for, running, until_one_waits

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable

    from fastapi import Response

    from kwik.models import User
    from kwik.settings import BaseKwikSettings
    from kwik.testing.fixtures.factories import RoleFactory

ROLES_PATH = "/api/v1/roles/"
CONFLICTS = {"detail": "The request conflicts with other data"}
ANSWERED = "Answered with 409"
CHANGED = {"detail": "The data has changed meanwhile, read it again"}
NAME = "a-name"
OTHER_NAME = "another-name"
STALE_PATH = "/stale"
REQUESTS_AT_ONCE = 3
# Only ends a test that would otherwise hang.
MEETING_TIMEOUT = 5.0
TABLES = [
    text("CREATE TEMPORARY TABLE shelves (id int PRIMARY KEY) ON COMMIT DROP"),
    text(
        "CREATE TEMPORARY TABLE books (title text NOT NULL, shelf_id int CONSTRAINT books_shelf "
        "REFERENCES shelves DEFERRABLE INITIALLY IMMEDIATE) ON COMMIT DROP"
    ),
    text("INSERT INTO shelves VALUES (1)"),
]
# What each path sends after that. The foreign key is checked at the statement, or at the commit.
STATEMENTS = {
    "/immediate": ["INSERT INTO books VALUES ('novel', 2)"],
    "/deferred": ["SET CONSTRAINTS ALL DEFERRED", "INSERT INTO books VALUES ('novel', 2)"],
    # As PostgreSQL 18 answers for a foreign key with ON DELETE RESTRICT.
    "/restrict": ["DO $$ BEGIN RAISE 'no' USING ERRCODE = '23001', CONSTRAINT = 'books_shelf'; END $$"],
    "/unique": ["INSERT INTO shelves VALUES (1)"],
    "/not-null": ["INSERT INTO books VALUES (NULL, 1)"],
}
FOREIGN_KEY_PATHS = ["/immediate", "/deferred", "/restrict"]
OTHER_PATHS = ["/unique", "/not-null"]

router = APIRouter()


@router.post(STALE_PATH)
async def change_a_row_that_is_gone(session: Session) -> None:
    """Change an object whose row is deleted without the knowledge of the session, and leave the rest to the commit."""
    parent = Parent(name=NAME)
    session.add(parent)
    await session.flush()
    await session.execute(delete(Parent), execution_options={"synchronize_session": False})
    parent.name = OTHER_NAME


@router.post("/{kind}")
async def write(kind: str, session: Session) -> None:
    """Send the statements of the path."""
    for statement in [*TABLES, *map(text, STATEMENTS[f"/{kind}"])]:
        await session.execute(statement)


@router.websocket("/socket/{moment}")
async def violate_on_a_socket(websocket: WebSocket, moment: str, session: Session) -> None:
    """Violate the foreign key before the socket is accepted, while it is open, or in the commit after its end."""
    if moment != "before":
        await websocket.accept()
    if moment == "last":
        await websocket.close()
    await write("deferred" if moment == "last" else "immediate", session)


def application(settings: BaseKwikSettings) -> FastAPI:
    """Return an application with the paths above."""
    return Kwik(settings=settings.model_copy(update={"API_V1_STR": ""}), api_router=router).app


def answer(_request: Request, exc: SQLAlchemyError) -> JSONResponse:
    """Answer an error as an application may, with the name of its class."""
    return JSONResponse(type(exc).__name__, status_code=HTTPStatus.IM_A_TEAPOT)


async def answer_async(request: Request, exc: SQLAlchemyError) -> JSONResponse:
    """Answer an error in a coroutine function."""
    return answer(request, exc)


def assert_one_line(messages: list[str], *parts: str) -> None:
    """Assert that the log has one warning of an answer with 409, with these parts, and no traceback."""
    lines = [line for message in messages for line in message.splitlines() if ANSWERED in line]
    assert len(lines) == 1
    assert all(part in lines[0] for part in ("WARNING", *parts))
    assert "Traceback" not in "".join(messages)


async def test_a_role_that_is_assigned_cannot_be_deleted(
    client: KwikClient, admin_user: User, role_factory: RoleFactory, loguru_messages: list[str]
) -> None:
    """The client learns that something refers to it, and only the log says what."""
    role = await role_factory(name="assigned")
    client.kwik_session.add(UserRole(user_id=admin_user.id, role_id=role.id, creator_user_id=admin_user.id))
    await client.kwik_session.flush()
    path = f"{ROLES_PATH}{role.id}"
    headers = await admin_headers_for(client, admin_user)

    refused = await client.delete(path, headers=headers)

    assert refused.status_code == HTTPStatus.CONFLICT
    assert refused.json() == CONFLICTS
    assert_one_line(loguru_messages, f"DELETE {path}", "fk_users_roles_role_id_roles")
    # Nothing of the request stays.
    assert (await client.get(path, headers=headers)).status_code == HTTPStatus.OK


@pytest.mark.parametrize("path", FOREIGN_KEY_PATHS)
async def test_a_violated_foreign_key_answers_409(
    settings: BaseKwikSettings, path: str, loguru_messages: list[str]
) -> None:
    """Also one that PostgreSQL checks at the commit, which comes before the response."""
    app = application(settings)

    async with running(app), KwikClient(app) as client:
        response = await client.post(path)

    assert response.status_code == HTTPStatus.CONFLICT
    assert response.json() == CONFLICTS
    assert_one_line(loguru_messages, f"POST {path}", "books_shelf")


async def test_a_role_that_is_deleted_during_its_update(
    concurrent_client: KwikClient, admin_user: User, loguru_messages: list[str]
) -> None:
    """The request has read the role when another transaction deletes it."""
    sessions = concurrent_client.app.state.SessionLocal
    async with sessions.begin() as session:
        role = Role(name=NAME, is_active=True, creator_user_id=admin_user.id)
        session.add(role)
    path = f"{ROLES_PATH}{role.id}"
    headers = await admin_headers_for(concurrent_client, admin_user)

    async with sessions.begin() as session:
        await session.execute(delete(Role).where(Role.id == role.id))
        update = asyncio.ensure_future(concurrent_client.put(path, json={"name": OTHER_NAME}, headers=headers))
        await until_one_waits(sessions)
    response = await update

    assert response.status_code == HTTPStatus.CONFLICT
    assert response.json() == CHANGED
    assert_one_line(loguru_messages, f"PUT {path}", "UPDATE statement on table 'roles' expected to update 1 row(s)")


@pytest.mark.usefixtures("kwik_schema")
async def test_a_stale_row_at_the_commit(settings: BaseKwikSettings, loguru_messages: list[str]) -> None:
    """The endpoint has returned, and the response is not sent yet."""
    app = application(settings)

    async with running(app), KwikClient(app) as client:
        response = await client.post(STALE_PATH)

    assert response.status_code == HTTPStatus.CONFLICT
    assert response.json() == CHANGED
    assert_one_line(loguru_messages, f"POST {STALE_PATH}")


@pytest.mark.parametrize("path", OTHER_PATHS)
async def test_another_constraint_stays_an_error(
    settings: BaseKwikSettings, path: str, loguru_messages: list[str]
) -> None:
    """The request passed the checks of the application, so that is a mistake of its code."""
    app = application(settings)

    async with running(app), KwikClient(app) as client:
        with pytest.raises(IntegrityError):
            await client.post(path)
        response = await client.sibling(raise_server_exceptions=False).post(path)

    assert response.status_code == HTTPStatus.INTERNAL_SERVER_ERROR
    assert not [message for message in loguru_messages if ANSWERED in message]


@pytest.mark.parametrize("path", [*FOREIGN_KEY_PATHS, *OTHER_PATHS])
@pytest.mark.parametrize(
    ("error_class", "handler"),
    [(IntegrityError, answer), (DBAPIError, answer_async), (SQLAlchemyError, answer)],
)
async def test_a_handler_of_the_application_answers_instead(
    settings: BaseKwikSettings, path: str, error_class: type[SQLAlchemyError], handler: Callable[..., object]
) -> None:
    """One for the same class, and one for a wider class, which gets the errors that kwik does not answer too."""
    app = application(settings)
    app.add_exception_handler(error_class, handler)

    async with running(app), KwikClient(app) as client:
        response = await client.post(path)

    assert response.status_code == HTTPStatus.IM_A_TEAPOT
    assert response.json() == IntegrityError.__name__


@pytest.mark.usefixtures("kwik_schema")
@pytest.mark.parametrize(("error_class", "handler"), [(StaleDataError, answer), (SQLAlchemyError, answer_async)])
async def test_a_handler_of_the_application_answers_a_stale_row(
    settings: BaseKwikSettings, error_class: type[SQLAlchemyError], handler: Callable[..., object]
) -> None:
    """As above."""
    app = application(settings)
    app.add_exception_handler(error_class, handler)

    async with running(app), KwikClient(app) as client:
        response = await client.post(STALE_PATH)

    assert response.status_code == HTTPStatus.IM_A_TEAPOT
    assert response.json() == StaleDataError.__name__


FOREIGN_KEY_HANDLER = ("/immediate", integrity_error_handler)
STALE_HANDLER = (STALE_PATH, stale_data_error_handler)


@pytest.mark.usefixtures("kwik_schema")
@pytest.mark.parametrize(
    ("error_class", "path", "of_kwik"),
    [
        (IntegrityError, *FOREIGN_KEY_HANDLER),
        (SQLAlchemyError, *FOREIGN_KEY_HANDLER),
        (StaleDataError, *STALE_HANDLER),
        (SQLAlchemyError, *STALE_HANDLER),
    ],
)
async def test_a_handler_of_the_application_can_call_that_of_kwik(
    settings: BaseKwikSettings,
    error_class: type[SQLAlchemyError],
    path: str,
    of_kwik: Callable[..., Awaitable[Response]],
    loguru_messages: list[str],
) -> None:
    """As one does that answers some errors itself and leaves the rest."""
    calls: list[SQLAlchemyError] = []

    async def leave_it_to_kwik(request: Request, exc: SQLAlchemyError) -> Response:
        calls.append(exc)
        return await of_kwik(request, exc)

    app = application(settings)
    app.add_exception_handler(error_class, leave_it_to_kwik)

    async with running(app), KwikClient(app) as client:
        response = await client.post(path)

    assert response.status_code == HTTPStatus.CONFLICT
    assert len(calls) == 1
    assert_one_line(loguru_messages, f"POST {path}")


@pytest.mark.usefixtures("kwik_schema")
@pytest.mark.parametrize(
    ("path", "of_kwik", "renew"),
    [
        (*FOREIGN_KEY_HANDLER, lambda exc: IntegrityError("hidden", None, exc.orig)),
        (*STALE_HANDLER, lambda exc: StaleDataError(str(exc))),
    ],
)
async def test_a_handler_of_the_application_can_pass_on_another_error(
    settings: BaseKwikSettings,
    path: str,
    of_kwik: Callable[..., Awaitable[Response]],
    renew: Callable[[SQLAlchemyError], SQLAlchemyError],
) -> None:
    """As one does that takes the statement out of the error first; it is not called again for the new one."""
    calls: list[SQLAlchemyError] = []

    async def pass_on_another(request: Request, exc: SQLAlchemyError) -> Response:
        calls.append(exc)
        return await of_kwik(request, renew(exc))

    app = application(settings)
    app.add_exception_handler(SQLAlchemyError, pass_on_another)

    async with running(app), KwikClient(app) as client:
        response = await client.post(path)

    assert response.status_code == HTTPStatus.CONFLICT
    assert len(calls) == 1


async def test_requests_that_share_an_error_are_all_answered_by_the_application(settings: BaseKwikSettings) -> None:
    """As when they wait for one task that fails: each of them gets the same error object."""
    shared = StaleDataError("shared")
    meeting = asyncio.Barrier(REQUESTS_AT_ONCE)
    failing = APIRouter()

    @failing.get("/")
    async def fail() -> None:
        raise shared

    async def answer_when_all_are_here(request: Request, exc: SQLAlchemyError) -> JSONResponse:
        async with asyncio.timeout(MEETING_TIMEOUT):
            await meeting.wait()
        return answer(request, exc)

    app = Kwik(settings=settings, api_router=failing).app
    app.add_exception_handler(SQLAlchemyError, answer_when_all_are_here)

    async with running(app), KwikClient(app, raise_server_exceptions=False) as client:
        responses = await asyncio.gather(*(client.get(f"{settings.API_V1_STR}/") for _ in range(REQUESTS_AT_ONCE)))

    assert [response.status_code for response in responses] == [HTTPStatus.IM_A_TEAPOT] * REQUESTS_AT_ONCE


@pytest.mark.parametrize("error_class", [IntegrityError, SQLAlchemyError])
async def test_what_kwik_does_not_answer_comes_back_to_the_application(
    settings: BaseKwikSettings, error_class: type[SQLAlchemyError]
) -> None:
    """The handler of kwik raises the error again to the one that has called it."""

    async def answer_the_rest(request: Request, exc: IntegrityError) -> Response:
        try:
            return await integrity_error_handler(request, exc)
        except IntegrityError:
            return answer(request, exc)

    app = application(settings)
    app.add_exception_handler(error_class, answer_the_rest)

    async with running(app), KwikClient(app) as client:
        response = await client.post("/unique")

    assert response.status_code == HTTPStatus.IM_A_TEAPOT


@pytest.mark.parametrize(
    ("moment", "messages"),
    [("before", []), ("open", ["websocket.accept"]), ("last", ["websocket.accept", "websocket.close"])],
)
async def test_an_error_on_a_websocket_stays_as_it_is(
    settings: BaseKwikSettings, moment: str, messages: list[str], loguru_messages: list[str]
) -> None:
    """It goes on to the server, whose log has its traceback: an open or a closed socket takes no answer of HTTP."""
    app = application(settings)
    path = f"/socket/{moment}"
    scope = {"type": "websocket", "path": path, "raw_path": path.encode(), "query_string": b"", "headers": []}
    sent: list[str] = []

    async def receive() -> dict[str, str]:
        return {"type": "websocket.connect"}

    async def send(message: dict[str, object]) -> None:
        sent.append(str(message["type"]))

    async with running(app):
        with pytest.raises(IntegrityError):
            await app(scope, receive, send)

    assert sent == messages
    assert not [message for message in loguru_messages if ANSWERED in message]


def test_a_handler_of_the_application_answers_a_websocket(settings: BaseKwikSettings) -> None:
    """One for a wider class got the error there too."""
    app = application(settings)
    app.add_exception_handler(SQLAlchemyError, answer)

    with (
        TestClient(app) as client,
        pytest.raises(WebSocketDenialResponse) as caught,
        client.websocket_connect("/socket/before"),
    ):
        pass

    assert caught.value.status_code == HTTPStatus.IM_A_TEAPOT


async def test_an_application_without_the_handlers_can_call_one() -> None:
    """As a plain FastAPI application that has one handler for everything."""
    app = FastAPI(exception_handlers={Exception: stale_data_error_handler})

    @app.get("/")
    async def fail() -> None:
        raise StaleDataError

    async with KwikClient(app, raise_server_exceptions=False) as client:
        response = await client.get("/")

    assert response.status_code == HTTPStatus.CONFLICT
