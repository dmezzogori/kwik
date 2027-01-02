"""
Links from accounts to logins at somebody else, and the sessions that are opened by them.

Whoever a link leads to is signed in. So most of this is about whose link it is, and about what is left when it is
removed, or the account changed, at the same moment.
"""

import asyncio
import re
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from enum import StrEnum
from functools import partial
from http import HTTPStatus
from pathlib import Path
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any

import httpx2
import pytest
from fastapi import APIRouter
from sqlalchemy import (
    CHAR,
    NCHAR,
    Enum,
    Index,
    Integer,
    LargeBinary,
    String,
    Text,
    TypeDecorator,
    UniqueConstraint,
    delete,
    event,
    func,
    insert,
    null,
    select,
    text,
    update,
)
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import async_sessionmaker
from sqlalchemy.orm import (
    DeclarativeBase,
    Mapped,
    Session,
    mapped_column,
    with_expression,
    with_loader_criteria,
)

import kwik.auth.checked as checked_module
from kwik.api.api import build_api_router
from kwik.applications import Kwik
from kwik.auth import (
    AuthSession,
    IssuedSession,
    LinkedLoginColumns,
    LinkedLogins,
    issue_session,
    open_linked_session,
    store_for,
)
from kwik.crud import Context, CRUDUsers, crud_api_keys, crud_users
from kwik.database import KwikAsyncSession, set_audit_user
from kwik.exceptions import AuthenticationFailedError, DuplicatedEntityError, LastLoginError, UserNotFoundError
from kwik.models import Base
from kwik.testing import IdentityAwareTestClient, KwikClient
from kwik.testing.fixtures import bind_app_sessions
from kwik.testing.query_counting import captured_statements
from tests.api.test_invitations import HidingUsers, StrictUsers
from tests.api.test_login_at_once import (
    CLASSES,
    IN_MEMORY,
    ON_ITS_OWN,
    ON_REQUEST,
    Meanwhile,
    MemoryStore,
    deactivate_by,
    limited_role,  # noqa: F401 - a fixture
    lockless,  # noqa: F401 - a fixture
    reset_by,
    router,
    then,
    usable,
    use_store,
    write,
)
from tests.app_models import OWN_MODELS, User
from tests.support import running

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator, Awaitable, Callable, Sequence

    from sqlalchemy import ColumnElement, Dialect, Engine, Table
    from sqlalchemy.orm import ORMExecuteState
    from sqlalchemy.sql.base import ExecutableOption
    from sqlalchemy.types import TypeEngine

    from kwik.auth import SignInEvent
    from kwik.crud import MaybeUserCtx, NoUserCtx
    from kwik.settings import BaseKwikSettings
    from kwik.testing.fixtures.factories import UserFactory
    from tests.shared import ReplaceCRUDUsers

    type Sessions = async_sessionmaker[KwikAsyncSession]

ME = "/api/v1/users/me"
LINKS = f"{ME}/logins"
PROVIDER = "https://login.example.com/tenants/17"
OTHER_PROVIDER = "https://accounts.example.org"
SUBJECT = "248289761001"
OTHER_SUBJECT = "248289761002"
EMAIL = "ada@example.com"
NO_ACCOUNT_FOR_IT = "The provider gives no name or address with which an account can be made"
LONGEST = 255
SHORT_PROVIDER = 20
SHORT_SUBJECT = 10
LARGE_ID = 999_999
NO_PASSWORD = None
HASH = "a hash"
TWO = 2
ONE_DAY = timedelta(days=1)
# How the statement begins that looks at a new link.
CUT_OR_NOT = "SELECT kwik_link.provider AS provider, kwik_link.subject AS subject"
CASCADES = {("user_id", "users.id", "CASCADE")}


class Login(LinkedLoginColumns, Base):
    """The links of an application, with columns of its own."""

    __tablename__ = "kwik_test_linked_logins"

    note: Mapped[str] = mapped_column(server_default="none")
    creator_user_id: Mapped[int | None] = mapped_column()


class OneEach(LinkedLoginColumns, Base):
    """The links of an application in which a user has one at each provider."""

    __tablename__ = "kwik_test_one_login_each"
    __table_args__ = (
        UniqueConstraint("subject", "provider", name="uq_kwik_test_one_login_each_login"),
        UniqueConstraint("user_id", "provider", name="uq_kwik_test_one_login_each_user"),
    )


class OtherBase(DeclarativeBase):
    """A declarative base of an application, which knows no tables of kwik, and gives no constraint a name."""


class OtherLogin(LinkedLoginColumns, OtherBase):
    """The links on another base."""

    __tablename__ = "kwik_test_other_logins"


class CaselessLogin(LinkedLoginColumns, OtherBase):
    """The links in a table that takes two subjects for the same that differ in their case."""

    __tablename__ = "kwik_test_caseless_logins"

    subject: Mapped[str] = mapped_column(String(LONGEST, collation="kwik_test_caseless"))


class ShortLogin(LinkedLoginColumns, OtherBase):
    """The links in a table whose columns hold less than those of kwik."""

    __tablename__ = "kwik_test_short_logins"

    provider: Mapped[str] = mapped_column(String(SHORT_PROVIDER))
    subject: Mapped[str] = mapped_column(String(SHORT_SUBJECT))


class LongLogin(LinkedLoginColumns, OtherBase):
    """The links in a table whose columns hold more."""

    __tablename__ = "kwik_test_long_logins"

    provider: Mapped[str] = mapped_column(Text)
    subject: Mapped[str] = mapped_column(String(LONGEST + 1))


class IndexedLogin(LinkedLoginColumns, OtherBase):
    """The links with a unique index in the place of the constraint."""

    __tablename__ = "kwik_test_indexed_logins"
    __table_args__ = (Index("uq_kwik_test_indexed_logins", "provider", "subject", unique=True),)


class UnboundLogin(LinkedLoginColumns, OtherBase):
    """The links without a foreign key, which stay when the user is deleted."""

    __tablename__ = "kwik_test_unbound_logins"

    user_id: Mapped[int] = mapped_column()


class LowerCase(TypeDecorator[str]):
    """A type of an application that writes another text than it was given."""

    impl = String
    cache_ok = True

    def process_bind_param(self, value: str | None, _dialect: Dialect) -> str | None:
        """Write it in lower case."""
        return None if value is None else value.lower()


class NoLogin(OtherBase):
    """A table without the columns."""

    __tablename__ = "kwik_test_no_logins"

    id: Mapped[int] = mapped_column(primary_key=True)
    provider: Mapped[str]
    subject: Mapped[str]


class Provider(StrEnum):
    """The providers of an application."""

    COMPANY = PROVIDER


logins = LinkedLogins(Login)


def names_of_the_page() -> dict[str, Any]:
    """Run the two examples of the handbook one after the other, as they are printed, and return their names."""
    page = Path(__file__).parents[2] / "docs" / "handbook" / "docs" / "authentication.md"
    text_of_page = page.read_text("utf-8")
    names: dict[str, Any] = {"__name__": "example"}
    for anchor in ("linked-logins", "first-external-login"):
        found = re.search(rf"\{{#{anchor}\}}\n.*?```python\n(.*?)```", text_of_page, re.DOTALL)
        assert found is not None
        exec(compile(found[1], str(page), "exec"), names)  # noqa: S102 - an example of kwik's own handbook
    return names


# Once, and before the tables are made, since it declares a model.
PAGE = names_of_the_page()


@pytest.fixture(scope="session")
def kwik_app(settings: BaseKwikSettings) -> Kwik:
    """Return an application with kwik's routes; each test gives it a store."""
    return Kwik(settings=settings, api_router=router)


@pytest.fixture
async def user(no_user_context: NoUserCtx) -> User:
    """Return an active account without a password."""
    values = {"name": "Ada", "surname": "Lovelace", "email": EMAIL}
    return await crud_users.create_from_values(values=values, context=no_user_context)


@pytest.fixture
async def other(user_factory: UserFactory) -> User:
    """Return another account, which has a password."""
    return await user_factory(name="grace")


@pytest.fixture
def store() -> MemoryStore:
    """Return a store for the tests in one transaction."""
    return MemoryStore()


async def link(session: KwikAsyncSession, user: User, subject: str = SUBJECT, provider: str = PROVIDER) -> Login:
    """Link a user."""
    return await logins.link(user=user, provider=provider, subject=subject, session=session)


async def find(session: KwikAsyncSession, subject: str = SUBJECT, provider: str = PROVIDER) -> Login | None:
    """Look a link up."""
    return await logins.find(provider=provider, subject=subject, session=session)


def hide(session: KwikAsyncSession, model: type, rule: ColumnElement[bool]) -> None:
    """Let a session find only the rows for which a rule holds, as an application does for what counts as deleted."""

    def add_rule(state: ORMExecuteState) -> None:
        if state.is_select and not state.is_column_load:
            state.statement = state.statement.options(with_loader_criteria(model, rule))

    event.listen(session.sync_session, "do_orm_execute", add_rule)


async def count(session: KwikAsyncSession, model: type = Login) -> int:
    """Return how many links there are."""
    return await session.scalar(select(func.count()).select_from(model))


class TestColumns:
    """The columns that a model gets, and what `LinkedLogins` asks of it."""

    @pytest.mark.parametrize("model", [Login, OtherLogin])
    def test_what_is_in_the_table(self, model: type[LinkedLoginColumns]) -> None:
        """The key to the user deletes with it and has an index; the two names of a login are unique together."""
        table: Table = model.__table__
        keys = {(key.parent.name, key.target_fullname, key.ondelete) for key in table.foreign_keys}
        assert keys == CASCADES
        assert {column.name for index in table.indexes for column in index.columns} == {"user_id"}
        unique = [each for each in table.constraints if isinstance(each, UniqueConstraint)]
        assert [{column.name for column in each.columns} for each in unique] == [{"provider", "subject"}]
        assert [table.c[name].type.length for name in ("provider", "subject")] == [LONGEST, LONGEST]
        assert table.c.created_at.type.timezone
        assert not any(table.c[name].nullable for name in ("user_id", "provider", "subject", "created_at"))

    @pytest.mark.parametrize("model", [User, NoLogin, LinkedLoginColumns, Login.__table__, None])
    def test_a_model_without_the_columns(self, model: Any) -> None:  # noqa: ANN401
        """The error says what is missing."""
        with pytest.raises(TypeError, match=r"^model must be a mapped class with the columns of LinkedLoginColumns"):
            LinkedLogins(model)

    @pytest.mark.parametrize("model", [Login, OneEach, OtherLogin, IndexedLogin])
    def test_what_makes_a_login_unique(self, model: type[LinkedLoginColumns]) -> None:
        """A constraint or an index on the two columns, in either order, beside others."""
        assert LinkedLogins(model)

    @pytest.mark.parametrize(
        "arguments",
        [
            (),
            (UniqueConstraint("provider", "subject", "user_id"),),
            (UniqueConstraint("provider"), UniqueConstraint("subject")),
            (Index("kwik_test_ix", "provider", "subject"),),
            (Index("kwik_test_ix", "provider", "subject", unique=True, postgresql_where=text("id > 9")),),
        ],
        ids=["none", "three columns", "one each", "not unique", "some rows"],
    )
    def test_a_login_that_could_have_two_accounts(self, arguments: tuple[Any, ...]) -> None:
        """A `__table_args__` of the application replaces kwik's. Without the constraint nothing would notice."""

        class AnyBase(DeclarativeBase):
            """A base of its own, since each of these has the same table."""

        class Loose(LinkedLoginColumns, AnyBase):
            __tablename__ = "kwik_test_loose_logins"
            __table_args__ = arguments

        with pytest.raises(TypeError, match=r'UniqueConstraint\("provider", "subject"\)'):
            LinkedLogins(Loose)
        # Nor does an index on something that is made of the two.
        columns = Loose.__table__.c
        Index("kwik_test_lower", func.lower(columns.provider), columns.subject, unique=True)
        with pytest.raises(TypeError, match=r"must be unique together"):
            LinkedLogins(Loose)

    @pytest.mark.parametrize("name", ["provider", "subject"])
    @pytest.mark.parametrize(
        "kind",
        [
            CHAR(LONGEST),
            NCHAR(LONGEST),
            String(LONGEST).with_variant(CHAR(LONGEST), "postgresql"),
            Enum("a", "b", name="kwik_test_enum"),
            Enum("a", "b"),
            Integer(),
            LargeBinary(),
            LowerCase(LONGEST),
        ],
        ids=[
            "CHAR",
            "NCHAR",
            "a variant",
            "an enum",
            "an enum without a name",
            "a number",
            "bytes",
            "a type of the application",
        ],
    )
    def test_a_column_that_does_not_keep_a_text(self, kind: TypeEngine[Any], name: str) -> None:
        """PostgreSQL fills a `CHAR` with spaces and passes over them, and a type of one's own may change a text."""

        class AnyBase(DeclarativeBase):
            """A base of its own, since each of these has the same table."""

        columns = {"__tablename__": "kwik_test_changed_logins", name: mapped_column(kind)}
        changed = type("Changed", (LinkedLoginColumns, AnyBase), columns)
        with pytest.raises(TypeError, match=rf"^the {name} of Changed must keep a text as it is"):
            LinkedLogins(changed)


WRONG_VALUES = pytest.mark.parametrize(
    ("value", "error"),
    [
        (None, ValueError),
        ("", ValueError),
        (" \t\n", ValueError),
        ("2482\x0089", ValueError),
        ("x" * (LONGEST + 1), ValueError),
        ("2482\ud800", ValueError),
        (248289761001, TypeError),
        (b"248289761001", TypeError),
    ],
    ids=["none", "empty", "spaces", "NUL", "too long", "no UTF-8", "a number", "bytes"],
)


class TestWhoIsNamed:
    """What is no name of a provider or of a person there."""

    @WRONG_VALUES
    @pytest.mark.parametrize("name", ["provider", "subject"])
    @pytest.mark.parametrize("call", ["find", "link", "open"])
    async def test_it_is_refused_before_anything_is_sent(  # noqa: PLR0913, PLR0917
        self,
        session: KwikAsyncSession,
        user: User,
        store: MemoryStore,
        settings: BaseKwikSettings,
        call: str,
        name: str,
        value: Any,  # noqa: ANN401
        error: type[Exception],
    ) -> None:
        """A provider that sends no subject would else be one person for everybody. No text has the value."""
        given: dict[str, Any] = {"provider": PROVIDER, "subject": SUBJECT, "session": session} | {name: value}
        calls: dict[str, Callable[[], Awaitable[object]]] = {
            "find": lambda: logins.find(**given),
            "link": lambda: logins.link(user=user, **given),
            "open": lambda: open_linked_session(links=logins, settings=settings, store=store, **given),
        }
        with captured_statements(session) as statements, pytest.raises(error, match=rf"^{name} ") as refused:
            await calls[call]()

        assert type(refused.value) is error
        assert statements == []
        assert "2482" not in str(refused.value)
        assert refused.value.__cause__ is None

    async def test_the_longest(self, session: KwikAsyncSession, user: User) -> None:
        """The limit is that of the column, in characters and not in bytes."""
        subject = "è" * LONGEST
        made = await link(session, user, subject)
        assert await find(session, subject) is made

    @pytest.mark.parametrize(
        ("name", "value", "limit"),
        [
            ("subject", "abcdefghij", SHORT_SUBJECT),
            ("provider", "https://login.exampl", SHORT_PROVIDER),
        ],
    )
    @pytest.mark.parametrize("call", ["find", "link", "open"])
    async def test_a_column_that_holds_less(  # noqa: PLR0913, PLR0917
        self,
        session: KwikAsyncSession,
        user: User,
        store: MemoryStore,
        settings: BaseKwikSettings,
        call: str,
        name: str,
        value: str,
        limit: int,
    ) -> None:
        """PostgreSQL would cut spaces off without an error, and the link would be that of another person."""
        await (await session.connection()).run_sync(ShortLogin.__table__.create)
        links = LinkedLogins(ShortLogin)
        given: dict[str, Any] = {"provider": "https://b.example", "subject": "1", "session": session} | {name: value}
        made = await links.link(user=user, **given)
        assert await links.find(**given) is made
        given[name] = f"{value}  "
        calls: dict[str, Callable[[], Awaitable[object]]] = {
            "find": lambda: links.find(**given),
            "link": lambda: links.link(user=user, **given),
            "open": lambda: open_linked_session(links=links, settings=settings, store=store, **given),
        }
        with pytest.raises(ValueError, match=rf"^{name} must not have more than {limit} characters"):
            await calls[call]()

    @pytest.mark.parametrize("name", ["provider", "subject"])
    async def test_a_column_that_holds_more(self, session: KwikAsyncSession, name: str) -> None:
        """The limit stays that of kwik."""
        given = {"provider": PROVIDER, "subject": SUBJECT} | {name: "x" * (LONGEST + 1)}
        with pytest.raises(ValueError, match=rf"^{name} must not have more than {LONGEST} characters"):
            await LinkedLogins(LongLogin).find(session=session, **given)

    async def test_an_enum_that_is_a_text(self, session: KwikAsyncSession, user: User) -> None:
        """An application may keep the names of its providers so."""
        made = await link(session, user, provider=Provider.COMPANY)
        assert await find(session) is made
        assert await find(session, provider=Provider.COMPANY) is made


class TestLinking:
    """Links that are made and found."""

    async def test_a_new_link(self, session: KwikAsyncSession, user: User) -> None:
        """It is found again by exactly what it was made with."""
        made = await link(session, user)

        assert (made.user_id, made.provider, made.subject) == (user.id, PROVIDER, SUBJECT)
        assert made.created_at.tzinfo is not None
        assert await find(session) is made

    @pytest.mark.parametrize(
        ("provider", "subject"),
        [
            (PROVIDER, "Abc "),
            (PROVIDER, " Abc"),
            (PROVIDER, "abc"),
            (PROVIDER, "Abc%"),
            (PROVIDER.upper(), "Abc"),
            (f"{PROVIDER}/", "Abc"),
            (OTHER_PROVIDER, "Abc"),
        ],
    )
    async def test_somebody_else(
        self, session: KwikAsyncSession, user: User, other: User, provider: str, subject: str
    ) -> None:
        """Case and spaces count, in both names, and the same subject at another provider is another person."""
        await link(session, user, "Abc")
        assert await find(session, subject, provider) is None

        theirs = await link(session, other, subject, provider)

        assert await find(session, subject, provider) is theirs
        assert (await find(session, "Abc")).user_id == user.id

    async def test_a_link_that_is_there(self, session: KwikAsyncSession, user: User) -> None:
        """The user gets it once more, as it was."""
        made = await logins.link(
            user=user, provider=PROVIDER, subject=SUBJECT, session=session, columns={"note": "first"}
        )
        again = await logins.link(
            user=user, provider=PROVIDER, subject=SUBJECT, session=session, columns={"note": "second"}
        )
        assert again is made
        assert (await session.scalars(select(Login.note))).all() == ["first"]

    async def test_a_link_of_somebody_else(self, session: KwikAsyncSession, user: User, other: User) -> None:
        """It stays with them, and the transaction can go on."""
        await link(session, user)
        with pytest.raises(DuplicatedEntityError) as refused:
            await link(session, other)
        assert refused.value.status_code == HTTPStatus.CONFLICT
        assert SUBJECT not in str(refused.value)
        assert (await find(session)).user_id == user.id

    async def test_all_links_of_a_user(self, session: KwikAsyncSession, user: User, other: User) -> None:
        """They come with the oldest first, and nobody else's are among them."""
        # Those that were made in one transaction have the same time, and come by their id.
        session.add(Login(id=LARGE_ID, user_id=user.id, provider=PROVIDER, subject="last"))
        made = [await link(session, user, subject) for subject in ("one", "two", "three")]
        await link(session, other)
        await session.execute(
            update(Login).where(Login.id == made[-1].id).values(created_at=Login.created_at - ONE_DAY)
        )
        found = await logins.of(user=user, session=session)
        assert [each.subject for each in found] == ["three", "one", "two", "last"]

    async def test_columns_of_the_application(self, session: KwikAsyncSession, user: User) -> None:
        """They are written with the link."""
        made = await logins.link(user=user, provider=PROVIDER, subject=SUBJECT, session=session, columns={"note": "x"})
        await session.refresh(made)
        assert made.note == "x"

    @pytest.mark.parametrize(
        ("columns", "message"),
        [
            ({"note": "x", "subject": "a", "id": 1}, r"^kwik sets these columns itself: id, subject$"),
            ({"created_at": None}, r"^kwik sets these columns itself: created_at$"),
            ({"metadata": None, "nothing": "x"}, r"^Login has no column for: metadata, nothing$"),
        ],
    )
    async def test_columns_that_are_not_the_applications(
        self, session: KwikAsyncSession, user: User, columns: dict[str, object], message: str
    ) -> None:
        """The error comes before anything is sent, also when the link is there."""
        await link(session, user)
        with captured_statements(session) as statements, pytest.raises(TypeError, match=message):
            await logins.link(user=user, provider=PROVIDER, subject=SUBJECT, session=session, columns=columns)
        assert statements == []

    async def test_listeners_see_it(self, session: KwikAsyncSession, user: User, other: User) -> None:
        """A link is made and removed as an object, so the audit user is noted too."""
        heard: list[tuple[str, str]] = []
        listeners = {
            name: lambda _mapper, _connection, row, name=name: heard.append((name, row.subject))
            for name in ("after_insert", "after_delete")
        }
        set_audit_user(session, other.id)
        for name, listener in listeners.items():
            event.listen(Login, name, listener)
        try:
            made = await link(session, user)
            await logins.unlink(made, session=session, store=None, even_if_last=True)
        finally:
            for name, listener in listeners.items():
                event.remove(Login, name, listener)
        assert made.creator_user_id == other.id
        assert heard == [("after_insert", SUBJECT), ("after_delete", SUBJECT)]

    async def test_a_user_who_is_gone(self, session: KwikAsyncSession, user: User) -> None:
        """The object may still be there."""
        await session.execute(delete(User).where(User.id == user.id).execution_options(synchronize_session=False))
        with pytest.raises(UserNotFoundError):
            await link(session, user)

    async def test_a_user_who_was_not_flushed(self, session: KwikAsyncSession, no_user_context: NoUserCtx) -> None:
        """One that the session has is flushed. Any other has no id, which the error says."""
        new = User(name="Grace", surname="Hopper", email="hopper@example.com")
        with pytest.raises(ValueError, match="has no id"):
            await link(session, new)
        session.add(new)
        made = await link(session, new)
        assert made.user_id == new.id
        assert await crud_users.get(entity_id=new.id, context=no_user_context) is new

    async def test_an_account_that_is_not_active(self, session: KwikAsyncSession, user: User) -> None:
        """Somebody may prepare it."""
        user.is_active = False
        assert await link(session, user)

    async def test_a_constraint_of_the_application(self, session: KwikAsyncSession, user: User) -> None:
        """Its refusal is a duplicate too, with its name, and the transaction can go on."""
        links = LinkedLogins(OneEach)
        await links.link(user=user, provider=PROVIDER, subject=SUBJECT, session=session)
        with pytest.raises(DuplicatedEntityError) as refused:
            await links.link(user=user, provider=PROVIDER, subject=OTHER_SUBJECT, session=session)
        assert refused.value.constraint == "uq_kwik_test_one_login_each_user"
        assert await count(session, OneEach) == 1

    async def test_an_error_that_is_no_duplicate(self, session: KwikAsyncSession, user: User) -> None:
        """It comes out as it is, and the transaction can go on."""
        with pytest.raises(IntegrityError, match="null value"):
            await logins.link(user=user, provider=PROVIDER, subject=SUBJECT, session=session, columns={"note": null()})
        assert await count(session) == 0

    @pytest.mark.parametrize("name", ["provider", "subject"])
    async def test_a_link_that_the_database_has_cut(self, session: KwikAsyncSession, user: User, name: str) -> None:
        """A migration made the column shorter than the class says: the link would be that of another person."""
        await session.execute(text(f"ALTER TABLE {Login.__tablename__} ALTER {name} TYPE varchar({SHORT_SUBJECT})"))
        given: dict[str, Any] = {"provider": "b", "subject": "1", "session": session} | {name: "abcdefghij"}
        with pytest.raises(RuntimeError, match=rf"^the database has another {name} of Login than it") as refused:
            await logins.link(user=user, **(given | {name: "abcdefghij  "}))

        assert "abc" not in str(refused.value)
        assert await count(session) == 0
        assert not session.new
        assert await logins.find(**given) is None
        # What fits is linked, and the transaction has gone on.
        made = await logins.link(user=user, **given)
        assert await logins.find(**given) is made

    @pytest.mark.parametrize("by", ["a listener", "a CHAR"])
    async def test_a_link_that_something_else_has_changed(self, session: KwikAsyncSession, user: User, by: str) -> None:
        """The column need not be shorter for that, so the error does not say that it is."""

        def change(_mapper: object, _connection: object, made: Login) -> None:
            made.subject = made.subject.lower()

        if by == "a CHAR":
            await session.execute(text(f"ALTER TABLE {Login.__tablename__} ALTER subject TYPE char({SHORT_SUBJECT})"))
        else:
            event.listen(Login, "before_insert", change)
        try:
            with pytest.raises(RuntimeError, match=r"^the database has another subject of Login than it") as refused:
                await link(session, user, "Abc")
        finally:
            if by == "a listener":
                event.remove(Login, "before_insert", change)

        assert "Usually the column is shorter" in str(refused.value)
        assert "abc" not in str(refused.value).lower()
        assert await count(session) == 0

    async def test_what_is_sent_for_a_link(self, session: KwikAsyncSession, user: User) -> None:
        """A new one is read once after it was written, and one that is there is not looked at for that."""
        await session.flush()
        sent = []
        for _ in range(2):
            with captured_statements(session) as statements:
                await link(session, user)
            sent.append([each for each in statements if each.startswith(("INSERT", CUT_OR_NOT))])
        (written, read), nothing = sent
        assert (written.split()[0], read.startswith(CUT_OR_NOT), nothing) == ("INSERT", True, [])

    async def test_a_link_that_a_rule_hides(self, session: KwikAsyncSession, user: User) -> None:
        """The person is linked, and the application does not want to see it."""
        made = await link(session, user)
        hide(session, Login, Login.id != made.id)
        with pytest.raises(DuplicatedEntityError):
            await link(session, user)

    async def test_a_table_that_compares_in_another_way(
        self, session: KwikAsyncSession, user: User, other: User, store: MemoryStore, settings: BaseKwikSettings
    ) -> None:
        """What the database takes for the same is not the same person: nobody finds it, and nobody gets it."""
        await session.execute(
            text(
                "CREATE COLLATION kwik_test_caseless "
                "(provider = icu, locale = 'und-u-ks-level2', deterministic = false)"
            )
        )
        await (await session.connection()).run_sync(CaselessLogin.__table__.create)
        links = LinkedLogins(CaselessLogin)
        made = await links.link(user=user, provider=PROVIDER, subject="Abc", session=session)

        assert await session.scalar(select(CaselessLogin.id).where(CaselessLogin.subject == "aBC")) == made.id
        assert await links.find(provider=PROVIDER, subject="aBC", session=session) is None
        for each in (user, other):
            with pytest.raises(DuplicatedEntityError):
                await links.link(user=each, provider=PROVIDER, subject="aBC", session=session)
        with pytest.raises(AuthenticationFailedError) as refused:
            await open_linked_session(
                provider=PROVIDER, subject="aBC", links=links, session=session, settings=settings, store=store
            )
        assert refused.value.reason == "not_linked"

    @pytest.mark.parametrize("again", ["found", "linked"])
    async def test_what_the_session_has_read_before(
        self, session: KwikAsyncSession, user: User, other: User, again: str
    ) -> None:
        """A link that leads to somebody else by now says so."""
        made = await link(session, user)
        moved = update(Login).where(Login.id == made.id).values(user_id=other.id)
        await session.execute(moved.execution_options(synchronize_session=False))
        assert made.user_id == user.id
        if again == "found":
            assert (await find(session)).user_id == other.id
        else:
            assert (await link(session, other)).user_id == other.id


class TestUnlinking:
    """A link that is removed, and the last way to sign in."""

    @staticmethod
    async def sign_in(user: User, store: MemoryStore, settings: BaseKwikSettings) -> AuthSession:
        """Open a session in another way."""
        return (await issue_session(user_id=user.id, settings=settings, store=store)).record

    async def test_it_ends_the_sessions_of_the_user(
        self, session: KwikAsyncSession, user: User, other: User, store: MemoryStore, settings: BaseKwikSettings
    ) -> None:
        """A session does not know by which link it was opened, so all of them end, and nobody else's."""
        made = await link(session, user)
        await link(session, user, OTHER_SUBJECT)
        for each in (user, user, other):
            await self.sign_in(each, store, settings)
        own = {record.id for record in await store.everything() if record.user_id == user.id}

        ended = await logins.unlink(made, session=session, store=store)

        assert (type(ended), len(ended), set(ended)) == (tuple, TWO, own)

        assert await find(session) is None
        assert await find(session, OTHER_SUBJECT) is not None
        going_on = [record.user_id for record in await store.everything() if record.revoked_at is None]
        assert going_on == [other.id]

    async def test_without_a_store(self, session: KwikAsyncSession, user: User) -> None:
        """The link goes, and nothing is asked of a store."""
        made = await link(session, user)
        assert await logins.unlink(made, session=session, store=None, even_if_last=True) == ()
        assert await count(session) == 0

    async def test_the_last_way_to_sign_in(  # noqa: PLR0913, PLR0917
        self,
        session: KwikAsyncSession,
        user: User,
        other: User,
        store: MemoryStore,
        settings: BaseKwikSettings,
        no_user_context: NoUserCtx,
    ) -> None:
        """An API key, an open session and the links of others are none. Nothing has changed after the refusal."""
        made = await link(session, user)
        await link(session, other, OTHER_SUBJECT)
        await crud_api_keys.issue(name="till", user_id=user.id, context=no_user_context)
        record = await self.sign_in(user, store, settings)

        with pytest.raises(LastLoginError) as refused:
            await logins.unlink(made, session=session, store=store)

        assert (refused.value.status_code, refused.value.code) == (HTTPStatus.CONFLICT, "last_login")
        assert await find(session) is made
        assert (await store.get(record.id)).revoked_at is None

        await logins.unlink(made, session=session, store=store, even_if_last=True)
        assert await find(session) is None
        assert (await store.get(record.id)).revoked_at is not None

    async def test_with_another_way(self, session: KwikAsyncSession, user: User, other: User) -> None:
        """A link at any provider is one, and a password."""
        first = await link(session, user)
        last = await link(session, user, provider=OTHER_PROVIDER)
        with_password = await link(session, other, OTHER_SUBJECT)

        await logins.unlink(first, session=session, store=None)
        await logins.unlink(with_password, session=session, store=None)
        with pytest.raises(LastLoginError):
            await logins.unlink(last, session=session, store=None)

    @pytest.mark.parametrize("has_one", [True, False])
    async def test_the_password_of_now_counts(self, session: KwikAsyncSession, user: User, *, has_one: bool) -> None:
        """And not the one that an object of the session has."""
        made = await link(session, user)
        user.hashed_password = NO_PASSWORD if has_one else HASH
        await session.flush()
        changed = update(User).where(User.id == user.id).values(hashed_password=HASH if has_one else NO_PASSWORD)
        await session.execute(changed.execution_options(synchronize_session=False))

        if has_one:
            await logins.unlink(made, session=session, store=None)
        else:
            with pytest.raises(LastLoginError):
                await logins.unlink(made, session=session, store=None)
        assert await count(session) == (0 if has_one else 1)

    async def test_a_password_that_was_not_flushed(self, session: KwikAsyncSession, user: User) -> None:
        """What the request has set on the user counts."""
        made = await link(session, user)
        user.hashed_password = HASH
        await logins.unlink(made, session=session, store=None)
        assert await count(session) == 0

    async def test_a_link_that_is_gone(
        self, session: KwikAsyncSession, user: User, store: MemoryStore, settings: BaseKwikSettings
    ) -> None:
        """It is no error, also when another one is the last. The sessions end all the same."""
        made = await link(session, user)
        await link(session, user, OTHER_SUBJECT)
        await logins.unlink(made, session=session, store=store)
        record = await self.sign_in(user, store, settings)

        await logins.unlink(made, session=session, store=store)

        assert (await store.get(record.id)).revoked_at is not None
        assert await count(session) == 1

    async def test_a_user_who_is_gone(
        self, session: KwikAsyncSession, user: User, store: MemoryStore, settings: BaseKwikSettings
    ) -> None:
        """The links have gone with the user, and a store without a table may still have sessions."""
        made = await link(session, user)
        record = await self.sign_in(user, store, settings)
        await session.execute(delete(User).where(User.id == user.id).execution_options(synchronize_session=False))
        assert await count(session) == 0

        await logins.unlink(made, session=session, store=store)

        assert (await store.get(record.id)).revoked_at is not None

    async def test_a_link_that_has_outlived_the_user(self, session: KwikAsyncSession, user: User) -> None:
        """Nobody signs in by it any more, so it can go."""
        await (await session.connection()).run_sync(UnboundLogin.__table__.create)
        links = LinkedLogins(UnboundLogin)
        made = await links.link(user=user, provider=PROVIDER, subject=SUBJECT, session=session)
        await session.delete(user)
        await session.flush()
        assert await count(session, UnboundLogin) == 1

        await links.unlink(made, session=session, store=None)

        assert await count(session, UnboundLogin) == 0

    async def test_a_link_that_has_moved(self, session: KwikAsyncSession, user: User, other: User) -> None:
        """Whoever has it now keeps it: it is no link of the user any more."""
        made = await link(session, user)
        moved = update(Login).where(Login.id == made.id).values(user_id=other.id)
        await session.execute(moved.execution_options(synchronize_session=False))

        await logins.unlink(made, session=session, store=None, even_if_last=True)

        assert (await find(session)).user_id == other.id

    @pytest.mark.parametrize("held", [False, True])
    async def test_an_object_that_is_in_no_session(self, session: KwikAsyncSession, user: User, *, held: bool) -> None:
        """A link that was read before goes too, also when the session has another object for it."""
        made = await link(session, user)
        session.expunge(made)
        another = await find(session) if held else None
        assert another is not made

        await logins.unlink(made, session=session, store=None, even_if_last=True)

        assert await count(session) == 0

    async def test_an_object_that_cannot_be_read_again(
        self, session: KwikAsyncSession, user: User, store: MemoryStore, settings: BaseKwikSettings
    ) -> None:
        """Nobody knows whose link it was, so it is no error, and no session ends."""
        made = await link(session, user)
        record = await self.sign_in(user, store, settings)
        await session.execute(delete(Login).execution_options(synchronize_session=False))
        session.expire(made)

        assert await logins.unlink(made, session=session, store=store) == ()

        assert (await store.get(record.id)).revoked_at is None

    async def test_what_the_session_has_to_read_again(self, session: KwikAsyncSession, user: User) -> None:
        """As after a rollback, or a commit in a session that forgets its objects then."""
        made = await link(session, user)
        session.expire_all()
        await logins.unlink(made, session=session, store=None, even_if_last=True)
        assert await count(session) == 0


@pytest.fixture
def sessions(concurrent_client: KwikClient) -> Sessions:
    """Return the factory of sessions on the database of the test."""
    return concurrent_client.app.state.SessionLocal


@pytest.fixture(params=[ON_REQUEST, ON_ITS_OWN, IN_MEMORY])
async def kind_of_store(request: pytest.FixtureRequest, concurrent_client: KwikClient, sessions: Sessions) -> str:
    """Give the application each kind of store in turn, and return its name."""
    await use_store(concurrent_client, sessions, request.param)
    return request.param


@pytest.fixture
async def linked(sessions: Sessions) -> User:
    """Return an active account without a password that is linked, both committed."""
    async with sessions.begin() as db:
        values = {"name": "Ada", "surname": "Lovelace", "email": EMAIL}
        user = await crud_users.create_from_values(values=values, context=Context(session=db, user=None))
        await link(db, user)
    return user


type SignIn = Callable[..., Awaitable[IssuedSession]]


@pytest.fixture
def sign_in(concurrent_client: KwikClient, sessions: Sessions, settings: BaseKwikSettings) -> SignIn:
    """Return a function that signs somebody in by a link, in a transaction of its own or in that of a session."""

    async def in_session(db: KwikAsyncSession, subject: str, **arguments: object) -> IssuedSession:
        store = store_for(concurrent_client.app, db)
        given = {"provider": PROVIDER, "links": logins, "settings": settings, "store": store} | arguments
        return await open_linked_session(subject=subject, session=db, **given)

    async def act(subject: str = SUBJECT, db: KwikAsyncSession | None = None, **arguments: object) -> IssuedSession:
        if db is not None:
            return await in_session(db, subject, **arguments)
        # As a request does that has read nothing before.
        async with sessions() as own:
            issued = await in_session(own, subject, **arguments)
            await own.commit()
        return issued

    return act


async def who(client: KwikClient, issued: IssuedSession) -> tuple[int, str | None]:
    """Return what `GET /users/me` says to the token of a session."""
    answer = await client.get(ME, headers={"Authorization": f"Bearer {issued.token.access_token}"})
    return answer.status_code, answer.json().get("email")


def why(refused: pytest.ExceptionInfo[AuthenticationFailedError]) -> tuple[str | None, int | None]:
    """Return what a refusal tells the application."""
    return refused.value.reason, refused.value.user_id


async def remove(client: KwikClient, sessions: Sessions, subject: str = SUBJECT, *, even_if_last: bool = True) -> None:
    """Remove a link in a request of its own."""
    async with sessions.begin() as db:
        found = await find(db, subject)
        await logins.unlink(found, session=db, store=store_for(client.app, db), even_if_last=even_if_last)


@pytest.mark.usefixtures("kind_of_store")
class TestOpening:
    """A session that is opened by a link, with real commits and each kind of store."""

    async def test_from_the_link_to_the_account(
        self, concurrent_client: KwikClient, sessions: Sessions, linked: User, regular_user: User, sign_in: SignIn
    ) -> None:
        """The token is that of whoever is linked."""
        async with sessions.begin() as db:
            await link(db, regular_user, OTHER_SUBJECT)

        for subject, user in ((SUBJECT, linked), (OTHER_SUBJECT, regular_user)):
            issued = await sign_in(subject)
            assert issued.record.user_id == user.id
            assert issued.token.refresh_token is not None
            assert await who(concurrent_client, issued) == (HTTPStatus.OK, user.email)
            assert await usable(concurrent_client, user) == [issued.record]

    @pytest.mark.parametrize("stage", ["before the store", "after the store"])
    @pytest.mark.parametrize(
        "change", ["unlinked", "link gone", "link moved", "another person", "deactivated", "deleted"]
    )
    async def test_what_changes_while_the_session_is_opened(  # noqa: PLR0913, PLR0917
        self,
        concurrent_client: KwikClient,
        sessions: Sessions,
        kind_of_store: str,
        linked: User,
        regular_user: User,
        sign_in: SignIn,
        monkeypatch: pytest.MonkeyPatch,
        change: str,
        stage: str,
    ) -> None:
        """
        It counts, whoever has done it and however, and no session is left, for nobody.

        A session in the transaction of the request refers to the user, and a deletion waits for that. Then the login
        was first, and its session goes with the user.
        """
        its_link, this_user = Login.subject == SUBJECT, User.id == linked.id
        acts: dict[str, Callable[[], Awaitable[None]]] = {
            "unlinked": lambda: remove(concurrent_client, sessions),
            "link gone": lambda: write(sessions, delete(Login).where(its_link)),
            "link moved": lambda: write(sessions, update(Login).where(its_link).values(user_id=regular_user.id)),
            "another person": lambda: write(sessions, update(Login).where(its_link).values(subject=OTHER_SUBJECT)),
            "deactivated": lambda: write(sessions, update(User).where(this_user).values(is_active=False)),
            "deleted": lambda: write(sessions, delete(User).where(this_user)),
        }
        act = Meanwhile(sessions, acts[change])
        if stage == "before the store":
            then(monkeypatch, checked_module, "_commit_own_transaction", act)
        else:
            then(monkeypatch, CLASSES[kind_of_store], "create", act)

        if (change, stage, kind_of_store) == ("deleted", "after the store", ON_REQUEST):
            await sign_in()
            await act.response()
        else:
            with pytest.raises(AuthenticationFailedError) as refused:
                await sign_in()
            await act.response()
            assert why(refused) == ("changed", linked.id)
        for user in (linked, regular_user):
            assert await usable(concurrent_client, user) == []

    @pytest.mark.parametrize("outcome", ["opened", "not_linked", "inactive", "changed"])
    async def test_what_the_request_has_written_before(  # noqa: PLR0913, PLR0917
        self,
        sessions: Sessions,
        kind_of_store: str,
        linked: User,
        regular_user: User,
        sign_in: SignIn,
        monkeypatch: pytest.MonkeyPatch,
        outcome: str,
    ) -> None:
        """A transaction that was begun goes on, and a refusal takes back all of it."""
        if outcome == "inactive":
            await write(sessions, update(User).where(User.id == linked.id).values(is_active=False))
        if outcome == "changed":
            gone = delete(Login).where(Login.subject == SUBJECT)
            then(monkeypatch, CLASSES[kind_of_store], "create", lambda: write(sessions, gone))
        async with sessions() as db:
            # Nothing that refers to the user: the store that locks that row on its own connection would wait for it.
            await db.execute(insert(Login).values(provider=OTHER_PROVIDER, subject=SUBJECT, user_id=regular_user.id))
            if outcome == "opened":
                await sign_in(db=db)
                assert db.in_transaction()
            else:
                with pytest.raises(AuthenticationFailedError) as refused:
                    await sign_in(OTHER_SUBJECT if outcome == "not_linked" else SUBJECT, db)
                assert refused.value.reason == outcome
                assert not db.in_transaction()
            await db.commit()

        async with sessions() as db:
            assert (await find(db, provider=OTHER_PROVIDER) is not None) is (outcome == "opened")

    async def test_an_account_that_was_made_just_now(
        self, concurrent_client: KwikClient, sessions: Sessions, kind_of_store: str, sign_in: SignIn
    ) -> None:
        """Account, link and session are one transaction. A store on its own connection cannot see the account yet."""
        values = {"name": "Ada", "surname": "Lovelace", "email": EMAIL}

        async def first_time(db: KwikAsyncSession, *, commits: bool) -> IssuedSession:
            user = await crud_users.create_from_values(values=values, context=Context(session=db, user=None))
            await link(db, user)
            if commits:
                await db.commit()
            return await sign_in(db=db)

        if kind_of_store == ON_ITS_OWN:
            async with sessions() as db:
                with pytest.raises(AuthenticationFailedError, check=lambda error: error.reason == "changed"):
                    await first_time(db, commits=False)
        async with sessions() as db:
            issued = await first_time(db, commits=kind_of_store == ON_ITS_OWN)
            await db.commit()

        assert await who(concurrent_client, issued) == (HTTPStatus.OK, EMAIL)

    async def test_the_statements(self, sessions: Sessions, kind_of_store: str, linked: User, sign_in: SignIn) -> None:
        """The user is locked before the link, both after the store, and nobody is looked up by an email."""
        with captured_statements(sessions.kw["bind"].sync_engine) as statements:
            await sign_in()

        of_the_store = {
            ON_REQUEST: ["INSERT INTO kwik_test_login_session"],
            ON_ITS_OWN: ["SELECT users.id", "INSERT INTO kwik_test_login_session"],
            IN_MEMORY: [],
        }[kind_of_store]
        account, its_link = "SELECT kwik_user.is_active, kwik_user.hashed_password", "SELECT kwik_link."
        expected = [
            "SELECT kwik_test_linked_logins.",
            "SELECT users.",
            account,
            *of_the_store,
            account,
            its_link,
            its_link,
        ]
        assert [sent[: len(start)] for sent, start in zip(statements, expected, strict=True)] == expected
        locks = [sent.split()[1].split(".")[0] for sent in statements if sent.endswith("FOR NO KEY UPDATE")]
        assert locks == ["kwik_user", "kwik_link"]
        assert not any("email" in sent.partition("WHERE")[2] for sent in statements)
        assert linked.email == EMAIL


class TestOpeningWithOneStore:
    """What does not depend on where the sessions are."""

    @pytest.fixture(autouse=True)
    async def _store(self, concurrent_client: KwikClient, sessions: Sessions) -> None:
        await use_store(concurrent_client, sessions, ON_REQUEST)

    async def test_who_is_not_linked(
        self, concurrent_client: KwikClient, sessions: Sessions, linked: User, sign_in: SignIn
    ) -> None:
        """The client gets the answer to a wrong password, and the application a reason without an account."""
        for subject, provider in ((OTHER_SUBJECT, PROVIDER), (SUBJECT, OTHER_PROVIDER)):
            async with sessions() as db:
                with pytest.raises(AuthenticationFailedError) as refused:
                    await sign_in(subject, db, provider=provider)
                assert not db.in_transaction()
            assert why(refused) == ("not_linked", None)
            assert (refused.value.status_code, refused.value.detail) == (401, AuthenticationFailedError.detail)
        assert await usable(concurrent_client, linked) == []

    async def test_an_account_that_is_not_active(
        self, concurrent_client: KwikClient, sessions: Sessions, linked: User, sign_in: SignIn
    ) -> None:
        """No session opens, which would work once somebody activates the user."""
        await write(sessions, update(User).where(User.id == linked.id).values(is_active=False))
        with pytest.raises(AuthenticationFailedError) as refused:
            await sign_in()
        assert why(refused) == ("inactive", linked.id)
        assert await usable(concurrent_client, linked) == []

    @pytest.mark.parametrize(
        ("owner", "name", "reason"), [(LinkedLogins, "find", "inactive"), (CRUDUsers, "get", "changed")]
    )
    async def test_a_user_who_is_deleted_at_the_first_look(  # noqa: PLR0913, PLR0917
        self,
        concurrent_client: KwikClient,
        sessions: Sessions,
        linked: User,
        sign_in: SignIn,
        monkeypatch: pytest.MonkeyPatch,
        owner: type,
        name: str,
        reason: str,
    ) -> None:
        """It is a change only once the account was found."""
        gone = delete(User).where(User.id == linked.id)
        then(monkeypatch, owner, name, lambda: write(sessions, gone))
        with pytest.raises(AuthenticationFailedError) as refused:
            await sign_in()
        assert why(refused) == (reason, linked.id)
        assert await usable(concurrent_client, linked) == []

    async def test_a_refusal_takes_back_an_account_that_was_made_just_now(
        self, sessions: Sessions, sign_in: SignIn
    ) -> None:
        """All three go."""
        async with sessions() as db:
            user = await crud_users.create_from_values(
                values={"name": "Ada", "surname": "Lovelace", "email": EMAIL, "is_active": False},
                context=Context(session=db, user=None),
            )
            await link(db, user)
            with pytest.raises(AuthenticationFailedError, check=lambda error: error.reason == "inactive"):
                await sign_in(db=db)
            await db.commit()
        async with sessions() as db:
            assert await count(db) == 0
            assert await db.scalar(select(func.count()).where(User.email == EMAIL)) == 0

    async def test_a_link_that_was_not_flushed(self, sessions: Sessions, regular_user: User, sign_in: SignIn) -> None:
        """A session without autoflush has it in hand only."""
        async with sessions(autoflush=False) as db:
            db.add(Login(user_id=regular_user.id, provider=PROVIDER, subject=SUBJECT))
            assert (await sign_in(db=db)).record.user_id == regular_user.id
            await db.commit()

    @pytest.mark.usefixtures("linked")
    async def test_the_moment(self, sign_in: SignIn) -> None:
        """`now` is when the session began."""
        before = datetime.now(UTC).replace(microsecond=0) - timedelta(hours=1)
        assert (await sign_in(now=before)).record.created_at == before

    @pytest.mark.usefixtures("linked")
    async def test_no_listener_hears_of_the_user_or_the_link(self, sign_in: SignIn) -> None:
        """Nothing is written to either."""
        heard: list[object] = []

        def hear(session: Session, *_: object) -> None:
            heard.extend(one for one in (*session.dirty, *session.new) if isinstance(one, (User, Login)))

        event.listen(Session, "before_flush", hear)
        try:
            await sign_in()
        finally:
            event.remove(Session, "before_flush", hear)
        assert heard == []

    async def test_a_session_that_reads_from_a_replica(
        self, sessions: Sessions, linked: User, sign_in: SignIn, loguru_messages: list[str]
    ) -> None:
        """What counts is read and locked in the primary database, also when nothing but a flush goes there."""
        primary = sessions.kw["bind"]
        replica = primary.execution_options(postgresql_readonly=True)

        class RoutingSession(KwikAsyncSession.sync_session_class):
            def get_bind(self, *_: object, **__: object) -> Engine:
                return (primary if self._flushing else replica).sync_engine

        routing = async_sessionmaker(class_=KwikAsyncSession, sync_session_class=RoutingSession, expire_on_commit=False)
        async with routing.begin() as db:
            await link(db, linked, OTHER_SUBJECT)
        async with routing.begin() as db:
            assert await sign_in(OTHER_SUBJECT, db)
        async with routing.begin() as db:
            found = await find(db)
            await logins.unlink(found, session=db, store=MemoryStore())
        async with sessions() as db:
            assert await count(db) == 1
        assert not [message for message in loguru_messages if "not lock it" in message]

    @pytest.mark.parametrize("by", ["a rule of the session", "a method of the application"])
    async def test_a_user_whom_the_application_hides(  # noqa: PLR0913, PLR0917
        self,
        concurrent_client: KwikClient,
        sessions: Sessions,
        linked: User,
        sign_in: SignIn,
        replace_crud_users: ReplaceCRUDUsers,
        by: str,
    ) -> None:
        """Somebody who counts as deleted does not sign in, as they do not with a password."""
        await write(sessions, update(User).where(User.id == linked.id).values(surname="Hidden"))
        if by == "a method of the application":
            replace_crud_users(HidingUsers)
        async with sessions() as db:
            if by == "a rule of the session":
                hide(db, User, User.surname != "Hidden")
            with pytest.raises(AuthenticationFailedError) as refused:
                await sign_in(db=db)
            assert not db.in_transaction()
        assert why(refused) == ("inactive", linked.id)
        assert await usable(concurrent_client, linked) == []

    async def test_the_column_says_who_is_active(
        self, sessions: Sessions, linked: User, sign_in: SignIn, replace_crud_users: ReplaceCRUDUsers
    ) -> None:
        """And not `is_active` of the application, as at the login with a password."""
        await write(sessions, update(User).where(User.id == linked.id).values(surname="Suspended"))
        replace_crud_users(StrictUsers)
        assert (await sign_in()).record.user_id == linked.id

    @pytest.mark.skipif(not OWN_MODELS, reason="needs KWIK_TEST_MODELS=own")
    async def test_a_rule_of_get_goes_by_a_with_expression(
        self, sessions: Sessions, linked: User, sign_in: SignIn, replace_crud_users: ReplaceCRUDUsers
    ) -> None:
        """The account is read with the `select_options`, without which the value would be None and refuse nobody."""

        class SuspendingUsers(CRUDUsers):
            select_options = (with_expression(User.suspended, User.surname == "Suspended"),)

            async def get(
                self, *, entity_id: int, context: MaybeUserCtx, options: Sequence[ExecutableOption] | None = None
            ) -> User | None:
                user = await super().get(entity_id=entity_id, context=context, options=options)
                return None if user is None or user.suspended else user

        replace_crud_users(SuspendingUsers)
        assert (await sign_in()).record.user_id == linked.id
        await write(sessions, update(User).where(User.id == linked.id).values(surname="Suspended"))

        with pytest.raises(AuthenticationFailedError) as refused:
            await sign_in()
        assert (refused.value.reason, refused.value.user_id) == ("inactive", linked.id)

    async def test_an_account_that_a_criteria_hides(
        self, linked: User, sign_in: SignIn, replace_crud_users: ReplaceCRUDUsers
    ) -> None:
        """A `with_loader_criteria` of the `select_options` keeps somebody from signing in."""

        class HidingByCriteria(CRUDUsers):
            select_options = (with_loader_criteria(User, User.surname != "Lovelace"),)

        replace_crud_users(HidingByCriteria)

        with pytest.raises(AuthenticationFailedError) as refused:
            await sign_in()
        assert (refused.value.reason, refused.value.user_id) == ("inactive", linked.id)


class TestLinkOfTheReplica:
    """What a session reads in a replica that lags behind."""

    @staticmethod
    @asynccontextmanager
    async def lagging(sessions: Sessions) -> AsyncGenerator[KwikAsyncSession]:
        """Give a session whose reads see nothing that is committed, or written by itself, from now on."""
        primary = sessions.kw["bind"]
        replica = primary.execution_options(isolation_level="REPEATABLE READ")

        class RoutingSession(KwikAsyncSession.sync_session_class):
            def get_bind(self, *_: object, **__: object) -> Engine:
                return (primary if self._flushing else replica).sync_engine

        routing = async_sessionmaker(class_=KwikAsyncSession, sync_session_class=RoutingSession, expire_on_commit=False)
        async with routing() as db:
            await db.execute(select(Login.id))
            yield db

    async def test_a_link_that_is_there_in_the_primary(self, sessions: Sessions, linked: User) -> None:
        """Whoever links once more gets it."""
        async with self.lagging(sessions) as db:
            async with sessions.begin() as meanwhile:
                made = await link(meanwhile, linked, OTHER_SUBJECT)
            assert await find(db, OTHER_SUBJECT) is None
            again = await link(db, linked, OTHER_SUBJECT)
        assert (again.id, again.user_id, again.subject) == (made.id, linked.id, OTHER_SUBJECT)

    async def test_an_object_that_the_replica_does_not_have(self, sessions: Sessions, linked: User) -> None:
        """The link is there, so it goes, although the session cannot read it again."""
        store = MemoryStore()
        async with self.lagging(sessions) as db:
            made = await link(db, linked, OTHER_SUBJECT)
            db.expire(made)
            await logins.unlink(made, session=db, store=store)
            await db.commit()
        async with sessions() as db:
            assert [each.subject for each in await logins.of(user=linked, session=db)] == [SUBJECT]

    async def test_a_link_that_is_gone_in_the_primary(
        self,
        concurrent_client: KwikClient,
        sessions: Sessions,
        linked: User,
        sign_in: SignIn,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """It opens nothing."""
        await use_store(concurrent_client, sessions, IN_MEMORY)
        async with sessions() as db:
            stale = await find(db)
        await write(sessions, delete(Login))

        async def find_in_replica(*_: object, **__: object) -> Login:
            return stale

        monkeypatch.setattr(logins, "find", find_in_replica)
        with pytest.raises(AuthenticationFailedError) as refused:
            await sign_in()
        assert why(refused) == ("changed", linked.id)
        assert await usable(concurrent_client, linked) == []


class TestWithoutTheLock:
    """Databases that let a request read a row, and not lock it."""

    @pytest.mark.usefixtures("lockless")
    async def test_the_row_of_the_user(
        self, concurrent_client: KwikClient, linked: User, sign_in: SignIn, loguru_messages: list[str]
    ) -> None:
        """The request goes on as a login does, with one warning, which says what stays open."""
        async with concurrent_client.app.state.SessionLocal() as db:
            issued = await sign_in(db=db)
            await db.commit()
        assert issued.record.user_id == linked.id
        (warning,) = [message for message in loguru_messages if "not lock it" in message]
        assert "opens an auth session" in warning
        assert "while the link is removed" in warning

    @pytest.mark.parametrize("reason", ["privilege", "policy"])
    async def test_the_row_of_the_link(  # noqa: PLR0913, PLR0917
        self,
        concurrent_client: KwikClient,
        sessions: Sessions,
        linked: User,
        sign_in: SignIn,
        limited_role: str,  # noqa: F811 - the fixture
        loguru_messages: list[str],
        monkeypatch: pytest.MonkeyPatch,
        reason: str,
    ) -> None:
        """Nobody changes a link, so a role may have no right to. The row of the user is locked all the same."""
        await use_store(concurrent_client, sessions, IN_MEMORY)
        await write(sessions, text(f"GRANT UPDATE ON users TO {limited_role}"))
        if reason == "policy":
            for statement in (
                f"GRANT UPDATE ON {Login.__tablename__} TO {limited_role}",
                f"ALTER TABLE {Login.__tablename__} ENABLE ROW LEVEL SECURITY",
                f"CREATE POLICY everybody ON {Login.__tablename__} FOR SELECT USING (true)",
            ):
                await write(sessions, text(statement))
        async with sessions() as db:
            await db.execute(text(f"SET LOCAL ROLE {limited_role}"))
            issued = await sign_in(db=db)
            await db.commit()
        assert issued.record.user_id == linked.id
        assert not [message for message in loguru_messages if "not lock it" in message]

        then(monkeypatch, MemoryStore, "create", lambda: write(sessions, delete(Login)))
        async with sessions() as db:
            await db.execute(text(f"SET LOCAL ROLE {limited_role}"))
            with pytest.raises(AuthenticationFailedError) as refused:
                await sign_in(db=db)
        assert why(refused) == ("changed", linked.id)

    async def test_a_link_that_is_removed(
        self,
        concurrent_client: KwikClient,
        sessions: Sessions,
        linked: User,
        limited_role: str,  # noqa: F811 - the fixture
        loguru_messages: list[str],
    ) -> None:
        """The warning says what can happen there."""
        await use_store(concurrent_client, sessions, IN_MEMORY)
        await write(sessions, text(f"GRANT DELETE ON {Login.__tablename__} TO {limited_role}"))
        async with sessions() as db:
            await db.execute(text(f"SET LOCAL ROLE {limited_role}"))
            found = await find(db)
            with pytest.raises(LastLoginError):
                await logins.unlink(found, session=db, store=None)
            await logins.unlink(found, session=db, store=None, even_if_last=True)
            await db.commit()
        warning, *_ = [message for message in loguru_messages if "not lock it" in message]
        assert "changes the links of an account" in warning
        assert "the last two links" in warning
        assert linked.email not in warning


@pytest.mark.usefixtures("kind_of_store")
class TestAtOnce:
    """Two requests about the same account, with real commits, in both orders."""

    async def test_a_link_that_is_removed_after_the_session_was_opened(
        self, concurrent_client: KwikClient, sessions: Sessions, linked: User, sign_in: SignIn
    ) -> None:
        """The removal waits for the commit of the login, then finds the session and ends it."""
        removal = Meanwhile(sessions, lambda: remove(concurrent_client, sessions))
        async with sessions.begin() as db:
            issued = await sign_in(db=db)
            await removal()
            assert not removal.request.done()
        await removal.response()

        assert await usable(concurrent_client, linked) == []
        assert (await who(concurrent_client, issued))[0] == HTTPStatus.UNAUTHORIZED

    async def test_a_login_while_the_link_is_removed(
        self, concurrent_client: KwikClient, sessions: Sessions, linked: User, sign_in: SignIn
    ) -> None:
        """The login still finds the link, and waits; after the commit it is refused."""
        login = Meanwhile(sessions, sign_in)
        async with sessions.begin() as db:
            store = store_for(concurrent_client.app, db)
            await logins.unlink(await find(db), session=db, store=store, even_if_last=True)
            await login()
            assert not login.request.done()
        with pytest.raises(AuthenticationFailedError) as refused:
            await login.response()
        assert why(refused) == ("changed", linked.id)
        assert await usable(concurrent_client, linked) == []

    async def test_a_removal_that_is_taken_back(
        self, concurrent_client: KwikClient, sessions: Sessions, linked: User, sign_in: SignIn
    ) -> None:
        """The login waits for it, and is right then."""
        login = Meanwhile(sessions, sign_in)
        async with sessions() as db:
            await logins.unlink(await find(db), session=db, store=None, even_if_last=True)
            await login()
            assert not login.request.done()
            await db.rollback()
        issued = await login.response()
        assert await usable(concurrent_client, linked) == [issued.record]

    async def test_a_link_that_is_deleted_past_kwik(
        self, concurrent_client: KwikClient, sessions: Sessions, linked: User, sign_in: SignIn
    ) -> None:
        """A statement of the application waits for the login too, as its link is locked."""
        deletion = Meanwhile(sessions, lambda: write(sessions, delete(Login)))
        async with sessions.begin() as db:
            await sign_in(db=db)
            await deletion()
            assert not deletion.request.done()
        await deletion.response()
        assert len(await usable(concurrent_client, linked)) == 1

    async def test_two_logins(
        self, concurrent_client: KwikClient, sessions: Sessions, linked: User, sign_in: SignIn
    ) -> None:
        """Both are right."""
        second = Meanwhile(sessions, sign_in)
        async with sessions.begin() as db:
            await sign_in(db=db)
            await second()
        await second.response()
        assert len(await usable(concurrent_client, linked)) == TWO

    @pytest.mark.parametrize("first", ["the login", "the change"])
    @pytest.mark.parametrize("change_by", [reset_by, deactivate_by])
    async def test_an_administrator_changes_the_account(  # noqa: PLR0913, PLR0917
        self,
        concurrent_client: KwikClient,
        sessions: Sessions,
        linked: User,
        admin_user: User,
        sign_in: SignIn,
        change_by: Callable[..., Callable[[], Awaitable[Any]]],
        first: str,
    ) -> None:
        """A session of before ends. A new password is no reason to refuse a link, and a deactivation is."""
        change = Meanwhile(sessions, change_by(admin_user, concurrent_client, linked))
        if first == "the login":
            async with sessions.begin() as db:
                await sign_in(db=db)
                await change()
                assert not change.request.done()
            assert (await change.response()).status_code == HTTPStatus.OK
            assert await usable(concurrent_client, linked) == []
            return
        await change()
        assert (await change.response()).status_code == HTTPStatus.OK
        if change_by is reset_by:
            issued = await sign_in()
            assert await usable(concurrent_client, linked) == [issued.record]
        else:
            with pytest.raises(AuthenticationFailedError, check=lambda error: error.reason == "inactive"):
                await sign_in()


@pytest.mark.usefixtures("kind_of_store")
class TestChangesAtOnce:
    """Two requests that change the links of an account, or the account, with real commits and each kind of store."""

    async def test_the_last_two_links(self, concurrent_client: KwikClient, sessions: Sessions, linked: User) -> None:
        """Of two removals one is refused, whose link stays."""
        async with sessions.begin() as db:
            await link(db, linked, OTHER_SUBJECT)
        second = Meanwhile(sessions, lambda: remove(concurrent_client, sessions, OTHER_SUBJECT, even_if_last=False))
        async with sessions.begin() as db:
            await logins.unlink(await find(db), session=db, store=store_for(concurrent_client.app, db))
            await second()
            assert not second.request.done()
        with pytest.raises(LastLoginError):
            await second.response()
        async with sessions() as db:
            assert [each.subject for each in await logins.of(user=linked, session=db)] == [OTHER_SUBJECT]

    async def test_the_same_link_twice(self, concurrent_client: KwikClient, sessions: Sessions, linked: User) -> None:
        """The second removal finds it gone, which is no error."""
        async with sessions.begin() as db:
            await link(db, linked, OTHER_SUBJECT)
        async with sessions.begin() as first, sessions.begin() as second:
            links = [await find(each) for each in (first, second)]
            await logins.unlink(links[0], session=first, store=store_for(concurrent_client.app, first))
            other = Meanwhile(
                sessions,
                lambda: logins.unlink(links[1], session=second, store=store_for(concurrent_client.app, second)),
            )
            await other()
            assert not other.request.done()
            await first.commit()
            await other.response()
        async with sessions() as db:
            assert await count(db) == 1

    @pytest.mark.parametrize("first", ["the removal", "the deletion"])
    async def test_a_user_who_is_deleted(
        self, concurrent_client: KwikClient, sessions: Sessions, linked: User, first: str
    ) -> None:
        """Neither waits for the other without end, and the links are gone."""
        gone = delete(User).where(User.id == linked.id)
        async with sessions.begin() as db:
            if first == "the removal":
                second = Meanwhile(sessions, lambda: write(sessions, gone))
                store = store_for(concurrent_client.app, db)
                await logins.unlink(await find(db), session=db, store=store, even_if_last=True)
            else:
                second = Meanwhile(sessions, lambda: remove(concurrent_client, sessions))
                await db.execute(gone)
            await second()
            assert not second.request.done()
        await second.response()
        async with sessions() as db:
            assert (await count(db), await db.get(User, linked.id)) == (0, None)

    @pytest.mark.parametrize("first", ["the removal", "the password"])
    async def test_a_password_that_is_set_or_taken_away(
        self,
        concurrent_client: KwikClient,
        sessions: Sessions,
        linked: User,
        admin_user: User,
        first: str,
    ) -> None:
        """What is committed when the removal gets its turn decides whether the link is the last way."""
        if first == "the password":
            # Another request holds the row and sets the first password.
            second = Meanwhile(sessions, lambda: remove(concurrent_client, sessions, even_if_last=False))
            async with sessions.begin() as db:
                await db.execute(update(User).where(User.id == linked.id).values(hashed_password=HASH))
                await second()
                assert not second.request.done()
            await second.response()
        else:
            await write(sessions, update(User).where(User.id == linked.id).values(hashed_password=HASH))
            second = Meanwhile(sessions, reset_by(admin_user, concurrent_client, linked))
            async with sessions.begin() as db:
                await logins.unlink(await find(db), session=db, store=store_for(concurrent_client.app, db))
                await second()
                assert not second.request.done()
            assert (await second.response()).status_code == HTTPStatus.OK
        async with sessions() as db:
            assert await count(db) == 0

    async def test_many_at_once(
        self,
        concurrent_client: KwikClient,
        sessions: Sessions,
        linked: User,
        admin_user: User,
        sign_in: SignIn,
    ) -> None:
        """No two of them wait for each other without end, and no session outlives the links."""
        subjects = [f"person {number}" for number in range(4)]
        async with sessions.begin() as db:
            for subject in subjects:
                await link(db, linked, subject)
        work = [
            *(sign_in(subject) for subject in (*subjects, *subjects)),
            *(remove(concurrent_client, sessions, subject) for subject in (SUBJECT, *subjects)),
            reset_by(admin_user, concurrent_client, linked)(),
        ]
        results = await asyncio.gather(*work, return_exceptions=True)

        wrong = [each for each in results if isinstance(each, Exception)]
        assert all(isinstance(each, AuthenticationFailedError) for each in wrong), wrong
        assert await usable(concurrent_client, linked) == []


class TestLinkingAtOnce:
    """Two requests that link somebody, with real commits."""

    @pytest.mark.parametrize("whose", ["the same user", "another user"])
    @pytest.mark.parametrize("model", [Login, OtherLogin])
    async def test_two_requests_link_the_same_person(
        self, sessions: Sessions, linked: User, regular_user: User, model: type[LinkedLoginColumns], whose: str
    ) -> None:
        """The second waits, and gets the link, or the error when it is somebody else's. Its transaction goes on."""
        async with sessions.begin() as db:
            await (await db.connection()).run_sync(OtherLogin.__table__.create)
        links = LinkedLogins(model)
        user = linked if whose == "the same user" else regular_user
        given = {"provider": PROVIDER, "subject": OTHER_SUBJECT}
        async with sessions.begin() as first, sessions.begin() as second:
            made = await links.link(user=linked, session=first, **given)
            other = Meanwhile(sessions, lambda: links.link(user=user, session=second, **given))
            await other()
            assert not other.request.done()
            await first.commit()
            if user is linked:
                assert (await other.response()).id == made.id
            else:
                with pytest.raises(DuplicatedEntityError):
                    await other.response()
            assert (
                await second.scalar(select(func.count()).select_from(model).where(model.subject == OTHER_SUBJECT)) == 1
            )

    async def test_a_link_for_a_user_who_is_being_deleted(self, sessions: Sessions, linked: User) -> None:
        """It waits, and then there is nobody."""
        second = Meanwhile(sessions, lambda: self.link_again(sessions, linked))
        async with sessions.begin() as db:
            await db.execute(delete(User).where(User.id == linked.id))
            await second()
            assert not second.request.done()
        with pytest.raises(UserNotFoundError):
            await second.response()

    @staticmethod
    async def link_again(sessions: Sessions, user: User) -> None:
        """Make another link in a request of its own."""
        async with sessions.begin() as db:
            await link(db, user, OTHER_SUBJECT)


class TestHandbook:
    """The routes of the handbook, with a provider that knows some people."""

    @pytest.fixture
    def people(self, monkeypatch: pytest.MonkeyPatch) -> dict[str, dict[str, Any]]:
        """Return what the provider says about whoever has each code, and answer the requests of the page with it."""
        known: dict[str, dict[str, Any]] = {
            code: {"sub": subject, "email": EMAIL, "email_verified": True, "name": "Ada Lovelace", "groups": groups}
            for code, subject, groups in (("ada", SUBJECT, ["staff"]), ("guest", OTHER_SUBJECT, []))
        }

        def answer(request: httpx2.Request) -> httpx2.Response:
            if request.url.path.endswith("/token"):
                code = request.content.decode().partition("code=")[2].partition("&")[0]
                if code not in known:
                    return httpx2.Response(HTTPStatus.BAD_REQUEST, json={"error": "invalid_grant"})
                return httpx2.Response(HTTPStatus.OK, json={"access_token": code})
            return httpx2.Response(HTTPStatus.OK, json=known[request.headers["authorization"].removeprefix("Bearer ")])

        client = partial(httpx2.AsyncClient, transport=httpx2.MockTransport(answer))
        monkeypatch.setitem(PAGE, "httpx2", SimpleNamespace(AsyncClient=client))
        return known

    @pytest.fixture
    async def users(
        self, settings: BaseKwikSettings, session: KwikAsyncSession, people: dict[str, dict[str, Any]]
    ) -> AsyncGenerator[IdentityAwareTestClient]:
        """Return a client of an application with the routes of the page and those of kwik."""
        assert people
        routes = APIRouter()
        routes.include_router(PAGE["router"])
        routes.include_router(build_api_router())
        kwik_app = Kwik(settings=settings, api_router=routes, auth_session_store=MemoryStore())
        async with running(kwik_app.app), bind_app_sessions(kwik_app.app, session), KwikClient(kwik_app.app) as client:
            yield IdentityAwareTestClient(client, settings)

    @pytest.fixture
    def events(self, users: IdentityAwareTestClient) -> list[SignInEvent]:
        """Return the sign-in events."""
        told: list[SignInEvent] = []

        async def listen(event: SignInEvent, _session: KwikAsyncSession) -> None:
            told.append(event)

        users._client.app.state.on_sign_in_event = listen
        return told

    @staticmethod
    async def come_back(users: IdentityAwareTestClient, route: str, code: str) -> httpx2.Response:
        """Send what the page of the application gets from the provider."""
        return await users._client.post(f"/api/v1/login/{route}", json={"code": code, "state": "x"})

    async def test_an_account_that_exists(
        self, users: IdentityAwareTestClient, regular_user: User, events: list[SignInEvent]
    ) -> None:
        """Nobody gets in before the link is there, nor after it is gone, and a session ends with it."""
        answer = {"code": "ada", "state": "x"}
        refused = await self.come_back(users, "external", "ada")
        assert (refused.status_code, refused.json()) == (401, {"detail": AuthenticationFailedError.detail})

        linked = await users.post_as(regular_user, LINKS, json=answer)
        assert linked.status_code == HTTPStatus.NO_CONTENT
        opened = await self.come_back(users, "external", "ada")
        headers = {"Authorization": f"Bearer {opened.json()['access_token']}"}
        assert (await users._client.get(ME, headers=headers)).json()["id"] == regular_user.id

        session = users._client.app.state.SessionLocal()
        (link_id,) = [each.id for each in await PAGE["linked_logins"].of(user=regular_user, session=session)]
        removed = await users.delete_as(regular_user, f"{LINKS}/{link_id}")
        assert removed.status_code == HTTPStatus.NO_CONTENT
        assert (await users._client.get(ME, headers=headers)).status_code == HTTPStatus.UNAUTHORIZED
        assert (await self.come_back(users, "external", "ada")).status_code == HTTPStatus.UNAUTHORIZED
        refusal = ("sign_in_refused", None, "not_linked")
        opening, unlinking = ("signed_in", regular_user.id, None), ("myapp.login_unlinked", regular_user.id, None)
        assert [(each.name, each.user_id, each.reason) for each in events] == [refusal, opening, unlinking, refusal]
        assert events[1].session_id in events[2].ended_session_ids

    async def test_who_may_change_which_link(
        self, users: IdentityAwareTestClient, regular_user: User, admin_user: User, settings: BaseKwikSettings
    ) -> None:
        """Nobody but the user, and not during an impersonation."""
        answer = {"code": "ada", "state": "x"}
        assert (await users._client.post(LINKS, json=answer)).status_code == HTTPStatus.UNAUTHORIZED
        assert (await users.post_as(regular_user, LINKS, json=answer)).status_code == HTTPStatus.NO_CONTENT
        assert (await users.post_as(admin_user, LINKS, json=answer)).status_code == HTTPStatus.CONFLICT
        session = users._client.app.state.SessionLocal()
        (link_id,) = [each.id for each in await PAGE["linked_logins"].of(user=regular_user, session=session)]
        assert (await users.delete_as(admin_user, f"{LINKS}/{link_id}")).status_code == HTTPStatus.NOT_FOUND

        store = users._client.app.state.auth_session_store
        own = await issue_session(user_id=admin_user.id, settings=settings, store=store)
        child = await issue_session(
            user_id=regular_user.id,
            settings=settings,
            store=store,
            impersonator_user_id=admin_user.id,
            parent_session_id=own.record.id,
        )
        headers = {"Authorization": f"Bearer {child.token.access_token}"}
        assert (await users._client.get(ME, headers=headers)).status_code == HTTPStatus.OK
        for refused in (
            await users._client.post(LINKS, json=answer, headers=headers),
            await users._client.delete(f"{LINKS}/{link_id}", headers=headers),
        ):
            assert refused.status_code == HTTPStatus.FORBIDDEN

    async def test_the_first_sign_in(
        self, users: IdentityAwareTestClient, session: KwikAsyncSession, admin_user: User
    ) -> None:
        """It makes the account for whom the application lets in, once, and the only link of it stays."""
        refused = await self.come_back(users, "staff", "guest")
        assert refused.status_code == HTTPStatus.UNAUTHORIZED
        assert await session.scalar(select(func.count()).where(User.email == EMAIL)) == 0

        tokens = [(await self.come_back(users, "staff", "ada")).json()["access_token"] for _ in range(TWO)]

        profiles = [
            (await users._client.get(ME, headers={"Authorization": f"Bearer {token}"})).json() for token in tokens
        ]
        assert [profile["email"] for profile in profiles] == [EMAIL] * TWO
        # The new account can be shown, also in the list of all.
        assert (await users.get_as(admin_user, "/api/v1/users/")).status_code == HTTPStatus.OK
        made = (await session.scalars(select(User).where(User.email == EMAIL))).one()
        assert made.hashed_password is None
        (link_id,) = [each.id for each in await PAGE["linked_logins"].of(user=made, session=session)]
        assert (await users.delete_as(made, f"{LINKS}/{link_id}")).status_code == HTTPStatus.CONFLICT

    @pytest.mark.parametrize(
        "claims",
        [{"email_verified": False}, {"email_verified": None}, {"email_verified": "false"}, {}],
        ids=["false", "null", "a text", "no claim"],
    )
    async def test_an_email_that_nobody_has_verified(
        self,
        users: IdentityAwareTestClient,
        people: dict[str, dict[str, Any]],
        session: KwikAsyncSession,
        claims: dict[str, Any],
    ) -> None:
        """A link for a password would go there later, so there is no account."""
        del people["ada"]["email_verified"]
        people["ada"] |= claims
        assert (await self.come_back(users, "staff", "ada")).status_code == HTTPStatus.UNAUTHORIZED
        assert await session.scalar(select(func.count()).where(User.email == EMAIL)) == 0

    @pytest.mark.parametrize(
        ("claim", "said"),
        [("email", None), ("name", None), ("name", "Ada"), ("email", "ada@corp.local")],
        ids=["no email", "no name", "a name of one word", "an address that no profile takes"],
    )
    async def test_a_provider_that_says_too_little_for_a_new_account(  # noqa: PLR0913, PLR0917
        self,
        users: IdentityAwareTestClient,
        people: dict[str, dict[str, Any]],
        regular_user: User,
        session: KwikAsyncSession,
        claim: str,
        said: str | None,
    ) -> None:
        """The answer says so, there is no account and no link, and whoever is linked signs in all the same."""
        del people["ada"][claim]
        if said is not None:
            people["ada"][claim] = said
        accounts = select(func.count()).select_from(User)
        before = await session.scalar(accounts)

        refused = await self.come_back(users, "staff", "ada")

        assert (refused.status_code, refused.json()) == (HTTPStatus.BAD_REQUEST, {"detail": NO_ACCOUNT_FOR_IT})
        assert await session.scalar(accounts) == before
        assert await PAGE["linked_logins"].find(provider=PROVIDER, subject=SUBJECT, session=session) is None

        linked = await users.post_as(regular_user, LINKS, json={"code": "ada", "state": "x"})

        assert linked.status_code == HTTPStatus.NO_CONTENT
        for route in ("external", "staff"):
            assert (await self.come_back(users, route, "ada")).status_code == HTTPStatus.OK

    async def test_a_provider_that_sends_no_groups(
        self, users: IdentityAwareTestClient, people: dict[str, dict[str, Any]], regular_user: User
    ) -> None:
        """A `groups` that is null is no staff, and whoever is linked signs in all the same."""
        people["ada"]["groups"] = None

        linked = await users.post_as(regular_user, LINKS, json={"code": "ada", "state": "x"})

        assert linked.status_code == HTTPStatus.NO_CONTENT
        for route in ("external", "staff"):
            assert (await self.come_back(users, route, "ada")).status_code == HTTPStatus.OK

    async def test_an_email_that_somebody_has(
        self, users: IdentityAwareTestClient, user: User, session: KwikAsyncSession
    ) -> None:
        """It may be somebody else, so nobody gets in."""
        assert user.email == EMAIL
        assert (await self.come_back(users, "staff", "ada")).status_code == HTTPStatus.CONFLICT
        assert await PAGE["linked_logins"].of(user=user, session=session) == []

    async def test_an_answer_of_the_provider_that_says_nothing(
        self, users: IdentityAwareTestClient, people: dict[str, dict[str, Any]]
    ) -> None:
        """A code that it does not know, and a person without an id."""
        people["nobody"] = people["ada"] | {"sub": ""}
        for code in ("unknown", "nobody"):
            assert (await self.come_back(users, "external", code)).status_code == HTTPStatus.BAD_REQUEST
