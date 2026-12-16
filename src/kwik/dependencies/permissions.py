"""Permission checking dependencies for FastAPI endpoints."""

from __future__ import annotations

from typing import TYPE_CHECKING

from fastapi import Depends

from kwik.crud import crud_users
from kwik.exceptions import AccessDeniedError

from .users import resolved_user  # noqa: TC001

if TYPE_CHECKING:
    from collections.abc import Iterable

    from kwik.models import User
    from kwik.settings import BaseKwikSettings


def has_permission(*permissions: str) -> Depends:
    """
    Endpoint dependency to check if the current user has the required permissions.

    Works transparently on both ``AuthenticatedRouter`` (bearer token) and
    ``ApiKeyRouter`` (API key) endpoints. Uses ``resolved_user`` which
    checks ``request.state.api_key_user`` first, then falls back to the bearer token.

    Raises:
        AccessDeniedError: if the user does not have the required permissions.

    """

    def check_permissions(user: resolved_user) -> None:
        if not crud_users.has_permissions(user=user, permissions=permissions):
            raise AccessDeniedError

    return Depends(check_permissions)


def forbid_privilege_escalation(
    *,
    actor: User,
    settings: BaseKwikSettings,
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

    Raises:
        AccessDeniedError: If the actor lacks one of the permissions involved.

    """
    if not settings.PRIVILEGE_ESCALATION_GUARD:
        return
    needed = set(permissions)
    if target is not None and target.id != actor.id:
        needed |= {permission.name for permission in target.permissions}
    if not crud_users.has_permissions(user=actor, permissions=sorted(needed)):
        raise AccessDeniedError(detail="The action reaches beyond your own permissions")


__all__ = ["forbid_privilege_escalation", "has_permission"]
