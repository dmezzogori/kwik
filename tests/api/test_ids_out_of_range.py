"""An id that no column can hold is one that no row has, on every route of kwik that takes an id."""

from __future__ import annotations

from http import HTTPStatus
from typing import TYPE_CHECKING

import pytest
from fastapi.routing import iter_route_contexts

from kwik.api import build_api_router
from tests.support import admin_headers_for

if TYPE_CHECKING:
    from kwik.models import User
    from kwik.testing.client import KwikClient
    from kwik.testing.fixtures.factories import RoleFactory

API = "/api/v1"
TOO_LARGE = 99999999999999
PASSWORD = "testpassword123"
# A body that every route takes: each reads the fields that it knows.
BODY = {
    "name": "other",
    "is_active": True,
    "permission_id": TOO_LARGE,
    "user_id": TOO_LARGE,
    "old_password": PASSWORD,
    "new_password": PASSWORD,
}
# It lists every user when the role does not exist.
AVAILABLE_USERS = "/roles/{role_id}/available-users"

ROUTES = sorted(
    (method, route.path)
    for route in iter_route_contexts(build_api_router().routes)
    if "_id}" in route.path
    for method in route.methods
)
# The routes with a second id, in the path or in the body.
ROUTES_OF_A_ROLE = [
    ("DELETE", "/roles/{role_id}/permissions/{permission_id}"),
    ("DELETE", "/roles/{role_id}/users/{user_id}"),
    ("POST", "/roles/{role_id}/permissions"),
    ("POST", "/roles/{role_id}/users"),
]


async def status_of(client: KwikClient, user: User, method: str, path: str, **ids: int) -> int:
    """Send a request with these ids in its path, and one that no column can hold for each other id."""
    ids = {"role_id": TOO_LARGE, "permission_id": TOO_LARGE, "user_id": TOO_LARGE, **ids}
    headers = await admin_headers_for(client, user)
    response = await client.request(method, API + path.format(**ids), json=BODY, headers=headers)
    return response.status_code


@pytest.mark.parametrize(("method", "path"), ROUTES)
async def test_no_row_has_the_id(client: KwikClient, admin_user: User, method: str, path: str) -> None:
    """The answer is that for any other id without a row."""
    expected = HTTPStatus.OK if path == AVAILABLE_USERS else HTTPStatus.NOT_FOUND

    assert await status_of(client, admin_user, method, path) == expected


@pytest.mark.parametrize(("method", "path"), ROUTES_OF_A_ROLE)
async def test_no_row_has_the_second_id(
    client: KwikClient,
    admin_user: User,
    role_factory: RoleFactory,
    method: str,
    path: str,
) -> None:
    """The role exists, and the permission or the user does not."""
    role = await role_factory(name="existing")

    status = await status_of(client, admin_user, method, path, role_id=role.id)

    assert status == HTTPStatus.NOT_FOUND


async def test_nobody_to_impersonate(client: KwikClient, admin_user: User) -> None:
    """The id is a parameter of the query."""
    headers = await admin_headers_for(client, admin_user)

    response = await client.post(f"{API}/login/impersonate?user_id={TOO_LARGE}", headers=headers)

    assert response.status_code == HTTPStatus.NOT_FOUND


@pytest.mark.parametrize("collection", ["users", "roles", "permissions"])
async def test_a_list_with_a_number_out_of_range(client: KwikClient, admin_user: User, collection: str) -> None:
    """A filter is refused as one of another type is, and so is a page that PostgreSQL has no number for."""
    path = f"{API}/{collection}/"
    headers = await admin_headers_for(client, admin_user)

    filtered = await client.get(f"{path}?filter_key=id&value={TOO_LARGE}", headers=headers)
    assert filtered.status_code == HTTPStatus.BAD_REQUEST
    assert filtered.json() == {"detail": f"Invalid filter value '{TOO_LARGE}': out of range"}

    beyond = await client.get(f"{path}?skip={TOO_LARGE}", headers=headers)
    assert beyond.status_code == HTTPStatus.OK
    assert beyond.json()["data"] == []

    for parameter in ("skip", "limit"):
        response = await client.get(f"{path}?{parameter}={TOO_LARGE**2}", headers=headers)
        assert response.status_code == HTTPStatus.UNPROCESSABLE_ENTITY
