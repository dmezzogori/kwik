"""
The seed of the admin and regular users the testing fixtures share.

Both seeds are coroutines on an ``AsyncSession`` and are idempotent: a user that exists is returned, not created again.
Users are created through ``crud_users``, so their passwords are hashed in a worker thread, and the admin role and its
assignment through ``crud_roles``. Each seed returns its user loaded with its roles and the roles' permissions.

`add_admin_role` makes the role of every admin of the tests: the seeded one, and those of the factories and scenarios.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from sqlalchemy import insert, literal, select
from sqlalchemy.dialects.postgresql import insert as postgresql_insert
from sqlalchemy.orm import selectinload, undefer

from kwik.core.enum import Permissions
from kwik.crud import Context, crud_roles, crud_users
from kwik.models import Permission, Role, RolePermission, User
from kwik.schemas import RoleDefinition, UserRegistration

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession

    from kwik.crud import UserCtx
    from kwik.settings import BaseKwikSettings

__all__ = ["ADMIN_ROLE", "add_admin_role", "load_role", "load_user", "seed_admin_user", "seed_regular_user"]

ADMIN_ROLE = "admin"


async def load_user(session: AsyncSession, user_id: int) -> User:
    """Load the user with its roles, their permissions and user counts, replacing whatever the session holds for it."""
    statement = (
        select(User)
        .where(User.id == user_id)
        .options(selectinload(User.roles).options(selectinload(Role.permissions), undefer(Role.user_count)))
        .execution_options(populate_existing=True)
    )
    return (await session.scalars(statement)).one()


async def load_role(session: AsyncSession, role_id: int) -> Role:
    """Load the role with its permissions and its user count, replacing whatever the session holds for it."""
    statement = (
        select(Role)
        .where(Role.id == role_id)
        .options(selectinload(Role.permissions), undefer(Role.user_count))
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
        postgresql_insert(RolePermission)
        .from_select(["role_id", "permission_id", "creator_user_id"], built_in)
        .on_conflict_do_nothing(index_elements=["role_id", "permission_id"])
    )
    return role


async def seed_admin_user(*, session: AsyncSession, settings: BaseKwikSettings) -> User:
    """
    Create the admin user, an admin role holding every permission, and their links. Idempotent.

    The admin's email and password come from ``settings``. The permissions are inserted in one statement, filling the
    columns that ``crud_permissions.create`` sets (``creator_user_id``; the timestamps come from their server default).
    """
    no_user_context = Context(session=session, user=None)

    # Check if admin user already exists (idempotent for multi-conftest scenarios)
    existing_user = await crud_users.get_by_email(email=settings.FIRST_SUPERUSER, context=no_user_context)
    if existing_user is not None:
        return await load_user(session, existing_user.id)

    # Create admin user (email/password from settings). The password comes from
    # configuration, so it bypasses the minimum-length policy, as any seed should.
    admin_user = await crud_users.create(
        obj_in=UserRegistration.model_validate(
            {
                "name": "admin",
                "surname": "admin",
                "email": settings.FIRST_SUPERUSER,
                "password": settings.FIRST_SUPERUSER_PASSWORD,
                "is_active": True,
            },
            context={"password_policy": False},
        ),
        context=no_user_context,
    )

    admin_context = Context(session=session, user=admin_user)

    await session.execute(
        insert(Permission).values(
            [{"name": permission.value, "creator_user_id": admin_user.id} for permission in Permissions]
        )
    )
    admin_role = await add_admin_role(admin_context)

    # Assign admin user to the role
    await crud_roles.assign_user(role=admin_role, user=admin_user, context=admin_context)

    return await load_user(session, admin_user.id)


async def seed_regular_user(*, session: AsyncSession, email: str) -> User:
    """Create an active regular user without roles, with the email ``email``. Idempotent."""
    regular_user = await crud_users.create_if_not_exist(
        obj_in=UserRegistration(
            name="regular",
            surname="user",
            email=email,
            password="regularpassword123",  # noqa: S106 - a test user's password
            is_active=True,
        ),
        context=Context(session=session, user=None),
        filters={"email": email},
    )
    return await load_user(session, regular_user.id)
