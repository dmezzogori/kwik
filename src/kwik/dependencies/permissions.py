"""Permission checking dependencies for FastAPI endpoints."""

from __future__ import annotations

from typing import TYPE_CHECKING

from fastapi import Depends

from kwik._access import refuse_beyond
from kwik.crud import Context, crud_users
from kwik.exceptions import AccessDeniedError

from .session import Session  # noqa: TC001
from .users import resolved_user  # noqa: TC001

if TYPE_CHECKING:
    from collections.abc import Iterable

    from kwik.crud import MaybeUserCtx
    from kwik.models import User
    from kwik.settings import BaseKwikSettings


def has_permission(*permissions: str) -> Depends:
    """
    Endpoint dependency to check if the current user has the required permissions.

    Works transparently on both ``AuthenticatedRouter`` (bearer token) and
    ``ApiKeyRouter`` (API key) endpoints. Uses ``resolved_user`` which
    checks ``request.state.api_key_user`` first, then falls back to the bearer token.
    The check goes through the ``crud_users`` instance, so a class that replaces its
    ``has_permissions`` is honoured. That method says which permission a name means that is
    not written as the schemas write it.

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
    holds, and those of its inactive roles, which count again once somebody activates them), the
    ``permissions`` being handed out (the actor must hold each), or both. Their names are compared
    exactly as they are, unlike those of ``has_permission``. Acting on oneself is always allowed,
    and whoever holds the right to administer access control needs nothing of what only inactive
    roles grant. A refusal writes a line in the log with the ids of the two accounts and the
    missing permissions. ``PRIVILEGE_ESCALATION_GUARD=False`` switches the check off.
    The permissions are read through ``context``'s session. What the roles of the target grant
    protects it, and what ``crud_users.get_permissions`` gives: a class that replaces that method can
    add to it, and not take from it. What the actor holds is asked of ``crud_users.has_permissions``.

    Raises:
        AccessDeniedError: If the actor lacks one of the permissions involved.

    """
    await refuse_beyond(actor=actor, target=target, permissions=permissions, settings=settings, context=context)


__all__ = ["forbid_privilege_escalation", "has_permission"]
