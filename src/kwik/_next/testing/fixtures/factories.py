"""
Factory fixtures of the kwik testing plugin: async callables that add users, roles and permissions to the test session.

Each factory takes the keyword arguments of its 1.x counterpart, flushes what it adds, and returns the object loaded
with its relationships: a user with its roles and their permissions, a role with its permissions.
Users are created through ``crud_users``; roles, permissions and their links through ``crud_roles`` and
``crud_permissions``, recorded as created by the admin of ``admin_context``.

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

from kwik._next.crud import Context, crud_permissions, crud_roles, crud_users
from kwik._next.testing.seed import ADMIN_ROLE, load_role, load_user
from kwik.core.enum import Permissions
from kwik.models import Permission
from kwik.schemas import PermissionDefinition, RoleDefinition, UserRegistration

if TYPE_CHECKING:
    from collections.abc import Callable, Coroutine, Iterable

    from kwik._next.crud import UserCtx
    from kwik.models import Role, User

__all__ = ["permission_factory", "role_factory", "user_factory"]

type UserFactory = Callable[..., Coroutine[Any, Any, User]]
type RoleFactory = Callable[..., Coroutine[Any, Any, Role]]
type PermissionFactory = Callable[..., Coroutine[Any, Any, Permission]]


async def _add_role(context: UserCtx, *, name: str, is_active: bool, permissions: Iterable[Permission]) -> Role:
    """Create a role holding `permissions`, through ``crud_roles``, as the context's user."""
    role = await crud_roles.create(obj_in=RoleDefinition(name=name, is_active=is_active), context=context)
    for permission in permissions:
        role = await crud_roles.assign_permission(role=role, permission=permission, context=context)
    return role


async def _add_admin_role(context: UserCtx) -> Role:
    """Create a new `admin` role holding every built-in permission the database has."""
    built_in = [permission.value for permission in Permissions]
    permissions = await context.session.scalars(select(Permission).where(Permission.name.in_(built_in)))
    return await _add_role(context, name=ADMIN_ROLE, is_active=True, permissions=permissions.all())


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

        for role_name in role_names:
            await crud_roles.assign_user(role=created_roles[role_name], user=user, context=admin_context)

        return await load_user(admin_context.session, user.id)

    return _create_user


@pytest.fixture
def role_factory(admin_context: UserCtx) -> RoleFactory:
    """
    Return an async factory of test roles, created through ``crud_roles`` in the session of `admin_context`.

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
        created = [
            await crud_permissions.create(obj_in=PermissionDefinition(name=permission), context=admin_context)
            for permission in names
        ]
        role = await _add_role(admin_context, name=name, is_active=is_active, permissions=created)
        return await load_role(admin_context.session, role.id)

    return _create_role


@pytest.fixture
def permission_factory(admin_context: UserCtx) -> PermissionFactory:
    """
    Return an async factory of test permissions, created through ``crud_permissions`` in the session of `admin_context`.

    Example:
        async def test_permission_creation(permission_factory):
            permission = await permission_factory(name="posts:read")
            custom_perm = await permission_factory(name="custom:action")

    """

    async def _create_permission(*, name: str = "test_permission") -> Permission:
        """Create a test permission with the specified name."""
        return await crud_permissions.create(obj_in=PermissionDefinition(name=name), context=admin_context)

    return _create_permission
