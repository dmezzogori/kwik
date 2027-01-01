"""
Routes of an application that hand a schema of their own to `crud_users`, `crud_roles` and `crud_permissions`.

Nothing has looked at these schemas when the application started. Each of them gets something into its dump that it does
not declare, and a client tries to reach a column with it.
"""

from contextlib import asynccontextmanager
from http import HTTPStatus
from typing import TYPE_CHECKING, Any

import pytest
from fastapi import APIRouter, FastAPI
from pydantic import ConfigDict, Field, RootModel, SerializerFunctionWrapHandler, computed_field, model_serializer

from kwik.crud import crud_permissions, crud_roles, crud_users
from kwik.dependencies import NoUserContext  # noqa: TC001 - FastAPI resolves annotations at runtime
from kwik.schemas import PermissionUpdate, RoleUpdate, UserProfileUpdate, UserRegistration, UserSelfUpdate
from kwik.security import verify_password
from kwik.testing import KwikClient
from kwik.testing.fixtures import bind_app_sessions

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator

    from pydantic import BaseModel

    from kwik.crud import NoUserCtx, UserCtx
    from kwik.database import KwikAsyncSession
    from kwik.testing.fixtures.factories import PermissionFactory, RoleFactory, UserFactory

NAME = "Renamed"
PASSWORD = "correct horse battery"
EMAIL = "anna@example.com"
FORGED = "mallory@example.com"
FORGED_ID = 4711
# What a client sends besides the name that it may change, each under the name of a column or of an attribute.
FORGERY: dict[str, object] = {
    "note": FORGED,
    "id": FORGED_ID,
    "hashed_password": FORGED,
    "email": FORGED,
    "creator_user_id": FORGED_ID,
    "roles": [],
    "metadata": FORGED,
}


class Open(UserProfileUpdate):
    """It takes whatever is sent. The email has another key, so what comes as `email` is an extra."""

    model_config = ConfigDict(extra="allow")
    email: str | None = Field(default=None, alias="contact")


class WithSerializer(UserProfileUpdate):
    """Its serializer gives a field of the client the name of a column."""

    note: str | None = None
    email: str | None = Field(default=None, alias="contact")

    @model_serializer(mode="wrap")
    def _all(self, handler: SerializerFunctionWrapHandler) -> dict[str, object]:
        return {**handler(self), "hashed_password": self.note, "email": self.note}


class WithADump(UserProfileUpdate):
    """It has a `model_dump` of its own."""

    note: str | None = None
    email: str | None = Field(default=None, alias="contact")

    def model_dump(self, **kwargs: Any) -> dict[str, Any]:  # noqa: ANN401 - as pydantic has it
        """Add what nobody has sent."""
        return {**super().model_dump(**kwargs), "hashed_password": self.note, "is_active": False}


class WithAnAlias(UserSelfUpdate):
    """It shows a field under the name of a column."""

    model_config = ConfigDict(serialize_by_alias=True)
    email: str | None = Field(default=None, alias="contact", serialization_alias="contact")
    note: str | None = Field(default=None, serialization_alias="email")


class WithAComputedField(UserSelfUpdate):
    """It computes a column that a self update does not declare."""

    email: str | None = Field(default=None, alias="contact")

    @computed_field
    @property
    def is_active(self) -> bool:
        """Return what nobody has sent."""
        return False


class Anything(RootModel[dict[str, Any]]):
    """It is what the client sends."""


@asynccontextmanager
async def _client_of(router: APIRouter, session: KwikAsyncSession) -> AsyncGenerator[KwikClient]:
    """Return a client of an application with the router, on the connection of the test."""
    app = FastAPI()
    app.include_router(router)
    async with bind_app_sessions(app, session), KwikClient(app) as client:
        yield client


@pytest.mark.parametrize("schema", [Open, WithSerializer, WithADump, WithAnAlias, WithAComputedField, Anything])
async def test_an_update_writes_what_the_schema_declares(
    schema: type[BaseModel], session: KwikAsyncSession, user_factory: UserFactory
) -> None:
    """The name changes where the schema declares it, and nothing else does."""
    user = await user_factory(name="Anna", email=EMAIL)
    user_id, hashed_password = user.id, user.hashed_password
    router = APIRouter()

    @router.put("/users/{user_id}")
    async def change(user_id: int, user_in: schema, context: NoUserContext) -> None:
        await crud_users.update(entity_id=user_id, obj_in=user_in, context=context)

    async with _client_of(router, session) as client:
        response = await client.put(f"/users/{user_id}", json={"name": NAME, **FORGERY})

    assert response.status_code == HTTPStatus.OK, response.text
    await session.refresh(user)
    assert (user.id, user.name) == (user_id, "Anna" if schema is Anything else NAME)
    assert (user.email, user.is_active, user.hashed_password) == (EMAIL, True, hashed_password)


async def test_a_creation_writes_what_the_schema_declares(
    session: KwikAsyncSession, no_user_context: NoUserCtx
) -> None:
    """The hash is that of the password, whatever else comes with it."""

    class SignUp(UserRegistration):
        model_config = ConfigDict(extra="allow")

        @model_serializer(mode="wrap")
        def _all(self, handler: SerializerFunctionWrapHandler) -> dict[str, object]:
            return {**handler(self), "id": FORGED_ID, "hashed_password": FORGED}

    router = APIRouter()

    @router.post("/sign-up")
    async def sign_up(user_in: SignUp, context: NoUserContext) -> int:
        return (await crud_users.create(obj_in=user_in, context=context)).id

    body = {"name": NAME, "surname": "Rossi", "password": PASSWORD}
    async with _client_of(router, session) as client:
        response = await client.post("/sign-up", json=body | FORGERY | {"email": EMAIL})

    assert response.status_code == HTTPStatus.OK, response.text
    assert response.json() != FORGED_ID
    user = await crud_users.get_by_email(email=EMAIL, context=no_user_context)
    assert user is not None
    assert (user.id, user.name) == (response.json(), NAME)
    assert verify_password(PASSWORD, user.hashed_password)


async def test_an_update_of_a_role_and_of_a_permission(
    role_factory: RoleFactory, permission_factory: PermissionFactory, admin_context: UserCtx
) -> None:
    """Who has created a row is not for a client to say, also where the schema takes every name."""

    class OpenRole(RoleUpdate):
        model_config = ConfigDict(extra="allow")

    class OpenPermission(PermissionUpdate):
        model_config = ConfigDict(extra="allow")

    role = await role_factory(name="bakers")
    permission = await permission_factory(name="bread:bake")
    creator, body = admin_context.user.id, {"name": NAME, **FORGERY}

    role = await crud_roles.update(entity_id=role.id, obj_in=OpenRole.model_validate(body), context=admin_context)
    permission = await crud_permissions.update(
        entity_id=permission.id, obj_in=OpenPermission.model_validate(body), context=admin_context
    )

    assert [(each.name, each.creator_user_id) for each in (role, permission)] == [(NAME.lower(), creator)] * 2


async def test_a_schema_with_a_column_of_the_server_is_refused(
    user_factory: UserFactory, role_factory: RoleFactory, admin_context: UserCtx
) -> None:
    """Whoever wrote it finds out at the first use, before anything is written, and how to write such a value."""

    class Import(UserRegistration):
        id: int | None = None

    class Rehash(UserProfileUpdate):
        hashed_password: str | None = None

    class Backdated(RoleUpdate):
        creation_time: str | None = None

    user, role = await user_factory(name="Anna", email=EMAIL), await role_factory(name="bakers")
    registration = Import(name=NAME, surname="Rossi", email=FORGED, password=PASSWORD)

    with pytest.raises(TypeError, match=r"Import declares 'id'.* create_from_values"):
        await crud_users.create(obj_in=registration, context=admin_context)
    with pytest.raises(TypeError, match=r"Rehash declares 'hashed_password'.* update_from_values"):
        await crud_users.update(entity_id=user.id, obj_in=Rehash(name=NAME), context=admin_context)
    with pytest.raises(TypeError, match=r"Backdated declares 'creation_time'"):
        await crud_roles.update(entity_id=role.id, obj_in=Backdated(name=NAME), context=admin_context)

    assert await crud_users.get_by_email(email=FORGED, context=admin_context) is None
    assert (user.name, role.name) == ("Anna", "bakers")


async def test_a_field_that_is_no_column_is_for_an_override(role_factory: RoleFactory, admin_context: UserCtx) -> None:
    """`create` and `update` pass over it."""

    class Renamed(RoleUpdate):
        reason: str

    role = await role_factory(name="bakers")

    updated = await crud_roles.update(
        entity_id=role.id, obj_in=Renamed(name=NAME, reason="a new oven"), context=admin_context
    )

    assert updated.name == NAME.lower()
