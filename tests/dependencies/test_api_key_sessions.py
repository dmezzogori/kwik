"""
The time of the last use goes where the session of the request reads the key, whatever gives the request its session.

An application may override `_get_session`: with a session on another database, one that has several, or one that is no
`KwikAsyncSession`. Here two databases have a key with the same id, and that of kwik's own sessions must stay as it is.
"""

from __future__ import annotations

import asyncio
import hashlib
from contextlib import contextmanager
from http import HTTPStatus
from typing import TYPE_CHECKING
from uuid import uuid4

import pytest
from fastapi import Request  # noqa: TC002 - FastAPI resolves endpoint annotations at runtime
from sqlalchemy import Engine, Update, event, inspect, select, text
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from kwik.applications import Kwik
from kwik.database import KwikAsyncSession, after_commit, create_async_engine
from kwik.dependencies.api_key import ApiKeyContext  # noqa: TC001 - FastAPI resolves annotations at runtime
from kwik.dependencies.session import _get_session
from kwik.exceptions import EntityNotFoundError
from kwik.models import ApiKey, Base, User
from kwik.routers import ApiKeyRouter

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator, Callable, Generator

    from sqlalchemy.orm import Mapper, Session

    from kwik.settings import BaseKwikSettings
    from kwik.testing.client import KwikClient

API = "/api/v1/keys"
KEY = "the-key-of-a-tenant"
HEADERS = {"X-API-Key": KEY}
KEY_HASH = hashlib.sha256(KEY.encode()).hexdigest()
SOMEBODY_ELSES_HASH = hashlib.sha256(b"another-key").hexdigest()
KEY_ID = 7
NEW_NAME = "Renamed"
# Only ends a test that waits for the pool, whose own timeout is longer.
WAIT_LIMIT = 5.0
TWO_CONNECTIONS = {"POSTGRES_POOL_SIZE": 2, "POSTGRES_MAX_OVERFLOW": 0, "POSTGRES_POOL_TIMEOUT": WAIT_LIMIT * 2}
LOCK_TABLE = text("LOCK TABLE api_keys IN SHARE MODE")

router = ApiKeyRouter(prefix="/keys")


@router.get("/")
async def owner_of_the_key(context: ApiKeyContext) -> int:
    """Return the user of the key."""
    return context.user.id


@router.get("/lock")
async def lock_the_key(context: ApiKeyContext) -> None:
    """Lock the row of the key from another session, without waiting for it."""
    async with AsyncSession(AsyncEngine(context.session.get_bind(inspect(ApiKey)))) as other:
        await other.execute(select(ApiKey.id).where(ApiKey.key_hash == KEY_HASH).with_for_update(nowait=True))


@router.get("/meet")
async def meet(request: Request, _context: ApiKeyContext) -> None:
    """Wait until both requests of the test are here."""
    await request.app.state.arrivals.wait()


async def call(called: asyncio.Event) -> None:
    """Do what a callback of a commit does: wait, and then have an effect."""
    await asyncio.sleep(0)
    called.set()


@router.get("/timeout")
async def commit_in_time(context: ApiKeyContext) -> dict[str, object]:
    """Commit within a time that is over while the use is written, and go on with the session."""
    session, called, timed_out = context.session, asyncio.Event(), False
    user_id, context.user.name = context.user.id, NEW_NAME
    if isinstance(session, KwikAsyncSession):
        after_commit(session, call, called)
    else:
        # It has no callbacks.
        called.set()
    timeout = asyncio.timeout(None)

    def end_the_time(_connection: object, _cursor: object, statement: str, *_others: object) -> None:
        if statement.startswith("UPDATE api_keys"):
            timeout.reschedule(asyncio.get_running_loop().time())

    event.listen(Engine, "before_cursor_execute", end_the_time)
    try:
        async with timeout:
            await session.commit()
    except TimeoutError:
        timed_out = True
    finally:
        event.remove(Engine, "before_cursor_execute", end_the_time)
    name = await session.scalar(select(User.name).where(User.id == user_id))
    return {"timed_out": timed_out, "called": called.is_set(), "name": name}


@router.get("/fail")
async def fail(_context: ApiKeyContext) -> None:
    """Fail after the key was accepted."""
    raise EntityNotFoundError


@router.get("/twice")
async def commit_twice(context: ApiKeyContext) -> None:
    """Release a savepoint and commit, and go on in another transaction."""
    async with context.session.begin_nested():
        await context.session.execute(text("SELECT 1"))
    await context.session.commit()
    await context.session.execute(text("SELECT 1"))


@pytest.fixture(scope="session")
def kwik_app(settings: BaseKwikSettings) -> Kwik:
    """Return an application whose routes take an API key."""
    return Kwik(settings=settings, api_router=router)


@pytest.fixture
async def tenant(settings: BaseKwikSettings) -> AsyncGenerator[AsyncEngine, None]:
    """Return an engine for a database of its own, with the tables of kwik and the key of the requests."""
    name = f"kwik_tenant_{uuid4().hex}"
    maintenance = create_async_engine(settings).execution_options(isolation_level="AUTOCOMMIT")
    engine = create_async_engine(settings.model_copy(update=TWO_CONNECTIONS), database=name)
    try:
        async with maintenance.connect() as connection:
            await connection.execute(text(f"CREATE DATABASE {name}"))
        async with engine.begin() as connection:
            await connection.run_sync(Base.metadata.create_all)
        async with AsyncSession(engine) as session:
            await add_key(session, key_hash=KEY_HASH)
        yield engine
    finally:
        await engine.dispose()
        async with maintenance.connect() as connection:
            await connection.execute(text(f"DROP DATABASE IF EXISTS {name} WITH (FORCE)"))
        await maintenance.dispose()


@pytest.fixture
async def main(concurrent_client: KwikClient) -> AsyncEngine:
    """Return the engine of kwik's own sessions, in whose database the key with the same id is another."""
    async with concurrent_client.app.state.SessionLocal() as session:
        await add_key(session, key_hash=SOMEBODY_ELSES_HASH)
        return session.bind


async def add_key(session: AsyncSession, *, key_hash: str) -> None:
    """Commit a user and a key with the id `KEY_ID`."""
    user = User(name="Tenant", surname="User", email=f"{uuid4()}@example.com", hashed_password="", is_active=True)
    session.add(ApiKey(id=KEY_ID, user=user, name="ERP", key_hash=key_hash, key_suffix=KEY[-4:]))
    await session.commit()


async def was_used(engine: AsyncEngine) -> bool:
    """Return whether the key of a database has a time."""
    async with AsyncSession(engine) as session:
        return await session.scalar(select(ApiKey.last_used_at).where(ApiKey.id == KEY_ID)) is not None


def writes_elsewhere(base: type[Session], reader: AsyncEngine, writer: AsyncEngine) -> type[Session]:
    """Return a class of sessions that read from one engine and write to another, as SQLAlchemy shows for a replica."""

    class RoutingSession(base):
        def get_bind(self, mapper: Mapper | None = None, clause: object = None, **_kwargs: object) -> Engine:
            assert mapper is None or issubclass(mapper.class_, Base)
            return (writer if self._flushing or isinstance(clause, Update) else reader).sync_engine

    return RoutingSession


def routing(session: type[AsyncSession], reader: AsyncEngine, writer: AsyncEngine) -> AsyncSession:
    """Return a session of a class that `writes_elsewhere` makes."""
    return session(sync_session_class=writes_elsewhere(session.sync_session_class, reader, writer))


# Each makes the session of a request from the two engines.
SESSIONS = {
    "kwik": lambda _main, tenant: KwikAsyncSession(tenant),
    "plain": lambda _main, tenant: AsyncSession(tenant),
    "kwik-binds": lambda main, tenant: KwikAsyncSession(main, binds={User: tenant, ApiKey: tenant}),
    "plain-binds": lambda main, tenant: AsyncSession(main, binds={User: tenant, ApiKey: tenant}),
    "kwik-routing": lambda _main, tenant: routing(KwikAsyncSession, tenant.execution_options(name="replica"), tenant),
    "plain-routing": lambda _main, tenant: routing(AsyncSession, tenant.execution_options(name="replica"), tenant),
}


@contextmanager
def sessions_of(client: KwikClient, make: Callable[[], AsyncSession]) -> Generator[KwikClient, None, None]:
    """Give each request of the client a session that `make` returns."""

    async def get_session() -> AsyncGenerator[AsyncSession, None]:
        async with make() as session:
            yield session

    with pytest.MonkeyPatch.context() as patch:
        patch.setitem(client.app.dependency_overrides, _get_session, get_session)
        yield client


@pytest.fixture(params=SESSIONS)
def client(
    request: pytest.FixtureRequest, concurrent_client: KwikClient, main: AsyncEngine, tenant: AsyncEngine
) -> Generator[KwikClient, None, None]:
    """Return a client of the application with another session for each request."""
    with sessions_of(concurrent_client, lambda: SESSIONS[request.param](main, tenant)) as client:
        yield client


async def test_the_key_of_the_request_gets_the_time(client: KwikClient, main: AsyncEngine, tenant: AsyncEngine) -> None:
    """In its database, and the key with the same id in the other database does not."""
    response = await client.get(f"{API}/", headers=HEADERS)

    assert response.status_code == HTTPStatus.OK
    assert await was_used(tenant)
    assert not await was_used(main)


async def test_nobody_waits_for_the_key(client: KwikClient, tenant: AsyncEngine) -> None:
    """Its row is free while the endpoint runs, and one that somebody else holds is left alone."""
    assert (await client.get(f"{API}/lock", headers=HEADERS)).status_code == HTTPStatus.OK
    async with AsyncSession(tenant) as holder:
        await holder.execute(select(ApiKey.id).with_for_update())
        async with asyncio.timeout(WAIT_LIMIT):
            assert (await client.get(f"{API}/", headers=HEADERS)).status_code == HTTPStatus.OK


async def test_when_it_counts(client: KwikClient, tenant: AsyncEngine) -> None:
    """A request that fails is no use; one that commits itself is, once."""
    assert (await client.get(f"{API}/fail", headers=HEADERS)).status_code == HTTPStatus.NOT_FOUND
    assert not await was_used(tenant)

    assert (await client.get(f"{API}/twice", headers=HEADERS)).status_code == HTTPStatus.OK
    assert await was_used(tenant)


async def test_no_request_holds_one_connection_and_waits_for_another(
    client: KwikClient, tenant: AsyncEngine, loguru_messages: list[str]
) -> None:
    """As many requests as connections: each of them writes after it has given its own back."""
    client.app.state.arrivals = asyncio.Barrier(tenant.pool.size())

    async with asyncio.timeout(WAIT_LIMIT):
        await asyncio.gather(*(client.get(f"{API}/meet", headers=HEADERS) for _ in range(tenant.pool.size())))

    assert await was_used(tenant)
    assert not [message for message in loguru_messages if "last use" in message]


@pytest.mark.parametrize("kind", [KwikAsyncSession, AsyncSession])
async def test_a_request_does_not_wait_long_for_the_pool(
    concurrent_client: KwikClient,
    tenant: AsyncEngine,
    settings: BaseKwikSettings,
    kind: type[AsyncSession],
    loguru_messages: list[str],
) -> None:
    """When the database for the writes has no connection to give: it says so in one line and answers."""
    replica = create_async_engine(settings, database=tenant.url.database)
    holders = [AsyncSession(tenant) for _ in range(tenant.pool.size())]
    try:
        with sessions_of(concurrent_client, lambda: routing(kind, replica, tenant)) as client:
            for holder in holders:
                await holder.execute(text("SELECT 1"))
            async with asyncio.timeout(WAIT_LIMIT):
                response = await client.get(f"{API}/", headers=HEADERS)
    finally:
        for holder in holders:
            await holder.close()
        await replica.dispose()

    assert response.status_code == HTTPStatus.OK
    (message,) = [message for message in loguru_messages if "last use" in message]
    assert "no database connection" in message
    assert len(message.splitlines()) == 1


async def test_a_timeout_during_the_write(client: KwikClient, tenant: AsyncEngine, settings: BaseKwikSettings) -> None:
    """The commit is done, its callbacks have run, and the session can be used, as if nothing had been written."""
    # A connection of its own, since a request may need both of the tenant.
    other = create_async_engine(settings, database=tenant.url.database)
    async with AsyncSession(other) as holder:
        await holder.execute(LOCK_TABLE)
        response = await client.get(f"{API}/timeout", headers=HEADERS)
    await other.dispose()

    assert response.status_code == HTTPStatus.OK
    answer = response.json()
    assert answer["timed_out"] is True
    assert answer["name"] == NEW_NAME
    assert answer["called"] is True
