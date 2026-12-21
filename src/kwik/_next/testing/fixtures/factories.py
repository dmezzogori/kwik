"""
Factory fixtures of the kwik testing plugin: async callables that add users, roles and permissions to the test session.

Each factory takes the keyword arguments of its 1.x counterpart, flushes what it adds, and returns the object loaded
with its relationships: a user with its roles and their permissions, a role with its permissions. Users are created
through ``crud_users``; roles, permissions and their links are inserted directly, recorded as created by the admin of
``admin_context``, until the crud package is complete.

Example usage:
    async def test_role_creation(role_factory):
        role = await role_factory(name="editor", permissions=["posts:read", "posts:write"])
        assert role.name == "editor"

    async def test_multiple_users(user_factory):
        admin = await user_factory(name="admin", admin=True)
        user = await user_factory(name="john", email="john@test.com")
        assert admin.name == "admin"
        assert user.email == "john@test.com"
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

import pytest
from sqlalchemy import select
from sqlalchemy.orm import selectinload

from kwik._next.crud import Context, crud_users
from kwik._next.testing.seed import ADMIN_ROLE, load_user
from kwik.core.enum import Permissions
from kwik.models import Permission, Role, RolePermission, UserRole
from kwik.schemas import UserRegistration

if TYPE_CHECKING:
    from collections.abc import Callable, Coroutine, Iterable

    from kwik._next.crud import UserCtx
    from kwik.models import User

__all__ = ["permission_factory", "role_factory", "user_factory"]

type UserFactory = Callable[..., Coroutine[Any, Any, User]]
type RoleFactory = Callable[..., Coroutine[Any, Any, Role]]
type PermissionFactory = Callable[..., Coroutine[Any, Any, Permission]]


async def _add_permission(context: UserCtx, name: str) -> Permission:
    """Insert a permission named `name`, created by the context's user, and flush it."""
    permission = Permission(name=name, creator_user_id=context.user.id)
    context.session.add(permission)
    await context.session.flush()
    return permission


async def _add_role(context: UserCtx, *, name: str, is_active: bool, permission_ids: Iterable[int]) -> Role:
    """Insert a role holding the permissions `permission_ids`, created by the context's user, and flush it."""
    role = Role(name=name, is_active=is_active, creator_user_id=context.user.id)
    context.session.add(role)
    await context.session.flush()
    context.session.add_all(
        RolePermission(role_id=role.id, permission_id=permission_id, creator_user_id=context.user.id)
        for permission_id in permission_ids
    )
    await context.session.flush()
    return role


async def _load_role(context: UserCtx, role_id: int) -> Role:
    """Load the role with its permissions, replacing whatever the session holds for it."""
    statement = (
        select(Role)
        .where(Role.id == role_id)
        .options(selectinload(Role.permissions))
        .execution_options(populate_existing=True)
    )
    return (await context.session.scalars(statement)).one()


async def _add_admin_role(context: UserCtx) -> Role:
    """Insert a new `admin` role holding every built-in permission the database has."""
    built_in = [permission.value for permission in Permissions]
    permission_ids = await context.session.scalars(select(Permission.id).where(Permission.name.in_(built_in)))
    return await _add_role(context, name=ADMIN_ROLE, is_active=True, permission_ids=permission_ids.all())


@pytest.fixture
def user_factory(admin_context: UserCtx) -> UserFactory:
    """
    Return an async factory of test users, created through ``crud_users`` in the session of `admin_context`.

    ``admin=True`` creates a new ``admin`` role holding every built-in permission and assigns it to the user, once
    however often ``roles`` names it too. The factory assigns only the roles it creates itself: a name in ``roles`` it
    does not create raises ``ValueError``, as in 1.x, before anything is inserted.

    Example:
        async def test_user_creation(user_factory):
            user = await user_factory(name="john", email="john@example.com")
            admin_user = await user_factory(name="admin", admin=True)

    """

    async def _create_user(  # noqa: PLR0913
        *,
        name: str = "testuser",
        surname: str = "testsurname",
        email: str | None = None,
        password: str = "testpassword123",  # noqa: S107
        is_active: bool = True,
        admin: bool = False,
        roles: list[str] | None = None,
    ) -> User:
        """Create a test user with the specified parameters."""
        if email is None:
            email = f"{name.lower()}@test.com"

        # Each role once, refused before anything is inserted when the factory does not create it.
        role_names = list(dict.fromkeys([*(roles or []), *([ADMIN_ROLE] if admin else [])]))
        for role_name in role_names:
            if role_name != ADMIN_ROLE or not admin:
                msg = f"Role '{role_name}' not found for user '{name}'"
                raise ValueError(msg)

        created_roles = {ADMIN_ROLE: await _add_admin_role(admin_context)} if admin else {}

        # Users are created without a user in the context; role assignments are made by the admin.
        no_user_context = Context(session=admin_context.session, user=None)
        user = await crud_users.create(
            obj_in=UserRegistration(
                name=name,
                surname=surname,
                email=email,
                password=password,
                is_active=is_active,
            ),
            context=no_user_context,
        )

        admin_context.session.add_all(
            UserRole(user_id=user.id, role_id=created_roles[role_name].id, creator_user_id=admin_context.user.id)
            for role_name in role_names
        )
        await admin_context.session.flush()

        return await load_user(admin_context.session, user.id)

    return _create_user


@pytest.fixture
def role_factory(admin_context: UserCtx) -> RoleFactory:
    """
    Return an async factory of test roles, inserted in the session of `admin_context`.

    Each name in ``permissions`` gets a new permission, which the role holds.

    Example:
        async def test_role_creation(role_factory):
            role = await role_factory(name="editor", permissions=["posts:read", "posts:write"])
            admin_role = await role_factory(name="admin", is_active=True)

    """

    async def _create_role(
        *,
        name: str = "test_role",
        is_active: bool = True,
        permissions: list[str] | None = None,
    ) -> Role:
        """Create a test role with the specified parameters."""
        names = dict.fromkeys(permissions or [])  # each name once, in order
        permission_ids = [(await _add_permission(admin_context, permission)).id for permission in names]
        role = await _add_role(admin_context, name=name, is_active=is_active, permission_ids=permission_ids)
        return await _load_role(admin_context, role.id)

    return _create_role


@pytest.fixture
def permission_factory(admin_context: UserCtx) -> PermissionFactory:
    """
    Return an async factory of test permissions, inserted in the session of `admin_context`.

    Example:
        async def test_permission_creation(permission_factory):
            permission = await permission_factory(name="posts:read")
            custom_perm = await permission_factory(name="custom:action")

    """

    async def _create_permission(*, name: str = "test_permission") -> Permission:
        """Create a test permission with the specified name."""
        permission = await _add_permission(admin_context, name)
        statement = select(Permission).where(Permission.id == permission.id).execution_options(populate_existing=True)
        return (await admin_context.session.scalars(statement)).one()

    return _create_permission
