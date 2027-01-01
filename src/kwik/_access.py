"""
Who holds more than whom: the questions behind kwik's rules on access, asked through a CRUD context.

The dependencies and the auth service both ask them, so they live in a module of their own. What a caller holds is asked
of the ``crud_users`` instance, so a class that replaces its methods is honoured.
"""

from contextlib import asynccontextmanager
from typing import TYPE_CHECKING, Final, Literal

from sqlalchemy import func, select

from kwik.core.enum import Permissions
from kwik.crud import crud_roles, crud_users
from kwik.crud._names import exact_names
from kwik.crud._values import names_of
from kwik.crud.users import ACCESS_ADMINISTRATION
from kwik.exceptions import AccessDeniedError, NoAdministratorLeftError
from kwik.logging import logger
from kwik.models import RolePermission, UserRole
from kwik.models._registry import declared

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator, Iterable

    from sqlalchemy.ext.asyncio import AsyncSession

    from kwik.crud import MaybeUserCtx, UserCtx
    from kwik.models import PermissionColumns, RoleColumns, UserColumns
    from kwik.settings import BaseKwikSettings

__all__ = [
    "ACCESS_ADMINISTRATION",
    "administers_access",
    "administrator_kept",
    "impersonation_may_go_on",
    "refuse_beyond",
    "refuse_own_deactivation",
    "refuse_rights_to_come",
]

# The key of the advisory lock that one change at a time holds that takes the right from somebody.
_ADMINISTRATORS_LOCK: Final = int.from_bytes(b"kwikadmn")

# What the guard answers when it refuses.
BEYOND_CALLER: Final = "The action reaches beyond your own permissions"
BEYOND_USER: Final = "The user holds permissions that you lack"
INACTIVE_ROLE: Final = "An inactive role of the user grants permissions that you lack"


async def administers_access(user: UserColumns, context: MaybeUserCtx) -> bool:
    """Return whether `user` holds the right to administer access control."""
    return await crud_users.has_permissions(user=user, permissions=ACCESS_ADMINISTRATION, context=context)


async def _holds_exactly(user: UserColumns, names: set[str], context: MaybeUserCtx) -> bool:
    """
    Return whether `user` holds the permissions with exactly these names.

    One that protects an account or is handed out is never replaced by another, also when the database does not have
    it: a class that replaces ``crud_users.get_permissions`` may have added it.
    """
    return await crud_users.has_permissions(user=user, permissions=exact_names(names), context=context)


async def _log_refusal(actor: UserColumns, subject: str, needed: set[str], context: MaybeUserCtx) -> None:
    """Write the line of a refusal, with the id of the actor, what the action is on, and the names that they lack."""
    own, _ = await crud_users._names_that_protect(user=actor, context=context)  # noqa: SLF001
    logger.warning(
        "The privilege escalation guard refused user {} an action on {}: missing permissions {}",
        actor.id,
        subject,
        sorted(str(name) for name in needed - own),
    )


async def _refusal(  # noqa: PLR0913
    *,
    actor: UserColumns,
    settings: BaseKwikSettings,
    context: MaybeUserCtx,
    target: UserColumns | None = None,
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
    await _log_refusal(actor, subject, needed | dormant, context)
    return detail


async def refuse_beyond(  # noqa: PLR0913
    *,
    actor: UserColumns,
    settings: BaseKwikSettings,
    context: MaybeUserCtx,
    target: UserColumns | None = None,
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


async def refuse_rights_to_come(
    role: RoleColumns, *, settings: BaseKwikSettings, context: UserCtx, action: Literal["activate", "assign"]
) -> None:
    """
    Refuse to activate an inactive role or to assign one, unless the caller administers access control.

    That is so when a class of ``crud_users`` has a rule of its own and the application has added columns to roles,
    which the rule may read: such a role may give rights as soon as it is active. Whom it would give what is not looked
    at one by one. For what its permissions grant there is `refuse_beyond`. ``PRIVILEGE_ESCALATION_GUARD=False``
    switches the check off.

    Raises:
        AccessDeniedError: If the caller lacks `role_update` or `permission_update`. A line in the log says which

    """
    if (
        role.is_active
        or not settings.PRIVILEGE_ESCALATION_GUARD
        or not crud_users._has_a_rule_of_its_own()  # noqa: SLF001
        or not names_of(crud_roles.model).added
        or await administers_access(context.user, context)
    ):
        return
    await _log_refusal(context.user, f"role {role.id}", set(ACCESS_ADMINISTRATION), context)
    what = {"activate": "activate a role", "assign": "assign an inactive role"}[action]
    raise AccessDeniedError(detail=f"To {what} takes role_update and permission_update")


async def impersonation_may_go_on(
    *, impersonator: UserColumns, target: UserColumns, settings: BaseKwikSettings, context: MaybeUserCtx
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


async def _may_take_the_right(
    user: UserColumns | None, role: RoleColumns | None, permission: PermissionColumns | None, context: UserCtx
) -> bool:
    """Return whether somebody may hold the right to administer access control through one of these."""
    if user is not None:
        return user.is_active and await administers_access(user, context)
    if role is not None:
        granted = await crud_roles._names_granted_by(role=role, context=context) if role.is_active else ()  # noqa: SLF001
        return any(name in granted for name in ACCESS_ADMINISTRATION)
    return permission is not None and permission.name in ACCESS_ADMINISTRATION


async def _has_administrator(session: AsyncSession) -> bool:
    """Return whether an active user holds the right to administer access control through active roles."""
    statement = (
        select(UserRole.user_id)
        .join(declared.User, declared.User.id == UserRole.user_id)
        .join(declared.Role, declared.Role.id == UserRole.role_id)
        .join(RolePermission, RolePermission.role_id == declared.Role.id)
        .join(declared.Permission, declared.Permission.id == RolePermission.permission_id)
        .where(
            declared.User.is_active.is_(True),
            declared.Role.is_active.is_(True),
            declared.Permission.name.in_(ACCESS_ADMINISTRATION),
        )
        .group_by(UserRole.user_id)
        .having(func.count(declared.Permission.name.distinct()) == len(ACCESS_ADMINISTRATION))
        .limit(1)
    )
    return await session.scalar(statement) is not None


@asynccontextmanager
async def administrator_kept(
    *,
    settings: BaseKwikSettings | None,
    context: UserCtx,
    user: UserColumns | None = None,
    role: RoleColumns | None = None,
    permission: PermissionColumns | None = None,
) -> AsyncGenerator[None]:
    """
    Refuse the change in the block when it leaves nobody who can administer access control.

    Give the `user` that it deactivates, the `role` that it switches off or takes something from, or the `permission`
    that it renames or takes away; with none of them the block runs as it is. The change is made and looked at in the
    transaction of the request, which the error rolls back. Two such changes wait for each other until the end of the
    transaction, so that neither counts on the administrator that the other one takes. A database that lets a
    transaction see only what was there at its beginning, as with ``REPEATABLE READ``, gives no such certainty.

    Nothing is refused without `settings` or with ``PRIVILEGE_ESCALATION_GUARD=False``; when nobody had the right
    before; and for a class of ``crud_users`` with a rule of its own, whose administrators no query finds.

    Raises:
        NoAdministratorLeftError: If there was somebody with the right, and the change leaves nobody.

    """
    if (
        settings is None
        or not settings.PRIVILEGE_ESCALATION_GUARD
        or not crud_users._goes_by_roles()  # noqa: SLF001
        or not await _may_take_the_right(user, role, permission, context)
    ):
        yield
        return
    session = context.session
    await session.execute(select(func.pg_advisory_xact_lock(_ADMINISTRATORS_LOCK)))
    had_one = await _has_administrator(session)
    yield
    await session.flush()
    if had_one and not await _has_administrator(session):
        raise NoAdministratorLeftError


def refuse_own_deactivation(
    user: UserColumns, *, settings: BaseKwikSettings, context: UserCtx, impersonator_id: str | None
) -> None:
    """
    Refuse to deactivate the account with which the caller is signed in, their own one under an impersonation too.

    `impersonator_id` is that of the token. ``PRIVILEGE_ESCALATION_GUARD=False`` switches the check off.

    Raises:
        AccessDeniedError: If the user is the caller or their impersonator.

    """
    if settings.PRIVILEGE_ESCALATION_GUARD and str(user.id) in {str(context.user.id), impersonator_id}:
        raise AccessDeniedError(detail="You cannot deactivate your own account")
