"""Tests for the Scenario builder in kwik.testing.scenario."""

from typing import TYPE_CHECKING
from unittest.mock import Mock, patch

import pytest
from sqlalchemy import select

from kwik.core.enum import Permissions
from kwik.crud import CRUDPermissions, CRUDRoles, CRUDUsers
from kwik.exceptions import DuplicatedEntityError
from kwik.models import UserRole
from kwik.schemas import RoleProfile
from kwik.testing import assert_max_queries, captured_statements
from kwik.testing.scenario import Scenario, ScenarioResult
from tests.app_models import Permission, User

if TYPE_CHECKING:
    from collections.abc import Callable

    from kwik.crud import UserCtx
    from kwik.database import KwikAsyncSession

MANY_PERMISSIONS = 8
EDITOR_PERMISSION = "posts:read"
ADMIN_ROLE = "admin"
NO_STATEMENTS = 0
ONE_HOLDER = 1
# With statements for each built-in permission of the admin role it takes more than fifty.
MAX_ADMIN_STATEMENTS = 25


class TestScenarioParameterHandling:
    """Test parameter handling in Scenario builder methods."""

    def test_with_user_email_auto_generation(self) -> None:
        """
        Test email auto-generation when email is None.

        This tests the code in scenario.py where email is auto-generated
        from the user's name when email=None.
        """
        scenario = Scenario()

        # Call with_user without providing email
        result_scenario = scenario.with_user(name="testuser")

        # Check that the email was auto-generated
        user_spec = result_scenario._user_specs[0]
        assert user_spec.email == "testuser@test.com"
        assert user_spec.name == "testuser"

    def test_with_user_admin_role_appending(self) -> None:
        """
        Test admin role appending when admin=True.

        This tests the code in scenario.py where "admin" role is appended
        to the roles list when admin=True.
        """
        scenario = Scenario()

        # Call with_user with admin=True and some existing roles
        result_scenario = scenario.with_user(name="adminuser", admin=True, roles=["editor", "viewer"])

        # Check that "admin" was appended to the roles
        user_spec = result_scenario._user_specs[0]
        assert user_spec.admin is True
        assert "admin" in user_spec.roles
        assert "editor" in user_spec.roles
        assert "viewer" in user_spec.roles
        expected_role_count = 3  # editor, viewer, admin
        assert len(user_spec.roles) == expected_role_count

    def test_with_user_admin_role_appending_empty_roles(self) -> None:
        """Test admin role appending when no existing roles."""
        scenario = Scenario()

        # Call with_user with admin=True and no roles
        result_scenario = scenario.with_user(name="adminuser", admin=True)

        # Check that "admin" was added to initially empty roles
        user_spec = result_scenario._user_specs[0]
        assert user_spec.admin is True
        assert user_spec.roles == ["admin"]

    def test_with_admin_user_convenience_method(self) -> None:
        """
        Test the with_admin_user convenience method.

        This tests the code in scenario.py where the with_admin_user method
        creates an admin user with default parameters.
        """
        scenario = Scenario()

        # Call with_admin_user with defaults
        result_scenario = scenario.with_admin_user()

        # Check that admin user was created with correct defaults
        user_spec = result_scenario._user_specs[0]
        assert user_spec.name == "admin"
        assert user_spec.surname == "Admin"
        assert user_spec.email == "admin@test.com"
        assert user_spec.password == "adminpassword123"
        assert user_spec.admin is True
        assert "admin" in user_spec.roles

    def test_with_admin_user_custom_parameters(self) -> None:
        """Test with_admin_user with custom parameters."""
        scenario = Scenario()

        # Call with_admin_user with custom parameters
        result_scenario = scenario.with_admin_user(
            name="superadmin", surname="Super", email="super@admin.com", password="superpass123"
        )

        # Check that custom parameters were used
        user_spec = result_scenario._user_specs[0]
        assert user_spec.name == "superadmin"
        assert user_spec.surname == "Super"
        assert user_spec.email == "super@admin.com"
        assert user_spec.password == "superpass123"
        assert user_spec.admin is True
        assert "admin" in user_spec.roles

    def test_with_role_custom_permission_tracking(self) -> None:
        """
        Test custom permission tracking in with_role.

        This tests the code in scenario.py where custom permissions
        are added to the _custom_permissions set.
        """
        scenario = Scenario()

        # Call with_role with custom permissions
        result_scenario = scenario.with_role(name="editor", permissions=["posts:read", "posts:write", "custom:action"])

        # Check that custom permissions were tracked
        assert "posts:read" in result_scenario._custom_permissions
        assert "posts:write" in result_scenario._custom_permissions
        assert "custom:action" in result_scenario._custom_permissions
        expected_custom_permission_count = 3
        assert len(result_scenario._custom_permissions) == expected_custom_permission_count

    def test_with_role_no_permissions(self) -> None:
        """Test with_role without permissions doesn't affect custom permissions."""
        scenario = Scenario()

        # Call with_role without permissions
        result_scenario = scenario.with_role(name="basic_role")

        # Check that no custom permissions were added
        assert len(result_scenario._custom_permissions) == 0

    def test_with_role_empty_permissions_list(self) -> None:
        """Test with_role with empty permissions list."""
        scenario = Scenario()

        # Call with_role with empty permissions list
        result_scenario = scenario.with_role(name="empty_role", permissions=[])

        # Check that no custom permissions were added
        assert len(result_scenario._custom_permissions) == 0


class TestScenarioBuilding:
    """Test scenario building functionality."""

    def test_scenario_chaining(self) -> None:
        """Test that scenario methods can be chained together."""
        scenario = (
            Scenario()
            .with_user(name="john", email="john@test.com")
            .with_user(name="jane", admin=True)
            .with_role("editor", permissions=["posts:read", "posts:write"])
            .with_admin_user(name="superadmin")
        )

        # Verify all specs were added
        expected_user_count = 3
        assert len(scenario._user_specs) == expected_user_count
        assert len(scenario._role_specs) == 1
        expected_custom_permission_count = 2
        assert len(scenario._custom_permissions) == expected_custom_permission_count

    def test_scenario_result_structure(self) -> None:
        """Test ScenarioResult dataclass structure."""
        result = ScenarioResult()

        # Verify empty defaults
        assert isinstance(result.users, dict)
        assert isinstance(result.roles, dict)
        assert isinstance(result.permissions, dict)
        assert len(result.users) == 0
        assert len(result.roles) == 0
        assert len(result.permissions) == 0


class TestScenarioValidationErrors:
    """Test validation error handling in Scenario builder."""

    async def test_build_missing_admin_user_for_permissions(
        self,
        session: KwikAsyncSession,
    ) -> None:
        """
        Test ValueError when admin_user is required but not provided for permissions.

        This tests the code in scenario.py where ValueError is raised
        when admin_user is None but permissions are defined.
        """
        scenario = Scenario().with_role("editor", permissions=["custom:permission"])

        # Try to build without admin_user (should fail)
        with pytest.raises(ValueError, match="admin_user is required for scenarios with permissions"):
            await scenario.build(session=session, admin_user=None)

    async def test_build_missing_admin_user_for_roles(
        self,
        session: KwikAsyncSession,
    ) -> None:
        """
        Test ValueError when admin_user is required but not provided for roles.

        This tests the code in scenario.py where ValueError is raised
        when admin_user is None but roles are defined.
        """
        scenario = Scenario().with_role("basic_role")

        # Try to build without admin_user (should fail)
        with pytest.raises(ValueError, match="admin_user is required for scenarios with permissions"):
            await scenario.build(session=session, admin_user=None)

    async def test_build_missing_admin_user_for_admin_users(
        self,
        session: KwikAsyncSession,
    ) -> None:
        """
        Test ValueError when admin_user is required but not provided for admin users.

        This tests the code in scenario.py where ValueError is raised
        when admin_user is None but admin users are specified.
        """
        scenario = Scenario().with_user(name="testadmin", admin=True)

        # Try to build without admin_user (should fail)
        with pytest.raises(ValueError, match="admin_user is required for scenarios with permissions"):
            await scenario.build(session=session, admin_user=None)

    async def test_build_missing_admin_user_for_user_roles(
        self,
        session: KwikAsyncSession,
    ) -> None:
        """
        Test ValueError when admin_user is required but not provided for user role assignments.

        This tests the code in scenario.py where ValueError is raised
        when admin_user is None but users have role assignments.
        """
        scenario = Scenario().with_user(name="testuser", roles=["editor"])

        # Try to build without admin_user (should fail)
        with pytest.raises(ValueError, match="admin_user is required for scenarios with permissions"):
            await scenario.build(session=session, admin_user=None)

    async def test_build_missing_role_for_user_assignment(
        self,
        session: KwikAsyncSession,
        admin_context: UserCtx,
    ) -> None:
        """
        Test ValueError when assigning non-existent role to user.

        This tests the code in scenario.py where ValueError is raised
        when trying to assign a role that doesn't exist to a user.
        """
        scenario = Scenario().with_user(name="testuser", roles=["nonexistent_role"])

        # Try to build with non-existent role (should fail)
        with pytest.raises(ValueError, match="Role 'nonexistent_role' not found for user 'testuser'"):
            await scenario.build(session=session, admin_user=admin_context.user)


class TestScenarioAutoCreationLogic:
    """Test auto-creation logic in Scenario builder."""

    # No `autospec`: on Python 3.14.0 it evaluates the annotations, which name what kwik imports for type checkers only.

    async def test_admin_role_auto_creation_for_admin_users(
        self,
        session: KwikAsyncSession,
        admin_context: UserCtx,
    ) -> None:
        """
        Test automatic admin role creation when admin users exist but no admin role.

        This tests the code in scenario.py where an admin role is automatically
        created when admin users are specified but no "admin" role exists.
        """
        # Mock the necessary CRUD operations
        # The CRUD objects are mocks, so the explicit loading of the result is mocked too.
        with (
            patch("kwik.testing.scenario.load_user"),
            patch("kwik.testing.scenario.load_role"),
            patch("kwik.testing.scenario.add_admin_role") as mock_add_admin_role,
            patch("kwik.testing.scenario.crud_roles", spec=CRUDRoles) as mock_crud_roles,
            patch("kwik.testing.scenario.crud_users", spec=CRUDUsers) as mock_crud_users,
        ):
            # Setup mocks
            mock_admin_role = mock_add_admin_role.return_value

            mock_user = Mock()
            mock_user.name = "adminuser"
            mock_crud_users.create.return_value = mock_user

            # Create scenario with admin user but no explicit admin role
            scenario = Scenario().with_user(name="adminuser", admin=True)

            # Build the scenario
            _result = await scenario.build(session=session, admin_user=admin_context.user)

            # Verify that admin role was auto-created, by the admin, and assigned
            mock_add_admin_role.assert_called_once()
            assert mock_add_admin_role.call_args.args[0].user is admin_context.user
            assert mock_crud_roles.assign_user.call_args.kwargs["role"] is mock_admin_role

    async def test_no_admin_role_auto_creation_when_admin_role_exists(
        self,
        session: KwikAsyncSession,
        admin_context: UserCtx,
    ) -> None:
        """
        Test that admin role is NOT auto-created when it already exists.

        This verifies that the admin role is created only when no admin role exists.
        """
        # Mock the necessary CRUD operations
        # The CRUD objects are mocks, so the explicit loading of the result is mocked too.
        with (
            patch("kwik.testing.scenario.load_user"),
            patch("kwik.testing.scenario.load_role"),
            patch("kwik.testing.scenario.add_admin_role") as mock_add_admin_role,
            patch("kwik.testing.scenario.crud_roles", spec=CRUDRoles) as mock_crud_roles,
            patch("kwik.testing.scenario.crud_permissions", spec=CRUDPermissions),
            patch("kwik.testing.scenario.crud_users", spec=CRUDUsers) as mock_crud_users,
        ):
            # Setup mocks
            mock_admin_role = Mock()
            mock_admin_role.name = "admin"
            mock_crud_roles.create.return_value = mock_admin_role

            mock_user = Mock()
            mock_user.name = "adminuser"
            mock_crud_users.create.return_value = mock_user

            # Create scenario with explicit admin role AND admin user
            scenario = Scenario().with_role("admin", is_active=True).with_user(name="adminuser", admin=True)

            # Build the scenario
            _result = await scenario.build(session=session, admin_user=admin_context.user)

            # Verify that admin role was only created once (the explicit one)
            assert mock_crud_roles.create.call_count == 1
            mock_add_admin_role.assert_not_called()

    async def test_no_admin_role_auto_creation_without_admin_users(
        self,
        session: KwikAsyncSession,
        admin_context: UserCtx,
    ) -> None:
        """
        Test that admin role is NOT auto-created when no admin users exist.

        This verifies that the admin role is created only when admin users exist.
        """
        # Mock the necessary CRUD operations
        # The CRUD objects are mocks, so the explicit loading of the result is mocked too.
        with (
            patch("kwik.testing.scenario.load_user"),
            patch("kwik.testing.scenario.load_role"),
            patch("kwik.testing.scenario.add_admin_role") as mock_add_admin_role,
            patch("kwik.testing.scenario.crud_roles", spec=CRUDRoles) as mock_crud_roles,
            patch("kwik.testing.scenario.crud_users", spec=CRUDUsers) as mock_crud_users,
        ):
            # Setup mocks
            mock_user = Mock()
            mock_user.name = "regularuser"
            mock_crud_users.create.return_value = mock_user

            # Create scenario with regular user (no admin users)
            scenario = Scenario().with_user(name="regularuser", admin=False)

            # Build the scenario
            _result = await scenario.build(session=session, admin_user=admin_context.user)

            # Verify that NO admin role was auto-created
            mock_crud_roles.create.assert_not_called()
            mock_add_admin_role.assert_not_called()


async def test_build_returns_users_and_roles_loaded(
    session: KwikAsyncSession,
    admin_context: UserCtx,
    count_statements: Callable[[], int],
) -> None:
    """The users come with their roles and the roles' permissions, the roles with their permissions, all loaded."""
    result = await (
        Scenario()
        .with_role("editor", permissions=[EDITOR_PERMISSION])
        .with_user(name="john", roles=["editor"])
        .with_admin_user(name="alice")
        .build(session=session, admin_user=admin_context.user)
    )

    before = count_statements()
    john_roles = {
        role.name: [permission.name for permission in role.permissions] for role in result.users["john"].roles
    }
    alice_roles = {
        role.name: {permission.name for permission in role.permissions} for role in result.users["alice"].roles
    }
    editor_permissions = [permission.name for permission in result.roles["editor"].permissions]
    editor_profile = RoleProfile.model_validate(result.roles["editor"])
    held_count = result.users["john"].roles[0].user_count
    assert count_statements() - before == NO_STATEMENTS

    assert john_roles == {"editor": [EDITOR_PERMISSION]}
    assert alice_roles == {ADMIN_ROLE: {member.value for member in Permissions}}
    assert editor_permissions == [EDITOR_PERMISSION]
    assert editor_profile.user_count == ONE_HOLDER
    assert held_count == ONE_HOLDER
    assert result.roles["editor"].creator_user_id == admin_context.user.id
    assert [permission.name for permission in result.permissions.values()] == [EDITOR_PERMISSION]


async def test_an_admin_is_built_with_few_statements(session: KwikAsyncSession, admin_user: User) -> None:
    """The permissions of the admin role are linked in one statement."""
    with assert_max_queries(session, MAX_ADMIN_STATEMENTS):
        await Scenario().with_admin_user(name="alice").build(session=session, admin_user=admin_user)


async def test_the_lists_of_the_caller_are_left_alone(session: KwikAsyncSession, admin_user: User) -> None:
    """The same list for an admin and another user does not make the other one an admin; a later change is ignored."""
    roles, permissions = ["editor"], [EDITOR_PERMISSION]
    scenario = (
        Scenario()
        .with_role("editor", permissions=permissions)
        .with_user(name="alice", admin=True, roles=roles)
        .with_user(name="john", roles=roles)
    )
    assert roles == ["editor"]
    roles.append("unknown")
    permissions.append("unknown")

    result = await scenario.build(session=session, admin_user=admin_user)

    assert {role.name for role in result.users["alice"].roles} == {"editor", ADMIN_ROLE}
    assert [role.name for role in result.users["john"].roles] == ["editor"]
    assert [permission.name for permission in result.roles["editor"].permissions] == [EDITOR_PERMISSION]


async def test_a_role_can_be_inactive(session: KwikAsyncSession, admin_user: User) -> None:
    """It grants nothing to the user that holds it."""
    result = await (
        Scenario()
        .with_role("former", is_active=False, permissions=[EDITOR_PERMISSION])
        .with_role("editor")
        .with_user(name="john", roles=["former", "editor"])
        .build(session=session, admin_user=admin_user)
    )

    assert {role.name: role.is_active for role in result.users["john"].roles} == {"former": False, "editor": True}
    assert not result.roles["former"].is_active
    assert result.users["john"].permissions == []


async def test_what_exists_is_used(session: KwikAsyncSession, admin_user: User) -> None:
    """A role gets the built-in permission of the name, and an admin user the role that the seeded admin has."""
    result = await (
        Scenario()
        .with_role("reader", permissions=[Permissions.user_read])
        .with_admin_user(name="alice")
        .build(session=session, admin_user=admin_user)
    )

    built_in = await session.scalars(select(Permission).where(Permission.name == Permissions.user_read))
    assert result.roles["reader"].permissions == [built_in.one()]
    holders = await session.scalars(
        select(UserRole.user_id).where(UserRole.role_id == result.roles[ADMIN_ROLE].id).order_by(UserRole.id)
    )
    assert holders.all() == [admin_user.id, result.users["alice"].id]


async def test_a_permission_written_with_capitals_is_used_again(session: KwikAsyncSession, admin_user: User) -> None:
    """The permission is stored in lower case, and the result has it under the name that the test writes."""
    built = [
        await Scenario().with_role(name, permissions=["Docs:Read"]).build(session=session, admin_user=admin_user)
        for name in ("first", "second")
    ]

    first, second = (scenario.permissions["Docs:Read"] for scenario in built)
    assert first is second
    assert [permission.name for permission in built[1].roles["second"].permissions] == ["docs:read"]


async def test_a_role_of_a_name_that_exists_is_refused(session: KwikAsyncSession, admin_user: User) -> None:
    """The role `admin` exists from the seed on."""
    with pytest.raises(DuplicatedEntityError):
        await Scenario().with_role(ADMIN_ROLE).build(session=session, admin_user=admin_user)


async def test_permissions_are_created_in_the_order_of_their_names_in_the_scenario(
    session: KwikAsyncSession, admin_user: User
) -> None:
    """Each run gives them the same order, whatever the process hashes a text to."""
    names = [f"scenario:{number}" for number in range(MANY_PERMISSIONS)]

    result = await (
        Scenario()
        .with_role("first", permissions=names)
        .with_role("second", permissions=names[:1])
        .build(session=session, admin_user=admin_user)
    )

    assert list(result.permissions) == names
    ids = [permission.id for permission in result.permissions.values()]
    assert ids == sorted(ids)


async def test_a_wrong_name_of_a_column_is_refused_before_anything_is_sent(
    session: KwikAsyncSession, admin_user: User
) -> None:
    """Also when it is that of the last user, so that nothing of the scenario is there."""
    scenario = (
        Scenario()
        .with_role("editor", permissions=[EDITOR_PERMISSION])
        .with_user(name="anna")
        .with_user(name="ben", columns={"nmae": EDITOR_PERMISSION})
    )

    with captured_statements(session.get_bind()) as statements, pytest.raises(TypeError) as caught:
        await scenario.build(session=session, admin_user=admin_user)

    assert str(caught.value) == f"{User.__name__} has no column for: nmae"
    assert statements == []
