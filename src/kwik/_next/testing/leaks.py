"""
What a test, or the lifespan of an application, left running: asyncio tasks, and threads.

A task that a test leaves goes on during the next tests, whose results it changes, and may write to the database for
real. `TaskCheck` and `LeakCheck` describe what is left after a short grace period, and cancel the tasks.
"""

from __future__ import annotations

import asyncio
import threading
from contextvars import ContextVar
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from collections.abc import Callable, Collection

# How long a thread or task may still take to end after the test or the lifespan it belongs to, and how often that is
# checked, in seconds. Only what was left running is waited for.
_LEAK_GRACE = 1.0
_LEAK_POLL = 0.01

# The lifespan that this code is part of, or None: set in the context of the lifespan's task, and so in that of every
# task the lifespan starts, at any time.
current_lifespan: ContextVar[object | None] = ContextVar("kwik_lifespan", default=None)


class TaskCheck:
    """
    The asyncio tasks that were started after the check was created and still run.

    Those of the lifespan of an application do not count.
    """

    def __init__(self) -> None:
        """Take note of what runs now."""
        self._tasks = frozenset(asyncio.all_tasks())

    async def problems(self) -> list[str]:
        """Describe what the test left running after a short grace period, and cancel its tasks."""
        await wait_until(lambda: not (self._running_threads() or self._running_tasks()))
        return await describe_leftovers("the test", self._running_threads(), self._running_tasks())

    def _running_threads(self) -> list[threading.Thread]:
        """Return the threads that count and are alive: none."""
        return []

    def _running_tasks(self) -> list[asyncio.Task[object]]:
        """Return the tasks that count and are not done."""
        known = self._tasks | {asyncio.current_task()}
        return [
            task
            for task in asyncio.all_tasks()
            if task not in known and task.get_context().get(current_lifespan) is None
        ]


class LeakCheck(TaskCheck):
    """The same with threads, except for those of the lifespans and those whose name starts with an allowed prefix."""

    def __init__(
        self, *, lifespan_threads: Callable[[], set[threading.Thread]], allowed_thread_prefixes: tuple[str, ...]
    ) -> None:
        """Take note of what runs now; `lifespan_threads` returns the threads that lifespans started until then."""
        super().__init__()
        self._threads = frozenset(threading.enumerate())
        self._lifespan_threads = lifespan_threads
        self._allowed_thread_prefixes = allowed_thread_prefixes

    def _running_threads(self) -> list[threading.Thread]:
        """Return the threads that count and are alive."""
        known = self._threads | self._lifespan_threads()
        return [
            thread
            for thread in threading.enumerate()
            if thread not in known and not thread.name.startswith(self._allowed_thread_prefixes)
        ]


async def wait_until(condition: Callable[[], bool]) -> None:
    """Return when `condition` holds, or after the grace period."""
    loop = asyncio.get_running_loop()
    deadline = loop.time() + _LEAK_GRACE
    while not condition() and loop.time() < deadline:  # noqa: ASYNC110 - threads and tasks have no common event
        await asyncio.sleep(_LEAK_POLL)


async def describe_leftovers(
    owner: str, threads: Collection[threading.Thread], tasks: Collection[asyncio.Task[object]]
) -> list[str]:
    """Describe the threads and tasks that `owner` left running, and cancel the tasks."""
    problems: list[str] = []
    if threads:
        names = sorted(thread.name for thread in threads)
        problems.append(
            f"{owner} started threads that are still running: {names}. Stop them, or add the start of their names to "
            "the kwik_allowed_thread_prefixes fixture"
        )
    if tasks:
        problems.append(f"{owner} started asyncio tasks that are still pending: {_task_names(tasks)}")
        for task in tasks:
            task.cancel()
        _, pending = await asyncio.wait(tasks, timeout=_LEAK_GRACE)
        if pending:
            problems.append(
                "tasks that go on after they were cancelled may now write to the worker's database: "
                f"{_task_names(pending)}"
            )
    return problems


def _task_names(tasks: Collection[asyncio.Task[object]]) -> list[str]:
    """Return the name of each task with the qualified name of the coroutine it runs."""
    coroutines = [(task.get_name(), task.get_coro()) for task in tasks]
    return sorted(f"{name} ({getattr(coroutine, '__qualname__', repr(coroutine))})" for name, coroutine in coroutines)


__all__ = ["LeakCheck", "TaskCheck", "current_lifespan", "describe_leftovers", "wait_until"]
