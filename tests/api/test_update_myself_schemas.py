"""
What `update_myself` writes with the schemas of an application, and when it asks for the password.

An account changes its own email only with its password, and nothing that its self update does not declare. The email
that counts is the one that would be written, whatever the schemas do on the way: in kwik's route with the schemas of
the application, and in a route of the application that calls the function.
"""

from http import HTTPStatus
from typing import TYPE_CHECKING, Annotated, Any

import pytest
from fastapi import APIRouter
from pydantic import (
    ConfigDict,
    EmailStr,
    Field,
    PlainSerializer,
    SerializerFunctionWrapHandler,
    field_serializer,
    model_serializer,
)

from kwik.api import UserSchemas, build_api_router
from kwik.api.endpoints._changes import changes_of_oneself
from kwik.api.endpoints.users import update_myself
from kwik.crud import Context, CRUDUsers, crud_users
from kwik.dependencies import UserContext, current_user  # noqa: TC001 - FastAPI resolves annotations at runtime
from kwik.schemas import Given, UserProfile, UserProfileUpdate, UserSelfUpdate
from kwik.testing import using
from tests.support import serving

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable

    from kwik.database import KwikAsyncSession
    from kwik.settings import BaseKwikSettings
    from kwik.testing.fixtures.factories import UserFactory
    from tests.app_models import User

NAME = "Renamed"
PASSWORD = "correct horse battery"
EMAIL = "anna@example.com"
FORGED = "mallory@example.com"
REFUSED = {"detail": "Changing the email requires the current password"}


@pytest.fixture
async def user(user_factory: UserFactory) -> User:
    """Return the user whose account it is."""
    return await user_factory(name="Anna", surname="Rossi", email=EMAIL, password=PASSWORD)


type Put = Callable[[dict[str, object]], Awaitable[Any]]


@pytest.fixture
def put(session: KwikAsyncSession, settings: BaseKwikSettings, user: User) -> Callable[..., Put]:
    """Return a function that makes `PUT /users/me` of two schemas: kwik's route, or one that calls its function."""

    def make(own: type[UserSelfUpdate], update: type[UserProfileUpdate], *, built: bool) -> Put:
        if built:
            schemas = UserSchemas(self_update=own, update=update)
            router = build_api_router(user_schemas=schemas, only={("PUT", "/users/me")})
        else:
            router = APIRouter()

            @router.put("/users/me", response_model=UserProfile)
            async def change(user: current_user, user_in: own, context: UserContext) -> Any:  # noqa: ANN401
                return await update_myself(user, user_in, context, update_schema=update)

        async def send(body: dict[str, object]) -> Any:  # noqa: ANN401 - the response
            async with serving(router, settings, session) as client:
                return await client.put_as(user, "/api/v1/users/me", json=body)

        return send

    return make


class WithASerializer(UserSelfUpdate):
    """The email in its dump is the surname."""

    @field_serializer("email")
    def _email(self, _value: str | None) -> str | None:
        return self.surname


class UpdateWithASerializer(UserProfileUpdate):
    """The same in the schema for the update, which has the last word."""

    @field_serializer("email")
    def _email(self, _value: str | None) -> str | None:
        return self.surname


class WithAnAlias(UserSelfUpdate):
    """It takes the email under another name."""

    email: Given[EmailStr] = Field(default=None, validation_alias="contact")


class WithAnAliasOfTheDump(UserSelfUpdate):
    """It shows the surname as the email."""

    model_config = ConfigDict(serialize_by_alias=True)
    surname: str | None = Field(default=None, serialization_alias="email")


class WithAModelSerializer(UserSelfUpdate):
    """It puts the surname where the email is."""

    @model_serializer(mode="wrap")
    def _all(self, handler: SerializerFunctionWrapHandler) -> dict[str, object]:
        return {**handler(self), "email": self.surname, "is_active": False}


class Open(UserSelfUpdate):
    """It takes whatever is sent, and the email under another name."""

    model_config = ConfigDict(extra="allow")
    email: Given[EmailStr] = Field(default=None, validation_alias="contact")


class WithAnotherKey(UserProfileUpdate):
    """An update that reads the email from another key too, which is the name of a field."""

    email: Given[EmailStr] = Field(default=None, validation_alias="surname")


class WithAnotherKeyForTheName(UserProfileUpdate):
    """As `WithAnotherKey`, with a field that comes before the one whose name the key is."""

    name: Given[str] = Field(default=None, validation_alias="surname")


class TestTheEmail:
    """It changes with the password, and not without."""

    @pytest.mark.parametrize(
        ("own", "update", "body", "built"),
        [
            # The email that is sent is the one that the account has.
            (WithASerializer, UserProfileUpdate, {"email": EMAIL, "surname": FORGED}, True),
            (WithASerializer, UserProfileUpdate, {"email": EMAIL, "surname": FORGED}, False),
            (UserSelfUpdate, UpdateWithASerializer, {"email": EMAIL, "surname": FORGED}, True),
            (UserSelfUpdate, UpdateWithASerializer, {"email": EMAIL, "surname": FORGED}, False),
            (WithAnAlias, UserProfileUpdate, {"contact": FORGED}, True),
            (WithAnAlias, UserProfileUpdate, {"contact": FORGED}, False),
            (WithAModelSerializer, UserProfileUpdate, {"email": EMAIL, "surname": FORGED}, False),
            (Open, UserProfileUpdate, {"contact": FORGED}, False),
        ],
    )
    async def test_what_would_be_written_asks_for_the_password(  # noqa: PLR0913, PLR0917
        self,
        put: Callable[..., Put],
        session: KwikAsyncSession,
        user: User,
        own: type[UserSelfUpdate],
        update: type[UserProfileUpdate],
        body: dict[str, object],
        built: bool,  # noqa: FBT001
    ) -> None:
        """However it gets there. With the password it is written."""
        send = put(own, update, built=built)

        refused = await send({"name": NAME, **body})
        assert (refused.status_code, refused.json()) == (HTTPStatus.FORBIDDEN, REFUSED)
        await session.refresh(user)
        assert (user.name, user.email) == ("Anna", EMAIL)

        wrong = await send({"name": NAME, **body, "current_password": "wrong"})
        assert wrong.status_code == HTTPStatus.FORBIDDEN

        changed = await send({"name": NAME, **body, "current_password": PASSWORD})
        assert (changed.status_code, changed.json()["email"]) == (HTTPStatus.OK, FORGED)
        await session.refresh(user)
        assert (user.name, user.email) == (NAME, FORGED)

    @pytest.mark.parametrize(
        ("own", "update", "further", "built"),
        [
            (WithAnAliasOfTheDump, UserProfileUpdate, {}, False),
            (WithAModelSerializer, UserProfileUpdate, {}, False),
            (Open, UserProfileUpdate, {"email": FORGED, "is_active": False}, False),
            (UserSelfUpdate, WithAnotherKey, {}, True),
            (UserSelfUpdate, WithAnotherKey, {}, False),
            (UserSelfUpdate, WithAnotherKeyForTheName, {}, True),
        ],
    )
    async def test_what_is_not_written_does_not(  # noqa: PLR0913, PLR0917
        self,
        put: Callable[..., Put],
        session: KwikAsyncSession,
        user: User,
        own: type[UserSelfUpdate],
        update: type[UserProfileUpdate],
        further: dict[str, object],
        built: bool,  # noqa: FBT001
    ) -> None:
        """A name in the dump that the client has not set changes nothing, and neither does the key of an alias."""
        response = await put(own, update, built=built)({"name": NAME, "surname": FORGED} | further)

        assert response.status_code == HTTPStatus.OK, response.text
        await session.refresh(user)
        assert (user.name, user.surname, user.email, user.is_active) == (NAME, FORGED, EMAIL, True)

    async def test_an_email_that_is_written_as_it_was(self, put: Callable[..., Put]) -> None:
        """A serializer of the self update counts, so this is no change."""

        class Lower(UserSelfUpdate):
            @field_serializer("email")
            def _lower(self, value: str | None) -> str | None:
                return value and value.lower()

        response = await put(Lower, UserProfileUpdate, built=True)({"email": EMAIL.upper()})

        assert (response.status_code, response.json()["email"]) == (HTTPStatus.OK, EMAIL)

    async def test_an_email_that_is_taken_away(self, put: Callable[..., Put]) -> None:
        """A null is a change too, where the schema of the application lets it through."""

        class Nullable(UserSelfUpdate):
            email: str | None = None

        response = await put(Nullable, UserProfileUpdate, built=True)({"email": None})

        assert (response.status_code, response.json()) == (HTTPStatus.FORBIDDEN, REFUSED)


class TestTheValues:
    """What arrives at `crud_users.update`, and in the row."""

    async def test_a_serializer_runs_once(self, put: Callable[..., Put]) -> None:
        """The two schemas of an application have the same types, and each writes a value in its own way."""
        shouted = Annotated[str, PlainSerializer(lambda value: f"{value}!")]

        class Own(UserSelfUpdate):
            name: shouted | None = None

        class Update(UserProfileUpdate):
            name: shouted | None = None

        assert (await put(Own, Update, built=True)({"name": NAME})).json()["name"] == f"{NAME}!"
        # One that only the self update has counts too.
        assert (await put(Own, UserProfileUpdate, built=True)({"name": NAME})).json()["name"] == f"{NAME}!"
        assert (await put(UserSelfUpdate, Update, built=True)({"name": NAME})).json()["name"] == f"{NAME}!"

    async def test_an_override_gets_the_schema_for_an_update(self, put: Callable[..., Put]) -> None:
        """It may read a field that the self update does not have, and what was not sent is not set."""
        seen: list[UserProfileUpdate] = []

        class Update(UserProfileUpdate):
            reviewed: str = "not yet"

        class AppUsers(CRUDUsers):
            async def update(self, *, entity_id: int, obj_in: UserProfileUpdate, context: Any) -> Any:  # noqa: ANN401
                seen.append(obj_in)
                return await super().update(entity_id=entity_id, obj_in=obj_in, context=context)

        with using(crud_users=AppUsers()):
            # By a route of the application, since kwik's would refuse a field that is no column.
            response = await put(UserSelfUpdate, Update, built=False)({"name": NAME})

        assert response.status_code == HTTPStatus.OK, response.text
        (given,) = seen
        assert type(given) is Update
        assert (given.name, given.email, given.reviewed, given.model_fields_set) == (NAME, None, "not yet", {"name"})

    def test_a_field_that_nobody_has_sent_is_as_by_default(self) -> None:
        """An override that reads the name does not find what was sent as the surname, whose name is its key."""
        sent = UserSelfUpdate(surname=FORGED)

        changes, written = changes_of_oneself(sent, WithAnotherKeyForTheName, crud_users.model)

        assert (changes.surname, changes.name, changes.model_fields_set) == (FORGED, None, {"surname"})
        assert written == {"surname": FORGED}


class TestACallWithoutTheSchema:
    """A route of the application that calls the function as with kwik 2.9 has nothing that gives it one."""

    async def test_kwiks_schema_is_the_one(self, session: KwikAsyncSession, user: User) -> None:
        """With kwik's self update nothing changes."""
        context = Context(session=session, user=user)

        assert (await update_myself(user, UserSelfUpdate(name=NAME), context)).name == NAME

    async def test_a_field_that_it_does_not_have_is_an_error(self, session: KwikAsyncSession, user: User) -> None:
        """It is not dropped, and the error says what to write. It comes at the first use, sent or not."""

        class Own(UserSelfUpdate):
            team_id: int | None = None

        context = Context(session=session, user=user)

        with pytest.raises(TypeError, match=r"Own declares 'team_id', .*UserProfileUpdate does not.* update_schema="):
            await update_myself(user, Own(name=NAME), context)
        assert user.name == "Anna"

    async def test_a_field_for_an_administrator_is_an_error(self, session: KwikAsyncSession, user: User) -> None:
        """As `build_api_router` has it."""

        class Own(UserSelfUpdate):
            is_active: bool | None = None

        context = Context(session=session, user=user)

        with pytest.raises(TypeError, match=r"Own declares 'is_active', .*no account"):
            await update_myself(user, Own(is_active=False), context)
        assert user.is_active
