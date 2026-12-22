"""``run_blocking`` keeps blocking calls off the event loop."""

from __future__ import annotations

import asyncio
import contextvars
import threading
import time
from functools import partial
from unittest.mock import MagicMock, Mock, create_autospec, patch

import anyio
import pytest

from kwik.concurrency import run_blocking

BLOCK_SECONDS = 0.3
TICK_SECONDS = 0.01
MIN_TICKS_WHILE_BLOCKED = 5
SUM_RESULT = 6
OFFSET = 3
CONTEXT_VALUE = "from the caller"
ERROR_MESSAGE = "blocking call failed"
CANCEL_AFTER_SECONDS = 0.05
WAIT_SECONDS = 5.0
LIMITER_SENTINEL = "limiter sentinel"

caller_value: contextvars.ContextVar[str] = contextvars.ContextVar("caller_value", default="unset")


async def test_loop_keeps_ticking_while_a_call_blocks() -> None:
    """A ticker on the loop keeps ticking for the whole time a blocking call sleeps."""
    ticks = 0

    async def ticker() -> None:
        nonlocal ticks
        while True:
            await anyio.sleep(TICK_SECONDS)
            ticks += 1

    async with anyio.create_task_group() as group:
        group.start_soon(ticker)
        await anyio.sleep(TICK_SECONDS)
        ticks_before = ticks
        await run_blocking(time.sleep, BLOCK_SECONDS)
        ticks_during = ticks - ticks_before
        group.cancel_scope.cancel()
    assert ticks_during >= MIN_TICKS_WHILE_BLOCKED


async def test_runs_in_a_worker_thread() -> None:
    """The callable runs off the thread that runs the loop."""
    assert await run_blocking(threading.get_ident) != threading.get_ident()


async def test_a_coroutine_function_is_refused() -> None:
    """A coroutine function does nothing in a thread, so it is refused by name, also in a partial or as an object."""

    class AsyncCallable:
        """An object with an async `__call__`."""

        async def __call__(self) -> None:
            """Do nothing."""

    async def reset_password() -> None:
        """Do nothing."""

    for fn, name in (
        (reset_password, "reset_password"),
        (partial(reset_password), "reset_password"),
        (AsyncCallable(), "AsyncCallable"),
    ):
        with pytest.raises(TypeError, match=rf"^run_blocking needs a blocking callable.*{name} is .*: await it"):
            _ = await run_blocking(fn)


async def test_a_mock_with_the_spec_of_a_function_is_called() -> None:
    """Such a mock has a mock for its code, which must not pass for that of a coroutine function."""

    class Mailer:
        """A client with a blocking method."""

        def send(self, address: str) -> None:
            """Do nothing."""

    mocks = [create_autospec(Mailer, instance=True).send, MagicMock(spec=Mailer.send), Mock(spec=Mailer.send)]
    with patch.object(Mailer, "send", spec=True) as patched:
        for mock in (*mocks, patched):
            assert await run_blocking(mock, CONTEXT_VALUE) is mock.return_value


async def test_passes_arguments_and_returns_the_result() -> None:
    """Positional and keyword arguments reach the callable and its result comes back."""

    def add(first: int, second: int, *, offset: int) -> int:
        return first + second + offset

    assert await run_blocking(add, 1, 2, offset=OFFSET) == SUM_RESULT


async def test_context_variables_reach_the_worker_thread() -> None:
    """The caller's context variables are visible to the callable."""
    caller_value.set(CONTEXT_VALUE)
    assert await run_blocking(caller_value.get) == CONTEXT_VALUE


async def test_exceptions_propagate() -> None:
    """An exception raised by the callable is raised to the awaiting caller."""

    def failing() -> None:
        raise RuntimeError(ERROR_MESSAGE)

    with pytest.raises(RuntimeError, match=ERROR_MESSAGE):
        await run_blocking(failing)


async def test_anyio_cancellation_waits_for_the_call() -> None:
    """An AnyIO cancel scope releases the caller only after the callable has returned."""
    finished = threading.Event()

    def slow() -> None:
        time.sleep(BLOCK_SECONDS)
        finished.set()

    started = time.monotonic()
    with anyio.move_on_after(CANCEL_AFTER_SECONDS):
        await run_blocking(slow)
    elapsed = time.monotonic() - started
    assert finished.is_set()
    assert elapsed >= BLOCK_SECONDS


async def test_native_cancellation_releases_the_caller_at_once() -> None:
    """A native asyncio timeout releases the caller at once while the thread runs on to completion."""
    release = threading.Event()
    finished = threading.Event()

    def waiting() -> None:
        release.wait(WAIT_SECONDS)
        finished.set()

    started = time.monotonic()
    with pytest.raises(TimeoutError):
        async with asyncio.timeout(CANCEL_AFTER_SECONDS):
            await run_blocking(waiting)
    elapsed = time.monotonic() - started
    assert elapsed < BLOCK_SECONDS
    assert not finished.is_set()
    release.set()
    assert await run_blocking(finished.wait, WAIT_SECONDS)


async def test_native_task_cancel_releases_the_caller_at_once() -> None:
    """``task.cancel()`` ends the awaiting task at once; the thread still completes."""
    release = threading.Event()
    finished = threading.Event()

    def waiting() -> None:
        release.wait(WAIT_SECONDS)
        finished.set()

    task = asyncio.ensure_future(run_blocking(waiting))
    await anyio.sleep(CANCEL_AFTER_SECONDS)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert not finished.is_set()
    release.set()
    assert await run_blocking(finished.wait, WAIT_SECONDS)


async def test_keyword_arguments_named_like_parameters_reach_the_callable() -> None:
    """Keywords called ``fn``, ``abandon_on_cancel`` and ``limiter`` belong to the callable."""

    def echo(**kwargs: object) -> dict[str, object]:
        return kwargs

    expected = {"fn": 1, "abandon_on_cancel": 2, "limiter": LIMITER_SENTINEL}
    assert await run_blocking(echo, **expected) == expected
