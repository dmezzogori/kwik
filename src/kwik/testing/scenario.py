"""
Fluent Scenario Builder for enhanced testing infrastructure.

This module provides a fluent API for creating complex test scenarios with users,
roles, permissions, and other entities in a declarative, chainable manner.

``build`` is a coroutine. The users it returns come loaded with their roles and the roles' permissions, the roles with
their permissions, so they can be read without another query.

The users take the values that the fixture `kwik_user_columns` has for columns of the application; `Scenario` says when.

Example usage:
    from kwik.testing.scenario import Scenario

    scenario = await (
        Scenario()
        .with_user(name="john", email="john@test.com", roles=["editor"])
        .with_user(name="jane", admin=True)
        .with_role("editor", permissions=["posts:read", "posts:write"])
        .build(session=session, admin_user=admin_user)
    )

    # Access created entities
    john = scenario.users["john"]
    jane = scenario.users["jane"]
    editor_role = scenario.roles["editor"]
"""

from contextlib import contextmanager
from dataclasses import dataclass, field
from typing import TYPE_CHECKING

from kwik.core.enum import Permissions
from kwik.crud import Context, crud_permissions, crud_roles, crud_users
from kwik.crud._values import refuse_columns_for, with_columns
from kwik.models._registry import declared
from kwik.schemas import PermissionDefinition, RoleDefinition, UserRegistration
from kwik.testing._missing_users import refuse_without_models
from kwik.testing.seed import ADMIN_ROLE, add_admin_role, load_role, load_user

if TYPE_CHECKING:
    from collections.abc import Generator, Mapping

    from sqlalchemy.ext.asyncio import AsyncSession

    from kwik.models import PermissionColumns, RoleColumns, UserColumns

# The values of `kwik_user_columns`, the last for the test that runs: a `Scenario` is no fixture and cannot request it.
_columns_of_tests: list[Mapping[str, object]] = [{}]


@contextmanager
def columns_of_the_test(columns: Mapping[str, object]) -> Generator[None]:
    """Give the scenarios that are built in the block these values for their users."""
    _columns_of_tests.append(columns)
    try:
        yield
    finally:
        _columns_of_tests.pop()


@dataclass
class ScenarioResult:
    """Container for all entities created by a scenario build."""

    users: dict[str, UserColumns] = field(default_factory=dict)
    roles: dict[str, RoleColumns] = field(default_factory=dict)
    permissions: dict[str, PermissionColumns] = field(default_factory=dict)


@dataclass
class UserSpec:
    """Specification for creating a user in a scenario."""

    name: str
    surname: str = "Doe"
    email: str | None = None
    password: str = "testpassword123"  # noqa: S105
    is_active: bool = True
    admin: bool = False
    roles: list[str] = field(default_factory=list)
    columns: dict[str, object] = field(default_factory=dict)


@dataclass
class RoleSpec:
    """Specification for creating a role in a scenario."""

    name: str
    is_active: bool = True
    permissions: list[str] = field(default_factory=list)


class Scenario:
    """
    Fluent builder for creating complex test scenarios.

    Provides a chainable API for declaratively defining users, roles, and permissions
    with automatic relationship management and sensible defaults.

    The users have the values of the fixture `kwik_user_columns` when pytest has set that up for the test before the
    test begins, as it does for kwik's `session`, `concurrent_client`, `admin_user`, `regular_user` and factories. An
    override of `session` names it among its arguments, and a test with a session of its own asks for it with
    ``@pytest.mark.usefixtures("kwik_user_columns")``. A scenario has none in a fixture of a wider scope than a
    function, in an autouse fixture of a plugin that pytest loads before kwik's, and in a test that requests these
    fixtures only with ``request.getfixturevalue``: give them there with ``with_user(columns=...)``.
    """

    def __init__(self) -> None:
        """Initialize a new scenario builder with empty specifications."""
        self._user_specs: list[UserSpec] = []
        self._role_specs: list[RoleSpec] = []
        # A dict, not a set, for the order of the names.
        self._custom_permissions: dict[str, None] = {}

    def with_user(  # noqa: PLR0913
        self,
        *,
        name: str,
        surname: str = "Doe",
        email: str | None = None,
        password: str = "testpassword123",  # noqa: S107
        is_active: bool = True,
        admin: bool = False,
        roles: list[str] | None = None,
        columns: Mapping[str, object] | None = None,
    ) -> Scenario:
        """
        Add a user to the scenario.

        Args:
            name: User's first name (used as identifier)
            surname: User's surname (defaults to "Doe")
            email: User's email (auto-generated if None)
            password: User's password (defaults to "testpassword123")
            is_active: Whether user is active (defaults to True)
            admin: Whether user should have admin privileges (defaults to False)
            roles: List of role names to assign to user
            columns: Values for columns that the application has added to its users, by the names of their attributes.
                Over those of the fixture `kwik_user_columns`, name by name.

        Returns:
            Self for method chaining

        Example:
            scenario.with_user(name="john", email="john@test.com", roles=["editor"])

        """
        if email is None:
            email = f"{name.lower()}@test.com"

        user_roles = list(roles or [])
        if admin:
            user_roles.append(ADMIN_ROLE)

        self._user_specs.append(
            UserSpec(
                name=name,
                surname=surname,
                email=email,
                password=password,
                is_active=is_active,
                admin=admin,
                roles=user_roles,
                columns=dict(columns or {}),
            )
        )

        return self

    def with_admin_user(
        self,
        *,
        name: str = "admin",
        surname: str = "Admin",
        email: str | None = None,
        password: str = "adminpassword123",  # noqa: S107
    ) -> Scenario:
        """
        Add an admin user to the scenario (convenience method).

        Args:
            name: Admin user's name (defaults to "admin")
            surname: Admin user's surname (defaults to "Admin")
            email: Admin user's email (auto-generated if None)
            password: Admin user's password (defaults to "adminpassword123")

        Returns:
            Self for method chaining

        Example:
            scenario.with_admin_user(name="superadmin")

        """
        return self.with_user(
            name=name,
            surname=surname,
            email=email,
            password=password,
            admin=True,
        )

    def with_role(
        self,
        name: str,
        *,
        is_active: bool = True,
        permissions: list[str] | None = None,
    ) -> Scenario:
        """
        Add a role to the scenario.

        Args:
            name: Role name
            is_active: Whether role is active (defaults to True)
            permissions: List of permission names to assign to role

        Returns:
            Self for method chaining

        Example:
            scenario.with_role("editor", permissions=["posts:read", "posts:write"])

        """
        role_permissions = list(permissions or [])

        # Track custom permissions for creation
        for perm in role_permissions:
            self._custom_permissions[perm] = None

        self._role_specs.append(
            RoleSpec(
                name=name,
                is_active=is_active,
                permissions=role_permissions,
            )
        )

        return self

    async def build(self, *, session: AsyncSession, admin_user: UserColumns | None = None) -> ScenarioResult:  # noqa: C901, PLR0912
        """
        Build the scenario by creating all specified entities, and load them with their relationships.

        A permission that exists is used as it is, and admin users get the ``admin`` role that exists.

        Args:
            session: Database session to use for creation
            admin_user: Admin user to use for creating entities (required for roles/permissions)

        Returns:
            ScenarioResult containing all created entities: each user loaded with its roles and their permissions,
            each role with its permissions

        Raises:
            ValueError: If scenario configuration is invalid or admin_user is required but not provided
            DuplicatedEntityError: If a role of a name given to `with_role` exists
            TypeError: If a user has a value for what is no column that the application has added
            ModelNotDeclaredError: If the application has no class for kwik's tables

        """
        refuse_without_models("Scenario")
        result = ScenarioResult()
        admin_context = Context(session=session, user=admin_user) if admin_user else None
        no_user_context = Context(session=session, user=None)

        # Validate that admin operations are only requested when admin_user is provided
        needs_admin = (
            bool(self._custom_permissions)
            or bool(self._role_specs)
            or any(spec.admin or spec.roles for spec in self._user_specs)
        )

        if needs_admin and not admin_user:
            msg = "admin_user is required for scenarios with permissions, roles, admin users, or role assignments"
            raise ValueError(msg)

        # Before anything is written.
        given = [{**_columns_of_tests[-1], **spec.columns} for spec in self._user_specs]
        for columns in filter(None, given):
            refuse_columns_for(columns, declared.User, UserRegistration)

        # Create custom permissions first; one that exists, as the built-in ones do, is used as it is
        for permission_name in self._custom_permissions:
            permission = await crud_permissions.create_if_not_exist(
                obj_in=PermissionDefinition(name=permission_name),
                context=admin_context,
                filters={"name": permission_name},
            )
            result.permissions[permission_name] = permission

        # Create roles
        for role_spec in self._role_specs:
            role = await crud_roles.create(
                obj_in=RoleDefinition(
                    name=role_spec.name,
                    is_active=role_spec.is_active,
                ),
                context=admin_context,
            )
            result.roles[role_spec.name] = role

            # Assign permissions to role
            for permission_name in role_spec.permissions:
                if permission_name in result.permissions:
                    permission = result.permissions[permission_name]
                else:
                    # Try to find existing permission by enum
                    try:
                        perm_enum = Permissions(permission_name)
                        # Permission should exist from admin user setup
                        permission = await crud_permissions.get_by_name(
                            name=perm_enum.value,
                            context=admin_context,
                        )
                        if permission:
                            result.permissions[permission_name] = permission
                        else:
                            self._raise_permission_not_found(permission_name)
                    except ValueError:
                        self._raise_permission_not_found(permission_name)

                await crud_roles.assign_permission(
                    role=role,
                    permission=permission,
                    context=admin_context,
                )

        # Get the admin role if any admin users are specified
        if ADMIN_ROLE not in result.roles and any(spec.admin for spec in self._user_specs):
            result.roles[ADMIN_ROLE] = await add_admin_role(admin_context)

        # Create users using standard CRUD operations
        for user_spec, columns in zip(self._user_specs, given, strict=True):
            registration = UserRegistration(
                name=user_spec.name,
                surname=user_spec.surname,
                email=user_spec.email,
                password=user_spec.password,
                is_active=user_spec.is_active,
            )
            user = await crud_users.create(
                obj_in=with_columns(registration, declared.User, columns), context=no_user_context
            )
            result.users[user_spec.name] = user

            # Assign roles to user
            for role_name in user_spec.roles:
                if role_name in result.roles:
                    role = result.roles[role_name]
                    await crud_roles.assign_user(
                        role=role,
                        user=user,
                        context=admin_context,
                    )
                else:
                    msg = f"Role '{role_name}' not found for user '{user_spec.name}'"
                    raise ValueError(msg)

        # Load what the result holds explicitly: a relationship that is not loaded raises when read.
        for user_name, user in result.users.items():
            result.users[user_name] = await load_user(session, user.id)
        for role_name, role in result.roles.items():
            result.roles[role_name] = await load_role(session, role.id)

        return result

    def _raise_permission_not_found(self, permission_name: str) -> None:
        """Raise ValueError for permission not found."""
        msg = f"Permission '{permission_name}' not found"
        raise ValueError(msg)
