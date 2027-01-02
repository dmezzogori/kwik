"""
What kwik reads of SQLAlchemy that is not public: each part is as `kwik._sqlalchemy_private` knows it, or it says so.

The first tests of each group use the installed SQLAlchemy as it is. When a release changes one of these names, they
fail with the error that an application would get. They need no database server.
"""

import re
import tomllib
from pathlib import Path
from types import SimpleNamespace
from typing import TYPE_CHECKING, ClassVar

import pytest
import sqlalchemy
from sqlalchemy import ForeignKey, create_engine, event, inspect, literal, select
from sqlalchemy.dialects.postgresql import distinct_on
from sqlalchemy.orm import (
    DeclarativeBase,
    Load,
    Mapped,
    Session,
    SessionTransaction,
    aliased,
    attributes,
    column_property,
    declared_attr,
    defaultload,
    defer,
    joinedload,
    mapped_column,
    query_expression,
    raiseload,
    relationship,
    selectinload,
    subqueryload,
    with_expression,
    with_loader_criteria,
)
from sqlalchemy.pool import AsyncAdaptedQueuePool, NullPool, QueuePool, StaticPool

from kwik import _sqlalchemy_private as private

if TYPE_CHECKING:
    from collections.abc import Callable, Generator

    from sqlalchemy import Engine, Select
    from sqlalchemy.orm import LoaderCriteriaOption
    from sqlalchemy.sql.base import ExecutableOption

USE = "use"
END = "end"
REFUSED = "refused by the test"
ANSWER = 42
FLUSH_EVENTS = ("before_flush", "after_flush", "after_flush_postexec")


class Base(DeclarativeBase):
    """The base of the model of this module, whose table is in a database in memory."""


class Numbered:
    """A mixin that no class is mapped with, for a criteria to name."""

    number: Mapped[int] = mapped_column()


class Thing(Numbered, Base):
    """A row with the columns of the mixin, and of a kind."""

    __tablename__ = "kwik_test_private_thing"
    __mapper_args__: ClassVar = {"polymorphic_on": "kind", "polymorphic_identity": "thing"}

    id: Mapped[int] = mapped_column(primary_key=True)
    kind: Mapped[str] = mapped_column()
    parts: Mapped[list[Part]] = relationship(back_populates="thing")


class Part(Base):
    """A part of a thing."""

    __tablename__ = "kwik_test_private_part"

    id: Mapped[int] = mapped_column(primary_key=True)
    thing_id: Mapped[int] = mapped_column(ForeignKey(Thing.id))
    thing: Mapped[Thing] = relationship(back_populates="parts")
    score: Mapped[int | None] = query_expression()


class Gadget(Thing):
    """A thing of another kind, in the same table."""

    __mapper_args__: ClassVar = {"polymorphic_identity": "gadget"}


class Item(Base):
    """A row to flush, with one attribute of each kind that `is_query_expression` tells apart."""

    __tablename__ = "kwik_test_private_item"

    id: Mapped[int] = mapped_column(primary_key=True)
    note: Mapped[str | None] = mapped_column(deferred=True)
    answer: Mapped[int] = column_property(literal(ANSWER))
    score: Mapped[int | None] = query_expression()


@pytest.fixture
def session() -> Generator[Session]:
    """Return a session of SQLAlchemy on an empty table."""
    engine = create_engine("sqlite://", poolclass=StaticPool)
    Base.metadata.create_all(engine)
    with Session(engine) as session:
        yield session
    engine.dispose()


def has_changed(name: str) -> str:
    """Return the pattern of the error about `name`: the versions, and what to do."""
    version, supported = re.escape(sqlalchemy.__version__), re.escape(private.SUPPORTED_VERSIONS)
    return rf"(?s){re.escape(name)}.*SQLAlchemy {version} .*{supported}.*[Uu]pdate kwik.*older release"


def watch_calls(session: Session) -> list[str]:
    """Guard the transactions of `session`, and return the list in which each check notes that it was called."""
    calls: list[str] = []
    private.guard_transactions(session, before_use=lambda: calls.append(USE), before_end=lambda: calls.append(END))
    return calls


def test_the_supported_versions_are_those_of_the_requirement() -> None:
    """The error names the versions that `pyproject.toml` requires."""
    project = tomllib.loads((Path(__file__).parents[1] / "pyproject.toml").read_text(encoding="utf-8"))["project"]

    assert f"sqlalchemy[asyncio]{private.SUPPORTED_VERSIONS}" in project["dependencies"]


# Whether a session flushes.


@pytest.mark.parametrize("event_name", FLUSH_EVENTS)
def test_a_session_is_flushing_in_the_events_of_a_flush(session: Session, event_name: str) -> None:
    """`Session._flushing` is true from the first event of a flush to the last, and false before and after."""
    seen: list[bool] = []
    event.listen(session, event_name, lambda flushed, *_: seen.append(private.is_flushing(flushed)))
    session.add(Item())

    assert not private.is_flushing(session)
    session.flush()

    assert seen == [True]
    assert not private.is_flushing(session)


@pytest.mark.parametrize("changed", [SimpleNamespace(), SimpleNamespace(_flushing=lambda: False)], ids=["gone", "call"])
def test_a_flag_of_another_shape_is_refused(changed: Session) -> None:
    """A session without the flag, or with one that is no bool, is neither flushing nor not."""
    with pytest.raises(RuntimeError, match=has_changed("Session._flushing")):
        private.is_flushing(changed)


def test_the_connection_of_a_flush_needs_no_flush(session: Session) -> None:
    """`get_bind` is asked as in a flush, which none of the listeners hears of; what is pending stays pending."""
    asked: list[bool] = []
    heard: list[object] = []

    class RoutingSession(Session):
        def get_bind(self, *_: object, **__: object) -> Engine:
            asked.append(self._flushing)
            return session.get_bind()

    with RoutingSession() as routing:
        event.listen(routing, "before_flush", lambda *_: heard.append("a flush"))
        item = Item()
        routing.add(item)

        connection = private.connection_of_a_flush(routing, mapper=sqlalchemy.inspect(Item))

        assert connection in routing.get_transaction().connections
        assert (asked, heard) == ([True], [])
        assert item in routing.new
        assert not private.is_flushing(routing)


def test_no_flush_goes_on_after_an_error(session: Session) -> None:
    """The session can flush when it had no connection to give."""

    def refuse(*_: object) -> None:
        raise ValueError(REFUSED)

    event.listen(session, "after_begin", refuse)
    with pytest.raises(ValueError, match=REFUSED):
        private.connection_of_a_flush(session)

    assert not private.is_flushing(session)


def test_the_connection_in_a_flush_is_that_of_the_flush(session: Session) -> None:
    """A listener can ask for it, and the flush goes on."""
    seen: list[bool] = []

    def ask(flushing: Session, *_: object) -> None:
        private.connection_of_a_flush(flushing)
        seen.append(private.is_flushing(flushing))

    event.listen(session, "before_flush", ask)
    session.add(Item())
    session.flush()

    assert seen == [True]


# The calls with which a transaction uses its connection and ends.


def test_each_use_and_each_end_is_checked_first(session: Session) -> None:
    """A statement, a flush and a nested transaction use the connection; a commit and a rollback end a transaction."""
    calls = watch_calls(session)

    def new_calls() -> set[str]:
        found = set(calls)
        calls.clear()
        return found

    session.execute(select(1))
    assert new_calls() == {USE}
    session.add(Item())
    session.flush()
    assert USE in new_calls()
    nested = session.begin_nested()
    assert USE in new_calls()
    nested.rollback()
    assert new_calls() == {END}
    session.commit()
    assert new_calls() == {END}


@pytest.mark.parametrize("use", [Session.begin_nested, Session.flush, Session.connection])
def test_a_refused_use_sends_nothing(session: Session, use: Callable[[Session], object]) -> None:
    """The check comes before the connection is used: the transaction has none, and what is pending stays pending."""

    def refuse() -> None:
        raise ValueError(REFUSED)

    private.guard_transactions(session, before_use=refuse, before_end=lambda: None)
    item = Item()
    session.add(item)

    with pytest.raises(ValueError, match=REFUSED):
        use(session)

    assert item in session.new
    assert not session.get_transaction().connections


def test_a_transaction_is_connecting_until_it_has_its_connection(session: Session) -> None:
    """It is while the savepoint or the transaction begins on the connection, and not before or after."""
    watch_calls(session)
    seen: list[bool] = []
    event.listen(session.get_bind(), "begin", lambda _connection: seen.append(private.is_connecting(session)))

    session.begin()
    assert not private.is_connecting(session)
    session.execute(select(1))

    assert seen == [True]
    assert not private.is_connecting(session)


@pytest.mark.parametrize("name", ["_begin", "_connection_for_bind", "commit", "rollback", "close"])
def test_a_missing_method_is_refused(session: Session, monkeypatch: pytest.MonkeyPatch, name: str) -> None:
    """Transactions are not guarded in part: without one of the methods there is an error at once."""
    monkeypatch.setattr(SessionTransaction, name, None)

    with pytest.raises(RuntimeError, match=has_changed(f"SessionTransaction.{name}")):
        watch_calls(session)


def test_a_class_is_being_mapped_from_the_first_look_on() -> None:
    """A mixin is not, and the class that takes its columns is, while SQLAlchemy reads them and afterwards."""
    seen = {}

    class Marked:
        """A mixin that looks at each class that reads its directive."""

        @declared_attr.directive
        def _look(cls) -> None:
            """Note what is known of the class."""
            seen[cls] = private.has_begun_to_map(cls)

    class MappedItem(Marked, Base):
        """The class that is mapped."""

        __tablename__ = "kwik_test_private_mapped"
        id: Mapped[int] = mapped_column(primary_key=True)

    assert seen == {MappedItem: True}
    assert private.has_begun_to_map(MappedItem)
    assert not private.has_begun_to_map(Marked)


@pytest.mark.parametrize("found", [None, lambda _cls: 1], ids=["gone", "another answer"])
def test_a_changed_look_at_a_class_is_refused(monkeypatch: pytest.MonkeyPatch, found: object) -> None:
    """Without it kwik cannot tell a class from a mixin, and says so."""
    monkeypatch.setattr(attributes, "opt_manager_of_class", found)

    with pytest.raises(RuntimeError, match=has_changed("attributes.opt_manager_of_class")):
        private.has_begun_to_map(Item)


def go_past(name: str) -> Callable[..., object]:
    """Return a method of `Session` or `SessionTransaction` that calls `name` of the class, not of the transaction."""

    def call(self: Session | SessionTransaction, *args: object, **kwargs: object) -> object:
        transaction = self if isinstance(self, SessionTransaction) else self.get_transaction()
        return getattr(SessionTransaction, name)(transaction, *args, **kwargs)

    return call


def connect(session: Session) -> None:
    """Get the connection as a statement does, past what is put on the transaction."""
    session.begin()
    go_past("_connection_for_bind")(session, session.get_bind(), None)


def nest(session: Session) -> None:
    """Begin a nested transaction past what is put on the transaction around it."""
    session.begin()
    go_past("_begin")(session, nested=True)


def end(session: Session) -> None:
    """End a transaction past what is put on it."""
    session.begin()
    go_past("close")(session)


@pytest.mark.parametrize(
    ("use", "name"),
    [(connect, "_connection_for_bind"), (nest, "_begin"), (end, "close")],
    ids=["connection", "nested", "end"],
)
def test_a_way_past_the_checks_is_refused(session: Session, use: Callable[[Session], None], name: str) -> None:
    """When SQLAlchemy no longer calls the methods that are checked, the next use or end fails, and is not missed."""
    calls = watch_calls(session)

    with pytest.raises(RuntimeError, match=has_changed(f"SessionTransaction.{name}")):
        use(session)

    assert calls == []


# The connections that a transaction holds.


def test_a_transaction_gives_its_connections_back_and_goes_on(session: Session) -> None:
    """What it has begun on the connection has ended, and its next statement begins anew, in the same transaction."""
    ended: list[object] = []
    begun: list[object] = []
    event.listen(session.get_bind(), "commit", ended.append)
    transaction = session.begin()
    connection = session.connection()

    private.release_connections(transaction)

    assert ended == [connection]
    assert not transaction.connections
    assert session.get_transaction() is transaction
    event.listen(session, "after_begin", lambda _session, began, _connection: begun.append(began))
    session.execute(select(1))
    assert begun == [transaction]


class OtherTransaction:
    """A transaction with the public `connections` of one that holds `held`, which it keeps in another shape."""

    def __init__(self, held: object, connections: frozenset[object] = frozenset()) -> None:
        """Keep both."""
        self._connections = held
        self.connections = connections


@pytest.mark.parametrize(
    "changed",
    [
        SimpleNamespace(connections=frozenset()),
        OtherTransaction([]),
        OtherTransaction({"engine": "connection"}, frozenset({"connection"})),
        OtherTransaction({"engine": ("connection", "no transaction")}, frozenset({"connection"})),
        OtherTransaction({}, frozenset({"connection"})),
    ],
    ids=["gone", "a list", "no pair", "another pair", "elsewhere"],
)
def test_connections_of_another_shape_are_refused(changed: SessionTransaction) -> None:
    """A transaction that keeps its connections in another way is not taken for one that holds none."""
    with pytest.raises(RuntimeError, match=has_changed("SessionTransaction._connections")):
        private.release_connections(changed)


# The kind of an attribute.


def test_only_a_query_expression_is_one() -> None:
    """The strategy key tells it from the primary key, a deferred column and a `column_property()`."""
    attributes = sqlalchemy.inspect(Item).column_attrs

    assert [attribute.key for attribute in attributes if private.is_query_expression(attribute)] == ["score"]


def test_an_attribute_without_a_strategy_key_is_refused() -> None:
    """Without the key nothing tells what the attribute is."""
    with pytest.raises(RuntimeError, match=has_changed("ColumnProperty.strategy_key")):
        private.is_query_expression(SimpleNamespace())


def test_a_query_expression_like_every_other_attribute_is_refused(monkeypatch: pytest.MonkeyPatch) -> None:
    """When its strategy key is that of a plain column, the key tells nothing, and no column counts as one."""
    monkeypatch.setattr(private, "query_expression", lambda: column_property(literal(ANSWER)))
    private._query_expression_key.cache_clear()

    with pytest.raises(RuntimeError, match=has_changed("ColumnProperty.strategy_key")):
        private.is_query_expression(sqlalchemy.inspect(Item).column_attrs["answer"])


def object_to_connect() -> SimpleNamespace:
    """Return what stands for a connection of a driver."""
    return SimpleNamespace(close=lambda: None, rollback=lambda: None)


@pytest.mark.parametrize(
    "statement",
    [
        select(Item).limit(1),
        select(Item).offset(1),
        select(Item).fetch(1),
        select(Item).distinct(),
        select(Item).ext(distinct_on(Item.note)),
    ],
    ids=["limit", "offset", "fetch", "distinct", "distinct on"],
)
def test_a_statement_that_cuts_or_merges_its_rows(statement: Select[Item]) -> None:
    """Whichever way it does."""
    assert private.cuts_or_merges_rows(statement)


def test_a_statement_that_gives_all_its_rows() -> None:
    """A condition or an order leaves the rows as they are, and so does a limit in a condition."""
    first = select(Item.id).distinct().limit(1)
    assert not private.cuts_or_merges_rows(select(Item).where(Item.id.in_(first)).order_by(Item.id))


@pytest.mark.parametrize("name", ["_has_row_limiting_clause", "_distinct"])
def test_a_statement_that_does_not_say_so_is_refused(name: str) -> None:
    """As every name that a release of SQLAlchemy has changed."""
    flags = {"_has_row_limiting_clause": False, "_distinct": False} | {name: None}

    with pytest.raises(RuntimeError, match=has_changed(f"Select.{name}")):
        private.cuts_or_merges_rows(SimpleNamespace(**flags))


def test_a_statement_that_locks_its_rows() -> None:
    """In whichever mode; a lock in a condition is none of its own."""
    locked = select(Item.id).with_for_update()

    assert private.locks_rows(select(Item).with_for_update())
    assert private.locks_rows(select(Item).with_for_update(read=True, skip_locked=True))
    assert not private.locks_rows(select(Item).where(Item.id.in_(locked)))


@pytest.mark.parametrize("statement", [SimpleNamespace(), SimpleNamespace(_for_update_arg=False)])
def test_a_statement_that_does_not_say_whether_it_locks_is_refused(statement: SimpleNamespace) -> None:
    """A name that is gone is no lock that is missing."""
    with pytest.raises(RuntimeError, match=has_changed("Select._for_update_arg")):
        private.locks_rows(statement)


class TestFreeConnection:
    """Whether a checkout has to wait for somebody else."""

    @pytest.mark.parametrize("pool_class", [QueuePool, AsyncAdaptedQueuePool])
    def test_a_pool_with_a_limit(self, pool_class: type[QueuePool]) -> None:
        """An idle connection is free, and one that the pool may still open."""
        pool = pool_class(object_to_connect, pool_size=1, max_overflow=1)
        assert private.has_free_connection(pool)
        first = pool.connect()
        assert private.has_free_connection(pool)
        second = pool.connect()
        assert not private.has_free_connection(pool)
        first.close()
        assert private.has_free_connection(pool)
        second.close()

    def test_a_pool_without_one(self) -> None:
        """Nobody waits there."""
        endless = QueuePool(object_to_connect, pool_size=1, max_overflow=-1)
        held = [endless.connect() for _ in range(3)]
        assert private.has_free_connection(endless)
        assert private.has_free_connection(NullPool(object_to_connect))
        for connection in held:
            connection.close()

    def test_a_pool_that_kwik_does_not_know(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """It says so, and does not guess."""
        pool = QueuePool(object_to_connect)
        monkeypatch.delattr(pool, "_max_overflow")
        with pytest.raises(RuntimeError, match="_max_overflow"):
            private.has_free_connection(pool)


def held_item(session: Session) -> Item:
    """Return an item that the session holds, with its note loaded."""
    item = Item(note="before")
    session.add(item)
    session.flush()
    return item


def test_an_unsaved_change_has_the_value_of_before(session: Session) -> None:
    """A change of an attribute is in it until the flush, whatever the attribute has now."""
    item = held_item(session)
    assert private.unsaved_changes(item) == {}

    item.note = "after"

    assert private.unsaved_changes(item) == {"note": "before"}
    session.flush()
    assert private.unsaved_changes(item) == {}


def test_what_is_noted_as_unsaved_is_written(session: Session) -> None:
    """The attribute counts as changed from the value that is given, and the next flush writes it."""
    item = held_item(session)
    attributes.set_committed_value(item, "note", "after")
    assert not session.is_modified(item)

    private.note_unsaved(item, "note", "before")

    assert private.unsaved_changes(item) == {"note": "before"}
    assert session.is_modified(item)
    session.flush()
    assert session.scalar(select(Item.__table__.c.note)) == "after"


@pytest.mark.parametrize("use", [private.unsaved_changes, lambda item: private.note_unsaved(item, "note", "before")])
def test_changes_of_another_shape_are_refused(
    session: Session, monkeypatch: pytest.MonkeyPatch, use: Callable[[Item], object]
) -> None:
    """Neither reading nor noting them goes on with a guess."""
    item = held_item(session)
    monkeypatch.setattr(private, "inspect", lambda _: SimpleNamespace(committed_state=None))

    with pytest.raises(RuntimeError, match=has_changed("InstanceState.committed_state")):
        use(item)


def test_a_criteria_says_whose_rows_it_limits() -> None:
    """Those of a mapped class or of a mixin, and of no class when it is for an alias."""
    other = aliased(Item)

    assert private.limited_class(with_loader_criteria(Item, Item.id > 0)) is Item
    assert private.limited_class(with_loader_criteria(Numbered, lambda cls: cls.number > 0)) is Numbered
    assert private.limited_class(with_loader_criteria(other, other.id > 0)) is None


@pytest.mark.parametrize(
    "changed",
    [
        SimpleNamespace(),
        SimpleNamespace(entity=None, root_entity=None),
        SimpleNamespace(entity=Item, root_entity=None),
        SimpleNamespace(entity=None, root_entity="Item"),
    ],
    ids=["gone", "neither", "a class as entity", "a name as class"],
)
def test_a_criteria_of_another_shape_is_refused(changed: SimpleNamespace) -> None:
    """No class is a guess: kwik would leave the rows of a class unlimited."""
    with pytest.raises(RuntimeError, match=has_changed("LoaderCriteriaOption.entity")):
        private.limited_class(changed)


@pytest.mark.parametrize(
    "criteria",
    [with_loader_criteria(Item, Item.id > 0), with_loader_criteria(Item, lambda cls: cls.id > 0)],
    ids=["an expression", "a lambda"],
)
def test_the_condition_of_a_criteria_for_a_class(criteria: LoaderCriteriaOption) -> None:
    """It is what SQLAlchemy would put into a statement that selects from the class."""
    condition = private.condition_of(criteria, Item)

    assert str(condition).startswith(f"{Item.__tablename__}.id > :")


@pytest.mark.parametrize(
    "changed",
    [
        SimpleNamespace(),
        SimpleNamespace(_resolve_where_criteria=lambda _mapper: None),
        SimpleNamespace(_resolve_where_criteria=lambda _mapper, _more: None),
    ],
    ids=["gone", "another answer", "another signature"],
)
def test_condition_of_names_the_version_when_sqlalchemy_has_changed(changed: SimpleNamespace) -> None:
    """A criteria without its condition would limit nothing."""
    with pytest.raises(RuntimeError, match=has_changed("LoaderCriteriaOption._resolve_where_criteria")):
        private.condition_of(changed, Item)


@pytest.mark.parametrize("include_aliases", [True, False])
@pytest.mark.parametrize(
    ("limited", "model"),
    [(Thing, Thing), (Gadget, Gadget), (Thing, Gadget), (Numbered, Thing), (Numbered, Gadget)],
    ids=["the class", "the subclass", "a base", "a mixin", "a mixin of the base"],
)
def test_which_criteria_sqlalchemy_applies_to_a_select_of_a_class(
    limited: type, model: type[Thing], *, include_aliases: bool
) -> None:
    """Those for the class itself, and any with ``include_aliases``: it leaves the others out without a word."""
    criteria = with_loader_criteria(limited, lambda cls: cls.number > 0, include_aliases=include_aliases)

    applied = private.applies_to_select_of(criteria, model)

    assert applied == (include_aliases or limited is model)
    assert applied == ("number >" in str(select(model.id).options(criteria)))


@pytest.mark.parametrize(
    "changed",
    [
        SimpleNamespace(entity=None),
        SimpleNamespace(include_aliases=False),
        SimpleNamespace(entity=None, include_aliases=None),
    ],
    ids=["no include_aliases", "no entity", "another value"],
)
def test_applies_to_select_of_names_the_version_when_sqlalchemy_has_changed(changed: SimpleNamespace) -> None:
    """A criteria that is taken for applied would leave the rows of a class unlimited."""
    with pytest.raises(RuntimeError, match=has_changed("LoaderCriteriaOption.include_aliases")):
        private.applies_to_select_of(changed, Item)


SOME_PARTS = Thing.parts.and_(Part.id > 0)


@pytest.mark.parametrize(
    "option",
    [
        selectinload(SOME_PARTS),
        joinedload(SOME_PARTS),
        subqueryload(SOME_PARTS),
        defaultload(SOME_PARTS).selectinload(Part.thing),
        Load(Thing).options(defer(Thing.kind), selectinload(SOME_PARTS)),
        selectinload(Gadget.parts.and_(Part.id > 0)),
        selectinload(SOME_PARTS).joinedload(Part.thing.and_(Thing.id > 0)),
    ],
    ids=["selectinload", "joinedload", "subqueryload", "a chain", "Load", "by a subclass", "with one behind it"],
)
def test_a_relationship_that_an_option_narrows(option: ExecutableOption) -> None:
    """The one at which the option begins, as a class and those derived from it have it."""
    assert private.narrowed_by(option) == {Thing.parts.property} == {Gadget.parts.property}


@pytest.mark.parametrize(
    "option",
    [
        selectinload(Thing.parts),
        selectinload(Thing.parts).joinedload(Part.thing.and_(Thing.id > 0)),
        defer(Thing.kind),
        with_expression(Item.score, Item.id + 1),
        selectinload(Thing.parts).with_expression(Part.score, Part.id + 1),
        selectinload(Thing.parts).options(with_expression(Part.score, Part.id + 1)),
        raiseload("*"),
        with_loader_criteria(Part, Part.id > 0),
    ],
    ids=["whole", "behind it", "a column", "an expression", "one behind it", "one in options", "all", "a criteria"],
)
def test_an_option_that_narrows_no_relationship_of_the_class(option: ExecutableOption) -> None:
    """One that narrows what is behind the rows says nothing about which rows these are."""
    assert private.narrowed_by(option) == set()


def _with_element(**given: object) -> Load:
    """Return an option of one element that has only what is given."""
    option = Load(Thing)
    option.context = (SimpleNamespace(**given),)  # type: ignore[assignment]
    return option


def test_an_option_of_another_shape_is_refused() -> None:
    """The rows that the option leaves out would be deleted."""
    without_context = Load(Thing)
    without_context.context = None  # type: ignore[assignment]
    path = SimpleNamespace(path=(inspect(Thing), Thing.parts.property, inspect(Part)))
    condition = (Part.id > 0,)

    for name, changed in (
        ("Load.context", without_context),
        ("_LoadElement._extra_criteria", _with_element(path=path)),
        ("_LoadElement._extra_criteria", _with_element(path=path, _extra_criteria=None)),
        ("_LoadElement.path", _with_element(_extra_criteria=condition)),
        ("_LoadElement.path", _with_element(path=SimpleNamespace(path=(inspect(Thing),)), _extra_criteria=condition)),
    ):
        with pytest.raises(RuntimeError, match=has_changed(name)):
            private.narrowed_by(changed)
