"""``run_blocking`` keeps blocking calls off the event loop."""

from __future__ import annotations

import contextvars
import threading
import time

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
