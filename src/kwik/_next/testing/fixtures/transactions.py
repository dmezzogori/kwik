"""Transaction helpers that keep test database work isolated and discarded."""

from __future__ import annotations

from contextlib import asynccontextmanager
from typing import TYPE_CHECKING

import anyio
from sqlalchemy.ext.asyncio import async_sessionmaker

from kwik.database import KwikAsyncSession

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator

    from fastapi import FastAPI
    from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

# The key of `session.info` under which `rolled_back_session` records the connection the session is bound to.
_CONNECTION_KEY = "kwik_connection"
_MISSING = object()


@asynccontextmanager
async def rolled_back_session(engine: AsyncEngine) -> AsyncGenerator[KwikAsyncSession, None]:
    """
    Yield a session whose work is always rolled back when the block exits.

    The session joins an outer transaction on its own connection in ``create_savepoint`` mode: every ``commit()``
    only releases a SAVEPOINT, and ``rollback()`` only rolls back to one, so neither can end the outer transaction.
    Whatever the test commits or rolls back, the outer transaction is rolled back at exit and nothing persists. The
    connection is in ``session.info["kwik_connection"]``, for `bind_app_sessions`. The clean-up is shielded from
    cancellation.
    """
    connection = await engine.connect()
    try:
        transaction = await connection.begin()
        try:
            session = KwikAsyncSession(
                bind=connection,
                expire_on_commit=False,
                join_transaction_mode="create_savepoint",
            )
            session.info[_CONNECTION_KEY] = connection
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
    factory = joined_session_factory(session)
    previous = getattr(app.state, "SessionLocal", _MISSING)
    app.state.SessionLocal = factory
    try:
        yield
    finally:
        if previous is _MISSING:
            del app.state.SessionLocal
        else:
            app.state.SessionLocal = previous
