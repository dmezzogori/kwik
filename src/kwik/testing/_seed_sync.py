"""
The synchronous seed of the admin and regular users, shared by every version of the testing fixtures.

The synchronous fixtures export the admin seed as ``kwik.testing.fixtures.seed_admin_user``; the asynchronous ones run
both seeds through ``AsyncSession.run_sync`` to seed their database. The CRUD objects are imported from their own
modules, which the 2.0 CRUD package does not replace yet.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from sqlalchemy import insert

from kwik.core.enum import Permissions
from kwik.crud.context import Context
from kwik.crud.roles import crud_roles
from kwik.crud.users import crud_users
from kwik.models import Permission, RolePermission
from kwik.schemas import RoleDefinition, UserRegistration

if TYPE_CHECKING:
    from sqlalchemy.orm import Session

    from kwik.models import User
    from kwik.settings import BaseKwikSettings


def seed_admin_user(*, session: Session, settings: BaseKwikSettings) -> User:
    """
    Create the admin user, an admin role holding every permission, and their links. Idempotent.

    The permissions and their role links are inserted in two statements, filling the columns that
    ``crud_permissions.create`` and ``crud_roles.assign_permission`` set (``creator_user_id``;
    the timestamps come from their server default).
    """
    no_user_context = Context(session=session, user=None)

    # Check if admin user already exists (idempotent for multi-conftest scenarios)
    existing_user = crud_users.get_by_email(
        email=settings.FIRST_SUPERUSER,
        context=no_user_context,
    )
    if existing_user is not None:
        session.refresh(existing_user)
        return existing_user

    # Create admin user (email/password from settings). The password comes from
    # configuration, so it bypasses the minimum-length policy, as any seed should.
    admin_user = crud_users.create(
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

    # Create admin role
    admin_role = crud_roles.create(
        obj_in=RoleDefinition(name="admin", is_active=True),
        context=admin_context,
    )

    # Assign all permissions to admin role, in bulk
    permission_ids = session.scalars(
        insert(Permission)
        .values([{"name": permission.value, "creator_user_id": admin_user.id} for permission in Permissions])
        .returning(Permission.id),
    ).all()
    session.execute(
        insert(RolePermission).values(
            [
                {"role_id": admin_role.id, "permission_id": permission_id, "creator_user_id": admin_user.id}
                for permission_id in permission_ids
            ],
        ),
    )
    # The bulk insert bypasses the ORM, so load the links into the role the fixture returns.
    session.refresh(admin_role, ["permissions"])

    # Assign admin user to the role
    crud_roles.assign_user(role=admin_role, user=admin_user, context=admin_context)

    session.refresh(admin_user)
    return admin_user


def seed_regular_user(*, session: Session, email: str) -> User:
    """Create an active regular user without roles, with the email ``email``. Idempotent."""
    return crud_users.create_if_not_exist(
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
