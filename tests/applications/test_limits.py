"""What the settings limit: how large the body of a request is, and who keeps an answer."""

from __future__ import annotations

import asyncio
from http import HTTPStatus
from typing import TYPE_CHECKING, Annotated

import anyio
import httpx2
import pytest
from fastapi import APIRouter, Body, FastAPI, Request, UploadFile, WebSocket
from fastapi.responses import JSONResponse, PlainTextResponse, StreamingResponse
from pydantic import ValidationError
from sqlalchemy.ext.asyncio import async_sessionmaker
from starlette.exceptions import HTTPException

from kwik.applications import Kwik
from kwik.dependencies.api_key import verify_api_key
from kwik.dependencies.token import get_token
from kwik.dependencies.users import _get_current_user
from kwik.routers import ApiKeyRouter, AuthenticatedRouter
from kwik.settings import BaseKwikSettings
from tests.support import converse

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator, AsyncIterable

    from starlette.middleware.base import RequestResponseEndpoint
    from starlette.responses import Response
    from starlette.types import ASGIApp, Message, Receive, Scope, Send

ORIGIN = "https://app.example.com"
HEADER = "X-Request-ID"
OWN = "from-the-client"
LIMIT = 1000
LESS, MORE = 100, 5000
CHUNK = 64
NO_STORE = "no-store"

ran: list[str] = []
router = APIRouter()


@router.post("/bytes")
async def count_bytes(request: Request) -> int:
    """Read the body as it is."""
    return len(await request.body())


@router.post("/json")
async def count_json(text: Annotated[str, Body()]) -> int:
    """Read a body of JSON."""
    return len(text)


@router.post("/file")
async def count_file(file: UploadFile) -> int:
    """Read a form with a file."""
    return len(await file.read())


@router.post("/less", max_body_size=LESS)
async def take_less(request: Request) -> int:
    """Take less than the application."""
    return len(await request.body())


@router.post("/more", max_body_size=MORE)
async def take_more(request: Request) -> int:
    """Take more than the application."""
    return len(await request.body())


@router.post("/unread")
async def leave_the_body() -> None:
    """Do something without a look at the body."""
    ran.append("unread")


@router.post("/unread-stream")
async def stream_without_the_body() -> StreamingResponse:
    """Send a stream without a look at the body."""

    async def lines() -> AsyncGenerator[str, None]:
        yield "a line"

    return StreamingResponse(lines())


@router.post("/unread-json-lines")
async def json_lines_without_the_body() -> AsyncIterable[int]:
    """Send JSON lines without a look at the body."""
    yield 1


@router.post("/echo-stream")
async def read_in_the_stream(request: Request) -> StreamingResponse:
    """Send back what comes, as a conversion does."""
    return StreamingResponse(request.stream())


@router.websocket("/socket")
async def echo(websocket: WebSocket) -> None:
    """Send back what comes."""
    await websocket.accept()
    await websocket.send_text(str(len(await websocket.receive_text())))


@router.get("/plain")
async def plain() -> None:
    """Say nothing about who may keep the answer."""


@router.get("/kept")
async def kept() -> JSONResponse:
    """Say that the answer may be kept."""
    return JSONResponse(None, headers={"Cache-Control": "max-age=60"})


@router.get("/stream")
async def stream() -> StreamingResponse:
    """Send a stream."""
    return StreamingResponse(iter(["a line"]))


@router.get("/boom")
async def boom() -> None:
    """Fail."""
    raise LookupError


def build(settings: BaseKwikSettings, api_router: APIRouter = router, **changes: object) -> FastAPI:
    """Return an application with ids and CORS, which needs no database."""
    given = {"REQUEST_ID_HEADER": HEADER, "BACKEND_CORS_ORIGINS": [ORIGIN]} | changes
    app = Kwik(settings=BaseKwikSettings.model_validate(settings.model_dump() | given), api_router=api_router).app
    app.state.SessionLocal = async_sessionmaker()
    return app


async def ask(app: ASGIApp, method: str, path: str, *, base: str = "/api/v1", **arguments: object) -> httpx2.Response:
    """Send a request from another origin, with an id."""
    transport = httpx2.ASGITransport(app=app, raise_app_exceptions=False)
    async with httpx2.AsyncClient(transport=transport, base_url=f"http://app{base}") as client:
        return await client.request(method, path, headers={"Origin": ORIGIN, HEADER: OWN}, **arguments)


async def chunks(size: int) -> AsyncGenerator[bytes, None]:
    """Give a body whose length no header says."""
    for start in range(0, size, CHUNK):
        yield b"x" * min(CHUNK, size - start)


async def one_chunk(size: int) -> AsyncGenerator[bytes, None]:
    """Give a body at once whose length no header says."""
    yield b"x" * size


def check_refused(response: httpx2.Response, messages: list[str]) -> None:
    """Check that the client is told, also on another origin, and that nobody takes it for an error of the server."""
    assert response.status_code == HTTPStatus.REQUEST_ENTITY_TOO_LARGE
    assert response.headers["access-control-allow-origin"] == ORIGIN
    assert response.headers.get_list(HEADER) == [OWN]
    assert not [message for message in messages if "ERROR" in message or "larger than the limit" in message]


# --- the body of a request --------------------------------------------------------------------------------------------


@pytest.mark.parametrize(("path", "limit"), [("/bytes", LIMIT), ("/less", LESS), ("/more", MORE)])
@pytest.mark.parametrize("in_chunks", [False, True])
async def test_the_limit(
    settings: BaseKwikSettings, loguru_messages: list[str], path: str, limit: int, *, in_chunks: bool
) -> None:
    """At it and above it, whether a header says the length or not. A route may have more or less."""
    app = build(settings, REQUEST_MAX_BYTES=LIMIT)

    def body(size: int) -> bytes | AsyncGenerator[bytes, None]:
        return chunks(size) if in_chunks else b"x" * size

    allowed = await ask(app, "POST", path, content=body(limit))
    assert (allowed.status_code, allowed.json()) == (HTTPStatus.OK, limit)
    check_refused(await ask(app, "POST", path, content=body(limit + 1)), loguru_messages)


@pytest.mark.parametrize(
    ("path", "body"),
    [
        ("/json", {"json": "x" * LIMIT}),
        ("/file", {"files": {"file": b"x" * LIMIT}}),
        ("/unread-stream", {"content": b"x" * (LIMIT + 1)}),
        ("/unread-json-lines", {"content": b"x" * (LIMIT + 1)}),
        ("/nowhere", {"content": b"x" * (LIMIT + 1)}),
        ("/echo-stream", {"content": b"x" * (LIMIT + 1)}),
    ],
)
@pytest.mark.parametrize("with_middleware", [False, True])
async def test_whatever_reads_the_body(
    settings: BaseKwikSettings, loguru_messages: list[str], path: str, body: dict[str, object], *, with_middleware: bool
) -> None:
    """Or does not. A middleware of the application that runs the rest in a task of its own changes nothing."""
    app = build(settings, REQUEST_MAX_BYTES=LIMIT)
    if with_middleware:

        @app.middleware("http")
        async def around(request: Request, call_next: RequestResponseEndpoint) -> Response:
            return await call_next(request)

    check_refused(await ask(app, "POST", path, **body), loguru_messages)


@pytest.mark.parametrize("path", ["/bytes", "/unread", "/unread-stream"])
async def test_the_limit_holds_for_an_application_inside(
    settings: BaseKwikSettings, loguru_messages: list[str], path: str
) -> None:
    """It has ids too, and does not take the answer of the outer one for an error."""
    app = build(settings, REQUEST_MAX_BYTES=LIMIT)
    app.mount("/api/v1/inside", build(settings))
    refused = await ask(app, "POST", f"/inside/api/v1{path}", content=b"x" * (LIMIT + 1))
    check_refused(refused, loguru_messages)


@pytest.mark.parametrize(
    ("ids", "limits"), [(HEADER, {"REQUEST_MAX_BYTES": LIMIT}), (None, {"REQUEST_MAX_BYTES": LIMIT}), (HEADER, {})]
)
async def test_a_stream_that_reads_too_much_before_it_answers(
    settings: BaseKwikSettings, loguru_messages: list[str], ids: str | None, limits: dict[str, int]
) -> None:
    """
    The compression holds the beginning of the answer back, so there is still time for the right one.

    Whether the limit is that of the application or that of a route.
    """
    limited = APIRouter()
    limited.include_router(router, max_body_size=None if limits else LIMIT)
    app = build(settings, limited, REQUEST_ID_HEADER=ids, **limits)
    refused = await ask(app, "POST", "/echo-stream", content=one_chunk(LIMIT + 1))
    assert refused.status_code == HTTPStatus.REQUEST_ENTITY_TOO_LARGE
    assert refused.headers["access-control-allow-origin"] == ORIGIN
    assert refused.json() == {"detail": "Content Too Large"}
    assert not [message for message in loguru_messages if "ERROR" in message]


@pytest.mark.parametrize("path", ["/unread-stream", "/echo-stream"])
async def test_a_body_that_is_too_large_when_the_answer_has_begun(
    settings: BaseKwikSettings, loguru_messages: list[str], path: str
) -> None:
    """Nobody can take the answer back. It is cut, and the log has one line that no client can make an error of."""
    app = build(settings, REQUEST_MAX_BYTES=LIMIT, RESPONSE_COMPRESSION=False)
    incoming = [{"type": "http.request", "body": b"x" * LIMIT, "more_body": True} for _ in range(3)]
    sent: list[Message] = []

    async def receive() -> Message:
        # The answer begins meanwhile.
        await asyncio.sleep(0.05)
        return incoming.pop(0)

    async def send(message: Message) -> None:
        sent.append(message)

    async def lines() -> AsyncGenerator[str, None]:
        for _ in range(LIMIT):
            yield "a line"
            await asyncio.sleep(0.05)

    @app.post("/api/v1/unread-stream-that-lasts")
    async def last() -> StreamingResponse:
        return StreamingResponse(lines())

    path = "/unread-stream-that-lasts" if path == "/unread-stream" else path
    scope: Scope = {
        "type": "http",
        "http_version": "1.1",
        "method": "POST",
        "scheme": "http",
        "path": f"/api/v1{path}",
        "root_path": "",
        "query_string": b"",
        "headers": [(HEADER.lower().encode(), OWN.encode())],
        "client": ("127.0.0.1", 1),
        "server": ("app", 80),
    }
    await app(scope, receive, send)

    assert sent[0]["status"] == HTTPStatus.OK
    assert not [message for message in sent if message["type"] == "http.response.body" and not message["more_body"]]
    told = [message for message in loguru_messages if "WARNING" in message or "ERROR" in message]
    assert len(told) == 1
    assert "WARNING" in told[0]
    assert f"The body of POST /api/v1{path} was larger than the limit after the answer had begun" in told[0]


async def test_an_answer_that_begins_before_the_body_is_read(
    settings: BaseKwikSettings, loguru_messages: list[str]
) -> None:
    """In two tasks, of which the one that reads would interrupt the other."""

    async def answer_and_read(_: Scope, receive: Receive, send: Send) -> None:
        async with anyio.create_task_group() as group:
            group.start_soon(send, {"type": "http.response.start", "status": HTTPStatus.OK, "headers": []})
            group.start_soon(receive)

    app = build(settings, REQUEST_MAX_BYTES=LIMIT)
    app.mount("/api/v1/raw", answer_and_read)

    @app.middleware("http")
    async def around(request: Request, call_next: RequestResponseEndpoint) -> Response:
        return await call_next(request)

    check_refused(await ask(app, "POST", "/raw", content=b"x" * (LIMIT + 1)), loguru_messages)


async def test_an_error_beside_the_limit_is_an_error(settings: BaseKwikSettings, loguru_messages: list[str]) -> None:
    """A group with something else in it is raised as it is."""
    failing = APIRouter()

    @failing.post("/both")
    async def fail_twice(request: Request) -> None:
        errors: list[Exception] = [LookupError()]
        try:
            await request.body()
        except HTTPException as error:
            errors.append(error)
        raise ExceptionGroup("both", errors)  # noqa: EM101

    response = await ask(build(settings, failing, REQUEST_MAX_BYTES=LIMIT), "POST", "/both", content=chunks(2 * LIMIT))
    assert response.status_code == HTTPStatus.INTERNAL_SERVER_ERROR
    assert "Unhandled ExceptionGroup in POST /api/v1/both" in "".join(loguru_messages)


async def test_a_route_that_reads_no_body_has_run(settings: BaseKwikSettings) -> None:
    """The handbook says so: the answer is changed when it goes out."""
    ran.clear()
    response = await ask(build(settings, REQUEST_MAX_BYTES=LIMIT), "POST", "/unread", content=b"x" * (LIMIT + 1))
    assert response.status_code == HTTPStatus.REQUEST_ENTITY_TOO_LARGE
    assert ran == ["unread"]


@pytest.mark.parametrize("value", [None, "off", ""])
async def test_without_the_setting_there_is_no_limit(settings: BaseKwikSettings, value: str | None) -> None:
    """But that of a route holds."""
    app = build(settings, REQUEST_MAX_BYTES=value)
    assert (await ask(app, "POST", "/bytes", content=b"x" * 10 * MORE)).json() == 10 * MORE
    assert (await ask(app, "POST", "/less", content=b"x" * MORE)).status_code == HTTPStatus.REQUEST_ENTITY_TOO_LARGE


async def test_a_websocket_has_no_body(settings: BaseKwikSettings) -> None:
    """The server limits its messages."""
    _, answer, *_ = await converse(build(settings, REQUEST_MAX_BYTES=1), "/api/v1/socket", "x" * LIMIT)
    assert answer["text"] == str(LIMIT)


@pytest.mark.parametrize("cls", [AuthenticatedRouter, ApiKeyRouter])
@pytest.mark.parametrize("limit", [LESS, MORE])
async def test_a_router_of_kwik_has_a_limit_too(
    settings: BaseKwikSettings, cls: type[AuthenticatedRouter | ApiKeyRouter], limit: int
) -> None:
    """For all its routes."""
    imports = cls("/imports", max_body_size=limit)

    @imports.post("/")
    async def take(request: Request) -> int:
        return len(await request.body())

    app = build(settings, imports, REQUEST_MAX_BYTES=LIMIT)
    for authenticates in (get_token, _get_current_user, verify_api_key):
        app.dependency_overrides[authenticates] = lambda: None
    assert (await ask(app, "POST", "/imports/", content=b"x" * limit)).json() == limit
    refused = await ask(app, "POST", "/imports/", content=b"x" * (limit + 1))
    assert refused.status_code == HTTPStatus.REQUEST_ENTITY_TOO_LARGE


@pytest.mark.parametrize("value", ["0", "-1", "1 MB"])
def test_a_limit_that_cannot_be(value: str) -> None:
    """Zero would refuse every body, where that of `UPLOADS_MAX_BYTES` accepts all."""
    with pytest.raises(ValidationError, match="REQUEST_MAX_BYTES"):
        BaseKwikSettings(REQUEST_MAX_BYTES=value)


# --- who keeps an answer ----------------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("path", "expected"),
    [
        ("/plain", NO_STORE),
        ("/stream", NO_STORE),
        ("/nowhere", NO_STORE),
        ("/boom", NO_STORE),
        ("/openapi.json", NO_STORE),
        ("/kept", "max-age=60"),
    ],
)
async def test_every_answer_of_the_api_has_the_header(settings: BaseKwikSettings, path: str, expected: str) -> None:
    """Unless it has one of its own, also an error that nobody caught."""
    response = await ask(build(settings, API_CACHE_CONTROL=NO_STORE), "GET", path)
    assert response.headers.get_list("Cache-Control") == [expected]


async def test_a_body_that_is_too_large_has_the_header(settings: BaseKwikSettings) -> None:
    """All settings go together."""
    app = build(settings, API_CACHE_CONTROL=NO_STORE, REQUEST_MAX_BYTES=LIMIT)
    response = await ask(app, "POST", "/bytes", content=b"x" * (LIMIT + 1))
    assert response.status_code == HTTPStatus.REQUEST_ENTITY_TOO_LARGE
    assert response.headers["Cache-Control"] == NO_STORE


@pytest.mark.parametrize(
    ("prefix", "path", "has_it"),
    [
        ("/api/v1", "/api/v1/plain", True),
        ("/api/v1", "/api/v1", True),
        ("/api/v1", "/api/v10/plain", False),
        ("/api/v1", "/", False),
        ("/api/v1", "/docs", False),
        ("", "/plain", True),
        ("", "/anything", True),
    ],
)
async def test_only_the_api_has_it(settings: BaseKwikSettings, prefix: str, path: str, *, has_it: bool) -> None:
    """What stands beside the prefix, as the files of a frontend, may be kept."""
    app = build(settings, API_CACHE_CONTROL=NO_STORE, API_V1_STR=prefix)
    assert ("Cache-Control" in (await ask(app, "GET", path, base="")).headers) is has_it


@pytest.mark.parametrize("path", ["/plain", "/boom"])
async def test_an_application_below_a_path(settings: BaseKwikSettings, path: str) -> None:
    """Mounted in another one, or with a root path that the server knows."""
    app = build(settings, API_CACHE_CONTROL=NO_STORE)
    outside = FastAPI()
    outside.mount("/shop", app)
    assert (await ask(outside, "GET", path, base="/shop/api/v1")).headers["Cache-Control"] == NO_STORE

    transport = httpx2.ASGITransport(app=app, root_path="/shop", raise_app_exceptions=False)
    async with httpx2.AsyncClient(transport=transport, base_url="http://app/shop/api/v1") as client:
        assert (await client.get(path)).headers["Cache-Control"] == NO_STORE


async def test_what_is_mounted_in_the_api_has_it(settings: BaseKwikSettings) -> None:
    """Also when it fails, and has changed the path of the request by then."""
    inside = FastAPI()

    @inside.get("/works")
    async def works() -> PlainTextResponse:
        return PlainTextResponse("")

    async def fails(*_: object) -> None:
        raise LookupError

    app = build(settings, API_CACHE_CONTROL=NO_STORE)
    app.mount("/api/v1/inside", inside)
    app.mount("/api/v1/raw", fails)
    assert (await ask(app, "GET", "/inside/works")).headers["Cache-Control"] == NO_STORE
    failed = await ask(app, "GET", "/raw/x")
    assert failed.json()["request_id"] == OWN
    assert failed.headers["Cache-Control"] == NO_STORE


@pytest.mark.parametrize("value", [None, "off", ""])
async def test_without_the_setting_there_is_no_header(settings: BaseKwikSettings, value: str | None) -> None:
    """An answer is what the route makes it."""
    app = build(settings, API_CACHE_CONTROL=value)
    for path in ("/plain", "/nowhere", "/boom"):
        assert "Cache-Control" not in (await ask(app, "GET", path)).headers


@pytest.mark.parametrize("value", ["no-store\n", "no-store\r\nX-Other: 1", "\u00fc", "a\tb"])
def test_a_value_that_is_no_header(value: str) -> None:
    """The start says so."""
    with pytest.raises(ValidationError, match="API_CACHE_CONTROL"):
        BaseKwikSettings(API_CACHE_CONTROL=value)
