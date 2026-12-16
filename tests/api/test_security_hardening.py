"""
API tests for the hardening that followed the December 2026 security audit.

Covers login timing, session and token revocation on password changes, token lifetime under
impersonation, the privilege escalation guard, the self-update schema, list query validation,
API documentation exposure and CORS origins.
"""

from __future__ import annotations

from http import HTTPStatus
from typing import TYPE_CHECKING

import pytest
from fastapi.testclient import TestClient

from kwik.api.api import api_router
from kwik.applications import Kwik
from kwik.core.enum import Permissions
from kwik.security import decode_token, generate_password_reset_token
from kwik.settings import BaseKwikSettings

if TYPE_CHECKING:
    from kwik.models import User

API = "/api/v1"
LOGIN_URL = f"{API}/login/access-token"
TEST_TOKEN_URL = f"{API}/login/test-token"
IMPERSONATE_URL = f"{API}/login/impersonate"
STOP_IMPERSONATING_URL = f"{API}/login/stop_impersonating"
RESET_PASSWORD_URL = f"{API}/login/reset-password"
REGULAR_PASSWORD = "regularpassword123"
NEW_PASSWORD = "a-brand-new-password"
LIMITED_EMAIL = "limited@example.com"
LIMITED_PASSWORD = "limited-user-password"
LIMITED_ROLE = "limited_role"
ALLOWED_ORIGIN = "http://localhost:3000"
OTHER_ORIGIN = "https://app.example.com"
NEGATIVE = -1
BEYOND_BIGINT = 2**63


def _bearer(token: str) -> dict[str, str]:
    """Return the Authorization header for ``token``."""
    return {"Authorization": f"Bearer {token}"}


def _login(client: TestClient, email: str, password: str) -> str:
    """Log in with the password form and return the access token."""
    response = client.post(LOGIN_URL, data={"username": email, "password": password})
    assert response.status_code == HTTPStatus.OK, response.text
    return response.json()["access_token"]


def _admin_login(client: TestClient, settings: BaseKwikSettings) -> str:
    """Log the first superuser in and return the access token."""
    return _login(client, settings.FIRST_SUPERUSER, settings.FIRST_SUPERUSER_PASSWORD)


def _is_accepted(client: TestClient, token: str) -> bool:
    """Return whether ``token`` still authenticates."""
    return client.post(TEST_TOKEN_URL, headers=_bearer(token)).status_code == HTTPStatus.OK


def _limited_user(client: TestClient, admin_token: str, *permissions: Permissions) -> tuple[int, int, str]:
    """
    Create, through the API, a user whose only role grants ``permissions``.

    Returns the user id, the role id and an access token for the user.
    """
    admin = _bearer(admin_token)
    user = client.post(
        f"{API}/users/",
        headers=admin,
        json={"name": "Limited", "surname": "User", "email": LIMITED_EMAIL, "password": LIMITED_PASSWORD},
    ).json()
    role = client.post(f"{API}/roles/", headers=admin, json={"name": LIMITED_ROLE, "is_active": True}).json()
    for permission in permissions:
        found = client.get(
            f"{API}/permissions/", headers=admin, params={"filter_key": "name", "value": permission.value}
        ).json()["data"]
        assigned = client.post(
            f"{API}/roles/{role['id']}/permissions", headers=admin, json={"permission_id": found[0]["id"]}
        )
        assert assigned.status_code == HTTPStatus.OK, assigned.text
    assigned = client.post(f"{API}/roles/{role['id']}/users", headers=admin, json={"user_id": user["id"]})
    assert assigned.status_code == HTTPStatus.OK, assigned.text
    return user["id"], role["id"], _login(client, LIMITED_EMAIL, LIMITED_PASSWORD)


class TestLoginTiming:
    """An unknown email costs a password check too."""

    def test_unknown_email_burns_a_password_check(self, client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
        """Login with an unknown email runs the dummy verification before refusing."""
        burned: list[str] = []
        monkeypatch.setattr("kwik.crud.users.burn_password_check", burned.append)

        response = client.post(LOGIN_URL, data={"username": "nobody@example.com", "password": NEW_PASSWORD})

        assert response.status_code == HTTPStatus.UNAUTHORIZED
        assert burned == [NEW_PASSWORD]


class TestPasswordChangeRevokesAccess:
    """A password change ends the access that was granted under the old password."""

    def test_changing_my_password_revokes_my_other_sessions(
        self, client: TestClient, settings: BaseKwikSettings
    ) -> None:
        """The session the change is made from survives; the others are revoked."""
        here = _admin_login(client, settings)
        elsewhere = _admin_login(client, settings)

        response = client.put(
            f"{API}/users/me/password",
            headers=_bearer(here),
            json={"old_password": settings.FIRST_SUPERUSER_PASSWORD, "new_password": NEW_PASSWORD},
        )

        assert response.status_code == HTTPStatus.OK
        assert _is_accepted(client, here)
        assert not _is_accepted(client, elsewhere)

    def test_admin_reset_revokes_the_users_sessions(
        self, client: TestClient, settings: BaseKwikSettings, regular_user: User
    ) -> None:
        """An administrator resetting a password signs the user out everywhere."""
        user_token = _login(client, regular_user.email, REGULAR_PASSWORD)

        response = client.put(
            f"{API}/users/{regular_user.id}/reset-password",
            headers=_bearer(_admin_login(client, settings)),
            json={"new_password": NEW_PASSWORD},
        )

        assert response.status_code == HTTPStatus.OK
        assert not _is_accepted(client, user_token)

    def test_self_service_reset_revokes_the_users_sessions(
        self, client: TestClient, settings: BaseKwikSettings, regular_user: User
    ) -> None:
        """Resetting a password with a reset token signs the user out everywhere."""
        user_token = _login(client, regular_user.email, REGULAR_PASSWORD)
        reset_token = generate_password_reset_token(
            email=regular_user.email, settings=settings, password_hash=regular_user.hashed_password
        )

        response = client.post(RESET_PASSWORD_URL, json={"token": reset_token, "password": NEW_PASSWORD})

        assert response.status_code == HTTPStatus.OK
        assert not _is_accepted(client, user_token)

    def test_token_without_session_dies_with_the_password(self, legacy_client: TestClient, regular_user: User) -> None:
        """Without a session store, a token issued by login stops working once the password changes."""
        token = _login(legacy_client, regular_user.email, REGULAR_PASSWORD)
        assert _is_accepted(legacy_client, token)

        response = legacy_client.put(
            f"{API}/users/me/password",
            headers=_bearer(token),
            json={"old_password": REGULAR_PASSWORD, "new_password": NEW_PASSWORD},
        )

        assert response.status_code == HTTPStatus.OK
        assert not _is_accepted(legacy_client, token)
        assert _is_accepted(legacy_client, _login(legacy_client, regular_user.email, NEW_PASSWORD))


class TestImpersonationTokenLifetime:
    """Without a session store, impersonating and stopping does not renew a token."""

    def test_impersonate_and_stop_keep_the_original_expiry(
        self, legacy_client: TestClient, settings: BaseKwikSettings, regular_user: User, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Both derived tokens expire when the token the caller logged in with does."""
        original = _admin_login(legacy_client, settings)
        original_expiry = decode_token(token=original, settings=settings).exp
        # Tokens minted from here on would expire later if they got a fresh lifetime.
        monkeypatch.setattr(settings, "ACCESS_TOKEN_EXPIRE_MINUTES", settings.ACCESS_TOKEN_EXPIRE_MINUTES * 2)

        impersonation = legacy_client.post(
            IMPERSONATE_URL, params={"user_id": regular_user.id}, headers=_bearer(original)
        ).json()["access_token"]
        stopped = legacy_client.post(STOP_IMPERSONATING_URL, headers=_bearer(impersonation)).json()["access_token"]

        assert decode_token(token=impersonation, settings=settings).exp == original_expiry
        assert decode_token(token=stopped, settings=settings).exp == original_expiry
        assert _is_accepted(legacy_client, stopped)


class TestPrivilegeEscalationGuard:
    """A permission that acts on accounts does not reach accounts with more permissions."""

    def test_impersonation_stops_at_more_privileged_accounts(
        self, client: TestClient, settings: BaseKwikSettings, admin_user: User, regular_user: User
    ) -> None:
        """An impersonator may become a user with fewer permissions, not the administrator."""
        _, _, token = _limited_user(client, _admin_login(client, settings), Permissions.impersonification)

        up = client.post(IMPERSONATE_URL, params={"user_id": admin_user.id}, headers=_bearer(token))
        down = client.post(IMPERSONATE_URL, params={"user_id": regular_user.id}, headers=_bearer(token))

        assert up.status_code == HTTPStatus.FORBIDDEN
        assert down.status_code == HTTPStatus.OK

    def test_guard_can_be_switched_off(
        self, client: TestClient, settings: BaseKwikSettings, admin_user: User, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """With PRIVILEGE_ESCALATION_GUARD off the 1.16 behaviour is back."""
        _, _, token = _limited_user(client, _admin_login(client, settings), Permissions.impersonification)
        monkeypatch.setattr(settings, "PRIVILEGE_ESCALATION_GUARD", False)

        response = client.post(IMPERSONATE_URL, params={"user_id": admin_user.id}, headers=_bearer(token))

        assert response.status_code == HTTPStatus.OK

    def test_password_reset_and_update_stop_at_more_privileged_accounts(
        self, client: TestClient, settings: BaseKwikSettings, admin_user: User, regular_user: User
    ) -> None:
        """Neither resetting the password nor changing the email of the administrator is allowed."""
        _, _, token = _limited_user(
            client, _admin_login(client, settings), Permissions.password_reset, Permissions.user_update
        )
        headers = _bearer(token)

        reset = client.put(
            f"{API}/users/{admin_user.id}/reset-password", headers=headers, json={"new_password": NEW_PASSWORD}
        )
        update = client.put(f"{API}/users/{admin_user.id}", headers=headers, json={"email": "taken@example.com"})
        allowed = client.put(f"{API}/users/{regular_user.id}", headers=headers, json={"name": "Renamed"})

        assert reset.status_code == HTTPStatus.FORBIDDEN
        assert update.status_code == HTTPStatus.FORBIDDEN
        assert allowed.status_code == HTTPStatus.OK

    def test_role_assignment_stops_at_roles_beyond_the_caller(
        self, client: TestClient, settings: BaseKwikSettings
    ) -> None:
        """A user who may put users in roles cannot put themselves in the administrator role."""
        admin_token = _admin_login(client, settings)
        user_id, own_role_id, token = _limited_user(
            client, admin_token, Permissions.role_update, Permissions.user_update
        )
        admin_role = client.get(
            f"{API}/roles/", headers=_bearer(admin_token), params={"filter_key": "name", "value": "admin"}
        ).json()["data"][0]

        up = client.post(f"{API}/roles/{admin_role['id']}/users", headers=_bearer(token), json={"user_id": user_id})
        same = client.post(f"{API}/roles/{own_role_id}/users", headers=_bearer(token), json={"user_id": user_id})

        assert up.status_code == HTTPStatus.FORBIDDEN
        assert same.status_code == HTTPStatus.OK

    def test_activating_a_role_beyond_the_caller_is_refused(
        self, client: TestClient, settings: BaseKwikSettings
    ) -> None:
        """A dormant role that grants more than the caller holds cannot be switched on by them."""
        admin = _bearer(_admin_login(client, settings))
        _, _, token = _limited_user(client, admin["Authorization"].split()[1], Permissions.role_update)
        dormant = client.post(f"{API}/roles/", headers=admin, json={"name": "dormant_role", "is_active": False}).json()
        permission = client.get(
            f"{API}/permissions/", headers=admin, params={"filter_key": "name", "value": Permissions.user_delete.value}
        ).json()["data"][0]
        client.post(f"{API}/roles/{dormant['id']}/permissions", headers=admin, json={"permission_id": permission["id"]})

        response = client.put(f"{API}/roles/{dormant['id']}", headers=_bearer(token), json={"is_active": True})

        assert response.status_code == HTTPStatus.FORBIDDEN


class TestSelfUpdate:
    """``PUT /users/me`` changes the profile, not the account's status or, unverified, its login."""

    def test_is_active_is_not_a_profile_field(self, client: TestClient, regular_user: User) -> None:
        """A user cannot deactivate (or reactivate) their own account."""
        token = _login(client, regular_user.email, REGULAR_PASSWORD)

        response = client.put(f"{API}/users/me", headers=_bearer(token), json={"name": "Same", "is_active": False})

        assert response.status_code == HTTPStatus.OK
        assert response.json()["is_active"] is True

    def test_email_change_needs_the_current_password(self, client: TestClient, regular_user: User) -> None:
        """A new email is refused without the current password and accepted with it."""
        headers = _bearer(_login(client, regular_user.email, REGULAR_PASSWORD))
        new_email = "moved@example.com"

        missing = client.put(f"{API}/users/me", headers=headers, json={"email": new_email})
        wrong = client.put(
            f"{API}/users/me", headers=headers, json={"email": new_email, "current_password": NEW_PASSWORD}
        )
        right = client.put(
            f"{API}/users/me", headers=headers, json={"email": new_email, "current_password": REGULAR_PASSWORD}
        )

        assert missing.status_code == HTTPStatus.FORBIDDEN
        assert wrong.status_code == HTTPStatus.FORBIDDEN
        assert right.status_code == HTTPStatus.OK
        assert right.json()["email"] == new_email

    def test_unchanged_email_needs_no_password(self, client: TestClient, regular_user: User) -> None:
        """A client that sends the whole profile form back is not asked for the password."""
        headers = _bearer(_login(client, regular_user.email, REGULAR_PASSWORD))

        response = client.put(f"{API}/users/me", headers=headers, json={"name": "Same", "email": regular_user.email})

        assert response.status_code == HTTPStatus.OK


class TestListQueryValidation:
    """List parameters are validated before they reach the query."""

    @pytest.mark.parametrize(
        "params",
        [
            {"limit": NEGATIVE},
            {"skip": NEGATIVE},
            {"skip": BEYOND_BIGINT},
            {"limit": BEYOND_BIGINT},
        ],
    )
    def test_out_of_range_pagination_is_rejected(
        self, client: TestClient, settings: BaseKwikSettings, params: dict[str, int]
    ) -> None:
        """A skip or limit PostgreSQL would refuse is a validation error, not a database error."""
        response = client.get(f"{API}/users/", headers=_bearer(_admin_login(client, settings)), params=params)

        assert response.status_code == HTTPStatus.UNPROCESSABLE_ENTITY

    def test_limit_is_capped(self, client: TestClient, settings: BaseKwikSettings) -> None:
        """The largest accepted limit is PAGINATION_MAX_LIMIT."""
        headers = _bearer(_admin_login(client, settings))

        at_cap = client.get(f"{API}/users/", headers=headers, params={"limit": settings.PAGINATION_MAX_LIMIT})
        over_cap = client.get(f"{API}/users/", headers=headers, params={"limit": settings.PAGINATION_MAX_LIMIT + 1})

        assert at_cap.status_code == HTTPStatus.OK
        assert over_cap.status_code == HTTPStatus.UNPROCESSABLE_ENTITY

    @pytest.mark.parametrize("reserved", ["skip", "limit", "sort", "context"])
    def test_filter_key_cannot_shadow_a_list_parameter(
        self, client: TestClient, settings: BaseKwikSettings, reserved: str
    ) -> None:
        """A filter named after another list parameter is refused instead of replacing it."""
        response = client.get(
            f"{API}/users/",
            headers=_bearer(_admin_login(client, settings)),
            params={"filter_key": reserved, "value": "1"},
        )

        assert response.status_code == HTTPStatus.BAD_REQUEST
        assert response.json() == {"detail": f"Invalid filter field '{reserved}'"}


class TestDocsExposure:
    """The API documentation is served only where EXPOSE_DOCS allows."""

    @pytest.mark.parametrize(("expose", "expected"), [(True, HTTPStatus.OK), (False, HTTPStatus.NOT_FOUND)])
    def test_docs_follow_the_setting(self, settings: BaseKwikSettings, *, expose: bool, expected: HTTPStatus) -> None:
        """Swagger UI and the OpenAPI document appear and disappear together."""
        app_settings = BaseKwikSettings.model_validate({**settings.model_dump(), "EXPOSE_DOCS": expose})
        docs_client = TestClient(Kwik(settings=app_settings, api_router=api_router).app)

        assert docs_client.get("/docs").status_code == expected
        assert docs_client.get(f"{API}/openapi.json").status_code == expected


class TestCorsOrigins:
    """Configured origins match the Origin header a browser sends."""

    def test_configured_origin_passes_preflight(self, settings: BaseKwikSettings) -> None:
        """An origin without a trailing slash is allowed; another one is not."""
        app_settings = BaseKwikSettings.model_validate(
            {**settings.model_dump(), "BACKEND_CORS_ORIGINS": f"{ALLOWED_ORIGIN}, {OTHER_ORIGIN}"}
        )
        cors_client = TestClient(Kwik(settings=app_settings, api_router=api_router).app)
        preflight = {"Access-Control-Request-Method": "POST"}

        allowed = cors_client.options(LOGIN_URL, headers={"Origin": ALLOWED_ORIGIN, **preflight})
        refused = cors_client.options(LOGIN_URL, headers={"Origin": "https://evil.example.com", **preflight})

        assert allowed.status_code == HTTPStatus.OK
        assert allowed.headers["access-control-allow-origin"] == ALLOWED_ORIGIN
        assert refused.status_code == HTTPStatus.BAD_REQUEST

    @pytest.mark.parametrize("value", [f"{ALLOWED_ORIGIN},{OTHER_ORIGIN}", f'["{ALLOWED_ORIGIN}", "{OTHER_ORIGIN}"]'])
    def test_origins_load_from_the_environment(self, monkeypatch: pytest.MonkeyPatch, value: str) -> None:
        """Both the comma-separated and the JSON form of KWIK_BACKEND_CORS_ORIGINS load."""
        monkeypatch.setenv("KWIK_BACKEND_CORS_ORIGINS", value)

        origins = [str(origin).rstrip("/") for origin in BaseKwikSettings().BACKEND_CORS_ORIGINS]

        assert origins == [ALLOWED_ORIGIN, OTHER_ORIGIN]
