"""
Test module for login API endpoints.

This module contains comprehensive test cases for the login router endpoints including:
- OAuth2 token authentication (/access-token)
- Token validation (/test-token)
- User impersonation functionality (/impersonate, /is_impersonating, /stop_impersonating)
- Password reset functionality (/reset-password)
- Auth sessions (login opens a session, /refresh rotates it, /logout revokes it)
"""

from __future__ import annotations

from dataclasses import replace
from datetime import UTC, datetime, timedelta
from http import HTTPStatus
from typing import TYPE_CHECKING

import jwt
import pytest
from fastapi import Request, Response

from kwik.api.endpoints.login import logout
from kwik.auth import InMemoryAuthSessionStore, open_session, revoke_session
from kwik.exceptions import InvalidBearerTokenError
from kwik.schemas import RefreshRequest, TokenPayload
from kwik.security import (
    create_refresh_token,
    create_token,
    decode_token,
    generate_password_reset_token,
    get_password_hash,
)

if TYPE_CHECKING:
    from kwik.database import KwikAsyncSession
    from kwik.models import User
    from kwik.settings import BaseKwikSettings
    from kwik.testing import IdentityAwareTestClient
    from kwik.testing.client import KwikClient
    from kwik.testing.fixtures.factories import UserFactory

# Constants for magic values
MIN_JWT_TOKEN_LENGTH = 50
SECONDS_PER_MINUTE = 60
NO_GRACE_SECONDS = 0
LONG_AGO = timedelta(days=80)
SOON = timedelta(hours=1)
USER_ID_WITHOUT_SESSION = 1
LEAVER_PASSWORD = "leaverpassword123"
LOGIN_URL = "/api/v1/login/access-token"
REFRESH_URL = "/api/v1/login/refresh"
LOGOUT_URL = "/api/v1/login/logout"
TEST_TOKEN_URL = "/api/v1/login/test-token"
IMPERSONATE_URL = "/api/v1/login/impersonate"
IS_IMPERSONATING_URL = "/api/v1/login/is_impersonating"
STOP_IMPERSONATING_URL = "/api/v1/login/stop_impersonating"


async def _login(client: KwikClient, settings: BaseKwikSettings) -> dict:
    """Log the first superuser in with the password form and return the token response."""
    response = await client.post(
        LOGIN_URL,
        data={"username": settings.FIRST_SUPERUSER, "password": settings.FIRST_SUPERUSER_PASSWORD},
    )
    assert response.status_code == HTTPStatus.OK
    return response.json()


def _bearer(token: str) -> dict[str, str]:
    """Return the Authorization header for ``token``."""
    return {"Authorization": f"Bearer {token}"}


async def _impersonate(client: KwikClient, token: str, user_id: int) -> dict:
    """Impersonate ``user_id`` with the bearer ``token`` and return the token response."""
    response = await client.post(IMPERSONATE_URL, params={"user_id": user_id}, headers=_bearer(token))
    assert response.status_code == HTTPStatus.OK
    return response.json()


async def _reuse(client: KwikClient, settings: BaseKwikSettings, monkeypatch: pytest.MonkeyPatch) -> tuple[dict, dict]:
    """
    Rotate a session's refresh token, then present the rotated one again outside the grace window.

    The window is set to zero instead of sleeping. Returns the first pair and the successor pair.
    """
    first = await _login(client, settings)
    rotated = await client.post(REFRESH_URL, json={"refresh_token": first["refresh_token"]})
    assert rotated.status_code == HTTPStatus.OK
    monkeypatch.setattr(settings, "REFRESH_REUSE_GRACE_SECONDS", NO_GRACE_SECONDS)
    reused = await client.post(REFRESH_URL, json={"refresh_token": first["refresh_token"]})
    assert reused.status_code == HTTPStatus.UNAUTHORIZED
    return first, rotated.json()


class TestLoginRouter:
    """Test cases for login router API endpoints."""

    async def test_access_token_valid_credentials(self, client: KwikClient, settings: BaseKwikSettings) -> None:
        """Test successful login with valid credentials."""
        response = await client.post(
            "/api/v1/login/access-token",
            data={
                "username": settings.FIRST_SUPERUSER,
                "password": settings.FIRST_SUPERUSER_PASSWORD,
            },
        )

        assert response.status_code == HTTPStatus.OK
        data = response.json()
        assert "access_token" in data
        assert data["token_type"] == "bearer"
        assert isinstance(data["access_token"], str)
        assert len(data["access_token"]) > MIN_JWT_TOKEN_LENGTH  # Basic JWT length check

    async def test_access_token_invalid_email(self, client: KwikClient) -> None:
        """Test login with invalid email."""
        response = await client.post(
            "/api/v1/login/access-token",
            data={
                "username": "nonexistent@example.com",
                "password": "anypassword",
            },
        )

        assert response.status_code == HTTPStatus.UNAUTHORIZED

    async def test_access_token_email_with_another_spelling(
        self, client: KwikClient, settings: BaseKwikSettings
    ) -> None:
        """An email whose domain is not written as it is stored gets the answer for an unknown one."""
        name, _, domain = settings.FIRST_SUPERUSER.partition("@")
        password = settings.FIRST_SUPERUSER_PASSWORD

        answers = [
            await client.post(LOGIN_URL, data={"username": email, "password": password})
            for email in (f"{name}@{domain.upper()}", f"nobody@{domain}")
        ]

        assert [answer.status_code for answer in answers] == [HTTPStatus.UNAUTHORIZED] * len(answers)
        assert answers[0].json() == answers[1].json()

    async def test_access_token_invalid_password(self, client: KwikClient, settings: BaseKwikSettings) -> None:
        """Test login with invalid password."""
        response = await client.post(
            "/api/v1/login/access-token",
            data={
                "username": settings.FIRST_SUPERUSER,
                "password": "wrongpassword",
            },
        )

        assert response.status_code == HTTPStatus.UNAUTHORIZED

    async def test_login_refused_for_inactive_user_with_the_wrong_password_answer(
        self, identity_aware_client: IdentityAwareTestClient, client: KwikClient, admin_user: User
    ) -> None:
        """An inactive account with the right password gets the same answer as a wrong password."""
        email = "inactive-login@example.com"
        password = "inactivepassword123"
        created = await identity_aware_client.post_as(
            admin_user,
            "/api/v1/users/",
            json={"name": "Inactive", "surname": "User", "email": email, "password": password, "is_active": False},
        )
        assert created.status_code == HTTPStatus.OK
        client.headers = {}

        refused = await client.post("/api/v1/login/access-token", data={"username": email, "password": password})
        wrong = await client.post("/api/v1/login/access-token", data={"username": email, "password": "wrong-password"})

        assert refused.status_code == wrong.status_code == HTTPStatus.UNAUTHORIZED
        assert refused.json() == wrong.json()
        unknown = await client.post(
            "/api/v1/login/access-token", data={"username": "nobody-login@example.com", "password": password}
        )
        assert (unknown.status_code, unknown.json()) == (wrong.status_code, wrong.json())
        headers = [
            {name: value for name, value in response.headers.items() if name != "date"}
            for response in (refused, wrong, unknown)
        ]
        assert headers[0] == headers[1] == headers[2]

    async def test_test_token_valid_token(
        self, identity_aware_client: IdentityAwareTestClient, admin_user: User, settings: BaseKwikSettings
    ) -> None:
        """Test token validation with valid token."""
        response = await identity_aware_client.post_as(admin_user, "/api/v1/login/test-token")

        assert response.status_code == HTTPStatus.OK
        data = response.json()
        assert data["email"] == settings.FIRST_SUPERUSER

    async def test_test_token_invalid_token(self, client: KwikClient) -> None:
        """Test token validation with invalid token."""
        client.headers = {"Authorization": "Bearer invalid_token"}
        response = await client.post("/api/v1/login/test-token")

        # An invalid bearer token is a 401 with the RFC 6750 invalid_token challenge
        assert response.status_code == HTTPStatus.UNAUTHORIZED
        assert response.headers["WWW-Authenticate"] == 'Bearer error="invalid_token"'

    async def test_test_token_missing_token(self, client: KwikClient) -> None:
        """Test token validation without token."""
        response = await client.post("/api/v1/login/test-token")

        assert response.status_code == HTTPStatus.UNAUTHORIZED

    async def test_impersonate_with_permission(
        self,
        client: KwikClient,
        regular_user: User,
        settings: BaseKwikSettings,
    ) -> None:
        """Test successful user impersonation with proper permissions."""
        # Login as admin with impersonation permission
        login_response = await client.post(
            "/api/v1/login/access-token",
            data={
                "username": settings.FIRST_SUPERUSER,
                "password": settings.FIRST_SUPERUSER_PASSWORD,
            },
        )
        assert login_response.status_code == HTTPStatus.OK
        admin_token = login_response.json()["access_token"]

        # Impersonate regular user
        client.headers = {**client.headers, "Authorization": f"Bearer {admin_token}"}
        response = await client.post(
            "/api/v1/login/impersonate",
            params={"user_id": regular_user.id},
        )

        assert response.status_code == HTTPStatus.OK
        data = response.json()
        assert "access_token" in data
        assert data["token_type"] == "bearer"

        # Verify impersonation token works
        impersonation_token = data["access_token"]
        client.headers = {"Authorization": f"Bearer {impersonation_token}"}
        test_response = await client.post("/api/v1/login/test-token")
        assert test_response.status_code == HTTPStatus.OK
        user_data = test_response.json()
        assert user_data["id"] == regular_user.id

    async def test_impersonate_without_permission(
        self,
        client: KwikClient,
        regular_user: User,
    ) -> None:
        """Test impersonation fails without proper permissions."""
        # Login as regular user without impersonation permissions
        login_response = await client.post(
            "/api/v1/login/access-token",
            data={
                "username": regular_user.email,
                "password": "regularpassword123",
            },
        )
        user_token = login_response.json()["access_token"]

        client.headers = {"Authorization": f"Bearer {user_token}"}
        response = await client.post(
            "/api/v1/login/impersonate",
            params={"user_id": regular_user.id},
        )

        assert response.status_code == HTTPStatus.FORBIDDEN

    async def test_impersonate_nonexistent_user(
        self,
        client: KwikClient,
        settings: BaseKwikSettings,
    ) -> None:
        """Test impersonation of non-existent user."""
        # Login as admin with impersonation permission
        login_response = await client.post(
            "/api/v1/login/access-token",
            data={
                "username": settings.FIRST_SUPERUSER,
                "password": settings.FIRST_SUPERUSER_PASSWORD,
            },
        )
        admin_token = login_response.json()["access_token"]

        client.headers = {"Authorization": f"Bearer {admin_token}"}
        nonexistent_user_id = 99999
        response = await client.post(
            "/api/v1/login/impersonate",
            params={"user_id": nonexistent_user_id},
        )

        assert response.status_code == HTTPStatus.NOT_FOUND

    async def test_is_impersonating_regular_token(
        self, identity_aware_client: IdentityAwareTestClient, admin_user: User
    ) -> None:
        """Test is_impersonating returns False for regular token."""
        response = await identity_aware_client.post_as(admin_user, "/api/v1/login/is_impersonating")

        assert response.status_code == HTTPStatus.OK
        assert response.json() is False

    async def test_is_impersonating_impersonation_token(
        self,
        client: KwikClient,
        regular_user: User,
        settings: BaseKwikSettings,
    ) -> None:
        """Test is_impersonating returns True for impersonation token."""
        # Login and impersonate
        login_response = await client.post(
            "/api/v1/login/access-token",
            data={
                "username": settings.FIRST_SUPERUSER,
                "password": settings.FIRST_SUPERUSER_PASSWORD,
            },
        )
        admin_token = login_response.json()["access_token"]

        client.headers = {**client.headers, "Authorization": f"Bearer {admin_token}"}
        impersonate_response = await client.post(
            "/api/v1/login/impersonate",
            params={"user_id": regular_user.id},
        )

        impersonation_token = impersonate_response.json()["access_token"]

        # Check impersonation status
        client.headers = {"Authorization": f"Bearer {impersonation_token}"}
        response = await client.post("/api/v1/login/is_impersonating")

        assert response.status_code == HTTPStatus.OK
        assert response.json() is True

    async def test_stop_impersonating(
        self,
        client: KwikClient,
        regular_user: User,
        settings: BaseKwikSettings,
    ) -> None:
        """Test stopping impersonation and returning to original user."""
        # Login and impersonate
        login_response = await client.post(
            "/api/v1/login/access-token",
            data={
                "username": settings.FIRST_SUPERUSER,
                "password": settings.FIRST_SUPERUSER_PASSWORD,
            },
        )
        admin_token = login_response.json()["access_token"]

        client.headers = {"Authorization": f"Bearer {admin_token}"}
        impersonate_response = await client.post(
            "/api/v1/login/impersonate",
            params={"user_id": regular_user.id},
        )
        impersonation_token = impersonate_response.json()["access_token"]

        # Stop impersonating
        client.headers = {"Authorization": f"Bearer {impersonation_token}"}
        stop_response = await client.post("/api/v1/login/stop_impersonating")

        assert stop_response.status_code == HTTPStatus.OK
        data = stop_response.json()
        assert "access_token" in data
        assert data["token_type"] == "bearer"

        # Verify we're back to the original admin user
        original_token = data["access_token"]
        client.headers = {"Authorization": f"Bearer {original_token}"}
        test_response = await client.post("/api/v1/login/test-token")
        user_data = test_response.json()
        assert user_data["email"] == settings.FIRST_SUPERUSER

    async def test_stop_impersonating_regular_token(
        self, identity_aware_client: IdentityAwareTestClient, admin_user: User
    ) -> None:
        """Test stop_impersonating with regular (non-impersonation) token."""
        # Regular tokens have empty kwik_impersonate field, which should return HTTP 400
        response = await identity_aware_client.post_as(admin_user, "/api/v1/login/stop_impersonating")
        assert response.status_code == HTTPStatus.BAD_REQUEST
        assert response.json()["detail"] == "Not impersonating"

    async def test_reset_password_unauthenticated_valid_token(
        self,
        client: KwikClient,
        regular_user: User,
        settings: BaseKwikSettings,
    ) -> None:
        """Reset password works with NO Authorization header (unauthenticated)."""
        reset_token = generate_password_reset_token(
            email=regular_user.email,
            settings=settings,
            password_hash=regular_user.hashed_password,
        )
        # Explicitly ensure the client carries no auth header.
        client.headers = {}

        response = await client.post(
            "/api/v1/login/reset-password",
            json={"token": reset_token, "password": "newpassword123"},
        )

        assert response.status_code == HTTPStatus.OK
        assert response.json()["msg"] == "Password updated successfully"

    async def test_reset_password_invalid_token(self, client: KwikClient) -> None:
        """Test password reset with invalid token."""
        response = await client.post(
            "/api/v1/login/reset-password",
            json={
                "token": "invalid_token",
                "password": "newpassword123",
            },
        )

        # Invalid JWT tokens cause TokenValidationError which returns 400
        assert response.status_code == HTTPStatus.BAD_REQUEST

    async def test_reset_password_expired_token(
        self, client: KwikClient, regular_user: User, settings: BaseKwikSettings
    ) -> None:
        """Test password reset with expired token."""
        # Create token that expired 1 hour ago
        expired_time = datetime.now(tz=UTC) - timedelta(hours=1)
        expired_token = jwt.encode(
            {
                "exp": expired_time.timestamp(),
                "sub": regular_user.email,
                "pwd": get_password_hash("anything")[:16],
            },
            settings.SECRET_KEY,
            algorithm="HS256",
        )

        response = await client.post(
            "/api/v1/login/reset-password",
            json={
                "token": expired_token,
                "password": "newpassword123",
            },
        )

        # Expired tokens cause TokenValidationError which returns 400
        assert response.status_code == HTTPStatus.BAD_REQUEST

    async def test_access_token_opens_session(
        self, client: KwikClient, settings: BaseKwikSettings, auth_store: InMemoryAuthSessionStore
    ) -> None:
        """Password login opens a session and returns an access and a refresh token bound to it."""
        data = await _login(client, settings)

        payload = decode_token(token=data["access_token"], settings=settings)
        assert payload.sid is not None
        assert await auth_store.get(payload.sid) is not None
        assert data["expires_in"] == settings.SESSION_ACCESS_TOKEN_EXPIRE_MINUTES * SECONDS_PER_MINUTE
        refresh_payload = decode_token(token=data["refresh_token"], settings=settings, token_type="refresh")
        assert refresh_payload.sid == payload.sid

    async def test_access_token_legacy_app_has_no_session(
        self, legacy_client: KwikClient, settings: BaseKwikSettings
    ) -> None:
        """Without a store, login returns a 1.13 token: no refresh token, no expires_in, no sid."""
        data = await _login(legacy_client, settings)

        assert data["refresh_token"] is None
        assert data["expires_in"] is None
        assert decode_token(token=data["access_token"], settings=settings).sid is None

    async def test_refresh_returns_new_pair(self, client: KwikClient, settings: BaseKwikSettings) -> None:
        """Refreshing rotates the refresh token and the new access token authenticates."""
        first = await _login(client, settings)

        second = await client.post(REFRESH_URL, json={"refresh_token": first["refresh_token"]})

        assert second.status_code == HTTPStatus.OK
        assert second.json()["refresh_token"] != first["refresh_token"]
        used = await client.post(TEST_TOKEN_URL, headers=_bearer(second.json()["access_token"]))
        assert used.status_code == HTTPStatus.OK

    async def test_refresh_rejects_access_token(self, client: KwikClient, settings: BaseKwikSettings) -> None:
        """An access token is not a refresh token."""
        first = await _login(client, settings)

        response = await client.post(REFRESH_URL, json={"refresh_token": first["access_token"]})

        assert response.status_code == HTTPStatus.UNAUTHORIZED
        assert response.headers["WWW-Authenticate"] == 'Bearer error="invalid_token"'

    async def test_refresh_reuse_revokes_session(
        self,
        client: KwikClient,
        settings: BaseKwikSettings,
        auth_store: InMemoryAuthSessionStore,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """Presenting a rotated refresh token outside the grace window revokes the session."""
        first, _ = await _reuse(client, settings, monkeypatch)

        session_id = decode_token(token=first["access_token"], settings=settings).sid
        record = await auth_store.get(session_id)
        assert record is not None
        assert record.revoked_at is not None

    async def test_access_token_rejected_after_reuse(
        self, client: KwikClient, settings: BaseKwikSettings, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """After reuse revokes the session, the successor's access token no longer authenticates."""
        _, second = await _reuse(client, settings, monkeypatch)

        response = await client.post(TEST_TOKEN_URL, headers=_bearer(second["access_token"]))

        assert response.status_code == HTTPStatus.UNAUTHORIZED

    async def test_refresh_within_grace_returns_same_successor(
        self, client: KwikClient, settings: BaseKwikSettings
    ) -> None:
        """The previous refresh token, presented again inside the grace window, returns the same successor."""
        first = await _login(client, settings)
        second = await client.post(REFRESH_URL, json={"refresh_token": first["refresh_token"]})
        assert second.status_code == HTTPStatus.OK

        again = await client.post(REFRESH_URL, json={"refresh_token": first["refresh_token"]})

        assert again.status_code == HTTPStatus.OK
        assert again.json()["refresh_token"] == second.json()["refresh_token"]

    async def test_refresh_without_store_is_501(self, legacy_client: KwikClient) -> None:
        """An application with no session store answers 501 on refresh."""
        response = await legacy_client.post(REFRESH_URL, json={"refresh_token": "anything"})

        assert response.status_code == HTTPStatus.NOT_IMPLEMENTED

    async def test_logout_revokes_session(self, client: KwikClient, settings: BaseKwikSettings) -> None:
        """Logging out revokes the session: neither its access token nor its refresh token works."""
        data = await _login(client, settings)

        logout = await client.post(LOGOUT_URL, headers=_bearer(data["access_token"]))

        assert logout.status_code == HTTPStatus.OK
        assert logout.json() == {"msg": "Session revoked"}
        used = await client.post(TEST_TOKEN_URL, headers=_bearer(data["access_token"]))
        assert used.status_code == HTTPStatus.UNAUTHORIZED
        refreshed = await client.post(REFRESH_URL, json={"refresh_token": data["refresh_token"]})
        assert refreshed.status_code == HTTPStatus.UNAUTHORIZED

    async def test_logout_by_deactivated_user_succeeds(
        self,
        client: KwikClient,
        settings: BaseKwikSettings,
        session: KwikAsyncSession,
        auth_store: InMemoryAuthSessionStore,
        user_factory: UserFactory,
    ) -> None:
        """An account deactivated after the login is refused elsewhere, but can still end its session."""
        user = await user_factory(name="leaver", password=LEAVER_PASSWORD)
        login = await client.post(LOGIN_URL, data={"username": user.email, "password": LEAVER_PASSWORD})
        access_token = login.json()["access_token"]
        user.is_active = False
        await session.flush()
        refused = await client.post(TEST_TOKEN_URL, headers=_bearer(access_token))
        assert refused.status_code == HTTPStatus.UNAUTHORIZED

        response = await client.post(LOGOUT_URL, headers=_bearer(access_token))

        assert response.status_code == HTTPStatus.OK
        assert response.json() == {"msg": "Session revoked"}
        record = await auth_store.get(decode_token(token=access_token, settings=settings).sid)
        assert record is not None
        assert record.revoked_at is not None

    async def test_logout_token_without_session_is_invalid(self) -> None:
        """
        With a store, a token without a session id is a token problem (401), not a missing store (501).

        The bearer dependency already refuses such a token, so the endpoint function is called directly.
        """
        token = TokenPayload(sub=USER_ID_WITHOUT_SESSION, kwik_impersonate="")

        with pytest.raises(InvalidBearerTokenError):
            await logout(token=token, store=InMemoryAuthSessionStore())

    async def test_logout_called_with_some_of_the_arguments(
        self, client: KwikClient, settings: BaseKwikSettings, auth_store: InMemoryAuthSessionStore
    ) -> None:
        """A route of an application needs no settings with a request, and hears of them without one."""
        request = Request({"type": "http", "method": "POST", "app": client.app, "headers": [], "path": LOGOUT_URL})
        for arguments in ({"request": request, "response": Response()}, {"request": request}, {"settings": settings}):
            issued = await open_session(user_id=USER_ID_WITHOUT_SESSION, settings=settings, store=auth_store)
            body = RefreshRequest(refresh_token=issued.refresh_token)
            assert await logout(None, auth_store, body, **arguments) == {"msg": "Session revoked"}
            record = await auth_store.get(decode_token(token=issued.access_token, settings=settings).sid)
            assert record is not None
            assert record.revoked_at is not None
        with pytest.raises(TypeError, match="settings"):
            await logout(None, auth_store, body)

    async def test_logout_without_store_is_501(self, legacy_client: KwikClient, settings: BaseKwikSettings) -> None:
        """An application with no session store answers 501 on logout."""
        data = await _login(legacy_client, settings)

        response = await legacy_client.post(LOGOUT_URL, headers=_bearer(data["access_token"]))

        assert response.status_code == HTTPStatus.NOT_IMPLEMENTED

    @pytest.mark.parametrize("access", ["none", "expired", "valid"])
    @pytest.mark.parametrize("refresh", ["current", "replaced", "expired"])
    async def test_logout_with_a_refresh_token(
        self,
        client: KwikClient,
        settings: BaseKwikSettings,
        auth_store: InMemoryAuthSessionStore,
        access: str,
        refresh: str,
    ) -> None:
        """It ends its session, also without an access token that works, and also when it works no more itself."""
        data = await _login(client, settings)
        payload = decode_token(token=data["access_token"], settings=settings)
        past = datetime.now(UTC) - SOON
        names = {"user_id": payload.sub, "session_id": payload.sid, "expires_at": past, "settings": settings}
        refresh_token = data["refresh_token"]
        if refresh == "replaced":
            assert (await client.post(REFRESH_URL, json={"refresh_token": refresh_token})).is_success
        if refresh == "expired":
            refresh_token = create_refresh_token(token_id="any", **names)
        tokens = {"valid": data["access_token"], "expired": create_token(**names).access_token}
        headers = _bearer(tokens[access]) if access in tokens else {}

        response = await client.post(LOGOUT_URL, json={"refresh_token": refresh_token}, headers=headers)

        assert response.status_code == HTTPStatus.OK
        assert response.json() == {"msg": "Session revoked"}
        record = await auth_store.get(payload.sid)
        assert record is not None
        assert record.revoked_at is not None

    async def test_logout_with_the_tokens_of_two_sessions(
        self, client: KwikClient, settings: BaseKwikSettings, auth_store: InMemoryAuthSessionStore
    ) -> None:
        """Both end."""
        one, other = await _login(client, settings), await _login(client, settings)
        body = {"refresh_token": other["refresh_token"]}
        assert (await client.post(LOGOUT_URL, json=body, headers=_bearer(one["access_token"]))).is_success
        for data in (one, other):
            record = await auth_store.get(decode_token(token=data["access_token"], settings=settings).sid)
            assert record is not None
            assert record.revoked_at is not None

    async def test_logout_with_a_token_that_names_no_session(
        self, client: KwikClient, settings: BaseKwikSettings, auth_store: InMemoryAuthSessionStore
    ) -> None:
        """A broken one, or one for another purpose, ends nothing. The answer is no error, so a page can sign out."""
        data = await _login(client, settings)
        hashed = get_password_hash(settings.FIRST_SUPERUSER_PASSWORD)
        reset = generate_password_reset_token(email=settings.FIRST_SUPERUSER, settings=settings, password_hash=hashed)
        header, claims, _ = data["refresh_token"].split(".")
        before = dict(auth_store._sessions)
        for token in ("broken", "é", "", data["access_token"], reset, f"{header}.{claims}.forged"):
            response = await client.post(LOGOUT_URL, json={"refresh_token": token})
            assert (response.status_code, response.json()) == (HTTPStatus.OK, {"msg": "Session revoked"})
        no_unicode = await client.post(LOGOUT_URL, content=b'{"refresh_token": "\\ud800"}')
        assert no_unicode.status_code == HTTPStatus.OK
        assert auth_store._sessions == before

    async def test_logout_leaves_the_time_of_a_session_that_has_ended(
        self, client: KwikClient, settings: BaseKwikSettings, auth_store: InMemoryAuthSessionStore
    ) -> None:
        """Its refresh token is no reason to ask the store again, which may write another time."""
        data = await _login(client, settings)
        sid = decode_token(token=data["access_token"], settings=settings).sid
        await revoke_session(session_id=sid, store=auth_store)
        asked: list[str] = []
        with pytest.MonkeyPatch.context() as patch:
            patch.setattr(auth_store, "revoke", lambda session_id, **_: asked.append(session_id))
            response = await client.post(LOGOUT_URL, json={"refresh_token": data["refresh_token"]})
        assert response.status_code == HTTPStatus.OK
        assert asked == []

    @pytest.mark.parametrize(
        ("body", "media_type"),
        [
            (b"", "application/json"),
            (b"{}", "application/json"),
            (b'{"refresh_token": null}', "application/json"),
            (b'{"refresh_token": 5}', "application/json"),
            (b"[]", "application/json"),
            (b"null", "application/json"),
            (b"{broken", "application/json"),
            (b"[" * 200_000, "application/json"),
            (b"\xff\xfe", "application/json"),
            (b"refresh_token=any", "application/x-www-form-urlencoded"),
        ],
    )
    async def test_logout_with_another_body(
        self, client: KwikClient, settings: BaseKwikSettings, body: bytes, media_type: str
    ) -> None:
        """What is no refresh token counts as none: an access token that works ends its session, and none is a 401."""
        data = await _login(client, settings)
        headers = {"Content-Type": media_type}
        assert (await client.post(LOGOUT_URL, content=body, headers=headers)).status_code == HTTPStatus.UNAUTHORIZED
        response = await client.post(LOGOUT_URL, content=body, headers=headers | _bearer(data["access_token"]))
        assert response.status_code == HTTPStatus.OK
        used = await client.post(TEST_TOKEN_URL, headers=_bearer(data["access_token"]))
        assert used.status_code == HTTPStatus.UNAUTHORIZED

    @pytest.mark.parametrize("has_store", [True, False])
    async def test_logout_without_a_token(
        self, client: KwikClient, legacy_client: KwikClient, settings: BaseKwikSettings, *, has_store: bool
    ) -> None:
        """Without any, or with an access token that has expired, the answer is the 401 of the other routes."""
        expired = create_token(user_id=1, session_id="any", expires_at=datetime.now(UTC) - SOON, settings=settings)
        asked = client if has_store else legacy_client
        for headers, challenge in (({}, "Bearer"), (_bearer(expired.access_token), 'Bearer error="invalid_token"')):
            response = await asked.post(LOGOUT_URL, headers=headers)
            assert response.status_code == HTTPStatus.UNAUTHORIZED
            assert response.headers["WWW-Authenticate"] == challenge

    async def test_logout_from_an_impersonation(
        self,
        client: KwikClient,
        settings: BaseKwikSettings,
        regular_user: User,
        auth_store: InMemoryAuthSessionStore,
    ) -> None:
        """It ends alone, whichever token names it: the administrator still has the tokens of the own session."""
        admin = await _login(client, settings)
        for name in ("access_token", "refresh_token"):
            child = await _impersonate(client, admin["access_token"], regular_user.id)
            sent = {"headers": _bearer(child[name])} if name == "access_token" else {"json": {name: child[name]}}
            assert (await client.post(LOGOUT_URL, **sent)).status_code == HTTPStatus.OK
            record = await auth_store.get(decode_token(token=child["access_token"], settings=settings).sid)
            assert record is not None
            assert record.revoked_at is not None
        assert (await client.post(TEST_TOKEN_URL, headers=_bearer(admin["access_token"]))).status_code == HTTPStatus.OK

    async def test_impersonate_opens_child_session(
        self,
        client: KwikClient,
        settings: BaseKwikSettings,
        regular_user: User,
        admin_user: User,
        auth_store: InMemoryAuthSessionStore,
    ) -> None:
        """Impersonating opens a child session of the administrator's session, with its own refresh token."""
        admin = await _login(client, settings)

        child = await _impersonate(client, admin["access_token"], regular_user.id)

        payload = decode_token(token=child["access_token"], settings=settings)
        record = await auth_store.get(payload.sid)
        assert record is not None
        assert (record.user_id, record.impersonator_user_id) == (regular_user.id, admin_user.id)
        assert record.parent_session_id == decode_token(token=admin["access_token"], settings=settings).sid
        assert child["refresh_token"] is not None

    async def test_impersonation_refresh_keeps_claim(
        self, client: KwikClient, settings: BaseKwikSettings, regular_user: User, admin_user: User
    ) -> None:
        """Refreshing an impersonation session keeps the impersonator claim on the new access token."""
        admin = await _login(client, settings)
        child = await _impersonate(client, admin["access_token"], regular_user.id)

        refreshed = await client.post(REFRESH_URL, json={"refresh_token": child["refresh_token"]})

        assert refreshed.status_code == HTTPStatus.OK
        access_token = refreshed.json()["access_token"]
        assert decode_token(token=access_token, settings=settings).kwik_impersonate == str(admin_user.id)
        assert (await client.post(IS_IMPERSONATING_URL, headers=_bearer(access_token))).json() is True

    async def test_impersonate_while_impersonating_is_forbidden(
        self, client: KwikClient, settings: BaseKwikSettings, regular_user: User, admin_user: User
    ) -> None:
        """An impersonation session cannot impersonate again, even as a user holding the permission."""
        admin = await _login(client, settings)
        child = await _impersonate(client, admin["access_token"], admin_user.id)

        response = await client.post(
            IMPERSONATE_URL, params={"user_id": regular_user.id}, headers=_bearer(child["access_token"])
        )

        assert response.status_code == HTTPStatus.FORBIDDEN

    async def test_stop_impersonating_revokes_child_and_opens_admin_session(
        self,
        client: KwikClient,
        settings: BaseKwikSettings,
        regular_user: User,
        auth_store: InMemoryAuthSessionStore,
    ) -> None:
        """Stopping revokes the impersonation session and returns a fresh administrator session."""
        admin = await _login(client, settings)
        admin_sid = decode_token(token=admin["access_token"], settings=settings).sid
        child = await _impersonate(client, admin["access_token"], regular_user.id)
        child_sid = decode_token(token=child["access_token"], settings=settings).sid

        response = await client.post(STOP_IMPERSONATING_URL, headers=_bearer(child["access_token"]))

        assert response.status_code == HTTPStatus.OK
        stopped = response.json()
        child_record = await auth_store.get(child_sid)
        assert child_record is not None
        assert child_record.revoked_at is not None
        assert (await client.post(TEST_TOKEN_URL, headers=_bearer(child["access_token"]))).status_code == (
            HTTPStatus.UNAUTHORIZED
        )
        stopped_payload = decode_token(token=stopped["access_token"], settings=settings)
        assert stopped_payload.sid not in (child_sid, admin_sid)
        assert stopped_payload.kwik_impersonate == ""
        assert stopped["refresh_token"] is not None
        used = await client.post(TEST_TOKEN_URL, headers=_bearer(stopped["access_token"]))
        assert used.json()["email"] == settings.FIRST_SUPERUSER
        admin_record = await auth_store.get(admin_sid)
        assert admin_record is not None
        assert admin_record.revoked_at is None

    async def test_stop_impersonating_goes_on_with_the_age_of_the_impersonators_session(
        self,
        client: KwikClient,
        settings: BaseKwikSettings,
        regular_user: User,
        auth_store: InMemoryAuthSessionStore,
    ) -> None:
        """The new session counts from the login of the impersonator, so a store's limit on the age of one holds."""
        admin = await _login(client, settings)
        parent = await auth_store.get(decode_token(token=admin["access_token"], settings=settings).sid)
        assert parent is not None
        aged = replace(parent, created_at=parent.created_at - LONG_AGO, expires_at=parent.created_at + SOON)
        await auth_store.update(aged)
        child = await _impersonate(client, admin["access_token"], regular_user.id)

        response = await client.post(STOP_IMPERSONATING_URL, headers=_bearer(child["access_token"]))

        assert response.status_code == HTTPStatus.OK
        record = await auth_store.get(decode_token(token=response.json()["access_token"], settings=settings).sid)
        assert record is not None
        assert record.id != aged.id
        assert record.created_at == aged.created_at
        assert record.expires_at == aged.expires_at.replace(microsecond=0)

    async def test_stop_impersonating_refused_when_parent_revoked(
        self,
        client: KwikClient,
        settings: BaseKwikSettings,
        regular_user: User,
        auth_store: InMemoryAuthSessionStore,
    ) -> None:
        """Stopping is refused when the administrator's session is no longer active."""
        admin = await _login(client, settings)
        admin_sid = decode_token(token=admin["access_token"], settings=settings).sid
        child = await _impersonate(client, admin["access_token"], regular_user.id)
        parent = await auth_store.get(admin_sid)
        assert parent is not None
        # Revoke only the parent row, without the cascade, as an admin UI revoking one row might.
        await auth_store.update(replace(parent, revoked_at=datetime.now(UTC)))
        assert (await client.post(TEST_TOKEN_URL, headers=_bearer(child["access_token"]))).status_code == HTTPStatus.OK

        response = await client.post(STOP_IMPERSONATING_URL, headers=_bearer(child["access_token"]))

        assert response.status_code == HTTPStatus.UNAUTHORIZED
        assert response.headers["WWW-Authenticate"] == 'Bearer error="invalid_token"'

    async def test_refresh_child_refused_when_parent_revoked_without_cascade(
        self,
        client: KwikClient,
        settings: BaseKwikSettings,
        regular_user: User,
        auth_store: InMemoryAuthSessionStore,
    ) -> None:
        """Refreshing an impersonation session is refused once the administrator's session is inactive."""
        admin = await _login(client, settings)
        admin_sid = decode_token(token=admin["access_token"], settings=settings).sid
        child = await _impersonate(client, admin["access_token"], regular_user.id)
        parent = await auth_store.get(admin_sid)
        assert parent is not None
        # Revoke only the parent row, without the cascade, as an admin UI revoking one row might.
        await auth_store.update(replace(parent, revoked_at=datetime.now(UTC)))

        response = await client.post(REFRESH_URL, json={"refresh_token": child["refresh_token"]})

        assert response.status_code == HTTPStatus.UNAUTHORIZED
        assert response.headers["WWW-Authenticate"] == 'Bearer error="invalid_token"'

    async def test_refresh_child_refused_after_parent_revoked(
        self,
        client: KwikClient,
        settings: BaseKwikSettings,
        regular_user: User,
        auth_store: InMemoryAuthSessionStore,
    ) -> None:
        """Revoking the administrator's session revokes the impersonation session opened from it."""
        admin = await _login(client, settings)
        child = await _impersonate(client, admin["access_token"], regular_user.id)

        await revoke_session(
            session_id=decode_token(token=admin["access_token"], settings=settings).sid, store=auth_store
        )

        refreshed = await client.post(REFRESH_URL, json={"refresh_token": child["refresh_token"]})
        assert refreshed.status_code == HTTPStatus.UNAUTHORIZED
        used = await client.post(TEST_TOKEN_URL, headers=_bearer(child["access_token"]))
        assert used.status_code == HTTPStatus.UNAUTHORIZED

    async def test_legacy_impersonation_unchanged(
        self, legacy_client: KwikClient, settings: BaseKwikSettings, regular_user: User, admin_user: User
    ) -> None:
        """Without a store, impersonate and stop_impersonating return 1.13 tokens without a session."""
        admin = await _login(legacy_client, settings)

        child = await _impersonate(legacy_client, admin["access_token"], regular_user.id)

        child_payload = decode_token(token=child["access_token"], settings=settings)
        assert child_payload.sid is None
        assert child_payload.kwik_impersonate == str(admin_user.id)
        assert child["refresh_token"] is None
        response = await legacy_client.post(STOP_IMPERSONATING_URL, headers=_bearer(child["access_token"]))
        assert response.status_code == HTTPStatus.OK
        stopped = response.json()
        stopped_payload = decode_token(token=stopped["access_token"], settings=settings)
        assert stopped_payload.sid is None
        assert stopped_payload.sub == admin_user.id
        assert stopped["refresh_token"] is None

    async def test_legacy_impersonate_while_impersonating_is_forbidden(
        self, legacy_client: KwikClient, settings: BaseKwikSettings, regular_user: User, admin_user: User
    ) -> None:
        """Without a store, an impersonation token cannot impersonate again either."""
        admin = await _login(legacy_client, settings)
        child = await _impersonate(legacy_client, admin["access_token"], admin_user.id)

        response = await legacy_client.post(
            IMPERSONATE_URL, params={"user_id": regular_user.id}, headers=_bearer(child["access_token"])
        )

        assert response.status_code == HTTPStatus.FORBIDDEN
