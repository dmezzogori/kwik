"""
The behaviour of kwik when requests run at the same time, on connections of their own and with real commits.

- More requests at once than the pool has connections all succeed: each uses one connection, and nothing that a request
  needs while it has one is taken by a request that waits for one.
- Two refreshes of one token at the same time return the same successor, with a store that keeps the auth sessions in
  the database and writes them through the session of the request.
- What a session of its own commits during a request stays when the request fails.
- A request that is cancelled gives its connection back.

The tests use `concurrent_client`, so all that they write is on a database that is dropped after each of them.
"""

from __future__ import annotations

import asyncio
from dataclasses import asdict
from datetime import datetime  # noqa: TC003 - SQLAlchemy resolves the mapped annotations at runtime
from http import HTTPStatus
from typing import TYPE_CHECKING, Literal

import anyio
import pytest
from fastapi import APIRouter, Depends, Request
from sqlalchemy import DateTime, String, insert, or_, select, text, update
from sqlalchemy.orm import Mapped, mapped_column

from kwik.api.endpoints import login_router
from kwik.applications import Kwik
from kwik.auth import AuthSession, open_session
from kwik.database import async_session_scope
from kwik.dependencies import (  # noqa: TC001 - FastAPI resolves endpoint annotations at runtime
    Session,
    current_user,
)
from kwik.exceptions import AccessDeniedError
from kwik.models import Base, Role
from kwik.security import decode_token
from kwik.testing import IdentityAwareTestClient
from tests.shared import marker_name
from tests.support import admin_headers_for
from tests.testing.role_app import count_roles, count_roles_outside

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable

    from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

    from kwik.models import User
    from kwik.settings import BaseKwikSettings
    from kwik.testing.client import KwikClient

    type Cancel = Callable[[Awaitable[object], asyncio.Event], Awaitable[None]]

API = "/api/v1"
HOLD_PATH = f"{API}/hold"
AUDITED_PATH = f"{API}/audited"
STUCK_PATH = f"{API}/stuck"
REFRESH_PATH = f"{API}/login/refresh"

CONCURRENT_REQUESTS = 100
HOLD_SECONDS = 0.05
CONCURRENT_REFRESHES = 2
STUCK_SECONDS = 60
ID_LENGTH = 100
# Limits that only end a test that would otherwise hang: how long a request waits for a connection of the pool, and how
# long requests wait for each other. A loaded machine takes far less.
POOL_TIMEOUT = 30.0
MEETING_TIMEOUT = 30.0

# What a request waits for when it is cancelled: the database, or something else while it only holds its connection.
type StuckIn = Literal["statement", "transaction"]

router = APIRouter()
router.include_router(login_router)


class RotatingAuthSession(Base):
    """An auth session in the database, with a column for each field of `AuthSession`."""

    __tablename__ = "kwik_test_rotating_auth_session"

    id: Mapped[str] = mapped_column(String(ID_LENGTH), primary_key=True)
    user_id: Mapped[int]
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    refresh_token_id: Mapped[str] = mapped_column(String(ID_LENGTH))
    impersonator_user_id: Mapped[int | None]
    parent_session_id: Mapped[str | None] = mapped_column(String(ID_LENGTH))
    previous_refresh_token_id: Mapped[str | None] = mapped_column(String(ID_LENGTH))
    rotated_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    revoked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


records = RotatingAuthSession.__table__


class RequestStore:
    """
    An auth session store on the database session of one request, as an application's own is.

    With `meeting`, the first `get` returns once as many requests as the barrier has parties have read their record.
    """

    def __init__(self, session: AsyncSession, *, meeting: asyncio.Barrier | None = None) -> None:
        """Keep the records in the table `records`, through `session`."""
        self._session = session
        self._meeting = meeting

    async def create(self, session: AuthSession) -> None:
        """Insert the record."""
        await self._session.execute(insert(records).values(asdict(session)))

    async def get(self, session_id: str) -> AuthSession | None:
        """Read the record, then wait for the other requests that read theirs."""
        row = (await self._session.execute(select(records).where(records.c.id == session_id))).mappings().one_or_none()
        meeting, self._meeting = self._meeting, None
        await meet(meeting)
        return None if row is None else AuthSession(**row)

    async def update(self, session: AuthSession) -> None:
        """Write every field of the record."""
        await self._session.execute(update(records).where(records.c.id == session.id).values(asdict(session)))

    async def rotate(
        self,
        session_id: str,
        *,
        expected_token_id: str,
        new_token_id: str,
        expires_at: datetime,
        rotated_at: datetime,
    ) -> AuthSession | None:
        """Install the new refresh token id in one statement, if the current one is `expected_token_id`."""
        statement = (
            update(records)
            .where(records.c.id == session_id, records.c.refresh_token_id == expected_token_id)
            .values(
                previous_refresh_token_id=expected_token_id,
                refresh_token_id=new_token_id,
                expires_at=expires_at,
                rotated_at=rotated_at,
            )
            .returning(records)
        )
        row = (await self._session.execute(statement)).mappings().one_or_none()
        return None if row is None else AuthSession(**row)

    async def revoke(self, session_id: str, *, at: datetime) -> None:
        """Revoke the session and the ones opened from it."""
        await self._session.execute(
            update(records)
            .where(or_(records.c.id == session_id, records.c.parent_session_id == session_id))
            .values(revoked_at=at)
        )

    async def revoke_user(self, user_id: int, *, at: datetime, except_session_id: str | None = None) -> None:
        """No test here changes a password."""
        raise NotImplementedError


def request_store(request: Request | None, session: AsyncSession, _settings: BaseKwikSettings) -> RequestStore:
    """Build the store of a request, whose first read waits for `app.state.readers` when a test sets it."""
    return RequestStore(session, meeting=None if request is None else getattr(request.app.state, "readers", None))


async def meet(barrier: asyncio.Barrier | None) -> None:
    """Wait until the barrier is full; without a barrier return at once."""
    if barrier is not None:
        async with asyncio.timeout(MEETING_TIMEOUT):
            await barrier.wait()


async def all_have_arrived(request: Request) -> None:
    """Let the requests go on once all of them are in the application, when a test sets `app.state.arrivals`."""
    await meet(getattr(request.app.state, "arrivals", None))


@router.get("/hold", dependencies=[Depends(all_have_arrived)])
async def hold_a_connection(request: Request, session: Session, user: current_user) -> dict[str, int]:  # noqa: ARG001 - authenticates
    """Keep the connection that the authentication took for a while; say how many are in use."""
    in_use = engine_of(request.app.state.SessionLocal).pool.checkedout()
    await session.execute(text("SELECT pg_sleep(:seconds)"), {"seconds": HOLD_SECONDS})
    return {"in_use": in_use}


@router.post("/audited")
async def fail_after_an_audit(role: str, audit: str, request: Request, session: Session, user: current_user) -> None:
    """Add a role, commit another one in a session of its own, and fail."""
    session.add(Role(name=role, is_active=True, creator_user_id=user.id))
    await session.flush()
    async with async_session_scope(session=request.app.state.SessionLocal(), commit=True) as independent:
        independent.add(Role(name=audit, is_active=True, creator_user_id=user.id))
    raise AccessDeniedError


@router.post("/stuck")
async def write_and_get_stuck(
    role: str, stuck_in: StuckIn, request: Request, session: Session, user: current_user
) -> None:
    """Add a role, set `app.state.stuck`, and wait for longer than any test, for the database or for something else."""
    session.add(Role(name=role, is_active=True, creator_user_id=user.id))
    await session.flush()
    request.app.state.stuck.set()
    if stuck_in == "statement":
        await session.execute(text("SELECT pg_sleep(:seconds)"), {"seconds": STUCK_SECONDS})
    else:
        await asyncio.sleep(STUCK_SECONDS)


@pytest.fixture(scope="session")
def kwik_app(settings: BaseKwikSettings) -> Kwik:
    """Return the application of this module: a pool of the default size, and its auth sessions in the database."""
    return Kwik(
        settings=settings.model_copy(update={"POSTGRES_POOL_TIMEOUT": POOL_TIMEOUT}),
        api_router=router,
        auth_session_store_factory=request_store,
    )


def engine_of(session_factory: Callable[[], AsyncSession]) -> AsyncEngine:
    """Return the engine of the sessions that `session_factory` makes."""
    return session_factory().bind


async def test_more_requests_at_once_than_connections_all_succeed(
    concurrent_client: KwikClient, admin_user: User
) -> None:
    """Requests that hold their connection use the whole pool, and those that wait for one get it."""
    pool = engine_of(concurrent_client.app.state.SessionLocal).pool
    capacity = pool.size() + pool._max_overflow
    assert capacity < CONCURRENT_REQUESTS
    headers = await admin_headers_for(concurrent_client, admin_user)
    concurrent_client.app.state.arrivals = asyncio.Barrier(CONCURRENT_REQUESTS)

    responses = await asyncio.gather(
        *(concurrent_client.get(HOLD_PATH, headers=headers) for _ in range(CONCURRENT_REQUESTS))
    )

    assert [response.status_code for response in responses] == [HTTPStatus.OK] * CONCURRENT_REQUESTS
    assert max(response.json()["in_use"] for response in responses) == capacity
    assert pool.checkedout() == 0


async def test_refreshes_of_one_token_at_the_same_time_return_the_same_successor(
    concurrent_client: KwikClient, settings: BaseKwikSettings, admin_user: User
) -> None:
    """Both requests read the session before either rotates it; the one that loses gets what the winner installed."""
    state = concurrent_client.app.state
    async with async_session_scope(session=state.SessionLocal(), commit=True) as session:
        issued = await open_session(user_id=admin_user.id, settings=settings, store=RequestStore(session))
    state.readers = asyncio.Barrier(CONCURRENT_REFRESHES)

    responses = await asyncio.gather(
        *(
            concurrent_client.post(REFRESH_PATH, json={"refresh_token": issued.refresh_token})
            for _ in range(CONCURRENT_REFRESHES)
        )
    )

    assert [response.status_code for response in responses] == [HTTPStatus.OK] * CONCURRENT_REFRESHES
    first, second = (response.json() for response in responses)
    assert first["refresh_token"] == second["refresh_token"] != issued.refresh_token
    state.readers = None
    # The access tokens may differ: each expires a number of minutes after its own answer.
    for pair in (first, second):
        accepted = await concurrent_client.get(HOLD_PATH, headers={"Authorization": f"Bearer {pair['access_token']}"})
        assert accepted.status_code == HTTPStatus.OK


async def test_an_independent_commit_survives_the_failure_of_the_request(
    concurrent_client: KwikClient, engine: AsyncEngine, admin_user: User
) -> None:
    """The failed request leaves what a session of its own committed, and nothing of what it wrote itself."""
    role, audit = marker_name(), marker_name()

    response = await concurrent_client.post(
        AUDITED_PATH,
        params={"role": role, "audit": audit},
        headers=await admin_headers_for(concurrent_client, admin_user),
    )

    assert response.status_code == HTTPStatus.FORBIDDEN
    async with concurrent_client.app.state.SessionLocal() as session:
        assert await count_roles(session, audit) == 1
        assert await count_roles(session, role) == 0
    assert await count_roles_outside(engine, audit) == 0


async def cancel_the_task(request: Awaitable[object], stuck: asyncio.Event) -> None:
    """Cancel the task of the request, as `asyncio.timeout` does: the cancellation is raised once."""
    task = asyncio.ensure_future(request)
    async with asyncio.timeout(MEETING_TIMEOUT):
        await stuck.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task


async def cancel_the_scope(request: Awaitable[object], stuck: asyncio.Event) -> None:
    """Cancel the AnyIO scope of the request, as a task group does: every later `await` that is not shielded raises."""

    async def send() -> None:
        await request

    async with anyio.create_task_group() as group:
        group.start_soon(send)
        with anyio.fail_after(MEETING_TIMEOUT):
            await stuck.wait()
        group.cancel_scope.cancel()


@pytest.mark.parametrize("stuck_in", ["statement", "transaction"])
@pytest.mark.parametrize("cancel", [cancel_the_task, cancel_the_scope])
async def test_a_cancelled_request_gives_its_connection_back(
    concurrent_client: KwikClient, admin_user: User, cancel: Cancel, stuck_in: StuckIn
) -> None:
    """
    A cancelled request leaves no connection checked out and no row, and the next request works.

    SQLAlchemy closes a connection whose statement is interrupted; one that is idle in the request's transaction comes
    back only because kwik closes the session.
    """
    role = marker_name()
    state = concurrent_client.app.state
    state.stuck = asyncio.Event()
    clone = engine_of(state.SessionLocal)
    headers = await admin_headers_for(concurrent_client, admin_user)

    parameters = {"role": role, "stuck_in": stuck_in}

    await cancel(concurrent_client.post(STUCK_PATH, params=parameters, headers=headers), state.stuck)

    assert clone.pool.checkedout() == 0
    assert (await concurrent_client.get(HOLD_PATH, headers=headers)).status_code == HTTPStatus.OK
    async with state.SessionLocal() as session:
        assert await count_roles(session, role) == 0


async def test_a_token_opens_its_session_on_the_database_of_the_requests(
    concurrent_client: KwikClient, engine: AsyncEngine, settings: BaseKwikSettings, admin_user: User
) -> None:
    """A store on a database session gets a short one, which commits, also through a sibling of the client."""
    clone = engine_of(concurrent_client.app.state.SessionLocal)
    sibling = concurrent_client.sibling(client_address=("sibling", 1))
    for client in (concurrent_client, sibling):
        token = await IdentityAwareTestClient(client).token_for(admin_user)

        session_id = decode_token(token=token, settings=settings).sid
        saved = select(records.c.user_id).where(records.c.id == session_id)
        async with clone.connect() as connection:
            assert await connection.scalar(saved) == admin_user.id
        async with engine.connect() as connection:
            assert await connection.scalar(saved) is None
        assert clone.pool.checkedout() == 0
