"""
Routes for whoever watches the application: a container runtime, a proxy, or a program that calls somebody at night.

``/health`` says that the process answers, and asks nobody. ``/ready`` says that the application can work.
"""

import asyncio
import inspect
import time
from functools import partial
from http import HTTPStatus
from typing import TYPE_CHECKING, Any, Final, Literal
from weakref import WeakKeyDictionary

import pydantic
from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse
from sqlalchemy import Engine, text

from kwik._callables import describe_callable
from kwik._sqlalchemy_private import has_free_connection
from kwik._state import state_of
from kwik.database import _PING, _describe_failure
from kwik.logging import logger

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable, Mapping

    from sqlalchemy.ext.asyncio import AsyncSession
    from starlette.datastructures import State

    type Check = Callable[[], Awaitable[object]]
    type Verdicts = dict[str, Literal["ok", "failed"]]

_DATABASE: Final = "database"
# How long the last answer of the database counts while all connections of the pool are in use.
_BUSY_SECONDS = 30.0
# Neither a browser nor a proxy may answer in the place of the application.
_UNCACHED: Final = {"Cache-Control": "no-store"}


class Health(pydantic.BaseModel):
    """The answer of a process that runs."""

    status: Literal["ok"]
    version: str | None = None


class Readiness(pydantic.BaseModel):
    """Whether the application can work, and what each check has found."""

    status: Literal["ok", "failed"]
    checks: dict[str, Literal["ok", "failed"]]


class _Checks:
    """
    The checks of one application.

    Everybody can call the route. So callers at the same moment share a run, a check that does not end is not started a
    second time, and the log has a line when a check changes, not for each call.
    """

    def __init__(self, checks: Mapping[str, Check], timeout: float) -> None:
        """Take the checks of the application, to which that of the database is added."""
        self._checks = checks
        self._timeout = timeout
        self._run: asyncio.Task[Verdicts] | None = None
        # Those that a run has given up, until they end.
        self._abandoned: dict[str, asyncio.Task[None]] = {}
        self._failed: set[str] = set()
        self._database_answered_at: float | None = None

    async def run(self, state: State) -> Verdicts:
        """Run the checks, or wait for the run that is going on. The state is not kept, which keeps this."""
        if self._run is None or self._run.done():
            self._run = asyncio.create_task(
                self._run_all({_DATABASE: partial(self._check_database, state), **self._checks})
            )
        # A caller who leaves must not take the run from the others.
        return await asyncio.shield(self._run)

    async def _run_all(self, checks: Mapping[str, Check]) -> Verdicts:
        """Run all checks at once, and return in time, whatever they do."""
        started = {
            name: asyncio.create_task(self._call(check))
            for name, check in checks.items()
            if name not in self._abandoned
        }
        if started:
            await asyncio.wait(started.values(), timeout=self._timeout)
        reasons = {name: self._reason_of(name, started.get(name)) for name in checks}
        for name, reason in reasons.items():
            self._note(name, reason)
        return {name: "ok" if reason is None else "failed" for name, reason in reasons.items()}

    async def _call(self, check: Check) -> None:
        """Call a check and wait for it. What it returns does not count."""
        result = check()
        if not inspect.isawaitable(result):
            msg = f"{describe_callable(check)} returned nothing that can be awaited"
            raise TypeError(msg)
        await result

    def _reason_of(self, name: str, task: asyncio.Task[None] | None) -> str | None:
        """Return why a check has failed, or None, and give up one that is still going on."""
        if task is None:
            return "the one before has not ended"
        if not task.done():
            # Nobody waits for its end: a statement to a server that does not answer takes psycopg up to 10 seconds.
            self._abandoned[name] = task
            task.add_done_callback(lambda ended: self._forget(name, ended))
            task.cancel()
            return f"no answer within {self._timeout} seconds"
        if task.cancelled():
            return "CancelledError"
        error = task.exception()
        return None if error is None else _describe_failure(error)

    def _forget(self, name: str, task: asyncio.Task[None]) -> None:
        """Let the next run start a check again. Its error is looked at, or asyncio would log it."""
        del self._abandoned[name]
        if not task.cancelled():
            task.exception()

    def _note(self, name: str, reason: str | None) -> None:
        """Log that a check has changed."""
        if reason is not None and name not in self._failed:
            self._failed.add(name)
            logger.warning("Not ready, the check of {} failed: {}", name, reason)
        elif reason is None and name in self._failed:
            self._failed.discard(name)
            logger.info("The check of {} is good again", name)

    async def _check_database(self, state: State) -> None:
        """
        Send a statement, unless no connection is free and the last answer is not long ago.

        A busy moment must not take the only server out of its proxy. After that while the check waits for a connection
        as everybody does: a pool that is only busy has one soon, and one whose database hangs has none.
        """
        async with state.SessionLocal() as session:
            if self._is_busy(session):
                return
            await session.execute(text(_PING))
        self._database_answered_at = time.monotonic()

    def _is_busy(self, session: AsyncSession) -> bool:
        """
        Return whether the pool has no free connection, and the database has answered lately.

        Nothing else runs between this look and the checkout, so a connection that is free now is still there then.
        """
        answered_at = self._database_answered_at
        if answered_at is None or time.monotonic() - answered_at >= _BUSY_SECONDS:
            return False
        bind = session.sync_session.get_bind()
        return isinstance(bind, Engine) and not has_free_connection(bind.pool)


def build_health_router(
    *, version: str | None = None, checks: Mapping[str, Check] | None = None, timeout: float = 2.0
) -> APIRouter:
    """
    Return a router with ``GET /health`` and ``GET /ready``, which ask nobody who they are.

    ``/health`` answers ``200`` as long as the process answers, and sends nothing to anybody: use it to restart the
    process. ``/ready`` answers ``200`` when the database and every one of `checks` answer, and ``503`` otherwise: use
    it to send requests elsewhere. Its body says which check has failed, and the log says why, when a check changes.

    When all connections of the pool are in use, the database counts as ready for 30 seconds after its last answer.

    Both answer ``HEAD`` too. Where the router is included decides the paths.

    Parameters
    ----------
    version : str, optional
        What ``/health`` gives as the version of the application. Everybody can read it.
    checks : Mapping[str, Callable[[], Awaitable[object]]], optional
        More checks for ``/ready``, by their names, which everybody can read: functions without arguments whose result
        is awaited, as ``{"redis": redis.ping}``. A check fails when it raises. What it returns does not count.
    timeout : float
        How many seconds each check has. All of them run at the same time, and ``/ready`` answers within this time.

    Raises
    ------
    ValueError
        When a check has the name ``database``, or `timeout` is not positive.

    """
    given = dict(checks or {})
    if _DATABASE in given:
        msg = f"the check named {_DATABASE!r} is kwik's own: give yours another name"
        raise ValueError(msg)
    if not timeout > 0:
        msg = f"timeout must be a positive number of seconds, not {timeout}"
        raise ValueError(msg)
    router = APIRouter()
    # For each application, by its state, since several may include the router.
    states: WeakKeyDictionary[State, _Checks] = WeakKeyDictionary()

    async def health() -> JSONResponse:
        """Say that the process answers."""
        return _answer(Health(status="ok", version=version), HTTPStatus.OK)

    async def ready(request: Request) -> JSONResponse:
        """Say whether the application can work."""
        state = state_of(request)
        if state not in states:
            states[state] = _Checks(given, timeout)
        verdicts = await states[state].run(state)
        if "failed" in verdicts.values():
            return _answer(Readiness(status="failed", checks=verdicts), HTTPStatus.SERVICE_UNAVAILABLE)
        return _answer(Readiness(status="ok", checks=verdicts), HTTPStatus.OK)

    not_ready: dict[int | str, dict[str, Any]] = {503: {"model": Readiness, "description": "A check has failed"}}
    router.add_api_route("/health", health, methods=["GET"], response_model=Health)
    router.add_api_route("/ready", ready, methods=["GET"], response_model=Readiness, responses=not_ready)
    for path, endpoint in (("/health", health), ("/ready", ready)):
        router.add_api_route(path, endpoint, methods=["HEAD"], include_in_schema=False)
    return router


def _answer(body: Health | Readiness, status: HTTPStatus) -> JSONResponse:
    """Return an answer that nobody keeps."""
    return JSONResponse(body.model_dump(exclude_none=True), status, headers=_UNCACHED)


__all__ = ["build_health_router"]
