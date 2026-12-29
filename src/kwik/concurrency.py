"""
Helpers that keep blocking work off the event loop.

Functions:
    run_blocking: Runs a blocking callable in a worker thread and awaits its result.
    watch_loop: Logs a warning, with the line, when something blocks the event loop.
"""

from __future__ import annotations

import os
from functools import partial
from typing import TYPE_CHECKING

import anyio
import anyio.to_thread
from anyio.lowlevel import RunVar

from kwik._callables import describe_callable, is_coroutine_callable
from kwik._loop_watch import watch_loop

if TYPE_CHECKING:
    from collections.abc import Callable

# One for each event loop: a limiter belongs to the loop it is used on, and each run of an `AsyncRunner` has its own.
_password_limiter: RunVar[anyio.CapacityLimiter] = RunVar("kwik_password_limiter")


async def run_blocking[**P, T](fn: Callable[P, T], /, *args: P.args, **kwargs: P.kwargs) -> T:
    """
    Run the blocking callable ``fn(*args, **kwargs)`` in a worker thread and return its result.

    Nothing kwik does may block the event loop, so every blocking call goes through this function; only
    the hashing of passwords has threads of its own. The caller's context variables are visible to
    ``fn``, an exception raised by ``fn`` is raised to the awaiting caller, and the loop keeps running
    meanwhile.

    This is for calls that wait, as those of a sync HTTP client, or that free the interpreter's lock while they work, as
    bcrypt does. A computation in Python holds the lock: its thread takes turns with the event loop, and several at once
    make every other request of the process wait. Give such work to a task queue (`kwik.runner.AsyncRunner` is for its
    tasks) or to a process (``loop.run_in_executor`` with a ``concurrent.futures.ProcessPoolExecutor``).

    The call runs on AnyIO's default thread limiter, shared with FastAPI's sync handlers and every
    other ``anyio.to_thread`` user in the process.

    A thread cannot be interrupted, so the call is not abandoned on cancellation, with one
    qualification. An AnyIO cancel scope (``move_on_after``, a task group) releases the caller only
    once ``fn`` has returned. A native asyncio ``task.cancel()`` or ``asyncio.timeout`` releases the
    caller at once, while the thread runs on to completion and keeps its limiter token until then.

    Parameters
    ----------
    fn : Callable
        The blocking callable.
    *args, **kwargs
        Arguments for ``fn``.

    Returns
    -------
    T
        What ``fn`` returned.

    Raises
    ------
    TypeError
        When ``fn`` is a coroutine function, or an object whose ``__call__`` is one, also in a
        ``functools.partial``: the thread would only make a coroutine that nothing runs.

    """
    if is_coroutine_callable(fn):
        msg = (
            f"run_blocking needs a blocking callable, and {describe_callable(fn)} is a coroutine function "
            "or an object with an async __call__: await it instead"
        )
        raise TypeError(msg)
    return await anyio.to_thread.run_sync(partial(fn, *args, **kwargs))


async def _run_password_function[**P, T](fn: Callable[P, T], /, *args: P.args, **kwargs: P.kwargs) -> T:
    """
    Run a function that computes a password hash in a worker thread, as `run_blocking` does, with a limit of its own.

    bcrypt occupies a processor for a fifth of a second. More of them at once than there are processors finish no
    sooner, and in the threads that all blocking calls share they would keep the others waiting.
    """
    try:
        limiter = _password_limiter.get()
    except LookupError:
        # From Python 3.13 on, the processors that this process may use.
        limiter = anyio.CapacityLimiter(getattr(os, "process_cpu_count", os.cpu_count)() or 1)
        _password_limiter.set(limiter)
    return await anyio.to_thread.run_sync(partial(fn, *args, **kwargs), limiter=limiter)


__all__ = ["run_blocking", "watch_loop"]
