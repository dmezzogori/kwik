"""
The `concurrent_client` fixture: a client whose requests run at the same time, with commits that are real.

The `client` fixture puts every session of the application on the connection of the test, so its requests cannot
overlap, and what one of them commits is undone with what is around it. `concurrent_client` gives each request a
connection of its own instead: it clones the worker's database, seeded users included, points the application's
session factory at a pooled engine on the clone, and drops the clone after the test.

PostgreSQL clones a database only while nobody is connected to it. The fixture therefore disposes of the worker's
engines first, which connect again when they are next used, and fails when another connection is left.
"""

from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
from typing import TYPE_CHECKING
from uuid import uuid4

import anyio
import pytest
from sqlalchemy import event, make_url, text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncEngine
from sqlalchemy.pool import NullPool

from kwik._next.testing.fixtures.app_client import client_with_sessions
from kwik.concurrency import run_blocking
from kwik.database import create_async_engine, create_async_session_factory

if TYPE_CHECKING:
    import weakref
    from collections.abc import AsyncGenerator, Iterable

    from sqlalchemy.engine import Engine
    from sqlalchemy.pool import ConnectionPoolEntry, Pool

    from kwik._next.applications import Kwik
    from kwik._next.testing.client import KwikClient
    from kwik._next.testing.fixtures.app_client import LifespanRegistry
    from kwik.models import User
    from kwik.settings import BaseKwikSettings

# The database to connect to for statements about other databases; every PostgreSQL server has it.
_MAINTENANCE_DATABASE = "postgres"
# How long the server may take to end the connections that were closed, and how often that is checked, in seconds.
_DISCONNECT_GRACE = 5.0
_DISCONNECT_POLL = 0.02
# Only clients: PostgreSQL itself stops an autovacuum worker that is in the way of a clone.
_OPEN_CONNECTIONS = text(
    "SELECT pid, application_name, state, query FROM pg_stat_activity "
    "WHERE datname = :database AND backend_type = 'client backend' ORDER BY pid"
)
# The longest name PostgreSQL gives a database, in bytes; it cuts a longer one, also in a statement or a URL.
_NAME_BYTES = 63
# The event of a pool that gets a connection back.
_CHECKIN = "checkin"
# The fixtures that hold a connection to the worker's database, where the application is not during the test.
_SESSION_FIXTURES = ("session", "sync_session")


def _close_on_return(_connection: object, record: ConnectionPoolEntry) -> None:
    """Close a connection that comes back to its pool."""
    record.invalidate()


def _cut(name: str, size: int) -> str:
    """Return at most `size` bytes of `name`, without a part of a character at the end, as PostgreSQL cuts a name."""
    return name.encode()[:size].decode(errors="ignore")


def _clone_name(source: str) -> str:
    """
    Return a name for a clone of the database `source`, short enough for PostgreSQL to keep all of it.

    Raises
    ------
    RuntimeError
        When it is the name of the source.

    """
    suffix = f"_c_{uuid4().hex[:8]}"
    clone = _cut(source, _NAME_BYTES - len(suffix)) + suffix
    if clone == source:
        msg = f"the clone of the database {source!r} would have the name of the database itself"
        raise RuntimeError(msg)
    return clone


@asynccontextmanager
async def _no_idle_connections(engines: Iterable[Engine | AsyncEngine], source: str) -> AsyncGenerator[None, None]:
    """
    Close the idle connections of the engines on the database `source`, whatever host and port their URLs have.

    A connection that is in use now is closed when it comes back, and so is one that is opened inside the block, where
    a task of a lifespan may go on using the database.
    """
    pools: list[Pool] = []
    try:
        for engine in list(engines):
            if _cut(engine.url.database or "", _NAME_BYTES) != source:
                continue
            replaced = engine.pool
            if isinstance(engine, AsyncEngine):
                await engine.dispose()
            else:
                await run_blocking(engine.dispose)
            # `dispose` gives the engine a new pool. A connection in use comes back to the old one, where nothing would
            # close it, and the next test could not clone the database either.
            event.listen(replaced, _CHECKIN, _close_on_return)
            event.listen(engine.pool, _CHECKIN, _close_on_return)
            pools.append(engine.pool)
        yield
    finally:
        for pool in pools:
            event.remove(pool, _CHECKIN, _close_on_return)


async def _fail_on_open_connections(maintenance: AsyncEngine, database: str) -> None:
    """Fail the test when clients are still connected to `database` after a grace period, naming the connections."""
    loop = asyncio.get_running_loop()
    deadline = loop.time() + _DISCONNECT_GRACE
    async with maintenance.connect() as connection:
        while rows := (await connection.execute(_OPEN_CONNECTIONS, {"database": database})).all():
            if loop.time() >= deadline:
                break
            await asyncio.sleep(_DISCONNECT_POLL)
    if rows:
        lines = "\n".join(
            f"  pid {pid}, application {name!r}, {state}, last statement: {' '.join((query or '').split())}"
            for pid, name, state, query in rows
        )
        pytest.fail(
            f"concurrent_client cannot clone the database {database!r} while connections to it are open:\n{lines}\n"
            "Close what a fixture, another test or a task of the lifespan holds, and add an engine whose connections "
            "these are to the engine_registry fixture. It has the one of the engine fixture and those that kwik's "
            "factories made since it was set up",
            pytrace=False,
        )


async def _execute(maintenance: AsyncEngine, statement: str) -> None:
    """Run one statement on a connection of its own."""
    async with maintenance.connect() as connection:
        await connection.exec_driver_sql(statement)


async def _finish(statement: asyncio.Task[None]) -> None:
    """
    Wait until `statement` is done, also when the caller is cancelled, which is raised only then.

    The server goes on with a statement whose client is gone, and a second cancellation would not even wait for that.
    A second Ctrl-C during the ``CREATE`` is a forced stop, and can leave the clone.
    """
    cancellation: asyncio.CancelledError | None = None
    with anyio.CancelScope(shield=True):
        while not statement.done():
            try:
                # Unlike `await statement`, this does not cancel the statement with the caller.
                await asyncio.wait({statement})
            except asyncio.CancelledError as error:
                cancellation = error
    if cancellation is not None:
        raise cancellation
    statement.result()


def _may_have_made(creation: asyncio.Task[None]) -> bool:
    """Return whether the clone may exist: always, unless the server answered that it did not make it."""
    if creation.cancelled():
        return True
    error = creation.exception()
    return not isinstance(error, DBAPIError) or error.connection_invalidated


@asynccontextmanager
async def _cloned_database(
    settings: BaseKwikSettings, engines: Iterable[Engine | AsyncEngine]
) -> AsyncGenerator[str, None]:
    """
    Clone the database of `settings`, yield the name of the clone, and drop it, also when it is still in use.

    `engines` are the ones that may be connected to the database; they connect again when they are next used.
    """
    source = _cut(make_url(settings.SQLALCHEMY_DATABASE_URI).database or "", _NAME_BYTES)
    clone = _clone_name(source)
    maintenance = create_async_engine(settings, poolclass=NullPool, database=_MAINTENANCE_DATABASE).execution_options(
        isolation_level="AUTOCOMMIT"
    )
    quoted = maintenance.dialect.identifier_preparer.quote_identifier
    create = f"CREATE DATABASE {quoted(clone)} TEMPLATE {quoted(source)}"
    creation: asyncio.Task[None] | None = None
    try:
        async with _no_idle_connections(engines, source):
            await _fail_on_open_connections(maintenance, source)
            # From here on the server lets nobody connect to the source until the clone is made.
            creation = asyncio.create_task(_execute(maintenance, create))
            await _finish(creation)
        yield clone
    finally:
        # A clone that the server refused to make may be the database of somebody else.
        if creation is not None and _may_have_made(creation):
            drop = f"DROP DATABASE IF EXISTS {quoted(clone)} WITH (FORCE)"
            await _finish(asyncio.create_task(_execute(maintenance, drop)))


@asynccontextmanager
async def _sessions_on_a_clone(
    kwik_app: Kwik, settings: BaseKwikSettings, engines: Iterable[Engine | AsyncEngine]
) -> AsyncGenerator[None, None]:
    """
    Make the application's sessions connect to a clone of the database of `settings`, dropped when the block exits.

    The caller puts the session factory of the application back.
    """
    async with _cloned_database(settings, engines) as clone:
        engine = create_async_engine(kwik_app.settings, database=clone)
        kwik_app.app.state.SessionLocal = create_async_session_factory(engine)
        try:
            yield
        finally:
            with anyio.CancelScope(shield=True):
                await engine.dispose()


@asynccontextmanager
async def client_on_a_clone(
    kwik_app: Kwik,
    *,
    settings: BaseKwikSettings,
    engines: Iterable[Engine | AsyncEngine],
    lifespans: LifespanRegistry,
    allowed_thread_prefixes: tuple[str, ...],
) -> AsyncGenerator[KwikClient, None]:
    """
    Yield a client of `kwik_app` for one test, with the application's sessions on a clone of the worker's database.

    The `concurrent_client` fixture is this, for `kwik_app`; a test that needs a second application makes a fixture
    with it. The pool on the clone has the settings of the application. When the block exits, the application is put
    back to what it was and the clone is dropped, and the test fails if it left dependency overrides, threads or
    asyncio tasks behind.
    """
    async with client_with_sessions(
        kwik_app.app,
        _sessions_on_a_clone(kwik_app, settings, engines),
        lifespans=lifespans,
        allowed_thread_prefixes=allowed_thread_prefixes,
    ) as client:
        client._commits = True  # noqa: SLF001 - the fixture's side of the client
        yield client


def _refuse_sessions(request: pytest.FixtureRequest) -> None:
    """Fail the test when it, or a fixture it uses, has requested one of `_SESSION_FIXTURES` so far."""
    requested = [name for name in _SESSION_FIXTURES if name in request.fixturenames]
    if requested:
        pytest.fail(
            f"concurrent_client cannot be used with the {' and '.join(requested)} fixture: its connection to the "
            "worker's database keeps that from being cloned, and what it writes is not on the clone the application "
            "uses. The test requests it, or a fixture does (client, task_runner, the contexts and the factories use "
            "session), also an autouse one. Read and write with sessions from client.app.state.SessionLocal instead",
            pytrace=False,
        )


@pytest.fixture
async def concurrent_client(  # noqa: PLR0913, PLR0917 - fixtures
    request: pytest.FixtureRequest,
    kwik_app: Kwik,
    settings: BaseKwikSettings,
    engine: AsyncEngine,
    kwik_schema: None,  # noqa: ARG001 - the tables
    admin_user: User,  # noqa: ARG001 - the baseline
    regular_user: User,  # noqa: ARG001 - the baseline
    engine_registry: weakref.WeakSet[Engine | AsyncEngine],
    _kwik_lifespans: LifespanRegistry,
    kwik_allowed_thread_prefixes: tuple[str, ...],
) -> AsyncGenerator[KwikClient, None]:
    """
    Yield a client of `kwik_app` whose requests may run at the same time, on a database of the test's own.

    The database is a clone of the worker's, with the seeded users, and is dropped after the test. Each request has a
    session on a connection of its own from a pool, and what it commits is committed: for a test of concurrency, of a
    commit that must not depend on the request's, or of a cancelled request.

        async def test_reading_at_the_same_time(concurrent_client, admin_user):
            async with concurrent_client.app.state.SessionLocal.begin() as session:
                session.add(Role(name="reader", is_active=True, creator_user_id=admin_user.id))
            users = IdentityAwareTestClient(concurrent_client)

            responses = await asyncio.gather(*(users.get_as(admin_user, "/api/v1/roles/") for _ in range(2)))

            assert [response.status_code for response in responses] == [200, 200]

    The test adds and reads data with sessions of the application, as above; the factories write to `session`, and
    cannot be used. `IdentityAwareTestClient` sends requests as a user. `engine` and any engine that the application
    made itself stay on the worker's database. An `AsyncRunner` connects to the database of its own settings, not to the
    clone.

    A test with `session` or `sync_session` is refused, also when another fixture requests it: `client`, `task_runner`,
    a factory, an autouse fixture. One that is requested only while the test runs fails it at its end. Without
    `task_runner` a test cannot await a task that uses `runner.transaction()`.

    PostgreSQL clones a database only while nobody is connected to it. The fixture closes the idle connections of the
    engines in `engine_registry`. When others are still open after five seconds, the test fails and lists them. A task
    of the application's lifespan goes on using the worker's database, which is allowed while it opens a session now and
    then; one that holds a connection makes the test fail. The database user of `settings` needs the right to create
    databases and to connect to the database `postgres`.

    As with `client`, what the test changes on the application is put back afterwards, and the test fails if it leaves
    dependency overrides, threads or asyncio tasks behind.
    """
    _refuse_sessions(request)
    # An override may have made it before the registry was there.
    engine_registry.add(engine)
    async with client_on_a_clone(
        kwik_app,
        settings=settings,
        engines=engine_registry,
        lifespans=_kwik_lifespans,
        allowed_thread_prefixes=kwik_allowed_thread_prefixes,
    ) as client:
        yield client
    # Again, for a fixture that the test requested while it ran.
    _refuse_sessions(request)
