"""
Who holds more than whom: the questions behind kwik's rules on access, asked through a CRUD context.

The dependencies and the auth service both ask them, so they live in a module of their own. Permissions are read
through the ``crud_users`` instance, so a class that replaces its methods is honoured.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Final

from sqlalchemy import select

from kwik.core.enum import Permissions
from kwik.crud import crud_users
from kwik.models import Permission, Role, RolePermission, UserRole

if TYPE_CHECKING:
    from collections.abc import Iterable

    from kwik.crud import MaybeUserCtx
    from kwik.models import User
    from kwik.settings import BaseKwikSettings

__all__ = [
    "ACCESS_ADMINISTRATION",
    "administers_access",
    "impersonation_may_go_on",
    "may_impersonate",
    "reaches_beyond",
]

# Together the right to administer access control: with both, a caller can give a role any permission.
ACCESS_ADMINISTRATION: Final = (Permissions.role_update, Permissions.permission_update)


async def administers_access(user: User, context: MaybeUserCtx) -> bool:
    """Return whether `user` holds the right to administer access control."""
    return await crud_users.has_permissions(user=user, permissions=ACCESS_ADMINISTRATION, context=context)


async def may_impersonate(user: User, context: MaybeUserCtx) -> bool:
    """Return whether `user` holds the permission to impersonate."""
    return await crud_users.has_permissions(user=user, permissions=(Permissions.impersonification,), context=context)


async def _protecting_permissions(user: User, context: MaybeUserCtx) -> set[str]:
    """
    Return the names of the permissions that protect the account of `user`.

    They are those that the user holds and those of the inactive roles assigned to them: whoever took the account over
    would hold these as well once somebody activates the role.
    """
    held = {permission.name for permission in await crud_users.get_permissions(user=user, context=context)}
    dormant = (
        select(Permission.name)
        .join(RolePermission, RolePermission.permission_id == Permission.id)
        .join(UserRole, UserRole.role_id == RolePermission.role_id)
        .join(Role, Role.id == UserRole.role_id)
        .where(UserRole.user_id == user.id, Role.is_active.is_(False))
    )
    return held | set(await context.session.scalars(dormant))


async def reaches_beyond(
    *, actor: User, context: MaybeUserCtx, target: User | None = None, permissions: Iterable[str] = ()
) -> bool:
    """
    Return whether `actor` lacks one of `permissions`, or one that protects the account of `target`.

    Acting on oneself reaches no further than one's own permissions.
    """
    needed = set(permissions)
    if target is not None and target.id != actor.id:
        needed |= await _protecting_permissions(target, context)
    return not await crud_users.has_permissions(user=actor, permissions=sorted(needed), context=context)


async def impersonation_may_go_on(
    *, impersonator_user_id: int, user_id: int, settings: BaseKwikSettings, context: MaybeUserCtx
) -> bool:
    """
    Return whether what allowed an impersonation still holds.

    Both accounts exist, the impersonator is active and holds the permission to impersonate, and with the privilege
    escalation guard on, no permission protects the target that the impersonator lacks.
    """
    impersonator = await crud_users.get(entity_id=impersonator_user_id, context=context)
    target = await crud_users.get(entity_id=user_id, context=context)
    if impersonator is None or target is None or not impersonator.is_active:
        return False
    if not await may_impersonate(impersonator, context):
        return False
    return not settings.PRIVILEGE_ESCALATION_GUARD or not await reaches_beyond(
        actor=impersonator, target=target, context=context
    )
