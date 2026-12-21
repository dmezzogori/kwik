"""
Tests for `LifespanTask` and `KwikClient`.

The lifespan runs in one task of its own from startup to shutdown, so a task group or cancel scope held across it is
entered and left by the same task; a startup error surfaces at once and a startup that never finishes fails within
`STARTUP_TIMEOUT`. The client calls the application in process with the documented defaults, and runs its hooks.
"""

from __future__ import annotations

import asyncio
import time
from contextlib import asynccontextmanager
from http import HTTPStatus
from typing import TYPE_CHECKING

import anyio
import httpx2
import pytest
from fastapi import FastAPI, Request
from fastapi.responses import RedirectResponse

from kwik._next.testing import lifespan as lifespan_module
from kwik._next.testing.client import BASE_URL, CLIENT_ADDRESS, USER_AGENT, KwikClient
from kwik._next.testing.lifespan import STARTUP_TIMEOUT, LifespanTask

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator

SHORT_STARTUP_TIMEOUT = 0.05
CUSTOM_AGENT = "another-agent"
CUSTOM_HEADER = "x-test"
CUSTOM_ADDRESS = ("elsewhere", 4242)
CUSTOM_BASE_URL = "http://other.test"
FAILURE = "startup failed"
SHUTDOWN_FAILURE = "shutdown failed"
SERVER_FAILURE = "handler failed"
GREETING = {"hello": "world"}


class StartupError(Exception):
    """Raised by a lifespan that fails to start."""


class ShutdownError(Exception):
    """Raised by a lifespan that fails to stop."""


def app_with_task_group_lifespan(tasks: dict[str, asyncio.Task[object] | None]) -> FastAPI:
    """Return an application whose lifespan holds an `anyio` task group across its yield."""

    @asynccontextmanager
    async def lifespan(_app: FastAPI) -> AsyncGenerator[None, None]:
        async with anyio.create_task_group() as group:
            tasks["startup"] = asyncio.current_task()
            group.start_soon(anyio.sleep_forever)
            yield
            tasks["shutdown"] = asyncio.current_task()
            group.cancel_scope.cancel()

    return FastAPI(lifespan=lifespan)


async def test_lifespan_runs_in_one_task_of_its_own() -> None:
    """Startup and shutdown run in the same task, which is not the one that started or stopped the lifespan."""
    tasks: dict[str, asyncio.Task[object] | None] = {}
    lifespan = LifespanTask(app_with_task_group_lifespan(tasks))

    await lifespan.start()
    assert tasks["startup"] is not None
    assert "shutdown" not in tasks

    async def stop_from_another_task() -> None:
        await lifespan.stop()

    await asyncio.create_task(stop_from_another_task())

    assert tasks["shutdown"] is tasks["startup"]
    assert tasks["startup"] is not asyncio.current_task()


async def test_start_returns_after_startup_and_stop_after_shutdown() -> None:
    """`start` returns after the startup, `stop` after the shutdown, and a second `stop` does nothing."""
    events: list[str] = []

    @asynccontextmanager
    async def lifespan_context(_app: FastAPI) -> AsyncGenerator[None, None]:
        events.append("startup")
        yield
        events.append("shutdown")

    lifespan = LifespanTask(FastAPI(lifespan=lifespan_context))

    await lifespan.start()
    assert events == ["startup"]

    await lifespan.stop()
    assert events == ["startup", "shutdown"]

    await lifespan.stop()
    assert events == ["startup", "shutdown"]


async def test_stop_before_start_does_nothing() -> None:
    """A lifespan that was never started has nothing to stop."""
    await LifespanTask(FastAPI()).stop()


async def test_starting_twice_is_an_error() -> None:
    """A running lifespan cannot be started again."""
    lifespan = LifespanTask(FastAPI())
    await lifespan.start()
    try:
        with pytest.raises(RuntimeError, match="already started"):
            await lifespan.start()
    finally:
        await lifespan.stop()


async def test_the_lifespan_can_run_again_after_stop() -> None:
    """After `stop` the same task object runs the lifespan once more."""
    runs: list[str] = []

    @asynccontextmanager
    async def lifespan_context(_app: FastAPI) -> AsyncGenerator[None, None]:
        runs.append("startup")
        yield

    lifespan = LifespanTask(FastAPI(lifespan=lifespan_context))
    for _ in range(2):
        await lifespan.start()
        await lifespan.stop()

    assert runs == ["startup", "startup"]


async def test_startup_error_is_raised_at_once() -> None:
    """An exception in the startup is raised by `start`, long before `STARTUP_TIMEOUT`."""

    @asynccontextmanager
    async def lifespan_context(_app: FastAPI) -> AsyncGenerator[None, None]:
        raise StartupError(FAILURE)
        yield

    lifespan = LifespanTask(FastAPI(lifespan=lifespan_context))
    began = time.monotonic()

    with pytest.raises(StartupError, match=FAILURE):
        await lifespan.start()

    assert time.monotonic() - began < STARTUP_TIMEOUT
    await lifespan.stop()


async def test_startup_that_never_finishes_times_out(monkeypatch: pytest.MonkeyPatch) -> None:
    """A startup that does not finish within `STARTUP_TIMEOUT` raises `TimeoutError` and is cancelled."""
    monkeypatch.setattr(lifespan_module, "STARTUP_TIMEOUT", SHORT_STARTUP_TIMEOUT)
    cancelled: list[bool] = []

    @asynccontextmanager
    async def lifespan_context(_app: FastAPI) -> AsyncGenerator[None, None]:
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            cancelled.append(True)
            raise
        yield

    lifespan = LifespanTask(FastAPI(lifespan=lifespan_context))

    with pytest.raises(TimeoutError, match="did not finish"):
        await lifespan.start()

    assert cancelled == [True]


async def test_cancelling_start_cancels_the_lifespan() -> None:
    """Cancelling `start` from outside cancels the lifespan, re-raises the cancellation and leaves none running."""
    runs: list[str] = []
    entered = asyncio.Event()
    cancelled: list[bool] = []

    @asynccontextmanager
    async def lifespan_context(_app: FastAPI) -> AsyncGenerator[None, None]:
        runs.append("startup")
        if len(runs) == 1:
            entered.set()
            try:
                await asyncio.Event().wait()
            except asyncio.CancelledError:
                cancelled.append(True)
                raise
        yield

    lifespan = LifespanTask(FastAPI(lifespan=lifespan_context))
    starting = asyncio.create_task(lifespan.start())
    await entered.wait()
    starting.cancel()

    with pytest.raises(asyncio.CancelledError):
        await starting

    assert cancelled == [True]
    # No lifespan is left set: it starts again rather than refusing as already started.
    await lifespan.start()
    await lifespan.stop()
    assert runs == ["startup", "startup"]


async def test_shutdown_error_is_raised_by_stop() -> None:
    """An exception in the shutdown is raised by `stop`."""

    @asynccontextmanager
    async def lifespan_context(_app: FastAPI) -> AsyncGenerator[None, None]:
        yield
        raise ShutdownError(SHUTDOWN_FAILURE)

    lifespan = LifespanTask(FastAPI(lifespan=lifespan_context))
    await lifespan.start()

    with pytest.raises(ShutdownError, match=SHUTDOWN_FAILURE):
        await lifespan.stop()


def echo_app() -> FastAPI:
    """Return an application with routes that report what the client sent."""
    app = FastAPI()

    @app.get("/echo")
    async def echo(request: Request) -> dict[str, object]:
        return {
            "user_agent": request.headers.get("user-agent"),
            "custom": request.headers.get(CUSTOM_HEADER),
            "client": [request.client.host, request.client.port] if request.client else None,
            "url": str(request.url),
        }

    @app.get("/redirect")
    async def redirect() -> RedirectResponse:
        return RedirectResponse("/hello")

    @app.get("/hello")
    async def hello() -> dict[str, str]:
        return GREETING

    @app.get("/fail")
    async def fail() -> None:
        raise RuntimeError(SERVER_FAILURE)

    return app


async def test_client_defaults() -> None:
    """The client targets `http://testserver`, sends the `testclient` agent and address, and exposes its app."""
    app = echo_app()

    async with KwikClient(app) as client:
        response = await client.get("/echo")

        assert client.app is app
        assert str(client.base_url).rstrip("/") == BASE_URL
        assert client.follow_redirects is True
        assert isinstance(client, httpx2.AsyncClient)

    assert response.json() == {
        "user_agent": USER_AGENT,
        "custom": None,
        "client": list(CLIENT_ADDRESS),
        "url": f"{BASE_URL}/echo",
    }


async def test_client_follows_redirects() -> None:
    """A redirect is followed by default."""
    async with KwikClient(echo_app()) as client:
        response = await client.get("/redirect")

    assert response.status_code == HTTPStatus.OK
    assert response.json() == GREETING


async def test_client_arguments_override_the_defaults() -> None:
    """Keyword arguments replace the defaults, and given headers join the default agent unless they set one."""
    async with KwikClient(
        echo_app(),
        base_url=CUSTOM_BASE_URL,
        follow_redirects=False,
        headers={CUSTOM_HEADER: "value"},
        client_address=CUSTOM_ADDRESS,
    ) as client:
        echoed = (await client.get("/echo")).json()
        redirect = await client.get("/redirect")

    assert echoed["url"] == f"{CUSTOM_BASE_URL}/echo"
    assert echoed["custom"] == "value"
    assert echoed["user_agent"] == USER_AGENT
    assert echoed["client"] == list(CUSTOM_ADDRESS)
    assert redirect.status_code == HTTPStatus.TEMPORARY_REDIRECT

    async with KwikClient(echo_app(), headers={"user-agent": CUSTOM_AGENT}) as client:
        assert (await client.get("/echo")).json()["user_agent"] == CUSTOM_AGENT


async def test_server_exceptions_propagate_by_default() -> None:
    """An exception the application raises propagates out of the request."""
    async with KwikClient(echo_app()) as client:
        with pytest.raises(RuntimeError, match=SERVER_FAILURE):
            await client.get("/fail")


async def test_server_exceptions_become_a_500_response_when_not_raised() -> None:
    """With `raise_server_exceptions=False` the request returns the 500 response."""
    async with KwikClient(echo_app(), raise_server_exceptions=False) as client:
        response = await client.get("/fail")

    assert response.status_code == HTTPStatus.INTERNAL_SERVER_ERROR


async def test_hooks_run_around_each_send() -> None:
    """Hooks, plain or async, run in order before the request and after the response, once per `send`."""
    calls: list[str] = []

    async def async_before(request: httpx2.Request) -> None:
        calls.append(f"async-before {request.url.path}")

    def before(request: httpx2.Request) -> None:
        calls.append(f"before {request.url.path}")
        request.headers[CUSTOM_HEADER] = "from-hook"

    def after(response: httpx2.Response) -> None:
        calls.append(f"after {response.status_code}")

    async def async_after(response: httpx2.Response) -> None:
        calls.append(f"async-after {response.request.url.path}")

    async with KwikClient(echo_app()) as client:
        client._before_request.extend([before, async_before])
        client._after_response.extend([after, async_after])
        response = await client.get("/echo")

    assert calls == ["before /echo", "async-before /echo", f"after {HTTPStatus.OK}", "async-after /echo"]
    assert response.json()["custom"] == "from-hook"


async def test_client_and_lifespan_work_together() -> None:
    """A client sends requests to an application whose lifespan a `LifespanTask` runs."""

    @asynccontextmanager
    async def lifespan_context(app: FastAPI) -> AsyncGenerator[None, None]:
        app.state.ready = True
        yield
        app.state.ready = False

    app = FastAPI(lifespan=lifespan_context)

    @app.get("/ready")
    async def ready(request: Request) -> dict[str, bool]:
        return {"ready": request.app.state.ready}

    lifespan = LifespanTask(app)
    await lifespan.start()
    try:
        async with KwikClient(app) as client:
            assert (await client.get("/ready")).json() == {"ready": True}
    finally:
        await lifespan.stop()

    assert app.state.ready is False
