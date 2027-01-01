"""
What `build_api_router` refuses of the schemas that an application gives to kwik's routes.

The early error for what a schema may not do, with the schema, the field and what to write. The class of the
application is none of the database: nothing is written here.
"""

from datetime import datetime  # noqa: TC003 - pydantic and SQLAlchemy resolve annotations at runtime
from typing import TYPE_CHECKING, Any

import pytest
from pydantic import (
    AliasChoices,
    AliasGenerator,
    AliasPath,
    BaseModel,
    ConfigDict,
    Field,
    SerializerFunctionWrapHandler,
    computed_field,
    field_serializer,
    model_serializer,
)
from pydantic.alias_generators import to_camel
from sqlalchemy import ForeignKey
from sqlalchemy.ext.hybrid import hybrid_property
from sqlalchemy.orm import DeclarativeBase, Mapped, column_property, mapped_column, relationship, synonym

from kwik.api import PermissionSchemas, RoleSchemas, UserSchemas, build_api_router
from kwik.crud import CRUDPermissions, CRUDRoles, CRUDUsers
from kwik.schemas import (
    PermissionDefinition,
    PermissionProfile,
    PermissionUpdate,
    RoleDefinition,
    RoleProfile,
    RoleUpdate,
    UserProfile,
    UserProfileUpdate,
    UserRegistration,
    UserSelfUpdate,
)
from kwik.testing import using

if TYPE_CHECKING:
    from collections.abc import Callable, Generator


class _Base(DeclarativeBase):
    """A base of its own, so that the tables of these tests are in no database."""


class _ColumnsOfKwik:
    """Stands for `UserColumns`, `RoleColumns` and `PermissionColumns` at once."""

    __kwik_table__ = "users"

    id: Mapped[int] = mapped_column(primary_key=True)
    name: Mapped[str] = mapped_column()
    surname: Mapped[str] = mapped_column()
    email: Mapped[str] = mapped_column()
    hashed_password: Mapped[str] = mapped_column()
    is_active: Mapped[bool] = mapped_column()
    creation_time: Mapped[datetime] = mapped_column()


class Team(_Base):
    """What somebody belongs to."""

    __tablename__ = "teams"

    id: Mapped[int] = mapped_column(primary_key=True)


class Person(_ColumnsOfKwik, _Base):
    """The class of an application, with a column of its own and every other way to name one."""

    __tablename__ = "people"

    level: Mapped[int | None]
    team_id: Mapped[int | None] = mapped_column(ForeignKey(Team.id))
    team: Mapped[Team | None] = relationship()
    rank: Mapped[int | None] = synonym("level")
    password_hash: Mapped[str] = synonym("hashed_password")

    @hybrid_property
    def grade(self) -> int | None:
        """Return the level, for a hybrid property that can be set."""
        return self.level

    @grade.inplace.setter
    def _set_grade(self, value: int | None) -> None:
        self.level = value

    @hybrid_property
    def title(self) -> str:
        """Return the name, for a hybrid property that cannot be set."""
        return self.name


class Renamed(_ColumnsOfKwik, _Base):
    """A class whose column for the hash has another name in the database."""

    __tablename__ = "renamed"

    hashed_password: Mapped[str] = mapped_column("password_digest")


Person.login = column_property(Person.__table__.c.email)
Person.secret = column_property(Person.__table__.c.hashed_password)
Person.shout = column_property(Person.__table__.c.name + "!")


class Whole(UserProfileUpdate):
    """An update with the columns of the application, so that a self update may have them too."""

    level: int | None = None
    team_id: int | None = None


# The places of the schemas that write, with kwik's own, and the function that hands one to the router.
PLACES: dict[str, tuple[type[BaseModel], Callable[[Any], object]]] = {
    "registration": (UserRegistration, lambda own: build_api_router(user_schemas=UserSchemas(registration=own))),
    "update": (UserProfileUpdate, lambda own: build_api_router(user_schemas=UserSchemas(update=own))),
    "self_update": (
        UserSelfUpdate,
        lambda own: build_api_router(user_schemas=UserSchemas(self_update=own, update=Whole)),
    ),
    "role": (RoleDefinition, lambda own: build_api_router(role_schemas=RoleSchemas(definition=own))),
    "role_update": (RoleUpdate, lambda own: build_api_router(role_schemas=RoleSchemas(update=own))),
    "permission": (
        PermissionDefinition,
        lambda own: build_api_router(permission_schemas=PermissionSchemas(definition=own)),
    ),
    "permission_update": (
        PermissionUpdate,
        lambda own: build_api_router(permission_schemas=PermissionSchemas(update=own)),
    ),
}


# The same for the profiles.
PROFILES: list[tuple[type[Any], Callable[[Any], object]]] = [
    (UserProfile, lambda own: build_api_router(user_schemas=UserSchemas(profile=own))),
    (RoleProfile, lambda own: build_api_router(role_schemas=RoleSchemas(profile=own))),
    (PermissionProfile, lambda own: build_api_router(permission_schemas=PermissionSchemas(profile=own))),
]


@pytest.fixture(autouse=True)
def _own_class() -> Generator[None]:
    """Let the three CRUD objects work with `Person`."""
    users, roles, permissions = CRUDUsers(), CRUDRoles(), CRUDPermissions()
    for each in (users, roles, permissions):
        each.model = Person
    with using(crud_users=users, crud_roles=roles, crud_permissions=permissions):
        yield


@pytest.fixture(params=PLACES)
def place(request: pytest.FixtureRequest) -> tuple[type[Any], Callable[[Any], object]]:
    """Return each schema of kwik that writes, and what gives the router one that is derived from it."""
    return PLACES[request.param]


class TestTheClasses:
    """Each schema is derived from kwik's of its place."""

    def test_another_schema_is_a_type_error(self) -> None:
        """It names each that is wrong, and the class to derive from."""

        class SignUp(BaseModel):
            name: str

        schemas: Any = {"registration": SignUp, "self_update": UserProfileUpdate, "profile": UserProfile(**PROFILE)}

        with pytest.raises(TypeError) as refused:
            build_api_router(user_schemas=UserSchemas(**schemas))

        assert str(refused.value) == (
            "UserSchemas takes classes that are derived from kwik's: "
            "registration=SignUp is not derived from kwik.schemas.UserRegistration; "
            "self_update=UserProfileUpdate is not derived from kwik.schemas.UserSelfUpdate; "
            "profile is an object of UserProfile, and not a class derived from kwik.schemas.UserProfile"
        )

    def test_the_schemas_of_another_argument_are_a_type_error(self) -> None:
        """Also a class in place of an object of it."""
        for wrong in (RoleSchemas(), UserSchemas, UserRegistration, {}):
            with pytest.raises(TypeError, match=r"user_schemas takes UserSchemas\(\.\.\.\), and got "):
                build_api_router(user_schemas=wrong)  # type: ignore[arg-type]

    def test_kwiks_own_are_not_refused(self) -> None:
        """The same as without the arguments."""
        built = build_api_router(
            user_schemas=UserSchemas(), role_schemas=RoleSchemas(), permission_schemas=PermissionSchemas()
        )

        assert len(built.routes) == len(build_api_router().routes)

    def test_they_take_keywords_only_and_do_not_change(self) -> None:
        """What a router was built with stays what it was."""
        with pytest.raises(TypeError, match="positional"):
            UserSchemas(UserRegistration)  # type: ignore[misc]
        with pytest.raises(AttributeError):
            UserSchemas().profile = UserProfile  # type: ignore[misc]


PROFILE = {"id": 1, "name": "Anna", "surname": "Rossi", "email": "anna@example.com", "is_active": True}


class TestTheFields:
    """In each of the seven schemas that write."""

    @pytest.mark.parametrize(
        ("name", "told"),
        [
            ("nickname", "'nickname' is no column of Person"),
            # An expression, which is an attribute like a column.
            ("shout", "'shout' is no column of Person"),
            ("id", "'id' is for the server alone"),
            ("hashed_password", "'hashed_password' is for the server alone"),
            ("creation_time", "'creation_time' is for the server alone"),
            ("password_hash", "'password_hash' is for the server alone"),
            ("team", "'team' is a relationship of Person"),
            ("rank", "'rank' is a synonym of 'level'"),
            ("grade", "'grade' is a hybrid property"),
            ("title", "'title' is a hybrid property"),
            # Of kwik's own columns one has another name, by which nothing would ask for the password.
            ("login", "'login' is a second name for the column of 'email'"),
        ],
    )
    def test_a_field_that_writes_no_column_of_its_own(
        self, place: tuple[type[Any], Callable[[Any], object]], name: str, told: str
    ) -> None:
        """The error names the schema, the field and what it is."""
        kwiks, give = place
        own = type("Own", (kwiks,), {"__annotations__": {name: Any}})

        with pytest.raises(ValueError, match=f"=Own cannot write to Person: .*{told}"):
            give(own)

    def test_a_column_of_the_application_is_not_refused(self, place: tuple[type[Any], Callable[[Any], object]]) -> None:
        """That is what the schemas are for, also with a serializer of the field and another name for the client."""
        kwiks, give = place

        class Own(kwiks):
            level: int | None = Field(default=None, validation_alias="position")
            team_id: int | None = Field(default=None, alias="team", serialization_alias="team_id")

            @field_serializer("level")
            def _level(self, value: int | None) -> int | None:
                return value

        give(Own)

    def test_extras(self, place: tuple[type[Any], Callable[[Any], object]]) -> None:
        """They take every name, also when a base of the application says so."""
        kwiks, give = place

        class Loose(BaseModel):
            model_config = ConfigDict(extra="allow")

        class Own(kwiks, Loose): ...

        with pytest.raises(ValueError, match=r"=Own cannot write to Person: extra='allow' .*extra='ignore'"):
            give(Own)

    def test_a_computed_field(self, place: tuple[type[Any], Callable[[Any], object]]) -> None:
        """Whatever its name is."""
        kwiks, give = place

        class Own(kwiks):
            @computed_field
            @property
            def initials(self) -> str:
                return "AR"

        with pytest.raises(ValueError, match=r"=Own cannot write to Person: 'initials' is a computed field"):
            give(Own)

    def test_a_serializer_of_the_model(self, place: tuple[type[Any], Callable[[Any], object]]) -> None:
        """One of a field is what to write in its place."""
        kwiks, give = place

        class Own(kwiks):
            @model_serializer(mode="wrap")
            def _all(self, handler: SerializerFunctionWrapHandler) -> dict[str, object]:
                return handler(self)

        with pytest.raises(ValueError, match=r"=Own cannot write to Person: the model_serializer '_all' .*field_ser"):
            give(Own)

    @pytest.mark.parametrize("names", [{"serialization_alias": "email"}, {"alias": "email"}])
    def test_an_alias_of_the_dump(
        self, place: tuple[type[Any], Callable[[Any], object]], names: dict[str, str]
    ) -> None:
        """An `alias` counts for both directions, and `validation_alias` is what to write."""
        kwiks, give = place

        class Own(kwiks):
            level: int | None = Field(default=None, **names)

        told = r"=Own cannot write to Person: 'level' has the serialization alias 'email': .*validation_alias='email'"
        with pytest.raises(ValueError, match=told):
            give(Own)

    def test_an_alias_that_is_generated(self, place: tuple[type[Any], Callable[[Any], object]]) -> None:
        """One for the names that a client sends is not refused."""
        kwiks, give = place

        class Camel(kwiks):
            model_config = ConfigDict(alias_generator=to_camel)
            team_id: int | None = None

        class In(kwiks):
            model_config = ConfigDict(alias_generator=AliasGenerator(validation_alias=to_camel))
            team_id: int | None = None

        with pytest.raises(ValueError, match="'team_id' has the serialization alias 'teamId'"):
            give(Camel)
        give(In)

    def test_everything_that_is_wrong_with_a_schema_is_told_at_once(self) -> None:
        """Not one thing after the other."""

        class Own(UserRegistration):
            model_config = ConfigDict(extra="allow")
            id: int
            nickname: str
            level: int = Field(alias="position")

            @computed_field
            @property
            def initials(self) -> str:
                return "AR"

        with pytest.raises(ValueError, match=r"^UserSchemas: registration=Own cannot write to Person: ") as refused:
            build_api_router(user_schemas=UserSchemas(registration=Own))

        for told in ("'id' is for", "'nickname' is no", "'level' has the", "'initials' is a", "extra='allow'"):
            assert told in str(refused.value)


class TestTheProfiles:
    """What an answer shows: anything but the hash of a password."""

    @pytest.mark.parametrize(
        ("name", "key"),
        [
            ("hashed_password", {}),
            # Other names that the class has for the column.
            ("password_hash", {}),
            ("secret", {}),
            # A profile reads the attribute that the key names.
            ("shown", {"validation_alias": "hashed_password"}),
            ("shown", {"alias": "secret"}),
            ("shown", {"validation_alias": AliasChoices("nothing", "password_hash")}),
            ("shown", {"validation_alias": AliasPath("hashed_password")}),
        ],
    )
    def test_the_hash_of_a_password(self, name: str, key: dict[str, Any]) -> None:
        """It is refused by the column, whatever its name is, in each of the three profiles."""
        for kwiks, give in PROFILES:
            own = type("Own", (kwiks,), {"__annotations__": {name: str}, name: Field(**key)})

            with pytest.raises(ValueError, match=rf"profile=Own would show .*{name!r}.* hash of a password"):
                give(own)

    def test_the_hash_in_a_column_of_another_name(self) -> None:
        """The attribute stays kwik's, also where the application declares it for a column that it calls otherwise."""
        users = CRUDUsers()
        users.model = Renamed

        class Own(UserProfile):
            hashed_password: str

        with using(crud_users=users), pytest.raises(ValueError, match=r"'hashed_password' of Renamed, the hash"):
            build_api_router(user_schemas=UserSchemas(profile=Own))

    def test_everything_else(self) -> None:
        """The key and the audit columns are for the server to write, and for everybody to read."""
        for kwiks, give in PROFILES:

            class Own(kwiks):
                creation_time: datetime
                level: int | None
                login: str
                position: int | None = Field(validation_alias=AliasChoices("rank", "level"))

            give(Own)


class TestThePasswords:
    """Two fields are for kwik and no columns."""

    def test_each_has_its_place(self) -> None:
        """Anywhere else they are fields like others."""

        class Own(UserProfileUpdate):
            password: str | None = None

        class OwnSelf(UserSelfUpdate):
            password: str | None = None

        with pytest.raises(ValueError, match=r"update=Own .*'password' is no column of Person"):
            build_api_router(user_schemas=UserSchemas(update=Own))
        with pytest.raises(ValueError, match=r"self_update=OwnSelf .*'password' is no column of Person"):
            build_api_router(user_schemas=UserSchemas(self_update=OwnSelf))


class TestAnAccountOfOnesOwn:
    """What somebody may change about themselves."""

    def test_nobody_switches_themselves_on_or_off(self) -> None:
        """`is_active` is for an administrator, though the update has it."""

        class Own(UserSelfUpdate):
            is_active: bool | None = None

        with pytest.raises(ValueError, match=r"self_update=Own .*'is_active' is for an administrator"):
            build_api_router(user_schemas=UserSchemas(self_update=Own))

    def test_a_field_that_the_update_does_not_have(self) -> None:
        """It would be lost on the way to `crud_users.update`."""

        class Own(UserSelfUpdate):
            level: int | None = None

        with pytest.raises(ValueError, match=r"self_update=Own .*'level' is no field of UserProfileUpdate"):
            build_api_router(user_schemas=UserSchemas(self_update=Own))


class TestWhoDecidesAboutPermissions:
    """A column of the application may, and kwik asks `permission_names` what somebody holds."""

    @pytest.mark.parametrize("place", ["registration", "update"])
    def test_a_has_permissions_of_ones_own(self, place: str) -> None:
        """It says more than `permission_names`, which nobody has replaced."""
        kwiks, give = PLACES[place]

        class Own(kwiks):
            level: int | None = None

        class OldUsers(CRUDUsers):
            async def has_permissions(self, **_: object) -> bool:
                return True

        class NewUsers(OldUsers):
            async def permission_names(self, **_: object) -> frozenset[str]:
                return frozenset()

        old, new = OldUsers(), NewUsers()
        old.model = new.model = Person
        told = r"'level' .*OldUsers replaces has_permissions.* permission_names"
        with using(crud_users=old), pytest.raises(ValueError, match=told):
            give(Own)
        with using(crud_users=old):
            build_api_router(user_schemas=UserSchemas())
        with using(crud_users=new):
            give(Own)
