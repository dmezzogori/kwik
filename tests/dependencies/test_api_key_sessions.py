"""
The time of the last use goes where the session of the request reads the key, whatever gives the request its session.

An application may override `_get_session`: with a session on another database, one that has several, or one that is no
`KwikAsyncSession`. Here two databases have a key with the same id, and that of kwik's own sessions must stay as it is.
"""

from __future__ import annotations

import asyncio
import hashlib
from contextlib import aclosing
from http import HTTPStatus
from typing import TYPE_CHECKING
from uuid import uuid4

import pytest
from fastapi import Request  # noqa: TC002 - FastAPI resolves endpoint annotations at runtime
from sqlalchemy import Update, func, inspect, select, text
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_scoped_session, async_sessionmaker

from kwik.applications import Kwik
from kwik.database import KwikAsyncSession, create_async_engine, create_async_session_factory
from kwik.dependencies.api_key import ApiKeyContext  # noqa: TC001 - FastAPI resolves annotations at runtime
from kwik.dependencies.session import _get_session
from kwik.exceptions import EntityNotFoundError
from kwik.models import ApiKey, Base, User
from kwik.routers import ApiKeyRouter

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator, Generator

    from sqlalchemy import Engine
    from sqlalchemy.orm import Mapper, Session

    from kwik.settings import BaseKwikSettings
    from kwik.testing.client import KwikClient

API = "/api/v1/keys"
KEY = "the-key-of-a-tenant"
HEADERS = {"X-API-Key": KEY}
KEY_HASH = hashlib.sha256(KEY.encode()).hexdigest()
SOMEBODY_ELSES_HASH = hashlib.sha256(b"another-key").hexdigest()
KEY_ID = 7
# Holds until the end of the transaction, as `SET LOCAL` does.
SET_TENANT = select(func.set_config("kwik.tenant", "acme", True))  # noqa: FBT003 - an argument of PostgreSQL
TENANT = select(func.current_setting("kwik.tenant"))
# Only ends a test that waits for the pool, whose own timeout is longer.
WAIT_LIMIT = 5.0
TWO_CONNECTIONS = {"POSTGRES_POOL_SIZE": 2, "POSTGRES_MAX_OVERFLOW": 0, "POSTGRES_POOL_TIMEOUT": WAIT_LIMIT * 2}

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


@router.get("/fail")
async def fail(_context: ApiKeyContext) -> None:
    """Fail after the key was accepted."""
    raise EntityNotFoundError


@router.get("/begin")
async def begin_a_transaction(context: ApiKeyContext) -> int:
    """Begin a transaction, which SQLAlchemy refuses to a session that is in one."""
    async with context.session.begin():
        return await context.session.scalar(select(User.id))


@router.get("/tenant")
async def name_of_the_tenant(context: ApiKeyContext) -> str:
    """Return what the session was told at the beginning of its transaction."""
    return await context.session.scalar(TENANT)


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


def scoped(factory: async_sessionmaker[AsyncSession]) -> async_scoped_session[AsyncSession]:
    """Return what gives each request a session of `factory`, and is no `AsyncSession` itself."""
    return async_scoped_session(factory, scopefunc=asyncio.current_task)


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
    "kwik-scoped": lambda _main, tenant: scoped(create_async_session_factory(tenant)),
    "plain-scoped": lambda _main, tenant: scoped(async_sessionmaker(tenant)),
}


@pytest.fixture(params=SESSIONS)
def client(
    request: pytest.FixtureRequest, concurrent_client: KwikClient, main: AsyncEngine, tenant: AsyncEngine
) -> Generator[KwikClient, None, None]:
    """Return a client of the application with another session for each request."""

    async def get_session() -> AsyncGenerator[AsyncSession, None]:
        async with aclosing(SESSIONS[request.param](main, tenant)) as session:
            yield session

    with pytest.MonkeyPatch.context() as patch:
        patch.setitem(concurrent_client.app.dependency_overrides, _get_session, get_session)
        yield concurrent_client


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


async def test_the_endpoint_begins_outside_of_a_transaction(client: KwikClient) -> None:
    """Whether the time was due, as for the first request, or not: what works once works again."""
    answers = [await client.get(f"{API}/begin", headers=HEADERS) for _ in range(2)]

    assert [answer.status_code for answer in answers] == [HTTPStatus.OK] * 2


async def test_a_request_that_fails_counts(client: KwikClient, tenant: AsyncEngine) -> None:
    """The time is committed before the endpoint begins."""
    assert (await client.get(f"{API}/fail", headers=HEADERS)).status_code == HTTPStatus.NOT_FOUND

    assert await was_used(tenant)


async def test_no_request_holds_one_connection_and_waits_for_another(client: KwikClient, tenant: AsyncEngine) -> None:
    """As many requests as connections: each gives back the one with which it has read the key before it writes."""
    client.app.state.arrivals = asyncio.Barrier(tenant.pool.size())

    async with asyncio.timeout(WAIT_LIMIT):
        responses = await asyncio.gather(
            *(client.get(f"{API}/meet", headers=HEADERS) for _ in range(tenant.pool.size()))
        )

    assert {response.status_code for response in responses} == {HTTPStatus.OK}
    assert await was_used(tenant)


@pytest.mark.parametrize("kind", [KwikAsyncSession, AsyncSession])
async def test_a_transaction_that_has_begun_goes_on(
    concurrent_client: KwikClient, tenant: AsyncEngine, kind: type[AsyncSession]
) -> None:
    """What the application did in it before the key was read is not committed, and the time is written in it."""

    async def get_session() -> AsyncGenerator[AsyncSession, None]:
        async with kind(tenant) as session:
            await session.execute(SET_TENANT)
            yield session

    with pytest.MonkeyPatch.context() as patch:
        patch.setitem(concurrent_client.app.dependency_overrides, _get_session, get_session)
        await concurrent_client.get(f"{API}/fail", headers=HEADERS)
        assert not await was_used(tenant)
        response = await concurrent_client.get(f"{API}/tenant", headers=HEADERS)

    assert response.json() == "acme"
    assert await was_used(tenant)
