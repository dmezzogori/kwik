"""Tests for factory fixtures in kwik.testing.fixtures.factories."""

from typing import TYPE_CHECKING

import pytest
from sqlalchemy import func, inspect, select

from kwik._security_core import check_password
from kwik.core.enum import Permissions
from kwik.exceptions import DuplicatedEntityError
from kwik.models import RolePermission, UserRole
from kwik.schemas import RoleProfile
from kwik.testing import assert_max_queries, captured_statements
from tests.app_models import Permission, Role, User
from tests.test_api_table import load_table

if TYPE_CHECKING:
    from kwik.crud import UserCtx
    from kwik.database import KwikAsyncSession
    from kwik.testing.fixtures.factories import PermissionFactory, RoleFactory, UserFactory

DEFAULT_PASSWORD = "testpassword123"
ADMIN_ROLE = "admin"
ONE_ASSIGNMENT = 1
CALLS = 3
# The admin of the plugin, who has the role already, and the one that the factory adds.
ADMINS = 2
# An admin has a role with every built-in permission. With statements for each of those it takes more than fifty.
MAX_ADMIN_STATEMENTS = 25


class TestUserFactory:
    """Test the user_factory fixture functionality."""

    async def test_user_factory_basic_creation(
        self,
        user_factory: UserFactory,
    ) -> None:
        """Test basic user creation with default parameters."""
        _user = await user_factory()

        assert _user.name == "testuser"
        assert _user.surname == "testsurname"
        assert _user.email == "testuser@test.com"
        assert _user.is_active is True

    async def test_user_factory_custom_parameters(
        self,
        user_factory: UserFactory,
    ) -> None:
        """Test user creation with custom parameters."""
        _user = await user_factory(
            name="john",
            surname="doe",
            email="john.doe@custom.com",
            password="custompass123",
            is_active=False,
        )

        assert _user.name == "john"
        assert _user.surname == "doe"
        assert _user.email == "john.doe@custom.com"
        assert _user.is_active is False

    async def test_user_factory_email_auto_generation(
        self,
        user_factory: UserFactory,
    ) -> None:
        """Test automatic email generation when email is None."""
        _user = await user_factory(name="alice", email=None)

        assert _user.name == "alice"
        assert _user.email == "alice@test.com"

    async def test_user_factory_admin_context_path(
        self,
        user_factory: UserFactory,
        admin_context: UserCtx,
    ) -> None:
        """
        Test that admin context is used when creating admin users or users with roles.

        An admin user gets the `admin` role, which holds every built-in permission, assigned by the admin of
        `admin_context`, in its session.
        """
        _user = await user_factory(name="testadmin", admin=True)

        # The user has the defaults the factory passes on
        assert _user.name == "testadmin"
        assert _user.surname == "testsurname"
        assert _user.email == "testadmin@test.com"
        assert _user.is_active is True
        assert await check_password(DEFAULT_PASSWORD, _user.hashed_password)
        assert _user in admin_context.session

        # Its role is the one of the admin of `admin_context`, who assigned it, with every permission
        assert [role.name for role in _user.roles] == [ADMIN_ROLE]
        role = _user.roles[0]
        assert role.creator_user_id == admin_context.user.id
        assert RoleProfile.model_validate(role).user_count == ADMINS
        assert {permission.name for permission in role.permissions} == {member.value for member in Permissions}
        link_creators = await admin_context.session.scalars(
            select(UserRole.creator_user_id).where(UserRole.user_id == _user.id)
        )
        assert link_creators.all() == [admin_context.user.id]

    async def test_user_factory_adds_an_admin_with_few_statements(
        self, user_factory: UserFactory, session: KwikAsyncSession
    ) -> None:
        """The permissions of the role are linked in one statement."""
        with assert_max_queries(session, MAX_ADMIN_STATEMENTS):
            await user_factory(name="testadmin", admin=True)

    async def test_user_factory_roles_context_path(
        self,
        user_factory: UserFactory,
        admin_context: UserCtx,
    ) -> None:
        """
        Test that admin context is used when creating users with roles.

        The factory assigns only the roles it creates itself, so a role it did not create is refused by name, as the
        1.x factory refuses it, before anything is inserted. A role it does create, `admin`, is assigned by the admin
        of `admin_context`, and the other arguments pass through to the user.
        """
        session = admin_context.session
        users_before = await session.scalar(select(func.count(User.id)))
        roles_before = await session.scalar(select(func.count(Role.id)))
        assignments_before = await session.scalar(select(func.count(UserRole.id)))

        with pytest.raises(ValueError, match="Role 'editor' not found for user 'roleduser'"):
            await user_factory(name="roleduser", admin=False, roles=["editor", "viewer"])

        # Nothing was created for the refused call
        assert await session.scalar(select(func.count(User.id))) == users_before
        assert await session.scalar(select(func.count(Role.id))) == roles_before
        assert await session.scalar(select(func.count(UserRole.id))) == assignments_before

        _user = await user_factory(name="roleduser", admin=True, roles=[ADMIN_ROLE])

        assert _user.name == "roleduser"
        assert _user.surname == "testsurname"
        assert _user.email == "roleduser@test.com"
        assert _user.is_active is True
        assert await check_password(DEFAULT_PASSWORD, _user.hashed_password)
        assert [role.name for role in _user.roles] == [ADMIN_ROLE]
        link_creators = await session.scalars(select(UserRole.creator_user_id).where(UserRole.user_id == _user.id))
        assert link_creators.all() == [admin_context.user.id]

    async def test_user_factory_assigns_a_role_named_twice_once(
        self,
        user_factory: UserFactory,
        admin_context: UserCtx,
    ) -> None:
        """A role named in `roles` and implied by `admin=True` is assigned once, as 1.x assigns roles idempotently."""
        _user = await user_factory(name="twiceadmin", admin=True, roles=[ADMIN_ROLE, ADMIN_ROLE])

        assignments = await admin_context.session.scalar(
            select(func.count(UserRole.id)).where(UserRole.user_id == _user.id)
        )
        assert assignments == ONE_ASSIGNMENT
        assert [role.name for role in _user.roles] == [ADMIN_ROLE]

    async def test_user_factory_no_admin_context_path(
        self,
        user_factory: UserFactory,
        admin_context: UserCtx,
    ) -> None:
        """
        Test that no-user context is used for regular users without admin or roles.

        The user is created in the session of `admin_context`, and nothing else is: no role and no assignment.
        """
        roles_before = await admin_context.session.scalar(select(func.count(Role.id)))

        _user = await user_factory(name="regularuser", admin=False, roles=None)

        assert _user in admin_context.session
        assert _user.roles == []
        assert await admin_context.session.scalar(select(func.count(Role.id))) == roles_before
        assignments = await admin_context.session.scalar(
            select(func.count(UserRole.id)).where(UserRole.user_id == _user.id)
        )
        assert assignments == 0


class TestRoleFactory:
    """Test the role_factory fixture functionality."""

    async def test_role_factory_basic_creation(
        self,
        role_factory: RoleFactory,
    ) -> None:
        """Test basic role creation with default parameters."""
        _role = await role_factory()

        assert _role.name == "test_role"
        assert _role.is_active is True

    async def test_role_factory_without_a_name_works_again(self, role_factory: RoleFactory) -> None:
        """The first role has the default name, and each later one a name that no role has."""
        await role_factory(name="test_role_2")

        names = [(await role_factory()).name for _ in range(CALLS)]

        assert names[0] == "test_role"
        assert len({*names, "test_role_2"}) == CALLS + 1

    async def test_role_factory_custom_parameters(
        self,
        role_factory: RoleFactory,
        admin_context: UserCtx,
    ) -> None:
        """Test role creation with custom parameters."""
        _role = await role_factory(
            name="editor",
            is_active=False,
            permissions=["posts:read", "posts:write"],
        )

        assert _role.name == "editor"
        assert _role.is_active is False
        assert sorted(permission.name for permission in _role.permissions) == ["posts:read", "posts:write"]
        assert _role.creator_user_id == admin_context.user.id
        # The role comes with its user count loaded, so it serializes as a role profile.
        assert RoleProfile.model_validate(_role).user_count == 0
        link_creators = await admin_context.session.scalars(
            select(RolePermission.creator_user_id).where(RolePermission.role_id == _role.id)
        )
        assert set(link_creators.all()) == {admin_context.user.id}

    async def test_role_factory_shares_the_permissions_of_a_name(self, role_factory: RoleFactory) -> None:
        """Two roles with a permission of one name hold the same one, and a built-in one is the one that exists."""
        names = ["posts:read", Permissions.user_read]
        first = await role_factory(name="first", permissions=names)
        second = await role_factory(name="second", permissions=names)

        assert {permission.id for permission in first.permissions} == {
            permission.id for permission in second.permissions
        }
        assert {permission.name for permission in first.permissions} == set(names)

    async def test_role_factory_uses_a_permission_written_with_capitals_again(self, role_factory: RoleFactory) -> None:
        """The permission is stored in lower case, and is found by the name that the test writes."""
        first = await role_factory(name="first", permissions=["Docs:Read"])
        second = await role_factory(name="second", permissions=["Docs:Read"])

        assert [permission.name for permission in first.permissions] == ["docs:read"]
        assert [permission.id for permission in second.permissions] == [first.permissions[0].id]

    async def test_role_factory_refuses_a_name_that_exists(self, role_factory: RoleFactory) -> None:
        """A second role of the name is not made."""
        await role_factory(name="editor")

        with pytest.raises(DuplicatedEntityError):
            await role_factory(name="editor")


class TestPermissionFactory:
    """Test the permission_factory fixture functionality."""

    async def test_permission_factory_basic_creation(
        self,
        permission_factory: PermissionFactory,
    ) -> None:
        """Test basic permission creation with default parameters."""
        _permission = await permission_factory()

        assert _permission.name == "test_permission"

    async def test_permission_factory_without_a_name_works_again(self, permission_factory: PermissionFactory) -> None:
        """The first permission has the default name, and each later one a name that no permission has."""
        await permission_factory(name="test_permission_2")

        names = [(await permission_factory()).name for _ in range(CALLS)]

        assert names[0] == "test_permission"
        assert len({*names, "test_permission_2"}) == CALLS + 1

    async def test_permission_factory_custom_name(
        self,
        permission_factory: PermissionFactory,
        admin_context: UserCtx,
    ) -> None:
        """Test permission creation with custom name."""
        _permission = await permission_factory(name="custom:action")

        assert _permission.name == "custom:action"
        assert _permission.creator_user_id == admin_context.user.id


@pytest.mark.parametrize(
    ("factory", "model", "arguments"),
    [
        ("user_factory", User, {"admin": True}),
        ("role_factory", Role, {"permissions": ["kwik-test:read"]}),
        ("permission_factory", Permission, {}),
    ],
)
async def test_a_wrong_name_of_a_column_is_refused_before_anything_is_sent(
    request: pytest.FixtureRequest,
    session: KwikAsyncSession,
    factory: str,
    model: type,
    arguments: dict[str, object],
) -> None:
    """The error names it and the class. Nothing of what the factory makes on the way is there then."""
    make = request.getfixturevalue(factory)

    with captured_statements(session.get_bind()) as statements, pytest.raises(TypeError) as caught:
        await make(**arguments, nmae=DEFAULT_PASSWORD)

    assert str(caught.value) == f"{model.__name__} has no column for: nmae"
    assert statements == []


def loaded_relationships(instance: object, seen: frozenset[object] = frozenset()) -> set[str]:
    """Return the relationships loaded with an object, and with what these give: each by the path to it."""
    state, found = inspect(instance), set[str]()
    for name in {*state.mapper.relationships.keys()} - state.unloaded:
        value = getattr(instance, name)
        found.add(name)
        for one in value if isinstance(value, list) else [value]:
            if one is not None and one not in seen:
                found |= {f"{name}.{path}" for path in loaded_relationships(one, seen | {instance})}
    return found


async def test_api_table_names_what_the_factories_load(
    user_factory: UserFactory, role_factory: RoleFactory, permission_factory: PermissionFactory
) -> None:
    """The migration tool reports a read of any other relationship, which raises."""
    made = {
        "user_factory": await user_factory(admin=True),
        "role_factory": await role_factory(permissions=["test_loaded"]),
        "permission_factory": await permission_factory(name="test_given"),
    }
    said = {row["name"]: set(row["loads"]) for row in load_table()["fixture"] if "loads" in row}
    assert {name: loaded_relationships(one) for name, one in made.items()} == said
