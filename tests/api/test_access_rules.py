"""
API tests for what somebody with a few rights may change about who may do what.

Covers the names of permissions and roles, taking rights away from others, and the accounts that the privilege
escalation guard protects.
"""

from __future__ import annotations

from http import HTTPStatus
from typing import TYPE_CHECKING

import pytest

from kwik.core.enum import Permissions
from kwik.crud import crud_permissions, crud_roles

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable

    from kwik.crud import UserCtx
    from kwik.models import Permission, Role, User
    from kwik.settings import BaseKwikSettings
    from kwik.testing import IdentityAwareTestClient
    from kwik.testing.fixtures.factories import PermissionFactory, RoleFactory, UserFactory

    type HolderFactory = Callable[..., Awaitable[User]]

API = "/api/v1"
NEW_NAME = "kwik-test-new-name"
FREE_PERMISSION = "kwik-test-free-permission"
STRONG_PERMISSION = "kwik-test-strong-permission"
STRONG_ROLE = "kwik-test-strong-role"
OTHER_ROLE = "kwik-test-other-role"
NEW_PASSWORD = "a-brand-new-password"
DUPLICATED = {"detail": "Entity already exists"}


async def _built_in(permission: Permissions, context: UserCtx) -> Permission:
    """Return the row of a built-in permission."""
    found = await crud_permissions.get_by_name(name=permission, context=context)
    assert found is not None
    return found


@pytest.fixture
def holder_of(user_factory: UserFactory, role_factory: RoleFactory, admin_context: UserCtx) -> HolderFactory:
    """Return an async factory of users whose only role grants the given built-in permissions."""

    async def make(*permissions: Permissions) -> User:
        user = await user_factory(name="holder")
        role = await role_factory(name="holder-role")
        for permission in permissions:
            row = await _built_in(permission, admin_context)
            await crud_roles.assign_permission(role=role, permission=row, context=admin_context)
        await crud_roles.assign_user(role=role, user=user, context=admin_context)
        return user

    return make


@pytest.fixture
async def strong_role(role_factory: RoleFactory) -> Role:
    """Return a role that grants a permission which nobody else holds, the administrator included."""
    return await role_factory(name=STRONG_ROLE, permissions=[STRONG_PERMISSION])


@pytest.fixture
async def strong_user(user_factory: UserFactory, strong_role: Role, admin_context: UserCtx) -> User:
    """Return a user in `strong_role`."""
    user = await user_factory(name="strong")
    await crud_roles.assign_user(role=strong_role, user=user, context=admin_context)
    return user


class TestPermissionNames:
    """Permissions are checked by name, so a new name is a matter of access control."""

    async def test_new_name_needs_the_right_to_administer_access_control(
        self, identity_aware_client: IdentityAwareTestClient, holder_of: HolderFactory, admin_context: UserCtx
    ) -> None:
        """With `permission_update` alone the name stays as it is, and the request that keeps it succeeds."""
        holder = await holder_of(Permissions.permission_update, Permissions.permission_read)
        own = await _built_in(Permissions.permission_read, admin_context)
        url = f"{API}/permissions/{own.id}"

        renamed = await identity_aware_client.put_as(holder, url, json={"name": NEW_NAME})
        kept = await identity_aware_client.put_as(holder, url, json={"name": Permissions.permission_read})

        assert renamed.status_code == HTTPStatus.FORBIDDEN
        assert kept.status_code == HTTPStatus.OK
        assert kept.json() == {"id": own.id, "name": Permissions.permission_read}

    async def test_access_administrator_may_rename(
        self,
        identity_aware_client: IdentityAwareTestClient,
        holder_of: HolderFactory,
        permission_factory: PermissionFactory,
    ) -> None:
        """`role_update` with `permission_update` is enough, whether the caller holds the permission or not."""
        holder = await holder_of(Permissions.permission_update, Permissions.role_update)
        permission = await permission_factory(name=FREE_PERMISSION)

        response = await identity_aware_client.put_as(
            holder, f"{API}/permissions/{permission.id}", json={"name": NEW_NAME}
        )

        assert response.status_code == HTTPStatus.OK
        assert response.json()["name"] == NEW_NAME

    async def test_guard_switched_off_leaves_the_name_to_permission_update(
        self,
        identity_aware_client: IdentityAwareTestClient,
        holder_of: HolderFactory,
        permission_factory: PermissionFactory,
        settings: BaseKwikSettings,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """With PRIVILEGE_ESCALATION_GUARD off, `permission_update` is enough for a new name."""
        holder = await holder_of(Permissions.permission_update)
        permission = await permission_factory(name=FREE_PERMISSION)
        monkeypatch.setattr(settings, "PRIVILEGE_ESCALATION_GUARD", False)

        response = await identity_aware_client.put_as(
            holder, f"{API}/permissions/{permission.id}", json={"name": NEW_NAME}
        )

        assert response.status_code == HTTPStatus.OK

    @pytest.mark.parametrize("guard", [True, False])
    async def test_name_of_another_permission_is_refused(  # noqa: PLR0913
        self,
        identity_aware_client: IdentityAwareTestClient,
        admin_user: User,
        permission_factory: PermissionFactory,
        settings: BaseKwikSettings,
        monkeypatch: pytest.MonkeyPatch,
        *,
        guard: bool,
    ) -> None:
        """A name that is taken gets the answer of a creation, with the guard on and off."""
        monkeypatch.setattr(settings, "PRIVILEGE_ESCALATION_GUARD", guard)
        permission = await permission_factory(name=FREE_PERMISSION)
        taken = {"name": Permissions.role_update}

        created = await identity_aware_client.post_as(admin_user, f"{API}/permissions/", json=taken)
        renamed = await identity_aware_client.put_as(admin_user, f"{API}/permissions/{permission.id}", json=taken)

        assert created.status_code == renamed.status_code == HTTPStatus.CONFLICT
        assert renamed.json() == created.json() == DUPLICATED


class TestRoleNames:
    """Applications may check roles by name, so the name of a role is kept from those that its permissions exceed."""

    async def test_name_of_a_role_beyond_the_caller_stays(
        self,
        identity_aware_client: IdentityAwareTestClient,
        holder_of: HolderFactory,
        strong_role: Role,
        role_factory: RoleFactory,
    ) -> None:
        """`role_update` renames a role whose permissions the caller holds, and no other."""
        holder = await holder_of(Permissions.role_update)
        plain = await role_factory(name=OTHER_ROLE)

        beyond = await identity_aware_client.put_as(holder, f"{API}/roles/{strong_role.id}", json={"name": NEW_NAME})
        same = await identity_aware_client.put_as(holder, f"{API}/roles/{strong_role.id}", json={"name": STRONG_ROLE})
        within = await identity_aware_client.put_as(holder, f"{API}/roles/{plain.id}", json={"name": NEW_NAME})

        assert beyond.status_code == HTTPStatus.FORBIDDEN
        assert same.status_code == HTTPStatus.OK
        assert within.status_code == HTTPStatus.OK

    async def test_access_administrator_may_rename_any_role(
        self, identity_aware_client: IdentityAwareTestClient, admin_user: User, strong_role: Role
    ) -> None:
        """Whoever may give a role its permissions may name it, without holding them."""
        response = await identity_aware_client.put_as(
            admin_user, f"{API}/roles/{strong_role.id}", json={"name": NEW_NAME}
        )

        assert response.status_code == HTTPStatus.OK

    async def test_name_of_another_role_is_refused(
        self, identity_aware_client: IdentityAwareTestClient, admin_user: User, strong_role: Role
    ) -> None:
        """A name that is taken gets the answer of a creation."""
        taken = {"name": OTHER_ROLE}
        created = await identity_aware_client.post_as(admin_user, f"{API}/roles/", json={**taken, "is_active": True})
        assert created.status_code == HTTPStatus.OK

        response = await identity_aware_client.put_as(admin_user, f"{API}/roles/{strong_role.id}", json=taken)

        assert response.status_code == HTTPStatus.CONFLICT
        assert response.json() == DUPLICATED


class TestTakingRightsAway:
    """Rights that the caller lacks are not theirs to take from others: they protect the accounts that hold them."""

    @pytest.fixture
    async def paths(self, strong_role: Role, strong_user: User, admin_context: UserCtx) -> dict[str, str]:
        """Return the path of each route that takes rights away, for `strong_user` and `strong_role`."""
        permission = await crud_permissions.get_by_name(name=STRONG_PERMISSION, context=admin_context)
        assert permission is not None
        return {
            "permission": f"{API}/permissions/{permission.id}",
            "roles of permission": f"{API}/permissions/{permission.id}/roles",
            "permissions of role": f"{API}/roles/{strong_role.id}/permissions",
            "users of role": f"{API}/roles/{strong_role.id}/users",
            "user of role": f"{API}/roles/{strong_role.id}/users/{strong_user.id}",
        }

    ROUTES = (
        ("permission", (Permissions.permission_delete,)),
        ("roles of permission", (Permissions.permission_delete,)),
        ("permissions of role", (Permissions.role_delete, Permissions.permission_delete)),
        ("users of role", (Permissions.role_delete, Permissions.user_delete)),
        ("user of role", (Permissions.role_update, Permissions.user_update)),
    )

    @pytest.mark.parametrize(("route", "rights"), ROUTES)
    async def test_rights_beyond_the_caller_stay(  # noqa: PLR0913
        self,
        identity_aware_client: IdentityAwareTestClient,
        holder_of: HolderFactory,
        paths: dict[str, str],
        settings: BaseKwikSettings,
        monkeypatch: pytest.MonkeyPatch,
        *,
        route: str,
        rights: tuple[Permissions, ...],
    ) -> None:
        """The permissions of the route are not enough, unless the guard is off."""
        holder = await holder_of(*rights)

        guarded = await identity_aware_client.delete_as(holder, paths[route])
        monkeypatch.setattr(settings, "PRIVILEGE_ESCALATION_GUARD", False)
        unguarded = await identity_aware_client.delete_as(holder, paths[route])

        assert guarded.status_code == HTTPStatus.FORBIDDEN
        assert unguarded.status_code == HTTPStatus.OK

    @pytest.mark.parametrize("route", [route for route, _ in ROUTES])
    async def test_access_administrator_may_take_any_right_away(
        self, identity_aware_client: IdentityAwareTestClient, admin_user: User, paths: dict[str, str], route: str
    ) -> None:
        """Whoever may give a permission to a role may take it away, without holding it."""
        response = await identity_aware_client.delete_as(admin_user, paths[route])

        assert response.status_code == HTTPStatus.OK

    async def test_permission_that_no_role_has_may_be_deleted(
        self,
        identity_aware_client: IdentityAwareTestClient,
        holder_of: HolderFactory,
        permission_factory: PermissionFactory,
    ) -> None:
        """`permission_delete` is enough for a permission that nobody can hold."""
        holder = await holder_of(Permissions.permission_delete)
        permission = await permission_factory(name=FREE_PERMISSION)

        response = await identity_aware_client.delete_as(holder, f"{API}/permissions/{permission.id}")

        assert response.status_code == HTTPStatus.OK

    async def test_users_may_leave_a_role(
        self,
        identity_aware_client: IdentityAwareTestClient,
        holder_of: HolderFactory,
        role_factory: RoleFactory,
        admin_context: UserCtx,
    ) -> None:
        """Acting on oneself is allowed, also for a role that is not active and so grants the caller nothing."""
        holder = await holder_of(Permissions.role_update, Permissions.user_update)
        dormant = await role_factory(name=OTHER_ROLE, is_active=False, permissions=[STRONG_PERMISSION])
        await crud_roles.assign_user(role=dormant, user=holder, context=admin_context)

        response = await identity_aware_client.delete_as(holder, f"{API}/roles/{dormant.id}/users/{holder.id}")

        assert response.status_code == HTTPStatus.OK


class TestProtectedAccounts:
    """What an account would hold again counts for its protection."""

    async def test_permissions_of_inactive_roles_protect_an_account(
        self,
        identity_aware_client: IdentityAwareTestClient,
        holder_of: HolderFactory,
        strong_role: Role,
        strong_user: User,
        admin_user: User,
    ) -> None:
        """Deactivating a role does not open the accounts in it to those whom it exceeds."""
        holder = await holder_of(Permissions.password_reset, Permissions.user_update, Permissions.impersonification)
        deactivated = await identity_aware_client.put_as(
            admin_user, f"{API}/roles/{strong_role.id}", json={"is_active": False}
        )
        assert deactivated.status_code == HTTPStatus.OK

        responses = [
            await identity_aware_client.put_as(
                holder, f"{API}/users/{strong_user.id}/reset-password", json={"new_password": NEW_PASSWORD}
            ),
            await identity_aware_client.put_as(holder, f"{API}/users/{strong_user.id}", json={"name": "Renamed"}),
            await identity_aware_client.post_as(holder, f"{API}/login/impersonate", params={"user_id": strong_user.id}),
        ]

        assert [response.status_code for response in responses] == [HTTPStatus.FORBIDDEN] * len(responses)
