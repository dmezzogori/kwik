"""
Helpers that keep blocking work off the event loop.

Functions:
    run_blocking: Runs a blocking callable in a worker thread and awaits its result.
"""

from __future__ import annotations

from functools import partial
from typing import TYPE_CHECKING

import anyio.to_thread

if TYPE_CHECKING:
    from collections.abc import Callable


async def run_blocking[**P, T](fn: Callable[P, T], /, *args: P.args, **kwargs: P.kwargs) -> T:
    """
    Run the blocking callable ``fn(*args, **kwargs)`` in a worker thread and return its result.

    Nothing kwik does may block the event loop, so password hashing and every other blocking call
    go through this function. The caller's context variables are visible to ``fn``, an exception
    raised by ``fn`` is raised to the awaiting caller, and the loop keeps running meanwhile.

    The call is not abandoned on cancellation: the caller is released only once ``fn`` has returned,
    because a thread cannot be interrupted.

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

    """
    return await anyio.to_thread.run_sync(partial(fn, *args, **kwargs))
