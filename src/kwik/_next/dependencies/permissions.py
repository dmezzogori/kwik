"""Permission checking dependencies for FastAPI endpoints."""

from __future__ import annotations

from typing import TYPE_CHECKING

from fastapi import Depends

from kwik._next.crud import Context, crud_users
from kwik.exceptions import AccessDeniedError

from .session import Session  # noqa: TC001
from .users import resolved_user  # noqa: TC001

if TYPE_CHECKING:
    from collections.abc import Iterable

    from kwik._next.crud import MaybeUserCtx
    from kwik.models import User
    from kwik.settings import BaseKwikSettings


def has_permission(*permissions: str) -> Depends:
    """
    Endpoint dependency to check if the current user has the required permissions.

    Works transparently on both ``AuthenticatedRouter`` (bearer token) and
    ``ApiKeyRouter`` (API key) endpoints. Uses ``resolved_user`` which
    checks ``request.state.api_key_user`` first, then falls back to the bearer token.
    The check goes through the ``crud_users`` instance, so a class that replaces its
    ``has_permissions`` is honoured.

    Raises:
        AccessDeniedError: if the user does not have the required permissions.

    """

    async def check_permissions(user: resolved_user, session: Session) -> None:
        context = Context(session=session, user=user)
        if not await crud_users.has_permissions(user=user, permissions=permissions, context=context):
            raise AccessDeniedError

    return Depends(check_permissions)


async def forbid_privilege_escalation(
    *,
    actor: User,
    settings: BaseKwikSettings,
    context: MaybeUserCtx,
    target: User | None = None,
    permissions: Iterable[str] = (),
) -> None:
    """
    Refuse an action that reaches beyond the permissions ``actor`` holds.

    Holding ``impersonification``, ``password_reset``, ``user_update`` or the permissions to put
    users in roles would otherwise be enough to take over, or become, a more privileged account.
    (Editing what a role grants is not covered: ``role_update`` with ``permission_update`` is the
    right to administer access control.)
    Pass the ``target`` account being acted on (the actor must hold every permission it
    holds), the ``permissions`` being handed out (the actor must hold each), or both. Acting
    on oneself is always allowed. ``PRIVILEGE_ESCALATION_GUARD=False`` switches the check off.
    The permissions are read through ``context``'s session and the ``crud_users`` instance.

    Raises:
        AccessDeniedError: If the actor lacks one of the permissions involved.

    """
    if not settings.PRIVILEGE_ESCALATION_GUARD:
        return
    needed = set(permissions)
    if target is not None and target.id != actor.id:
        needed |= {permission.name for permission in await crud_users.get_permissions(user=target, context=context)}
    if not await crud_users.has_permissions(user=actor, permissions=sorted(needed), context=context):
        raise AccessDeniedError(detail="The action reaches beyond your own permissions")


__all__ = ["forbid_privilege_escalation", "has_permission"]
