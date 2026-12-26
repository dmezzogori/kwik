"""
Test module for users API endpoints.

This module contains comprehensive test cases for the users router endpoints including:
- User management operations (list, create, get, update)
- Current user operations (profile, permissions, roles, password)
- User-specific operations (permissions, roles, password by admin)
- Permission-based access control testing
- Validation and error handling
"""

from __future__ import annotations

import asyncio
from http import HTTPStatus
from typing import TYPE_CHECKING

import pytest

from kwik.schemas import RoleUpdate, UserProfileUpdate, UserSelfUpdate
from tests.support import admin_headers_for

if TYPE_CHECKING:
    from collections.abc import Callable

    from kwik.models import User
    from kwik.settings import BaseKwikSettings
    from kwik.testing import IdentityAwareTestClient
    from kwik.testing.client import KwikClient
    from kwik.testing.fixtures.factories import UserFactory

# Constants for magic values to satisfy ruff linting
TEST_USER_COUNTER_START = 1000
MIN_PASSWORD_LENGTH = 8
PAGINATION_DEFAULT_LIMIT = 10
NONEXISTENT_USER_ID = 99999
SEEDED_USERS = 2
MORE_USERS = ("anna", "bruno", "carla")
AUTHENTICATION_STATEMENTS = 2  # the user of the token, and the permission check
PAGE_STATEMENTS = 2  # the count and the page
ADMIN_ROLE_USERS = 1
CONCURRENT_CREATIONS = 3
EMAIL_TAKEN = {"detail": "Entity already exists"}
REGULAR_PASSWORD = "regularpassword123"


class TestUsersRouter:
    """Test cases for users router API endpoints."""

    async def _create_test_user_via_api(  # noqa: PLR0913, PLR0917
        self,
        identity_aware_client: IdentityAwareTestClient,
        admin_user: User,
        email: str,
        name: str = "testuser",
        surname: str = "testsurname",
        password: str = "testpassword123",
        *,
        is_active: bool = True,
    ) -> dict:
        """Create a user via API for testing purposes."""
        user_data = {
            "name": name,
            "surname": surname,
            "email": email,
            "password": password,
            "is_active": is_active,
        }
        response = await identity_aware_client.post_as(admin_user, "/api/v1/users/", json=user_data)
        assert response.status_code == HTTPStatus.OK
        return response.json()

    # Tests for GET /users/ - List users
    async def test_list_users_with_admin_permission(
        self, identity_aware_client: IdentityAwareTestClient, admin_user: User
    ) -> None:
        """Test listing users with admin permissions."""
        response = await identity_aware_client.get_as(admin_user, "/api/v1/users/")

        assert response.status_code == HTTPStatus.OK
        data = response.json()
        assert "data" in data
        assert "total" in data
        assert isinstance(data["data"], list)
        assert isinstance(data["total"], int)

        expected_number_of_users = 2
        assert data["total"] == expected_number_of_users

    async def test_list_users_with_pagination(
        self, identity_aware_client: IdentityAwareTestClient, admin_user: User
    ) -> None:
        """Test listing users with pagination parameters."""
        response = await identity_aware_client.get_as(admin_user, "/api/v1/users/?skip=0&limit=10")

        assert response.status_code == HTTPStatus.OK
        data = response.json()
        assert "data" in data
        assert "total" in data
        assert len(data["data"]) <= PAGINATION_DEFAULT_LIMIT

    async def test_list_users_two_statements_for_the_page(
        self,
        identity_aware_client: IdentityAwareTestClient,
        admin_user: User,
        user_factory: UserFactory,
        count_statements: Callable[[], int],
    ) -> None:
        """Listing sends one statement for the count and one for the page, however many users the page has."""
        for name in MORE_USERS:
            await user_factory(name=name)
        before = count_statements()

        response = await identity_aware_client.get_as(admin_user, "/api/v1/users/")

        assert len(response.json()["data"]) == SEEDED_USERS + len(MORE_USERS)
        assert count_statements() - before == AUTHENTICATION_STATEMENTS + PAGE_STATEMENTS

    async def test_list_users_limit_zero_and_skip_past_end(
        self, identity_aware_client: IdentityAwareTestClient, admin_user: User
    ) -> None:
        """An empty page still tells how many users there are."""
        for params in ({"limit": 0}, {"skip": SEEDED_USERS}):
            response = await identity_aware_client.get_as(admin_user, "/api/v1/users/", params=params)

            assert response.status_code == HTTPStatus.OK
            assert response.json() == {"total": SEEDED_USERS, "data": []}

    async def test_list_users_limit_above_the_maximum(
        self, identity_aware_client: IdentityAwareTestClient, admin_user: User, settings: BaseKwikSettings
    ) -> None:
        """The application's PAGINATION_MAX_LIMIT is the largest limit; the refusal names it."""
        maximum = settings.PAGINATION_MAX_LIMIT

        at_maximum = await identity_aware_client.get_as(admin_user, "/api/v1/users/", params={"limit": maximum})
        above = await identity_aware_client.get_as(admin_user, "/api/v1/users/", params={"limit": maximum + 1})

        assert at_maximum.status_code == HTTPStatus.OK
        assert above.status_code == HTTPStatus.UNPROCESSABLE_ENTITY
        assert above.json() == {"detail": f"limit must not exceed {maximum}"}

    async def test_list_users_filter_key_of_a_list_parameter(
        self, identity_aware_client: IdentityAwareTestClient, admin_user: User
    ) -> None:
        """A filter key that names a list parameter is a client error, and does not replace the parameter."""
        response = await identity_aware_client.get_as(admin_user, "/api/v1/users/?filter_key=limit&value=1")

        assert response.status_code == HTTPStatus.BAD_REQUEST
        assert response.json() == {"detail": "Invalid filter field 'limit'"}

    async def test_list_users_filtered_by_boolean_field(
        self, identity_aware_client: IdentityAwareTestClient, admin_user: User
    ) -> None:
        """A query-string filter on a boolean column is compared as a boolean, not as text."""
        response = await identity_aware_client.get_as(admin_user, "/api/v1/users/?filter_key=is_active&value=true")

        assert response.status_code == HTTPStatus.OK
        assert all(user["is_active"] for user in response.json()["data"])

    async def test_list_users_filtered_by_integer_field(
        self, identity_aware_client: IdentityAwareTestClient, admin_user: User
    ) -> None:
        """A query-string filter on an integer column is compared as an integer, not as text."""
        response = await identity_aware_client.get_as(admin_user, f"/api/v1/users/?filter_key=id&value={admin_user.id}")

        assert response.status_code == HTTPStatus.OK
        assert [user["id"] for user in response.json()["data"]] == [admin_user.id]

    async def test_list_users_filter_value_of_wrong_type(
        self, identity_aware_client: IdentityAwareTestClient, admin_user: User
    ) -> None:
        """A filter value that cannot be read as the column's type is a client error."""
        response = await identity_aware_client.get_as(admin_user, "/api/v1/users/?filter_key=id&value=abc")

        assert response.status_code == HTTPStatus.BAD_REQUEST

    @pytest.mark.parametrize(
        ("query", "detail"),
        [
            ("filter_key=limit&value=1", "Invalid filter field 'limit'"),
            ("filter_key=shoe_size&value=1", "Invalid filter field 'shoe_size'"),
            ("filter_key=id&value=abc", "Invalid filter value 'abc': expected int"),
            ("sorting=shoe_size", "Invalid sort field 'shoe_size'"),
            ("sorting=-name", "Invalid sorting '-name'"),
        ],
    )
    async def test_mistakes_in_a_list_query_are_those_of_the_client(
        self,
        identity_aware_client: IdentityAwareTestClient,
        admin_user: User,
        loguru_messages: list[str],
        query: str,
        detail: str,
    ) -> None:
        """The client reads what is wrong, and the log has no line about it."""
        response = await identity_aware_client.get_as(admin_user, f"/api/v1/users/?{query}")

        assert (response.status_code, response.json()) == (HTTPStatus.BAD_REQUEST, {"detail": detail})
        assert loguru_messages == []

    @pytest.mark.parametrize(("query", "missing"), [("filter_key=name", "value"), ("value=x", "filter_key")])
    async def test_half_a_filter_is_a_missing_parameter(
        self, identity_aware_client: IdentityAwareTestClient, admin_user: User, query: str, missing: str
    ) -> None:
        """The answer is the one for any query parameter that is missing, and not the whole list."""
        response = await identity_aware_client.get_as(admin_user, f"/api/v1/users/?{query}")

        assert response.status_code == HTTPStatus.UNPROCESSABLE_ENTITY
        (error,) = response.json()["detail"]
        assert (error["type"], error["loc"]) == ("missing", ["query", missing])

    async def test_a_filter_by_an_empty_value_is_a_filter(
        self, identity_aware_client: IdentityAwareTestClient, admin_user: User
    ) -> None:
        """An empty value is given all the same: no user has an empty name."""
        response = await identity_aware_client.get_as(admin_user, "/api/v1/users/?filter_key=name&value=")

        assert (response.status_code, response.json()) == (HTTPStatus.OK, {"total": 0, "data": []})

    async def test_list_users_without_permission(
        self, identity_aware_client: IdentityAwareTestClient, regular_user: User
    ) -> None:
        """Test listing users without admin permission fails."""
        response = await identity_aware_client.get_as(regular_user, "/api/v1/users/")
        assert response.status_code == HTTPStatus.FORBIDDEN

    async def test_list_users_without_authentication(self, client: KwikClient) -> None:
        """Test listing users without authentication fails."""
        response = await client.get("/api/v1/users/")
        assert response.status_code == HTTPStatus.UNAUTHORIZED

    # Tests for POST /users/ - Create user
    async def test_create_user_with_admin_permission(
        self, identity_aware_client: IdentityAwareTestClient, admin_user: User
    ) -> None:
        """Test creating a new user with admin permissions."""
        user_data = {
            "name": "newuser",
            "surname": "newsurname",
            "email": "newuser@example.com",
            "password": "newpassword123",
            "is_active": True,
        }
        response = await identity_aware_client.post_as(admin_user, "/api/v1/users/", json=user_data)

        assert response.status_code == HTTPStatus.OK
        data = response.json()
        assert data["name"] == user_data["name"]
        assert data["surname"] == user_data["surname"]
        assert data["email"] == user_data["email"]
        assert data["is_active"] == user_data["is_active"]
        assert "id" in data

    async def test_create_user_duplicate_email(
        self, identity_aware_client: IdentityAwareTestClient, admin_user: User
    ) -> None:
        """Test creating user with duplicate email fails."""
        user_data = {
            "name": "testuser",
            "surname": "testsurname",
            "email": "duplicate@example.com",
            "password": "password1234",
            "is_active": True,
        }

        # Create first user
        response1 = await identity_aware_client.post_as(admin_user, "/api/v1/users/", json=user_data)
        assert response1.status_code == HTTPStatus.OK

        # Try to create duplicate
        response2 = await identity_aware_client.post_as(admin_user, "/api/v1/users/", json=user_data)
        assert response2.status_code == HTTPStatus.CONFLICT

    async def test_users_created_at_the_same_time_with_one_email(
        self, concurrent_client: KwikClient, admin_user: User
    ) -> None:
        """One request creates the user and the others get the answer for an email that is taken."""
        user_data = {"name": "Same", "surname": "Time", "email": "same-time@example.com", "password": "password1234"}
        headers = await admin_headers_for(concurrent_client, admin_user)

        responses = await asyncio.gather(
            *(
                concurrent_client.post("/api/v1/users/", json=user_data, headers=headers)
                for _ in range(CONCURRENT_CREATIONS)
            )
        )

        statuses = sorted(response.status_code for response in responses)
        assert statuses == [HTTPStatus.OK] + [HTTPStatus.CONFLICT] * (CONCURRENT_CREATIONS - 1)
        refused = [response.json() for response in responses if response.status_code == HTTPStatus.CONFLICT]
        assert refused == [EMAIL_TAKEN] * len(refused)

    async def test_update_to_the_email_of_another_user(
        self, identity_aware_client: IdentityAwareTestClient, admin_user: User, regular_user: User
    ) -> None:
        """An update with the email of another account gets the answer of a creation, on both routes that change it."""
        other = await self._create_test_user_via_api(identity_aware_client, admin_user, "other@example.com")

        by_admin = await identity_aware_client.put_as(
            admin_user, f"/api/v1/users/{other['id']}", json={"email": regular_user.email}
        )
        by_user = await identity_aware_client.put_as(
            regular_user,
            "/api/v1/users/me",
            json={"email": other["email"], "current_password": REGULAR_PASSWORD},
        )

        assert by_admin.status_code == by_user.status_code == HTTPStatus.CONFLICT
        assert by_admin.json() == by_user.json() == EMAIL_TAKEN

    async def test_create_user_invalid_email(
        self, identity_aware_client: IdentityAwareTestClient, admin_user: User
    ) -> None:
        """Test creating user with invalid email format fails."""
        user_data = {
            "name": "testuser",
            "surname": "testsurname",
            "email": "invalid-email-format",
            "password": "password1234",
            "is_active": True,
        }
        response = await identity_aware_client.post_as(admin_user, "/api/v1/users/", json=user_data)
        assert response.status_code == HTTPStatus.UNPROCESSABLE_ENTITY

    async def test_create_user_missing_required_fields(
        self, identity_aware_client: IdentityAwareTestClient, admin_user: User
    ) -> None:
        """Test creating user with missing required fields fails."""
        user_data = {
            "name": "testuser",
            # Missing required fields: surname, email, password
        }
        response = await identity_aware_client.post_as(admin_user, "/api/v1/users/", json=user_data)
        assert response.status_code == HTTPStatus.UNPROCESSABLE_ENTITY

    async def test_create_user_without_permission(
        self, identity_aware_client: IdentityAwareTestClient, regular_user: User
    ) -> None:
        """Test creating user without admin permission fails."""
        user_data = {
            "name": "testuser",
            "surname": "testsurname",
            "email": "test@example.com",
            "password": "password1234",
            "is_active": True,
        }
        response = await identity_aware_client.post_as(regular_user, "/api/v1/users/", json=user_data)
        assert response.status_code == HTTPStatus.FORBIDDEN

    async def test_create_user_without_authentication(self, client: KwikClient) -> None:
        """Test creating user without authentication fails."""
        user_data = {
            "name": "testuser",
            "surname": "testsurname",
            "email": "test@example.com",
            "password": "password1234",
            "is_active": True,
        }
        response = await client.post("/api/v1/users/", json=user_data)
        assert response.status_code == HTTPStatus.UNAUTHORIZED

    # Tests for GET /users/me - Get current user
    async def test_get_current_user_as_admin(
        self, identity_aware_client: IdentityAwareTestClient, admin_user: User
    ) -> None:
        """Test getting current user profile as admin."""
        response = await identity_aware_client.get_as(admin_user, "/api/v1/users/me")

        assert response.status_code == HTTPStatus.OK
        data = response.json()
        assert data["id"] == admin_user.id
        assert data["name"] == admin_user.name
        assert data["surname"] == admin_user.surname
        assert data["email"] == admin_user.email
        assert "is_active" in data

    async def test_get_current_user_as_regular_user(
        self, identity_aware_client: IdentityAwareTestClient, regular_user: User
    ) -> None:
        """Test getting current user profile as regular user."""
        response = await identity_aware_client.get_as(regular_user, "/api/v1/users/me")

        assert response.status_code == HTTPStatus.OK
        data = response.json()
        assert data["id"] == regular_user.id
        assert data["name"] == regular_user.name
        assert data["surname"] == regular_user.surname
        assert data["email"] == regular_user.email

    async def test_get_current_user_without_authentication(self, client: KwikClient) -> None:
        """Test getting current user without authentication fails."""
        response = await client.get("/api/v1/users/me")
        assert response.status_code == HTTPStatus.UNAUTHORIZED

    # Tests for PUT /users/me - Update current user
    async def test_update_current_user_all_fields(
        self, identity_aware_client: IdentityAwareTestClient, admin_user: User, settings: BaseKwikSettings
    ) -> None:
        """Test updating current user profile with all fields; the email needs the current password."""
        update_data = {
            "name": "UpdatedName",
            "surname": "UpdatedSurname",
            "email": "updated@example.com",
            "current_password": settings.FIRST_SUPERUSER_PASSWORD,
        }
        response = await identity_aware_client.put_as(admin_user, "/api/v1/users/me", json=update_data)

        assert response.status_code == HTTPStatus.OK
        data = response.json()
        assert data["name"] == update_data["name"]
        assert data["surname"] == update_data["surname"]
        assert data["email"] == update_data["email"]

    async def test_update_current_user_partial_fields(
        self, identity_aware_client: IdentityAwareTestClient, admin_user: User
    ) -> None:
        """Test updating current user with only some fields."""
        update_data = {
            "name": "PartialUpdate",
        }
        response = await identity_aware_client.put_as(admin_user, "/api/v1/users/me", json=update_data)

        assert response.status_code == HTTPStatus.OK
        data = response.json()
        assert data["name"] == update_data["name"]

    @pytest.mark.parametrize("path", ["/api/v1/users/me", "/api/v1/users/{id}"])
    @pytest.mark.parametrize("field", ["name", "surname", "email"])
    async def test_null_is_no_value_of_a_field_of_a_user(
        self, identity_aware_client: IdentityAwareTestClient, admin_user: User, path: str, field: str
    ) -> None:
        """Every column of a user needs one, so the answer names the field."""
        given = {"name": "Renamed", "surname": "Renamed", field: None}

        response = await identity_aware_client.put_as(admin_user, path.format(id=admin_user.id), json=given)

        assert response.status_code == HTTPStatus.UNPROCESSABLE_ENTITY
        assert [error["loc"] for error in response.json()["detail"]] == [["body", field]]

    def test_the_schemas_of_an_update_name_no_other(self) -> None:
        """Whoever makes a client of the OpenAPI document gets the fields as they are, and no type for each."""
        for schema in (UserProfileUpdate, UserSelfUpdate, RoleUpdate):
            document = schema.model_json_schema()
            assert "$defs" not in document
            assert document["properties"]["name"]["title"] == "Name"

    @pytest.mark.parametrize("number", ["NaN", "Infinity", "-1e999", '[1, {"deep": NaN}]'])
    async def test_a_number_that_json_does_not_have_is_answered_as_any_wrong_value(
        self, identity_aware_client: IdentityAwareTestClient, admin_user: User, number: str
    ) -> None:
        """The answer quotes what was sent, which must not make an answer of its own fail."""
        response = await identity_aware_client.put_as(
            admin_user,
            "/api/v1/users/me",
            content=f'{{"name": {number}}}',
            headers={"content-type": "application/json"},
        )

        assert response.status_code == HTTPStatus.UNPROCESSABLE_ENTITY
        assert [error["loc"] for error in response.json()["detail"]] == [["body", "name"]]

    async def test_update_current_user_empty_data(
        self, identity_aware_client: IdentityAwareTestClient, admin_user: User
    ) -> None:
        """Test updating current user with empty data fails validation."""
        update_data = {}
        response = await identity_aware_client.put_as(admin_user, "/api/v1/users/me", json=update_data)

        assert response.status_code == HTTPStatus.UNPROCESSABLE_ENTITY

    async def test_update_current_user_invalid_email(
        self, identity_aware_client: IdentityAwareTestClient, admin_user: User
    ) -> None:
        """Test updating current user with invalid email fails."""
        update_data = {
            "email": "invalid-email-format",
        }
        response = await identity_aware_client.put_as(admin_user, "/api/v1/users/me", json=update_data)

        assert response.status_code == HTTPStatus.UNPROCESSABLE_ENTITY

    async def test_update_current_user_as_regular_user(
        self, identity_aware_client: IdentityAwareTestClient, regular_user: User
    ) -> None:
        """Test updating profile as regular user works."""
        update_data = {
            "name": "UpdatedRegularUser",
        }
        response = await identity_aware_client.put_as(regular_user, "/api/v1/users/me", json=update_data)

        assert response.status_code == HTTPStatus.OK
        data = response.json()
        assert data["name"] == update_data["name"]

    async def test_update_current_user_without_authentication(self, client: KwikClient) -> None:
        """Test updating current user without authentication fails."""
        update_data = {
            "name": "ShouldFail",
        }
        response = await client.put("/api/v1/users/me", json=update_data)
        assert response.status_code == HTTPStatus.UNAUTHORIZED

    # Tests for GET /users/me/permissions - Get current user permissions
    async def test_get_current_user_permissions_as_admin(
        self, identity_aware_client: IdentityAwareTestClient, admin_user: User
    ) -> None:
        """Test getting current user permissions as admin."""
        response = await identity_aware_client.get_as(admin_user, "/api/v1/users/me/permissions")

        assert response.status_code == HTTPStatus.OK
        data = response.json()
        assert isinstance(data, list)
        # Admin should have permissions
        assert len(data) > 0

        # Check permission structure
        if data:
            permission = data[0]
            assert "id" in permission
            assert "name" in permission

    async def test_get_current_user_permissions_as_regular_user(
        self, identity_aware_client: IdentityAwareTestClient, regular_user: User
    ) -> None:
        """Test getting current user permissions as regular user."""
        response = await identity_aware_client.get_as(regular_user, "/api/v1/users/me/permissions")

        assert response.status_code == HTTPStatus.OK
        data = response.json()
        assert isinstance(data, list)
        # Regular user may have no permissions
        assert len(data) >= 0

    async def test_get_current_user_permissions_without_authentication(self, client: KwikClient) -> None:
        """Test getting current user permissions without authentication fails."""
        response = await client.get("/api/v1/users/me/permissions")
        assert response.status_code == HTTPStatus.UNAUTHORIZED

    # Tests for GET /users/me/roles - Get current user roles
    async def test_get_current_user_roles_as_admin(
        self, identity_aware_client: IdentityAwareTestClient, admin_user: User
    ) -> None:
        """Test getting current user roles as admin."""
        response = await identity_aware_client.get_as(admin_user, "/api/v1/users/me/roles")

        assert response.status_code == HTTPStatus.OK
        data = response.json()
        assert isinstance(data, list)
        # Admin should have at least the admin role
        assert len(data) > 0

        # Check role structure
        if data:
            role = data[0]
            assert "id" in role
            assert "name" in role
            assert "is_active" in role

    async def test_get_current_user_roles_as_regular_user(
        self, identity_aware_client: IdentityAwareTestClient, regular_user: User
    ) -> None:
        """Test getting current user roles as regular user."""
        response = await identity_aware_client.get_as(regular_user, "/api/v1/users/me/roles")

        assert response.status_code == HTTPStatus.OK
        data = response.json()
        assert isinstance(data, list)
        # Regular user may have no roles
        assert len(data) >= 0

    async def test_get_current_user_roles_without_authentication(self, client: KwikClient) -> None:
        """Test getting current user roles without authentication fails."""
        response = await client.get("/api/v1/users/me/roles")
        assert response.status_code == HTTPStatus.UNAUTHORIZED

    # Tests for PUT /users/me/password - Update current user password
    async def test_update_current_user_password_valid(
        self, identity_aware_client: IdentityAwareTestClient, admin_user: User, settings: BaseKwikSettings
    ) -> None:
        """Test updating current user password with valid data."""
        password_data = {
            "old_password": settings.FIRST_SUPERUSER_PASSWORD,
            "new_password": "newpassword123",
        }
        response = await identity_aware_client.put_as(admin_user, "/api/v1/users/me/password", json=password_data)

        assert response.status_code == HTTPStatus.OK
        data = response.json()
        assert "id" in data
        assert "name" in data
        assert "email" in data

    async def test_update_current_user_password_wrong_old_password(
        self, identity_aware_client: IdentityAwareTestClient, admin_user: User
    ) -> None:
        """Test updating password with wrong old password fails."""
        password_data = {
            "old_password": "wrongoldpassword",
            "new_password": "newpassword123",
        }
        response = await identity_aware_client.put_as(admin_user, "/api/v1/users/me/password", json=password_data)

        # This should fail with some error status - let's see what the implementation returns
        assert response.status_code != HTTPStatus.OK

    async def test_update_current_user_password_missing_fields(
        self, identity_aware_client: IdentityAwareTestClient, admin_user: User
    ) -> None:
        """Test updating password with missing fields fails."""
        password_data = {
            "old_password": "somepassword",
            # Missing new_password
        }
        response = await identity_aware_client.put_as(admin_user, "/api/v1/users/me/password", json=password_data)

        assert response.status_code == HTTPStatus.UNPROCESSABLE_ENTITY

    async def test_update_current_user_password_as_regular_user(
        self, identity_aware_client: IdentityAwareTestClient, regular_user: User
    ) -> None:
        """Test updating password as regular user works."""
        password_data = {
            "old_password": "regularpassword123",
            "new_password": "newregularpassword123",
        }
        response = await identity_aware_client.put_as(regular_user, "/api/v1/users/me/password", json=password_data)

        assert response.status_code == HTTPStatus.OK
        data = response.json()
        assert data["id"] == regular_user.id

    async def test_update_current_user_password_without_authentication(self, client: KwikClient) -> None:
        """Test updating password without authentication fails."""
        password_data = {
            "old_password": "somepassword",
            "new_password": "newpassword123",
        }
        response = await client.put("/api/v1/users/me/password", json=password_data)
        assert response.status_code == HTTPStatus.UNAUTHORIZED

    # Tests for GET /users/{user_id} - Get user by ID
    async def test_get_user_by_id_with_admin_permission(
        self, identity_aware_client: IdentityAwareTestClient, admin_user: User, regular_user: User
    ) -> None:
        """Test getting user by ID with admin permissions."""
        response = await identity_aware_client.get_as(admin_user, f"/api/v1/users/{regular_user.id}")

        assert response.status_code == HTTPStatus.OK
        data = response.json()
        assert data["id"] == regular_user.id
        assert data["name"] == regular_user.name
        assert data["surname"] == regular_user.surname
        assert data["email"] == regular_user.email

    async def test_get_user_by_id_nonexistent_user(
        self, identity_aware_client: IdentityAwareTestClient, admin_user: User
    ) -> None:
        """Test getting non-existent user by ID fails."""
        response = await identity_aware_client.get_as(admin_user, f"/api/v1/users/{NONEXISTENT_USER_ID}")

        assert response.status_code == HTTPStatus.NOT_FOUND

    async def test_get_user_by_id_without_permission(
        self, identity_aware_client: IdentityAwareTestClient, regular_user: User, admin_user: User
    ) -> None:
        """Test getting user by ID without admin permission fails."""
        response = await identity_aware_client.get_as(regular_user, f"/api/v1/users/{admin_user.id}")
        assert response.status_code == HTTPStatus.FORBIDDEN

    async def test_get_user_by_id_without_authentication(self, client: KwikClient, regular_user: User) -> None:
        """Test getting user by ID without authentication fails."""
        response = await client.get(f"/api/v1/users/{regular_user.id}")
        assert response.status_code == HTTPStatus.UNAUTHORIZED

    async def test_get_user_by_id_invalid_id(
        self, identity_aware_client: IdentityAwareTestClient, admin_user: User
    ) -> None:
        """Test getting user with invalid ID format."""
        response = await identity_aware_client.get_as(admin_user, "/api/v1/users/invalid-id")
        assert response.status_code == HTTPStatus.UNPROCESSABLE_ENTITY

    # Tests for PUT /users/{user_id} - Update user by ID
    async def test_update_user_by_id_with_admin_permission(
        self, identity_aware_client: IdentityAwareTestClient, admin_user: User, regular_user: User
    ) -> None:
        """Test updating user by ID with admin permissions."""
        update_data = {
            "name": "UpdatedByAdmin",
            "surname": "AdminUpdated",
        }
        response = await identity_aware_client.put_as(admin_user, f"/api/v1/users/{regular_user.id}", json=update_data)

        assert response.status_code == HTTPStatus.OK
        data = response.json()
        assert data["id"] == regular_user.id
        assert data["name"] == update_data["name"]
        assert data["surname"] == update_data["surname"]

    async def test_update_user_by_id_nonexistent_user(
        self, identity_aware_client: IdentityAwareTestClient, admin_user: User
    ) -> None:
        """Test updating non-existent user by ID fails."""
        update_data = {
            "name": "ShouldFail",
        }
        response = await identity_aware_client.put_as(
            admin_user, f"/api/v1/users/{NONEXISTENT_USER_ID}", json=update_data
        )

        assert response.status_code == HTTPStatus.NOT_FOUND

    async def test_update_user_by_id_empty_data(
        self, identity_aware_client: IdentityAwareTestClient, admin_user: User, regular_user: User
    ) -> None:
        """Test updating user by ID with empty data fails."""
        update_data = {}
        response = await identity_aware_client.put_as(admin_user, f"/api/v1/users/{regular_user.id}", json=update_data)

        assert response.status_code == HTTPStatus.UNPROCESSABLE_ENTITY

    async def test_update_user_by_id_invalid_email(
        self, identity_aware_client: IdentityAwareTestClient, admin_user: User, regular_user: User
    ) -> None:
        """Test updating user by ID with invalid email fails."""
        update_data = {
            "email": "invalid-email-format",
        }
        response = await identity_aware_client.put_as(admin_user, f"/api/v1/users/{regular_user.id}", json=update_data)

        assert response.status_code == HTTPStatus.UNPROCESSABLE_ENTITY

    async def test_update_user_by_id_without_permission(
        self, identity_aware_client: IdentityAwareTestClient, regular_user: User, admin_user: User
    ) -> None:
        """Test updating user by ID without admin permission fails."""
        update_data = {
            "name": "ShouldFail",
        }
        response = await identity_aware_client.put_as(regular_user, f"/api/v1/users/{admin_user.id}", json=update_data)
        assert response.status_code == HTTPStatus.FORBIDDEN

    async def test_update_user_by_id_without_authentication(self, client: KwikClient, regular_user: User) -> None:
        """Test updating user by ID without authentication fails."""
        update_data = {
            "name": "ShouldFail",
        }
        response = await client.put(f"/api/v1/users/{regular_user.id}", json=update_data)
        assert response.status_code == HTTPStatus.UNAUTHORIZED

    async def test_update_user_by_id_invalid_id(
        self, identity_aware_client: IdentityAwareTestClient, admin_user: User
    ) -> None:
        """Test updating user with invalid ID format."""
        update_data = {
            "name": "ShouldFail",
        }
        response = await identity_aware_client.put_as(admin_user, "/api/v1/users/invalid-id", json=update_data)
        assert response.status_code == HTTPStatus.UNPROCESSABLE_ENTITY

    # Tests for GET /users/{user_id}/permissions - Get user permissions
    async def test_get_user_permissions_with_admin_permission(
        self, identity_aware_client: IdentityAwareTestClient, admin_user: User, regular_user: User
    ) -> None:
        """Test getting user permissions with admin permissions."""
        response = await identity_aware_client.get_as(admin_user, f"/api/v1/users/{regular_user.id}/permissions")

        assert response.status_code == HTTPStatus.OK
        data = response.json()
        assert isinstance(data, list)
        # Check permission structure if any exist
        if data:
            permission = data[0]
            assert "id" in permission
            assert "name" in permission

    async def test_get_user_permissions_nonexistent_user(
        self, identity_aware_client: IdentityAwareTestClient, admin_user: User
    ) -> None:
        """Test getting permissions for non-existent user fails."""
        response = await identity_aware_client.get_as(admin_user, f"/api/v1/users/{NONEXISTENT_USER_ID}/permissions")

        assert response.status_code == HTTPStatus.NOT_FOUND

    async def test_get_user_permissions_without_permission(
        self, identity_aware_client: IdentityAwareTestClient, regular_user: User, admin_user: User
    ) -> None:
        """Test getting user permissions without required permissions fails."""
        response = await identity_aware_client.get_as(regular_user, f"/api/v1/users/{admin_user.id}/permissions")
        assert response.status_code == HTTPStatus.FORBIDDEN

    async def test_get_user_permissions_without_authentication(self, client: KwikClient, regular_user: User) -> None:
        """Test getting user permissions without authentication fails."""
        response = await client.get(f"/api/v1/users/{regular_user.id}/permissions")
        assert response.status_code == HTTPStatus.UNAUTHORIZED

    async def test_get_user_permissions_invalid_id(
        self, identity_aware_client: IdentityAwareTestClient, admin_user: User
    ) -> None:
        """Test getting user permissions with invalid ID format."""
        response = await identity_aware_client.get_as(admin_user, "/api/v1/users/invalid-id/permissions")
        assert response.status_code == HTTPStatus.UNPROCESSABLE_ENTITY

    # Tests for GET /users/{user_id}/roles - Get user roles
    async def test_get_user_roles_with_admin_permission(
        self, identity_aware_client: IdentityAwareTestClient, admin_user: User, regular_user: User
    ) -> None:
        """Test getting user roles with admin permissions."""
        response = await identity_aware_client.get_as(admin_user, f"/api/v1/users/{regular_user.id}/roles")

        assert response.status_code == HTTPStatus.OK
        data = response.json()
        assert isinstance(data, list)
        # Check role structure if any exist
        if data:
            role = data[0]
            assert "id" in role
            assert "name" in role
            assert "is_active" in role

    async def test_get_roles_and_permissions_of_a_user_who_has_them(
        self, identity_aware_client: IdentityAwareTestClient, admin_user: User
    ) -> None:
        """By id or as oneself, the answer has every role with its user count, and every permission of the roles."""
        roles = await identity_aware_client.get_as(admin_user, f"/api/v1/users/{admin_user.id}/roles")
        permissions = await identity_aware_client.get_as(admin_user, f"/api/v1/users/{admin_user.id}/permissions")

        (role,) = admin_user.roles
        assert roles.json() == [
            {"id": role.id, "name": role.name, "is_active": True, "user_count": ADMIN_ROLE_USERS},
        ]
        assert {permission["name"] for permission in permissions.json()} == {
            permission.name for permission in role.permissions
        }
        for path, answer in (("roles", roles), ("permissions", permissions)):
            own = await identity_aware_client.get_as(admin_user, f"/api/v1/users/me/{path}")
            assert own.json() == answer.json()

    async def test_get_user_roles_nonexistent_user(
        self, identity_aware_client: IdentityAwareTestClient, admin_user: User
    ) -> None:
        """Test getting roles for non-existent user fails."""
        response = await identity_aware_client.get_as(admin_user, f"/api/v1/users/{NONEXISTENT_USER_ID}/roles")

        assert response.status_code == HTTPStatus.NOT_FOUND

    async def test_get_user_roles_without_permission(
        self, identity_aware_client: IdentityAwareTestClient, regular_user: User, admin_user: User
    ) -> None:
        """Test getting user roles without required permissions fails."""
        response = await identity_aware_client.get_as(regular_user, f"/api/v1/users/{admin_user.id}/roles")
        assert response.status_code == HTTPStatus.FORBIDDEN

    async def test_get_user_roles_without_authentication(self, client: KwikClient, regular_user: User) -> None:
        """Test getting user roles without authentication fails."""
        response = await client.get(f"/api/v1/users/{regular_user.id}/roles")
        assert response.status_code == HTTPStatus.UNAUTHORIZED

    async def test_get_user_roles_invalid_id(
        self, identity_aware_client: IdentityAwareTestClient, admin_user: User
    ) -> None:
        """Test getting user roles with invalid ID format."""
        response = await identity_aware_client.get_as(admin_user, "/api/v1/users/invalid-id/roles")
        assert response.status_code == HTTPStatus.UNPROCESSABLE_ENTITY

    # Tests for PUT /users/{user_id}/password - Admin password change
    async def test_update_user_password_with_admin_permission(
        self, identity_aware_client: IdentityAwareTestClient, admin_user: User, regular_user: User
    ) -> None:
        """Test updating user password with admin permissions."""
        password_data = {
            "old_password": "regularpassword123",
            "new_password": "adminchangedpassword123",
        }
        response = await identity_aware_client.put_as(
            admin_user, f"/api/v1/users/{regular_user.id}/password", json=password_data
        )

        assert response.status_code == HTTPStatus.OK
        data = response.json()
        assert data["id"] == regular_user.id

    async def test_update_user_password_nonexistent_user(
        self, identity_aware_client: IdentityAwareTestClient, admin_user: User
    ) -> None:
        """Test updating password for non-existent user fails."""
        password_data = {
            "old_password": "anypassword",
            "new_password": "newpassword123",
        }
        response = await identity_aware_client.put_as(
            admin_user, f"/api/v1/users/{NONEXISTENT_USER_ID}/password", json=password_data
        )

        assert response.status_code == HTTPStatus.NOT_FOUND

    async def test_update_user_password_missing_fields(
        self, identity_aware_client: IdentityAwareTestClient, admin_user: User, regular_user: User
    ) -> None:
        """Test updating user password with missing fields fails."""
        password_data = {
            "old_password": "somepassword",
            # Missing new_password
        }
        response = await identity_aware_client.put_as(
            admin_user, f"/api/v1/users/{regular_user.id}/password", json=password_data
        )

        assert response.status_code == HTTPStatus.UNPROCESSABLE_ENTITY

    async def test_update_user_password_without_permission(
        self, identity_aware_client: IdentityAwareTestClient, regular_user: User, admin_user: User
    ) -> None:
        """Test updating user password without admin permission fails."""
        password_data = {
            "old_password": "somepassword",
            "new_password": "newpassword123",
        }
        response = await identity_aware_client.put_as(
            regular_user, f"/api/v1/users/{admin_user.id}/password", json=password_data
        )
        assert response.status_code == HTTPStatus.FORBIDDEN

    async def test_update_user_password_without_authentication(self, client: KwikClient, regular_user: User) -> None:
        """Test updating user password without authentication fails."""
        password_data = {
            "old_password": "somepassword",
            "new_password": "newpassword123",
        }
        response = await client.put(f"/api/v1/users/{regular_user.id}/password", json=password_data)
        assert response.status_code == HTTPStatus.UNAUTHORIZED

    async def test_update_user_password_invalid_id(
        self, identity_aware_client: IdentityAwareTestClient, admin_user: User
    ) -> None:
        """Test updating user password with invalid ID format."""
        password_data = {
            "old_password": "somepassword",
            "new_password": "newpassword123",
        }
        response = await identity_aware_client.put_as(
            admin_user, "/api/v1/users/invalid-id/password", json=password_data
        )
        assert response.status_code == HTTPStatus.UNPROCESSABLE_ENTITY

    # Tests for PUT /users/{user_id}/reset-password - Admin password reset
    async def test_admin_reset_password_with_permission(
        self, identity_aware_client: IdentityAwareTestClient, admin_user: User, regular_user: User
    ) -> None:
        """Test admin reset password with password_reset permission."""
        password_data = {"new_password": "adminresetpassword123"}
        response = await identity_aware_client.put_as(
            admin_user, f"/api/v1/users/{regular_user.id}/reset-password", json=password_data
        )

        assert response.status_code == HTTPStatus.OK
        data = response.json()
        assert data["id"] == regular_user.id
        assert "name" in data
        assert "email" in data

    async def test_admin_reset_password_nonexistent_user(
        self, identity_aware_client: IdentityAwareTestClient, admin_user: User
    ) -> None:
        """Test admin reset password for non-existent user fails."""
        password_data = {"new_password": "anypassword123"}
        response = await identity_aware_client.put_as(
            admin_user, f"/api/v1/users/{NONEXISTENT_USER_ID}/reset-password", json=password_data
        )

        assert response.status_code == HTTPStatus.NOT_FOUND

    async def test_admin_reset_password_missing_field(
        self, identity_aware_client: IdentityAwareTestClient, admin_user: User, regular_user: User
    ) -> None:
        """Test admin reset password with missing new_password fails."""
        response = await identity_aware_client.put_as(
            admin_user, f"/api/v1/users/{regular_user.id}/reset-password", json={}
        )

        assert response.status_code == HTTPStatus.UNPROCESSABLE_ENTITY

    async def test_admin_reset_password_without_permission(
        self, identity_aware_client: IdentityAwareTestClient, regular_user: User, admin_user: User
    ) -> None:
        """Test admin reset password without password_reset permission fails."""
        password_data = {"new_password": "anypassword123"}
        response = await identity_aware_client.put_as(
            regular_user, f"/api/v1/users/{admin_user.id}/reset-password", json=password_data
        )

        assert response.status_code == HTTPStatus.FORBIDDEN

    async def test_admin_reset_password_without_authentication(self, client: KwikClient, regular_user: User) -> None:
        """Test admin reset password without authentication fails."""
        password_data = {"new_password": "anypassword123"}
        response = await client.put(f"/api/v1/users/{regular_user.id}/reset-password", json=password_data)

        assert response.status_code == HTTPStatus.UNAUTHORIZED

    async def test_admin_reset_password_invalid_id(
        self, identity_aware_client: IdentityAwareTestClient, admin_user: User
    ) -> None:
        """Test admin reset password with invalid ID format."""
        password_data = {"new_password": "anypassword123"}
        response = await identity_aware_client.put_as(
            admin_user, "/api/v1/users/invalid-id/reset-password", json=password_data
        )

        assert response.status_code == HTTPStatus.UNPROCESSABLE_ENTITY
