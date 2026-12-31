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

from itertools import count
from typing import TYPE_CHECKING, Any

import pytest
from sqlalchemy import select

from kwik.crud import Context, crud_permissions, crud_roles, crud_users
from kwik.models._registry import declared
from kwik.schemas import PermissionDefinition, RoleDefinition, UserRegistration
from kwik.testing.seed import ADMIN_ROLE, add_admin_role, load_role, load_user

if TYPE_CHECKING:
    from collections.abc import Callable, Coroutine

    from sqlalchemy.ext.asyncio import AsyncSession

    from kwik.crud import UserCtx
    from kwik.models import PermissionColumns, RoleColumns, UserColumns

__all__ = ["permission_factory", "role_factory", "user_factory"]

type UserFactory = Callable[..., Coroutine[Any, Any, UserColumns]]
type RoleFactory = Callable[..., Coroutine[Any, Any, RoleColumns]]
type PermissionFactory = Callable[..., Coroutine[Any, Any, PermissionColumns]]

# The number in the second name that a factory makes up.
_SECOND = 2


async def _free_name(session: AsyncSession, model: type[RoleColumns | PermissionColumns], default: str) -> str:
    """Return `default`, or where a row of `model` has it, `default` with the first number from two on that is free."""
    taken = set(await session.scalars(select(model.name).where(model.name.startswith(default, autoescape=True))))
    if default not in taken:
        return default
    return next(name for number in count(_SECOND) if (name := f"{default}_{number}") not in taken)


@pytest.fixture
def user_factory(admin_context: UserCtx) -> UserFactory:
    """
    Return an async factory of test users, created through ``crud_users`` in the session of `admin_context`.

    ``admin=True`` assigns the ``admin`` role, which holds every built-in permission, to the user, once however often
    ``roles`` names it too; the role is created when there is none. The factory assigns no other role: another name in
    ``roles`` raises ``ValueError``, as in 1.x, before anything is inserted.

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
    ) -> UserColumns:
        """Create a test user with the specified parameters."""
        if email is None:
            email = f"{name.lower()}@test.com"

        # Each role once, refused before anything is inserted when the factory does not assign it.
        role_names = list(dict.fromkeys([*(roles or []), *([ADMIN_ROLE] if admin else [])]))
        for role_name in role_names:
            if role_name != ADMIN_ROLE or not admin:
                msg = f"Role '{role_name}' not found for user '{name}'"
                raise ValueError(msg)

        assigned_roles = {ADMIN_ROLE: await add_admin_role(admin_context)} if admin else {}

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
            await crud_roles.assign_user(role=assigned_roles[role_name], user=user, context=admin_context)

        return await load_user(admin_context.session, user.id)

    return _create_user


@pytest.fixture
def role_factory(admin_context: UserCtx) -> RoleFactory:
    """
    Return an async factory of test roles, created through ``crud_roles`` in the session of `admin_context`.

    The role holds a permission for each name in ``permissions``, created when there is none of the name. Its ``name``
    must be a new one, as ``crud_roles.create`` asks. Without it the first role is ``test_role``, and later ones are
    ``test_role_2`` and so on.

    Example:
        async def test_role_creation(role_factory):
            role = await role_factory(name="editor", permissions=["posts:read", "posts:write"])
            admin_role = await role_factory(name="admin", is_active=True)

    """

    async def _create_role(
        *,
        name: str | None = None,
        is_active: bool = True,
        permissions: list[str] | None = None,
    ) -> RoleColumns:
        """Create a test role with the specified parameters."""
        if name is None:
            name = await _free_name(admin_context.session, declared.Role, "test_role")
        names = dict.fromkeys(permissions or [])  # each name once, in order
        held = [
            await crud_permissions.create_if_not_exist(
                obj_in=PermissionDefinition(name=permission), context=admin_context, filters={"name": permission}
            )
            for permission in names
        ]
        role = await crud_roles.create(obj_in=RoleDefinition(name=name, is_active=is_active), context=admin_context)
        for permission in held:
            await crud_roles.assign_permission(role=role, permission=permission, context=admin_context)
        return await load_role(admin_context.session, role.id)

    return _create_role


@pytest.fixture
def permission_factory(admin_context: UserCtx) -> PermissionFactory:
    """
    Return an async factory of test permissions, created through ``crud_permissions`` in the session of `admin_context`.

    The ``name`` must be a new one, as ``crud_permissions.create`` asks. Without it the first permission is
    ``test_permission``, and later ones are ``test_permission_2`` and so on.

    Example:
        async def test_permission_creation(permission_factory):
            permission = await permission_factory(name="posts:read")
            custom_perm = await permission_factory(name="custom:action")

    """

    async def _create_permission(*, name: str | None = None) -> PermissionColumns:
        """Create a test permission with the specified name."""
        if name is None:
            name = await _free_name(admin_context.session, declared.Permission, "test_permission")
        return await crud_permissions.create(obj_in=PermissionDefinition(name=name), context=admin_context)

    return _create_permission
