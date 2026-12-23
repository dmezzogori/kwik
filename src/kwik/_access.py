"""
Who holds more than whom: the questions behind kwik's rules on access, asked through a CRUD context.

The dependencies and the auth service both ask them, so they live in a module of their own. Permissions are read
through the ``crud_users`` instance, so a class that replaces its methods is honoured.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Final

from sqlalchemy import String, cast, literal_column, select

from kwik.core.enum import Permissions
from kwik.crud import crud_users
from kwik.exceptions import AccessDeniedError
from kwik.logging import logger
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
    "refuse_beyond",
]

# Together the right to administer access control: with both, a caller can give a role any permission.
ACCESS_ADMINISTRATION: Final = (Permissions.role_update, Permissions.permission_update)

# What the guard answers when it refuses.
BEYOND_CALLER: Final = "The action reaches beyond your own permissions"
BEYOND_USER: Final = "The user holds permissions that you lack"
INACTIVE_ROLE: Final = "An inactive role of the user grants permissions that you lack"

# The transaction that wrote the row last: PostgreSQL gives the row another one with each update.
_ROLE_VERSION = cast(literal_column(f"{Role.__tablename__}.xmin"), String).label("version")


async def administers_access(user: User, context: MaybeUserCtx) -> bool:
    """Return whether `user` holds the right to administer access control."""
    return await crud_users.has_permissions(user=user, permissions=ACCESS_ADMINISTRATION, context=context)


async def may_impersonate(user: User, context: MaybeUserCtx) -> bool:
    """Return whether `user` holds the permission to impersonate."""
    return await crud_users.has_permissions(user=user, permissions=(Permissions.impersonification,), context=context)


async def _protecting_permissions(user: User, context: MaybeUserCtx) -> tuple[set[str], set[str]]:
    """
    Return the names of the permissions that protect the account of `user`: those held, and those of inactive roles.

    A user holds what ``crud_users.get_permissions`` says. What only an inactive role of theirs grants counts as well,
    because they hold it again as soon as somebody activates the role.

    No lock keeps a role from being switched while this runs: it would let guards that come one after another hold up
    a change of the role, and two transactions that each check and then write could end in a deadlock. Instead, a role
    that was active at first and whose permissions the user does not hold is read again. If its row or its assignment
    has changed since, it was switched off or taken away in between, and counts as an inactive one.
    """
    assigned = await context.session.execute(
        select(Role.id, _ROLE_VERSION, Role.is_active, Permission.name)
        .join(UserRole, UserRole.role_id == Role.id)
        .join(RolePermission, RolePermission.role_id == Role.id)
        .join(Permission, Permission.id == RolePermission.permission_id)
        .where(UserRole.user_id == user.id)
    )
    grants = assigned.all()
    held = {permission.name for permission in await crud_users.get_permissions(user=user, context=context)}
    not_held = [grant for grant in grants if grant.name not in held]
    dormant = {grant.name for grant in not_held if not grant.is_active}
    if len(dormant) < len({grant.name for grant in not_held}):
        now = await context.session.execute(
            select(Role.id, _ROLE_VERSION)
            .join(UserRole, UserRole.role_id == Role.id)
            .where(UserRole.user_id == user.id)
        )
        unchanged = {(role.id, role.version) for role in now}
        dormant |= {grant.name for grant in not_held if (grant.id, grant.version) not in unchanged}
    return held, dormant


async def _refusal(  # noqa: PLR0913
    *,
    actor: User,
    settings: BaseKwikSettings,
    context: MaybeUserCtx,
    target: User | None = None,
    permissions: Iterable[str] = (),
    subject: str = "permissions",
    detail: str = BEYOND_CALLER,
) -> str | None:
    """
    Return the answer that refuses an action to `actor`, as `refuse_beyond` describes, or None when they may act.

    A refusal writes one line in the log, with the ids of the accounts and the names of the permissions.
    """
    if not settings.PRIVILEGE_ESCALATION_GUARD:
        return None
    needed, dormant = set(permissions), set[str]()
    if target is not None:
        subject = f"user {target.id}"
        detail = BEYOND_USER
        if target.id != actor.id:
            held, dormant = await _protecting_permissions(target, context)
            needed |= held
    if await crud_users.has_permissions(user=actor, permissions=sorted(needed | dormant), context=context):
        return None
    if dormant and await crud_users.has_permissions(user=actor, permissions=sorted(needed), context=context):
        if await administers_access(actor, context):
            return None
        detail = INACTIVE_ROLE
    own = {permission.name for permission in await crud_users.get_permissions(user=actor, context=context)}
    logger.warning(
        "The privilege escalation guard refused user {} an action on {}: missing permissions {}",
        actor.id,
        subject,
        sorted(str(name) for name in (needed | dormant) - own),
    )
    return detail


async def refuse_beyond(  # noqa: PLR0913
    *,
    actor: User,
    settings: BaseKwikSettings,
    context: MaybeUserCtx,
    target: User | None = None,
    permissions: Iterable[str] = (),
    subject: str = "permissions",
    detail: str = BEYOND_CALLER,
) -> None:
    """
    Refuse an action on `target`, or one that concerns `permissions`, to an `actor` who holds less.

    The actor needs each of the permissions and each that protects the account of the target. Whoever administers
    access control needs nothing of what only inactive roles of the target grant: they could give themselves the same.
    Acting on oneself reaches no further than one's own permissions. ``PRIVILEGE_ESCALATION_GUARD=False`` switches the
    check off.

    `subject` says in the log what the action is on, and `detail` is the answer; for a target both are given.

    Raises:
        AccessDeniedError: If the actor lacks one of the permissions involved.

    """
    refusal = await _refusal(
        actor=actor,
        settings=settings,
        context=context,
        target=target,
        permissions=permissions,
        subject=subject,
        detail=detail,
    )
    if refusal is not None:
        raise AccessDeniedError(detail=refusal)


async def impersonation_may_go_on(
    *, impersonator_user_id: int, user_id: int, settings: BaseKwikSettings, context: MaybeUserCtx
) -> bool:
    """
    Return whether what allowed an impersonation still holds.

    Both accounts exist, the impersonator is active and holds the permission to impersonate, and with the privilege
    escalation guard on, it lets the impersonator act on the target.
    """
    impersonator = await crud_users.get(entity_id=impersonator_user_id, context=context)
    target = await crud_users.get(entity_id=user_id, context=context)
    if impersonator is None or target is None or not impersonator.is_active:
        return False
    if not await may_impersonate(impersonator, context):
        return False
    return await _refusal(actor=impersonator, target=target, settings=settings, context=context) is None
