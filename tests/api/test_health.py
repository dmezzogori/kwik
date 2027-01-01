"""The routes that say whether the process answers, and whether the application can work."""

import asyncio
import gc
import time
import weakref
from contextlib import asynccontextmanager
from http import HTTPStatus
from typing import TYPE_CHECKING, Any

import pytest
from fastapi import APIRouter, FastAPI
from sqlalchemy import event, text
from starlette.testclient import TestClient

import kwik.api.health
from kwik.api import build_health_router
from kwik.applications import Kwik
from kwik.database import on_engine_created
from kwik.routers import route_access
from kwik.settings import BaseKwikSettings
from kwik.testing.client import KwikClient
from tests.support import forwarding, running

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator, Awaitable, Callable

    import httpx2
    from sqlalchemy.ext.asyncio import AsyncEngine

HEALTH, READY = "/api/v1/health", "/api/v1/ready"
VERSION = "3.1.4"
# Long enough for a computer that has much else to do to open a connection.
TIMEOUT = 1.0
# What a slow computer may add to the time of an answer.
MARGIN = 1.0
ONE_CONNECTION = {"POSTGRES_POOL_SIZE": 1, "POSTGRES_MAX_OVERFLOW": 0, "POSTGRES_POOL_TIMEOUT": 30}
CALLERS = 20
# Longer than any test: only an interruption ends it.
FOR_EVER = 3600
ALL_OK = {"status": "ok", "checks": {"database": "ok"}}
DATABASE_FAILED = {"status": "failed", "checks": {"database": "failed"}}


def application(settings: BaseKwikSettings, router: APIRouter | None = None, **arguments: Any) -> FastAPI:  # noqa: ANN401
    """Return an application with the two routes below the prefix."""
    api_router = APIRouter()
    api_router.include_router(router or build_health_router(timeout=TIMEOUT))
    return Kwik(settings=settings, api_router=api_router, **arguments).app


@asynccontextmanager
async def serving(app: FastAPI) -> AsyncGenerator[KwikClient]:
    """Run the application, with a client."""
    async with running(app), KwikClient(app) as client:
        yield client


async def timed(client: KwikClient, path: str = READY) -> tuple[httpx2.Response, float]:
    """Return the answer, and how long it took."""
    started = time.monotonic()
    response = await client.get(path)
    return response, time.monotonic() - started


def about_the_checks(messages: list[str]) -> list[str]:
    """Return the lines of the log about the checks."""
    return [line for message in messages for line in message.splitlines() if "check of" in line]


# --- /health ----------------------------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("version", "body"), [(None, {"status": "ok"}), (VERSION, {"status": "ok", "version": VERSION})]
)
async def test_the_process_answers(settings: BaseKwikSettings, version: str | None, body: dict[str, str]) -> None:
    """Whatever the database does, to which nothing is sent."""
    down = BaseKwikSettings.model_validate(
        settings.model_dump(exclude={"SQLALCHEMY_DATABASE_URI"}) | {"POSTGRES_PORT": "1"}
    )
    async with serving(application(down, build_health_router(version=version))) as client:
        response = await client.get(HEALTH)
    assert response.status_code == HTTPStatus.OK
    assert response.json() == body
    assert response.headers["Cache-Control"] == "no-store"


async def test_nothing_is_sent_to_the_database_for_health(settings: BaseKwikSettings) -> None:
    """The pool does not even open a connection."""
    engines: list[AsyncEngine] = []
    unregister = on_engine_created(engines.append)
    try:
        async with serving(application(settings)) as client:
            await client.get(HEALTH)
            assert engines[0].pool.checkedin() == 0
            await client.get(READY)
            assert engines[0].pool.checkedin() == 1
    finally:
        unregister()


@pytest.mark.parametrize("path", [HEALTH, READY])
async def test_head_is_answered_too(settings: BaseKwikSettings, path: str) -> None:
    """Some programs send it for their checks, and the document names only `GET`, whoever has made the route."""
    app = application(settings)
    async with serving(app) as client:
        response = await client.request("HEAD", path)
    assert response.status_code == HTTPStatus.OK
    assert response.headers["Cache-Control"] == "no-store"
    assert list(app.openapi()["paths"][path]) == ["get"]


# --- /ready -----------------------------------------------------------------------------------------------------------


async def test_ready(settings: BaseKwikSettings, loguru_messages: list[str]) -> None:
    """The database answers, and nobody has to hear of it."""
    async with serving(application(settings)) as client:
        response = await client.get(READY)
    assert (response.status_code, response.json()) == (HTTPStatus.OK, ALL_OK)
    assert response.headers["Cache-Control"] == "no-store"
    assert not about_the_checks(loguru_messages)


async def test_one_check_of_two_fails(settings: BaseKwikSettings, loguru_messages: list[str]) -> None:
    """The answer says which one, and the log why: once when it begins, and once when it is over."""
    fails = True

    async def cache() -> None:
        if fails:
            msg = "no route\nto the cache"
            raise ConnectionError(msg)

    async def queue() -> bool:
        return False

    router = build_health_router(checks={"cache": cache, "queue": queue})
    async with serving(application(settings, router)) as client:
        for _ in range(2):
            response = await client.get(READY)
            assert response.status_code == HTTPStatus.SERVICE_UNAVAILABLE
            assert response.json() == {
                "status": "failed",
                "checks": {"database": "ok", "cache": "failed", "queue": "ok"},
            }
            assert response.headers["Cache-Control"] == "no-store"
        fails = False
        for _ in range(2):
            assert (await client.get(READY)).status_code == HTTPStatus.OK

    failed, over = about_the_checks(loguru_messages)
    assert "WARNING" in failed
    assert "cache failed: ConnectionError: no route to the cache" in failed
    assert "INFO" in over
    assert "cache" in over
    assert "Traceback" not in "".join(loguru_messages)


async def raises() -> None:
    """Fail with an error without a text."""
    raise LookupError


async def hangs() -> None:
    """Never answer."""
    await asyncio.sleep(FOR_EVER)


async def is_cancelled() -> None:
    """End as a client does whose connection somebody else has closed."""
    raise asyncio.CancelledError


def is_not_async() -> bool:
    """Block, which nobody can wait for."""
    return True


def is_a_plain_function() -> Awaitable[None]:
    """Return what can be awaited, as the methods of some clients do."""
    return asyncio.sleep(0)


@pytest.mark.parametrize(
    ("check", "reason"),
    [
        (raises, "LookupError"),
        (hangs, f"no answer within {TIMEOUT} seconds"),
        (is_cancelled, "CancelledError"),
        (is_not_async, "is_not_async returned nothing that can be awaited"),
        (is_a_plain_function, None),
    ],
)
async def test_what_a_check_can_do(
    settings: BaseKwikSettings, loguru_messages: list[str], check: Callable[[], Any], reason: str | None
) -> None:
    """Whatever it is, there is an answer in time."""
    router = build_health_router(checks={"other": check}, timeout=TIMEOUT)
    async with serving(application(settings, router)) as client:
        response, seconds = await timed(client)
    assert seconds < TIMEOUT + MARGIN
    assert response.json()["checks"] == {"database": "ok", "other": "ok" if reason is None else "failed"}
    lines = about_the_checks(loguru_messages)
    assert len(lines) == (reason is not None)
    assert reason is None or reason in lines[0]


async def test_the_checks_run_at_the_same_time(settings: BaseKwikSettings) -> None:
    """Three that hang take no longer than one."""
    router = build_health_router(checks={"a": hangs, "b": hangs, "c": hangs}, timeout=TIMEOUT)
    async with serving(application(settings, router)) as client:
        _, seconds = await timed(client)
    assert seconds < 2 * TIMEOUT


async def test_a_check_that_does_not_end_is_not_started_again(settings: BaseKwikSettings) -> None:
    """It ignores its interruption, and the next calls do not wait for it."""
    started = 0
    over = asyncio.Event()

    async def stubborn() -> None:
        nonlocal started
        started += 1
        while not over.is_set():
            try:
                await over.wait()
            except asyncio.CancelledError:
                continue

    router = build_health_router(checks={"stubborn": stubborn}, timeout=TIMEOUT)
    async with serving(application(settings, router)) as client:
        await client.get(READY)
        response, seconds = await timed(client)
        assert response.json()["checks"]["stubborn"] == "failed"
        assert seconds < TIMEOUT
        assert started == 1

        over.set()
        await asyncio.sleep(0)
        assert (await client.get(READY)).status_code == HTTPStatus.OK
        assert started == 1 + 1


async def test_the_error_of_a_check_that_nobody_waits_for(
    settings: BaseKwikSettings, caplog: pytest.LogCaptureFixture
) -> None:
    """Asyncio would log it with its traceback when the task is thrown away."""

    async def fails_late() -> None:
        try:
            await hangs()
        finally:
            raise LookupError

    router = build_health_router(checks={"late": fails_late}, timeout=TIMEOUT)
    async with serving(application(settings, router)) as client:
        await client.get(READY)
    gc.collect()
    assert not caplog.records


async def test_callers_at_the_same_moment_share_a_run(settings: BaseKwikSettings) -> None:
    """Everybody can call the route. One who leaves does not take the answer from the others."""
    runs = 0

    async def counts() -> None:
        nonlocal runs
        runs += 1
        await asyncio.sleep(TIMEOUT / 3)

    router = build_health_router(checks={"counts": counts}, timeout=TIMEOUT)
    async with serving(application(settings, router)) as client:
        leaving = asyncio.create_task(client.get(READY))
        await asyncio.sleep(0.05)
        others = [asyncio.create_task(client.get(READY)) for _ in range(CALLERS)]
        await asyncio.sleep(0.01)
        leaving.cancel()
        responses = await asyncio.gather(*others)
        assert runs == 1
        await client.get(READY)
    assert {response.status_code for response in responses} == {HTTPStatus.OK}
    assert runs == 1 + 1


async def test_a_database_that_hangs_with_an_open_connection(
    settings: BaseKwikSettings, loguru_messages: list[str]
) -> None:
    """To interrupt its statement takes the driver up to 10 seconds, for which nobody waits."""
    async with forwarding(settings) as forwarder:
        app = application(forwarder.in_front_of(await forwarder.start()))
        async with serving(app) as client:
            assert (await client.get(READY)).json() == ALL_OK
            opened = forwarder.connections
            forwarder.flows.clear()
            for _ in range(3):
                response, seconds = await timed(client)
                assert (response.status_code, response.json()) == (HTTPStatus.SERVICE_UNAVAILABLE, DATABASE_FAILED)
                assert seconds < TIMEOUT + MARGIN
            # No check has begun meanwhile, which would need a connection for itself. The one more is the driver's, on
            # which it asks the server to end the statement.
            assert forwarder.connections <= opened + 1
            assert (await timed(client, HEALTH))[1] < MARGIN

            forwarder.flows.set()
            while (await client.get(READY)).status_code != HTTPStatus.OK:  # noqa: ASYNC110 - it asks the application
                await asyncio.sleep(0.05)
    failed, over = about_the_checks(loguru_messages)
    assert f"database failed: no answer within {TIMEOUT} seconds" in failed
    assert "INFO" in over


async def test_a_pool_that_hangs_as_a_whole(settings: BaseKwikSettings) -> None:
    """With one connection, which hangs in the hands of the check: that is no busy moment."""
    async with forwarding(settings) as forwarder:
        app = application(forwarder.in_front_of(await forwarder.start(), **ONE_CONNECTION))
        async with serving(app) as client:
            assert (await client.get(READY)).json() == ALL_OK
            forwarder.flows.clear()
            assert (await client.get(READY)).json() == DATABASE_FAILED
            forwarder.flows.set()


async def test_a_busy_moment(settings: BaseKwikSettings, monkeypatch: pytest.MonkeyPatch) -> None:
    """When all connections are in use, the last answer counts for a while, and it costs no time to say so."""
    app = application(settings.model_copy(update=ONE_CONNECTION))
    async with serving(app) as client:
        assert (await client.get(READY)).json() == ALL_OK
        async with app.state.SessionLocal() as holder:
            await holder.execute(text("SELECT 1"))
            response, seconds = await timed(client)
            assert (response.json(), seconds < TIMEOUT) == (ALL_OK, True)

            monkeypatch.setattr(kwik.api.health, "_BUSY_SECONDS", 0)
            response, seconds = await timed(client)
            assert response.json() == DATABASE_FAILED
            assert seconds < TIMEOUT + MARGIN
        assert (await client.get(READY)).json() == ALL_OK


async def test_a_pool_that_is_busy_all_the_time(settings: BaseKwikSettings, monkeypatch: pytest.MonkeyPatch) -> None:
    """After that while the check waits for a connection like everybody else, and gets one if the database works."""
    monkeypatch.setattr(kwik.api.health, "_BUSY_SECONDS", 0)
    app = application(settings.model_copy(update=ONE_CONNECTION))
    async with serving(app) as client:
        async with app.state.SessionLocal() as holder:
            await holder.execute(text("SELECT 1"))
            waiting = asyncio.create_task(client.get(READY))
            await asyncio.sleep(TIMEOUT / 3)
            assert not waiting.done()
        assert (await waiting).json() == ALL_OK


async def test_a_pool_that_was_busy_from_the_start(settings: BaseKwikSettings) -> None:
    """Nothing is known of the database then."""
    app = application(settings.model_copy(update=ONE_CONNECTION))
    async with serving(app) as client, app.state.SessionLocal() as holder:
        await holder.execute(text("SELECT 1"))
        assert (await client.get(READY)).json() == DATABASE_FAILED


async def test_the_reason_of_the_database_is_for_the_log(
    settings: BaseKwikSettings, loguru_messages: list[str]
) -> None:
    """It names the server and the user."""
    down = BaseKwikSettings.model_validate(
        settings.model_dump(exclude={"SQLALCHEMY_DATABASE_URI"}) | {"POSTGRES_PORT": "1"}
    )
    async with serving(application(down, build_health_router())) as client:
        response = await client.get(READY)
    assert response.json() == DATABASE_FAILED
    (line,) = about_the_checks(loguru_messages)
    assert "Connection refused" in line
    assert "Background on this error" not in line


async def test_each_application_has_a_state_of_its_own(settings: BaseKwikSettings, loguru_messages: list[str]) -> None:
    """Also when two take the same router."""
    router = build_health_router(checks={"other": raises}, timeout=TIMEOUT)
    async with serving(application(settings, router)) as one, serving(application(settings, router)) as two:
        for client in (one, two, one, two):
            await client.get(READY)
    assert len(about_the_checks(loguru_messages)) == 1 + 1


async def test_a_router_does_not_keep_the_applications(settings: BaseKwikSettings) -> None:
    """A test suite may include one router into an application for each test."""
    router = build_health_router(timeout=TIMEOUT)
    app = application(settings, router)
    async with serving(app) as client:
        assert (await client.get(READY)).json() == ALL_OK
    gone = weakref.ref(app)
    del app, client
    gc.collect()
    assert gone() is None


def test_an_application_without_the_sessions_of_kwik(loguru_messages: list[str]) -> None:
    """It has no database that could answer. The client of Starlette has an event loop for each request."""
    app = FastAPI()
    app.include_router(build_health_router(checks={"other": hangs}, timeout=TIMEOUT))
    client = TestClient(app)
    for _ in range(2):
        assert client.get("/ready").json() == {
            "status": "failed",
            "checks": {"database": "failed", "other": "failed"},
        }
    assert "SessionLocal" in about_the_checks(loguru_messages)[0]


# --- where they are ---------------------------------------------------------------------------------------------------


async def test_the_routes_ask_nobody_who_they_are(settings: BaseKwikSettings) -> None:
    """An application in which every route says who may call it starts with them, and it lists them as public."""
    app = application(settings, require_declared_access=True)
    async with serving(app) as client:
        assert (await client.get(READY)).status_code == HTTPStatus.OK
    listed = {row.path: row.requires for row in route_access(app)}
    assert (listed[HEALTH], listed[READY]) == ("public", "public")


async def test_the_routes_can_be_at_the_root(settings: BaseKwikSettings) -> None:
    """Where they are included decides their path."""
    app = Kwik(settings=settings, api_router=APIRouter()).app
    app.include_router(build_health_router())
    async with serving(app) as client:
        assert (await client.get("/ready")).json() == ALL_OK
        assert (await client.get("/health")).status_code == HTTPStatus.OK


@pytest.mark.parametrize(
    ("arguments", "message"),
    [
        ({"checks": {"database": raises}}, "database"),
        ({"timeout": 0}, "timeout"),
        ({"timeout": -1.0}, "timeout"),
        ({"timeout": float("nan")}, "timeout"),
    ],
)
def test_arguments_that_cannot_be(arguments: dict[str, Any], message: str) -> None:
    """The start says so."""
    with pytest.raises(ValueError, match=message):
        build_health_router(**arguments)


async def test_the_statement_of_the_check(settings: BaseKwikSettings) -> None:
    """One for each run, on a connection that goes back into the pool."""
    engines: list[AsyncEngine] = []
    unregister = on_engine_created(engines.append)
    statements: list[str] = []
    try:
        async with serving(application(settings)) as client:
            event.listen(
                engines[0].sync_engine, "before_cursor_execute", lambda *arguments: statements.append(arguments[2])
            )
            for _ in range(3):
                await client.get(READY)
            assert engines[0].pool.checkedout() == 0
    finally:
        unregister()
    assert statements == ["SELECT 1"] * 3
