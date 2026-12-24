"""
Requests with one API key at the same time, on connections of their own and with real commits.

They do not wait for each other: no request holds the row of the key, and the time of the last use is written once a
minute, after the request, and only if nobody else holds the row.
"""

from __future__ import annotations

import asyncio
import hashlib
from datetime import UTC, datetime, timedelta
from http import HTTPStatus
from typing import TYPE_CHECKING

import anyio
import pytest
from fastapi import Request  # noqa: TC002 - FastAPI resolves endpoint annotations at runtime
from sqlalchemy import event, select, text

from kwik.applications import Kwik
from kwik.database import after_commit, create_async_session_factory
from kwik.dependencies.api_key import LAST_USED_INTERVAL, ApiKeyContext
from kwik.exceptions import EntityNotFoundError
from kwik.models import ApiKey
from kwik.routers import ApiKeyRouter

if TYPE_CHECKING:
    from kwik.models import User
    from kwik.settings import BaseKwikSettings
    from kwik.testing.client import KwikClient

API = "/api/v1/keys"
KEY = "the-key-of-an-integration"
HEADERS = {"X-API-Key": KEY}
KEY_HASH = hashlib.sha256(KEY.encode()).hexdigest()
REQUESTS = 5
# Only ends a test whose requests wait for each other.
MEETING_TIMEOUT = 5.0
# Shorter than the write waits for a table.
LEAVES_AFTER = 0.02
LOCK_TABLE = text("LOCK TABLE api_keys IN SHARE MODE")
RECENTLY = LAST_USED_INTERVAL / 2
LONG_AGO = LAST_USED_INTERVAL * 2

router = ApiKeyRouter(prefix="/keys")


@router.get("/meet")
async def meet(request: Request, context: ApiKeyContext) -> int:
    """Wait until all requests of the test are here."""
    async with asyncio.timeout(MEETING_TIMEOUT):
        await request.app.state.arrivals.wait()
    return context.user.id


@router.get("/lock")
async def lock_the_key(request: Request, _context: ApiKeyContext) -> None:
    """Lock the row of the key from another session, without waiting for it."""
    async with request.app.state.SessionLocal() as other:
        await other.execute(select(ApiKey.id).where(ApiKey.key_hash == KEY_HASH).with_for_update(nowait=True))


@router.get("/fail")
async def fail(_context: ApiKeyContext) -> None:
    """Fail after the key was accepted."""
    raise EntityNotFoundError


@router.get("/leave")
async def leave(request: Request, context: ApiKeyContext) -> bool:
    """Commit while a scope is cancelled, and return whether the callback of the commit has run."""
    announced = asyncio.Event()
    after_commit(context.session, announced.set)
    with anyio.CancelScope() as scope:
        asyncio.get_running_loop().call_later(request.app.state.leaves_after, scope.cancel)
        await context.session.commit()
    return scope.cancel_called and announced.is_set()


@pytest.fixture(scope="session")
def kwik_app(settings: BaseKwikSettings) -> Kwik:
    """Return an application whose routes take an API key."""
    return Kwik(settings=settings, api_router=router)


async def add_key(client: KwikClient, user: User, *, last_used_at: datetime | None = None) -> None:
    """Commit the row of the key."""
    async with client.app.state.SessionLocal.begin() as session:
        session.add(
            ApiKey(user_id=user.id, name="ERP", key_hash=KEY_HASH, key_suffix=KEY[-4:], last_used_at=last_used_at)
        )


async def last_use(client: KwikClient) -> datetime | None:
    """Read the time that the row has."""
    async with client.app.state.SessionLocal() as session:
        return await session.scalar(select(ApiKey.last_used_at).where(ApiKey.key_hash == KEY_HASH))


def assert_one_warning(messages: list[str], reason: str) -> None:
    """Check that the log has one line about the time of the last use, which names the reason."""
    (message,) = [message for message in messages if "last use" in message]
    assert "WARNING" in message
    assert reason in message
    assert len(message.splitlines()) == 1


async def test_they_run_at_the_same_time(concurrent_client: KwikClient, admin_user: User) -> None:
    """All of them are in the endpoint together, also when the time is due, and it is written."""
    await add_key(concurrent_client, admin_user)
    concurrent_client.app.state.arrivals = asyncio.Barrier(REQUESTS)
    started = datetime.now(UTC)

    responses = await asyncio.gather(*(concurrent_client.get(f"{API}/meet", headers=HEADERS) for _ in range(REQUESTS)))

    assert [response.json() for response in responses] == [admin_user.id] * REQUESTS
    used = await last_use(concurrent_client)
    assert used is not None
    assert started <= used <= datetime.now(UTC)


async def test_a_request_has_one_connection_at_a_time(concurrent_client: KwikClient, admin_user: User) -> None:
    """The time is written after the first has gone back: with a pool that is empty nobody holds one and waits."""
    await add_key(concurrent_client, admin_user)
    concurrent_client.app.state.arrivals = asyncio.Barrier(1)
    async with concurrent_client.app.state.SessionLocal() as session:
        pool = session.bind.sync_engine.pool
    in_use: list[int] = []

    def note(*_arguments: object) -> None:
        in_use.append(pool.checkedout())

    event.listen(pool, "checkout", note)
    await concurrent_client.get(f"{API}/meet", headers=HEADERS)
    event.remove(pool, "checkout", note)

    assert in_use == [1, 1]
    assert await last_use(concurrent_client) is not None


async def test_the_row_is_free_while_the_endpoint_runs(concurrent_client: KwikClient, admin_user: User) -> None:
    """Whoever revokes the key does not wait for a request that uses it."""
    await add_key(concurrent_client, admin_user)

    assert (await concurrent_client.get(f"{API}/lock", headers=HEADERS)).status_code == HTTPStatus.OK


@pytest.mark.parametrize(("age", "is_written"), [(RECENTLY, False), (LONG_AGO, True)])
async def test_the_time_is_written_when_it_is_old(
    concurrent_client: KwikClient, admin_user: User, age: timedelta, *, is_written: bool
) -> None:
    """So a key that is used all the time costs one write a minute."""
    before = datetime.now(UTC) - age
    await add_key(concurrent_client, admin_user, last_used_at=before)

    await concurrent_client.get(f"{API}/lock", headers=HEADERS)

    assert (await last_use(concurrent_client) != before) is is_written


async def test_a_row_that_somebody_holds_is_left_alone(concurrent_client: KwikClient, admin_user: User) -> None:
    """The request does not wait for a lock of others; a later one writes the time."""
    await add_key(concurrent_client, admin_user)
    concurrent_client.app.state.arrivals = asyncio.Barrier(1)

    async with concurrent_client.app.state.SessionLocal() as holder:
        await holder.execute(select(ApiKey.id).with_for_update())
        async with asyncio.timeout(MEETING_TIMEOUT):
            response = await concurrent_client.get(f"{API}/meet", headers=HEADERS)
        assert response.status_code == HTTPStatus.OK
        assert await last_use(concurrent_client) is None

    await concurrent_client.get(f"{API}/meet", headers=HEADERS)
    assert await last_use(concurrent_client) is not None


async def test_a_table_that_somebody_holds(
    concurrent_client: KwikClient, admin_user: User, loguru_messages: list[str]
) -> None:
    """As the creation of an index does: the request gives up the time soon, and says so in one line."""
    await add_key(concurrent_client, admin_user)
    concurrent_client.app.state.arrivals = asyncio.Barrier(1)

    async with concurrent_client.app.state.SessionLocal() as holder:
        await holder.execute(LOCK_TABLE)
        async with asyncio.timeout(MEETING_TIMEOUT):
            response = await concurrent_client.get(f"{API}/meet", headers=HEADERS)
        assert response.status_code == HTTPStatus.OK

    assert_one_warning(loguru_messages, "LockNotAvailable")
    await concurrent_client.get(f"{API}/meet", headers=HEADERS)
    assert await last_use(concurrent_client) is not None


async def test_a_database_that_is_only_read(
    concurrent_client: KwikClient, admin_user: User, loguru_messages: list[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    """The request is answered, with one line in the log and no traceback."""
    await add_key(concurrent_client, admin_user)
    concurrent_client.app.state.arrivals = asyncio.Barrier(1)
    async with concurrent_client.app.state.SessionLocal() as session:
        engine = session.bind.execution_options(postgresql_readonly=True)
    monkeypatch.setattr(concurrent_client.app.state, "SessionLocal", create_async_session_factory(engine))

    response = await concurrent_client.get(f"{API}/meet", headers=HEADERS)

    assert response.status_code == HTTPStatus.OK
    assert_one_warning(loguru_messages, "ReadOnlySqlTransaction")


async def test_a_cancelled_request_runs_its_callbacks(concurrent_client: KwikClient, admin_user: User) -> None:
    """The write of the time comes before them, and whoever cancels the request does not interrupt it."""
    await add_key(concurrent_client, admin_user)
    concurrent_client.app.state.leaves_after = LEAVES_AFTER

    async with concurrent_client.app.state.SessionLocal() as holder:
        await holder.execute(LOCK_TABLE)
        async with asyncio.timeout(MEETING_TIMEOUT):
            response = await concurrent_client.get(f"{API}/leave", headers=HEADERS)

    assert response.json() is True


async def test_a_request_that_fails_does_not_count(concurrent_client: KwikClient, admin_user: User) -> None:
    """Its transaction is rolled back, and nothing is written after it."""
    await add_key(concurrent_client, admin_user)

    assert (await concurrent_client.get(f"{API}/fail", headers=HEADERS)).status_code == HTTPStatus.NOT_FOUND

    assert await last_use(concurrent_client) is None
