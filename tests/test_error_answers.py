"""What an error is answered with: the code in the answer, `answer_for`, and what the OpenAPI document says of it."""

from __future__ import annotations

import enum
import re
from http import HTTPStatus
from pathlib import Path
from typing import TYPE_CHECKING, Any

import pytest
from fastapi import APIRouter, FastAPI, HTTPException
from sqlalchemy import delete, make_url, text
from sqlalchemy.exc import TimeoutError as PoolTimeoutError

import kwik.exceptions
from kwik.applications import Kwik
from kwik.dependencies import Session  # noqa: TC001 - FastAPI resolves endpoint annotations at runtime
from kwik.exceptions import (
    AuthenticationFailedError,
    BadRequestError,
    DuplicatedEntityError,
    EntityNotFoundError,
    ErrorAnswer,
    KwikError,
    SessionRevokedError,
    TooManyRequestsError,
    answer_for,
    error_responses,
    kwik_exception_handler,
)
from kwik.routers import ApiKeyRouter, AuthenticatedRouter
from kwik.schemas import ErrorResponse
from kwik.testing.client import KwikClient
from tests.crud.models_for_tests import Parent
from tests.support import running

if TYPE_CHECKING:
    from kwik.settings import BaseKwikSettings

HANDBOOK_PAGE = Path(__file__).parents[1] / "docs" / "handbook" / "docs" / "errors.md"
CLOSED = "The order is closed"
CLOSED_CODE = "order_closed"
LOW_CODE = "stock_too_low"
RETRY_AFTER = {"Retry-After": "5"}
CLOSED_PORT = 1
ACCESS_TOKEN = "/api/v1/login/access-token"
WRONG_PASSWORD = "wrongpassword"


class Number(enum.Enum):
    """Codes that are no texts."""

    SEVEN = 7


class OrderClosedError(KwikError):
    """An error of an application."""

    status_code = HTTPStatus.CONFLICT
    detail = CLOSED
    code = CLOSED_CODE


class StockTooLowError(KwikError):
    """Another one with the same status."""

    status_code = HTTPStatus.CONFLICT
    detail = "Not enough in stock"
    code = LOW_CODE


class PlainError(KwikError):
    """One without a code."""

    status_code = HTTPStatus.GONE
    detail = "Gone"


class NumberedError(PlainError):
    """One whose code an application used for something else before."""

    code = Number.SEVEN


class OldError(KwikError):
    """One that says its status only in `__init__`."""

    def __init__(self) -> None:
        """Say it."""
        super().__init__(HTTPStatus.GONE, "Gone")


async def violate_a_foreign_key(session: Session) -> None:
    """Refer to a row that does not exist."""
    await session.execute(text("CREATE TEMPORARY TABLE shelves (id int PRIMARY KEY) ON COMMIT DROP"))
    await session.execute(text("CREATE TEMPORARY TABLE books (shelf_id int REFERENCES shelves) ON COMMIT DROP"))
    await session.execute(text("INSERT INTO books VALUES (2)"))


async def violate_a_unique_constraint(session: Session) -> None:
    """Add a row twice."""
    await session.execute(text("CREATE TEMPORARY TABLE shelves (id int PRIMARY KEY) ON COMMIT DROP"))
    await session.execute(text("INSERT INTO shelves VALUES (1), (1)"))


async def change_a_row_that_is_gone(session: Session) -> None:
    """Change an object whose row is deleted without the knowledge of the session."""
    parent = Parent(name="a name")
    session.add(parent)
    await session.flush()
    await session.execute(delete(Parent), execution_options={"synchronize_session": False})
    parent.name = "another name"
    await session.flush()


async def wait_in_vain(_session: Session) -> None:
    """Get no connection of the pool."""
    msg = "QueuePool limit of size 1 overflow 0 reached"
    raise PoolTimeoutError(msg)


# Each error that has an answer, with the answer. The code is that of the answer with the setting.
ANSWERS: dict[str, tuple[Any, ErrorAnswer]] = {
    "class": (OrderClosedError, ErrorAnswer(HTTPStatus.CONFLICT, CLOSED, CLOSED_CODE, None)),
    "raise": (OrderClosedError("Paid", code="paid"), ErrorAnswer(HTTPStatus.CONFLICT, "Paid", "paid", None)),
    "value": (OrderClosedError({"id": 7}), ErrorAnswer(HTTPStatus.CONFLICT, {"id": 7}, CLOSED_CODE, None)),
    "kwik": (EntityNotFoundError, ErrorAnswer(HTTPStatus.NOT_FOUND, "Entity not found", "entity_not_found", None)),
    "bad": (BadRequestError("No"), ErrorAnswer(HTTPStatus.BAD_REQUEST, "No", "bad_request", None)),
    "headers": (
        TooManyRequestsError(3),
        ErrorAnswer(HTTPStatus.TOO_MANY_REQUESTS, "Too many requests", "too_many_requests", {"Retry-After": "3"}),
    ),
    "none": (PlainError, ErrorAnswer(HTTPStatus.GONE, "Gone", None, None)),
    "http": (
        HTTPException(HTTPStatus.IM_A_TEAPOT, "Tea", {"X-Tea": "green"}),
        ErrorAnswer(HTTPStatus.IM_A_TEAPOT, "Tea", None, {"X-Tea": "green"}),
    ),
    "foreign-key": (
        violate_a_foreign_key,
        ErrorAnswer(HTTPStatus.CONFLICT, "The request conflicts with other data", "conflict", None),
    ),
    "stale": (
        change_a_row_that_is_gone,
        ErrorAnswer(HTTPStatus.CONFLICT, "The data has changed meanwhile, read it again", "data_changed", None),
    ),
    "pool": (
        wait_in_vain,
        ErrorAnswer(HTTPStatus.SERVICE_UNAVAILABLE, "The server is busy, try again later", "server_busy", RETRY_AFTER),
    ),
}


async def cause(error: Any, session: Session) -> None:  # noqa: ANN401 - an error, its class, or what fails with one
    """Raise the error, or let the function fail."""
    if not isinstance(error, (type, Exception)):
        await error(session)
    raise error


def application(settings: BaseKwikSettings, raised: list[BaseException], **update: object) -> FastAPI:
    """Return an application with a route that raises each of the errors, and notes what it raised."""
    router = APIRouter()

    @router.get("/errors/{name}")
    async def fail(name: str, session: Session) -> None:
        try:
            await cause(ANSWERS[name][0], session)
        except Exception as caught:
            raised.append(caught)
            raise

    return Kwik(settings=settings.model_copy(update={"API_V1_STR": "", **update}), api_router=router).app


@pytest.mark.usefixtures("kwik_schema")
@pytest.mark.parametrize("name", ANSWERS)
async def test_with_the_setting_an_answer_has_the_code(settings: BaseKwikSettings, name: str) -> None:
    """Beside the detail, if the error has one; and `answer_for` says the same of the error."""
    raised: list[BaseException] = []
    app = application(settings, raised, ERROR_CODES=True)
    answer = ANSWERS[name][1]

    async with running(app), KwikClient(app) as client:
        response = await client.get(f"/errors/{name}")

    assert response.status_code == answer.status_code
    assert response.json() == {"detail": answer.detail} | ({} if answer.code is None else {"code": answer.code})
    assert {name: response.headers.get(name) for name in answer.headers or {}} == (answer.headers or {})
    assert [answer_for(error) for error in raised] == [answer]


@pytest.mark.usefixtures("kwik_schema")
@pytest.mark.parametrize("name", ANSWERS)
async def test_without_the_setting_the_answer_is_that_of_2_8(settings: BaseKwikSettings, name: str) -> None:
    """An application that has not asked for the codes has none."""
    app = application(settings, [])

    async with running(app), KwikClient(app) as client:
        response = await client.get(f"/errors/{name}")

    assert response.json() == {"detail": ANSWERS[name][1].detail}


async def test_the_answer_when_the_database_is_not_there(
    settings: BaseKwikSettings, loguru_messages: list[str]
) -> None:
    """It is that of a pool without a free connection. `answer_for` logs nothing."""
    raised: list[BaseException] = []
    url = make_url(settings.SQLALCHEMY_DATABASE_URI).set(port=CLOSED_PORT).render_as_string(hide_password=False)
    app = application(settings, raised, SQLALCHEMY_DATABASE_URI=url, ERROR_CODES=True)

    async with running(app), KwikClient(app) as client:
        response = await client.get("/errors/stale")
    lines = len(loguru_messages)

    assert response.status_code == HTTPStatus.SERVICE_UNAVAILABLE
    assert response.json()["code"] == "server_busy"
    assert [answer_for(error) for error in raised] == [ANSWERS["pool"][1]]
    assert len(loguru_messages) == lines


@pytest.mark.usefixtures("kwik_schema")
async def test_an_error_that_nobody_answers_has_no_answer(settings: BaseKwikSettings) -> None:
    """Nor has a plain `ValueError`, which kwik 3 will not answer either."""
    raised: list[BaseException] = []
    app = application(settings, [])

    async with running(app), app.state.SessionLocal() as session:
        try:
            await violate_a_unique_constraint(session)
        except Exception as error:  # noqa: BLE001 - whichever it is
            raised.append(error)

    assert raised
    assert [answer_for(error) for error in (*raised, ValueError("no"), KeyError("no"), SystemExit())] == [None] * 4


async def test_a_code_that_is_no_text_is_not_sent(settings: BaseKwikSettings) -> None:
    """An application may have had an attribute of this name for something else."""
    router = APIRouter()

    @router.get("/numbered")
    async def fail() -> None:
        raise NumberedError

    app = Kwik(settings=settings.model_copy(update={"ERROR_CODES": True}), api_router=router).app
    async with running(app), KwikClient(app) as client:
        response = await client.get("/api/v1/numbered")

    assert response.json() == {"detail": "Gone"}
    assert answer_for(NumberedError()) == ErrorAnswer(HTTPStatus.GONE, "Gone", None, None)


async def test_an_application_without_kwik_has_no_codes() -> None:
    """It has the handler alone, and no settings."""
    app = FastAPI()
    app.add_exception_handler(KwikError, kwik_exception_handler)

    @app.get("/closed")
    async def fail() -> None:
        raise OrderClosedError

    async with KwikClient(app) as client:
        response = await client.get("/closed")

    assert (response.status_code, response.json()) == (HTTPStatus.CONFLICT, {"detail": CLOSED})


def test_the_reason_of_a_refusal_is_not_in_the_code() -> None:
    """Neither why a login failed, nor that a session was revoked and not only expired."""
    reasons = ("unknown", "password", "inactive", "changed", None)

    assert len({answer_for(AuthenticationFailedError(reason=reason)) for reason in reasons}) == 1
    revoked = answer_for(SessionRevokedError())
    assert revoked is not None
    assert revoked.code == "invalid_bearer_token"


@pytest.mark.parametrize("router_class", [APIRouter, AuthenticatedRouter, ApiKeyRouter])
def test_the_responses_of_a_route(router_class: type[APIRouter]) -> None:
    """One entry for each status, with an example for each error, and those of the route in place of the router's."""
    router = router_class(prefix="/api", responses=error_responses(EntityNotFoundError, DuplicatedEntityError))

    @router.get("/orders", responses=error_responses(OrderClosedError, StockTooLowError, PlainError))
    async def orders() -> None:
        """Return nothing."""

    app = FastAPI()
    app.include_router(router)

    document = app.openapi()
    responses = document["paths"]["/api/orders"]["get"]["responses"]

    # FastAPI adds the 422 of a request that does not match, for the header of an API key.
    assert set(responses) - {"422"} == {"200", "404", "409", "410"}
    conflict = responses["409"]
    assert conflict["description"] == f"`{CLOSED_CODE}`: {CLOSED}; `{LOW_CODE}`: Not enough in stock"
    content = conflict["content"]["application/json"]
    assert content["schema"] == {"$ref": "#/components/schemas/ErrorResponse"}
    assert content["examples"] == {
        CLOSED_CODE: {"value": {"detail": CLOSED, "code": CLOSED_CODE}},
        LOW_CODE: {"value": {"detail": "Not enough in stock", "code": LOW_CODE}},
    }
    assert responses["410"]["description"] == "Gone"
    assert responses["410"]["content"]["application/json"]["examples"] == {"PlainError": {"value": {"detail": "Gone"}}}
    for example in content["examples"].values():
        ErrorResponse.model_validate(example["value"])


async def test_the_handler_of_kwik_for_another_class() -> None:
    """An application may have registered it for an error that has the attributes and another base."""

    class OtherError(Exception):
        status_code = HTTPStatus.IM_A_TEAPOT
        detail = "Tea"
        headers = None

    response = await kwik_exception_handler(None, OtherError())  # type: ignore[arg-type] - as said

    assert (response.status_code, response.body) == (HTTPStatus.IM_A_TEAPOT, b'{"detail":"Tea"}')


def test_the_headers_of_an_answer_are_a_copy() -> None:
    """Whoever changes them does not change the error."""
    error = HTTPException(HTTPStatus.IM_A_TEAPOT, headers={"X-Tea": "green"})
    answer = answer_for(error)
    assert answer is not None
    assert answer.headers is not None

    answer.headers["X-Tea"] = "black"

    assert error.headers == {"X-Tea": "green"}


def test_a_code_that_is_no_text_is_not_in_the_document() -> None:
    """It is in no answer either."""

    class NumberedError(PlainError):
        code = Number.SEVEN

    assert error_responses(NumberedError)[410]["content"] == {
        "application/json": {"examples": {"NumberedError": {"value": {"detail": "Gone"}}}}
    }


@pytest.mark.parametrize("error", [OldError, KwikError])
def test_a_class_without_a_status_has_no_response(error: type[KwikError]) -> None:
    """What only `__init__` knows cannot be read from the class."""
    with pytest.raises(TypeError, match=f"{error.__name__} has no status_code"):
        error_responses(error)


async def test_a_failed_login_has_one_code(client: KwikClient, monkeypatch: pytest.MonkeyPatch) -> None:
    """Whether the account exists or not."""
    settings: BaseKwikSettings = client.app.state.settings
    monkeypatch.setattr(client.app.state, "settings", settings.model_copy(update={"ERROR_CODES": True}))
    names = (settings.FIRST_SUPERUSER, "nobody@example.com")

    answers = [
        (await client.post(ACCESS_TOKEN, data={"username": name, "password": WRONG_PASSWORD})).json() for name in names
    ]

    assert answers == [{"detail": "Incorrect credentials", "code": "authentication_failed"}] * 2


def test_the_handbook_has_every_code_of_kwik() -> None:
    """With the status of each, in the order of the codes."""
    rows = re.findall(r"^\| `(\w+)` \| `(\w+)`.* \| (\d+) \|$", HANDBOOK_PAGE.read_text("utf-8"), re.MULTILINE)
    errors = {
        name: value
        for name, value in vars(kwik.exceptions).items()
        if isinstance(value, type) and issubclass(value, KwikError) and value is not KwikError
    }

    assert rows == sorted(
        (error.code, name, str(int(error.status_code)))
        for name, error in errors.items()
        if error is not SessionRevokedError
    )
