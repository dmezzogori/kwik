"""
Prove a revocation written through the request's database session survives the 401 of ``/login/refresh``.

These tests build their own ``Kwik`` app with real request sessions, as ``test_commit_before_response.py`` among
the dependency tests does: the ``client`` fixture binds the app to a rolled-back connection, where kwik's commit
only releases a SAVEPOINT and nothing is visible elsewhere.
The store records each write as a ``Role`` row whose name starts with a marker of the test's own; every test
deletes those rows at the end.
"""

from __future__ import annotations

from http import HTTPStatus
from typing import TYPE_CHECKING

import pytest
from sqlalchemy import delete, func, select

from kwik.api.api import api_router
from kwik.applications import Kwik
from kwik.auth import InMemoryAuthSessionStore, open_session, revoke_session
from kwik.database import create_async_session
from kwik.dependencies import Session  # noqa: TC001 - FastAPI resolves the override's annotation at runtime
from kwik.dependencies.token import _get_auth_session_store
from kwik.models import Base, Role
from kwik.security import decode_token
from kwik.testing.client import KwikClient
from tests.shared import marker_name
from tests.support import running

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator, Awaitable, Callable
    from datetime import datetime

    from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

    from kwik.auth import AuthSession
    from kwik.models import User
    from kwik.schemas import Token
    from kwik.settings import BaseKwikSettings

REFRESH_URL = "/api/v1/login/refresh"
NO_GRACE_SECONDS = 0
COOKIE = "myapp_refresh"
REUSE_DETAIL = "Refresh token reused; session revoked"
INVALID_TOKEN_CHALLENGE = 'Bearer error="invalid_token"'


def _revoke_marker(marker: str, session_id: str) -> str:
    """Return the name of the row that stands for the revocation of the session."""
    return f"{marker}:revoke:{session_id}"


def _get_marker(marker: str, session_id: str) -> str:
    """Return the name of the row a store that writes on `get` adds for the session."""
    return f"{marker}:get:{session_id}"


class RequestBoundStore:
    """
    An auth session store that writes through the request's database session, as a SQL store would.

    Records live in an in-memory store shared across requests. ``revoke`` also adds and flushes a
    marker row through the request session, standing in for the store's ``UPDATE``; ``get`` does the
    same only when ``write_on_get`` is set. ``create``, ``update`` and ``rotate`` write nothing to the
    database, so the markers are the only rows this store can leave behind.
    """

    def __init__(
        self,
        inner: InMemoryAuthSessionStore,
        db: AsyncSession,
        *,
        creator_user_id: int,
        marker: str,
        write_on_get: bool,
    ) -> None:
        """Wrap ``inner`` and write rows named after ``marker`` through ``db``, the request's session."""
        self.inner = inner
        self.db = db
        self.creator_user_id = creator_user_id
        self.marker = marker
        self.write_on_get = write_on_get

    async def _mark(self, name: str) -> None:
        """Write a marker row through the request session and flush it, without committing."""
        self.db.add(Role(name=name, is_active=True, creator_user_id=self.creator_user_id))
        await self.db.flush()

    async def create(self, session: AuthSession) -> None:
        """Delegate to the inner store."""
        await self.inner.create(session)

    async def get(self, session_id: str) -> AuthSession | None:
        """Delegate to the inner store, writing a marker first when ``write_on_get`` is set."""
        if self.write_on_get:
            await self._mark(_get_marker(self.marker, session_id))
        return await self.inner.get(session_id)

    async def update(self, session: AuthSession) -> None:
        """Delegate to the inner store."""
        await self.inner.update(session)

    async def rotate(
        self,
        session_id: str,
        *,
        expected_token_id: str,
        new_token_id: str,
        expires_at: datetime,
        rotated_at: datetime,
    ) -> AuthSession | None:
        """Delegate to the inner store."""
        return await self.inner.rotate(
            session_id,
            expected_token_id=expected_token_id,
            new_token_id=new_token_id,
            expires_at=expires_at,
            rotated_at=rotated_at,
        )

    async def revoke(self, session_id: str, *, at: datetime) -> None:
        """Write the revocation marker through the request session, then delegate."""
        await self._mark(_revoke_marker(self.marker, session_id))
        await self.inner.revoke(session_id, at=at)

    async def revoke_user(self, user_id: int, *, at: datetime, except_session_id: str | None = None) -> None:
        """Delegate to the inner store."""
        await self.inner.revoke_user(user_id, at=at, except_session_id=except_session_id)


def _store_override(
    inner: InMemoryAuthSessionStore, *, creator_user_id: int, marker: str, write_on_get: bool
) -> Callable[[AsyncSession], Awaitable[RequestBoundStore]]:
    """Build the ``_get_auth_session_store`` override that binds the store to the request session."""

    async def request_bound_store(session: Session) -> RequestBoundStore:
        """Return the store bound to this request's database session."""
        return RequestBoundStore(
            inner, session, creator_user_id=creator_user_id, marker=marker, write_on_get=write_on_get
        )

    return request_bound_store


def _sid(token: Token, settings: BaseKwikSettings) -> str:
    """Return the session id carried by the access token of ``token``."""
    sid = decode_token(token=token.access_token, settings=settings).sid
    assert sid is not None
    return sid


async def _committed_markers(engine: AsyncEngine, marker: str) -> set[str]:
    """Return the test's marker names visible from a connection of its own, so only committed rows count."""
    async with create_async_session(engine) as other:
        return set(await other.scalars(select(Role.name).where(Role.name.startswith(marker))))


async def _committed_row_counts(engine: AsyncEngine) -> dict[str, int]:
    """Count the committed rows of every kwik table from a connection of its own."""
    async with create_async_session(engine) as other:
        return {
            table.name: await other.scalar(select(func.count()).select_from(table)) or 0
            for table in Base.metadata.sorted_tables
        }


async def _delete_markers(engine: AsyncEngine, marker: str) -> None:
    """Remove the marker rows a test committed for real."""
    async with create_async_session(engine) as cleanup:
        await cleanup.execute(delete(Role).where(Role.name.startswith(marker)))
        await cleanup.commit()


@pytest.fixture
async def marker(engine: AsyncEngine) -> AsyncGenerator[str, None]:
    """Return the start of the names of this test's marker rows, and delete any committed ones after the test."""
    name = marker_name()
    try:
        yield name
    finally:
        await _delete_markers(engine, name)


def _kwik_with_store(
    settings: BaseKwikSettings, inner: InMemoryAuthSessionStore, admin_user: User, marker: str, *, write_on_get: bool
) -> Kwik:
    """Build a Kwik app with real request sessions and the request-bound store."""
    kwik = Kwik(settings=settings, api_router=api_router)
    kwik.app.dependency_overrides[_get_auth_session_store] = _store_override(
        inner, creator_user_id=admin_user.id, marker=marker, write_on_get=write_on_get
    )
    return kwik


async def test_reuse_commits_revocation_and_nothing_else(
    settings: BaseKwikSettings, engine: AsyncEngine, admin_user: User, marker: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """
    Refresh-token reuse answers 401 and the store's revocation, written through the request session, is committed.

    Row counts of every kwik table, read from another connection before and after the reuse request,
    differ by the one revocation marker: the request committed nothing else.
    """
    inner = InMemoryAuthSessionStore()
    first = await open_session(user_id=admin_user.id, settings=settings, store=inner)
    sid = _sid(first, settings)
    kwik = _kwik_with_store(settings, inner, admin_user, marker, write_on_get=False)
    async with running(kwik.app), KwikClient(kwik.app) as client:
        rotated = await client.post(REFRESH_URL, json={"refresh_token": first.refresh_token})
        assert rotated.status_code == HTTPStatus.OK
        before = await _committed_row_counts(engine)
        monkeypatch.setattr(settings, "REFRESH_REUSE_GRACE_SECONDS", NO_GRACE_SECONDS)
        reused = await client.post(REFRESH_URL, json={"refresh_token": first.refresh_token})
    assert reused.status_code == HTTPStatus.UNAUTHORIZED
    assert reused.headers["WWW-Authenticate"] == INVALID_TOKEN_CHALLENGE
    assert reused.json()["detail"] == REUSE_DETAIL
    assert await _committed_markers(engine, marker) == {_revoke_marker(marker, sid)}
    after = await _committed_row_counts(engine)
    assert after == {**before, Role.__tablename__: before[Role.__tablename__] + 1}


async def test_reuse_of_a_cookie_commits_the_revocation(
    settings: BaseKwikSettings, engine: AsyncEngine, admin_user: User, marker: str
) -> None:
    """The answer deletes the cookie, and the error that carries this is still the one that kwik commits for."""
    changes = {"REFRESH_TOKEN_COOKIE": COOKIE, "REFRESH_REUSE_GRACE_SECONDS": NO_GRACE_SECONDS}
    changed = settings.model_copy(update=changes)
    inner = InMemoryAuthSessionStore()
    first = await open_session(user_id=admin_user.id, settings=changed, store=inner)
    kwik = _kwik_with_store(changed, inner, admin_user, marker, write_on_get=False)
    async with running(kwik.app), KwikClient(kwik.app) as client:
        headers = {"Cookie": f"{COOKIE}={first.refresh_token}"}
        assert (await client.post(REFRESH_URL, headers=headers)).status_code == HTTPStatus.OK
        client.cookies.clear()
        reused = await client.post(REFRESH_URL, headers=headers)
    assert reused.json()["detail"] == REUSE_DETAIL
    assert "Max-Age=0" in reused.headers["Set-Cookie"]
    assert await _committed_markers(engine, marker) == {_revoke_marker(marker, _sid(first, changed))}


async def test_plain_refusal_commits_nothing(
    settings: BaseKwikSettings, engine: AsyncEngine, admin_user: User, marker: str
) -> None:
    """A refusal that revokes nothing (InvalidBearerTokenError) rolls back the store's pending write."""
    inner = InMemoryAuthSessionStore()
    token = await open_session(user_id=admin_user.id, settings=settings, store=inner)
    await revoke_session(session_id=_sid(token, settings), store=inner)
    kwik = _kwik_with_store(settings, inner, admin_user, marker, write_on_get=True)
    async with running(kwik.app), KwikClient(kwik.app) as client:
        refused = await client.post(REFRESH_URL, json={"refresh_token": token.refresh_token})
    assert refused.status_code == HTTPStatus.UNAUTHORIZED
    assert refused.headers["WWW-Authenticate"] == INVALID_TOKEN_CHALLENGE
    assert refused.json()["detail"] != REUSE_DETAIL
    assert await _committed_markers(engine, marker) == set()
