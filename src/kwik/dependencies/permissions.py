"""Permission checking dependencies for FastAPI endpoints."""

from typing import TYPE_CHECKING, Any

from fastapi import Depends

from kwik._access import refuse_beyond
from kwik._routes import AccessRule, with_rule
from kwik.crud import Context, crud_users
from kwik.exceptions import AccessDeniedError

from .session import Session  # noqa: TC001
from .token import current_token  # noqa: TC001
from .users import resolved_user  # noqa: TC001

if TYPE_CHECKING:
    from collections.abc import Callable, Iterable

    from fastapi import params

    from kwik.crud import MaybeUserCtx
    from kwik.models import UserColumns
    from kwik.settings import BaseKwikSettings


def _refuse_no_permission(gate: str, permissions: tuple[str, ...]) -> None:
    """Raise `ValueError` if a gate is declared without a permission."""
    if not permissions:
        msg = (
            f"{gate}() needs at least one permission. For a route that any signed-in user may call, declare "
            "signed_in_only() in its place"
        )
        raise ValueError(msg)


def has_permission(*permissions: str) -> Any:  # noqa: ANN401 - as FastAPI's `Depends`, also a default value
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
        ValueError: At the call itself, if it names no permission: such a check would let every signed-in user pass.

    """
    _refuse_no_permission("has_permission", permissions)

    async def check_permissions(user: resolved_user, session: Session) -> None:
        context = Context(session=session, user=user)
        if not await crud_users.has_permissions(user=user, permissions=permissions, context=context):
            raise AccessDeniedError

    return Depends(with_rule(check_permissions, AccessRule("all", permissions)))


def has_any_permission(*permissions: str) -> Any:  # noqa: ANN401 - as `has_permission`
    """
    Endpoint dependency to check if the current user has at least one of the permissions.

    Everything else is as with ``has_permission``. A class that replaces ``has_permissions`` of ``crud_users`` is asked
    for one name after the other, until the user has one.

    Raises:
        AccessDeniedError: if the user has none of the permissions.
        ValueError: At the call itself, if it names no permission.

    """
    _refuse_no_permission("has_any_permission", permissions)

    async def check_permissions(user: resolved_user, session: Session) -> None:
        context = Context(session=session, user=user)
        for permission in permissions:
            if await crud_users.has_permissions(user=user, permissions=(permission,), context=context):
                return
        raise AccessDeniedError

    return Depends(with_rule(check_permissions, AccessRule("any", permissions)))


async def _check_signed_in(user: resolved_user) -> None:
    """Refuse a request without a user."""


async def _check_token(token: current_token) -> None:
    """Refuse a request without a token, and take one of an account that is inactive."""


with_rule(_check_signed_in, AccessRule("signed_in"))
with_rule(_check_token, AccessRule("signed_in"))


def signed_in_only() -> params.Depends:
    """
    Endpoint dependency that says that every signed-in user may call the route.

    It tells such a route from one whose permission was forgotten, for ``Kwik(require_declared_access=True)`` and
    ``kwik.routers.route_access``. It asks for the user, so on a router that does not authenticate it does, with a
    bearer token. On an ``AuthenticatedRouter`` and an ``ApiKeyRouter`` that has happened, and costs nothing more.
    """
    return Depends(_check_signed_in)


def declares_access(check: Callable[..., Any]) -> params.Depends:
    """
    Endpoint dependency that runs ``check``, and says that it decides who may call the route.

    ``check`` is a dependency of your own, as ``Depends`` takes it, which raises for whoever may not. kwik does not look
    into it: this is for ``Kwik(require_declared_access=True)`` and ``kwik.routers.route_access``. A parameter of
    the type ``Annotated[Budget, declares_access(within_budget)]`` gets what it returns.
    """

    # A default, and no annotation: FastAPI could not resolve the name `check` in one.
    async def declared(result: Any = Depends(check)) -> Any:  # noqa: ANN401, B008 - whatever the check returns
        return result

    return Depends(with_rule(declared, AccessRule("own")))


async def forbid_privilege_escalation(
    *,
    actor: UserColumns,
    settings: BaseKwikSettings,
    context: MaybeUserCtx,
    target: UserColumns | None = None,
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
    The permissions are read through ``context``'s session. What ``crud_users.permission_names`` and
    ``dormant_permission_names`` give for the target protects it. A class that replaces
    ``get_permissions`` can add to that, and not take from it. What the actor holds is asked of
    ``crud_users.has_permissions``.

    Raises:
        AccessDeniedError: If the actor lacks one of the permissions involved.

    """
    await refuse_beyond(actor=actor, target=target, permissions=permissions, settings=settings, context=context)


__all__ = [
    "declares_access",
    "forbid_privilege_escalation",
    "has_any_permission",
    "has_permission",
    "signed_in_only",
]
