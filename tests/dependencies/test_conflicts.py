"""A request that conflicts with other data in the database answers 409, unless somebody catches the error."""

from __future__ import annotations

from http import HTTPStatus
from typing import TYPE_CHECKING

import pytest
from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError, IntegrityError, SQLAlchemyError

from kwik.applications import Kwik
from kwik.dependencies import Session  # noqa: TC001 - FastAPI resolves endpoint annotations at runtime
from kwik.models import UserRole
from kwik.testing.client import KwikClient
from tests.support import admin_headers_for, running

if TYPE_CHECKING:
    from collections.abc import Callable

    from fastapi import FastAPI

    from kwik.models import User
    from kwik.settings import BaseKwikSettings
    from kwik.testing.fixtures.factories import RoleFactory

ROLES_PATH = "/api/v1/roles/"
CONFLICTS = {"detail": "The request conflicts with other data"}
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


@router.post("/{kind}")
async def write(kind: str, session: Session) -> None:
    """Send the statements of the path."""
    for statement in [*TABLES, *map(text, STATEMENTS[f"/{kind}"])]:
        await session.execute(statement)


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
    lines = [line for message in messages for line in message.splitlines() if "409" in line]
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
    assert not [message for message in loguru_messages if "409" in message]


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
