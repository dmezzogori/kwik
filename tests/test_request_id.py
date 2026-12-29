"""The id of a request: in the log, in the answer, and in the answer to an error that nobody caught."""

from __future__ import annotations

import asyncio
import io
import logging
import os
import re
import subprocess
import sys
import traceback
from contextlib import contextmanager, suppress
from dataclasses import dataclass
from http import HTTPStatus
from typing import TYPE_CHECKING, Any

import httpx2
import pytest
from fastapi import APIRouter, BackgroundTasks, FastAPI, Request, WebSocket
from fastapi.responses import JSONResponse, PlainTextResponse, StreamingResponse
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
from opentelemetry.trace import SpanKind
from pydantic import ValidationError
from sqlalchemy.exc import TimeoutError as PoolTimeoutError
from sqlalchemy.ext.asyncio import async_sessionmaker
from starlette.requests import ClientDisconnect
from starlette.routing import Mount, Route
from starlette.websockets import WebSocketDisconnect

import kwik.logging
from kwik._request_id import _REPORTED_KEY
from kwik._routes import path_of_route
from kwik.applications import Kwik
from kwik.concurrency import run_blocking
from kwik.database import after_commit
from kwik.dependencies import Session  # noqa: TC001 - FastAPI reads the annotation
from kwik.exceptions import DuplicatedEntityError
from kwik.logging import (
    DEFAULT_FORMAT,
    RequestIdFilter,
    bind_request_id,
    configure_logging,
    current_request_id,
    logger,
)
from kwik.settings import BaseKwikSettings
from tests.support import converse, running

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator, Callable, Generator
    from pathlib import Path

    from starlette.middleware.base import RequestResponseEndpoint
    from starlette.responses import Response
    from starlette.types import ASGIApp, Message, Receive, Scope, Send

HEADER = "X-Request-ID"
OWN = "from-the-client.1"
LONGEST = "a" * 128
MADE = re.compile(r"[0-9a-f]{32}")
ORIGIN = "https://app.example.com"
PLAIN_500 = "Internal Server Error"
NO_HANDLER = -1

MALFORMED = {
    "a line end": "one\ntwo",
    "a line end behind it": "one\n",
    "a quote": 'one"two',
    "braces": "{message}",
    "a colour": "<red>",
    "too long": LONGEST + "a",
    "nothing": "",
    "a space": "one two",
    "a digit of another script": "\u0663",
}


@dataclass
class Line:
    """A line of the log."""

    request_id: str | None
    level: str
    text: str


@pytest.fixture
def lines() -> Generator[list[Line], None, None]:
    """Collect the lines of the log with their ids."""
    collected: list[Line] = []

    def sink(message: Any) -> None:  # noqa: ANN401 - `loguru.Message` is there for type checkers alone
        record = message.record
        collected.append(Line(record["extra"].get("request_id"), record["level"].name, record["message"]))

    handler = logger.add(sink, level="DEBUG")
    yield collected
    logger.remove(handler)


# --- the log --------------------------------------------------------------------------------------------------------


@contextmanager
def handler_of_kwik(**options: Any) -> Generator[io.StringIO, None, None]:  # noqa: ANN401 - as `configure_logging`
    """Give what the handler of `configure_logging` writes, beside the one of the suite, which stays."""
    written = io.StringIO()
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(sys, "stderr", written)
        patch.setattr(kwik.logging, "_handler_id", NO_HANDLER)
        configure_logging(colorize=False, **options)
        yield written
        logger.remove(kwik.logging._handler_id)


@pytest.fixture
def as_before() -> Generator[Callable[[], str], None, None]:
    """Give what a handler has written that has the format as a text, as the one of kwik had it."""
    written = io.StringIO()
    handler = logger.add(written, format=DEFAULT_FORMAT, level="DEBUG", colorize=False, backtrace=True, diagnose=False)
    yield written.getvalue
    logger.remove(handler)


def log_an_error(message: str) -> None:
    """Log a message with a traceback."""
    logger.opt(exception=LookupError(message)).error("{}", message)


TEXTS = ["a fact", "with {braces}, {extra[request_id]} and <red>colours</red>"]


@pytest.mark.parametrize("log", [lambda text: logger.info("{}", text), log_an_error])
@pytest.mark.parametrize("text", TEXTS)
def test_a_line_outside_a_request_is_what_it_was(
    as_before: Callable[[], str], text: str, log: Callable[[str], None]
) -> None:
    """Character for character, with and without a traceback."""
    with handler_of_kwik() as written:
        log(text)

    assert text in written.getvalue()
    assert written.getvalue() == as_before()


@pytest.mark.parametrize("log", [lambda text: logger.info("{}", text), log_an_error])
@pytest.mark.parametrize("text", TEXTS)
def test_a_line_of_a_request_has_the_id_before_the_message(
    as_before: Callable[[], str], text: str, log: Callable[[str], None]
) -> None:
    """And is otherwise the same."""
    with handler_of_kwik() as written, bind_request_id(OWN):
        log(text)

    assert written.getvalue() == as_before().replace(f" | {text}", f" | {OWN} | {text}", 1)


def test_an_id_that_an_application_binds_by_itself_changes_no_line(as_before: Callable[[], str]) -> None:
    """Applications have done so before kwik had ids, and have a format of their own for it."""
    with handler_of_kwik() as written, logger.contextualize(request_id=OWN):
        logger.info("a fact")

    assert written.getvalue() == as_before() != ""


@pytest.mark.parametrize(
    ("format_string", "inside", "outside"),
    [
        ("{extra[request_id]} {message}", "abc a fact\n", "- a fact\n"),
        ("{extra[request_id]:>5}|{extra[request_id]!s:<4}|{message}", "  abc|abc |a fact\n", "    -|-   |a fact\n"),
        ("{level} {message}", "INFO a fact\n", "INFO a fact\n"),
    ],
)
def test_a_format_of_ones_own(format_string: str, inside: str, outside: str) -> None:
    """It may ask for the id, also for the lines that have none, which loguru would lose otherwise."""
    with handler_of_kwik(format_string=format_string) as written:
        logger.info("a fact")
        with bind_request_id("abc"):
            logger.info("a fact")
    assert written.getvalue() == outside + inside


def test_a_format_of_ones_own_has_the_traceback() -> None:
    """As with every format that is a text."""
    with handler_of_kwik(format_string="{extra[request_id]} {message}") as written:
        log_an_error("the reason")

    line, *_, last = written.getvalue().splitlines()
    assert (line, last) == ("- the reason", "LookupError: the reason")


APPLICATION_WITH_A_PATCHER = """
import sys
from loguru import logger

logger.configure(patcher=lambda record: record["extra"].update(place="here"))
logger.add(sys.stdout, format="{extra}", colorize=False)
from kwik.logging import bind_request_id
logger.info("outside")
with bind_request_id("abc"):
    logger.info("inside")
"""


def test_the_handlers_and_the_patcher_of_the_application_stay(tmp_path: Path) -> None:
    """A handler of its own has the id too, as `extra["request_id"]`."""
    result = subprocess.run(  # noqa: S603 - this interpreter, and a script of this module
        [sys.executable, "-c", APPLICATION_WITH_A_PATCHER],
        capture_output=True,
        text=True,
        check=True,
        env=os.environ,
        cwd=tmp_path,
    )
    assert result.stdout.splitlines() == ["{'place': 'here'}", "{'request_id': 'abc', 'place': 'here'}"]


def test_the_filter_for_a_handler_of_the_standard_library() -> None:
    """Its format can name the id, inside a request and outside."""
    written = io.StringIO()
    handler = logging.StreamHandler(written)
    handler.addFilter(RequestIdFilter())
    handler.setFormatter(logging.Formatter("%(request_id)s %(message)s"))
    library = logging.getLogger("kwik-test-library")
    library.addHandler(handler)

    library.warning("outside")
    with bind_request_id(OWN):
        library.warning("inside")
    library.removeHandler(handler)

    assert written.getvalue().splitlines() == ["- outside", f"{OWN} inside"]


# --- bind_request_id ------------------------------------------------------------------------------------------------


@pytest.mark.parametrize("value", [OWN, LONGEST, "a", "A_b-9."])
def test_a_given_id_is_bound(value: str) -> None:
    """A task goes on with the id of the request that has started it."""
    with bind_request_id(value) as bound:
        assert bound == current_request_id() == value
    assert current_request_id() is None


@pytest.mark.parametrize("value", [None, *MALFORMED.values()], ids=["none", *MALFORMED])
def test_without_a_well_formed_id_there_is_a_new_one(value: str | None) -> None:
    """What a client has sent may have come this far."""
    with bind_request_id(value) as first, bind_request_id(value) as second:
        assert MADE.fullmatch(first)
        assert MADE.fullmatch(second)
        assert first != second


async def test_the_id_goes_along_into_threads_and_tasks() -> None:
    """Both begin with the context of whoever has started them, and a task keeps it when the request is over."""
    over = asyncio.Event()

    async def later() -> str | None:
        await over.wait()
        return current_request_id()

    with bind_request_id(OWN):
        assert await run_blocking(current_request_id) == OWN
        task = asyncio.create_task(later())
    over.set()
    assert await task == OWN
    assert current_request_id() is None


def fail_with_an_id(request_id: str) -> None:
    """Log a line and fail, with an id."""
    with bind_request_id(request_id):
        logger.info("inside")
        raise LookupError


def test_ids_can_be_nested(lines: list[Line]) -> None:
    """The one around comes back, also after an error."""
    with bind_request_id("outer"):
        with pytest.raises(LookupError):
            fail_with_an_id("inner")
        logger.info("outside")
        assert current_request_id() == "outer"
    assert [(line.text, line.request_id) for line in lines] == [("inside", "inner"), ("outside", "outer")]


# --- the application ------------------------------------------------------------------------------------------------


def errors(lines: list[Line]) -> list[Line]:
    """Return the lines about an error that nobody caught."""
    return [line for line in lines if line.level == "ERROR"]


SHARED = LookupError("an error that is made once")

router = APIRouter()


@router.get("/id")
async def get_id(request: Request) -> list[str | None]:
    """Return the id as an endpoint finds it."""
    logger.info("in the endpoint")
    return [current_request_id(), request.state.request_id]


@router.get("/sync-id")
def get_id_in_a_thread() -> str | None:
    """Return the id as a sync endpoint finds it."""
    return current_request_id()


@router.get("/stream")
async def stream() -> StreamingResponse:
    """Send the id from within a stream."""

    async def body() -> AsyncGenerator[str, None]:
        yield f"{current_request_id()}"

    return StreamingResponse(body())


@router.get("/background")
async def background(tasks: BackgroundTasks) -> None:
    """Log a line after the answer."""
    tasks.add_task(logger.info, "after the answer")


@router.get("/after-commit")
async def commit(session: Session) -> None:
    """Log a line after the commit."""
    after_commit(session, logger.info, "after the commit")


@router.get("/two/{seconds}")
async def wait(seconds: float) -> str | None:
    """Return the id after another request has begun."""
    await asyncio.sleep(seconds)
    return current_request_id()


@router.get("/own-header")
async def own_header() -> JSONResponse:
    """Set the header of the id too."""
    return JSONResponse(None, headers={HEADER.lower(): "of-the-route"})


@router.get("/boom/{number}")
async def boom(number: int) -> None:
    """Fail."""
    msg = f"the reason {number}"
    raise RuntimeError(msg)


@router.get("/shared")
async def shared() -> None:
    """Fail with an object that other requests fail with too."""
    raise SHARED


@router.get("/group/{kinds}")
async def group(kinds: int) -> None:
    """Fail with a group of errors of one class or two."""
    inner = ExceptionGroup("inner", [KeyError("a"), KeyError("b")])
    msg = "outer"
    raise ExceptionGroup(msg, [inner, KeyError("c")] if kinds == 1 else [inner, IndexError("c")])


@router.get("/late")
async def late() -> StreamingResponse:
    """Fail when the answer has begun."""

    async def body() -> AsyncGenerator[str, None]:
        yield "a part"
        msg = "in the stream"
        raise RuntimeError(msg)

    return StreamingResponse(body())


@router.get("/conflict")
async def conflict() -> None:
    """Fail with an error that kwik answers."""
    raise DuplicatedEntityError


@router.get("/busy")
async def busy() -> None:
    """Fail with an error of the database that kwik answers."""
    msg = "no connection"
    raise PoolTimeoutError(msg)


@router.websocket("/socket")
async def socket(websocket: WebSocket, fails: str = "") -> None:
    """Accept, say the id, and fail before that or after it if asked to."""
    if fails == "before":
        raise RuntimeError(fails)
    await websocket.accept(headers=[(b"x-own", b"1")])
    await websocket.send_text(f"{current_request_id()}")
    if fails == "after":
        raise RuntimeError(fails)
    await websocket.close()


@router.websocket("/waiting")
async def wait_for_a_text(websocket: WebSocket) -> None:
    """Accept, and wait for a text."""
    await websocket.accept()
    await websocket.receive_text()


@router.websocket("/refusal")
async def refuse(websocket: WebSocket) -> None:
    """Answer in the place of accepting."""
    await websocket.send_denial_response(PlainTextResponse("no", HTTPStatus.FORBIDDEN))


def build(settings: BaseKwikSettings, api_router: APIRouter = router, **changes: object) -> FastAPI:
    """Return an application with ids, which needs no database unless a test runs its lifespan."""
    given = {"REQUEST_ID_HEADER": HEADER, "BACKEND_CORS_ORIGINS": [ORIGIN]} | changes
    app = Kwik(settings=BaseKwikSettings.model_validate(settings.model_dump() | given), api_router=api_router).app
    app.state.SessionLocal = async_sessionmaker()
    return app


async def get(
    app: ASGIApp, path: str, headers: dict[str, str] | list[tuple[str, str]] | None = None, *, method: str = "GET"
) -> httpx2.Response:
    """Send a request, and take the answer to an error as a client gets it."""
    transport = httpx2.ASGITransport(app=app, raise_app_exceptions=False)
    async with httpx2.AsyncClient(transport=transport, base_url="http://app/api/v1") as client:
        return await client.request(method, path, headers=headers)


async def notes_of(app: ASGIApp, path: str, request_id: str) -> list[str]:
    """Return the notes of the error that a request with an id gives the server."""
    transport = httpx2.ASGITransport(app=app)
    async with httpx2.AsyncClient(transport=transport, base_url="http://app/api/v1") as client:
        with pytest.raises(Exception) as caught:  # noqa: PT011 - each test has an error of its own
            await client.get(path, headers={HEADER: request_id})
    printed = "".join(traceback.format_exception(caught.value))
    return [line for line in printed.splitlines() if line.startswith("request id: ")]


async def test_a_request_gets_an_id(settings: BaseKwikSettings, lines: list[Line]) -> None:
    """The same one in the log, in the state, in the context and in the answer."""
    response = await get(build(settings), "/id")

    (request_id,) = response.headers.get_list(HEADER)
    assert MADE.fullmatch(request_id)
    assert response.json() == [request_id, request_id]
    assert [line.request_id for line in lines if line.text == "in the endpoint"] == [request_id]
    assert current_request_id() is None


@pytest.mark.parametrize("value", [OWN, LONGEST])
async def test_the_id_of_a_client_is_taken(settings: BaseKwikSettings, value: str) -> None:
    """Of a proxy too, whose log has it then."""
    response = await get(build(settings), "/id", {HEADER.lower(): value})
    assert response.json() == [value, value]
    assert response.headers.get_list(HEADER) == [value]


@pytest.mark.parametrize("value", MALFORMED.values(), ids=MALFORMED)
async def test_a_malformed_id_goes_nowhere(settings: BaseKwikSettings, lines: list[Line], value: str) -> None:
    """There is a new one in its place. Sent below the client, which refuses some of them."""
    answered: list[Message] = []

    async def send(message: Message) -> None:
        answered.append(message)

    async def receive() -> Message:
        return {"type": "http.request", "body": b"", "more_body": False}

    scope: Scope = {
        "type": "http",
        "http_version": "1.1",
        "method": "GET",
        "scheme": "http",
        "path": "/api/v1/id",
        "root_path": "",
        "query_string": b"",
        "headers": [(HEADER.lower().encode(), value.encode())],
        "client": ("127.0.0.1", 1),
        "server": ("app", 80),
    }
    await build(settings)(scope, receive, send)

    (sent,) = [each for name, each in answered[0]["headers"] if name == HEADER.lower().encode()]
    assert MADE.fullmatch(sent.decode())
    assert {line.request_id for line in lines if line.text == "in the endpoint"} == {sent.decode()}


async def test_two_ids_in_one_request_are_none(settings: BaseKwikSettings) -> None:
    """Nobody knows which one is meant."""
    response = await get(build(settings), "/id", [(HEADER, "one"), (HEADER, "two")])
    (request_id,) = response.headers.get_list(HEADER)
    assert MADE.fullmatch(request_id)


@pytest.mark.parametrize(("settled", "taken"), [(OWN, True), ("not well formed", False), (1, False)])
async def test_an_id_that_is_in_the_state_already_is_taken(
    settings: BaseKwikSettings, settled: object, *, taken: bool
) -> None:
    """As that of a hook which runs before kwik: it goes before the header, if it is an id."""
    app = build(settings)

    async def around(scope: Scope, receive: Receive, send: Send) -> None:
        await app(scope | {"state": {"request_id": settled}}, receive, send)

    response = await get(around, "/id", {HEADER: "of-the-client"})
    assert response.json() == [OWN if taken else "of-the-client"] * 2


@pytest.mark.parametrize("path", ["/sync-id", "/stream", "/two/0"])
async def test_the_id_is_wherever_the_request_goes(settings: BaseKwikSettings, path: str) -> None:
    """In a thread and in the body of a stream too."""
    assert OWN in (await get(build(settings), path, {HEADER: OWN})).text


@pytest.mark.parametrize(("path", "text"), [("/background", "after the answer"), ("/after-commit", "after the commit")])
async def test_the_id_is_there_until_the_end(
    settings: BaseKwikSettings, lines: list[Line], path: str, text: str
) -> None:
    """In what runs after the endpoint."""
    app = build(settings)
    async with running(app):
        response = await get(app, path, {HEADER: OWN})
    assert response.status_code == HTTPStatus.OK
    assert [line.request_id for line in lines if line.text == text] == [OWN]


async def test_requests_at_the_same_time_have_each_their_own(settings: BaseKwikSettings) -> None:
    """The first one ends after the second has begun."""
    app = build(settings)
    first, second = await asyncio.gather(
        get(app, "/two/0.05", {HEADER: "first"}), get(app, "/two/0", {HEADER: "second"})
    )
    assert (first.json(), second.json()) == ("first", "second")


async def test_the_answer_has_the_header_once(settings: BaseKwikSettings) -> None:
    """Whatever a route has put there."""
    assert (await get(build(settings), "/own-header", {HEADER: OWN})).headers.get_list(HEADER) == [OWN]


async def test_a_websocket_has_an_id_too(settings: BaseKwikSettings) -> None:
    """For as long as it is open, and the client gets it when it is accepted."""
    accepted, said, *_ = await converse(build(settings), "/api/v1/socket", headers={HEADER.lower(): OWN})
    assert list(accepted["headers"]) == [(b"x-own", b"1"), (HEADER.lower().encode(), OWN.encode())]
    assert said["text"] == OWN


async def test_a_websocket_that_is_refused_with_an_answer(settings: BaseKwikSettings) -> None:
    """The answer has the header, as every other one."""
    app = build(settings)

    async def around(scope: Scope, receive: Receive, send: Send) -> None:
        await app(scope | {"extensions": {"websocket.http.response": {}}}, receive, send)

    start, *_ = await converse(around, "/api/v1/refusal", headers={HEADER.lower(): OWN})
    assert start["status"] == HTTPStatus.FORBIDDEN
    assert (HEADER.lower().encode(), OWN.encode()) in start["headers"]


@pytest.mark.parametrize("fails", ["before", "after"])
async def test_an_error_on_a_websocket(settings: BaseKwikSettings, lines: list[Line], fails: str) -> None:
    """It has a line and a note, and goes on to the server."""
    with pytest.raises(RuntimeError) as caught:
        await converse(build(settings), "/api/v1/socket", query=f"fails={fails}", headers={HEADER.lower(): OWN})
    assert errors(lines) == [Line(OWN, "ERROR", "Unhandled RuntimeError in WebSocket /api/v1/socket")]
    assert caught.value.__notes__ == [f"request id: {OWN}"]


async def test_a_middleware_of_the_application_is_outside(settings: BaseKwikSettings, lines: list[Line]) -> None:
    """Its lines have no id, but it finds the id in the state when the request is done."""
    app = build(settings)
    found: list[str] = []

    @app.middleware("http")
    async def around(request: Request, call_next: RequestResponseEndpoint) -> Response:
        logger.info("in the middleware")
        response = await call_next(request)
        found.append(request.state.request_id)
        return response

    await get(app, "/id", {HEADER: OWN})
    assert [line.request_id for line in lines if line.text == "in the middleware"] == [None]
    assert found == [OWN]


# --- an error that nobody caught --------------------------------------------------------------------------------------


async def test_an_unhandled_error(settings: BaseKwikSettings, lines: list[Line]) -> None:
    """The client gets the id, also on another origin, and the log one line with the template of the route."""
    response = await get(build(settings), "/boom/7", {HEADER: OWN, "Origin": ORIGIN})

    assert response.status_code == HTTPStatus.INTERNAL_SERVER_ERROR
    assert response.json() == {"detail": PLAIN_500, "request_id": OWN}
    assert response.headers.get_list(HEADER) == [OWN]
    assert response.headers["access-control-allow-origin"] == ORIGIN
    assert HEADER.lower() in response.headers["access-control-expose-headers"].lower().split(", ")
    assert errors(lines) == [Line(OWN, "ERROR", "Unhandled RuntimeError in GET /api/v1/boom/{number}")]


async def test_the_traceback_ends_with_the_id(settings: BaseKwikSettings) -> None:
    """The server logs it, and knows no id."""
    assert await notes_of(build(settings), "/boom/7", OWN) == [f"request id: {OWN}"]


async def test_an_application_without_origins(settings: BaseKwikSettings) -> None:
    """There is no CORS then."""
    response = await get(build(settings, BACKEND_CORS_ORIGINS=[]), "/boom/7", {"Origin": ORIGIN})
    assert response.json() == {"detail": PLAIN_500, "request_id": response.headers[HEADER]}
    assert "access-control-allow-origin" not in response.headers


async def test_one_error_that_several_requests_raise(settings: BaseKwikSettings, lines: list[Line]) -> None:
    """Each request has its line, and each traceback the id of its own request and no other, also of a repeated one."""
    app = build(settings)
    ids = ["first", "second", "third", "third"]
    assert [await notes_of(app, "/shared", each) for each in ids] == [[f"request id: {each}"] for each in ids]
    assert [line.request_id for line in errors(lines)] == ids


@pytest.mark.parametrize(("kinds", "named"), [(1, "KeyError"), (2, "ExceptionGroup")])
async def test_a_group_of_errors(settings: BaseKwikSettings, lines: list[Line], kinds: int, named: str) -> None:
    """A group with errors of one class is named after them."""
    await get(build(settings), f"/group/{kinds}")
    assert [line.text for line in errors(lines)] == [f"Unhandled {named} in GET /api/v1/group/{{kinds}}"]


async def test_an_error_after_the_answer_has_begun(settings: BaseKwikSettings, lines: list[Line]) -> None:
    """The client has a part of the answer and the header, and the log the line."""
    # Without compression, since httpx2 refuses a compressed answer that is not whole.
    response = await get(build(settings), "/late", {HEADER: OWN, "Accept-Encoding": "identity"})
    assert (response.status_code, response.text) == (HTTPStatus.OK, "a part")
    assert response.headers.get_list(HEADER) == [OWN]
    assert errors(lines) == [Line(OWN, "ERROR", "Unhandled RuntimeError in GET /api/v1/late")]


@pytest.mark.parametrize(
    ("path", "status"), [("/conflict", HTTPStatus.CONFLICT), ("/busy", HTTPStatus.SERVICE_UNAVAILABLE)]
)
async def test_an_error_that_has_an_answer(
    settings: BaseKwikSettings, lines: list[Line], path: str, status: HTTPStatus
) -> None:
    """It has the header as every answer, and is not unhandled."""
    response = await get(build(settings), path, {HEADER: OWN})
    assert response.status_code == status
    assert response.headers.get_list(HEADER) == [OWN]
    assert not [line for line in lines if line.text.startswith("Unhandled")]


@dataclass(frozen=True)
class FrozenError(Exception):
    """An error whose attributes cannot be set."""

    reason: str


class Broken:
    """A middleware that fails before the application has the request, or when it has answered."""

    def __init__(self, app: ASGIApp, *, before: bool, error: Exception | None = None) -> None:
        """Wrap `app`."""
        self.app = app
        self.before = before
        self.error = error or KeyError("in a middleware")

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:  # noqa: ARG002
        """Fail, or hold the answer back and fail then."""
        if not self.before:
            await self.app(scope, receive, self.lose)
        raise self.error

    async def lose(self, message: Message) -> None:
        """Send nothing."""


async def test_an_error_in_a_middleware_of_the_application(settings: BaseKwikSettings, lines: list[Line]) -> None:
    """No request has an id there, so the error gets one."""
    app = build(settings)
    app.add_middleware(Broken, before=True)

    response = await get(app, "/id", {"Origin": ORIGIN})

    request_id = response.headers[HEADER]
    assert MADE.fullmatch(request_id)
    assert response.json() == {"detail": PLAIN_500, "request_id": request_id}
    assert response.headers["access-control-allow-origin"] == ORIGIN
    assert errors(lines) == [Line(request_id, "ERROR", "Unhandled KeyError in GET -")]


async def test_an_error_in_a_middleware_after_the_answer(settings: BaseKwikSettings, lines: list[Line]) -> None:
    """The request has had an id, which the error gets, whether the application itself has failed too or not."""
    app = build(settings)
    app.add_middleware(Broken, before=False)

    response = await get(app, "/id", {HEADER: OWN})

    assert response.json() == {"detail": PLAIN_500, "request_id": OWN}
    assert errors(lines) == [Line(OWN, "ERROR", "Unhandled KeyError in GET /api/v1/id")]


class Replacing:
    """A middleware that drops the error of the application and raises one of its own, often at the same address."""

    def __init__(self, app: ASGIApp) -> None:
        """Wrap `app`."""
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        """Fail in the place of the application."""
        with suppress(RuntimeError):
            await self.app(scope, receive, send)
        msg = "another one"
        raise RuntimeError(msg)


@router.get("/disconnect")
async def meet_nobody() -> None:
    """Fail as `await request.body()` does when the client leaves meanwhile."""
    raise ClientDisconnect


async def test_a_client_that_leaves_is_no_error_of_the_application(
    settings: BaseKwikSettings, lines: list[Line]
) -> None:
    """Anybody can leave at any time. The line is there, for whoever looks for the id of the traceback."""
    app = build(settings)
    await get(app, "/disconnect", {HEADER: OWN})
    # Its route waits for a text, and does not expect the end.
    with pytest.raises(WebSocketDisconnect):
        await converse(app, "/api/v1/waiting", headers={HEADER.lower(): OWN})
    assert not errors(lines)
    assert [line for line in lines if line.text.startswith("Unhandled")] == [
        Line(OWN, "INFO", "Unhandled ClientDisconnect in GET /api/v1/disconnect"),
        Line(OWN, "INFO", "Unhandled WebSocketDisconnect in WebSocket /api/v1/waiting"),
    ]


class OddNotesError(Exception):
    """An error whose notes are no list."""

    __notes__ = 7


class NoNotesError(Exception):
    """An error that takes no note."""

    @property
    def __notes__(self) -> list[str]:
        """Give none, and let nobody set them."""
        return []


@pytest.mark.parametrize("error", [OddNotesError, NoNotesError])
async def test_an_error_with_odd_notes(settings: BaseKwikSettings, lines: list[Line], error: type[Exception]) -> None:
    """The client and the log hear of the error, and not of one about its notes, once."""
    failing = APIRouter()

    @failing.get("/odd")
    async def fail() -> None:
        raise error

    response = await get(build(settings, failing), "/odd", {HEADER: OWN})
    assert response.json() == {"detail": PLAIN_500, "request_id": OWN}
    assert [line.text for line in errors(lines)] == [f"Unhandled {error.__name__} in GET /api/v1/odd"]


async def test_an_error_whose_route_cannot_be_named(
    settings: BaseKwikSettings, lines: list[Line], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Whatever goes wrong with that, the line is there."""
    monkeypatch.setattr("kwik._routes.path_of_route", lambda _: 1 / 0)
    response = await get(build(settings), "/boom/7", {HEADER: OWN})
    assert response.json() == {"detail": PLAIN_500, "request_id": OWN}
    assert errors(lines) == [Line(OWN, "ERROR", "Unhandled RuntimeError in GET -")]


async def test_two_errors_in_one_request(settings: BaseKwikSettings, lines: list[Line]) -> None:
    """Each has a line, and both have the id."""
    app = build(settings)
    app.add_middleware(Replacing)
    response = await get(app, "/boom/7", {HEADER: OWN})
    assert response.json() == {"detail": PLAIN_500, "request_id": OWN}
    assert errors(lines) == [Line(OWN, "ERROR", "Unhandled RuntimeError in GET /api/v1/boom/{number}")] * 2


async def test_an_error_at_the_address_of_an_earlier_one(settings: BaseKwikSettings, lines: list[Line]) -> None:
    """The state has only the address, so that no error is kept, and Python gives it again."""
    app = build(settings)
    SHARED.__notes__ = []

    async def around(scope: Scope, receive: Receive, send: Send) -> None:
        await app(scope | {"state": {_REPORTED_KEY: (id(SHARED), True)}}, receive, send)

    await get(around, "/shared")
    assert len(errors(lines)) == 1


async def test_an_error_that_takes_no_attribute(settings: BaseKwikSettings, lines: list[Line]) -> None:
    """The server sees the error that was raised, and not one about the note."""
    app = build(settings)
    app.add_middleware(Broken, before=False, error=FrozenError("frozen"))
    assert await notes_of(app, "/id", OWN) == [f"request id: {OWN}"]
    assert [line.text for line in errors(lines)] == ["Unhandled FrozenError in GET /api/v1/id"]


async def test_a_preflight_that_fails_is_no_success(settings: BaseKwikSettings) -> None:
    """The answer to an error must not be taken for the one of CORS."""
    app = build(settings)
    app.add_middleware(Broken, before=True)
    preflight = {"Origin": ORIGIN, "Access-Control-Request-Method": "GET"}
    response = await get(app, "/id", preflight, method="OPTIONS")
    assert response.status_code == HTTPStatus.INTERNAL_SERVER_ERROR


@pytest.mark.parametrize("method", ["get", "G" * 100, "A'B"])
async def test_a_method_that_nobody_knows_is_not_logged(
    settings: BaseKwikSettings, lines: list[Line], method: str
) -> None:
    """The client chooses it, and h11 lets nearly everything through."""
    app = build(settings)
    app.add_middleware(Broken, before=True)
    transport = httpx2.ASGITransport(app=app, raise_app_exceptions=False)

    async def around(scope: Scope, receive: Receive, send: Send) -> None:
        await app(scope | {"method": method}, receive, send)

    transport.app = around
    async with httpx2.AsyncClient(transport=transport, base_url="http://app/api/v1") as client:
        await client.get("/id")
    assert [line.text for line in errors(lines)] == ["Unhandled KeyError in - -"]


@pytest.mark.parametrize("registered", [Exception, HTTPStatus.INTERNAL_SERVER_ERROR.value])
async def test_a_handler_of_the_application_answers(
    settings: BaseKwikSettings, lines: list[Line], registered: int | type[Exception]
) -> None:
    """As before the setting, and it finds the id in the state."""
    app = build(settings)

    @app.exception_handler(registered)
    async def own(request: Request, exc: Exception) -> PlainTextResponse:
        return PlainTextResponse(f"{type(exc).__name__} {request.state.request_id}", HTTPStatus.BAD_GATEWAY)

    response = await get(app, "/boom/7", {HEADER: OWN})
    assert (response.status_code, response.text) == (HTTPStatus.BAD_GATEWAY, f"RuntimeError {OWN}")
    assert len(errors(lines)) == 1


async def test_the_page_for_debugging_stays(settings: BaseKwikSettings, lines: list[Line]) -> None:
    """It says more than the JSON, to whoever may see it."""
    response = await get(build(settings, DEBUG=True), "/boom/7", {HEADER: OWN})
    assert "the reason 7" in response.text
    assert len(errors(lines)) == 1


async def test_telemetry_has_the_class_of_the_error(settings: BaseKwikSettings) -> None:
    """The JSON goes out when the error has passed the telemetry of FastAPI, which would take the status otherwise."""
    exporter = InMemorySpanExporter()
    provider = TracerProvider()
    provider.add_span_processor(SimpleSpanProcessor(exporter))
    given = BaseKwikSettings.model_validate(settings.model_dump() | {"REQUEST_ID_HEADER": HEADER})
    app = Kwik(settings=given, api_router=router, telemetry={"tracer_provider": provider}).app
    app.state.SessionLocal = async_sessionmaker()

    await get(app, "/boom/7")

    (span,) = [span for span in exporter.get_finished_spans() if span.kind is SpanKind.SERVER]
    assert span.attributes["error.type"] == "RuntimeError"


@pytest.mark.parametrize("inner", [{}, {"REQUEST_ID_HEADER": None}])
async def test_an_application_inside_another_one(
    settings: BaseKwikSettings, lines: list[Line], inner: dict[str, object]
) -> None:
    """One id, one line for an error and one answer, which is that of the inner one."""
    app = build(settings, APIRouter())
    app.mount("/api/v1/inside", build(settings, **inner))

    assert (await get(app, "/inside/api/v1/id", {HEADER: OWN})).headers.get_list(HEADER) == [OWN]
    lines.clear()
    response = await get(app, "/inside/api/v1/boom/7", {HEADER: OWN, "Origin": ORIGIN})

    assert response.headers.get_list(HEADER) == [OWN]
    assert response.headers.get_list("access-control-allow-origin") == [ORIGIN]
    assert response.text == PLAIN_500 if inner else response.json() == {"detail": PLAIN_500, "request_id": OWN}
    assert errors(lines) == [Line(OWN, "ERROR", "Unhandled RuntimeError in GET /api/v1/boom/{number}")]
    assert await notes_of(app, "/inside/api/v1/boom/7", OWN) == [f"request id: {OWN}"]


async def test_the_setting_of_cors_stays_as_it_is(settings: BaseKwikSettings) -> None:
    """The header is exposed besides what the setting names, and once."""
    named = BaseKwikSettings.model_validate(
        settings.model_dump() | {"REQUEST_ID_HEADER": HEADER, "BACKEND_CORS_ORIGINS": [ORIGIN]}
    )
    exposed = list(named.BACKEND_CORS_EXPOSE_HEADERS)

    app = Kwik(settings=named, api_router=router).app
    app.state.SessionLocal = async_sessionmaker()
    response = await get(app, "/id", {"Origin": ORIGIN})

    assert response.headers["access-control-expose-headers"].split(", ") == [*exposed, HEADER]
    assert exposed == named.BACKEND_CORS_EXPOSE_HEADERS


async def test_a_header_that_is_exposed_already(settings: BaseKwikSettings) -> None:
    """In whatever case."""
    app = build(settings, BACKEND_CORS_EXPOSE_HEADERS=["x-request-id"])
    response = await get(app, "/id", {"Origin": ORIGIN})
    assert response.headers["access-control-expose-headers"] == "x-request-id"


# --- without the setting ----------------------------------------------------------------------------------------------


@pytest.mark.parametrize("value", [None, "", "off", "OFF"])
async def test_without_the_setting_there_is_nothing(
    settings: BaseKwikSettings, lines: list[Line], value: str | None
) -> None:
    """The answers and the log are those of before, and so are the middlewares and the handlers."""
    app = build(settings, REQUEST_ID_HEADER=value)

    failed = await get(app, "/boom/7", {HEADER: OWN, "Origin": ORIGIN})
    assert (failed.status_code, failed.text) == (HTTPStatus.INTERNAL_SERVER_ERROR, PLAIN_500)
    assert HEADER not in failed.headers
    assert HEADER not in (await get(app, "/two/0", {HEADER: OWN})).headers
    assert not errors(lines)
    assert Exception not in app.exception_handlers
    assert not [each for each in app.user_middleware if each.cls.__module__ == "kwik._request_id"]


@pytest.mark.parametrize("name", ["X Request", "X-Request-ID\n", "X_Request", "X-Request:", "\u00dc"])
def test_a_name_that_is_no_header(name: str) -> None:
    """The start says so, and not the first request."""
    with pytest.raises(ValidationError, match="REQUEST_ID_HEADER"):
        BaseKwikSettings(REQUEST_ID_HEADER=name)


@pytest.mark.parametrize(("value", "taken"), [("Trace", "Trace"), ("Off", None), ("", None)])
def test_the_setting_in_the_environment(monkeypatch: pytest.MonkeyPatch, value: str, taken: str | None) -> None:
    """An empty variable is none, and `off` will turn it off where it is on by default."""
    monkeypatch.setenv("KWIK_REQUEST_ID_HEADER", value)
    assert taken == BaseKwikSettings().REQUEST_ID_HEADER


# --- the template of the route ----------------------------------------------------------------------------------------


async def test_the_template_has_the_prefixes_around_the_route() -> None:
    """Also of a router that is included twice, and of routes in a mount."""
    found: list[str | None] = []

    async def note(scope: Scope, receive: Receive, send: Send) -> None:
        await app(scope, receive, send)
        found.append(path_of_route(scope))

    async def plain(_: Request) -> PlainTextResponse:
        return PlainTextResponse("")

    app = FastAPI()
    things = APIRouter(prefix="/things")

    @things.get("/{number}")
    async def thing(number: int) -> int:
        return number

    @things.websocket("/socket")
    async def socket(websocket: WebSocket) -> None:
        await websocket.close()

    things.add_route("/starlette/one", plain)
    for prefix in ("/a", "/b", "/{owner}/c"):
        app.include_router(things, prefix=prefix)
    app.include_router(things)
    app.routes.append(Mount("/mounted", routes=[Route("/files/{name:path}", plain)]))
    other = FastAPI()
    other.include_router(things, prefix="/a")
    app.mount("/other", other)
    app.add_route("/plain", plain)

    paths = {
        "/a/things/1": "/a/things/{number}",
        "/b/things/1": "/b/things/{number}",
        "/me/c/things/1": "/{owner}/c/things/{number}",
        "/things/1": "/things/{number}",
        "/mounted/files/a/b": "/mounted/files/{name:path}",
        "/other/a/things/1": "/a/things/{number}",
        "/plain": "/plain",
        "/b/starlette/one": "/b/starlette/one",
        "/nowhere": None,
    }
    async with httpx2.AsyncClient(transport=httpx2.ASGITransport(app=note), base_url="http://app") as client:
        for path in paths:
            await client.get(path)
    await converse(note, "/b/things/socket")
    assert found == [*paths.values(), "/b/things/socket"]


async def test_the_template_below_a_root_path() -> None:
    """A proxy may have cut it off, or not."""
    app = FastAPI()
    things = APIRouter()
    found: list[str | None] = []

    @things.get("/things/{number}")
    async def thing(request: Request, number: int) -> int:
        found.append(path_of_route(request.scope))
        return number

    app.include_router(things, prefix="/a")
    app.include_router(things, prefix="/b")
    transport = httpx2.ASGITransport(app=app, root_path="/root")
    async with httpx2.AsyncClient(transport=transport, base_url="http://app") as client:
        await client.get("/a/things/1")
        await client.get("/root/b/things/1")
    assert found == ["/a/things/{number}", "/b/things/{number}"]


async def test_the_longest_template_is_the_one() -> None:
    """A prefix with a parameter matches a root path too. A template that Starlette cannot read again is passed over."""
    found: list[str | None] = []

    async def note(request: Request) -> PlainTextResponse:
        found.append(path_of_route(request.scope))
        return PlainTextResponse("")

    app = FastAPI()
    app.add_route("/things", note)
    app.add_route("/{owner}/things", note)
    app.routes.append(Mount("/{tenant}", routes=[Route("/{tenant}", note)]))
    async with httpx2.AsyncClient(transport=httpx2.ASGITransport(app=app), base_url="http://app") as client:
        for path in ("/me/things", "/things"):
            await client.get(path)
    assert found == ["/{owner}/things", "/things"]


@pytest.mark.parametrize("scope", [{}, {"app": object(), "route": object()}, {"app": FastAPI(), "endpoint": object()}])
def test_a_request_without_a_route_has_no_template(scope: Scope) -> None:
    """Whoever asks has an error in hand, and must not get another one."""
    assert path_of_route(scope) is None
