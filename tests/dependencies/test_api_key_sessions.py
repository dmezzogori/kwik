"""
The time of the last use goes where the session of the request reads the key, whatever gives the request its session.

An application may override `_get_session`: with a session on another database, one that has several, or one that is no
`KwikAsyncSession`. Here two databases have a key with the same id, and that of kwik's own sessions must stay as it is.
"""

from __future__ import annotations

import asyncio
import hashlib
from http import HTTPStatus
from typing import TYPE_CHECKING
from uuid import uuid4

import pytest
from sqlalchemy import Update, select, text
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from kwik.applications import Kwik
from kwik.database import KwikAsyncSession, create_async_engine
from kwik.dependencies.api_key import ApiKeyContext  # noqa: TC001 - FastAPI resolves annotations at runtime
from kwik.dependencies.session import _get_session
from kwik.exceptions import EntityNotFoundError
from kwik.models import ApiKey, Base, User
from kwik.routers import ApiKeyRouter

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator, Callable

    from sqlalchemy.engine import Connection, Engine
    from sqlalchemy.orm import Session

    from kwik.settings import BaseKwikSettings
    from kwik.testing.client import KwikClient

API = "/api/v1/keys"
KEY = "the-key-of-a-tenant"
HEADERS = {"X-API-Key": KEY}
KEY_HASH = hashlib.sha256(KEY.encode()).hexdigest()
SOMEBODY_ELSES_HASH = hashlib.sha256(b"another-key").hexdigest()
KEY_ID = 7
WAIT_LIMIT = 5.0

router = ApiKeyRouter(prefix="/keys")


@router.get("/")
async def owner_of_the_key(context: ApiKeyContext) -> int:
    """Return the user of the key."""
    return context.user.id


@router.get("/lock")
async def lock_the_key(context: ApiKeyContext) -> None:
    """Lock the row of the key from another session, without waiting for it."""
    async with AsyncSession(AsyncEngine(context.session.get_bind(ApiKey))) as other:
        await other.execute(select(ApiKey.id).where(ApiKey.key_hash == KEY_HASH).with_for_update(nowait=True))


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
    engine = create_async_engine(settings, database=name)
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


def writes_elsewhere(reader: AsyncEngine, writer: AsyncEngine) -> type[Session]:
    """Return a class of sessions that read from one engine and write to another, as with a replica."""

    class RoutingSession(KwikAsyncSession.sync_session_class):
        def get_bind(self, _mapper: object = None, *, clause: object = None, **_kwargs: object) -> Engine | Connection:
            return (writer if isinstance(clause, Update) else reader).sync_engine

    return RoutingSession


# Each makes the session of a request from the two engines.
SESSIONS = {
    "kwik": lambda _main, tenant: KwikAsyncSession(tenant),
    "plain": lambda _main, tenant: AsyncSession(tenant),
    "kwik-binds": lambda main, tenant: KwikAsyncSession(main, binds={User: tenant, ApiKey: tenant}),
    "plain-binds": lambda main, tenant: AsyncSession(main, binds={User: tenant, ApiKey: tenant}),
    "kwik-routing": lambda main, tenant: KwikAsyncSession(
        sync_session_class=writes_elsewhere(tenant.execution_options(name="replica"), tenant), bind=main
    ),
}


@pytest.fixture(params=SESSIONS)
def client(
    request: pytest.FixtureRequest, concurrent_client: KwikClient, main: AsyncEngine, tenant: AsyncEngine
) -> KwikClient:
    """Return a client of the application with another session for each request."""
    make: Callable[[AsyncEngine, AsyncEngine], AsyncSession] = SESSIONS[request.param]

    async def get_session() -> AsyncGenerator[AsyncSession, None]:
        async with make(main, tenant) as session:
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


async def test_when_it_counts(client: KwikClient, tenant: AsyncEngine) -> None:
    """A request that fails is no use; one that commits itself is, once."""
    assert (await client.get(f"{API}/fail", headers=HEADERS)).status_code == HTTPStatus.NOT_FOUND
    assert not await was_used(tenant)

    assert (await client.get(f"{API}/twice", headers=HEADERS)).status_code == HTTPStatus.OK
    assert await was_used(tenant)
