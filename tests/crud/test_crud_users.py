"""Tests for user CRUD operations."""

from typing import TYPE_CHECKING

import pytest
from pydantic import field_serializer
from sqlalchemy import Integer, String
from sqlalchemy.orm import DeclarativeBase, mapped_column, synonym

from kwik.core.enum import Permissions
from kwik.crud import CRUDUsers, NoUserCtx, crud_users
from kwik.crud import users as users_module
from kwik.exceptions import (
    AuthenticationFailedError,
    DuplicatedEntityError,
    EntityNotFoundError,
    InactiveUserError,
    UserNotFoundError,
)
from kwik.models import RolePermission, UserRole
from kwik.schemas import RoleProfile, UserPasswordChange, UserProfileUpdate, UserRegistration
from kwik.security import verify_password
from kwik.testing import assert_max_queries, using

if TYPE_CHECKING:
    from collections.abc import Callable

    from sqlalchemy.orm import MappedColumn, MapperProperty

    from kwik.crud import UserCtx
    from kwik.database import KwikAsyncSession
    from kwik.testing.fixtures.factories import RoleFactory, UserFactory
    from tests.app_models import Role, User

ACTIVE_PERMISSION = "reports:read"
INACTIVE_PERMISSION = "reports:write"
ACTIVE_ROLE = "reporter"
INACTIVE_ROLE = "former-reporter"
UNKNOWN_EMAIL = "nonexistent@example.com"
GIVEN_EMAIL = "Anna@Example.COM"
STORED_EMAIL = "Anna@example.com"
ONE_PASSWORD = "the-password-of-one"
UNKNOWN_PASSWORD = "anypassword"
ONE_STATEMENT = 1
ONE_HOLDER = 1
SHARED_PERMISSION = "reports:export"
FIRST_ONLY_PERMISSION = "reports:print"
SECOND_ONLY_PERMISSION = "reports:archive"


async def _assign(*, context: UserCtx, user: User, role: Role) -> None:
    """Assign `role` to `user` with a direct insert, recorded as made by the context's user."""
    context.session.add(UserRole(user_id=user.id, role_id=role.id, creator_user_id=context.user.id))
    await context.session.flush()


async def _link(*, session: KwikAsyncSession, role: Role, permission_id: int, creator_user_id: int) -> None:
    """Link the permission `permission_id` to `role` with a direct insert."""
    session.add(RolePermission(role_id=role.id, permission_id=permission_id, creator_user_id=creator_user_id))
    await session.flush()


class _WrittenError(Exception):
    """Ends a creation with the values that it was going to write."""


class TestUserCRUD:
    """Test cases for user CRUD operations."""

    async def test_create_user(self, user_factory: UserFactory) -> None:
        """Test creating a new user."""
        created_user = await user_factory(
            name="Test",
            surname="User",
            email="test@example.com",
            password="testpassword123",
            is_active=True,
        )

        assert created_user.id is not None
        assert created_user.name == "Test"
        assert created_user.surname == "User"
        assert created_user.email == "test@example.com"
        assert created_user.is_active is True
        assert created_user.hashed_password != "testpassword123"  # Should be hashed

    async def test_a_serializer_of_a_registration_counts(self, no_user_context: NoUserCtx) -> None:
        """The row has what the serializer gives, and the hash of the password as it was sent."""

        class Shouting(UserRegistration):
            @field_serializer("name")
            def _shout(self, value: str) -> str:
                return value.upper()

            @field_serializer("password")
            def _hide(self, _value: str) -> str:
                return UNKNOWN_PASSWORD

        registration = Shouting(name="Anna", surname="Rossi", email=STORED_EMAIL, password=ONE_PASSWORD)

        created = await crud_users.create(obj_in=registration, context=no_user_context)

        assert (created.name, created.surname) == ("ANNA", "Rossi")
        assert verify_password(ONE_PASSWORD, created.hashed_password)

    async def test_create_user_duplicate_email_raises_error(self, no_user_context: NoUserCtx) -> None:
        """Test that creating a user with duplicate email raises an error."""
        # Create first user
        user_data = UserRegistration(
            name="Test1",
            surname="User1",
            email="test@example.com",
            password="testpassword123",
        )
        await crud_users.create(obj_in=user_data, context=no_user_context)

        # Try to create second user with same email
        with pytest.raises(DuplicatedEntityError):
            await crud_users.create(obj_in=user_data, context=no_user_context)

    @pytest.mark.parametrize("password", [mapped_column(String), synonym("hashed_password")])
    async def test_the_password_itself_is_never_written(
        self, no_user_context: NoUserCtx, password: MapperProperty[str] | MappedColumn[str]
    ) -> None:
        """Also where the class of the application has a column with the name of the field, or a synonym."""

        class Base(DeclarativeBase): ...

        def note(_self: object, **values: str) -> None:
            raise _WrittenError(values)

        columns = {
            "__tablename__": "users",
            "__init__": note,
            "id": mapped_column(Integer, primary_key=True),
            "email": mapped_column(String),
            "hashed_password": mapped_column(String),
            "password": password,
        }
        crud = CRUDUsers()
        crud.model = type("OldUser", (Base,), columns)
        somebody = UserRegistration(name="Anna", surname="Rossi", email=STORED_EMAIL, password=ONE_PASSWORD)

        with pytest.raises(_WrittenError) as caught:
            await crud.create(obj_in=somebody, context=no_user_context)

        (values,) = caught.value.args
        assert values.keys() == {"email", "hashed_password"}
        assert verify_password(ONE_PASSWORD, values["hashed_password"])

    async def test_get_user_by_id(self, no_user_context: NoUserCtx, user_factory: UserFactory) -> None:
        """Test getting a user by ID."""
        # Create a test user
        user = await user_factory()

        # Get the user by ID
        retrieved_user = await crud_users.get(entity_id=user.id, context=no_user_context)

        assert retrieved_user is not None
        assert retrieved_user.id == user.id
        assert retrieved_user.email == user.email

    async def test_get_user_by_nonexistent_id_returns_none(self, no_user_context: NoUserCtx) -> None:
        """Test getting a user by non-existent ID returns None."""
        retrieved_user = await crud_users.get(entity_id=99999, context=no_user_context)
        assert retrieved_user is None

        with pytest.raises(EntityNotFoundError):
            await crud_users.get_if_exist(entity_id=99999, context=no_user_context)

    async def test_get_user_by_email(self, no_user_context: NoUserCtx, user_factory: UserFactory) -> None:
        """Test getting a user by email."""
        # Create a test user
        user = await user_factory()

        # Get the user by email
        retrieved_user = await crud_users.get_by_email(email=user.email, context=no_user_context)

        assert retrieved_user is not None
        assert retrieved_user.id == user.id
        assert retrieved_user.email == user.email

    async def test_get_user_by_nonexistent_email_returns_none(self, no_user_context: NoUserCtx) -> None:
        """Test getting a user by non-existent email returns None."""
        retrieved_user = await crud_users.get_by_email(email=UNKNOWN_EMAIL, context=no_user_context)
        assert retrieved_user is None

    async def test_create_if_not_exist_finds_the_email_as_it_was_given(self, no_user_context: NoUserCtx) -> None:
        """The schema writes the domain in lower case, and the filter has it as the caller wrote it."""
        obj_in = UserRegistration(name="a", surname="b", email=GIVEN_EMAIL, password=ONE_PASSWORD)
        filters = {"email": GIVEN_EMAIL}

        created = await crud_users.create_if_not_exist(obj_in=obj_in, filters=filters, context=no_user_context)
        found = await crud_users.create_if_not_exist(obj_in=obj_in, filters=filters, context=no_user_context)

        assert created.email == STORED_EMAIL
        assert found.id == created.id

    @pytest.mark.parametrize("email", ["no email", None])
    async def test_create_if_not_exist_with_a_filter_that_is_no_email(
        self, no_user_context: NoUserCtx, email: str
    ) -> None:
        """The schema refuses it, and it finds nobody."""
        obj_in = UserRegistration(name="a", surname="b", email=GIVEN_EMAIL, password=ONE_PASSWORD)

        created = await crud_users.create_if_not_exist(
            obj_in=obj_in, filters={"email": email}, context=no_user_context, raise_on_error=True
        )

        assert created.email == STORED_EMAIL

    async def test_create_if_not_exist_prefers_the_email_as_it_was_given(
        self, session: KwikAsyncSession, no_user_context: NoUserCtx, user_factory: UserFactory
    ) -> None:
        """A row that did not come through the schema can have capitals in the domain, beside one without."""
        await user_factory(email=STORED_EMAIL)
        other = await user_factory(email=UNKNOWN_EMAIL)
        other.email = GIVEN_EMAIL
        await session.flush()

        found = await crud_users.create_if_not_exist(
            obj_in=UserRegistration(name="a", surname="b", email=GIVEN_EMAIL, password=ONE_PASSWORD),
            filters={"email": GIVEN_EMAIL},
            context=no_user_context,
        )

        assert found.id == other.id

    async def test_update_user(self, no_user_context: NoUserCtx, user_factory: UserFactory) -> None:
        """Test updating a user."""
        # Create a test user
        user = await user_factory()

        # Update the user
        update_data = UserProfileUpdate(
            name="updated_name",
            surname="updated_surname",
            email="updated@example.com",
            is_active=False,
        )
        updated_user = await crud_users.update(entity_id=user.id, obj_in=update_data, context=no_user_context)

        assert updated_user.id == user.id
        assert updated_user.name == "updated_name"
        assert updated_user.surname == "updated_surname"
        assert updated_user.email == "updated@example.com"
        assert updated_user.is_active is False

    async def test_get_if_exist_with_existing_user(self, no_user_context: NoUserCtx, user_factory: UserFactory) -> None:
        """Test get_if_exist with an existing user."""
        # Create a test user
        user = await user_factory()

        # Get the user using get_if_exist
        retrieved_user = await crud_users.get_if_exist(entity_id=user.id, context=no_user_context)

        assert retrieved_user.id == user.id

    async def test_get_if_exist_with_nonexistent_user_raises_error(self, no_user_context: NoUserCtx) -> None:
        """Test get_if_exist with non-existent user raises NotFound."""
        with pytest.raises(EntityNotFoundError):
            await crud_users.get_if_exist(entity_id=99999, context=no_user_context)

    async def test_get_multi_users(self, no_user_context: NoUserCtx, user_factory: UserFactory) -> None:
        """Test getting multiple users with pagination."""
        # Get current user count first
        initial_count, _ = await crud_users.get_multi(skip=0, limit=100, context=no_user_context)

        # Test constants
        test_users = 5
        page_limit = 3
        expected_total = initial_count + test_users

        # Create multiple test users
        users = []
        for i in range(test_users):
            user = await user_factory(email=f"user{i}@example.com", name=f"User{i}")
            users.append(user)

        # Get multiple users
        count, retrieved_users = await crud_users.get_multi(skip=0, limit=page_limit, context=no_user_context)

        assert count == expected_total  # Total count
        assert len(retrieved_users) == page_limit  # Limited to 3

        # Test pagination - second page should have remaining users up to page_limit
        count, second_page = await crud_users.get_multi(skip=page_limit, limit=page_limit, context=no_user_context)
        assert count == expected_total
        expected_remaining = min(page_limit, expected_total - page_limit)
        assert len(second_page) == expected_remaining  # Remaining users up to limit

    async def test_get_multi_with_filters(self, no_user_context: NoUserCtx, user_factory: UserFactory) -> None:
        """Test getting multiple users with filters."""
        # Get initial active user count (includes session-scoped admin user who is active)
        initial_active_count, _ = await crud_users.get_multi(is_active=True, context=no_user_context)

        # Create test users with different attributes
        await user_factory(email="active@example.com", is_active=True)
        await user_factory(email="inactive@example.com", is_active=False)

        # Filter by is_active
        count, active_users = await crud_users.get_multi(is_active=True, context=no_user_context)
        assert count == initial_active_count + 1  # Original active + new active user
        assert all(user.is_active is True for user in active_users)

        count, inactive_users = await crud_users.get_multi(is_active=False, context=no_user_context)
        assert count == 1  # Only the inactive user we just created
        assert inactive_users[0].is_active is False

    async def test_delete_user(self, no_user_context: NoUserCtx, user_factory: UserFactory) -> None:
        """Test deleting a user."""
        # Create a test user
        user = await user_factory()
        user_id = user.id

        # Delete the user
        deleted_user = await crud_users.delete(entity_id=user_id, context=no_user_context)

        assert deleted_user is not None
        assert deleted_user.id == user_id

        # Verify user is deleted
        retrieved_user = await crud_users.get(entity_id=user_id, context=no_user_context)
        assert retrieved_user is None

    async def test_authenticate_with_valid_credentials(
        self, no_user_context: NoUserCtx, user_factory: UserFactory
    ) -> None:
        """Test authenticating with valid email and password."""
        # Create a test user with known password
        password = "testpassword123"
        user = await user_factory(email="auth@example.com", password=password)

        # Authenticate with correct credentials
        authenticated_user = await crud_users.authenticate(
            email="auth@example.com", password=password, context=no_user_context
        )

        assert authenticated_user is not None
        assert authenticated_user.id == user.id
        assert authenticated_user.email == "auth@example.com"

    async def test_authenticate_with_invalid_email_raises_error(self, no_user_context: NoUserCtx) -> None:
        """Test authenticating with invalid email raises AuthenticationFailedError."""
        with pytest.raises(AuthenticationFailedError):
            await crud_users.authenticate(email=UNKNOWN_EMAIL, password=UNKNOWN_PASSWORD, context=no_user_context)

    async def test_authenticate_with_invalid_password_raises_error(
        self, no_user_context: NoUserCtx, user_factory: UserFactory
    ) -> None:
        """Test authenticating with invalid password raises AuthenticationFailedError."""
        # Create a test user
        await user_factory(email="auth@example.com", password="correctpassword")

        # Try to authenticate with wrong password
        with pytest.raises(AuthenticationFailedError):
            await crud_users.authenticate(email="auth@example.com", password="wrongpassword", context=no_user_context)

    async def test_authenticate_refuses_inactive_user_with_the_right_password(
        self, no_user_context: NoUserCtx, user_factory: UserFactory
    ) -> None:
        """An inactive account with the right password gets the wrong-password error."""
        password = "inactivepassword123"
        await user_factory(email="inactive-auth@example.com", password=password, is_active=False)

        with pytest.raises(AuthenticationFailedError) as refused:
            await crud_users.authenticate(email="inactive-auth@example.com", password=password, context=no_user_context)
        with pytest.raises(AuthenticationFailedError) as wrong_password:
            await crud_users.authenticate(email="inactive-auth@example.com", password="wrong", context=no_user_context)
        assert refused.value.detail == wrong_password.value.detail

    async def test_a_failed_login_tells_the_application_why(
        self, no_user_context: NoUserCtx, user_factory: UserFactory
    ) -> None:
        """The error has the reason and the account, and its text and response are the same for every reason."""
        password = "rightpassword123"
        active = await user_factory(email="active@example.com", password=password)
        inactive = await user_factory(email="inactive@example.com", password=password, is_active=False)
        errors = []
        for email, given in [
            (UNKNOWN_EMAIL, password),
            (active.email, UNKNOWN_PASSWORD),
            (inactive.email, UNKNOWN_PASSWORD),
            (inactive.email, password),
        ]:
            with pytest.raises(AuthenticationFailedError) as refused:
                await crud_users.authenticate(email=email, password=given, context=no_user_context)
            errors.append(refused.value)

        assert [(error.reason, error.user_id) for error in errors] == [
            ("unknown", None),
            ("password", active.id),
            ("password", inactive.id),
            ("inactive", inactive.id),
        ]
        assert {str(error) for error in errors} == {"Incorrect credentials"}
        assert all(vars(error.http_exc) == vars(errors[0].http_exc) for error in errors)

    async def test_change_password_with_valid_old_password(
        self, no_user_context: NoUserCtx, user_factory: UserFactory
    ) -> None:
        """Test changing password with valid old password."""
        # Create a test user with known password
        old_password = "oldpassword123"
        user = await user_factory(password=old_password)
        original_hash = user.hashed_password

        # Change password
        password_change = UserPasswordChange(old_password=old_password, new_password="newpassword456")
        updated_user = await crud_users.change_password(
            user_id=user.id, obj_in=password_change, context=no_user_context
        )

        assert updated_user.id == user.id
        assert updated_user.hashed_password != original_hash  # Password should be changed

        # Verify old password no longer works
        with pytest.raises(AuthenticationFailedError):
            await crud_users.authenticate(email=user.email, password=old_password, context=no_user_context)

        # Verify new password works
        authenticated_user = await crud_users.authenticate(
            email=user.email, password="newpassword456", context=no_user_context
        )
        assert authenticated_user.id == user.id

    async def test_change_password_with_invalid_old_password_raises_error(
        self, no_user_context: NoUserCtx, user_factory: UserFactory
    ) -> None:
        """Test changing password with invalid old password raises AuthenticationFailedError."""
        # Create a test user
        user = await user_factory(password="correctpassword")

        # Try to change password with wrong old password
        password_change = UserPasswordChange(old_password="wrongoldpassword", new_password="newpassword456")

        # The authenticate method within change_password raises AuthenticationFailedError
        with pytest.raises(AuthenticationFailedError):
            await crud_users.change_password(user_id=user.id, obj_in=password_change, context=no_user_context)

    async def test_change_password_with_nonexistent_user_raises_error(self, no_user_context: NoUserCtx) -> None:
        """Test changing password for non-existent user raises HTTPException."""
        # Try to change password for non-existent user
        password_change = UserPasswordChange(
            old_password=UNKNOWN_PASSWORD,
            new_password="newpassword456",
        )

        with pytest.raises(UserNotFoundError):
            await crud_users.change_password(user_id=99999, obj_in=password_change, context=no_user_context)

    async def test_reset_password_with_valid_email(self, no_user_context: NoUserCtx, user_factory: UserFactory) -> None:
        """Test resetting password for existing active user."""
        # Create an active test user
        user = await user_factory(email="reset@example.com", is_active=True)
        original_hash = user.hashed_password

        # Reset password
        new_password = "newresetpassword123"
        reset_user = await crud_users.reset_password(
            email="reset@example.com", password=new_password, context=no_user_context
        )

        assert reset_user.id == user.id
        assert reset_user.hashed_password != original_hash  # Password should be changed

        # Verify new password works
        authenticated_user = await crud_users.authenticate(
            email="reset@example.com", password=new_password, context=no_user_context
        )
        assert authenticated_user.id == user.id

    async def test_reset_password_with_nonexistent_email_raises_error(self, no_user_context: NoUserCtx) -> None:
        """Test resetting password for non-existent user raises UserNotFoundError."""
        with pytest.raises(UserNotFoundError):
            await crud_users.reset_password(email=UNKNOWN_EMAIL, password=UNKNOWN_PASSWORD, context=no_user_context)

    async def test_reset_password_with_inactive_user_raises_error(
        self, no_user_context: NoUserCtx, user_factory: UserFactory
    ) -> None:
        """Test resetting password for inactive user raises InactiveUserError."""
        # Create an inactive user
        await user_factory(email="inactive@example.com", is_active=False)

        with pytest.raises(InactiveUserError):
            await crud_users.reset_password(
                email="inactive@example.com", password=UNKNOWN_PASSWORD, context=no_user_context
            )

    async def test_create_if_not_exist_creates_new_user(self, no_user_context: NoUserCtx) -> None:
        """Test create_if_not_exist creates new user when not found."""
        # Create user data
        user_data = UserRegistration(
            name="New",
            surname="User",
            email="new@example.com",
            password="password1234",
        )

        # Create user with filters that won't match existing users
        filters = {"email": "new@example.com"}
        created_user = await crud_users.create_if_not_exist(filters=filters, obj_in=user_data, context=no_user_context)

        assert created_user.name == "New"
        assert created_user.email == "new@example.com"
        assert created_user.id is not None

    async def test_create_if_not_exist_can_refuse_an_existing_user(
        self, no_user_context: NoUserCtx, regular_user: User
    ) -> None:
        """With `raise_on_error`, as for every other model."""
        user_data = UserRegistration(
            name="Existing", surname="User", email=regular_user.email, password="testpassword123", is_active=True
        )

        with pytest.raises(DuplicatedEntityError):
            await crud_users.create_if_not_exist(
                filters={"email": regular_user.email}, obj_in=user_data, context=no_user_context, raise_on_error=True
            )

    async def test_create_if_not_exist_returns_existing_user(
        self, no_user_context: NoUserCtx, user_factory: UserFactory
    ) -> None:
        """Test create_if_not_exist returns existing user when found."""
        # Create an existing user
        existing_user = await user_factory(email="existing@example.com")

        # Try to create user with filters that match existing user
        user_data = UserRegistration(
            name="Duplicate",
            surname="User",
            email="different@example.com",  # Different email in data
            password="password1234",
        )
        filters = {"email": "existing@example.com"}  # But filter matches existing

        returned_user = await crud_users.create_if_not_exist(filters=filters, obj_in=user_data, context=no_user_context)

        # Should return existing user (not create new one)
        assert returned_user.id == existing_user.id
        assert returned_user.email == "existing@example.com"  # Original email preserved
        assert returned_user.name != "Duplicate"  # New data not used

    async def test_is_active_with_active_user(self, user_factory: UserFactory) -> None:
        """Test is_active returns user when user is active."""
        # Create an active user
        user = await user_factory(is_active=True)

        # Check is_active
        result = crud_users.is_active(user)
        assert result.id == user.id

    async def test_is_active_with_inactive_user_raises_error(self, user_factory: UserFactory) -> None:
        """Test is_active raises InactiveUserError when user is inactive."""
        # Create an inactive user
        user = await user_factory(is_active=False)

        # Check is_active should raise error
        with pytest.raises(InactiveUserError):
            crud_users.is_active(user)

    async def test_get_permissions_for_user_without_roles(
        self, no_user_context: NoUserCtx, user_factory: UserFactory
    ) -> None:
        """Test getting permissions for user with no roles returns empty list."""
        # Create test user with no roles
        user = await user_factory()

        # Get permissions (should be empty)
        user_permissions = await crud_users.get_permissions(user=user, context=no_user_context)
        assert len(user_permissions) == 0

    async def test_get_roles_for_user_without_roles(
        self, no_user_context: NoUserCtx, user_factory: UserFactory
    ) -> None:
        """Test getting roles for user with no roles returns empty list."""
        # Create test user with no roles
        user = await user_factory()

        # Get roles (should be empty)
        user_roles = await crud_users.get_roles(user=user, context=no_user_context)
        assert len(user_roles) == 0

    async def test_has_permissions_for_user_without_roles(
        self, no_user_context: NoUserCtx, user_factory: UserFactory
    ) -> None:
        """Test has_permissions for user with no roles returns False."""
        # Create test user with no roles
        user = await user_factory()

        # Check has_permissions (should be False)
        result = await crud_users.has_permissions(user=user, permissions=["some_permission"], context=no_user_context)
        assert not result

    async def test_has_roles_for_user_without_roles(
        self, no_user_context: NoUserCtx, user_factory: UserFactory
    ) -> None:
        """Test has_roles for user with no roles returns False."""
        # Create test user with no roles
        user = await user_factory()

        # Check has_roles (should be False)
        result = await crud_users.has_roles(user=user, roles=["some_role"], context=no_user_context)
        assert not result

    async def test_has_roles_asks_a_replaced_get_roles(
        self, no_user_context: NoUserCtx, user_factory: UserFactory, role_factory: RoleFactory
    ) -> None:
        """A class that says which roles a user holds is asked, and not the assignments."""
        user = await user_factory()
        given = await role_factory(name="guest")

        class FromElsewhere(CRUDUsers):
            async def get_roles(self, *, user: User, context: NoUserCtx) -> list[Role]:  # noqa: ARG002
                return [given]

        with using(crud_users=FromElsewhere()):
            assert await crud_users.has_roles(user=user, roles=["guest"], context=no_user_context)

    async def test_get_multi_with_sort_ascending(self, no_user_context: NoUserCtx, user_factory: UserFactory) -> None:
        """Test get_multi with ascending sort on name field."""
        await user_factory(name="Alice", email="alice@test.com")
        await user_factory(name="Bob", email="bob@test.com")
        await user_factory(name="Charlie", email="charlie@test.com")

        sort_params = [("name", "asc")]
        _count, sorted_users = await crud_users.get_multi(sort=sort_params, context=no_user_context)

        user_names = [user.name for user in sorted_users]

        alice_idx = user_names.index("Alice")
        bob_idx = user_names.index("Bob")
        charlie_idx = user_names.index("Charlie")

        assert alice_idx < bob_idx < charlie_idx

    async def test_get_multi_with_sort_descending(self, no_user_context: NoUserCtx, user_factory: UserFactory) -> None:
        """Test get_multi with descending sort on name field."""
        await user_factory(name="Alice", email="alice2@test.com")
        await user_factory(name="Bob", email="bob2@test.com")
        await user_factory(name="Charlie", email="charlie2@test.com")

        sort_params = [("name", "desc")]
        _count, sorted_users = await crud_users.get_multi(sort=sort_params, context=no_user_context)

        user_names = [user.name for user in sorted_users]

        alice_idx = user_names.index("Alice")
        bob_idx = user_names.index("Bob")
        charlie_idx = user_names.index("Charlie")

        assert charlie_idx < bob_idx < alice_idx

    async def test_get_multi_with_multi_field_sort(self, no_user_context: NoUserCtx, user_factory: UserFactory) -> None:
        """Test get_multi with multi-field sorting (name desc, then id asc)."""
        await user_factory(name="Alice", email="alice1@test.com")
        await user_factory(name="Alice", email="alice2@test.com")
        await user_factory(name="Bob", email="bob1@test.com")

        sort_params = [("name", "desc"), ("id", "asc")]
        _count, sorted_users = await crud_users.get_multi(sort=sort_params, context=no_user_context)

        filtered_users = [u for u in sorted_users if u.name in ["Alice", "Bob"]]

        min_expected_users = 3
        alice_count = 2
        assert len(filtered_users) >= min_expected_users
        assert filtered_users[0].name == "Bob"

        alice_users = [u for u in filtered_users if u.name == "Alice"]
        assert len(alice_users) == alice_count
        assert alice_users[0].id < alice_users[1].id

    async def test_get_multi_with_sort_and_pagination(
        self, no_user_context: NoUserCtx, user_factory: UserFactory
    ) -> None:
        """Test get_multi with sorting combined with pagination."""
        user_names = ["Alpha", "Beta", "Gamma", "Delta"]
        created_users = []
        for name in user_names:
            user = await user_factory(name=name, email=f"{name.lower()}@test.com")
            created_users.append(user)

        sort_params = [("name", "asc")]
        page_size = 2

        _count, first_page = await crud_users.get_multi(
            skip=0, limit=page_size, sort=sort_params, context=no_user_context
        )
        _count, second_page = await crud_users.get_multi(
            skip=page_size, limit=page_size, sort=sort_params, context=no_user_context
        )

        first_page_names = [user.name for user in first_page if user.name in user_names]
        second_page_names = [user.name for user in second_page if user.name in user_names]

        all_sorted_names = first_page_names + second_page_names
        expected_order = ["Alpha", "Beta", "Gamma", "Delta"]

        for expected_name in expected_order:
            assert expected_name in all_sorted_names

        first_expected_idx = all_sorted_names.index("Alpha")
        beta_idx = all_sorted_names.index("Beta")
        assert first_expected_idx < beta_idx

    async def test_get_multi_with_sort_and_filters(self, no_user_context: NoUserCtx, user_factory: UserFactory) -> None:
        """Test get_multi with sorting combined with filters."""
        await user_factory(name="ActiveA", email="activea@test.com", is_active=True)
        await user_factory(name="ActiveB", email="activeb@test.com", is_active=True)
        await user_factory(name="InactiveC", email="inactivec@test.com", is_active=False)

        sort_params = [("name", "desc")]
        _count, filtered_sorted_users = await crud_users.get_multi(
            sort=sort_params, is_active=True, context=no_user_context
        )

        active_test_users = [u for u in filtered_sorted_users if u.name.startswith("Active")]

        expected_active_count = 2
        assert len(active_test_users) == expected_active_count

        active_names = [u.name for u in active_test_users]
        assert "ActiveB" in active_names
        assert "ActiveA" in active_names

        activeb_idx = active_names.index("ActiveB")
        activea_idx = active_names.index("ActiveA")
        assert activeb_idx < activea_idx

    async def test_admin_reset_password_with_valid_user(
        self, no_user_context: NoUserCtx, user_factory: UserFactory
    ) -> None:
        """Test admin reset password for existing active user by user ID."""
        old_password = "oldpassword123"
        user = await user_factory(email="adminreset@example.com", password=old_password, is_active=True)
        original_hash = user.hashed_password

        new_password = "adminresetpassword456"
        reset_user = await crud_users.admin_reset_password(
            user_id=user.id, password=new_password, context=no_user_context
        )

        assert reset_user.id == user.id
        assert reset_user.hashed_password != original_hash

        # Verify new password works
        authenticated_user = await crud_users.authenticate(
            email="adminreset@example.com", password=new_password, context=no_user_context
        )
        assert authenticated_user.id == user.id

        # Verify old password no longer works
        with pytest.raises(AuthenticationFailedError):
            await crud_users.authenticate(
                email="adminreset@example.com", password=old_password, context=no_user_context
            )

    async def test_admin_reset_password_nonexistent_user_raises_error(self, no_user_context: NoUserCtx) -> None:
        """Test admin reset password for non-existent user raises UserNotFoundError."""
        with pytest.raises(UserNotFoundError):
            await crud_users.admin_reset_password(user_id=99999, password=UNKNOWN_PASSWORD, context=no_user_context)

    async def test_admin_reset_password_inactive_user_raises_error(
        self, no_user_context: NoUserCtx, user_factory: UserFactory
    ) -> None:
        """Test admin reset password for inactive user raises InactiveUserError."""
        user = await user_factory(email="inactivereset@example.com", is_active=False)

        with pytest.raises(InactiveUserError):
            await crud_users.admin_reset_password(user_id=user.id, password=UNKNOWN_PASSWORD, context=no_user_context)


async def test_has_permissions_takes_context_and_ignores_inactive_roles(
    admin_context: UserCtx,
    admin_user: User,
    user_factory: UserFactory,
    role_factory: RoleFactory,
    count_statements: Callable[[], int],
) -> None:
    """
    The permission and role checks query through the context's session, so a detached user works too.

    A deactivated role is held by no one: its permissions and the role itself are left out.
    """
    user = await user_factory(name="reporter")
    active_role = await role_factory(name=ACTIVE_ROLE, permissions=[ACTIVE_PERMISSION])
    inactive_role = await role_factory(name=INACTIVE_ROLE, is_active=False, permissions=[INACTIVE_PERMISSION])
    await _assign(context=admin_context, user=user, role=active_role)
    await _assign(context=admin_context, user=user, role=inactive_role)

    before = count_statements()
    assert await crud_users.has_permissions(user=user, permissions=[ACTIVE_PERMISSION], context=admin_context)
    assert count_statements() - before == ONE_STATEMENT
    assert not await crud_users.has_permissions(user=user, permissions=[INACTIVE_PERMISSION], context=admin_context)
    assert not await crud_users.has_permissions(
        user=user, permissions=[ACTIVE_PERMISSION, INACTIVE_PERMISSION], context=admin_context
    )
    assert await crud_users.has_permissions(user=user, permissions=[], context=admin_context)

    permissions = await crud_users.get_permissions(user=user, context=admin_context)
    assert [permission.name for permission in permissions] == [ACTIVE_PERMISSION]
    before = count_statements()
    roles = await crud_users.get_roles(user=user, context=admin_context)
    assert count_statements() - before == ONE_STATEMENT
    assert roles == [active_role]
    # The role comes with its deferred user count loaded, so it serializes as a role profile.
    assert roles[0].user_count == ONE_HOLDER
    assert RoleProfile.model_validate(roles[0]).user_count == ONE_HOLDER
    assert await crud_users.has_roles(user=user, roles=[ACTIVE_ROLE], context=admin_context)
    assert not await crud_users.has_roles(user=user, roles=[INACTIVE_ROLE], context=admin_context)

    # The fixture's admin is detached from the test's session; the check runs through the context's session.
    every_permission = [permission.value for permission in Permissions]
    assert await crud_users.has_permissions(user=admin_user, permissions=every_permission, context=admin_context)


async def test_authenticate_unknown_email_burns_a_check(
    no_user_context: NoUserCtx, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An unknown email spends the time of a password check, through the coroutine, before it is refused."""
    burned: list[str] = []

    async def burn(plain_password: str) -> None:
        burned.append(plain_password)

    monkeypatch.setattr(users_module, "burn_password_check_async", burn)

    with pytest.raises(AuthenticationFailedError):
        await crud_users.authenticate(email=UNKNOWN_EMAIL, password=UNKNOWN_PASSWORD, context=no_user_context)
    assert burned == [UNKNOWN_PASSWORD]


async def test_the_login_compares_the_email_exactly(
    monkeypatch: pytest.MonkeyPatch,
    session: KwikAsyncSession,
    no_user_context: NoUserCtx,
    user_factory: UserFactory,
) -> None:
    """Another spelling of the domain costs what an unknown email costs: one statement and one check of a password."""
    await user_factory(email=STORED_EMAIL, password=ONE_PASSWORD)
    burned: list[str] = []

    async def burn(plain_password: str) -> None:
        burned.append(plain_password)

    monkeypatch.setattr(users_module, "burn_password_check_async", burn)

    for email in (UNKNOWN_EMAIL, GIVEN_EMAIL):
        burned.clear()
        with assert_max_queries(session, ONE_STATEMENT) as statements, pytest.raises(AuthenticationFailedError):
            await crud_users.authenticate(email=email, password=ONE_PASSWORD, context=no_user_context)
        assert len(statements) == ONE_STATEMENT
        assert burned == [ONE_PASSWORD]


async def test_get_permissions_lists_each_permission_once_in_assignment_order(
    admin_context: UserCtx, user_factory: UserFactory, role_factory: RoleFactory
) -> None:
    """
    Permissions come role by role in assignment order, each role's in link order.

    One that two roles grant comes with the first of them.
    """
    user = await user_factory(name="exporter")
    first = await role_factory(name="first", permissions=[SHARED_PERMISSION, FIRST_ONLY_PERMISSION])
    second = await role_factory(name="second", permissions=[SECOND_ONLY_PERMISSION])
    shared = next(permission for permission in first.permissions if permission.name == SHARED_PERMISSION)
    await _link(
        session=admin_context.session, role=second, permission_id=shared.id, creator_user_id=admin_context.user.id
    )
    await _assign(context=admin_context, user=user, role=first)
    await _assign(context=admin_context, user=user, role=second)

    permissions = await crud_users.get_permissions(user=user, context=admin_context)

    assert [permission.name for permission in permissions] == [
        SHARED_PERMISSION,
        FIRST_ONLY_PERMISSION,
        SECOND_ONLY_PERMISSION,
    ]
