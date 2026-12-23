"""
The rows that kwik's own routes need: the built-in permissions and the first administrator.

Every route for users, roles and permissions asks for a permission, so an empty database lets nobody in.
`seed_admin_user` makes what is missing, and is what `Kwik` takes as it is::

    kwik_app = Kwik(settings=settings, api_router=api_router, seed_db=seed_admin_user)

A seed of the application's own can await it too, and so can a script, with a session of `AsyncRunner.transaction`.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from sqlalchemy import func, literal, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.orm import selectinload, undefer

from kwik.core.enum import Permissions
from kwik.crud import Context, crud_roles, crud_users
from kwik.models import Permission, Role, RolePermission, User, UserRole
from kwik.schemas import RoleDefinition, UserRegistration
from kwik.settings import BaseKwikSettings

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession

    from kwik.crud import UserCtx

__all__ = ["ADMIN_ROLE", "seed_admin_user"]

ADMIN_ROLE = "admin"

# The key of the advisory lock that one seed at a time holds, in PostgreSQL per database.
_SEED_LOCK = int.from_bytes(b"kwikseed")
_DEFAULT_PASSWORD = BaseKwikSettings.model_fields["FIRST_SUPERUSER_PASSWORD"].default


async def load_user(session: AsyncSession, user_id: int) -> User:
    """Load the user with its roles, their permissions and user counts, replacing whatever the session holds for it."""
    statement = (
        select(User)
        .where(User.id == user_id)
        .options(selectinload(User.roles).options(selectinload(Role.permissions), undefer(Role.user_count)))
        .execution_options(populate_existing=True)
    )
    return (await session.scalars(statement)).one()


async def add_admin_role(context: UserCtx) -> Role:
    """
    Return the `admin` role holding every built-in permission that the database has, as the context's user.

    The role is created when there is none, and gets the permissions that it lacks. One statement links them, filling
    the columns that ``crud_roles.assign_permission`` sets (``creator_user_id``; the timestamps come from their server
    default). The role is returned without them loaded.
    """
    role = await crud_roles.create_if_not_exist(
        obj_in=RoleDefinition(name=ADMIN_ROLE, is_active=True), context=context, filters={"name": ADMIN_ROLE}
    )
    built_in = select(literal(role.id), Permission.id, literal(context.user.id)).where(
        Permission.name.in_([permission.value for permission in Permissions])
    )
    await context.session.execute(
        insert(RolePermission)
        .from_select(["role_id", "permission_id", "creator_user_id"], built_in)
        .on_conflict_do_nothing(index_elements=["role_id", "permission_id"])
    )
    return role


async def _find_admin(session: AsyncSession, settings: BaseKwikSettings) -> User | None:
    """Return the user with the email of the first administrator, or else the first one who has the role `admin`."""
    user = await crud_users.get_by_email(email=settings.FIRST_SUPERUSER, context=Context(session=session, user=None))
    if user is not None:
        return user
    holders = (
        select(User)
        .join(UserRole, UserRole.user_id == User.id)
        .join(Role, Role.id == UserRole.role_id)
        .where(Role.name == ADMIN_ROLE)
        .order_by(UserRole.id)
        .limit(1)
    )
    return (await session.scalars(holders)).one_or_none()


async def _register_first_administrator(session: AsyncSession, settings: BaseKwikSettings) -> User:
    """
    Create the user of the first administrator, without a role.

    Raises:
        ValueError: If the application is in production and its settings have kwik's default password.

    """
    if settings.APP_ENV == "production" and settings.FIRST_SUPERUSER_PASSWORD == _DEFAULT_PASSWORD:
        msg = (
            "the first administrator cannot be created in production with the default password: "
            "set FIRST_SUPERUSER_PASSWORD, for example with the environment variable KWIK_FIRST_SUPERUSER_PASSWORD"
        )
        raise ValueError(msg)
    # The password comes from configuration, so it bypasses the minimum-length policy, as any seed should.
    registration = UserRegistration.model_validate(
        {
            "name": "admin",
            "surname": "admin",
            "email": settings.FIRST_SUPERUSER,
            "password": settings.FIRST_SUPERUSER_PASSWORD,
            "is_active": True,
        },
        context={"password_policy": False},
    )
    return await crud_users.create(obj_in=registration, context=Context(session=session, user=None))


async def _create_missing_permissions(context: UserCtx) -> None:
    """Create the built-in permissions that the database lacks, in one statement, as the context's user."""
    existing = set(await context.session.scalars(select(Permission.name)))
    missing = [permission.value for permission in Permissions if permission.value not in existing]
    if missing:
        rows = [{"name": name, "creator_user_id": context.user.id} for name in missing]
        await context.session.execute(insert(Permission).values(rows).on_conflict_do_nothing(index_elements=["name"]))


async def seed_admin_user(session: AsyncSession, settings: BaseKwikSettings) -> User:
    """
    Create the built-in permissions and the first administrator, where they are missing, and return the administrator.

    The administrator is a user with the email ``FIRST_SUPERUSER`` and the password ``FIRST_SUPERUSER_PASSWORD`` of the
    settings. It gets the role `admin`, which holds every built-in permission. Nothing is committed: whoever gives the
    session does that, as `Kwik` does for its ``seed_db``.

    It can run at every start and in several processes at the same time, which wait for each other in the database. When
    a user with that email exists, or one who has the role `admin`, no user is created and no role or password changed:
    only built-in permissions that are missing, as after an update of kwik, are created, and no role gets them. So an
    administrator who has another email, or fewer permissions, stays like that.

    Returns:
        The administrator, or the user who was found in place of one, with the roles and their permissions loaded.

    Raises:
        ValueError: If the user has to be created in production and the settings have kwik's default password.

    """
    # Until the end of the transaction. The one who waits here sees what the other has committed.
    await session.execute(select(func.pg_advisory_xact_lock(_SEED_LOCK)))
    found = await _find_admin(session, settings)
    admin = await _register_first_administrator(session, settings) if found is None else found
    context = Context(session=session, user=admin)
    await _create_missing_permissions(context)
    if found is None:
        role = await add_admin_role(context)
        await crud_roles.assign_user(role=role, user=admin, context=context)
    return await load_user(session, admin.id)
