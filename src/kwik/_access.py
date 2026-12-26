"""
Who holds more than whom: the questions behind kwik's rules on access, asked through a CRUD context.

The dependencies and the auth service both ask them, so they live in a module of their own. What a caller holds is asked
of the ``crud_users`` instance, so a class that replaces its methods is honoured.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Final

from kwik.core.enum import Permissions
from kwik.crud import crud_users
from kwik.crud._names import exact_names
from kwik.exceptions import AccessDeniedError
from kwik.logging import logger

if TYPE_CHECKING:
    from collections.abc import Iterable

    from kwik.crud import MaybeUserCtx
    from kwik.models import User
    from kwik.settings import BaseKwikSettings

__all__ = [
    "ACCESS_ADMINISTRATION",
    "administers_access",
    "impersonation_may_go_on",
    "refuse_beyond",
]

# Together the right to administer access control: with both, a caller can give a role any permission.
ACCESS_ADMINISTRATION: Final = (Permissions.role_update, Permissions.permission_update)

# What the guard answers when it refuses.
BEYOND_CALLER: Final = "The action reaches beyond your own permissions"
BEYOND_USER: Final = "The user holds permissions that you lack"
INACTIVE_ROLE: Final = "An inactive role of the user grants permissions that you lack"


async def administers_access(user: User, context: MaybeUserCtx) -> bool:
    """Return whether `user` holds the right to administer access control."""
    return await crud_users.has_permissions(user=user, permissions=ACCESS_ADMINISTRATION, context=context)


async def _holds_exactly(user: User, names: set[str], context: MaybeUserCtx) -> bool:
    """
    Return whether `user` holds the permissions with exactly these names.

    One that protects an account or is handed out is never replaced by another, also when the database does not have
    it: a class that replaces ``crud_users.get_permissions`` may have added it.
    """
    return await crud_users.has_permissions(user=user, permissions=exact_names(names), context=context)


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
            held, dormant = await crud_users._names_that_protect(user=target, context=context)  # noqa: SLF001
            needed |= held
    if await _holds_exactly(actor, needed | dormant, context):
        return None
    if dormant and await _holds_exactly(actor, needed, context):
        if await administers_access(actor, context):
            return None
        detail = INACTIVE_ROLE
    own, _ = await crud_users._names_that_protect(user=actor, context=context)  # noqa: SLF001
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
    *, impersonator: User, target: User, settings: BaseKwikSettings, context: MaybeUserCtx
) -> bool:
    """
    Return whether what allowed an impersonation still holds.

    The impersonator is active and holds the permission to impersonate, and with the privilege escalation guard on, it
    lets them act on the target.
    """
    permission = (Permissions.impersonification,)
    if not impersonator.is_active or not await crud_users.has_permissions(
        user=impersonator, permissions=permission, context=context
    ):
        return False
    return await _refusal(actor=impersonator, target=target, settings=settings, context=context) is None
