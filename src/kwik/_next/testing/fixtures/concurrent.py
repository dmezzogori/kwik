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
from contextlib import aclosing, asynccontextmanager
from typing import TYPE_CHECKING
from uuid import uuid4

import anyio
import pytest
from sqlalchemy import event, make_url, text
from sqlalchemy.ext.asyncio import AsyncEngine
from sqlalchemy.pool import NullPool

from kwik._next.testing.client import KwikClient
from kwik._next.testing.fixtures.app_client import _LeakCheck, _restored
from kwik.concurrency import run_blocking
from kwik.database import create_async_engine, create_async_session_factory

if TYPE_CHECKING:
    import weakref
    from collections.abc import AsyncGenerator, Iterable

    from sqlalchemy.engine import URL, Engine
    from sqlalchemy.pool import ConnectionPoolEntry

    from kwik._next.applications import Kwik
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
_WITH_SESSION = (
    "concurrent_client cannot be used with the session fixture, which holds a connection to the database that has to "
    "be cloned. The test, a fixture it uses (client, the contexts and the factories use session) or an autouse fixture "
    "requests it: read and write with sessions from app.state.SessionLocal of the application instead"
)


def _close_on_return(_connection: object, record: ConnectionPoolEntry) -> None:
    """Close a connection that comes back to its pool."""
    record.invalidate()


async def _dispose_engines(engines: Iterable[Engine | AsyncEngine], url: URL) -> None:
    """
    Close the idle connections of the engines on the database of `url`, whose host may be spelled in another way.

    A connection that is in use now is closed when it comes back.
    """
    for engine in list(engines):
        if (engine.url.database, engine.url.port) != (url.database, url.port):
            continue
        replaced = engine.pool
        if isinstance(engine, AsyncEngine):
            await engine.dispose()
        else:
            await run_blocking(engine.dispose)
        # `dispose` gives the engine a new pool. Without this a connection in use would come back to the old one, where
        # nothing closes it, and the next test could not clone the database either.
        event.listen(replaced, "checkin", _close_on_return)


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
            "Close what a fixture or another test holds (sync_session holds one), and add an engine that kwik did not "
            "create to the engine_registry fixture",
            pytrace=False,
        )


@asynccontextmanager
async def _cloned_database(
    settings: BaseKwikSettings, engines: Iterable[Engine | AsyncEngine]
) -> AsyncGenerator[str, None]:
    """
    Clone the database of `settings`, yield the name of the clone, and drop it, also when it is still in use.

    `engines` are the ones that may be connected to the database; they connect again when they are next used.
    """
    url = make_url(settings.SQLALCHEMY_DATABASE_URI)
    maintenance = create_async_engine(settings, poolclass=NullPool, database=_MAINTENANCE_DATABASE).execution_options(
        isolation_level="AUTOCOMMIT"
    )
    quoted = maintenance.dialect.identifier_preparer.quote_identifier
    clone = f"{url.database}_c_{uuid4().hex[:8]}"
    await _dispose_engines(engines, url)
    await _fail_on_open_connections(maintenance, url.database)
    try:
        # Shielded: when the client goes away the server still completes the statement, possibly after the DROP below.
        with anyio.CancelScope(shield=True):
            async with maintenance.connect() as connection:
                await connection.exec_driver_sql(f"CREATE DATABASE {quoted(clone)} TEMPLATE {quoted(url.database)}")
        yield clone
    finally:
        with anyio.CancelScope(shield=True):
            async with maintenance.connect() as connection:
                await connection.exec_driver_sql(f"DROP DATABASE IF EXISTS {quoted(clone)} WITH (FORCE)")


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
    app = kwik_app.app
    # Before the database is cloned, so that the clone has what the start-up writes.
    await lifespans.start(app)
    async with _cloned_database(settings, engines) as clone:
        engine = create_async_engine(kwik_app.settings, database=clone)
        problems: list[str] = []
        leaks = _LeakCheck(lifespans, allowed_thread_prefixes)
        try:
            with _restored(app, problems):
                app.state.SessionLocal = create_async_session_factory(engine)
                async with aclosing(KwikClient(app)) as client:
                    client._commits = True  # noqa: SLF001 - the fixture's side of the client
                    yield client
            problems += await leaks.problems()
        finally:
            with anyio.CancelScope(shield=True):
                await engine.dispose()
    if problems:
        pytest.fail("\n".join(problems), pytrace=False)


@pytest.fixture
async def concurrent_client(  # noqa: PLR0913, PLR0917 - fixtures
    request: pytest.FixtureRequest,
    kwik_app: Kwik,
    settings: BaseKwikSettings,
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
    commit that must not depend on the request's, or of a cancelled request. The test reads and writes the clone with
    sessions of its own from `client.app.state.SessionLocal`; `engine` and an engine that the application made itself
    stay on the worker's database.

    A test cannot use it with `session`, nor with a fixture that requests `session`, autouse fixtures included. The
    test fails when a connection to the worker's database is open that is not an idle one of an engine in
    `engine_registry`. As with `client`, what the test changes on the application is put back afterwards, and the test
    fails if it leaves dependency overrides, threads or asyncio tasks behind.
    """
    if "session" in request.fixturenames:
        pytest.fail(_WITH_SESSION, pytrace=False)
    async with client_on_a_clone(
        kwik_app,
        settings=settings,
        engines=engine_registry,
        lifespans=_kwik_lifespans,
        allowed_thread_prefixes=kwik_allowed_thread_prefixes,
    ) as client:
        yield client
