"""
Kwik dependency injection for database sessions.

This module provides:
- Session: Annotated dependency type for injecting async database sessions into Kwik endpoints
- _commit_session: the function-scoped dependency ``Kwik`` installs app-wide so the endpoint's
  writes are committed, and their after-commit callbacks run, before the response is sent; writes
  made while streaming a body or in background tasks are committed, and their callbacks run, after it
"""

from collections.abc import AsyncGenerator  # noqa: TC003 - FastAPI resolves annotations at runtime
from typing import Annotated

from fastapi import Depends
from fastapi.requests import HTTPConnection  # noqa: TC002 - FastAPI resolves annotations at runtime
from sqlalchemy.exc import PendingRollbackError
from sqlalchemy.ext.asyncio import AsyncSession

from kwik._state import state_of
from kwik.auth.sign_in_events import _events_wait, _tell_waiting
from kwik.database import async_session_scope
from kwik.exceptions.auth import SessionRevokedError
from kwik.logging import logger


async def _get_session(request: HTTPConnection) -> AsyncGenerator[AsyncSession]:
    """
    Yield the session of a request or of a WebSocket, owning its whole lifecycle.

    Request-scoped: it closes after the response was sent. On the way out it rolls
    back on error and otherwise commits whatever ``_commit_session`` did not see
    (writes made while streaming a body or in background tasks). That commit comes
    after the response, so the after-commit callbacks those writes registered run
    after the response as well.

    A streaming response must itself commit what it has to keep: a client that leaves
    ends the body at any point without an error. If that interrupts a statement, or if
    the body or a background task ignored the error of a flush, that last commit fails.
    The session is then rolled back with a warning in the log. After any other error of a
    statement that is caught, before the response too, the code must roll back the session,
    or a savepoint that it put around the statement: PostgreSQL otherwise answers the commit
    with a rollback, which is no error, and the writes are lost without a word.

    The sign-in events of a request that raised are sent when it is rolled back and closed.

    A WebSocket has one session for as long as it is open. Its route commits what it has
    to keep, and commits or rolls back before it waits for the client, since the session
    keeps its database connection until then. What is left is committed when the route
    returns, and rolled back when it raises, which includes a ``WebSocketDisconnect`` that
    it does not catch. The bearer and API key dependencies need an HTTP request: a socket
    authenticates by passing the token that the client sends, ``Session``, ``Settings`` and
    ``AuthSessions`` to ``kwik.security.authenticate_from_token``.
    """
    session: AsyncSession = state_of(request).SessionLocal()
    is_last_commit = False
    try:
        async with _events_wait(request), async_session_scope(session=session, commit=True) as session:
            yield session
            is_last_commit = True
    except PendingRollbackError:
        if not is_last_commit:
            raise
        # Without the error, whose text may hold statement parameters.
        logger.warning(
            "The last commit after the response to {} failed: what was not committed before may be lost; "
            "the client left during a statement, or the error of a statement was ignored",
            request.url.path,
        )


async def _commit_session(
    request: HTTPConnection, session: Annotated[AsyncSession, Depends(_get_session)]
) -> AsyncGenerator[None]:
    """
    Commit the request's session once the endpoint returns, before the response is sent.

    Installed app-wide by ``Kwik`` with ``scope="function"``: FastAPI closes
    function-scoped dependencies after the endpoint ran and its response was
    serialized, but before the status line goes out, so a client that acts on
    the response at once finds the write committed. The session is a
    ``KwikAsyncSession``, so the commit also runs the callbacks registered with
    ``kwik.database.after_commit`` before the response is sent. It shares the
    request's cached session; ``_get_session`` still owns the session and closes
    it after the response.

    If the endpoint raised, the exception passes through this generator before
    the commit line: nothing is committed and no after-commit callback runs. If
    the commit fails, the client gets a server error instead of a success sent
    before the failure.

    The one exception is ``SessionRevokedError``: ``refresh_session`` raises it
    right after ``store.revoke(...)``, and a store bound to the request's session
    wrote the revocation into it. That error commits the session and is then
    re-raised unchanged, so the client still gets the 401 and the revocation is
    kept. That commit runs the after-commit callbacks registered so far, as any
    commit does. Everything pending in the session is committed with it: on kwik's
    ``POST /login/refresh`` the store's own writes are the only ones, but an
    application route that writes other data and then calls ``refresh_session``
    has those writes committed too. If that commit fails, its error propagates
    and the client gets a server error.

    An application with an ``on_sign_in_event`` gets the events of the endpoint right
    after the commit. Those of an endpoint that raised wait until ``_get_session`` has
    rolled back, which is before the response too.
    """
    try:
        yield
    except SessionRevokedError:
        await session.commit()
        raise
    await session.commit()
    await _tell_waiting(request)


Session = Annotated[AsyncSession, Depends(_get_session)]

__all__ = ["Session"]
