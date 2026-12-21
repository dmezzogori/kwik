"""
The seed of the admin and regular users the testing fixtures share.

Both seeds are coroutines on an ``AsyncSession`` and are idempotent: a user that exists is returned, not created again.
Users are created through ``crud_users``, so their passwords are hashed in a worker thread. The admin role, the
permissions and their links are inserted directly, filling the columns the role and permission CRUD objects set,
until the crud package is complete. Each seed returns its user loaded with its roles and the roles' permissions.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from sqlalchemy import insert, select
from sqlalchemy.orm import selectinload

from kwik._next.crud import Context, crud_users
from kwik.core.enum import Permissions
from kwik.models import Permission, Role, RolePermission, User, UserRole
from kwik.schemas import UserRegistration

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession

    from kwik.settings import BaseKwikSettings

__all__ = ["ADMIN_ROLE", "load_user", "seed_admin_user", "seed_regular_user"]

ADMIN_ROLE = "admin"


async def load_user(session: AsyncSession, user_id: int) -> User:
    """Load the user with its roles and their permissions, replacing whatever the session holds for it."""
    statement = (
        select(User)
        .where(User.id == user_id)
        .options(selectinload(User.roles).selectinload(Role.permissions))
        .execution_options(populate_existing=True)
    )
    return (await session.scalars(statement)).one()


async def seed_admin_user(*, session: AsyncSession, settings: BaseKwikSettings) -> User:
    """
    Create the admin user, an admin role holding every permission, and their links. Idempotent.

    The admin's email and password come from ``settings``. The role, the permissions and the links are inserted
    directly, recorded as created by the admin (the timestamps come from their server default).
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

    role_id = (
        await session.scalars(
            insert(Role).values(name=ADMIN_ROLE, is_active=True, creator_user_id=admin_user.id).returning(Role.id)
        )
    ).one()
    permission_ids = (
        await session.scalars(
            insert(Permission)
            .values([{"name": permission.value, "creator_user_id": admin_user.id} for permission in Permissions])
            .returning(Permission.id),
        )
    ).all()
    await session.execute(
        insert(RolePermission).values(
            [
                {"role_id": role_id, "permission_id": permission_id, "creator_user_id": admin_user.id}
                for permission_id in permission_ids
            ],
        ),
    )
    await session.execute(
        insert(UserRole).values(user_id=admin_user.id, role_id=role_id, creator_user_id=admin_user.id),
    )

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
