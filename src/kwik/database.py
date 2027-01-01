"""
Database engine creation and configuration module.

This module provides utilities for creating and configuring SQLAlchemy database engines
with optimized connection pool settings for the Kwik application.

Functions:
    create_engine: Creates a SQLAlchemy engine with connection pooling and validation.
    create_session_factory: Creates a SQLAlchemy session factory for database sessions.
    create_async_engine: Creates an async engine over the same URL and pool settings.
    create_async_session_factory: Creates a factory of ``KwikAsyncSession``.
    async_session_scope: The async counterpart of ``session_scope``.
    on_engine_created: Registers a callback kwik calls for every engine it creates.
    after_commit: Registers work to run once a session's outermost transaction commits.
    drain_after_commit: Runs the work queued by ``after_commit`` for a committed session.
    warn_if_pool_exceeds_connections: Warns when the worker pools can exceed the connection limit.
    wait_for_database: Returns when PostgreSQL answers, for a script that runs before the application.
"""

import inspect
import re
from contextlib import asynccontextmanager, contextmanager
from itertools import groupby
from typing import TYPE_CHECKING, Any, Concatenate, NamedTuple

import anyio
from sqlalchemy import create_engine as _create_engine
from sqlalchemy import event, text
from sqlalchemy.engine import URL, make_url
from sqlalchemy.exc import DBAPIError, IllegalStateChangeError, OperationalError
from sqlalchemy.ext.asyncio import (
    AsyncEngine,
    AsyncSession,
    AsyncSessionTransaction,
    async_scoped_session,
    async_sessionmaker,
)
from sqlalchemy.ext.asyncio import async_session as _async_session_for
from sqlalchemy.ext.asyncio import create_async_engine as _create_async_engine
from sqlalchemy.orm import Session, SessionTransaction, sessionmaker
from sqlalchemy.pool import NullPool, QueuePool

from kwik._callables import describe_callable, is_coroutine_callable
from kwik.concurrency import run_blocking
from kwik.logging import logger
from kwik.settings import _plain

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator, Callable, Generator, Iterable, Sequence
    from types import TracebackType

    from psycopg.errors import Diagnostic
    from sqlalchemy import Connection
    from sqlalchemy.engine import Engine, ExceptionContext
    from sqlalchemy.ext.asyncio import AsyncConnection
    from sqlalchemy.pool import Pool

    from kwik.settings import BaseKwikSettings

_POOL_RECYCLE_SECONDS = 3600
# What stands in the text of an error in place of what PostgreSQL says of the row.
_HIDDEN_VALUES = "(hidden, see POSTGRES_HIDE_PARAMETERS)"
# The classes of the SQLSTATE codes whose detail names objects, types, processes and sizes but no values, by the sources
# of PostgreSQL 15 and 18: not supported, state of the transaction, dependent objects, deadlocks and serialization
# failures, access and names, resources, limits, objects in use, and cancelled statements. Every other detail may quote
# a row, also that of a code that kwik does not know.
_CLASSES_WITHOUT_VALUES = frozenset({"0A", "25", "2B", "40", "42", "53", "54", "55", "57"})
# The syntax errors are an exception: one of them quotes a value that is no path in a JSON document.
_SYNTAX_ERROR = "42601"
# The lines of a context without values: the place in a function, and the row that a statement waits for, by its number.
# The others quote a statement that a function has sent, or a line of `COPY`, whatever the class of the error is.
_CONTEXT_WITHOUT_VALUES = re.compile(
    r"""PL/pgSQL function [^"\n]+ line \d+ [\w ]+|while [a-z ]+ \(\d+,\d+\) [a-z ]*in relation "[^"\n]+\""""
)
_PENDING_KEY = "kwik_after_commit"
_READY_KEY = "kwik_after_commit_ready"
_END_KEY = "kwik_after_commit_end"
_SAVEPOINTS_KEY = "kwik_after_commit_savepoints"
_COMMITTED = "committed"
_ROLLED_BACK = "rolled back"
# What a rollback has undone and `after_rollback` has a callback for, and what a commit of unknown end leaves open.
_UNDONE_KEY = "kwik_after_rollback_ready"
_UNKNOWN_KEY = "kwik_commit_of_unknown_end"
# How far the commit of the outermost transaction is, from its beginning until it has ended.
_COMMIT_KEY = "kwik_commit"
_SENT = "sent"
_WITHOUT_ANSWER = "without an answer"
_REFUSED = "refused"
_ANSWERED_WITH_ROLLBACK = "answered with a rollback"
_KEPT_IN_PART = "kept in part"
# What psycopg calls the state of a transaction in which a statement has failed.
_IN_ERROR = "INERROR"
_QUEUE_KEYS = (_PENDING_KEY, _READY_KEY, _END_KEY, _SAVEPOINTS_KEY, _UNDONE_KEY, _UNKNOWN_KEY, _COMMIT_KEY)
# In the `info` of a session: the user that `kwik.models` puts on the rows it writes.
_AUDIT_USER_KEY = "kwik_audit_user"
# The SQLSTATE codes of a connection or a server that has gone, as a pooler in between may report them.
_GONE_CLASS = "08"
_GONE_CODES = frozenset({"57P01", "57P02", "57P03"})
# The attribute that marks the error of a connection that could not be opened.
_NOT_CONNECTED = "_kwik_not_connected"
# How long `async_session_scope` waits for another task that is still getting the session its connection, and how often
# it tries to close the session meanwhile. The pool gives up on a connection after POSTGRES_POOL_TIMEOUT, 10 by default.
_CLOSE_LIMIT_SECONDS = 60.0
_CLOSE_RETRY_SECONDS = 0.01

# What asks the database whether it answers.
_PING = "SELECT 1"
# How long `wait_for_database` waits for one answer.
_ATTEMPT_SECONDS = 5.0
# With less time than this, which only the last attempt can have, no answer says nothing about the server.
_TELLING_SECONDS = 1.0

# Keyed by a token per registration, so registering the same callback twice gives two registrations.
_engine_created_callbacks: dict[object, Callable[[Engine | AsyncEngine], object]] = {}


def on_engine_created(callback: Callable[[Engine | AsyncEngine], object]) -> Callable[[], None]:
    """
    Register a callback kwik calls with every engine it creates, sync or async.

    An async engine is passed as the ``AsyncEngine``; instrumentation that needs the sync engine
    reads ``engine.sync_engine``. Callbacks run in registration order, right after the engine is
    created and before it is returned. A callback that raises stops there: the exception propagates
    out of the engine factory and the callbacks registered after it are not called.

    Returns
    -------
    Callable[[], None]
        A function that removes this registration. Calling it again does nothing.

    Raises
    ------
    TypeError
        When ``callback`` is a coroutine function, or an object whose ``__call__`` is one, also when
        wrapped in ``functools.partial``: kwik calls it synchronously and would never await it.

    """
    if is_coroutine_callable(callback):
        msg = (
            f"on_engine_created needs a sync callable, and {describe_callable(callback)} is a coroutine function "
            "or an object with an async __call__"
        )
        raise TypeError(msg)
    token = object()
    _engine_created_callbacks[token] = callback

    def unregister() -> None:
        _engine_created_callbacks.pop(token, None)

    return unregister


def _notify_engine_created(engine: Engine | AsyncEngine) -> None:
    """Call every registered engine-created callback with ``engine``."""
    for callback in list(_engine_created_callbacks.values()):
        callback(engine)


def _engine_arguments(settings: BaseKwikSettings, poolclass: type[Pool] | None) -> dict[str, Any]:
    """Engine arguments from settings; the ones that size the pool only for a queue pool, the default."""
    arguments: dict[str, Any] = {
        "hide_parameters": settings.POSTGRES_HIDE_PARAMETERS,
        "pool_pre_ping": True,  # Validates connections before use
        "pool_recycle": _POOL_RECYCLE_SECONDS,  # PostgreSQL's idle timeout is often 8 hours
    }
    if poolclass is None or issubclass(poolclass, QueuePool):
        # Per worker process
        arguments.update(
            pool_size=settings.POSTGRES_POOL_SIZE,
            max_overflow=settings.POSTGRES_MAX_OVERFLOW,
            pool_timeout=settings.POSTGRES_POOL_TIMEOUT,
        )
    if poolclass is not None:
        arguments["poolclass"] = poolclass
    return arguments


def _without_values(diagnostics: Diagnostic) -> list[tuple[str, str]]:
    """
    Return what PostgreSQL adds to the text of an error and can hold values, each part with what replaces it.

    The longest part comes first: the other one can be a piece of it, and would not leave it as it is searched for.
    """
    parts = []
    code = diagnostics.sqlstate or ""
    if diagnostics.message_detail and (code[:2] not in _CLASSES_WITHOUT_VALUES or code == _SYNTAX_ERROR):
        parts.append((diagnostics.message_detail, _HIDDEN_VALUES))
    if diagnostics.context:
        lines = (
            line if _CONTEXT_WITHOUT_VALUES.fullmatch(line) else _HIDDEN_VALUES
            for line in diagnostics.context.split("\n")
        )
        # A statement can have many lines.
        parts.append((diagnostics.context, "\n".join(line for line, _ in groupby(lines))))
    return sorted(parts, key=lambda part: len(part[0]), reverse=True)


def _hide_row_values(context: ExceptionContext) -> None:
    """
    Take the values of rows out of the text that PostgreSQL gives an error.

    The detail and the context quote them, which `hide_parameters` leaves there: "Key (email)=(...) already exists", or
    the whole row that violates a constraint. Code that needs them finds them in ``error.orig.diag``. A detail of the
    other kinds stays, such as the objects that depend on a table, or the processes of a deadlock. So do the lines of
    the context that say where the error was raised.
    """
    diagnostics = getattr(context.original_exception, "diag", None)
    # An error of another library than psycopg has none.
    if diagnostics is None:
        return
    for quoted, replacement in _without_values(diagnostics):
        for error in filter(None, (context.original_exception, context.sqlalchemy_exception)):
            error.args = tuple(
                part.replace(quoted, replacement) if isinstance(part, str) else part for part in error.args
            )


def _mark_as_not_connected(context: ExceptionContext) -> None:
    """
    Mark the error of a connection that could not be opened, for `_is_not_connected`.

    Only here is that certain: SQLAlchemy gives a connection with every other error. The error itself has no statement,
    but that of a commit has none either, and nobody knows whether such a commit took effect.
    """
    if context.connection is None and context.sqlalchemy_exception is not None:
        setattr(context.sqlalchemy_exception, _NOT_CONNECTED, True)


def _is_not_connected(error: BaseException) -> bool:
    """Return whether `error` says that an engine of kwik could not open a connection."""
    return getattr(error, _NOT_CONNECTED, False)


def _describe_failure(error: BaseException) -> str:
    """
    Describe an error in one line, by its type and its message, and never by its traceback.

    The traceback's frame locals would carry the connection parameters, the password included. An error of the database
    is described by what the driver said.
    """
    cause = getattr(error, "orig", None) or error
    message = " ".join(str(cause).split())
    return f"{type(cause).__name__}: {message}" if message else type(cause).__name__


def _prepare_engine(engine: Engine | AsyncEngine, settings: BaseKwikSettings) -> None:
    """
    Prepare what a new engine does with its errors, and announce the engine.

    They leave out the values of rows, unless the settings show them, and tell when there was no connection.
    """
    sync_engine = engine.sync_engine if isinstance(engine, AsyncEngine) else engine
    event.listen(sync_engine, "handle_error", _mark_as_not_connected)
    if settings.POSTGRES_HIDE_PARAMETERS:
        event.listen(sync_engine, "handle_error", _hide_row_values)
    _notify_engine_created(engine)


def _database_url(settings: BaseKwikSettings) -> URL:
    """Return the URL of the database, which a class of settings may declare as a `SecretStr`."""
    return make_url(str(_plain(settings.SQLALCHEMY_DATABASE_URI)))


def create_engine(settings: BaseKwikSettings) -> Engine:
    """
    Create a SQLAlchemy engine with optimized connection pool settings.

    Parameters
    ----------
    settings : BaseKwikSettings
        Application settings containing database configuration including
        the SQLALCHEMY_DATABASE_URI and the pool settings
        (POSTGRES_POOL_SIZE, POSTGRES_MAX_OVERFLOW, POSTGRES_POOL_TIMEOUT).

    Returns
    -------
    Engine
        Configured SQLAlchemy engine with connection pooling, pre-ping
        validation, and automatic connection recycling. A checkout that finds
        the pool exhausted fails after POSTGRES_POOL_TIMEOUT seconds. Its errors
        leave out the values of the statement and of the row, unless
        POSTGRES_HIDE_PARAMETERS is off. The callbacks registered with
        ``on_engine_created`` are called with it.

    """
    engine = _create_engine(_database_url(settings), **_engine_arguments(settings, None))
    _prepare_engine(engine, settings)
    return engine


def create_async_engine(
    settings: BaseKwikSettings,
    *,
    poolclass: type[Pool] | None = None,
    database: str | None = None,
) -> AsyncEngine:
    """
    Create an async engine over the URL and pool settings ``create_engine`` uses.

    Parameters
    ----------
    settings : BaseKwikSettings
        Application settings with the database URL and the pool settings.
    poolclass : type[Pool] | None
        Pool class to use instead of the default queue pool. A pool that is not a queue pool,
        such as ``NullPool``, gets no sizing arguments.
    database : str | None
        Database name that replaces the one in the URL.

    Returns
    -------
    AsyncEngine
        The engine, whose errors leave out the values of the statement and of the row unless
        POSTGRES_HIDE_PARAMETERS is off; the callbacks registered with ``on_engine_created`` are
        called with it.

    """
    url = _database_url(settings)
    if database is not None:
        url = url.set(database=database)
    engine = _create_async_engine(url, **_engine_arguments(settings, poolclass))
    _prepare_engine(engine, settings)
    return engine


async def _try_database(engine: AsyncEngine, limit: float, before: str | None) -> str | None:
    """
    Return why PostgreSQL does not answer, or None. What waiting does not help is raised.

    `before` is the reason of the attempt before, which stays when this one had no time.
    """
    try:
        with anyio.fail_after(limit):
            async with engine.connect() as connection:
                await connection.execute(text(_PING))
    except TimeoutError:
        return before if before and limit < _TELLING_SECONDS else "the server does not answer"
    except OperationalError as error:
        # Also when the server went down between the two: PostgreSQL does so when it starts for the first time.
        if not (_is_not_connected(error) or error.connection_invalidated):
            raise
        return _describe_failure(error)
    return None


async def wait_for_database(
    settings: BaseKwikSettings,
    *,
    timeout: float = 60.0,  # noqa: ASYNC109 - the error has the reason, which a limit of the caller has not
    interval: float = 1.0,
) -> None:
    """
    Return when PostgreSQL answers a statement, for a script that runs before the migrations.

    It asks again and again, with one connection at a time and none that it keeps. The log has a line for the first
    reason that there is no answer, one for each other reason, and one at the end. A wrong password or a database that
    does not exist cannot be told from a server that is not up yet: libpq has only a text for them, and the line has it.

    Parameters
    ----------
    settings : BaseKwikSettings
        Application settings with the database URL.
    timeout : float
        How many seconds to wait. With 0 it asks once.
    interval : float
        How many seconds are between two attempts. An attempt has 5 seconds at most.

    Raises
    ------
    TimeoutError
        When there is no answer in time. It names the server and the last reason, and no password.
    ValueError
        When `timeout` is negative, or `interval` is not positive.

    """
    if timeout < 0:
        msg = f"timeout must be no negative number of seconds, and {timeout} is one"
        raise ValueError(msg)
    if interval <= 0:
        msg = f"interval must be a positive number of seconds, not {interval}"
        raise ValueError(msg)
    url = _database_url(settings)
    server = URL.create("postgresql", host=url.host, port=url.port, database=url.database).render_as_string()
    engine = create_async_engine(settings, poolclass=NullPool)
    started = anyio.current_time()
    reason: str | None = None
    left = timeout
    try:
        # A single attempt has its time too.
        while found := await _try_database(engine, min(_ATTEMPT_SECONDS, left) or _ATTEMPT_SECONDS, reason):
            if found != reason:
                logger.warning("Waiting for the database {}: {}", server, found)
            reason = found
            left = timeout - (anyio.current_time() - started)
            if left > 0:
                await anyio.sleep(min(interval, left))
                left = timeout - (anyio.current_time() - started)
            if left <= 0:
                msg = f"the database {server} has not answered within {timeout} seconds: {reason}"
                raise TimeoutError(msg)
    finally:
        # Without a pool there is nothing to wait for.
        await engine.dispose()
    if reason is not None:
        logger.info("The database {} answers after {:.1f} seconds", server, anyio.current_time() - started)


def warn_if_pool_exceeds_connections(settings: BaseKwikSettings) -> bool:
    """
    Log a warning when the worker pools together can exceed the database's connection limit.

    Each worker process has its own pool of ``POSTGRES_POOL_SIZE + POSTGRES_MAX_OVERFLOW``
    connections, so ``BACKEND_WORKERS`` pools can open that many times as many.

    Returns
    -------
    bool
        True when it warned.

    """
    per_worker = settings.POSTGRES_POOL_SIZE + settings.POSTGRES_MAX_OVERFLOW
    total = settings.BACKEND_WORKERS * per_worker
    if total <= settings.POSTGRES_MAX_CONNECTIONS:
        return False
    logger.warning(
        f"{settings.BACKEND_WORKERS} workers x {per_worker} pooled connections = {total} "
        f"exceeds POSTGRES_MAX_CONNECTIONS={settings.POSTGRES_MAX_CONNECTIONS}",
    )
    return True


def create_session_factory(engine: Engine) -> sessionmaker:
    """
    Create a SQLAlchemy session factory.

    Parameters
    ----------
    engine : Engine
        The SQLAlchemy engine to use for creating sessions.

    Returns
    -------
    sessionmaker
        A configured session factory for creating database sessions.

    """
    return sessionmaker(
        bind=engine,
        class_=Session,
        expire_on_commit=False,  # prevents lazy loading issues after commit
        autoflush=True,  # Default, but explicit is better - flushes before queries
        autocommit=False,  # Default - use explicit transactions
    )


def create_session(engine: Engine) -> Session:
    """
    Create a new SQLAlchemy session.

    Parameters
    ----------
    engine : Engine
        The SQLAlchemy engine to use for creating the session.

    Returns
    -------
    Session
        A new SQLAlchemy session instance.

    """
    session_maker = create_session_factory(engine=engine)
    return session_maker()


@contextmanager
def session_scope(*, session: Session, commit: bool = False) -> Generator[Session]:
    """
    Provide a transactional scope around a series of operations.

    Raises
    ------
    TypeError
        When ``session`` is an ``AsyncSession``, whose commit would not be awaited: use ``async_session_scope``.

    """
    if isinstance(session, AsyncSession):
        msg = (
            f"session_scope needs a sync Session, not {type(session).__name__}, whose commit it would not await: "
            "use `async with async_session_scope(...)`"
        )
        raise TypeError(msg)
    try:
        yield session
        if commit:
            session.commit()
    except Exception:
        session.rollback()
        raise
    finally:
        session.close()


class _Callback(NamedTuple):
    """What `after_commit` or, with `undoes`, `after_rollback` has registered."""

    undoes: bool
    fn: Callable[..., Any]
    args: tuple[object, ...]
    kwargs: dict[str, object]

    @property
    def subject(self) -> str | None:
        """What the callback is about, if its function says that in an attribute of this name, as for a file."""
        return getattr(self.fn, "subject", None)


class _KwikSession(Session):
    """
    The sync session of a ``KwikAsyncSession``, whose events move the queue of ``after_commit`` and ``after_rollback``.

    The handlers are on this class, not on the sessions ``after_commit`` is called for: a handler cannot be added to a
    session while its handlers run, and one of those may be the first to call ``after_commit``. ``insert`` puts them
    before those that the application registered on ``Session``.

    Both kinds of callbacks wait in one queue. A commit makes those of ``after_commit`` ready and forgets the others,
    and a rollback does the opposite, for the savepoint or for the whole transaction. A commit that fails can have
    taken effect all the same, and the events do not tell that: the errors do, where kwik sees them.
    """

    def commit(self) -> None:
        """Commit as SQLAlchemy does, and look at the error of a commit that fails."""
        with _looking_at_the_commit(self):
            super().commit()


def _is_commit_of_unknown_end(error: BaseException) -> bool:
    """Return whether a commit that failed with `error` may have taken effect: it was interrupted, or got no answer."""
    if not isinstance(error, DBAPIError):
        return not isinstance(error, Exception)
    code = getattr(error.orig, "sqlstate", None) or ""
    return error.connection_invalidated or code.startswith(_GONE_CLASS) or code in _GONE_CODES


@contextmanager
def _looking_at_the_commit(session: Session) -> Generator[None]:
    """
    Commit in the block, and note what the error of a commit that fails says of its end.

    The transaction can have ended by then, which has put the callbacks aside. Those of an earlier commit stay there.
    """
    aside = len(session.info.get(_UNKNOWN_KEY, ()))
    try:
        yield
    except BaseException as error:
        refused = not _is_commit_of_unknown_end(error)
        if session.info.get(_COMMIT_KEY) == _SENT:
            session.info[_COMMIT_KEY] = _REFUSED if refused else _WITHOUT_ANSWER
        if refused and (unknown := session.info.get(_UNKNOWN_KEY)):
            _undo(session, unknown[aside:])
            del unknown[aside:]
        raise


def _undo(session: Session, callbacks: Iterable[_Callback]) -> None:
    """Make those of the callbacks ready that undo something, and forget the others."""
    if undone := [callback for callback in callbacks if callback.undoes]:
        session.info.setdefault(_UNDONE_KEY, []).extend(undone)


def _make_ready(session: Session) -> None:
    """Move what waits for a commit to the callbacks that the next drain runs, and forget what would undo it."""
    if pending := [callback for callback in session.info.pop(_PENDING_KEY, ()) if not callback.undoes]:
        session.info.setdefault(_READY_KEY, []).extend(pending)


def _undo_pending(session: Session, savepoint: SessionTransaction | None) -> None:
    """Undo what was queued since `savepoint` began, or all of it without one."""
    if savepoint is None:
        _undo(session, session.info.pop(_PENDING_KEY, ()))
        return
    length = session.info.get(_SAVEPOINTS_KEY, {}).get(savepoint)
    if length is not None:
        pending = session.info.get(_PENDING_KEY, [])
        _undo(session, pending[length:])
        del pending[length:]


def _end_without_commit(session: Session) -> None:
    """Undo what waits, or put it aside when the outermost transaction ends with a commit that has got no answer."""
    if session.info.get(_COMMIT_KEY) in {_SENT, _WITHOUT_ANSWER}:
        if pending := session.info.pop(_PENDING_KEY, None):
            session.info.setdefault(_UNKNOWN_KEY, []).extend(pending)
    else:
        _undo_pending(session, None)


def _expected_answer(session: Session) -> str:
    """
    Return what PostgreSQL will make of the commit of the transaction, if it goes well.

    After a statement that has failed, when nobody has rolled back, it answers with a rollback, which is no error. Each
    connection of the session has an answer of its own.
    """
    transaction = session.get_transaction()
    failed = [
        _is_in_error(connection)
        for connection in (transaction.connections if transaction is not None else ())
        if not connection.closed and not connection.invalidated
    ]
    if not any(failed):
        return _SENT
    return _ANSWERED_WITH_ROLLBACK if all(failed) else _KEPT_IN_PART


def _is_in_error(connection: Connection) -> bool:
    """Return whether a statement has failed in the transaction of the connection."""
    info = getattr(connection.connection.driver_connection, "info", None)
    return getattr(getattr(info, "transaction_status", None), "name", None) == _IN_ERROR


@event.listens_for(_KwikSession, "after_transaction_create", insert=True)
def _queue_at_begin(session: Session, transaction: SessionTransaction) -> None:
    """Note how long the queue is where a savepoint begins: its rollback undoes what comes after that."""
    if transaction.nested:
        session.info.setdefault(_SAVEPOINTS_KEY, {})[transaction] = len(session.info.get(_PENDING_KEY, ()))


@event.listens_for(_KwikSession, "before_commit", insert=True)
def _queue_before_commit(session: Session) -> None:
    """Note that the outermost transaction is about to be committed, and what will come of it."""
    if not session.in_nested_transaction():
        session.info[_COMMIT_KEY] = _expected_answer(session)


@event.listens_for(_KwikSession, "after_commit", insert=True)
def _queue_at_commit(session: Session) -> None:
    """Settle the queue when the outermost transaction has committed; the release of a savepoint leaves it."""
    if not session.in_nested_transaction():
        answer = session.info.pop(_COMMIT_KEY, None)
        if answer == _KEPT_IN_PART:
            # Neither callback is right. What later handlers queue goes the same way at the end of the transaction.
            session.info[_COMMIT_KEY] = _WITHOUT_ANSWER
            _end_without_commit(session)
            return
        if answer == _ANSWERED_WITH_ROLLBACK:
            if waiting := len(session.info.get(_PENDING_KEY, ())):
                logger.warning(
                    "PostgreSQL has rolled back a transaction that was to be committed: one of its statements had "
                    "failed, and nobody has rolled back. Of the {} callbacks that waited, those of after_commit do not "
                    "run, and those of after_rollback do",
                    waiting,
                )
            _undo_pending(session, None)
            # What later handlers queue now is dropped at the end of the transaction.
            return
        _make_ready(session)
    session.info[_END_KEY] = _COMMITTED


@event.listens_for(_KwikSession, "after_rollback", insert=True)
def _queue_at_rollback(session: Session) -> None:
    """Undo what was queued in the savepoint or transaction that has rolled back; what later handlers queue stays."""
    savepoint = session.get_nested_transaction()
    if savepoint is None:
        _end_without_commit(session)
    else:
        _undo_pending(session, savepoint)
    session.info[_END_KEY] = _ROLLED_BACK


@event.listens_for(_KwikSession, "after_transaction_end", insert=True)
def _queue_at_end(session: Session, transaction: SessionTransaction) -> None:
    """Settle what was queued since a savepoint or the outermost transaction committed or rolled back."""
    end = session.info.pop(_END_KEY, None)
    if transaction.parent is not None and not transaction.nested:
        # The transaction of a flush.
        return
    if transaction.nested:
        if end is None:
            # It was closed, or a failed flush had rolled it back before.
            _undo_pending(session, transaction)
        session.info.get(_SAVEPOINTS_KEY, {}).pop(transaction, None)
        return
    if end is None:
        _end_without_commit(session)
    elif end == _COMMITTED:
        # Queued by the handlers of the commit.
        _make_ready(session)
    session.info.pop(_COMMIT_KEY, None)


class KwikAsyncSessionTransaction(AsyncSessionTransaction):
    """
    The transaction ``KwikAsyncSession.begin()`` returns; its end runs the callbacks of the session.

    A clean exit of ``async with session.begin():`` and ``await transaction.commit()`` run those of ``after_commit``;
    an exit with an exception and ``await transaction.rollback()`` run those of ``after_rollback``. ``begin_nested()``
    keeps SQLAlchemy's own transaction type: the end of a savepoint runs nothing.
    """

    __slots__ = ()

    async def commit(self) -> None:
        """Commit this transaction, then run the callbacks that its end has made ready."""
        with _committing(self.session):
            await super().commit()
        await drain_after_commit(self.session)

    async def rollback(self) -> None:
        """Roll back this transaction, then run the after-rollback callbacks."""
        async with _undone_afterwards(self.session):
            await super().rollback()

    async def __aexit__(
        self,
        type_: type[BaseException] | None,
        value: BaseException | None,
        traceback: TracebackType | None,
    ) -> None:
        """Commit or roll back as SQLAlchemy does, then run the callbacks that this end has made ready."""
        if type_ is not None:
            async with _undone_afterwards(self.session):
                await super().__aexit__(type_, value, traceback)
            return
        async with _undone_afterwards(self.session):
            with _committing(self.session):
                await super().__aexit__(type_, value, traceback)
        await drain_after_commit(self.session)


@contextmanager
def _committing(session: AsyncSession) -> Generator[None]:
    """Commit the outermost transaction in the block, also when a savepoint in it is still open."""
    sync_session = session.sync_session
    # The event of a commit cannot tell this one from that of the savepoint.
    sync_session.info.setdefault(_COMMIT_KEY, _SENT)
    try:
        with _looking_at_the_commit(sync_session):
            yield
    finally:
        # Nothing was committed if the transaction had ended before, and then no event has taken the mark away.
        if not sync_session.in_transaction():
            sync_session.info.pop(_COMMIT_KEY, None)


@asynccontextmanager
async def _undone_afterwards(session: AsyncSession) -> AsyncGenerator[None]:
    """Run the after-rollback callbacks that are ready after the block, also when it fails."""
    try:
        yield
    except GeneratorExit:
        # The coroutine itself is being closed, and may not await any more.
        raise
    except BaseException:
        await _run_undone(session.sync_session)
        raise
    await _run_undone(session.sync_session)


@asynccontextmanager
async def _ending(session: AsyncSession) -> AsyncGenerator[None]:
    """End the session in the block, then undo what is still queued, also when the block fails, and forget the rest."""
    sync_session = session.sync_session
    try:
        yield
    except GeneratorExit, IllegalStateChangeError:
        # Not ended: another task still uses the session, and will go on.
        raise
    except BaseException:
        await _settle_the_rest(sync_session)
        raise
    await _settle_the_rest(sync_session)


async def _settle_the_rest(session: Session) -> None:
    """Undo what was queued on a session that has ended, also what no transaction has seen, and forget the rest."""
    session.info.pop(_AUDIT_USER_KEY, None)
    _undo_pending(session, None)
    callbacks = {key: session.info.pop(key) for key in (_UNDONE_KEY, _UNKNOWN_KEY) if key in session.info}
    _drop_after_commit_queue(session)
    session.info.update(callbacks)
    await _run_undone(session, has_ended=True)


class KwikAsyncSession(AsyncSession):
    """
    ``AsyncSession`` that runs the callbacks registered with ``after_commit`` and ``after_rollback``.

    The callbacks of ``after_commit`` run after the database commit, inside every commit of the session:
    ``await session.commit()``, a clean exit of ``async with session.begin():`` (also through
    ``async with factory.begin() as session:``), ``await (await session.begin()).commit()``, and a
    sync ``commit()`` made inside ``run_sync``, drained when ``run_sync`` returns or raises. The transaction
    returned by ``session.get_transaction()`` for a transaction the session began on its own is
    SQLAlchemy's type: its ``commit()`` leaves the callbacks queued until the next drain, and a
    close drops them.

    Those of ``after_rollback`` run in the same places when the transaction has not been committed, in ``rollback()``,
    and in ``close()``, ``reset()`` and ``invalidate()``.

    A ``sync_session_class`` of your own derives from ``KwikAsyncSession.sync_session_class``; any other
    raises ``TypeError``, since its commits would run no callbacks.
    """

    sync_session_class = _KwikSession

    def __init__(
        self,
        bind: AsyncConnection | AsyncEngine | None = None,
        **kwargs: Any,  # noqa: ANN401 - forwarded to `AsyncSession`, whose arguments they are
    ) -> None:
        """Create the session as ``AsyncSession`` does, and check the class of its sync session."""
        super().__init__(bind, **kwargs)
        if not isinstance(self.sync_session, _KwikSession):
            msg = (
                "the sync_session_class of a KwikAsyncSession must derive from KwikAsyncSession.sync_session_class, "
                f"which runs the after-commit callbacks, not {type(self.sync_session).__name__}"
            )
            raise TypeError(msg)

    async def commit(self) -> None:
        """Commit the current transaction, then run the callbacks that its end has made ready."""
        await super().commit()
        await drain_after_commit(self)

    async def rollback(self) -> None:
        """Roll back the current transaction, then run the after-rollback callbacks."""
        async with _undone_afterwards(self):
            await super().rollback()

    def begin(self) -> KwikAsyncSessionTransaction:
        """Return a transaction whose end runs the callbacks."""
        return KwikAsyncSessionTransaction(self)

    async def run_sync[**P, T](
        self,
        fn: Callable[Concatenate[Session, P], T],
        *arg: P.args,
        **kw: P.kwargs,
    ) -> T:
        """
        Run ``fn`` with the sync session, then the callbacks that the end of a transaction inside it has made ready.

        The callbacks also run when ``fn`` raises after that; the exception then propagates.
        """
        try:
            result = await super().run_sync(fn, *arg, **kw)
        except Exception:
            await drain_after_commit(self)
            raise
        await drain_after_commit(self)
        return result

    async def close(self) -> None:
        """Close the session, run the after-rollback callbacks still queued, and drop those of ``after_commit``."""
        async with _ending(self):
            await super().close()

    async def reset(self) -> None:
        """Reset the session, run the after-rollback callbacks still queued, and drop those of ``after_commit``."""
        async with _ending(self):
            await super().reset()

    async def invalidate(self) -> None:
        """Invalidate the session's connections, and settle the callbacks still queued as ``close()`` does."""
        async with _ending(self):
            await super().invalidate()


def _drop_after_commit_queue(session: Session) -> None:
    """Forget the callbacks queued on ``session``, ready or not."""
    for key in _QUEUE_KEYS:
        session.info.pop(key, None)


@contextmanager
def _after_commit_queue_kept(session: Session) -> Generator[None]:
    """
    Leave the queue of ``session`` as it is, whatever commits or rolls back in the block; what is queued there is lost.

    For transactions that are not those of the caller: `_commit_own_transaction` ends one, and the test client reads the
    objects of a test again.
    """
    queue = {key: session.info.pop(key) for key in _QUEUE_KEYS if key in session.info}
    try:
        yield
    finally:
        _drop_after_commit_queue(session)
        session.info.update(queue)


def _session_itself[S: AsyncSession | Session](session: S) -> S:
    """
    Return the session of the present scope for an ``async_scoped_session``, and any other session as it is.

    An application may give a scoped session wherever kwik takes an ``AsyncSession``. It is none, and lacks some of the
    methods: ``in_transaction``, ``run_sync`` and ``sync_session`` among them.
    """
    return session() if isinstance(session, async_scoped_session) else session


async def _commit_own_transaction(session: AsyncSession) -> None:
    """
    Commit the transaction that kwik itself has begun on the session of a caller, which gives the connection back.

    For what reads a user before bcrypt works, and the check of an API key. It is a commit also after a transaction that
    has only read, since a rollback takes the values away from all objects of the session. The callbacks that wait for a
    commit of the caller go on waiting.

    A session with ``expire_on_commit=True`` does not expire its objects at this commit. Those that have values got them
    in this transaction, since the end of the one before has expired them.

    A session that has joined a connection with ``join_transaction_mode="control_fully"`` commits what the caller has
    done there, as each commit of such a session does.
    """
    session = _session_itself(session)
    sync_session = session.sync_session
    expires = sync_session.expire_on_commit
    sync_session.expire_on_commit = False
    try:
        with _after_commit_queue_kept(sync_session):
            await session.commit()
    finally:
        sync_session.expire_on_commit = expires


def _holds_connection(session: AsyncSession) -> bool:
    """
    Return whether something was sent in the transaction of `session`, which then has a connection until its end.

    A transaction in which objects have only been changed or added has none.
    """
    transaction = _session_itself(session).sync_session.get_transaction()
    return transaction is not None and bool(transaction.connections)


@asynccontextmanager
async def _connection_given_back(session: AsyncSession) -> AsyncGenerator[None]:
    """
    Give back the connection that the block, which only reads, has taken: what follows takes long and needs none.

    A transaction that the caller has begun stays open, also when it has written nothing. It may have settings that hold
    until its end (``SET LOCAL``, ``set_config(..., true)``), as for row-level security, or advisory locks, and
    PostgreSQL shows neither in a way that tells them from those of the session.
    """
    has_begun = _session_itself(session).in_transaction()
    yield
    if not has_begun and _session_itself(session).in_transaction():
        await _commit_own_transaction(session)


def after_commit[**P](
    session: AsyncSession | Session,
    fn: Callable[P, object],
    /,
    *args: P.args,
    **kwargs: P.kwargs,
) -> None:
    """
    Run ``fn(*args, **kwargs)`` once the session's outermost transaction commits.

    The release of a savepoint of the session (``begin_nested()``) runs nothing: its callbacks wait for the
    outermost commit. The rollback of a savepoint drops the callbacks that were registered since it began, also
    those of savepoints inside it that were released, and no others. A rollback of the outermost transaction,
    ``close()``, ``reset()`` and ``invalidate()`` drop all. A ``rollback()`` before the session has begun a
    transaction does nothing, as in SQLAlchemy: what was registered until then waits for the next commit.

    PostgreSQL answers the commit of a transaction in which a statement has failed with a rollback, which raises no
    error. Then the callbacks do not run either, and the log has a warning. `after_rollback` is the counterpart of this
    function, for what a rollback does not undo.

    Callbacks run in registration order. Coroutine functions are awaited on the event loop; other
    callables run in a worker thread, and an awaitable they return is awaited on the loop. A failing
    callback is logged with its traceback and the others still run. Once the commit has happened,
    its callbacks run to completion even if an AnyIO cancel scope (``move_on_after``, a task group)
    cancels the caller meanwhile; the cancellation is delivered afterwards. A native asyncio
    ``task.cancel()`` or ``asyncio.timeout`` is not held back and can still interrupt the callbacks.
    A callback registered while the callbacks run waits for the next commit.

    A handler of a SQLAlchemy event can register callbacks too. What an ``after_commit`` handler registers when the
    outermost transaction has committed runs with that commit; what an ``after_rollback`` or an
    ``after_transaction_end`` handler registers when it has ended waits for the next commit. What they register at the
    end of a savepoint belongs to the transaction around it. kwik's own handlers run before those of the application,
    except for a handler on the class ``Session`` that was registered with ``insert=True``: what that one registers at
    a rollback is dropped with the rest.

    Callbacks should close over plain data: ORM objects may be detached by then.

    Parameters
    ----------
    session : AsyncSession | Session
        A ``KwikAsyncSession``, or the sync session of one (as seen inside ``run_sync``).
    fn : Callable
        The callback.
    *args, **kwargs
        Arguments for ``fn``.

    Raises
    ------
    TypeError
        When the session is not a ``KwikAsyncSession`` or the sync session of one: nothing would
        run the callbacks. Also when ``fn`` is not callable, as the coroutine that ``fn(...)`` returns.

    """
    _register("after_commit", session, _Callback(undoes=False, fn=fn, args=args, kwargs=kwargs))


def after_rollback[**P](
    session: AsyncSession | Session,
    fn: Callable[P, object],
    /,
    *args: P.args,
    **kwargs: P.kwargs,
) -> None:
    """
    Run ``fn(*args, **kwargs)`` once the session's transaction has ended without a commit.

    For what a rollback does not undo, such as a file that was written. Exactly as `after_commit` in all else, of which
    it is the counterpart: the outermost commit forgets the callback, and ``rollback()``, an error in
    ``async with session.begin()``, ``close()``, ``reset()`` and ``invalidate()`` run it. When a savepoint is rolled
    back, the callbacks that were registered since it began run when the outermost transaction has ended, however that
    ends. ``close()`` runs a callback also when the session has never begun a transaction.

    A commit that is interrupted or loses its connection may have taken effect or not. Then the callback does not run,
    nor does one of `after_commit`, and the log has a warning. A commit that PostgreSQL refuses is a rollback. So is one
    that it answers with a rollback, because a statement had failed and nobody has rolled back: that raises no error.

    A process that is killed runs nothing.

    Parameters
    ----------
    session : AsyncSession | Session
        A ``KwikAsyncSession``, or the sync session of one (as seen inside ``run_sync``).
    fn : Callable
        The callback.
    *args, **kwargs
        Arguments for ``fn``.

    Raises
    ------
    TypeError
        As `after_commit`.

    """
    _register("after_rollback", session, _Callback(undoes=True, fn=fn, args=args, kwargs=kwargs))


def set_audit_user(session: AsyncSession | Session, user_id: int | None) -> None:
    """
    Say who writes what the session writes from now on, or nobody with None.

    A new row gets the user as its ``creator_user_id``, and a changed one as its ``last_modifier_user_id``, if the model
    has the column and nobody has set it: with the mixins of `kwik.models` or without them, by ``session.add``, by a
    changed attribute, or by a relationship. A row of which no column has changed is left alone. An ``insert()`` and an
    ``update()`` write what they say, and `AutoCRUD` and `crud_api_keys` go by the user of their context.

    With the setting ``RECORD_AUDIT_USER`` a request does this for whoever is signed in. A task does it itself::

        async with runner.transaction() as session:
            set_audit_user(session, user_id)

    ``close()``, ``reset()`` and ``invalidate()`` of the session forget the user, and the end of a transaction does not.

    Raises
    ------
    TypeError
        When the session is not a ``KwikAsyncSession`` or the sync session of one: it would not forget the user.

    """
    sync_session = _kwik_session(session, needed_by="set_audit_user")
    if user_id is None:
        sync_session.info.pop(_AUDIT_USER_KEY, None)
    else:
        sync_session.info[_AUDIT_USER_KEY] = user_id


@contextmanager
def _audit_user_unless_it_raises(session: AsyncSession, user_id: int) -> Generator[None]:
    """
    Say who writes, as `set_audit_user` does, and take that back if the block raises.

    For what lets somebody in only at the end of the block: a caller that catches the error goes on with whoever the
    session had before.
    """
    info = _kwik_session(session, needed_by="set_audit_user").info
    before = info.get(_AUDIT_USER_KEY)
    set_audit_user(session, user_id)
    try:
        yield
    except BaseException:
        set_audit_user(session, before)
        raise


def _kwik_session(session: AsyncSession | Session, *, needed_by: str) -> Session:
    """
    Return the sync session of a ``KwikAsyncSession``, given either of the two.

    Raises
    ------
    TypeError
        When it is another session, which has none of the events. The text names the function that needs it.

    """
    session = _session_itself(session)
    if isinstance(session, AsyncSession):
        proxy: AsyncSession | None = session
        sync_session = session.sync_session
    else:
        proxy = _async_session_for(session)
        sync_session = session
    if not isinstance(proxy, KwikAsyncSession):
        msg = f"{needed_by} needs a KwikAsyncSession or its sync session, not {type(session).__name__}"
        raise TypeError(msg)
    return sync_session


def _register(function: str, session: AsyncSession | Session, callback: _Callback) -> None:
    """Queue a callback for `function`, which its errors name."""
    sync_session = _kwik_session(session, needed_by=function)
    if not callable(callback.fn):
        msg = f"{function} needs a callable and its arguments, not {type(callback.fn).__name__}"
        raise TypeError(msg)
    sync_session.info.setdefault(_PENDING_KEY, []).append(callback)


async def drain_after_commit(session: AsyncSession) -> None:
    """
    Run the after-commit callbacks a commit of ``session`` made ready, in registration order.

    ``KwikAsyncSession`` calls it inside every commit; call it after committing in a way that
    does not drain. Coroutine functions are awaited; other callables run in a worker thread, and an
    awaitable they return is awaited on the loop. A failing callback is logged with its traceback and
    the others still run. The callbacks are shielded from AnyIO cancel scopes (``move_on_after``, task
    groups) because the commit has happened; a native asyncio ``task.cancel()`` or ``asyncio.timeout``
    can still interrupt the drain.

    What a rollback has undone comes first, such as a savepoint in the transaction that was committed: the callbacks of
    `after_rollback` for it.
    """
    sync_session = _session_itself(session).sync_session
    await _run_undone(sync_session)
    await _run("after-commit", sync_session.info.pop(_READY_KEY, ()))


async def _run_undone(session: Session, *, has_ended: bool = False) -> None:
    """Run the after-rollback callbacks that are ready, but not before the outermost transaction has ended."""
    if session.in_transaction() and not has_ended:
        return
    if unknown := session.info.pop(_UNKNOWN_KEY, None):
        logger.warning(
            "A commit was interrupted, got no answer, or was kept on some connections of the session and rolled back "
            "on others, so nobody knows whether it took effect as a whole. {} callbacks of after_commit and "
            "after_rollback do not run{}",
            len(unknown),
            _named(unknown),
        )
    await _run("after-rollback", session.info.pop(_UNDONE_KEY, ()))


def _named(callbacks: Iterable[_Callback]) -> str:
    """Return the end of a sentence about callbacks: what they are about, as far as they say it."""
    subjects = [callback.subject for callback in callbacks if callback.subject is not None]
    return f", for {', '.join(subjects)}" if subjects else ""


async def _run(kind: str, callbacks: Sequence[_Callback]) -> None:
    """Run callbacks in their order, past the cancellation of the caller, and log the error of each that fails."""
    if not callbacks:
        return
    with anyio.CancelScope(shield=True):
        for position, callback in enumerate(callbacks):
            fn, args, kwargs = callback.fn, callback.args, callback.kwargs
            try:
                if is_coroutine_callable(fn):
                    await fn(*args, **kwargs)
                else:
                    result = await run_blocking(fn, *args, **kwargs)
                    if inspect.isawaitable(result):
                        await result
            except Exception:  # noqa: BLE001 - the transaction has ended; one callback must not stop the others
                logger.exception("{} callback {} failed", kind, getattr(fn, "__qualname__", repr(fn)))
            except BaseException:
                left = callbacks[position:]
                logger.warning(
                    "The {} callbacks were interrupted. {} of {} have not run to their end{}",
                    kind,
                    len(left),
                    len(callbacks),
                    _named(left),
                )
                raise


def create_async_session_factory(engine: AsyncEngine) -> async_sessionmaker[KwikAsyncSession]:
    """
    Create a factory of ``KwikAsyncSession`` bound to ``engine``.

    Sessions keep loaded state after a commit and flush before queries.
    """
    return async_sessionmaker(
        bind=engine,
        class_=KwikAsyncSession,
        expire_on_commit=False,
        autoflush=True,
    )


def create_async_session(engine: AsyncEngine) -> KwikAsyncSession:
    """Create a new ``KwikAsyncSession`` bound to ``engine``."""
    return create_async_session_factory(engine)()


async def _close_when_connected(session: AsyncSession) -> None:
    """
    Close ``session``, after another task that is still getting it its connection has got it.

    SQLAlchemy refuses to close the session before that. The task that goes on would then leave the connection checked
    out, until the garbage collector finds the session.
    """
    deadline = anyio.current_time() + _CLOSE_LIMIT_SECONDS
    while True:
        try:
            await session.close()
        except IllegalStateChangeError:
            if anyio.current_time() >= deadline:
                raise
        else:
            return
        await anyio.sleep(_CLOSE_RETRY_SECONDS)


@asynccontextmanager
async def async_session_scope[S: AsyncSession](*, session: S, commit: bool = False) -> AsyncGenerator[S]:
    """
    Provide a transactional scope around a series of operations on an async session.

    With ``commit``, a block that completes commits (a ``KwikAsyncSession`` then runs its
    after-commit callbacks). Any exception, cancellation included, rolls back. If the rollback fails
    in turn, for example because the connection is dead, its error is logged and the original
    exception is raised; the server rolls back what it had open on the connection. The session is
    always closed; the rollback and the close are shielded from cancellation.

    One session serves one task at a time. When the block ends with an error while another task is still
    getting the session its connection, as after ``asyncio.gather``, the close waits for that task.

    Raises
    ------
    TypeError
        When ``session`` is a sync ``Session``, whose methods cannot be awaited: use ``session_scope``.

    """
    if isinstance(session, Session):
        msg = (
            f"async_session_scope needs an AsyncSession, not {type(session).__name__}, whose commit cannot be awaited: "
            "use `with session_scope(...)`"
        )
        raise TypeError(msg)
    try:
        yield session
        if commit:
            await session.commit()
    except BaseException as error:
        with anyio.CancelScope(shield=True):
            try:
                await session.rollback()
            except Exception as rollback_error:  # noqa: BLE001 - the original exception matters more
                # No traceback: it would include the original exception, whose text may hold statement parameters.
                logger.error(
                    "The rollback after {} failed: {}: {}",
                    type(error).__name__,
                    type(rollback_error).__name__,
                    rollback_error,
                )
        raise
    finally:
        with anyio.CancelScope(shield=True):
            await _close_when_connected(session)


__all__ = [
    "KwikAsyncSession",
    "after_commit",
    "after_rollback",
    "async_session_scope",
    "create_async_engine",
    "create_async_session",
    "create_async_session_factory",
    "create_engine",
    "create_session",
    "create_session_factory",
    "drain_after_commit",
    "on_engine_created",
    "session_scope",
    "set_audit_user",
    "wait_for_database",
    "warn_if_pool_exceeds_connections",
]
