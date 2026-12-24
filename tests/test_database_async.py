"""Async engines and sessions, the engine-created hook and the after-commit hook of `kwik.database`."""

from __future__ import annotations

import asyncio
import importlib.util
import itertools
import threading
import time
from contextlib import contextmanager, suppress
from functools import partial
from typing import TYPE_CHECKING
from unittest.mock import AsyncMock

import anyio
import anyio.lowlevel
import pytest
from sqlalchemy import delete, event, func, select, text
from sqlalchemy.exc import IllegalStateChangeError, IntegrityError, InvalidRequestError, OperationalError
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, AsyncSessionTransaction, async_scoped_session
from sqlalchemy.orm import Session
from sqlalchemy.pool import AsyncAdaptedQueuePool, NullPool

from kwik import bridge, database
from kwik.database import (
    KwikAsyncSession,
    after_commit,
    async_session_scope,
    create_async_engine,
    create_async_session,
    create_async_session_factory,
    create_engine,
    create_session,
    drain_after_commit,
    on_engine_created,
    session_scope,
)
from kwik.models import Role
from kwik.settings import BaseKwikSettings
from tests.shared import marker_name

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator, Awaitable, Callable, Generator

    from sqlalchemy.engine import Engine

    from kwik.models import User

POOL_SIZE = 3
MAX_OVERFLOW = 2
POOL_TIMEOUT = 0.5
OTHER_DATABASE = "kwik_other"
BLOCKING_SECONDS = 0.3
TICK_SECONDS = 0.01
MIN_TICKS_WHILE_BLOCKED = 5
FIRST = "first"
SECOND = "second"
THIRD = "third"
CALLBACK_ERROR = "after-commit callback failure for the test"
SYNC_RESULT = "sync result"
POOL_RECYCLE_SECONDS = 3600
DEADLINE_SECONDS = 0.05
ROLLBACK = "rollback"
CLOSE = "close"
MISSING_USER_ID = -1
CURRENT_USER = text("SELECT current_user")
# Each of the characters that a URI knows, and a `%` with and without the digits of an escape.
ODD_CHARACTERS = "a@b/c:d?e#f[g]h%i%41j +&=é€"


def _add_marker(session: Session | AsyncSession, admin_user: User, names: list[str]) -> None:
    """Add a marker role, remembering its name for the clean-up."""
    name = marker_name()
    names.append(name)
    session.add(Role(name=name, is_active=True, creator_user_id=admin_user.id))


async def _cleanup(engine: AsyncEngine, names: list[str]) -> None:
    """Delete the marker roles a test committed and dispose of its engine."""
    try:
        if names:
            async with create_async_session_factory(engine).begin() as session:
                await session.execute(delete(Role).where(Role.name.in_(names)))
    finally:
        await engine.dispose()


async def _count_markers(engine: AsyncEngine, names: list[str]) -> int:
    """Count the committed marker roles."""
    async with create_async_session(engine) as session:
        return await session.scalar(select(func.count()).select_from(Role).where(Role.name.in_(names))) or 0


async def test_async_engine_uses_configured_pool(settings: BaseKwikSettings) -> None:
    """The async engine has the sync engine's URL and pool settings and an async dialect."""
    configured = settings.model_copy(
        update={
            "POSTGRES_POOL_SIZE": POOL_SIZE,
            "POSTGRES_MAX_OVERFLOW": MAX_OVERFLOW,
            "POSTGRES_POOL_TIMEOUT": POOL_TIMEOUT,
        },
    )
    engine = create_async_engine(configured)
    sync_engine = create_engine(configured)
    try:
        pool = engine.pool
        assert isinstance(pool, AsyncAdaptedQueuePool)
        assert pool.size() == POOL_SIZE
        assert pool._max_overflow == MAX_OVERFLOW
        assert pool._timeout == POOL_TIMEOUT
        assert pool._pre_ping is True
        assert pool._recycle == POOL_RECYCLE_SECONDS
        assert sync_engine.pool._recycle == POOL_RECYCLE_SECONDS
        assert engine.dialect.is_async is True
        assert engine.url == sync_engine.url
        async with engine.connect() as connection:
            assert await connection.scalar(select(1)) == 1
    finally:
        await engine.dispose()
        sync_engine.dispose()


async def test_login_with_special_characters(settings: BaseKwikSettings, engine: AsyncEngine) -> None:
    """Both engines give PostgreSQL the name of the role and its password as they stand in the settings."""
    role = f"{marker_name()}@/%41"  # PostgreSQL cuts a name after 63 bytes
    values = settings.model_dump() | {
        "SQLALCHEMY_DATABASE_URI": "",
        "POSTGRES_USER": role,
        "POSTGRES_PASSWORD": ODD_CHARACTERS,
    }
    odd, wrong = (BaseKwikSettings(**values | other) for other in ({}, {"POSTGRES_PASSWORD": f"{ODD_CHARACTERS}2"}))
    quoted = engine.dialect.identifier_preparer.quote_identifier(role)
    password = ODD_CHARACTERS.replace("%", "%%")  # psycopg reads one alone as a placeholder; `quoted` has two already
    async with engine.begin() as connection:
        await connection.exec_driver_sql(f"CREATE ROLE {quoted} LOGIN PASSWORD '{password}'")
    try:
        async with create_async_engine(odd, poolclass=NullPool).connect() as connection:
            assert await connection.scalar(CURRENT_USER) == role
        sync_engine = create_engine(odd)
        try:
            with sync_engine.connect() as connection:
                assert connection.scalar(CURRENT_USER) == role
        finally:
            sync_engine.dispose()
        with pytest.raises(OperationalError, match="password authentication failed"):
            await create_async_engine(wrong, poolclass=NullPool).connect()
    finally:
        async with engine.begin() as connection:
            await connection.exec_driver_sql(f"DROP ROLE {quoted}")


async def test_null_pool_and_database_override(settings: BaseKwikSettings) -> None:
    """`NullPool` omits the pool sizing arguments and `database` replaces the URL's database only."""
    engine = create_async_engine(settings, poolclass=NullPool, database=OTHER_DATABASE)
    reference = create_async_engine(settings)
    try:
        assert isinstance(engine.pool, NullPool)
        assert engine.url.database == OTHER_DATABASE
        assert engine.url.set(database=reference.url.database) == reference.url
    finally:
        await engine.dispose()
        await reference.dispose()


async def test_null_pool_engine_connects(settings: BaseKwikSettings) -> None:
    """A `NullPool` engine on the configured database connects."""
    engine = create_async_engine(settings, poolclass=NullPool)
    try:
        async with engine.connect() as connection:
            assert await connection.scalar(select(1)) == 1
    finally:
        await engine.dispose()


async def test_on_engine_created_sees_sync_and_async_engines(settings: BaseKwikSettings) -> None:
    """Both factories call the callback with the engine they create; unregistering stops it."""
    seen: list[Engine | AsyncEngine] = []
    unregister = on_engine_created(seen.append)
    engines: list[Engine | AsyncEngine] = []
    try:
        engines.append(create_engine(settings))
        engines.append(create_async_engine(settings, poolclass=NullPool))
        assert seen == engines
    finally:
        unregister()
    unregister()
    late = create_async_engine(settings, poolclass=NullPool)
    assert seen == engines
    for engine in [*engines, late]:
        if isinstance(engine, AsyncEngine):
            await engine.dispose()
        else:
            engine.dispose()


async def test_factory_configuration(settings: BaseKwikSettings) -> None:
    """The factory makes `KwikAsyncSession`s that keep loaded state after commit and autoflush."""
    engine = create_async_engine(settings, poolclass=NullPool)
    try:
        factory = create_async_session_factory(engine)
        assert factory.class_ is KwikAsyncSession
        assert factory.kw["expire_on_commit"] is False
        assert factory.kw["autoflush"] is True
        session = create_async_session(engine)
        assert isinstance(session, KwikAsyncSession)
        assert session.bind is engine
        await session.close()
    finally:
        await engine.dispose()


async def test_runs_once_on_outer_commit_not_on_savepoint_release(
    settings: BaseKwikSettings,
    admin_user: User,
) -> None:
    """A callback registered inside a savepoint waits for the outer commit and runs once."""
    engine = create_async_engine(settings, poolclass=NullPool)
    names: list[str] = []
    calls: list[str] = []
    try:
        async with create_async_session(engine) as session:
            _add_marker(session, admin_user, names)
            nested = session.begin_nested()
            assert type(nested) is AsyncSessionTransaction
            async with nested:
                _add_marker(session, admin_user, names)
                after_commit(session, calls.append, FIRST)
            assert calls == []
            await session.commit()
            assert calls == [FIRST]
            await session.commit()
            assert calls == [FIRST]
        assert await _count_markers(engine, names) == len(names)
    finally:
        await _cleanup(engine, names)


async def test_runs_on_manual_commit_of_factory_session(settings: BaseKwikSettings, admin_user: User) -> None:
    """A session from the factory drains on `await session.commit()`, with arguments and keywords."""
    engine = create_async_engine(settings, poolclass=NullPool)
    names: list[str] = []
    calls: list[tuple[str, str]] = []

    def record(value: str, *, label: str) -> None:
        calls.append((value, label))

    try:
        async with create_async_session_factory(engine)() as session:
            _add_marker(session, admin_user, names)
            after_commit(session, record, FIRST, label=SECOND)
            await session.commit()
            assert calls == [(FIRST, SECOND)]
    finally:
        await _cleanup(engine, names)


async def test_dropped_on_rollback(settings: BaseKwikSettings, admin_user: User) -> None:
    """A rollback drops the queue, also after a released savepoint; a later commit does not run it."""
    engine = create_async_engine(settings, poolclass=NullPool)
    names: list[str] = []
    calls: list[str] = []
    try:
        async with create_async_session(engine) as session:
            _add_marker(session, admin_user, names)
            after_commit(session, calls.append, FIRST)
            await session.rollback()
            _add_marker(session, admin_user, names)
            async with session.begin_nested():
                after_commit(session, calls.append, SECOND)
            await session.rollback()
            _add_marker(session, admin_user, names)
            await session.commit()
            assert calls == []
    finally:
        await _cleanup(engine, names)


async def test_dropped_on_close(settings: BaseKwikSettings, admin_user: User) -> None:
    """Closing the session drops the queue, also when no transaction had begun."""
    engine = create_async_engine(settings, poolclass=NullPool)
    names: list[str] = []
    calls: list[str] = []
    try:
        session = create_async_session(engine)
        _add_marker(session, admin_user, names)
        after_commit(session, calls.append, FIRST)
        await session.close()
        after_commit(session, calls.append, SECOND)
        await session.close()
        _add_marker(session, admin_user, names)
        await session.commit()
        await session.close()
        assert calls == []
    finally:
        await _cleanup(engine, names)


async def test_blocking_callback_keeps_the_loop_running(settings: BaseKwikSettings, admin_user: User) -> None:
    """A sync callback runs in a worker thread; a ticker on the loop keeps ticking meanwhile."""
    engine = create_async_engine(settings, poolclass=NullPool)
    names: list[str] = []
    callback_threads: list[int] = []
    ticks = 0

    def blocking() -> None:
        callback_threads.append(threading.get_ident())
        time.sleep(BLOCKING_SECONDS)

    async def ticker() -> None:
        nonlocal ticks
        while True:
            await anyio.sleep(TICK_SECONDS)
            ticks += 1

    try:
        async with create_async_session(engine) as session, anyio.create_task_group() as group:
            group.start_soon(ticker)
            _add_marker(session, admin_user, names)
            after_commit(session, blocking)
            await session.commit()
            group.cancel_scope.cancel()
        assert callback_threads
        assert callback_threads != [threading.get_ident()]
        assert ticks >= MIN_TICKS_WHILE_BLOCKED
    finally:
        await _cleanup(engine, names)


async def test_failure_is_logged_and_the_others_run(
    settings: BaseKwikSettings,
    admin_user: User,
    loguru_messages: list[str],
) -> None:
    """A failing callback is logged with its traceback; the callbacks after it still run, in order."""
    engine = create_async_engine(settings, poolclass=NullPool)
    names: list[str] = []
    calls: list[str] = []

    def failing() -> None:
        raise RuntimeError(CALLBACK_ERROR)

    async def async_record(value: str) -> None:
        calls.append(value)

    try:
        async with create_async_session(engine) as session:
            _add_marker(session, admin_user, names)
            after_commit(session, calls.append, FIRST)
            after_commit(session, failing)
            after_commit(session, async_record, SECOND)
            await session.commit()
            assert calls == [FIRST, SECOND]
        failures = [message for message in loguru_messages if CALLBACK_ERROR in message]
        assert len(failures) == 1
        assert "Traceback" in failures[0]
        assert "failing" in failures[0]
    finally:
        await _cleanup(engine, names)


async def test_plain_sessions_are_refused(settings: BaseKwikSettings) -> None:
    """A plain sync `Session`, a plain `AsyncSession` and its sync session raise `TypeError`."""
    sync_engine = create_engine(settings)
    async_engine = create_async_engine(settings, poolclass=NullPool)
    try:
        with Session(sync_engine) as sync_session, pytest.raises(TypeError):
            after_commit(sync_session, print)
        async with AsyncSession(async_engine) as plain:
            with pytest.raises(TypeError):
                after_commit(plain, print)
            with pytest.raises(TypeError):
                after_commit(plain.sync_session, print)
    finally:
        sync_engine.dispose()
        await async_engine.dispose()


async def test_begin_context_manager_drains(settings: BaseKwikSettings, admin_user: User) -> None:
    """`async with session.begin():` drains when the block exits cleanly."""
    engine = create_async_engine(settings, poolclass=NullPool)
    names: list[str] = []
    calls: list[str] = []
    try:
        async with create_async_session(engine) as session:
            async with session.begin():
                _add_marker(session, admin_user, names)
                after_commit(session, calls.append, FIRST)
                assert calls == []
            assert calls == [FIRST]
    finally:
        await _cleanup(engine, names)


async def test_raising_begin_block_does_not_drain(settings: BaseKwikSettings, admin_user: User) -> None:
    """A block that raises rolls back and runs nothing."""
    engine = create_async_engine(settings, poolclass=NullPool)
    names: list[str] = []
    calls: list[str] = []
    try:
        async with create_async_session(engine) as session:

            async def failing_block() -> None:
                async with session.begin():
                    _add_marker(session, admin_user, names)
                    after_commit(session, calls.append, FIRST)
                    raise RuntimeError(CALLBACK_ERROR)

            with pytest.raises(RuntimeError, match=CALLBACK_ERROR):
                await failing_block()
            await session.commit()
            assert calls == []
        assert await _count_markers(engine, names) == 0
    finally:
        await _cleanup(engine, names)


async def test_awaited_begin_transaction_commit_drains(settings: BaseKwikSettings, admin_user: User) -> None:
    """`await session.begin()` returns an `AsyncSessionTransaction` whose `commit()` drains."""
    engine = create_async_engine(settings, poolclass=NullPool)
    names: list[str] = []
    calls: list[str] = []
    try:
        async with create_async_session(engine) as session:
            transaction = await session.begin()
            assert isinstance(transaction, AsyncSessionTransaction)
            _add_marker(session, admin_user, names)
            after_commit(session, calls.append, FIRST)
            await transaction.commit()
            assert calls == [FIRST]
    finally:
        await _cleanup(engine, names)


async def test_awaited_begin_session_commit_drains(settings: BaseKwikSettings, admin_user: User) -> None:
    """After `await session.begin()`, `await session.commit()` drains."""
    engine = create_async_engine(settings, poolclass=NullPool)
    names: list[str] = []
    calls: list[str] = []
    try:
        async with create_async_session(engine) as session:
            await session.begin()
            _add_marker(session, admin_user, names)
            after_commit(session, calls.append, FIRST)
            await session.commit()
            assert calls == [FIRST]
    finally:
        await _cleanup(engine, names)


async def test_factory_begin_drains(settings: BaseKwikSettings, admin_user: User) -> None:
    """`async with factory.begin() as session:` yields a `KwikAsyncSession` and drains on exit."""
    engine = create_async_engine(settings, poolclass=NullPool)
    names: list[str] = []
    calls: list[str] = []
    try:
        async with create_async_session_factory(engine).begin() as session:
            assert isinstance(session, KwikAsyncSession)
            _add_marker(session, admin_user, names)
            after_commit(session, calls.append, FIRST)
        assert calls == [FIRST]
    finally:
        await _cleanup(engine, names)


async def test_sync_commit_inside_run_sync_drains(settings: BaseKwikSettings, admin_user: User) -> None:
    """A sync `commit()` inside `run_sync` drains when `run_sync` returns."""
    engine = create_async_engine(settings, poolclass=NullPool)
    names: list[str] = []
    calls: list[str] = []

    def work(sync_session: Session) -> str:
        _add_marker(sync_session, admin_user, names)
        after_commit(sync_session, calls.append, FIRST)
        sync_session.commit()
        assert calls == []
        return SYNC_RESULT

    try:
        async with create_async_session(engine) as session:
            assert await session.run_sync(work) == SYNC_RESULT
            assert calls == [FIRST]
    finally:
        await _cleanup(engine, names)


async def test_callback_registered_during_drain_waits_for_next_commit(
    settings: BaseKwikSettings,
    admin_user: User,
) -> None:
    """A callback registered by a callback runs at the following commit, not in the same drain."""
    engine = create_async_engine(settings, poolclass=NullPool)
    names: list[str] = []
    calls: list[str] = []
    try:
        async with create_async_session(engine) as session:

            def register_another() -> None:
                calls.append(FIRST)
                after_commit(session, calls.append, SECOND)

            _add_marker(session, admin_user, names)
            after_commit(session, register_another)
            await session.commit()
            assert calls == [FIRST]
            await drain_after_commit(session)
            assert calls == [FIRST]
            _add_marker(session, admin_user, names)
            await session.commit()
            assert calls == [FIRST, SECOND]
    finally:
        await _cleanup(engine, names)


async def test_session_scope_commits_and_drains(settings: BaseKwikSettings, admin_user: User) -> None:
    """`async_session_scope(commit=True)` commits, drains and closes the session."""
    engine = create_async_engine(settings, poolclass=NullPool)
    names: list[str] = []
    calls: list[str] = []
    try:
        session = create_async_session(engine)
        async with async_session_scope(session=session, commit=True) as scoped:
            assert scoped is session
            _add_marker(scoped, admin_user, names)
            after_commit(scoped, calls.append, FIRST)
        assert calls == [FIRST]
        assert not session.in_transaction()
        assert await _count_markers(engine, names) == len(names)
    finally:
        await _cleanup(engine, names)


async def test_session_scope_without_commit_discards(settings: BaseKwikSettings, admin_user: User) -> None:
    """Without `commit`, the scope closes the session and its work is discarded."""
    engine = create_async_engine(settings, poolclass=NullPool)
    names: list[str] = []
    calls: list[str] = []
    try:
        async with async_session_scope(session=create_async_session(engine)) as scoped:
            _add_marker(scoped, admin_user, names)
            await scoped.flush()
            after_commit(scoped, calls.append, FIRST)
        assert calls == []
        assert await _count_markers(engine, names) == 0
    finally:
        await _cleanup(engine, names)


async def test_session_scope_rolls_back_on_error(settings: BaseKwikSettings, admin_user: User) -> None:
    """An exception in the scope rolls back, runs nothing and propagates."""
    engine = create_async_engine(settings, poolclass=NullPool)
    names: list[str] = []
    calls: list[str] = []
    try:
        session = create_async_session(engine)

        async def failing_scope() -> None:
            async with async_session_scope(session=session, commit=True) as scoped:
                _add_marker(scoped, admin_user, names)
                await scoped.flush()
                after_commit(scoped, calls.append, FIRST)
                raise RuntimeError(CALLBACK_ERROR)

        with pytest.raises(RuntimeError, match=CALLBACK_ERROR):
            await failing_scope()
        assert calls == []
        assert not session.in_transaction()
        assert await _count_markers(engine, names) == 0
    finally:
        await _cleanup(engine, names)


class _RecordingSession(KwikAsyncSession):
    """A session whose rollback and close yield to the loop first and record that they completed."""

    def __init__(self, *args: object, **kwargs: object) -> None:
        super().__init__(*args, **kwargs)  # type: ignore[arg-type]
        self.completed: list[str] = []

    async def rollback(self) -> None:
        await anyio.lowlevel.checkpoint()
        await super().rollback()
        self.completed.append(ROLLBACK)

    async def close(self) -> None:
        await anyio.lowlevel.checkpoint()
        await super().close()
        self.completed.append(CLOSE)


async def test_session_scope_rolls_back_on_cancellation(settings: BaseKwikSettings, admin_user: User) -> None:
    """A cancelled scope completes its rollback and its close, both shielded from the cancellation."""
    engine = create_async_engine(settings, poolclass=NullPool)
    names: list[str] = []
    session = _RecordingSession(bind=engine, expire_on_commit=False)
    try:
        with anyio.CancelScope() as scope:
            async with async_session_scope(session=session, commit=True) as scoped:
                _add_marker(scoped, admin_user, names)
                await scoped.flush()
                scope.cancel()
                await anyio.sleep(BLOCKING_SECONDS)
        assert scope.cancelled_caught
        assert session.completed == [ROLLBACK, CLOSE]
        assert not session.in_transaction()
        assert await _count_markers(engine, names) == 0
    finally:
        await _cleanup(engine, names)


async def test_session_scope_keeps_the_exception_when_the_connection_is_dead(
    settings: BaseKwikSettings, admin_user: User, loguru_messages: list[str]
) -> None:
    """The rollback fails on a connection the server closed; the scope logs that and raises the block's exception."""
    engine = create_async_engine(settings, poolclass=NullPool)
    names: list[str] = []
    session = create_async_session(engine)

    async def failing_scope() -> None:
        async with async_session_scope(session=session, commit=True) as scoped:
            _add_marker(scoped, admin_user, names)
            await scoped.flush()
            backend = await scoped.scalar(select(func.pg_backend_pid()))
            async with engine.connect() as other:
                await other.execute(select(func.pg_terminate_backend(backend)))
            raise ValueError(CALLBACK_ERROR)

    try:
        with pytest.raises(ValueError, match=CALLBACK_ERROR):
            await failing_scope()
        assert not session.in_transaction()
        assert [
            message for message in loguru_messages if "rollback after ValueError failed: OperationalError" in message
        ]
        assert await _count_markers(engine, names) == 0
    finally:
        await _cleanup(engine, names)


class _FailingRollbackSession(KwikAsyncSession):
    """A session whose rollback raises `failure` once it has rolled back."""

    failure: BaseException

    async def rollback(self) -> None:
        await super().rollback()
        raise self.failure


async def test_session_scope_keeps_the_exception_of_a_failed_commit(
    settings: BaseKwikSettings,
    admin_user: User,  # noqa: ARG001 - the tables
    loguru_messages: list[str],
) -> None:
    """When the commit fails and then the rollback too, the scope raises the exception of the commit."""
    engine = create_async_engine(settings, poolclass=NullPool)
    session = _FailingRollbackSession(bind=engine, expire_on_commit=False)
    session.failure = RuntimeError(CALLBACK_ERROR)
    try:
        with pytest.raises(IntegrityError):
            async with async_session_scope(session=session, commit=True) as scoped:
                scoped.add(Role(name=marker_name(), is_active=True, creator_user_id=MISSING_USER_ID))
        assert [message for message in loguru_messages if f"failed: RuntimeError: {CALLBACK_ERROR}" in message]
    finally:
        await engine.dispose()


async def test_session_scope_does_not_swallow_a_cancellation_of_the_rollback(
    settings: BaseKwikSettings,
    admin_user: User,  # noqa: ARG001 - the tables
) -> None:
    """A native cancellation that hits the rollback is raised: only an error of the rollback gives way."""
    engine = create_async_engine(settings, poolclass=NullPool)
    session = _FailingRollbackSession(bind=engine, expire_on_commit=False)
    session.failure = asyncio.CancelledError()
    try:
        with pytest.raises(asyncio.CancelledError):
            async with async_session_scope(session=session, commit=True):
                raise ValueError(CALLBACK_ERROR)
    finally:
        await engine.dispose()


async def test_session_scope_returns_the_connection_of_a_task_that_goes_on(settings: BaseKwikSettings) -> None:
    """
    Two tasks that use a session with no connection yet leave none checked out, and the error is of their use.

    The second statement fails while the first still waits for the connection. SQLAlchemy refuses to close the session
    until the first has it.
    """
    engine = create_async_engine(settings)
    statement = text("SELECT 1")
    try:
        with pytest.raises(InvalidRequestError, match="provisioning a new connection"):
            async with async_session_scope(session=create_async_session(engine)) as session:
                await asyncio.gather(session.scalar(statement), session.scalar(statement))
        assert engine.pool.checkedout() == 0
    finally:
        await engine.dispose()


async def test_session_scope_does_not_wait_without_end_to_close(
    settings: BaseKwikSettings, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A session that SQLAlchemy goes on refusing to close ends the scope with SQLAlchemy's error."""
    monkeypatch.setattr(database, "_CLOSE_LIMIT_SECONDS", DEADLINE_SECONDS)
    engine = create_async_engine(settings, poolclass=NullPool)
    session = create_async_session(engine)
    monkeypatch.setattr(session, "close", AsyncMock(side_effect=IllegalStateChangeError(CALLBACK_ERROR)))
    try:
        with pytest.raises(IllegalStateChangeError, match=CALLBACK_ERROR):
            async with async_session_scope(session=session):
                pass
    finally:
        await engine.dispose()


async def test_session_scopes_refuse_each_others_sessions(settings: BaseKwikSettings) -> None:
    """A scope for the other kind of session says which one to use, before the block runs."""
    sync_engine = create_engine(settings)
    async_engine = create_async_engine(settings, poolclass=NullPool)
    sync_session = create_session(sync_engine)
    async_session = create_async_session(async_engine)
    entered: list[str] = []
    try:
        with (
            pytest.raises(
                TypeError, match=r"^session_scope needs a sync Session, not KwikAsyncSession.*async_session_scope"
            ),
            session_scope(session=async_session, commit=True),  # type: ignore[arg-type]
        ):
            entered.append(FIRST)
        with pytest.raises(TypeError, match=r"^async_session_scope needs .* not Session.*`with session_scope"):
            async with async_session_scope(session=sync_session, commit=True):  # type: ignore[type-var]
                entered.append(SECOND)
        assert entered == []
    finally:
        sync_session.close()
        await async_session.close()
        sync_engine.dispose()
        await async_engine.dispose()


async def test_after_commit_takes_a_scoped_session(engine: AsyncEngine) -> None:
    """The callback waits in the session of the scope, and so does the drain look there."""
    scoped = async_scoped_session(create_async_session_factory(engine), scopefunc=asyncio.current_task)
    calls: list[str] = []
    try:
        after_commit(scoped, calls.append, FIRST)
        await scoped.execute(select(1))
        await scoped().get_transaction().commit()
        assert calls == []
        await drain_after_commit(scoped)
        assert calls == [FIRST]
    finally:
        await scoped.remove()


async def test_after_commit_refuses_what_cannot_be_called(settings: BaseKwikSettings) -> None:
    """The result of a call, passed in the place of the function, is refused at once and not after the commit."""
    engine = create_async_engine(settings, poolclass=NullPool)
    session = create_async_session(engine)

    async def notify() -> None:
        """Return a coroutine that `after_commit` cannot call."""

    coroutine = notify()
    try:
        with pytest.raises(TypeError, match=r"after_commit needs a callable and its arguments, not .*coroutine"):
            after_commit(session, coroutine)  # type: ignore[arg-type]
        with pytest.raises(TypeError, match=r"after_commit needs a callable and its arguments, not NoneType"):
            after_commit(session, None)  # type: ignore[arg-type]
    finally:
        coroutine.close()
        await session.close()
        await engine.dispose()


async def test_run_sync_drains_when_fn_raises_after_commit(settings: BaseKwikSettings, admin_user: User) -> None:
    """A function that commits and then raises still has its callbacks run; the error propagates."""
    engine = create_async_engine(settings, poolclass=NullPool)
    names: list[str] = []
    calls: list[str] = []

    def work(sync_session: Session) -> None:
        _add_marker(sync_session, admin_user, names)
        after_commit(sync_session, calls.append, FIRST)
        sync_session.commit()
        raise KeyError(CALLBACK_ERROR)

    try:
        async with create_async_session(engine) as session:
            with pytest.raises(KeyError, match=CALLBACK_ERROR):
                await session.run_sync(work)
            assert calls == [FIRST]
        assert await _count_markers(engine, names) == len(names)
    finally:
        await _cleanup(engine, names)


async def test_sync_callables_returning_awaitables_are_awaited(settings: BaseKwikSettings, admin_user: User) -> None:
    """A lambda returning a coroutine and an object with an async `__call__` are awaited, in order."""
    engine = create_async_engine(settings, poolclass=NullPool)
    names: list[str] = []
    calls: list[str] = []

    async def record(value: str) -> None:
        calls.append(value)

    class AsyncCallable:
        async def __call__(self, value: str) -> None:
            calls.append(value)

    try:
        async with create_async_session(engine) as session:
            _add_marker(session, admin_user, names)
            after_commit(session, lambda: record(FIRST))
            after_commit(session, AsyncCallable(), SECOND)
            after_commit(session, calls.append, THIRD)
            await session.commit()
            assert calls == [FIRST, SECOND, THIRD]
    finally:
        await _cleanup(engine, names)


async def test_drain_completes_when_the_caller_is_cancelled(settings: BaseKwikSettings, admin_user: User) -> None:
    """Once the commit has happened, its callbacks run to completion past the caller's deadline."""
    engine = create_async_engine(settings, poolclass=NullPool)
    names: list[str] = []
    calls: list[str] = []

    async def slow() -> None:
        await anyio.sleep(BLOCKING_SECONDS)
        calls.append(FIRST)

    try:
        async with create_async_session(engine) as session:
            _add_marker(session, admin_user, names)
            await session.flush()
            after_commit(session, slow)
            after_commit(session, calls.append, SECOND)
            with anyio.move_on_after(DEADLINE_SECONDS):
                await session.commit()
                await anyio.sleep(BLOCKING_SECONDS)
            assert calls == [FIRST, SECOND]
        assert await _count_markers(engine, names) == len(names)
    finally:
        await _cleanup(engine, names)


async def test_dropped_on_reset_and_invalidate(settings: BaseKwikSettings, admin_user: User) -> None:
    """`reset()` and `invalidate()` drop the queue like `close()`, also when no transaction had begun."""
    engine = create_async_engine(settings, poolclass=NullPool)
    names: list[str] = []
    calls: list[str] = []
    try:
        session = create_async_session(engine)
        after_commit(session, calls.append, FIRST)
        await session.reset()
        _add_marker(session, admin_user, names)
        await session.commit()
        assert calls == []
        after_commit(session, calls.append, SECOND)
        await session.invalidate()
        _add_marker(session, admin_user, names)
        await session.commit()
        assert calls == []
        await session.close()
    finally:
        await _cleanup(engine, names)


@contextmanager
def _event_handler(
    target: Session | type[Session], name: str, calls: list[int], *, insert: bool = False
) -> Generator[None, None, None]:
    """Each time the SQLAlchemy event `name` fires, queue a callback that appends the number of the event to `calls`."""
    numbers = itertools.count(1)

    def handler(session: Session, *_: object) -> None:
        after_commit(session, calls.append, next(numbers))

    event.listen(target, name, handler, insert=insert)
    try:
        yield
    finally:
        event.remove(target, name, handler)


async def _call_directly(session: KwikAsyncSession, method: str) -> None:
    """Await a method of the session."""
    await getattr(session, method)()


async def _call_in_the_bridge(session: KwikAsyncSession, method: str) -> None:
    """Call the method on the sync view of the session, as a callback of a library does."""

    def callback() -> None:
        getattr(bridge.session(), method)()

    await bridge.call_sync(session, callback)


@pytest.fixture
async def kwik_session(settings: BaseKwikSettings) -> AsyncGenerator[KwikAsyncSession, None]:
    """Return a session with an engine of its own, on which `after_commit` was not called yet."""
    engine = create_async_engine(settings, poolclass=NullPool)
    try:
        async with create_async_session(engine) as session:
            yield session
    finally:
        await engine.dispose()


@pytest.fixture(params=["one session", "every session"])
def target(request: pytest.FixtureRequest, kwik_session: KwikAsyncSession) -> Session | type[Session]:
    """Return what a handler listens to: the sync view of `kwik_session`, or the class `Session`."""
    return Session if request.param == "every session" else kwik_session.sync_session


@pytest.mark.parametrize("call", [_call_directly, _call_in_the_bridge])
class TestAfterCommitInEventHandlers:
    """A handler of a SQLAlchemy event, of one session or of the `Session` class, can call `after_commit`."""

    async def test_after_commit_handler_runs_with_the_commit_that_fired_it(
        self,
        kwik_session: KwikAsyncSession,
        target: Session | type[Session],
        call: Callable[[KwikAsyncSession, str], Awaitable[None]],
    ) -> None:
        """The work that the handler speaks of is committed, and there may be no next commit."""
        calls: list[int] = []

        with _event_handler(target, "after_commit", calls):
            await call(kwik_session, "commit")
            assert calls == [1]
            await call(kwik_session, "commit")
            assert calls == [1, 2]
        await call(kwik_session, "commit")
        assert calls == [1, 2]

    async def test_after_rollback_handler_waits_for_the_next_commit(
        self,
        kwik_session: KwikAsyncSession,
        target: Session | type[Session],
        call: Callable[[KwikAsyncSession, str], Awaitable[None]],
    ) -> None:
        """What was queued before the rollback is dropped; what its handler queues is not."""
        calls: list[int] = []
        dropped = 0
        await kwik_session.execute(select(1))

        with _event_handler(target, "after_rollback", calls):
            await call(kwik_session, "rollback")
            await kwik_session.execute(select(1))
            after_commit(kwik_session, calls.append, dropped)
            await call(kwik_session, "rollback")
        await call(kwik_session, "commit")
        assert calls == [2]

    async def test_after_flush_handler_runs_with_the_commit_that_flushes(
        self,
        settings: BaseKwikSettings,
        kwik_session: KwikAsyncSession,
        target: Session | type[Session],
        admin_user: User,
        call: Callable[[KwikAsyncSession, str], Awaitable[None]],
    ) -> None:
        """The flush belongs to the transaction, also one that the commit makes itself; a rollback drops the call."""
        names: list[str] = []
        calls: list[int] = []
        try:
            with _event_handler(target, "after_flush", calls):
                _add_marker(kwik_session, admin_user, names)
                await call(kwik_session, "commit")
                assert calls == [1]
                _add_marker(kwik_session, admin_user, names)
                await call(kwik_session, "flush")
                await call(kwik_session, "rollback")
                await call(kwik_session, "commit")
                assert calls == [1]
        finally:
            await _cleanup(create_async_engine(settings, poolclass=NullPool), names)


async def test_after_commit_handler_runs_in_a_session_scope(kwik_session: KwikAsyncSession) -> None:
    """The scope closes the session after its commit, which would drop a callback that waits for another one."""
    calls: list[int] = []

    with _event_handler(kwik_session.sync_session, "after_commit", calls):
        async with async_session_scope(session=kwik_session, commit=True):
            after_commit(kwik_session, calls.append, 0)

    assert calls == [0, 1]


@pytest.mark.parametrize("end", ["commit", ROLLBACK])
async def test_handler_of_the_end_waits_for_the_next_commit(kwik_session: KwikAsyncSession, end: str) -> None:
    """The commit or rollback is over when it registers its callback."""
    calls: list[int] = []
    await kwik_session.execute(select(1))

    with _event_handler(kwik_session.sync_session, "after_transaction_end", calls):
        await getattr(kwik_session, end)()
    assert calls == []

    await kwik_session.commit()
    assert calls == [1]


@pytest.mark.parametrize("end", ["commit", ROLLBACK])
async def test_the_queue_is_kept_around_a_block(kwik_session: KwikAsyncSession, end: str) -> None:
    """A transaction in the block neither runs nor drops what was queued before; what is queued in it is lost."""
    ran: list[str] = []
    after_commit(kwik_session, ran.append, FIRST)

    with database._after_commit_queue_kept(kwik_session.sync_session):
        transaction = await AsyncSession.begin(kwik_session)
        after_commit(kwik_session, ran.append, SECOND)
        await getattr(transaction, end)()

    await kwik_session.run_sync(lambda _session: None)
    assert ran == []
    await kwik_session.begin()
    await kwik_session.commit()
    assert ran == [FIRST]


async def test_what_was_queued_runs_when_a_commit_handler_raises(kwik_session: KwikAsyncSession) -> None:
    """The commit has happened: as after any error in `run_sync`, its callbacks run."""
    calls: list[int] = []

    def fail(_: Session) -> None:
        raise ValueError(CALLBACK_ERROR)

    event.listen(kwik_session.sync_session, "after_commit", fail)
    after_commit(kwik_session, calls.append, 0)
    with pytest.raises(ValueError, match=CALLBACK_ERROR):
        await kwik_session.run_sync(Session.commit)

    assert calls == [0]


@pytest.mark.parametrize(("name", "ran"), [("after_commit", [1]), ("after_rollback", [])])
async def test_handler_that_was_inserted_runs_before_kwiks(
    kwik_session: KwikAsyncSession, name: str, ran: list[int]
) -> None:
    """What a class handler with ``insert=True`` queues at a rollback is dropped with the queue; at a commit it runs."""
    calls: list[int] = []
    await kwik_session.execute(select(1))

    with _event_handler(Session, name, calls, insert=True):
        await getattr(kwik_session, name.removeprefix("after_"))()
    await kwik_session.commit()

    assert calls == ran


async def test_sessions_of_others_are_left_alone() -> None:
    """A session that is not kwik's gets no entry in its `info`, not even while its handlers run."""
    seen: list[dict[object, object]] = []

    def record(session: Session, *_: object) -> None:
        seen.append(dict(session.info))

    async with AsyncSession() as other:
        for name in ("after_commit", "after_rollback", "after_transaction_end"):
            event.listen(other.sync_session, name, record)
        await other.commit()
        await other.begin()
        await other.rollback()

    assert seen
    assert not any(seen)


async def test_a_second_copy_of_the_module_does_not_disturb_the_queue(kwik_session: KwikAsyncSession) -> None:
    """A reload gives the module new classes and handlers; the sessions of the first copy keep their own."""
    spec = importlib.util.spec_from_file_location("kwik_database_copy", database.__file__)
    assert spec is not None
    assert spec.loader is not None
    spec.loader.exec_module(importlib.util.module_from_spec(spec))
    calls: list[int] = []

    await kwik_session.execute(select(1))
    with _event_handler(kwik_session.sync_session, "after_rollback", calls):
        await kwik_session.rollback()
    await kwik_session.commit()

    assert calls == [1]


async def test_the_sync_session_class_must_derive_from_kwiks() -> None:
    """A session of another class would never run its callbacks; one derived from kwik's does."""

    class DerivedSession(KwikAsyncSession.sync_session_class):
        """A sync session of an application."""

    class OtherAsyncSession(KwikAsyncSession):
        """An async session of an application, with a sync session that is not derived from kwik's."""

        sync_session_class = Session

    match = r"sync_session_class .*KwikAsyncSession\.sync_session_class.* Session$"
    with pytest.raises(TypeError, match=match):
        KwikAsyncSession(sync_session_class=Session)
    with pytest.raises(TypeError, match=match):
        OtherAsyncSession()

    calls: list[int] = []
    async with KwikAsyncSession(sync_session_class=DerivedSession) as session:
        after_commit(session, calls.append, 0)
        await session.commit()
        assert isinstance(session.sync_session, DerivedSession)
    assert calls == [0]


@pytest.mark.parametrize("end", ["commit", "rollback"])
async def test_handler_of_a_savepoint_waits_for_the_outer_commit(kwik_session: KwikAsyncSession, end: str) -> None:
    """The end of a savepoint fires the same events, inside the outermost transaction: its commit runs the callback."""
    calls: list[int] = []

    with _event_handler(kwik_session.sync_session, f"after_{end}", calls):
        nested = await kwik_session.begin_nested()
        await getattr(nested, end)()
        assert calls == []
    await kwik_session.commit()
    assert calls == [1]


async def test_rollback_after_a_failed_flush_drops_the_queue(kwik_session: KwikAsyncSession) -> None:
    """A failed flush fires `after_rollback` too, but the transaction ends with the `rollback()` that must follow."""
    calls: list[int] = []

    with _event_handler(kwik_session.sync_session, "after_rollback", calls):
        kwik_session.add(Role(name=None))
        with pytest.raises(IntegrityError):
            await kwik_session.flush()
    after_commit(kwik_session, calls.append, 0)
    await kwik_session.rollback()
    await kwik_session.commit()
    assert calls == []


async def _roll_back_by_hand(session: KwikAsyncSession, work: Callable[[], None]) -> None:
    """Do the work in a savepoint, and roll that back."""
    savepoint = await session.begin_nested()
    work()
    await savepoint.rollback()


async def _leave_with_an_error(session: KwikAsyncSession, work: Callable[[], None]) -> None:
    """Do the work in the block of a savepoint that ends with an error."""
    with suppress(ValueError):
        async with session.begin_nested():
            work()
            raise ValueError(CALLBACK_ERROR)


async def _roll_back_in_the_bridge(session: KwikAsyncSession, work: Callable[[], None]) -> None:
    """Do the work in a savepoint of the sync view of the session, as a callback of a library does."""

    def callback() -> None:
        with bridge.session().begin_nested() as savepoint:
            work()
            savepoint.rollback()

    await bridge.call_sync(session, callback)


async def _roll_back_around_an_open_one(session: KwikAsyncSession, work: Callable[[], None]) -> None:
    """Do the work in a savepoint, begin another one in it, and roll back the first."""
    savepoint = await session.begin_nested()
    work()
    await session.begin_nested()
    work()
    await savepoint.rollback()


async def _roll_back_around_a_released_one(session: KwikAsyncSession, work: Callable[[], None]) -> None:
    """Do the work in a savepoint that is released, inside of one that is rolled back."""
    savepoint = await session.begin_nested()
    async with session.begin_nested():
        work()
    await savepoint.rollback()


async def _fail_to_flush(session: KwikAsyncSession, work: Callable[[], None]) -> None:
    """Do the work before and after a flush that fails, in the block of a savepoint."""
    async with session.begin_nested() as savepoint:
        work()
        session.add(Role(name=None))
        with pytest.raises(IntegrityError):
            await session.flush()
        work()
        await savepoint.rollback()


async def _close_it(session: KwikAsyncSession, work: Callable[[], None]) -> None:
    """Do the work in a savepoint that ends without a commit or a rollback."""
    savepoint = await session.begin_nested()
    work()
    await session.run_sync(lambda _session: savepoint.sync_transaction.close())  # type: ignore[union-attr]


@pytest.mark.parametrize(
    "roll_back",
    [
        _roll_back_by_hand,
        _leave_with_an_error,
        _roll_back_in_the_bridge,
        _roll_back_around_an_open_one,
        _roll_back_around_a_released_one,
        _fail_to_flush,
        _close_it,
    ],
)
async def test_the_rollback_of_a_savepoint_drops_what_was_queued_in_it(
    kwik_session: KwikAsyncSession, roll_back: Callable[[KwikAsyncSession, Callable[[], None]], Awaitable[None]]
) -> None:
    """The row that such a callback would speak of does not exist; the others run in their order."""
    calls: list[str] = []
    after_commit(kwik_session, calls.append, FIRST)

    await roll_back(kwik_session, lambda: after_commit(kwik_session, calls.append, CALLBACK_ERROR))
    async with kwik_session.begin_nested():
        after_commit(kwik_session, calls.append, SECOND)
    after_commit(kwik_session, calls.append, THIRD)
    await kwik_session.commit()

    assert calls == [FIRST, SECOND, THIRD]


async def test_nothing_is_kept_of_savepoints_that_have_ended(kwik_session: KwikAsyncSession) -> None:
    """A long session with many of them does not grow."""
    for end in ("commit", ROLLBACK):
        savepoint = await kwik_session.begin_nested()
        after_commit(kwik_session, str)
        await getattr(savepoint, end)()

    assert kwik_session.sync_session.info[database._SAVEPOINTS_KEY] == {}


def test_on_engine_created_refuses_coroutine_functions() -> None:
    """A coroutine function would never be awaited, so registering one raises `TypeError`."""

    async def callback(_engine: Engine | AsyncEngine) -> None:
        return None

    with pytest.raises(TypeError, match=r"\.callback is a coroutine function"):
        on_engine_created(callback)


def test_on_engine_created_refuses_objects_with_an_async_call() -> None:
    """An object whose `__call__` is a coroutine function would never be awaited either."""

    class AsyncCallable:
        async def __call__(self, _engine: Engine | AsyncEngine) -> None:
            return None

    with pytest.raises(TypeError, match=r"\.AsyncCallable is a coroutine function or an object"):
        on_engine_created(AsyncCallable())
    with pytest.raises(TypeError, match=r"\.AsyncCallable is a coroutine function or an object"):
        on_engine_created(partial(AsyncCallable()))


async def test_raising_engine_callback_propagates_and_skips_later_ones(settings: BaseKwikSettings) -> None:
    """A callback that raises stops engine creation; the callbacks registered after it are not called."""
    seen: list[Engine | AsyncEngine] = []

    def failing(_engine: Engine | AsyncEngine) -> None:
        raise RuntimeError(CALLBACK_ERROR)

    unregister_failing = on_engine_created(failing)
    unregister_seen = on_engine_created(seen.append)
    try:
        with pytest.raises(RuntimeError, match=CALLBACK_ERROR):
            create_async_engine(settings, poolclass=NullPool)
        assert seen == []
    finally:
        unregister_failing()
        unregister_seen()
