"""
Run an application's lifespan in a task of its own, for tests.

An application's lifespan may hold an `anyio` task group or cancel scope across its ``yield``, and those must be
entered and left by the same task. A fixture's setup and teardown can run in different tasks, so `LifespanTask` enters
and leaves the lifespan inside one task that it owns.
"""

import asyncio
from typing import TYPE_CHECKING

from kwik._state import serving

if TYPE_CHECKING:
    from fastapi import FastAPI

# How long `LifespanTask.start` waits for the startup to finish, in seconds. A lifespan that checks the database is
# itself bounded to a few seconds, and a container-backed database on a loaded runner can be slower to answer, so the
# limit is several times that bound: a slow startup passes, and one that never finishes fails the test with a clear
# error well before the test runner's own limit.
STARTUP_TIMEOUT = 30.0


class LifespanTask:
    """
    Run ``app.router.lifespan_context(app)`` in a task of its own, where the application serves as it does on a server.

    `start` returns once the startup has finished; `stop` runs the shutdown and returns once it has finished.

    A lifespan that crashes after its startup has finished, for example when a task in its task group fails, ends its
    task with the crash, but the task stays set: `start` refuses as already started until `stop` is called, and
    `stop` raises the crash.
    """

    def __init__(self, app: FastAPI) -> None:
        """Prepare to run the lifespan of `app`; nothing runs until `start`."""
        self._app = app
        self._task: asyncio.Task[None] | None = None
        self._started = asyncio.Event()
        self._stopping = asyncio.Event()

    @property
    def ended(self) -> bool:
        """Whether the lifespan started and ended although `stop` was not called: `stop` raises what made it end."""
        return self._task is not None and self._task.done()

    async def _run(self) -> None:
        """Enter the lifespan, signal that it started, hold it until `stop`, and leave it."""
        with serving(self._app):
            async with self._app.router.lifespan_context(self._app):
                self._started.set()
                await self._stopping.wait()

    async def start(self) -> None:
        """
        Run the startup and return when it has finished.

        Raises
        ------
        TimeoutError
            When the startup has not finished after `STARTUP_TIMEOUT` seconds; the lifespan is cancelled.
        RuntimeError
            When the lifespan was already started.

        Any exception the startup raises is raised here at once, not after the timeout. When the task awaiting
        `start` is cancelled, the lifespan is cancelled with it, the cancellation is raised here, and `start` may be
        called again.

        A crash of the lifespan after its startup has finished is not raised here: until `stop`, `start` raises
        `RuntimeError`.

        """
        if self._task is not None:
            msg = "the lifespan was already started"
            raise RuntimeError(msg)
        self._started.clear()
        self._stopping.clear()
        task = asyncio.create_task(self._run())
        self._task = task
        started = asyncio.create_task(self._started.wait())
        try:
            await asyncio.wait({task, started}, timeout=STARTUP_TIMEOUT, return_when=asyncio.FIRST_COMPLETED)
            if task.done():
                task.result()
            if not self._started.is_set():
                msg = f"the lifespan startup did not finish within {STARTUP_TIMEOUT} seconds"
                raise TimeoutError(msg)  # noqa: TRY301 - handled by the clean-up just below
        except BaseException:
            self._task = None
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
            raise
        finally:
            started.cancel()

    async def stop(self) -> None:
        """
        Run the shutdown and return when it has finished; do nothing when the lifespan is not running.

        An exception the shutdown raises is raised here, and so is the exception of a lifespan that crashed after its
        startup had finished; either way the lifespan is no longer set, so `start` may be called again.
        """
        task, self._task = self._task, None
        if task is None:
            return
        self._stopping.set()
        await task
