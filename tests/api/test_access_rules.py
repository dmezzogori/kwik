"""API tests for what somebody with a few rights may change about who may do what."""

from __future__ import annotations

from http import HTTPStatus
from typing import TYPE_CHECKING

import pytest

from kwik.core.enum import Permissions
from kwik.crud import crud_permissions, crud_roles

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable

    from kwik.crud import UserCtx
    from kwik.models import Permission, User
    from kwik.settings import BaseKwikSettings
    from kwik.testing import IdentityAwareTestClient
    from kwik.testing.fixtures.factories import PermissionFactory, RoleFactory, UserFactory

    type HolderFactory = Callable[..., Awaitable[User]]

API = "/api/v1"
NEW_NAME = "kwik-test-new-name"
FREE_PERMISSION = "kwik-test-free-permission"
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
