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
from sqlalchemy import select

from kwik.api.api import api_router
from kwik.applications import Kwik
from kwik.core.enum import Permissions
from kwik.models import User
from kwik.security import decode_token, generate_password_reset_token
from kwik.settings import BaseKwikSettings
from kwik.testing.client import KwikClient

if TYPE_CHECKING:
    from collections.abc import Callable

    from kwik.auth import InMemoryAuthSessionStore
    from kwik.database import KwikAsyncSession

API = "/api/v1"
LOGIN_URL = f"{API}/login/access-token"
TEST_TOKEN_URL = f"{API}/login/test-token"
REFRESH_URL = f"{API}/login/refresh"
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
SMALL_MAX_LIMIT = 3
IMPERSONATION_ENDED = "Impersonation no longer allowed"
OWN_TOKEN_STATEMENTS = 1
# Both accounts, whether the impersonator may impersonate, and twice what the user holds.
IMPERSONATION_STATEMENTS = 4


def _bearer(token: str) -> dict[str, str]:
    """Return the Authorization header for ``token``."""
    return {"Authorization": f"Bearer {token}"}


async def _login(client: KwikClient, email: str, password: str) -> str:
    """Log in with the password form and return the access token."""
    response = await client.post(LOGIN_URL, data={"username": email, "password": password})
    assert response.status_code == HTTPStatus.OK, response.text
    return response.json()["access_token"]


async def _admin_login(client: KwikClient, settings: BaseKwikSettings) -> str:
    """Log the first superuser in and return the access token."""
    return await _login(client, settings.FIRST_SUPERUSER, settings.FIRST_SUPERUSER_PASSWORD)


async def _is_accepted(client: KwikClient, token: str) -> bool:
    """Return whether ``token`` still authenticates."""
    response = await client.post(TEST_TOKEN_URL, headers=_bearer(token))
    return response.status_code == HTTPStatus.OK


async def _promote(client: KwikClient, admin: dict[str, str], user: User) -> None:
    """Put ``user`` in the role of the administrators, with the headers of one."""
    found = await client.get(f"{API}/roles/", headers=admin, params={"filter_key": "name", "value": "admin"})
    role_id = found.json()["data"][0]["id"]
    promoted = await client.post(f"{API}/roles/{role_id}/users", headers=admin, json={"user_id": user.id})
    assert promoted.status_code == HTTPStatus.OK, promoted.text


async def _limited_user(client: KwikClient, admin_token: str, *permissions: Permissions) -> tuple[int, int, str]:
    """
    Create, through the API, a user whose only role grants ``permissions``.

    Returns the user id, the role id and an access token for the user.
    """
    admin = _bearer(admin_token)
    created_user = await client.post(
        f"{API}/users/",
        headers=admin,
        json={"name": "Limited", "surname": "User", "email": LIMITED_EMAIL, "password": LIMITED_PASSWORD},
    )
    user = created_user.json()
    created_role = await client.post(f"{API}/roles/", headers=admin, json={"name": LIMITED_ROLE, "is_active": True})
    role = created_role.json()
    for permission in permissions:
        found = await client.get(
            f"{API}/permissions/", headers=admin, params={"filter_key": "name", "value": permission.value}
        )
        assigned = await client.post(
            f"{API}/roles/{role['id']}/permissions",
            headers=admin,
            json={"permission_id": found.json()["data"][0]["id"]},
        )
        assert assigned.status_code == HTTPStatus.OK, assigned.text
    assigned = await client.post(f"{API}/roles/{role['id']}/users", headers=admin, json={"user_id": user["id"]})
    assert assigned.status_code == HTTPStatus.OK, assigned.text
    return user["id"], role["id"], await _login(client, LIMITED_EMAIL, LIMITED_PASSWORD)


class TestLoginTiming:
    """An unknown email costs a password check too."""

    async def test_unknown_email_burns_a_password_check(
        self, client: KwikClient, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Login with an unknown email runs the dummy verification before refusing."""
        burned: list[str] = []

        async def burn(password: str) -> None:
            burned.append(password)

        monkeypatch.setattr("kwik.crud.users.burn_password_check_async", burn)

        response = await client.post(LOGIN_URL, data={"username": "nobody@example.com", "password": NEW_PASSWORD})

        assert response.status_code == HTTPStatus.UNAUTHORIZED
        assert burned == [NEW_PASSWORD]


class TestPasswordChangeRevokesAccess:
    """A password change ends the access that was granted under the old password."""

    async def test_changing_my_password_revokes_my_other_sessions(
        self, client: KwikClient, settings: BaseKwikSettings
    ) -> None:
        """The session the change is made from survives; the others are revoked."""
        here = await _admin_login(client, settings)
        elsewhere = await _admin_login(client, settings)

        response = await client.put(
            f"{API}/users/me/password",
            headers=_bearer(here),
            json={"old_password": settings.FIRST_SUPERUSER_PASSWORD, "new_password": NEW_PASSWORD},
        )

        assert response.status_code == HTTPStatus.OK
        assert await _is_accepted(client, here)
        assert not await _is_accepted(client, elsewhere)

    async def test_admin_reset_revokes_the_users_sessions(
        self, client: KwikClient, settings: BaseKwikSettings, regular_user: User
    ) -> None:
        """An administrator resetting a password signs the user out everywhere."""
        user_token = await _login(client, regular_user.email, REGULAR_PASSWORD)

        response = await client.put(
            f"{API}/users/{regular_user.id}/reset-password",
            headers=_bearer(await _admin_login(client, settings)),
            json={"new_password": NEW_PASSWORD},
        )

        assert response.status_code == HTTPStatus.OK
        assert not await _is_accepted(client, user_token)

    async def test_password_change_by_an_admin_revokes_the_users_sessions(
        self, client: KwikClient, settings: BaseKwikSettings, regular_user: User
    ) -> None:
        """An administrator who changes a user's password ends the sessions of that user, not their own."""
        user_token = await _login(client, regular_user.email, REGULAR_PASSWORD)
        admin_token = await _admin_login(client, settings)

        response = await client.put(
            f"{API}/users/{regular_user.id}/password",
            headers=_bearer(admin_token),
            json={"old_password": REGULAR_PASSWORD, "new_password": NEW_PASSWORD},
        )

        assert response.status_code == HTTPStatus.OK
        assert not await _is_accepted(client, user_token)
        assert await _is_accepted(client, admin_token)

    async def test_self_service_reset_revokes_the_users_sessions(
        self, client: KwikClient, settings: BaseKwikSettings, regular_user: User
    ) -> None:
        """Resetting a password with a reset token signs the user out everywhere."""
        user_token = await _login(client, regular_user.email, REGULAR_PASSWORD)
        reset_token = generate_password_reset_token(
            email=regular_user.email, settings=settings, password_hash=regular_user.hashed_password
        )

        response = await client.post(RESET_PASSWORD_URL, json={"token": reset_token, "password": NEW_PASSWORD})

        assert response.status_code == HTTPStatus.OK
        assert not await _is_accepted(client, user_token)

    async def test_token_without_session_dies_with_the_password(
        self, legacy_client: KwikClient, regular_user: User
    ) -> None:
        """Without a session store, a token issued by login stops working once the password changes."""
        token = await _login(legacy_client, regular_user.email, REGULAR_PASSWORD)
        assert await _is_accepted(legacy_client, token)

        response = await legacy_client.put(
            f"{API}/users/me/password",
            headers=_bearer(token),
            json={"old_password": REGULAR_PASSWORD, "new_password": NEW_PASSWORD},
        )

        assert response.status_code == HTTPStatus.OK
        assert not await _is_accepted(legacy_client, token)
        assert await _is_accepted(legacy_client, await _login(legacy_client, regular_user.email, NEW_PASSWORD))


class TestImpersonationTokenLifetime:
    """Without a session store, impersonating and stopping does not renew a token."""

    async def test_impersonate_and_stop_keep_the_original_expiry(
        self, legacy_client: KwikClient, settings: BaseKwikSettings, regular_user: User, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Both derived tokens expire when the token the caller logged in with does."""
        original = await _admin_login(legacy_client, settings)
        original_expiry = decode_token(token=original, settings=settings).exp
        # Tokens minted from here on would expire later if they got a fresh lifetime.
        monkeypatch.setattr(settings, "ACCESS_TOKEN_EXPIRE_MINUTES", settings.ACCESS_TOKEN_EXPIRE_MINUTES * 2)

        started = await legacy_client.post(
            IMPERSONATE_URL, params={"user_id": regular_user.id}, headers=_bearer(original)
        )
        impersonation = started.json()["access_token"]
        ended = await legacy_client.post(STOP_IMPERSONATING_URL, headers=_bearer(impersonation))
        stopped = ended.json()["access_token"]

        assert decode_token(token=impersonation, settings=settings).exp == original_expiry
        assert decode_token(token=stopped, settings=settings).exp == original_expiry
        assert await _is_accepted(legacy_client, stopped)


class TestDeactivatedAccount:
    """Deactivating a user ends the sessions that the user signed in to."""

    async def test_deactivation_ends_the_sessions_for_good(
        self, client: KwikClient, settings: BaseKwikSettings, regular_user: User
    ) -> None:
        """The tokens of before stay refused when the account is active again."""
        admin = _bearer(await _admin_login(client, settings))
        login = await client.post(LOGIN_URL, data={"username": regular_user.email, "password": REGULAR_PASSWORD})
        pair = login.json()
        url = f"{API}/users/{regular_user.id}"

        deactivated = await client.put(url, headers=admin, json={"is_active": False})
        activated = await client.put(url, headers=admin, json={"is_active": True})

        assert [deactivated.status_code, activated.status_code] == [HTTPStatus.OK] * 2
        assert not await _is_accepted(client, pair["access_token"])
        refreshed = await client.post(REFRESH_URL, json={"refresh_token": pair["refresh_token"]})
        assert refreshed.status_code == HTTPStatus.UNAUTHORIZED

    async def test_other_updates_leave_the_sessions_alone(
        self, client: KwikClient, settings: BaseKwikSettings, regular_user: User
    ) -> None:
        """Neither a new name nor an account that is said to be active, as it is, ends a session."""
        admin = _bearer(await _admin_login(client, settings))
        token = await _login(client, regular_user.email, REGULAR_PASSWORD)

        updated = await client.put(
            f"{API}/users/{regular_user.id}", headers=admin, json={"name": "Renamed", "is_active": True}
        )

        assert updated.status_code == HTTPStatus.OK
        assert await _is_accepted(client, token)

    async def test_refresh_ends_the_session_of_an_inactive_account(
        self,
        client: KwikClient,
        settings: BaseKwikSettings,
        session: KwikAsyncSession,
        auth_store: InMemoryAuthSessionStore,
        regular_user: User,
    ) -> None:
        """An account that something else than the route has deactivated gets no new tokens."""
        login = await client.post(LOGIN_URL, data={"username": regular_user.email, "password": REGULAR_PASSWORD})
        pair = login.json()
        user = await session.get_one(User, regular_user.id)
        user.is_active = False
        await session.flush()

        refreshed = await client.post(REFRESH_URL, json={"refresh_token": pair["refresh_token"]})

        assert refreshed.status_code == HTTPStatus.UNAUTHORIZED
        assert refreshed.headers["WWW-Authenticate"] == 'Bearer error="invalid_token"'
        record = await auth_store.get(decode_token(token=pair["access_token"], settings=settings).sid)
        assert record is not None
        assert record.revoked_at is not None


class TestImpersonationEnds:
    """An impersonation lasts as long as the rights that allowed it."""

    @pytest.fixture
    async def impersonation(
        self, client: KwikClient, settings: BaseKwikSettings, regular_user: User
    ) -> tuple[dict[str, str], str, dict]:
        """Return the administrator's headers, the path of the impersonator in their role, and the impersonation."""
        admin_token = await _admin_login(client, settings)
        user_id, role_id, token = await _limited_user(client, admin_token, Permissions.impersonification)
        started = await client.post(IMPERSONATE_URL, params={"user_id": regular_user.id}, headers=_bearer(token))
        assert started.status_code == HTTPStatus.OK
        return _bearer(admin_token), f"{API}/roles/{role_id}/users/{user_id}", started.json()

    async def test_losing_the_permission_ends_it(
        self,
        client: KwikClient,
        settings: BaseKwikSettings,
        auth_store: InMemoryAuthSessionStore,
        impersonation: tuple[dict[str, str], str, dict],
    ) -> None:
        """The next request is refused, and the refresh revokes the session of the impersonation."""
        admin, membership, pair = impersonation
        assert await _is_accepted(client, pair["access_token"])

        removed = await client.delete(membership, headers=admin)

        assert removed.status_code == HTTPStatus.OK
        assert not await _is_accepted(client, pair["access_token"])
        refreshed = await client.post(REFRESH_URL, json={"refresh_token": pair["refresh_token"]})
        assert refreshed.status_code == HTTPStatus.UNAUTHORIZED
        assert refreshed.headers["WWW-Authenticate"] == 'Bearer error="invalid_token"'
        record = await auth_store.get(decode_token(token=pair["access_token"], settings=settings).sid)
        assert record is not None
        assert record.revoked_at is not None

    async def test_deactivated_impersonator_cannot_refresh_it(
        self, client: KwikClient, session: KwikAsyncSession, impersonation: tuple[dict[str, str], str, dict]
    ) -> None:
        """An impersonator who is no longer active gets no new token, whatever permissions their roles grant."""
        _, _, pair = impersonation
        impersonator = await session.scalar(select(User).where(User.email == LIMITED_EMAIL))
        assert impersonator is not None
        impersonator.is_active = False
        await session.flush()

        refreshed = await client.post(REFRESH_URL, json={"refresh_token": pair["refresh_token"]})

        assert refreshed.status_code == HTTPStatus.UNAUTHORIZED

    async def test_impersonator_without_the_permission_may_stop(
        self, client: KwikClient, impersonation: tuple[dict[str, str], str, dict]
    ) -> None:
        """Whoever lost the permission still gets back to their own account."""
        admin, membership, pair = impersonation
        await client.delete(membership, headers=admin)

        stopped = await client.post(STOP_IMPERSONATING_URL, headers=_bearer(pair["access_token"]))

        assert stopped.status_code == HTTPStatus.OK
        back = await client.post(TEST_TOKEN_URL, headers=_bearer(stopped.json()["access_token"]))
        assert back.json()["email"] == LIMITED_EMAIL

    @pytest.mark.parametrize(("guard", "expected"), [(True, HTTPStatus.UNAUTHORIZED), (False, HTTPStatus.OK)])
    async def test_refresh_checks_the_permissions_of_the_target_again(  # noqa: PLR0913
        self,
        client: KwikClient,
        settings: BaseKwikSettings,
        regular_user: User,
        impersonation: tuple[dict[str, str], str, dict],
        monkeypatch: pytest.MonkeyPatch,
        *,
        guard: bool,
        expected: HTTPStatus,
    ) -> None:
        """A target who gained more than the impersonator holds is out of reach, unless the guard is off."""
        admin, _, pair = impersonation
        await _promote(client, admin, regular_user)
        monkeypatch.setattr(settings, "PRIVILEGE_ESCALATION_GUARD", guard)

        requested = await client.post(TEST_TOKEN_URL, headers=_bearer(pair["access_token"]))
        refreshed = await client.post(REFRESH_URL, json={"refresh_token": pair["refresh_token"]})

        assert requested.status_code == expected
        assert refreshed.status_code == expected

    async def test_each_request_checks_the_permissions_of_the_target_again(
        self, legacy_client: KwikClient, settings: BaseKwikSettings, regular_user: User, loguru_messages: list[str]
    ) -> None:
        """Without a store there is no refresh, so the request has to; each refusal is one line in the log."""
        admin_token = await _admin_login(legacy_client, settings)
        impersonator_id, _, token = await _limited_user(legacy_client, admin_token, Permissions.impersonification)
        started = await legacy_client.post(IMPERSONATE_URL, params={"user_id": regular_user.id}, headers=_bearer(token))
        impersonation = _bearer(started.json()["access_token"])
        assert await _is_accepted(legacy_client, started.json()["access_token"])

        await _promote(legacy_client, _bearer(admin_token), regular_user)
        loguru_messages.clear()
        refused = [
            await legacy_client.post(TEST_TOKEN_URL, headers=impersonation),
            await legacy_client.get(f"{API}/roles/", headers=impersonation),
        ]
        stopped = await legacy_client.post(STOP_IMPERSONATING_URL, headers=impersonation)

        assert [response.status_code for response in refused] == [HTTPStatus.UNAUTHORIZED] * len(refused)
        assert [response.json()["detail"] for response in refused] == [IMPERSONATION_ENDED] * len(refused)
        assert len(loguru_messages) == len(refused)
        line = f"refused user {impersonator_id} an action on user {regular_user.id}: missing permissions"
        assert all(line in message for message in loguru_messages)
        assert stopped.status_code == HTTPStatus.OK

    async def test_only_an_impersonation_asks_what_the_accounts_hold(
        self,
        client: KwikClient,
        settings: BaseKwikSettings,
        impersonation: tuple[dict[str, str], str, dict],
        count_statements: Callable[[], int],
    ) -> None:
        """A request with a token of one's own loads the user, and sends no statement more."""
        own = await _admin_login(client, settings)
        statements = []

        for token in (own, impersonation[2]["access_token"]):
            before = count_statements()
            assert await _is_accepted(client, token)
            statements.append(count_statements() - before)

        assert statements == [OWN_TOKEN_STATEMENTS, IMPERSONATION_STATEMENTS]

    async def test_refresh_of_an_own_session_reads_the_account_alone(
        self, client: KwikClient, settings: BaseKwikSettings, count_statements: Callable[[], int]
    ) -> None:
        """Only the refresh of an impersonation asks the database who may do what as well."""
        login = await client.post(
            LOGIN_URL, data={"username": settings.FIRST_SUPERUSER, "password": settings.FIRST_SUPERUSER_PASSWORD}
        )
        before = count_statements()

        refreshed = await client.post(REFRESH_URL, json={"refresh_token": login.json()["refresh_token"]})

        assert refreshed.status_code == HTTPStatus.OK
        assert count_statements() == before + OWN_TOKEN_STATEMENTS


class TestPrivilegeEscalationGuard:
    """A permission that acts on accounts does not reach accounts with more permissions."""

    async def test_impersonation_stops_at_more_privileged_accounts(
        self, client: KwikClient, settings: BaseKwikSettings, admin_user: User, regular_user: User
    ) -> None:
        """An impersonator may become a user with fewer permissions, not the administrator."""
        _, _, token = await _limited_user(client, await _admin_login(client, settings), Permissions.impersonification)

        up = await client.post(IMPERSONATE_URL, params={"user_id": admin_user.id}, headers=_bearer(token))
        down = await client.post(IMPERSONATE_URL, params={"user_id": regular_user.id}, headers=_bearer(token))

        assert up.status_code == HTTPStatus.FORBIDDEN
        assert down.status_code == HTTPStatus.OK

    async def test_guard_can_be_switched_off(
        self, client: KwikClient, settings: BaseKwikSettings, admin_user: User, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """With PRIVILEGE_ESCALATION_GUARD off the 1.16 behaviour is back."""
        _, _, token = await _limited_user(client, await _admin_login(client, settings), Permissions.impersonification)
        monkeypatch.setattr(settings, "PRIVILEGE_ESCALATION_GUARD", False)

        response = await client.post(IMPERSONATE_URL, params={"user_id": admin_user.id}, headers=_bearer(token))

        assert response.status_code == HTTPStatus.OK

    async def test_password_reset_and_update_stop_at_more_privileged_accounts(
        self, client: KwikClient, settings: BaseKwikSettings, admin_user: User, regular_user: User
    ) -> None:
        """Neither resetting the password nor changing the email of the administrator is allowed."""
        _, _, token = await _limited_user(
            client, await _admin_login(client, settings), Permissions.password_reset, Permissions.user_update
        )
        headers = _bearer(token)

        reset = await client.put(
            f"{API}/users/{admin_user.id}/reset-password", headers=headers, json={"new_password": NEW_PASSWORD}
        )
        update = await client.put(f"{API}/users/{admin_user.id}", headers=headers, json={"email": "taken@example.com"})
        allowed = await client.put(f"{API}/users/{regular_user.id}", headers=headers, json={"name": "Renamed"})

        assert reset.status_code == HTTPStatus.FORBIDDEN
        assert update.status_code == HTTPStatus.FORBIDDEN
        assert allowed.status_code == HTTPStatus.OK

    async def test_role_assignment_stops_at_roles_beyond_the_caller(
        self, client: KwikClient, settings: BaseKwikSettings
    ) -> None:
        """A user who may put users in roles cannot put themselves in the administrator role."""
        admin_token = await _admin_login(client, settings)
        user_id, own_role_id, token = await _limited_user(
            client, admin_token, Permissions.role_update, Permissions.user_update
        )
        found = await client.get(
            f"{API}/roles/", headers=_bearer(admin_token), params={"filter_key": "name", "value": "admin"}
        )
        admin_role = found.json()["data"][0]

        up = await client.post(
            f"{API}/roles/{admin_role['id']}/users", headers=_bearer(token), json={"user_id": user_id}
        )
        same = await client.post(f"{API}/roles/{own_role_id}/users", headers=_bearer(token), json={"user_id": user_id})

        assert up.status_code == HTTPStatus.FORBIDDEN
        assert same.status_code == HTTPStatus.OK

    async def test_activating_a_role_beyond_the_caller_is_refused(
        self, client: KwikClient, settings: BaseKwikSettings
    ) -> None:
        """A dormant role that grants more than the caller holds cannot be switched on by them."""
        admin = _bearer(await _admin_login(client, settings))
        _, _, token = await _limited_user(client, admin["Authorization"].split()[1], Permissions.role_update)
        created = await client.post(f"{API}/roles/", headers=admin, json={"name": "dormant_role", "is_active": False})
        dormant = created.json()
        found = await client.get(
            f"{API}/permissions/", headers=admin, params={"filter_key": "name", "value": Permissions.user_delete.value}
        )
        permission = found.json()["data"][0]
        await client.post(
            f"{API}/roles/{dormant['id']}/permissions", headers=admin, json={"permission_id": permission["id"]}
        )

        response = await client.put(f"{API}/roles/{dormant['id']}", headers=_bearer(token), json={"is_active": True})

        assert response.status_code == HTTPStatus.FORBIDDEN


class TestSelfUpdate:
    """``PUT /users/me`` changes the profile, not the account's status or, unverified, its login."""

    async def test_is_active_is_not_a_profile_field(self, client: KwikClient, regular_user: User) -> None:
        """A user cannot deactivate (or reactivate) their own account."""
        token = await _login(client, regular_user.email, REGULAR_PASSWORD)

        response = await client.put(
            f"{API}/users/me", headers=_bearer(token), json={"name": "Same", "is_active": False}
        )

        assert response.status_code == HTTPStatus.OK
        assert response.json()["is_active"] is True

    async def test_email_change_needs_the_current_password(self, client: KwikClient, regular_user: User) -> None:
        """A new email is refused without the current password and accepted with it."""
        headers = _bearer(await _login(client, regular_user.email, REGULAR_PASSWORD))
        new_email = "moved@example.com"

        missing = await client.put(f"{API}/users/me", headers=headers, json={"email": new_email})
        wrong = await client.put(
            f"{API}/users/me", headers=headers, json={"email": new_email, "current_password": NEW_PASSWORD}
        )
        right = await client.put(
            f"{API}/users/me", headers=headers, json={"email": new_email, "current_password": REGULAR_PASSWORD}
        )

        assert missing.status_code == HTTPStatus.FORBIDDEN
        assert wrong.status_code == HTTPStatus.FORBIDDEN
        assert right.status_code == HTTPStatus.OK
        assert right.json()["email"] == new_email

    async def test_unchanged_email_needs_no_password(self, client: KwikClient, regular_user: User) -> None:
        """A client that sends the whole profile form back is not asked for the password."""
        headers = _bearer(await _login(client, regular_user.email, REGULAR_PASSWORD))

        response = await client.put(
            f"{API}/users/me", headers=headers, json={"name": "Same", "email": regular_user.email}
        )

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
    async def test_out_of_range_pagination_is_rejected(
        self, client: KwikClient, settings: BaseKwikSettings, params: dict[str, int]
    ) -> None:
        """A skip or limit PostgreSQL would refuse is a validation error, not a database error."""
        response = await client.get(
            f"{API}/users/", headers=_bearer(await _admin_login(client, settings)), params=params
        )

        assert response.status_code == HTTPStatus.UNPROCESSABLE_ENTITY

    async def test_limit_is_capped(self, client: KwikClient, settings: BaseKwikSettings) -> None:
        """The largest accepted limit is PAGINATION_MAX_LIMIT."""
        headers = _bearer(await _admin_login(client, settings))

        at_cap = await client.get(f"{API}/users/", headers=headers, params={"limit": settings.PAGINATION_MAX_LIMIT})
        over_cap = await client.get(
            f"{API}/users/", headers=headers, params={"limit": settings.PAGINATION_MAX_LIMIT + 1}
        )

        assert at_cap.status_code == HTTPStatus.OK
        assert over_cap.status_code == HTTPStatus.UNPROCESSABLE_ENTITY

    async def test_limit_is_capped_at_the_configured_maximum(
        self, client: KwikClient, settings: BaseKwikSettings, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A PAGINATION_MAX_LIMIT that is not the default takes its place."""
        assert settings.PAGINATION_MAX_LIMIT != SMALL_MAX_LIMIT
        monkeypatch.setattr(settings, "PAGINATION_MAX_LIMIT", SMALL_MAX_LIMIT)
        headers = _bearer(await _admin_login(client, settings))

        at_cap = await client.get(f"{API}/users/", headers=headers, params={"limit": SMALL_MAX_LIMIT})
        over_cap = await client.get(f"{API}/users/", headers=headers, params={"limit": SMALL_MAX_LIMIT + 1})

        assert at_cap.status_code == HTTPStatus.OK
        assert over_cap.status_code == HTTPStatus.UNPROCESSABLE_ENTITY

    @pytest.mark.parametrize("reserved", ["skip", "limit", "sort", "search", "context", "self"])
    async def test_filter_key_cannot_shadow_a_list_parameter(
        self, client: KwikClient, settings: BaseKwikSettings, reserved: str
    ) -> None:
        """A filter named after another list parameter is refused instead of replacing it."""
        response = await client.get(
            f"{API}/users/",
            headers=_bearer(await _admin_login(client, settings)),
            params={"filter_key": reserved, "value": "1"},
        )

        assert response.status_code == HTTPStatus.BAD_REQUEST
        assert response.json() == {"detail": f"Invalid filter field '{reserved}'"}


class TestDocsExposure:
    """The API documentation is served only where EXPOSE_DOCS allows."""

    @pytest.mark.parametrize(("expose", "expected"), [(True, HTTPStatus.OK), (False, HTTPStatus.NOT_FOUND)])
    async def test_docs_follow_the_setting(
        self, settings: BaseKwikSettings, *, expose: bool, expected: HTTPStatus
    ) -> None:
        """Swagger UI and the OpenAPI document appear and disappear together."""
        app_settings = BaseKwikSettings.model_validate({**settings.model_dump(), "EXPOSE_DOCS": expose})
        async with KwikClient(Kwik(settings=app_settings, api_router=api_router).app) as docs_client:
            docs = await docs_client.get("/docs")
            document = await docs_client.get(f"{API}/openapi.json")

        assert docs.status_code == expected
        assert document.status_code == expected


class TestCorsOrigins:
    """Configured origins match the Origin header a browser sends."""

    async def test_configured_origin_passes_preflight(self, settings: BaseKwikSettings) -> None:
        """An origin without a trailing slash is allowed; another one is not."""
        app_settings = BaseKwikSettings.model_validate(
            {**settings.model_dump(), "BACKEND_CORS_ORIGINS": f"{ALLOWED_ORIGIN}, {OTHER_ORIGIN}"}
        )
        preflight = {"Access-Control-Request-Method": "POST"}

        async with KwikClient(Kwik(settings=app_settings, api_router=api_router).app) as cors_client:
            allowed = await cors_client.options(LOGIN_URL, headers={"Origin": ALLOWED_ORIGIN, **preflight})
            refused = await cors_client.options(LOGIN_URL, headers={"Origin": "https://evil.example.com", **preflight})

        assert allowed.status_code == HTTPStatus.OK
        assert allowed.headers["access-control-allow-origin"] == ALLOWED_ORIGIN
        assert refused.status_code == HTTPStatus.BAD_REQUEST

    @pytest.mark.parametrize(
        ("setting", "asked", "expected"),
        [
            ({}, {"Method": "DELETE", "Headers": "x-anything"}, HTTPStatus.OK),
            ({"BACKEND_CORS_ALLOW_METHODS": "GET, POST"}, {"Method": "DELETE"}, HTTPStatus.BAD_REQUEST),
            ({"BACKEND_CORS_ALLOW_METHODS": "GET, POST"}, {"Method": "POST"}, HTTPStatus.OK),
            ({"BACKEND_CORS_ALLOW_METHODS": "get, post"}, {"Method": "POST"}, HTTPStatus.OK),
            (
                {"BACKEND_CORS_ALLOW_HEADERS": ["authorization"]},
                {"Method": "GET", "Headers": "x-anything"},
                HTTPStatus.BAD_REQUEST,
            ),
            (
                {"BACKEND_CORS_ALLOW_HEADERS": ["authorization"]},
                {"Method": "GET", "Headers": "authorization"},
                HTTPStatus.OK,
            ),
        ],
    )
    async def test_what_a_page_of_another_origin_may_send(
        self, settings: BaseKwikSettings, setting: dict[str, object], asked: dict[str, str], expected: HTTPStatus
    ) -> None:
        """Everything, unless the settings name the methods and headers."""
        app_settings = BaseKwikSettings.model_validate(
            {**settings.model_dump(), "BACKEND_CORS_ORIGINS": ALLOWED_ORIGIN, **setting}
        )
        headers = {f"Access-Control-Request-{name}": value for name, value in asked.items()}

        async with KwikClient(Kwik(settings=app_settings, api_router=api_router).app) as cors_client:
            answer = await cors_client.options(LOGIN_URL, headers={"Origin": ALLOWED_ORIGIN, **headers})

        assert answer.status_code == expected

    @pytest.mark.parametrize(
        ("setting", "exposed"),
        [
            ({}, {"content-disposition", "retry-after", "www-authenticate"}),
            ({"BACKEND_CORS_EXPOSE_HEADERS": '["x-total"]'}, {"x-total"}),
        ],
    )
    async def test_what_a_page_of_another_origin_may_read(
        self, settings: BaseKwikSettings, setting: dict[str, object], exposed: set[str]
    ) -> None:
        """The headers that kwik itself sends, unless the settings name others."""
        app_settings = BaseKwikSettings.model_validate(
            {**settings.model_dump(), "BACKEND_CORS_ORIGINS": ALLOWED_ORIGIN, **setting}
        )

        async with KwikClient(Kwik(settings=app_settings, api_router=api_router).app) as cors_client:
            answer = await cors_client.get("/nowhere", headers={"Origin": ALLOWED_ORIGIN})

        assert set(answer.headers["access-control-expose-headers"].split(", ")) == exposed

    @pytest.mark.parametrize("value", [f"{ALLOWED_ORIGIN},{OTHER_ORIGIN}", f'["{ALLOWED_ORIGIN}", "{OTHER_ORIGIN}"]'])
    def test_origins_load_from_the_environment(self, monkeypatch: pytest.MonkeyPatch, value: str) -> None:
        """Both the comma-separated and the JSON form of KWIK_BACKEND_CORS_ORIGINS load."""
        monkeypatch.setenv("KWIK_BACKEND_CORS_ORIGINS", value)

        origins = [str(origin).rstrip("/") for origin in BaseKwikSettings().BACKEND_CORS_ORIGINS]

        assert origins == [ALLOWED_ORIGIN, OTHER_ORIGIN]
