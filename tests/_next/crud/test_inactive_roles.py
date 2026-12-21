"""A deactivated role is held by no one."""

from __future__ import annotations

from typing import TYPE_CHECKING

from kwik._next.crud import crud_permissions, crud_roles, crud_users
from kwik._next.testing.seed import load_user
from kwik.schemas import PermissionDefinition, RoleDefinition

if TYPE_CHECKING:
    from kwik._next.crud import UserCtx
    from kwik._next.testing.fixtures.factories import UserFactory
    from kwik.models import Permission, Role, User

PERMISSION_NAME = "inactive_role_probe"
INACTIVE_ROLE = "probe-inactive"
ACTIVE_ROLE = "probe-active"


async def _permission(admin_context: UserCtx) -> Permission:
    """Create the probe permission."""
    return await crud_permissions.create(obj_in=PermissionDefinition(name=PERMISSION_NAME), context=admin_context)


async def _grant(
    admin_context: UserCtx, user: User, *, active: bool, role_name: str, permission: Permission
) -> tuple[Role, User]:
    """Give ``user`` a role carrying ``permission``, active or not; return the role and the user loaded again."""
    role = await crud_roles.create(obj_in=RoleDefinition(name=role_name, is_active=active), context=admin_context)
    await crud_roles.assign_permission(role=role, permission=permission, context=admin_context)
    await crud_roles.assign_user(role=role, user=user, context=admin_context)
    return role, await load_user(admin_context.session, user.id)


class TestInactiveRoles:
    """Every role and permission read counts active roles only."""

    async def test_inactive_role_grants_nothing(self, admin_context: UserCtx, user_factory: UserFactory) -> None:
        """A user whose only role is inactive holds neither the role nor its permissions."""
        user = await user_factory(email="inactive-only@example.com")
        permission = await _permission(admin_context)
        role, user = await _grant(admin_context, user, active=False, role_name=INACTIVE_ROLE, permission=permission)

        assert (
            await crud_users.has_permissions(user=user, permissions=[PERMISSION_NAME], context=admin_context) is False
        )
        assert await crud_users.has_roles(user=user, roles=[role.name], context=admin_context) is False
        assert role not in await crud_users.get_roles(user=user, context=admin_context)
        assert permission not in await crud_users.get_permissions(user=user, context=admin_context)
        assert permission not in user.permissions

    async def test_inactive_role_still_listed_as_assignment(
        self, admin_context: UserCtx, user_factory: UserFactory
    ) -> None:
        """``User.roles`` stays the raw assignment list, so admin screens can show and remove it."""
        user = await user_factory(email="inactive-assigned@example.com")
        permission = await _permission(admin_context)
        role, user = await _grant(admin_context, user, active=False, role_name=INACTIVE_ROLE, permission=permission)

        assert role in user.roles

    async def test_detached_fallback_ignores_inactive_role(
        self, admin_context: UserCtx, user_factory: UserFactory
    ) -> None:
        """The check on a detached user, through the context's session, filters inactive roles too."""
        user = await user_factory(email="inactive-detached@example.com")
        permission = await _permission(admin_context)
        _, user = await _grant(admin_context, user, active=False, role_name=INACTIVE_ROLE, permission=permission)
        admin_context.session.expunge(user)

        assert (
            await crud_users.has_permissions(user=user, permissions=[PERMISSION_NAME], context=admin_context) is False
        )

    async def test_permission_via_active_and_inactive_role_kept(
        self, admin_context: UserCtx, user_factory: UserFactory
    ) -> None:
        """A permission also granted by an active role is still held."""
        user = await user_factory(email="inactive-and-active@example.com")
        permission = await _permission(admin_context)
        _, user = await _grant(admin_context, user, active=False, role_name=INACTIVE_ROLE, permission=permission)
        _, user = await _grant(admin_context, user, active=True, role_name=ACTIVE_ROLE, permission=permission)

        assert await crud_users.has_permissions(user=user, permissions=[PERMISSION_NAME], context=admin_context) is True
        assert permission in await crud_users.get_permissions(user=user, context=admin_context)

    async def test_reactivation_restores(self, admin_context: UserCtx, user_factory: UserFactory) -> None:
        """Reactivating the role gives its holders their permissions back."""
        user = await user_factory(email="inactive-reactivated@example.com")
        permission = await _permission(admin_context)
        role, user = await _grant(admin_context, user, active=False, role_name=INACTIVE_ROLE, permission=permission)
        role.is_active = True
        await admin_context.session.flush()

        assert await crud_users.has_permissions(user=user, permissions=[PERMISSION_NAME], context=admin_context) is True
        assert role in await crud_users.get_roles(user=user, context=admin_context)
