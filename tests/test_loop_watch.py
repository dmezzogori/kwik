"""`watch_loop` says which line of the application blocks the event loop."""

from __future__ import annotations

import asyncio
import ctypes
import gc
import importlib
import os
import re
import signal
import subprocess
import sys
import threading
import time
import weakref
from pathlib import Path
from typing import TYPE_CHECKING, Any

import anyio
import httpx2
import pytest
import uvloop
from fastapi import APIRouter, Depends
from pydantic import ValidationError

from kwik.applications import Kwik
from kwik.concurrency import run_blocking, watch_loop
from kwik.logging import bind_request_id, logger
from kwik.settings import BaseKwikSettings
from tests.support import PLAIN_TERMINAL, running

if TYPE_CHECKING:
    from collections.abc import Generator
    from types import ModuleType

    from fastapi import FastAPI

STALL = 0.2
BLOCK = 0.7
# As often as the watch looks, and what a slow computer adds.
BEAT = 0.25
MARGIN = 1.0
THREAD = "kwik-loop"
ADVICE = "run_blocking"
HEADER = "X-Request-ID"
OWN = "from-the-client"

RETRY_LIBRARY = """
def retry(function):
    async def wrapper():
        return await function()
    wrapper.__module__ = function.__module__
    return wrapper


def fetch(seconds):
    import time
    time.sleep(seconds)
"""
# The code of an application, with a mark at each line that blocks.
APPLICATION = f"""
import asyncio
import ctypes
import time

import kwik_test_retry
from fastapi import APIRouter, Depends

from kwik.concurrency import run_blocking
from kwik.database import after_commit
from kwik.dependencies import Session

router = APIRouter()
hold_the_lock = ctypes.PyDLL(None).usleep


@router.get("/endpoint")
async def endpoint():
    time.sleep({BLOCK})  # MARK endpoint


@router.get("/library")
async def library():
    kwik_test_retry.fetch({BLOCK})  # MARK library


@router.get("/decorated")
@kwik_test_retry.retry
async def decorated():
    time.sleep({BLOCK})  # MARK decorated


async def notify():
    time.sleep({BLOCK})  # MARK after-commit


@router.get("/after-commit")
async def with_a_callback(session: Session):
    after_commit(session, notify)


async def child():
    time.sleep({BLOCK})  # MARK task


@router.get("/task")
async def with_a_task():
    await asyncio.create_task(child())


async def dependency():
    time.sleep({BLOCK})  # MARK dependency


@router.get("/dependency", dependencies=[Depends(dependency)])
async def with_a_dependency():
    pass


async def resource():
    yield
    time.sleep({BLOCK})  # MARK clean-up


@router.get("/clean-up", dependencies=[Depends(resource)])
async def with_a_resource():
    pass


@router.get("/lock")
async def lock():
    hold_the_lock({int(BLOCK * 1_000_000)})  # MARK lock


@router.get("/lock-in-a-thread")
async def lock_in_a_thread():
    await run_blocking(hold_the_lock, {int(BLOCK * 1_000_000)})
"""


@pytest.fixture
def warnings() -> Generator[list[tuple[str | None, str]], None, None]:
    """Collect the ids and the texts of the warnings about the loop."""
    collected: list[tuple[str | None, str]] = []

    def sink(message: Any) -> None:  # noqa: ANN401 - `loguru.Message` is there for type checkers alone
        if "event loop" in message.record["message"]:
            collected.append((message.record["extra"].get("request_id"), message.record["message"]))

    handler = logger.add(sink, level="WARNING")
    yield collected
    logger.remove(handler)


@pytest.fixture
def bookshop(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Generator[ModuleType, None, None]:
    """Return the module of an application that is installed in a directory `site-packages`, as in most images."""
    installed = tmp_path / "site-packages"
    (installed / "kwik_test_bookshop").mkdir(parents=True)
    (installed / "kwik_test_bookshop" / "__init__.py").touch()
    (installed / "kwik_test_bookshop" / "api.py").write_text(APPLICATION)
    (installed / "kwik_test_retry.py").write_text(RETRY_LIBRARY)
    monkeypatch.syspath_prepend(installed)
    yield importlib.import_module("kwik_test_bookshop.api")
    for name in ("kwik_test_bookshop.api", "kwik_test_bookshop", "kwik_test_retry"):
        del sys.modules[name]


def threads() -> list[threading.Thread]:
    """Return the threads that watch a loop."""
    return [thread for thread in threading.enumerate() if thread.name == THREAD]


def build(settings: BaseKwikSettings, router: APIRouter, **changes: object) -> FastAPI:
    """Return an application that watches its loop."""
    given = {"EVENT_LOOP_STALL_SECONDS": STALL, "REQUEST_ID_HEADER": HEADER} | changes
    return Kwik(settings=BaseKwikSettings.model_validate(settings.model_dump() | given), api_router=router).app


async def get(app: FastAPI, path: str) -> None:
    """Send a request with an id, and wait until the watch has seen the end of it."""
    async with httpx2.AsyncClient(transport=httpx2.ASGITransport(app=app), base_url="http://app/api/v1") as client:
        await client.get(path, headers={HEADER: OWN})
    await asyncio.sleep(2 * BEAT)


# --- which line -------------------------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("path", "function"),
    [
        ("endpoint", "endpoint"),
        ("library", "library"),
        ("decorated", "decorated"),
        ("after-commit", "notify"),
        ("task", "child"),
        ("dependency", "dependency"),
        ("clean-up", "resource"),
    ],
)
async def test_the_line_is_one_of_the_application(
    settings: BaseKwikSettings,
    bookshop: ModuleType,
    warnings: list[tuple[str | None, str]],
    path: str,
    function: str,
) -> None:
    """And not one of a library or of Python, wherever in a request the code is. There is one warning, with the id."""
    app = build(settings, bookshop.router)
    async with running(app):
        await get(app, f"/{path}")

    marked = [number for number, line in enumerate(APPLICATION.splitlines(), 1) if line.endswith(f"# MARK {path}")]
    ((request_id, text),) = warnings
    assert f" at kwik_test_bookshop.api.{function}:{marked[0]}," in text
    assert ADVICE in text
    assert request_id == OWN


@pytest.mark.parametrize("path", ["lock", "lock-in-a-thread"])
async def test_who_keeps_the_lock_of_the_interpreter_needs_a_process(
    settings: BaseKwikSettings, bookshop: ModuleType, warnings: list[tuple[str | None, str]], path: str
) -> None:
    """As a slow regular expression. No other thread runs meanwhile, so another thread would not help."""
    app = build(settings, bookshop.router)
    async with running(app):
        await get(app, f"/{path}")

    ((_, text),) = warnings
    assert ADVICE not in text
    assert "process" in text
    assert "lock of the interpreter" in text


async def test_a_thread_that_comes_too_late(
    warnings: list[tuple[str | None, str]], monkeypatch: pytest.MonkeyPatch
) -> None:
    """When the lock is free again, the loop may go on before the thread has looked. Then the loop says it."""
    monkeypatch.setattr("kwik._loop_watch._Watch.look", lambda _: None)
    async with watch_loop(stall_seconds=STALL):
        await asyncio.sleep(0)
        block()
        await asyncio.sleep(2 * BEAT)
    ((_, text),) = warnings
    assert ADVICE not in text
    assert "lock of the interpreter" in text


def block(seconds: float = BLOCK) -> None:
    """Block, as code that is in no named package."""
    time.sleep(seconds)


async def block_first() -> None:
    """Block, as a dependency that another package of the application has."""
    block()


async def test_another_package_of_the_application(
    settings: BaseKwikSettings, bookshop: ModuleType, warnings: list[tuple[str | None, str]]
) -> None:
    """It has no endpoint, so kwik does not know it. The line is not taken for one of FastAPI, which calls it."""
    router = APIRouter(dependencies=[Depends(block_first)])
    router.include_router(bookshop.router)
    app = build(settings, router, EXPOSE_DOCS=True)
    async with running(app):
        await get(app, "/lock-in-a-thread")
    assert f" at {__name__}.block:" in warnings[0][1]


async def test_without_a_named_package_it_is_the_innermost_line_of_no_framework(
    warnings: list[tuple[str | None, str]],
) -> None:
    """Neither `time`, nor `asyncio`, nor kwik."""
    async with watch_loop(stall_seconds=STALL):
        await asyncio.sleep(0)
        block()
        await asyncio.sleep(2 * BEAT)
    ((request_id, text),) = warnings
    assert f" at {__name__}.block:" in text
    assert request_id is None


async def test_a_named_package(warnings: list[tuple[str | None, str]], bookshop: ModuleType) -> None:
    """For a worker of tasks, which has no routes to look at."""
    async with watch_loop(stall_seconds=STALL, packages={"kwik_test_bookshop.tasks"}):
        await bookshop.endpoint()
        with bind_request_id("of-the-task"):
            await asyncio.create_task(bookshop.child())
        await asyncio.sleep(2 * BEAT)
    first, second = warnings
    assert "kwik_test_bookshop.api.endpoint:" in first[1]
    assert second[0] == "of-the-task"


async def test_only_libraries_are_running(warnings: list[tuple[str | None, str]]) -> None:
    """There is no line then: a callback of Python itself blocks here."""
    async with watch_loop(stall_seconds=STALL, packages={"kwik_test_bookshop"}):
        await asyncio.sleep(0)
        asyncio.get_running_loop().call_soon(subprocess.run, ["sleep", str(BLOCK)])
        await asyncio.sleep(BLOCK + 2 * BEAT)
    ((_, text),) = warnings
    assert "no code of the application was running" in text
    assert " at " not in text


async def one_of_many() -> None:
    """Take a little time again and again, and give way, as many requests at once do."""
    for _ in range(3):
        block(0.003)
        await asyncio.sleep(0)


async def test_a_loop_with_too_much_to_do_is_not_blocked(
    warnings: list[tuple[str | None, str]], monkeypatch: pytest.MonkeyPatch
) -> None:
    """No line is to blame, and a thread would not help. It is said once in a while, and not for each time."""
    async with watch_loop(stall_seconds=STALL):
        for _ in range(2):
            await asyncio.sleep(2 * BEAT)
            await asyncio.gather(*(one_of_many() for _ in range(150)))
        await asyncio.sleep(2 * BEAT)
        ((_, text),) = warnings
        assert "no single call blocks it" in text
        assert " at " not in text
        assert ADVICE not in text

        monkeypatch.setattr("kwik._loop_watch._BUSY_SECONDS", 0)
        await asyncio.gather(*(one_of_many() for _ in range(150)))
        await asyncio.sleep(2 * BEAT)
        assert len(warnings) > 1

        warnings.clear()
        block()
        await asyncio.sleep(2 * BEAT)
        assert f" at {__name__}.block:" in warnings[0][1]


async def test_many_short_callbacks_do_not_block_it_either(warnings: list[tuple[str | None, str]]) -> None:
    """They belong to no task."""
    loop = asyncio.get_running_loop()
    async with watch_loop(stall_seconds=STALL):
        await asyncio.sleep(2 * BEAT)
        for _ in range(300):
            loop.call_soon(block, 0.003)
        await asyncio.sleep(2 * BEAT)
    ((_, text),) = warnings
    assert "no single call blocks it" in text


# --- when -------------------------------------------------------------------------------------------------------------


async def test_the_warning_comes_while_it_blocks(warnings: list[tuple[str | None, str]]) -> None:
    """Something that blocks for ever would have none otherwise."""
    async with watch_loop(stall_seconds=STALL):
        await asyncio.sleep(0)
        block(STALL + BEAT + MARGIN)
        assert len(warnings) == 1


async def test_each_stall_has_one_warning(warnings: list[tuple[str | None, str]]) -> None:
    """However long it is."""
    async with watch_loop(stall_seconds=STALL):
        for seconds in (BLOCK, 2 * BLOCK):
            await asyncio.sleep(2 * BEAT)
            block(seconds)
        await asyncio.sleep(2 * BEAT)
    assert len(warnings) == 1 + 1


async def test_what_is_short_has_none(warnings: list[tuple[str | None, str]]) -> None:
    """Nor has a loop that waits."""
    async with watch_loop(stall_seconds=BLOCK):
        for _ in range(3):
            block(STALL)
            await asyncio.sleep(BEAT)
        await asyncio.sleep(2 * BLOCK)
    assert not warnings


def test_a_loop_that_does_not_run_is_not_blocked(warnings: list[tuple[str | None, str]]) -> None:
    """As the one of a test session between two tests. Later it is watched again."""
    loop = asyncio.new_event_loop()
    lags: list[float] = []
    try:
        watch = watch_loop(stall_seconds=STALL, on_lag=lags.append)
        loop.run_until_complete(watch.__aenter__())
        time.sleep(BLOCK)
        loop.run_until_complete(asyncio.sleep(2 * BEAT))
        assert not warnings
        assert max(lags) < STALL

        async def blocks() -> None:
            block()

        loop.run_until_complete(blocks())
        loop.run_until_complete(watch.__aexit__(None, None, None))
        assert len(warnings) == 1
    finally:
        loop.close()
    assert not threads()


def test_a_loop_that_is_closed_without_an_end() -> None:
    """Nobody ends the watch then, so its thread ends by itself."""
    loop = asyncio.new_event_loop()
    watch = watch_loop(stall_seconds=STALL)
    loop.run_until_complete(watch.__aenter__())
    (thread,) = threads()
    for task in asyncio.all_tasks(loop):
        task.cancel()
    loop.run_until_complete(asyncio.sleep(0))
    loop.close()
    thread.join(BEAT + MARGIN)
    assert not thread.is_alive()


# --- the end ----------------------------------------------------------------------------------------------------------


async def test_nothing_is_left() -> None:
    """After the block, after an error in it, and after a cancellation."""
    tasks = asyncio.all_tasks()

    async with watch_loop():
        assert len(threads()) == 1
    assert not threads()

    with pytest.raises(LookupError):
        async with watch_loop():
            raise LookupError
    assert not threads()

    with anyio.move_on_after(STALL) as scope:
        async with watch_loop():
            await asyncio.sleep(BLOCK)
    assert scope.cancelled_caught
    assert not threads()
    assert asyncio.all_tasks() == tasks


async def test_the_lag_for_metrics(warnings: list[tuple[str | None, str]]) -> None:
    """It comes four times a second, in seconds."""
    lags: list[float] = []
    async with watch_loop(stall_seconds=STALL, on_lag=lags.append):
        await asyncio.sleep(3.5 * BEAT)
        assert 1 <= len(lags) <= 1 + 1 + 1
        block()
        await asyncio.sleep(2 * BEAT)
    assert min(lags) >= 0
    assert BLOCK - BEAT <= max(lags) < BLOCK + MARGIN
    assert len(warnings) == 1


async def test_a_function_for_the_lag_that_fails(loguru_messages: list[str]) -> None:
    """It is told once, and called no more. The watch goes on."""
    calls = 0

    def fails(_: float) -> None:
        nonlocal calls
        calls += 1
        raise LookupError("no such metric")  # noqa: EM101, TRY003

    async with watch_loop(stall_seconds=STALL, on_lag=fails):
        await asyncio.sleep(3 * BEAT)
        block()
        await asyncio.sleep(2 * BEAT)
    text = "".join(loguru_messages)
    assert calls == 1
    assert text.count("LookupError: no such metric") == 1
    assert "The event loop has been blocked" in text


async def lag_in_a_coroutine(_: float) -> None:
    """Would never be awaited."""


@pytest.mark.parametrize(
    ("arguments", "error", "message"),
    [
        ({"stall_seconds": 0}, ValueError, "stall_seconds"),
        ({"stall_seconds": -1}, ValueError, "stall_seconds"),
        ({"stall_seconds": float("nan")}, ValueError, "stall_seconds"),
        ({"on_lag": lag_in_a_coroutine}, TypeError, "lag_in_a_coroutine"),
    ],
)
def test_arguments_that_cannot_be(arguments: dict[str, Any], error: type[Exception], message: str) -> None:
    """The call says so, and not the block."""
    with pytest.raises(error, match=message):
        watch_loop(**arguments)


class Large:
    """Something that is to go with its request, as a large body."""


def block_with(large: Large) -> weakref.ref[Large]:
    """Block with a value at hand."""
    block()
    return weakref.ref(large)


async def test_no_value_of_a_request_is_kept(warnings: list[tuple[str | None, str]]) -> None:
    """The thread has looked at the functions that had it."""
    async with watch_loop(stall_seconds=STALL):
        await asyncio.sleep(0)
        large = await asyncio.create_task(run_in_a_task())
        await asyncio.sleep(2 * BEAT)
        assert len(warnings) == 1
        gc.collect()
        assert large() is None


async def run_in_a_task() -> weakref.ref[Large]:
    """Block as a request does."""
    large = Large()
    return block_with(large)


# --- the setting ------------------------------------------------------------------------------------------------------


@pytest.mark.parametrize("value", [None, "off", ""])
async def test_without_the_setting_nobody_watches(settings: BaseKwikSettings, value: str | None) -> None:
    """There is no thread more than before."""
    async with running(build(settings, APIRouter(), EVENT_LOOP_STALL_SECONDS=value)):
        assert not threads()


async def test_the_watch_ends_with_the_application(settings: BaseKwikSettings) -> None:
    """Its thread is there from the start to the end."""
    async with running(build(settings, APIRouter())):
        assert len(threads()) == 1
    assert not threads()


@pytest.mark.parametrize("value", ["0", "-1", "often"])
def test_a_time_that_cannot_be(value: str) -> None:
    """The start says so."""
    with pytest.raises(ValidationError, match="EVENT_LOOP_STALL_SECONDS"):
        BaseKwikSettings(EVENT_LOOP_STALL_SECONDS=value)


SERVED = f"""
import sys
import time

from fastapi import APIRouter

from kwik import Kwik
from kwik.settings import BaseKwikSettings

router = APIRouter()


@router.get("/loop")
async def loop():
    return "uvloop" in sys.modules


@router.get("/block")
async def block():
    time.sleep({BLOCK})


app = Kwik(settings=BaseKwikSettings(), api_router=router).app
"""
SERVER_TIMEOUT = 60


def test_under_a_server(tmp_path: Path) -> None:
    """Uvicorn takes uvloop, whose callbacks have no frame of Python."""
    (tmp_path / "main.py").write_text(SERVED)
    environment = os.environ | {
        "KWIK_EVENT_LOOP_STALL_SECONDS": str(STALL),
        "KWIK_REQUEST_ID_HEADER": HEADER,
        "KWIK_POSTGRES_SERVER": "127.0.0.1",
        "KWIK_POSTGRES_PORT": "1",
        **PLAIN_TERMINAL,
    }
    log = tmp_path / "output"
    with log.open("wb") as output:
        process = subprocess.Popen(  # noqa: S603 - a program of this environment
            [Path(sys.executable).with_name("uvicorn"), "main:app", "--port", "0"],
            cwd=tmp_path,
            env=environment,
            stdout=output,
            stderr=subprocess.STDOUT,
        )
    try:
        deadline = time.monotonic() + SERVER_TIMEOUT
        while not (found := re.search(r"running on (http://127\.0\.0\.1:\d+)", log.read_text())):
            assert time.monotonic() < deadline, log.read_text()
            time.sleep(0.05)
        with httpx2.Client(base_url=f"{found[1]}/api/v1") as client:
            assert client.get("/loop").json() is True
            client.get("/block", headers={HEADER: OWN})
    finally:
        process.send_signal(signal.SIGTERM)
        process.wait(SERVER_TIMEOUT)
    text = log.read_text()
    line = SERVED.splitlines().index(f"    time.sleep({BLOCK})") + 1
    assert re.search(rf"WARNING .* {OWN} \| The event loop has been blocked .* at main\.block:{line},", text), text
    assert text.count("The event loop") == 1, text


def test_what_has_started_the_loop_does_not_block_it(warnings: list[tuple[str | None, str]]) -> None:
    """No frame of the program around the loop is taken for the code that blocks."""

    async def wait() -> None:
        async with watch_loop(stall_seconds=STALL, packages={__name__}):
            await asyncio.sleep(0)
            asyncio.get_running_loop().call_soon(time.sleep, BLOCK)
            await run_blocking(ctypes.CDLL(None).usleep, 1)
            await asyncio.sleep(BLOCK + 2 * BEAT)

    for run in (asyncio.run, uvloop.run):
        warnings.clear()
        run(wait())
        ((_, text),) = warnings
        assert "no code of the application was running" in text
