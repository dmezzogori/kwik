"""Transaction helpers that keep test database work isolated and discarded."""

from __future__ import annotations

from contextlib import asynccontextmanager, contextmanager
from typing import TYPE_CHECKING

import anyio
from sqlalchemy import text
from sqlalchemy.ext.asyncio import async_sessionmaker
from sqlalchemy.orm import Session

from kwik._next.testing.siblings import guard_connection, open_sibling
from kwik.database import KwikAsyncSession, async_session_scope

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator, Generator

    from fastapi import FastAPI
    from sqlalchemy.engine import Engine
    from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

# The key of `session.info` under which `rolled_back_session` records the connection the session is bound to.
_CONNECTION_KEY = "kwik_connection"
_MISSING = object()
# How a session joins the outer transaction of its connection: its commit only releases a SAVEPOINT.
_JOIN_MODE = "create_savepoint"
# How long a statement on the connections of a test waits for a lock. A row that the async session of a test wrote
# stays locked until the test ends, and so does one that its sync session wrote: without a limit, a write to it by the
# other of the two would wait for ever.
_LOCK_TIMEOUT = text("SET LOCAL lock_timeout = '5s'")
_SYNC_LOCK_TIMEOUT = text("SET lock_timeout = '5s'")


@asynccontextmanager
async def rolled_back_session(engine: AsyncEngine) -> AsyncGenerator[KwikAsyncSession, None]:
    """
    Yield a session whose work is always rolled back when the block exits.

    The session joins an outer transaction on its own connection in ``create_savepoint`` mode: every ``commit()``
    only releases a SAVEPOINT, and ``rollback()`` only rolls back to one, so neither can end the outer transaction.
    Whatever the test commits or rolls back, the outer transaction is rolled back at exit and nothing persists. The
    connection is in ``session.info["kwik_connection"]``, for `bind_app_sessions`. The clean-up is shielded from
    cancellation.

    A statement on that connection, the application's included, fails when it waits more than five seconds for a lock.
    """
    connection = await engine.connect()
    try:
        transaction = await connection.begin()
        try:
            # Before any SAVEPOINT, so that it holds until the outer transaction ends.
            await connection.execute(_LOCK_TIMEOUT)
            session = KwikAsyncSession(
                bind=connection,
                expire_on_commit=False,
                join_transaction_mode=_JOIN_MODE,
            )
            session.info[_CONNECTION_KEY] = connection
            guard_connection(session)
            try:
                yield session
            finally:
                with anyio.CancelScope(shield=True):
                    await session.close()
        finally:
            with anyio.CancelScope(shield=True):
                await transaction.rollback()
    finally:
        with anyio.CancelScope(shield=True):
            await connection.close()


def joined_session_factory(session: AsyncSession) -> async_sessionmaker[KwikAsyncSession]:
    """
    Return a factory of sessions that join the connection of `session`, a session from `rolled_back_session`.

    They work in ``create_savepoint`` mode, so they see the test's data and what they commit is rolled back with it.

    Raises
    ------
    ValueError
        When `session` was not made by `rolled_back_session`.

    """
    connection = session.info.get(_CONNECTION_KEY)
    if connection is None:
        msg = "the session was not made by rolled_back_session, which records the connection for other sessions to join"
        raise ValueError(msg)
    return async_sessionmaker(
        bind=connection,
        class_=KwikAsyncSession,
        expire_on_commit=False,
        join_transaction_mode="create_savepoint",
    )


@asynccontextmanager
async def bind_app_sessions(app: FastAPI, session: AsyncSession) -> AsyncGenerator[None, None]:
    """
    Make the application's sessions join the connection of `session`, a session from `rolled_back_session`.

    Inside the block ``app.state.SessionLocal`` makes sessions on that connection in ``create_savepoint`` mode, so the
    application sees the test's data, and what it commits is rolled back with the test. The previous factory, or its
    absence, comes back when the block exits. No dependency is overridden.

    Raises
    ------
    ValueError
        When `session` was not made by `rolled_back_session`.

    """
    factory = _joining_factory(session, needed_by="bind_app_sessions")
    previous = getattr(app.state, "SessionLocal", _MISSING)
    app.state.SessionLocal = factory
    try:
        yield
    finally:
        if previous is _MISSING:
            del app.state.SessionLocal
        else:
            app.state.SessionLocal = previous


@asynccontextmanager
async def joined_session(session: AsyncSession) -> AsyncGenerator[KwikAsyncSession, None]:
    """
    Yield a second session on the connection of `session`, a session from `rolled_back_session`.

    It sees what `session` flushed. What it commits is visible to `session` and is rolled back with it; what it does
    not commit is discarded when the block exits. While it is in a transaction, `session` cannot use the connection
    (see `kwik._next.testing.siblings`).

    Raises
    ------
    ValueError
        When `session` was not made by `rolled_back_session`.

    """
    sibling = _joining_factory(session, needed_by="a sibling session")()
    with open_sibling(session, sibling):
        async with async_session_scope(session=sibling):
            yield sibling


def _joining_factory(session: AsyncSession, *, needed_by: str) -> async_sessionmaker[KwikAsyncSession]:
    """Return a factory of sessions that join the connection of `session`, made by `rolled_back_session`."""
    connection = session.info.get(_CONNECTION_KEY)
    if connection is None:
        msg = f"{needed_by} needs a session made by rolled_back_session, which records the connection to join"
        raise ValueError(msg)
    return async_sessionmaker(
        bind=connection,
        class_=KwikAsyncSession,
        expire_on_commit=False,
        join_transaction_mode=_JOIN_MODE,
    )


@contextmanager
def rolled_back_sync_session(engine: Engine) -> Generator[Session, None, None]:
    """
    Yield a sync session on a connection of its own, whose work is always rolled back when the block exits.

    The sync counterpart of `rolled_back_session`. A statement that waits more than five seconds for a lock fails.
    """
    with engine.connect() as connection:
        transaction = connection.begin()
        try:
            # Inside the outer transaction, so the rollback also undoes the setting before the pool gets the
            # connection back.
            connection.execute(_SYNC_LOCK_TIMEOUT)
            session = Session(bind=connection, expire_on_commit=False, join_transaction_mode=_JOIN_MODE)
            try:
                yield session
            finally:
                session.close()
        finally:
            transaction.rollback()
