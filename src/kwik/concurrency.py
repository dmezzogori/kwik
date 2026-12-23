"""
Helpers that keep blocking work off the event loop.

Functions:
    run_blocking: Runs a blocking callable in a worker thread and awaits its result.
"""

from __future__ import annotations

from functools import partial
from typing import TYPE_CHECKING

import anyio.to_thread

from kwik._callables import describe_callable, is_coroutine_callable

if TYPE_CHECKING:
    from collections.abc import Callable


async def run_blocking[**P, T](fn: Callable[P, T], /, *args: P.args, **kwargs: P.kwargs) -> T:
    """
    Run the blocking callable ``fn(*args, **kwargs)`` in a worker thread and return its result.

    Nothing kwik does may block the event loop, so password hashing and every other blocking call
    go through this function. The caller's context variables are visible to ``fn``, an exception
    raised by ``fn`` is raised to the awaiting caller, and the loop keeps running meanwhile.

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


__all__ = ["run_blocking"]
