"""
Requests with one API key at the same time, on connections of their own and with real commits.

They do not wait for each other: the time of the last use is written once a minute, in a transaction that ends before
the endpoint begins, and only if nobody else holds the row of the key.
"""

from __future__ import annotations

import asyncio
import hashlib
from datetime import UTC, datetime, timedelta
from http import HTTPStatus
from typing import TYPE_CHECKING
from uuid import uuid4

import pytest
from fastapi import Request  # noqa: TC002 - FastAPI resolves endpoint annotations at runtime
from sqlalchemy import select

from kwik.applications import Kwik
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


@router.get("/overtaken")
async def change_user_and_key(request: Request, context: ApiKeyContext) -> None:
    """Change the user and then the key; the first request waits in between, until the second has changed the user."""
    state = request.app.state
    if not state.first_is_here.is_set():
        state.first_is_here.set()
        await state.user_is_changed.wait()
    context.user.surname = str(uuid4())
    await context.session.flush()
    state.user_is_changed.set()
    (await own_key(context)).name = str(uuid4())


@router.get("/revoke")
async def revoke(context: ApiKeyContext) -> None:
    """Revoke the key of the request."""
    (await own_key(context)).revoked_at = datetime.now(UTC)


@router.get("/delete")
async def delete(context: ApiKeyContext) -> None:
    """Delete the key of the request."""
    await context.session.delete(await own_key(context))


@router.get("/deactivate")
async def deactivate(context: ApiKeyContext) -> None:
    """Deactivate the user of the key."""
    context.user.is_active = False


async def own_key(context: ApiKeyContext) -> ApiKey:
    """Return the key of the request, as an endpoint reads it."""
    return (await context.session.scalars(select(ApiKey).where(ApiKey.key_hash == KEY_HASH))).one()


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


async def test_requests_that_change_the_key_do_not_block_each_other(
    concurrent_client: KwikClient, admin_user: User
) -> None:
    """Also when the one that wrote the time is overtaken: it holds no lock that the other needs."""
    await add_key(concurrent_client, admin_user)
    state = concurrent_client.app.state
    state.first_is_here, state.user_is_changed = asyncio.Event(), asyncio.Event()

    async with asyncio.timeout(MEETING_TIMEOUT), asyncio.TaskGroup() as group:
        first = group.create_task(concurrent_client.get(f"{API}/overtaken", headers=HEADERS))
        await state.first_is_here.wait()
        second = group.create_task(concurrent_client.get(f"{API}/overtaken", headers=HEADERS))

    assert [first.result().status_code, second.result().status_code] == [HTTPStatus.OK] * 2


@pytest.mark.parametrize(
    ("change", "reason"),
    [
        ("revoke", "API key has been revoked"),
        ("delete", "Invalid API key"),
        ("deactivate", "API key owner is inactive"),
    ],
)
async def test_an_endpoint_that_ends_its_own_key(
    concurrent_client: KwikClient, admin_user: User, change: str, reason: str
) -> None:
    """The change is kept, and the next request is refused."""
    await add_key(concurrent_client, admin_user)

    assert (await concurrent_client.get(f"{API}/{change}", headers=HEADERS)).status_code == HTTPStatus.OK

    refused = await concurrent_client.get(f"{API}/{change}", headers=HEADERS)
    assert refused.status_code == HTTPStatus.UNAUTHORIZED
    assert refused.json()["detail"] == reason


async def test_a_request_that_fails_counts(concurrent_client: KwikClient, admin_user: User) -> None:
    """The key was accepted, whatever the endpoint does then."""
    await add_key(concurrent_client, admin_user)

    assert (await concurrent_client.get(f"{API}/fail", headers=HEADERS)).status_code == HTTPStatus.NOT_FOUND

    assert await last_use(concurrent_client) is not None
