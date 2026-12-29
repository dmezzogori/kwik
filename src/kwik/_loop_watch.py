"""
What looks whether the event loop answers, and says which line keeps it from that.

A task on the loop notes when it is due again. A thread looks at that note: when the task is late, something blocks the
loop, and the thread can still see what, in the frames of the loop's thread. Only code that keeps the lock of the
interpreter stops both. Then whoever comes first afterwards says so.

The task is late too when the loop only has very much to do. So the thread looks twice, and names a line only when the
same call runs both times.
"""

from __future__ import annotations

import asyncio
import sys
import threading
import time
from contextlib import asynccontextmanager
from typing import TYPE_CHECKING, Final

import anyio

from kwik._callables import describe_callable, is_coroutine_callable
from kwik.logging import _bound_id, bind_request_id, logger

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator, Callable, Collection, Iterator
    from contextlib import AbstractAsyncContextManager
    from types import FrameType

# How often the task runs, and at least how often the thread looks.
_LOOK_SECONDS: Final = 0.25
# A look is this much later than the moment that it is for, or it would come too early by a hair.
_LATER_SECONDS: Final = 0.005
# How often the log says at most that the loop has too much to do.
_BUSY_SECONDS = 60.0
# How long the end waits for the thread, which may be writing a warning.
_END_SECONDS: Final = 1.0

_THREAD_NAME: Final = "kwik-loop"
_HANDBOOK_SECTION: Final = "https://davide.mezzogori.com/kwik/operations/#blocked-loop"

# What runs the code of an application, and is not looked for.
FRAMEWORKS: Final = frozenset({"kwik", "asyncio", "uvicorn", "starlette", "fastapi", "anyio"})
# The functions in which a loop runs. What is outside of them has started the loop, and waits for its end.
_LOOPS: Final = frozenset(
    {("asyncio.events", "_run"), ("asyncio.base_events", "run_forever"), ("asyncio.runners", "run")}
)


def watch_loop(
    *,
    stall_seconds: float = 1.0,
    packages: Collection[str] = (),
    on_lag: Callable[[float], None] | None = None,
) -> AbstractAsyncContextManager[None]:
    """
    Log a warning when something blocks the event loop, while the block runs.

    Nothing else runs on the loop meanwhile: no other request, no task. The warning comes while the loop is still
    blocked, once for each time, with the line that blocks and the id of the request. An application has this with the
    setting ``EVENT_LOOP_STALL_SECONDS``; this function is for a worker of tasks, and for metrics.

    A loop that is late because it has more to do than it can, without a single call that is long, has another warning,
    without a line and at most once a minute.

    Code that keeps the lock of the interpreter, as a slow regular expression does, stops the thread that looks too. The
    warning comes afterwards then, and says so.

    Parameters
    ----------
    stall_seconds : float
        How long the loop may not answer.
    packages : Collection[str]
        The packages of the application, such as ``{"myapp"}``. The line is the innermost one in them. Without them, or
        when none of them is running, it is the innermost one that is not of Python, kwik or the server.
    on_lag : Callable[[float], None], optional
        Called on the loop four times a second, with how many seconds the loop was late. When it raises, that is
        logged, and it is not called again.

    Returns
    -------
    AbstractAsyncContextManager[None]
        A context manager for ``async with``. Its end leaves neither a thread nor a task.

    Raises
    ------
    ValueError
        When `stall_seconds` is not positive.
    TypeError
        When `on_lag` is a coroutine function, which nobody would await.

    """
    if not stall_seconds > 0:
        msg = f"stall_seconds must be a positive number of seconds, not {stall_seconds}"
        raise ValueError(msg)
    if on_lag is not None and is_coroutine_callable(on_lag):
        msg = f"on_lag must be a plain function, and {describe_callable(on_lag)} is a coroutine function"
        raise TypeError(msg)
    return _watching(stall_seconds, frozenset(name.partition(".")[0] for name in packages), on_lag)


@asynccontextmanager
async def _watching(
    stall_seconds: float, packages: frozenset[str], on_lag: Callable[[float], None] | None
) -> AsyncGenerator[None, None]:
    """Watch the running loop around the block."""
    watch = _Watch(asyncio.get_running_loop(), stall_seconds, packages, on_lag)
    task = asyncio.create_task(watch.beat(), name=_THREAD_NAME)
    thread = threading.Thread(target=watch.look, name=_THREAD_NAME, daemon=True)
    thread.start()
    try:
        yield
    finally:
        watch.ended.set()
        task.cancel()
        with anyio.CancelScope(shield=True):
            await asyncio.wait([task])
        # On the loop, since another thread for it would stay. It ends at once, unless it is writing.
        thread.join(_END_SECONDS)


class _Watch:
    """The note of the task, and what the thread makes of it."""

    def __init__(
        self,
        loop: asyncio.AbstractEventLoop,
        stall_seconds: float,
        packages: frozenset[str],
        on_lag: Callable[[float], None] | None,
    ) -> None:
        """Watch `loop`, which runs in this thread."""
        self.ended = threading.Event()
        self._loop = loop
        self._loop_thread = threading.get_ident()
        self._stall = stall_seconds
        self._packages = packages
        self._on_lag = on_lag
        self._due = time.monotonic() + _LOOK_SECONDS
        # The time for which nothing is left to say. Both the task and the thread look at it and set it.
        self._settled: float | None = None
        # The time that has passed while the loop did not run, so that the task was not late.
        self._passed: float | None = None
        self._lock = threading.Lock()
        # What ran when the task was half as late as it may be: one frame, or none when the loop only waited.
        self._ran: list[FrameType] | None = None
        self._told_busy_at: float | None = None

    def _settle(self, due: float) -> bool:
        """Return whether nobody has said anything yet about the task that was due then, and note that it is done."""
        with self._lock:
            is_first = self._settled != due
            self._settled = due
        return is_first

    async def beat(self) -> None:
        """Note when this is due again, over and over, and tell how late it was."""
        while True:
            self._due = due = time.monotonic() + _LOOK_SECONDS
            await asyncio.sleep(_LOOK_SECONDS)
            late = max(time.monotonic() - due, 0.0)
            # The thread looks as soon as the time is over. If it has not come to that by now, nothing let it run.
            if late > self._stall + _LOOK_SECONDS and self._settle(due):
                _warn(late, None, is_locked=True)
            if self._passed != due:
                self._tell(late)

    def _tell(self, late: float) -> None:
        """Give the lag to the function of the application."""
        if self._on_lag is None:
            return
        try:
            self._on_lag(late)
        except Exception:  # noqa: BLE001 - what is wrong with the metrics must not end the watch
            logger.exception("on_lag of watch_loop failed, and is not called again")
            self._on_lag = None

    def look(self) -> None:
        """Look whether the task is late, until the watch ends or the loop is closed."""
        overslept = 0.0
        while not self._loop.is_closed():
            due = self._due
            now = time.monotonic()
            late = now - due
            if not self._loop.is_running():
                # As the loop of a test session between two tests: whoever waits for it is not blocked.
                self._passed = due
                self._settle(due)
            elif late > self._stall:
                if self._settle(due):
                    self._say_why(late, is_locked=overslept > self._stall / 2)
            elif late > self._stall / 2:
                if self._ran is None:
                    self._ran = self._frames()[-1:]
            else:
                # A frame keeps the values of its function.
                self._ran = None
            pause = self._pause(due, now)
            if self.ended.wait(pause):
                return
            overslept = time.monotonic() - now - pause

    def _say_why(self, late: float, *, is_locked: bool) -> None:
        """Log what blocks the loop, or that nothing does."""
        frames = self._frames()
        if self._ran is None or frames[-1:] == self._ran:
            self._warn_with_line(late, frames, is_locked=is_locked)
        else:
            self._warn_of_much_to_do(late)

    def _pause(self, due: float, now: float) -> float:
        """Return how long to sleep: until the next look at the task, but not for long, since the loop may be closed."""
        if self._settled == due:
            return _LOOK_SECONDS
        # Half of the time first, and then the whole.
        limit = self._stall / 2 if now - due <= self._stall / 2 else self._stall
        return min(max(due + limit - now, 0) + _LATER_SECONDS, _LOOK_SECONDS)

    def _frames(self) -> list[FrameType]:
        """
        Return the frames of what the loop runs at this moment, from the innermost one.

        The last one is that of the coroutine of a task, or of a callback. It is the same one as long as this runs.
        """
        # There is no other way to look at another thread.
        return list(_frames_in_loop(sys._current_frames().get(self._loop_thread)))  # noqa: SLF001

    def _warn_with_line(self, late: float, frames: list[FrameType], *, is_locked: bool) -> None:
        """Log what blocks the loop, with the id of the request."""
        task = asyncio.current_task(self._loop)
        request_id = None if task is None else task.get_context().get(_bound_id)
        place = self._find_place(frames)
        if request_id is None:
            _warn(late, place, is_locked=is_locked)
            return
        with bind_request_id(request_id):
            _warn(late, place, is_locked=is_locked)

    def _warn_of_much_to_do(self, late: float) -> None:
        """Log that the loop is late although nothing blocks it, but not each time: it may be so for hours."""
        now = time.monotonic()
        if self._told_busy_at is not None and now - self._told_busy_at < _BUSY_SECONDS:
            return
        self._told_busy_at = now
        logger.warning(
            "The event loop is more than {:.1f} s late, and no single call blocks it: this process has more to do than "
            "it can. See {}",
            late,
            _HANDBOOK_SECTION,
        )

    def _find_place(self, frames: list[FrameType]) -> str | None:
        """Return the line of the application that blocks, or None when there is none."""
        others = FRAMEWORKS | sys.stdlib_module_names
        fallback: FrameType | None = None
        for frame in frames:
            package = _module_of(frame).partition(".")[0]
            if package in self._packages:
                return _describe_frame(frame)
            if fallback is None and package not in others:
                fallback = frame
        return None if fallback is None else _describe_frame(fallback)


def _module_of(frame: FrameType) -> str:
    """Return the name of the module whose code runs in a frame."""
    return str(frame.f_globals.get("__name__", ""))


def _describe_frame(frame: FrameType) -> str:
    """Return the module, the function and the line of a frame."""
    return f"{_module_of(frame)}.{frame.f_code.co_qualname}:{frame.f_lineno}"


def _frames_in_loop(innermost: FrameType | None) -> Iterator[FrameType]:
    """Return the frames from the innermost one to the loop."""
    frame = innermost
    while frame is not None and (_module_of(frame), frame.f_code.co_name) not in _LOOPS:
        yield frame
        frame = frame.f_back


def _warn(late: float, place: str | None, *, is_locked: bool) -> None:
    """Log one warning. `is_locked` says that no other thread could run either."""
    if is_locked:
        where = "" if place is None else f" at {place}"
        logger.warning(
            "The event loop was blocked for {:.1f} s{}, and no other thread could run either: something kept the lock "
            "of the interpreter, on the loop or in a thread, as a slow regular expression does, or the process got no "
            "processor time. Give such work to another process or to a task queue. See {}",
            late,
            where,
            _HANDBOOK_SECTION,
        )
    elif place is None:
        logger.warning(
            "The event loop has been blocked for more than {:.1f} s, and no code of the application was running. See "
            "{}",
            late,
            _HANDBOOK_SECTION,
        )
    else:
        logger.warning(
            "The event loop has been blocked for more than {:.1f} s at {}, and everything else in this process waits. "
            "Give the call to kwik.concurrency.run_blocking. See {}",
            late,
            place,
            _HANDBOOK_SECTION,
        )
