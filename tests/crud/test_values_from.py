"""
Tests of `values_from`: of all that a schema can carry, only the fields that it declares reach the columns of a row.

Whatever a client can put into a body is tried here, with the schemas that an application could have written. They need
no database: what comes back is what `create` and `update` of users, roles and permissions write.
"""

import warnings
from copy import copy
from dataclasses import dataclass
from datetime import datetime  # noqa: TC003 - pydantic and SQLAlchemy resolve annotations at runtime
from typing import TYPE_CHECKING, Any, NamedTuple

import pytest
from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    PrivateAttr,
    RootModel,
    computed_field,
    field_serializer,
    model_serializer,
)
from sqlalchemy import JSON, Column, ForeignKey, String, Table, inspect
from sqlalchemy.ext.hybrid import hybrid_property
from sqlalchemy.orm import DeclarativeBase, Mapped, column_property, composite, mapped_column, relationship, synonym

from kwik.crud._values import _SERVER_COLUMNS, refuse_columns_for, values_from, with_columns
from kwik.models import RecordInfoMixin
from kwik.schemas import UserProfileUpdate, UserRegistration
from tests.app_models import Role, User

if TYPE_CHECKING:
    from pydantic import SerializerFunctionWrapHandler

NAME = "Anna"
EMAIL = "anna@example.com"
OTHER_EMAIL = "mallory@example.com"
HASH = "$2b$12$the-hash-of-somebody"
PASSWORD = "correct horse battery"
SHORT_PASSWORD = "short"
COMPANY = "Bakery"
LEVEL = 3


class _Base(DeclarativeBase):
    """A base of its own, so that the tables of these tests are in no database."""


class Team(_Base):
    """What a member belongs to."""

    __tablename__ = "teams"

    id: Mapped[int] = mapped_column(primary_key=True)


class Place(NamedTuple):
    """Two columns of a member as one value."""

    name: str
    email: str | None


class Member(_Base):
    """A model with every kind of attribute that SQLAlchemy has for a class."""

    __tablename__ = "members"

    id: Mapped[int] = mapped_column(primary_key=True)
    name: Mapped[str]
    email: Mapped[str | None]
    level: Mapped[int | None]
    address: Mapped[dict[str, Any] | None] = mapped_column(JSON)
    team_id: Mapped[int | None] = mapped_column(ForeignKey(Team.id))
    # The attribute and the column have different names.
    company: Mapped[str | None] = mapped_column("firm")
    secret: Mapped[str] = mapped_column("hashed_password", String)
    made_at: Mapped[datetime | None] = mapped_column("creation_time")
    root: Mapped[dict[str, Any] | None] = mapped_column(JSON)

    team: Mapped[Team | None] = relationship()
    place: Mapped[Place] = composite("name", "email")
    rank: Mapped[int | None] = synonym("level")
    grade: Mapped[int | None] = synonym("rank")
    squad: Mapped[Team | None] = synonym("team")
    password_hash: Mapped[str] = synonym("secret")

    @hybrid_property
    def label(self) -> str:
        """Return the name, for the hybrid property that can be set."""
        return self.name

    @label.inplace.setter
    def _set_label(self, value: str) -> None:
        self.name = value

    @hybrid_property
    def title(self) -> str:
        """Return the name, for the hybrid property that cannot be set."""
        return self.name

    @property
    def nickname(self) -> str:
        """Return the name, for the property that is Python's."""
        return self.name

    @nickname.setter
    def nickname(self, value: str) -> None:
        self.name = value


class Manager(Member):
    """A model that is joined to the table of another one, with a key of its own beside that one's."""

    __tablename__ = "managers"

    manager_id: Mapped[int] = mapped_column(ForeignKey(Member.id), primary_key=True)
    budget: Mapped[int | None]


class Listed(_Base):
    """A model whose table has no key, as a view: the mapper says what it is."""

    __table__ = Table("listed", _Base.metadata, Column("code", String), Column("name", String))
    __mapper_args__ = {"primary_key": [__table__.c.code]}  # noqa: RUF012 - as SQLAlchemy reads it


class _ColumnsOfKwik:
    """Stands for `UserColumns`, which has its names for the columns of its table."""

    __kwik_table__ = "users"

    id: Mapped[int] = mapped_column(primary_key=True)
    email: Mapped[str] = mapped_column()


class Account(_ColumnsOfKwik, _Base):
    """A user of an application, where the class has a second name for two columns."""

    __tablename__ = "accounts"

    level: Mapped[int | None]


Account.login = column_property(Account.__table__.c.email)
Account.rank = column_property(Account.__table__.c.level)
Member.shout = column_property(Member.__table__.c.name + "!")


class Kitchen(_Base):
    """A model whose columns have the names of kwik's, of methods of a schema, and of what no schema declares."""

    __tablename__ = "kitchens"

    id: Mapped[int] = mapped_column(primary_key=True)
    name: Mapped[str]
    surname: Mapped[str]
    email: Mapped[str]
    is_active: Mapped[bool]
    company: Mapped[str]
    extras: Mapped[dict[str, Any]] = mapped_column(JSON)
    copy: Mapped[str]
    json: Mapped[str]
    schema: Mapped[str]
    register: Mapped[str]
    password: Mapped[str]
    model_config: Mapped[str] = mapped_column("config")
    model_dump: Mapped[str] = mapped_column("dumped")
    model_extra: Mapped[str] = mapped_column("extra_of_model")
    model_fields_set: Mapped[str] = mapped_column("fields_of_model")
    # Pydantic has nothing of this name.
    model_number: Mapped[str]
    cls: Mapped[str] = mapped_column("kind")
    _private: Mapped[str] = mapped_column("private")


@dataclass
class Oven:
    """A value that a dump of a schema would turn into a dict."""

    degrees: int


class Change(BaseModel):
    """A schema of an application, as the ones below."""

    name: str | None = None
    email: str | None = None
    note: str | None = None


def sent(schema: type[BaseModel], body: dict[str, object], model: type[Any] = Member) -> dict[str, object]:
    """Return what an update writes for a body that a client has sent."""
    return values_from(schema.model_validate(body), model, exclude_unset=True)


class TestWhatIsWritten:
    """The fields that are columns, under the names of the attributes."""

    def test_only_what_was_sent_in_an_update(self) -> None:
        """A null that the client has sent is a value too, and a default is none."""
        assert sent(Change, {"name": NAME, "email": None, "note": "no column"}) == {"name": NAME, "email": None}

    def test_the_defaults_too_in_a_creation(self) -> None:
        """A new row gets every column that the schema declares."""
        assert values_from(Change(name=NAME), Member, exclude_unset=False) == {"name": NAME, "email": None}

    def test_kwiks_own_schemas(self) -> None:
        """All of their fields are columns, but for the password."""
        registration = UserRegistration(name=NAME, surname="Rossi", email=EMAIL, password=PASSWORD)

        assert values_from(registration, User, exclude_unset=False) == {
            "name": NAME,
            "surname": "Rossi",
            "email": EMAIL,
            "is_active": True,
        }
        assert sent(UserProfileUpdate, {"is_active": False}, User) == {"is_active": False}

    def test_a_password_is_not_looked_at(self) -> None:
        """Pydantic warns about a value of another type and shows it, which would put a password into a log."""
        unchecked = UserRegistration.model_construct(name=NAME, password=[PASSWORD])

        with warnings.catch_warnings():
            warnings.simplefilter("error")
            assert values_from(unchecked, User, exclude_unset=True) == {"name": NAME}

    def test_a_subclass_of_the_schema_gives_the_fields_that_it_declares(self) -> None:
        """What counts is the schema of the object."""

        class Promotion(Change):
            level: int

        change: Change = Promotion(level=LEVEL)

        assert values_from(change, Member, exclude_unset=True) == {"level": LEVEL}

    def test_a_column_goes_by_the_name_of_its_attribute(self) -> None:
        """The name of the column itself is none that `setattr` would write."""

        class Moved(BaseModel):
            company: str
            firm: str

        assert sent(Moved, {"company": "Bakery", "firm": "Mill"}) == {"company": "Bakery"}

    def test_a_nested_model_is_the_value_of_its_column(self) -> None:
        """What it has inside stays inside, whatever the names."""

        class Address(BaseModel):
            model_config = ConfigDict(extra="allow")
            city: str

        class Moved(BaseModel):
            address: Address

        address = {"city": "Parma", "level": LEVEL, "secret": HASH}

        assert sent(Moved, {"address": address}) == {"address": address}

    def test_a_serializer_of_a_field_counts(self) -> None:
        """The value is the one of `model_dump`, as in every update of `AutoCRUD`."""

        class Lower(Change):
            @field_serializer("email")
            def _lower(self, value: str) -> str:
                return value.lower()

        assert sent(Lower, {"email": EMAIL.upper()}) == {"email": EMAIL}

    def test_a_field_that_is_left_out_of_the_dump_is_left_out(self) -> None:
        """`exclude=True` keeps its meaning."""

        class Silent(Change):
            level: int = Field(exclude=True)

        assert sent(Silent, {"name": NAME, "level": LEVEL}) == {"name": NAME}


class TestWhatNobodyHasDeclared:
    """A name that is in the dump, and no field of the schema."""

    @pytest.mark.parametrize(
        "name", ["level", "secret", "hashed_password", "id", "made_at", "team", "_sa_instance_state"]
    )
    def test_an_extra(self, name: str) -> None:
        """With `extra="allow"` a client can send any name, also one of a column."""

        class Open(Change):
            model_config = ConfigDict(extra="allow")

        schema = Open.model_validate({"name": NAME, name: HASH})

        assert name in schema.model_dump(exclude_unset=True)
        assert values_from(schema, Member, exclude_unset=True) == {"name": NAME}
        assert values_from(schema, Member, exclude_unset=False) == {"name": NAME, "email": None}

    def test_an_extra_from_a_base_of_the_application(self) -> None:
        """The schema itself does not show that it takes extras."""

        class AppBase(BaseModel):
            model_config = ConfigDict(extra="allow")

        class Inherits(UserProfileUpdate, AppBase): ...

        assert sent(Inherits, {"name": NAME, "hashed_password": HASH}, User) == {"name": NAME}

    @pytest.mark.parametrize("alias", [{"alias": "position"}, {"validation_alias": "position"}])
    def test_an_extra_with_the_name_of_a_field(self, alias: dict[str, str]) -> None:
        """The field reads another key, so what comes under its own name was never checked."""

        class Open(Change):
            model_config = ConfigDict(extra="allow")
            level: int | None = Field(default=None, **alias)

        schema = Open.model_validate({"name": NAME, "level": "not checked"})

        assert schema.model_dump(exclude_unset=True)["level"] == "not checked"
        assert values_from(schema, Member, exclude_unset=True) == {"name": NAME}
        assert values_from(schema, Member, exclude_unset=False) == {"name": NAME, "email": None, "level": None}
        assert schema.model_extra == {"level": "not checked"}

    def test_a_serialization_alias(self) -> None:
        """It names what an answer shows, and no column."""

        class Aliased(Change):
            model_config = ConfigDict(serialize_by_alias=True)
            note: str | None = Field(default=None, serialization_alias="email")
            level: int | None = Field(default=None, serialization_alias="position")

        schema = Aliased(note=OTHER_EMAIL, level=LEVEL)

        assert schema.model_dump() == {"name": None, "email": OTHER_EMAIL, "position": LEVEL}
        assert values_from(schema, Member, exclude_unset=True) == {"level": LEVEL}

    def test_a_validation_alias(self) -> None:
        """It names what a client sends, and no column."""

        class Aliased(Change):
            note: str | None = Field(default=None, validation_alias="secret")

        assert sent(Aliased, {"name": NAME, "secret": HASH}) == {"name": NAME}

    def test_a_computed_field(self) -> None:
        """It is in every dump, though nobody has sent it, and under its alias too."""

        class Computed(Change):
            @computed_field
            @property
            def level(self) -> int:
                return LEVEL

            @computed_field(alias="company")
            @property
            def employer(self) -> str:
                return "Bakery"

        schema = Computed(name=NAME)

        assert {"level", "employer"} <= schema.model_dump(exclude_unset=True).keys()
        assert values_from(schema, Member, exclude_unset=True) == {"name": NAME}
        assert values_from(schema, Member, exclude_unset=False) == {"name": NAME, "email": None}

    def test_a_model_serializer(self) -> None:
        """It can put any name into the dump, and of a field that was not sent too."""

        class Wrapped(Change):
            @model_serializer(mode="wrap")
            def _all(self, handler: SerializerFunctionWrapHandler) -> dict[str, object]:
                return {**handler(self), "secret": self.note, "level": self.note, "email": self.note}

        assert sent(Wrapped, {"name": NAME, "note": OTHER_EMAIL}) == {"name": NAME}

    def test_a_model_dump_of_ones_own(self) -> None:
        """As with a serializer."""

        class OwnDump(Change):
            def model_dump(self, **kwargs: Any) -> dict[str, Any]:  # noqa: ANN401 - as pydantic has it
                return {**super().model_dump(**kwargs), "level": LEVEL, "email": OTHER_EMAIL}

        assert sent(OwnDump, {"name": NAME}) == {"name": NAME}

    def test_a_serializer_that_gives_no_names(self) -> None:
        """A text has no columns in it, and the error shows none of what was sent."""

        class Text(Change):
            @model_serializer(mode="plain")
            def _all(self) -> str:
                return f"name={self.name}"

        with pytest.raises(TypeError, match="Text gives a str and no fields") as caught:
            sent(Text, {"name": NAME})
        assert NAME not in str(caught.value)

    def test_a_root_model(self) -> None:
        """Its dump is what the client has sent, also a `root` among the names, which is then not the field."""

        class Anything(RootModel[dict[str, Any]]): ...

        assert sent(Anything, {"level": LEVEL, "secret": HASH, "root": {}}) == {}

    def test_a_private_attribute(self) -> None:
        """It is no field."""

        class Private(Change):
            _level: int = PrivateAttr(default=LEVEL)

        assert sent(Private, {"name": NAME}) == {"name": NAME}

    def test_what_was_made_without_a_validation(self) -> None:
        """`model_construct` takes any name where the schema does, and may say that a field was set which was not."""

        class Open(Change):
            model_config = ConfigDict(extra="allow")

        given = Open.model_construct(_fields_set={"name", "level", "secret"}, name=NAME, level=LEVEL, secret=HASH)

        assert values_from(given, Member, exclude_unset=True) == {"name": NAME}
        assert values_from(Change.model_construct(name=NAME, level=LEVEL), Member, exclude_unset=True) == {"name": NAME}


class TestWhatIsNoColumn:
    """A field whose name the class has for something else than a column of its table."""

    @pytest.mark.parametrize(
        "name", ["team", "squad", "place", "title", "nickname", "shout", "metadata", "registry", "nothing"]
    )
    def test_it_is_passed_over(self, name: str) -> None:
        """What an override may read: a relationship, a composite, a property, an expression, and nothing at all."""
        fields: dict[str, Any] = {"__annotations__": {name: Any}}
        # Pydantic warns about some of these names, which an application may have all the same.
        schema = type("Odd", (Change,), fields)

        assert sent(schema, {"name": NAME, name: HASH}) == {"name": NAME}

    @pytest.mark.parametrize(
        ("name", "what"),
        [("rank", "a synonym of 'level'"), ("grade", "a synonym of 'level'"), ("label", "a hybrid property")],
    )
    def test_another_way_to_write_a_column_is_refused(self, name: str, what: str) -> None:
        """`setattr` would write it, so whoever declares it expects that, and hears what to write in its place."""
        schema = type("Odd", (Change,), {"__annotations__": {name: Any}, name: None})

        for body in ({"name": NAME}, {"name": NAME, name: HASH}):
            with pytest.raises(TypeError, match=rf"Odd declares '{name}', {what} of Member") as caught:
                sent(schema, body)
            text = str(caught.value)
            assert "update_from_values" in text
            assert HASH not in text

    def test_a_second_name_for_a_column_of_kwik_is_refused(self) -> None:
        """A route asks for the password before the `email` changes, and would not know `login`."""

        class Named(Change):
            login: str

        class Ranked(Change):
            rank: int

        with pytest.raises(TypeError, match="Named declares 'login', a second name for the column of 'email' of Acc"):
            sent(Named, {"login": OTHER_EMAIL}, Account)
        # Of a column of its own the application may have as many as it likes.
        assert sent(Ranked, {"email": EMAIL, "rank": LEVEL}, Account) == {"email": EMAIL, "rank": LEVEL}

    def test_the_count_of_the_users_of_a_role(self) -> None:
        """Kwik maps it as an expression, which no row has."""

        class Counted(BaseModel):
            name: str
            user_count: int

        assert sent(Counted, {"name": NAME, "user_count": LEVEL}, Role) == {"name": NAME}


class TestWhatOnlyTheServerWrites:
    """A declared field for the key, the password or an audit column is a mistake of whoever wrote the schema."""

    def test_which_columns_these_are(self) -> None:
        """The audit columns are those of kwik's mixin."""
        mixed = {name for cls in RecordInfoMixin.__mro__ for name in vars(cls) if not name.startswith("_")}

        assert mixed | {"id", "hashed_password"} == _SERVER_COLUMNS

    @pytest.mark.parametrize(
        ("name", "model"),
        [
            ("id", User),
            ("hashed_password", User),
            ("id", Role),
            ("creation_time", Role),
            ("last_modification_time", Role),
            ("creator_user_id", Role),
            ("last_modifier_user_id", Role),
            ("secret", Member),
            ("hashed_password", Member),
            ("made_at", Member),
            ("password_hash", Member),
            ("id", Manager),
            ("manager_id", Manager),
            ("code", Listed),
        ],
    )
    def test_it_is_refused(self, name: str, model: type[Any]) -> None:
        """By the name of the attribute and by that of the column, and whether or not a client has sent it."""
        schema = type("Forged", (Change,), {"__annotations__": {name: Any}, name: None})

        for body in ({"name": NAME}, {"name": NAME, name: HASH}):
            with pytest.raises(TypeError, match=rf"Forged declares '{name}'") as caught:
                sent(schema, body, model)
            text = str(caught.value)
            assert model.__name__ in text
            assert "create_from_values" in text
            assert "update_from_values" in text
            assert HASH not in text

    def test_a_joined_class_has_the_columns_of_both_tables(self) -> None:
        """Only the keys are the server's."""

        class Raised(Change):
            budget: int

        assert sent(Raised, {"name": NAME, "budget": LEVEL}, Manager) == {"name": NAME, "budget": LEVEL}

    def test_one_error_names_them_all(self) -> None:
        """Nobody has to find them one after the other."""

        class Forged(BaseModel):
            id: int
            hashed_password: str

        with pytest.raises(TypeError, match="'hashed_password', 'id'"):
            values_from(Forged(id=LEVEL, hashed_password=HASH), User, exclude_unset=False)

    def test_an_alias_onto_such_a_name_is_none(self) -> None:
        """The field has a name of its own, which is no column."""

        class Aliased(Change):
            note: str | None = Field(default=None, alias="hashed_password")

        assert sent(Aliased, {"name": NAME, "hashed_password": HASH}, User) == {"name": NAME}

    def test_a_name_that_the_model_does_not_have_is_no_column(self) -> None:
        """A user has no audit columns unless the application adds them, so there is nothing to forge."""

        class Shown(Change):
            creation_time: str | None = None

        assert "creation_time" not in inspect(User).columns
        assert sent(Shown, {"name": NAME, "creation_time": "today"}, User) == {"name": NAME}


def test_the_schema_stays_as_it_is() -> None:
    """An override of `create` or `update` reads it afterwards, extras and all."""

    class Open(Change):
        model_config = ConfigDict(extra="allow", frozen=True)

    schema = Open.model_validate({"name": NAME, "nickname": "An"})
    before = copy(schema)

    values_from(schema, Member, exclude_unset=True)

    assert schema == before
    assert schema.model_extra == {"nickname": "An"}


def registration() -> UserRegistration:
    """Return a registration as the seeds make one: with a password that the policy would refuse."""
    data = {"name": NAME, "surname": NAME, "email": EMAIL, "password": SHORT_PASSWORD}
    return UserRegistration.model_validate(data, context={"password_policy": False})


def given(columns: dict[str, object], schema: BaseModel | None = None) -> dict[str, object]:
    """Return what `create` of a user writes into a `Kitchen` when `columns` are given."""
    derived = with_columns(schema or registration(), Kitchen, columns)
    return values_from(derived, Kitchen, exclude_unset=False, apart_from={"password"})


class TestColumnsThatAreGivenByName:
    """What the seeds and the test data of kwik put onto a schema for the columns of an application."""

    @pytest.mark.parametrize("columns", [None, {}])
    def test_without_columns_the_schema_is_the_same(self, columns: dict[str, object] | None) -> None:
        """So nothing changes for an application that gives none."""
        schema = registration()

        assert with_columns(schema, Kitchen, columns) is schema

    def test_they_are_written_beside_the_fields_of_the_schema(self) -> None:
        """And an override finds each as an attribute. The schema that was given stays as it is."""
        schema = registration()

        derived: Any = with_columns(schema, Kitchen, {"company": COMPANY})

        assert isinstance(derived, UserRegistration)
        assert (derived.company, derived.password) == (COMPANY, SHORT_PASSWORD)
        assert values_from(derived, Kitchen, exclude_unset=False, apart_from={"password"}) == {
            "name": NAME,
            "surname": NAME,
            "email": EMAIL,
            "is_active": True,
            "company": COMPANY,
        }
        assert not hasattr(schema, "company")

    def test_they_count_as_set(self) -> None:
        """So a write of what somebody has set has them too."""
        derived = with_columns(registration(), Kitchen, {"company": COMPANY})

        assert values_from(derived, Kitchen, exclude_unset=True, apart_from={"password"})["company"] == COMPANY

    @pytest.mark.parametrize(
        "value",
        [Oven(LEVEL), Change(name=NAME), [Oven(LEVEL)], {"oven": Change(name=NAME)}, {LEVEL}, iter([LEVEL]), None],
        ids=["a dataclass", "a model", "a list", "a dict", "a set", "an iterator", "nothing"],
    )
    def test_a_value_arrives_as_it_was_given(self, value: object) -> None:
        """A dump of Pydantic would make dicts of some of them; the row gets the object itself."""
        derived: Any = with_columns(registration(), Kitchen, {"extras": value})

        assert given({"extras": value})["extras"] is value
        assert derived.extras is value
        assert derived.model_dump()["extras"] is value

    def test_a_dump_that_asks_for_less_or_for_json_is_as_pydantic_makes_it(self) -> None:
        """Only a dump of the objects themselves has the value as it was given."""
        derived = with_columns(registration(), Kitchen, {"extras": Oven(LEVEL)})

        assert "extras" not in derived.model_dump(exclude={"extras"})
        assert derived.model_dump(mode="json")["extras"] == {"degrees": LEVEL}

    def test_the_repr_has_none_of_the_values(self) -> None:
        """A value of the application may be a secret, which no log and no error is to show."""
        derived = with_columns(registration(), Kitchen, {"company": HASH, "copy": HASH})

        assert HASH not in f"{derived!r} {derived}"

    def test_a_column_may_be_called_as_a_method_of_a_schema(self) -> None:
        """Pydantic warns of such a field, and a test suite that turns warnings into errors has to pass."""
        columns: dict[str, object] = dict.fromkeys(("copy", "json", "schema", "register", "model_number"), COMPANY)

        with warnings.catch_warnings():
            warnings.simplefilter("error")
            written = given(columns)

        assert {name: written[name] for name in columns} == columns

    @pytest.mark.parametrize(
        ("name", "said"),
        [
            ("nmae", "Kitchen has no column for: nmae"),
            ("id", "kwik sets these columns of Kitchen itself: id"),
        ],
    )
    def test_a_name_that_is_no_column_of_the_application(self, name: str, said: str) -> None:
        """The error names it and the class, and no value."""
        with pytest.raises(TypeError) as caught:
            with_columns(registration(), Kitchen, {name: HASH})

        assert str(caught.value) == said

    @pytest.mark.parametrize(
        "name", ["_private", "cls", "model_config", "model_dump", "model_extra", "model_fields_set", "password"]
    )
    def test_a_name_that_no_schema_can_carry(self, name: str) -> None:
        """It is refused, where the value would be lost or would take the place of the password."""
        with pytest.raises(TypeError) as caught:
            refuse_columns_for({name: HASH}, Kitchen, UserRegistration)

        assert str(caught.value) == f"a schema cannot carry a value for these columns of Kitchen: {name}"
