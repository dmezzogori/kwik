"""Tests for the verify_api_key FastAPI dependency."""

from __future__ import annotations

import hashlib
import secrets
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING

import pytest
from fastapi import FastAPI, Request, status
from sqlalchemy import event, inspect
from sqlalchemy.orm import with_loader_criteria

from kwik.database import KwikAsyncSession
from kwik.dependencies.api_key import ApiKeyContext, verify_api_key
from kwik.dependencies.permissions import has_permission
from kwik.exceptions import KwikError, kwik_exception_handler
from kwik.models.api_key import ApiKey
from kwik.models.user import Permission, Role, RolePermission, User, UserRole
from kwik.routers import ApiKeyRouter
from kwik.security import hash_password
from kwik.settings import BaseKwikSettings
from kwik.testing.client import KwikClient
from kwik.testing.fixtures import bind_app_sessions

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator, Callable

    from sqlalchemy.ext.asyncio import AsyncSession
    from sqlalchemy.orm import ORMExecuteState

KEY_PREFIX = "kwk_"
KEY_BYTES = 48
SUFFIX_LENGTH = 4
ONE_SECOND = timedelta(seconds=1)
READ_ONLY = 1
READ_AND_WRITE = 2


def _make_key() -> tuple[str, str]:
    """Generate a plaintext key and its SHA-256 hash."""
    raw = KEY_PREFIX + secrets.token_urlsafe(KEY_BYTES)
    key_hash = hashlib.sha256(raw.encode()).hexdigest()
    return raw, key_hash


async def _create_user(session: AsyncSession, *, is_active: bool = True, email: str = "test@example.com") -> User:
    """Create a test user."""
    user = User(
        name="Test",
        surname="User",
        email=email,
        hashed_password=await hash_password("password"),
        is_active=is_active,
    )
    session.add(user)
    await session.flush()
    return user


async def _create_api_key(  # noqa: PLR0913
    session: AsyncSession,
    user: User,
    plaintext: str,
    key_hash: str,
    *,
    expires_at: datetime | None = None,
    revoked_at: datetime | None = None,
) -> ApiKey:
    """Create an API key row."""
    api_key = ApiKey(
        user_id=user.id,
        name="Test Key",
        prefix=KEY_PREFIX,
        key_hash=key_hash,
        key_suffix=plaintext[-SUFFIX_LENGTH:],
        expires_at=expires_at,
        revoked_at=revoked_at,
    )
    session.add(api_key)
    await session.flush()
    return api_key


@pytest.fixture
async def client(session: KwikAsyncSession) -> AsyncGenerator[KwikClient, None]:
    """Return a client of a FastAPI app with an ApiKeyRouter, its sessions on the connection of ``session``."""
    app = FastAPI()
    app.state.settings = BaseKwikSettings()
    app.exception_handler(KwikError)(kwik_exception_handler)

    router = ApiKeyRouter(prefix="/test")

    @router.get("/protected")
    async def protected_endpoint(context: ApiKeyContext) -> dict:
        return {"user_id": context.user.id}

    @router.get(
        "/with-permission",
        dependencies=(has_permission("monitoring_read"),),
    )
    async def permission_endpoint(context: ApiKeyContext) -> dict:
        return {"user_id": context.user.id}

    app.include_router(router)

    async with bind_app_sessions(app, session), KwikClient(app) as client:
        yield client


class TestVerifyApiKeyValid:
    """Valid API key returns 200 and updates last_used_at."""

    async def test_valid_key_returns_200(self, client: KwikClient, session: KwikAsyncSession) -> None:
        """A valid, non-expired, non-revoked key for an active user returns 200."""
        user = await _create_user(session)
        plaintext, key_hash = _make_key()
        await _create_api_key(session, user, plaintext, key_hash)

        response = await client.get("/test/protected", headers={"X-API-Key": plaintext})

        assert response.status_code == status.HTTP_200_OK
        assert response.json()["user_id"] == user.id

    async def test_valid_key_updates_last_used_at(self, client: KwikClient, session: KwikAsyncSession) -> None:
        """Successful auth updates last_used_at on the key."""
        user = await _create_user(session)
        plaintext, key_hash = _make_key()
        api_key = await _create_api_key(session, user, plaintext, key_hash)

        assert api_key.last_used_at is None

        await client.get("/test/protected", headers={"X-API-Key": plaintext})

        await session.refresh(api_key)
        assert api_key.last_used_at is not None

    async def test_statements_of_a_request(
        self, client: KwikClient, session: KwikAsyncSession, count_statements: Callable[[], int]
    ) -> None:
        """One reads the key with its user; the first request within a minute sends another, for the time of the use."""
        user = await _create_user(session)
        plaintext, key_hash = _make_key()
        await _create_api_key(session, user, plaintext, key_hash)
        statements = []

        for _ in range(2):
            before = count_statements()
            await client.get("/test/protected", headers={"X-API-Key": plaintext})
            statements.append(count_statements() - before)

        assert statements == [READ_AND_WRITE, READ_ONLY]

    async def test_a_key_that_is_loaded_already(self, session: KwikAsyncSession) -> None:
        """The write leaves it in the session with all its values, and with nothing to be written."""
        user = await _create_user(session)
        plaintext, key_hash = _make_key()
        api_key = await _create_api_key(session, user, plaintext, key_hash)
        await session.commit()

        await verify_api_key(request=Request({"type": "http"}), x_api_key=plaintext, session=session)

        state = inspect(api_key)
        assert state.persistent
        assert not state.modified
        assert not state.expired_attributes
        await session.refresh(api_key)
        assert api_key.last_used_at is not None


class TestVerifyApiKeyRejection:
    """Invalid, expired, revoked keys and missing header return 401."""

    async def test_missing_header_returns_401(self, client: KwikClient) -> None:
        """Request without X-API-Key header returns 401."""
        response = await client.get("/test/protected")

        assert response.status_code == status.HTTP_401_UNAUTHORIZED

    async def test_invalid_key_returns_401(self, client: KwikClient) -> None:
        """Non-existent key returns 401."""
        response = await client.get("/test/protected", headers={"X-API-Key": KEY_PREFIX + "bogus"})

        assert response.status_code == status.HTTP_401_UNAUTHORIZED

    async def test_expired_key_returns_401(self, client: KwikClient, session: KwikAsyncSession) -> None:
        """Expired key returns 401."""
        user = await _create_user(session)
        plaintext, key_hash = _make_key()
        await _create_api_key(
            session,
            user,
            plaintext,
            key_hash,
            expires_at=datetime.now(UTC) - timedelta(days=1),
        )

        response = await client.get("/test/protected", headers={"X-API-Key": plaintext})

        assert response.status_code == status.HTTP_401_UNAUTHORIZED

    async def test_revoked_key_returns_401(self, client: KwikClient, session: KwikAsyncSession) -> None:
        """Revoked key returns 401."""
        user = await _create_user(session)
        plaintext, key_hash = _make_key()
        await _create_api_key(
            session,
            user,
            plaintext,
            key_hash,
            revoked_at=datetime.now(UTC),
        )

        response = await client.get("/test/protected", headers={"X-API-Key": plaintext})

        assert response.status_code == status.HTTP_401_UNAUTHORIZED

    async def test_inactive_user_returns_401(self, client: KwikClient, session: KwikAsyncSession) -> None:
        """Key belonging to an inactive user returns 401."""
        user = await _create_user(session, is_active=False, email="inactive@example.com")
        plaintext, key_hash = _make_key()
        await _create_api_key(session, user, plaintext, key_hash)

        response = await client.get("/test/protected", headers={"X-API-Key": plaintext})

        assert response.status_code == status.HTTP_401_UNAUTHORIZED

    async def test_user_that_is_not_loaded_returns_401(self, client: KwikClient, session: KwikAsyncSession) -> None:
        """An application that filters its users in every query, as for a soft delete, gets the key without its user."""

        def hide_inactive_users(state: ORMExecuteState) -> None:
            state.statement = state.statement.options(with_loader_criteria(User, User.is_active.is_(True)))

        user = await _create_user(session, is_active=False, email="inactive@example.com")
        plaintext, key_hash = _make_key()
        await _create_api_key(session, user, plaintext, key_hash)

        event.listen(KwikAsyncSession.sync_session_class, "do_orm_execute", hide_inactive_users)
        try:
            response = await client.get("/test/protected", headers={"X-API-Key": plaintext})
        finally:
            event.remove(KwikAsyncSession.sync_session_class, "do_orm_execute", hide_inactive_users)

        assert response.status_code == status.HTTP_401_UNAUTHORIZED
        assert response.json()["detail"] == "API key owner is inactive"


class TestApiKeyTimezones:
    """API-key timestamps are stored and compared as timezone-aware UTC."""

    async def test_aware_expiry_one_second_past_is_refused(self, client: KwikClient, session: KwikAsyncSession) -> None:
        """An aware expiry one second in the past is refused as expired."""
        user = await _create_user(session)
        plaintext, key_hash = _make_key()
        await _create_api_key(session, user, plaintext, key_hash, expires_at=datetime.now(UTC) - ONE_SECOND)

        response = await client.get("/test/protected", headers={"X-API-Key": plaintext})

        assert response.status_code == status.HTTP_401_UNAUTHORIZED
        assert response.json()["detail"] == "API key has expired"

    async def test_aware_expiry_one_second_ahead_is_accepted(
        self, client: KwikClient, session: KwikAsyncSession
    ) -> None:
        """An aware expiry in the near future is still valid."""
        user = await _create_user(session)
        plaintext, key_hash = _make_key()
        await _create_api_key(session, user, plaintext, key_hash, expires_at=datetime.now(UTC) + timedelta(minutes=1))

        response = await client.get("/test/protected", headers={"X-API-Key": plaintext})

        assert response.status_code == status.HTTP_200_OK

    async def test_last_used_at_is_aware_utc(self, client: KwikClient, session: KwikAsyncSession) -> None:
        """After a call, last_used_at carries the UTC tzinfo."""
        user = await _create_user(session)
        plaintext, key_hash = _make_key()
        api_key = await _create_api_key(session, user, plaintext, key_hash)

        await client.get("/test/protected", headers={"X-API-Key": plaintext})

        await session.refresh(api_key)
        assert api_key.last_used_at is not None
        assert api_key.last_used_at.utcoffset() == timedelta(0)

    def test_columns_are_timezone_aware(self) -> None:
        """The three timestamp columns are timestamptz."""
        columns = ApiKey.__table__.c
        for name in ("expires_at", "revoked_at", "last_used_at"):
            assert columns[name].type.timezone is True


class TestHasPermissionWithApiKey:
    """has_permission works on ApiKeyRouter endpoints."""

    async def test_user_with_permission_passes(self, client: KwikClient, session: KwikAsyncSession) -> None:
        """API key user with required permission gets 200."""
        user = await _create_user(session, email="perm@example.com")

        perm = Permission(name="monitoring_read", creator_user_id=user.id, last_modifier_user_id=user.id)
        session.add(perm)
        await session.flush()

        role = Role(name="test_role", is_active=True, creator_user_id=user.id, last_modifier_user_id=user.id)
        session.add(role)
        await session.flush()

        rp = RolePermission(
            role_id=role.id, permission_id=perm.id, creator_user_id=user.id, last_modifier_user_id=user.id
        )
        session.add(rp)
        ur = UserRole(user_id=user.id, role_id=role.id, creator_user_id=user.id, last_modifier_user_id=user.id)
        session.add(ur)
        await session.flush()

        plaintext, key_hash = _make_key()
        await _create_api_key(session, user, plaintext, key_hash)

        response = await client.get("/test/with-permission", headers={"X-API-Key": plaintext})

        assert response.status_code == status.HTTP_200_OK

    async def test_user_without_permission_gets_403(self, client: KwikClient, session: KwikAsyncSession) -> None:
        """API key user without required permission gets 403."""
        user = await _create_user(session, email="noperm@example.com")
        plaintext, key_hash = _make_key()
        await _create_api_key(session, user, plaintext, key_hash)

        response = await client.get("/test/with-permission", headers={"X-API-Key": plaintext})

        assert response.status_code == status.HTTP_403_FORBIDDEN
