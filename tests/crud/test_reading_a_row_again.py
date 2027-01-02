"""
What `get` with `select_options` and the reload of `create` and `update` do to the objects that the session holds.

The object of the row has the values of the database afterwards, and no other object changes: what it has loaded and
what nobody has saved yet stay. A row that is not found leaves its object as it was.
"""

import asyncio
from contextlib import nullcontext
from typing import TYPE_CHECKING, Any, ClassVar
from uuid import UUID, uuid4

import pytest
from pydantic import BaseModel
from sqlalchemy import (
    JSON,
    ForeignKey,
    LargeBinary,
    String,
    TypeDecorator,
    Uuid,
    delete,
    event,
    func,
    inspect,
    select,
    update,
)
from sqlalchemy.exc import NoResultFound, StatementError
from sqlalchemy.ext.mutable import MutableDict
from sqlalchemy.orm import (
    DynamicMapped,
    Mapped,
    WriteOnlyMapped,
    attribute_keyed_dict,
    joinedload,
    load_only,
    mapped_column,
    relationship,
    selectinload,
    undefer,
    validates,
    with_loader_criteria,
)
from sqlalchemy.orm.exc import StaleDataError
from sqlalchemy.util import await_

from kwik.crud import AutoCRUD, Context, CRUDUsers, NoUserCtx, crud_roles
from kwik.crud._loading import held_object
from kwik.models import Base
from kwik.schemas import UserProfileUpdate
from tests.app_models import User

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator, Callable

    from sqlalchemy import Select
    from sqlalchemy.sql.base import ExecutableOption

    from kwik.crud import MaybeUserCtx, UserCtx
    from kwik.database import KwikAsyncSession
    from kwik.testing.fixtures.factories import RoleFactory

NEW = "new"
HIDDEN = "hidden"
PAST = "written past the session"
UNSAVED = "not saved yet"
LABEL = "label"
ROW, NUMBER = 3, 4
LOCK = "brass"
PREFIX = "No. "
GET, UPDATE = "get", "update"
BOTH = pytest.mark.parametrize("operation", [GET, UPDATE])


class Case(Base):
    """A bookcase: columns of its own, one of them deferred, one that the database fills, and relationships."""

    __tablename__ = "kwik_test_again_case"

    id: Mapped[int] = mapped_column(primary_key=True)
    kind: Mapped[str] = mapped_column(String(20), default="case")
    name: Mapped[str] = mapped_column(String(100))
    label: Mapped[str | None] = mapped_column(String(100), deferred=True)
    state: Mapped[str] = mapped_column(String(100), server_default=NEW)
    code: Mapped[str | None] = mapped_column(String(100))
    papers: Mapped[dict[str, str]] = mapped_column(MutableDict.as_mutable(JSON), default=dict)
    boards: Mapped[list[Board]] = relationship(back_populates="case", lazy="raise", order_by="Board.id")
    stickers: Mapped[list[Sticker]] = relationship(cascade="all, delete-orphan", lazy="raise", order_by="Sticker.id")
    hooks: Mapped[dict[str, Hook]] = relationship(collection_class=attribute_keyed_dict("name"), lazy="raise")
    visits: DynamicMapped[Visit] = relationship()
    letters: WriteOnlyMapped[Letter] = relationship(passive_deletes=True)

    __mapper_args__: ClassVar = {"polymorphic_on": "kind", "polymorphic_identity": "case"}

    @validates("code")
    def _with_prefix(self, _key: str, code: str) -> str:
        """Write the code with its prefix, which a second call would write twice."""
        return PREFIX + code


class GlassCase(Case):
    """A bookcase with doors, whose lock is in a table of its own."""

    __tablename__ = "kwik_test_again_glass_case"

    id: Mapped[int] = mapped_column(ForeignKey(Case.id), primary_key=True)
    lock: Mapped[str] = mapped_column(String(100))

    __mapper_args__: ClassVar = {"polymorphic_identity": "glass"}


class Board(Base):
    """A board of a bookcase."""

    __tablename__ = "kwik_test_again_board"

    id: Mapped[int] = mapped_column(primary_key=True)
    name: Mapped[str] = mapped_column(String(100))
    case_id: Mapped[int | None] = mapped_column(ForeignKey(Case.id))
    case: Mapped[Case | None] = relationship(back_populates="boards", lazy="raise")


class Sticker(Base):
    """A sticker on a bookcase, which goes with it."""

    __tablename__ = "kwik_test_again_sticker"

    id: Mapped[int] = mapped_column(primary_key=True)
    text: Mapped[str] = mapped_column(String(100))
    case_id: Mapped[int] = mapped_column(ForeignKey(Case.id))


class Hook(Base):
    """A hook of a bookcase, which finds it by its name."""

    __tablename__ = "kwik_test_again_hook"

    id: Mapped[int] = mapped_column(primary_key=True)
    name: Mapped[str] = mapped_column(String(100))
    case_id: Mapped[int | None] = mapped_column(ForeignKey(Case.id))


class Visit(Base):
    """A visit to a bookcase, of which there are too many for a list."""

    __tablename__ = "kwik_test_again_visit"

    id: Mapped[int] = mapped_column(primary_key=True)
    case_id: Mapped[int | None] = mapped_column(ForeignKey(Case.id))


class Letter(Base):
    """A letter about a bookcase, of which there are too many too."""

    __tablename__ = "kwik_test_again_letter"

    id: Mapped[int] = mapped_column(primary_key=True)
    case_id: Mapped[int | None] = mapped_column(ForeignKey(Case.id))


class Place(Base):
    """A place for a board, with a key of two columns."""

    __tablename__ = "kwik_test_again_place"

    row: Mapped[int] = mapped_column(primary_key=True, autoincrement=False)
    number: Mapped[int] = mapped_column(primary_key=True, autoincrement=False)
    name: Mapped[str] = mapped_column(String(100))
    board_id: Mapped[int | None] = mapped_column(ForeignKey(Board.id))
    board: Mapped[Board | None] = relationship(lazy="raise")


class Tag(Base):
    """A tag, with a UUID as its key."""

    __tablename__ = "kwik_test_again_tag"

    id: Mapped[UUID] = mapped_column(Uuid, primary_key=True)
    name: Mapped[str] = mapped_column(String(100))
    board_id: Mapped[int | None] = mapped_column(ForeignKey(Board.id))
    board: Mapped[Board | None] = relationship(lazy="raise")


class Digest(Base):
    """A file by its digest, whose type makes something else of a number."""

    __tablename__ = "kwik_test_again_digest"

    id: Mapped[bytes] = mapped_column(LargeBinary, primary_key=True)


class Shelfmark:
    """The mark of a volume, which is no text and is stored as one."""

    def __init__(self, text: str) -> None:
        """Keep the text."""
        self.text = text

    def __eq__(self, other: object) -> bool:
        """Compare the texts."""
        return isinstance(other, Shelfmark) and self.text == other.text

    def __hash__(self) -> int:
        """Return the hash of the text."""
        return hash(self.text)


class ShelfmarkType(TypeDecorator[Shelfmark]):
    """A column of shelfmarks, whose type names that of the column."""

    impl = String
    cache_ok = True
    python_type = str

    def process_bind_param(self, value: Shelfmark | None, dialect: object) -> str | None:  # noqa: ARG002
        """Return the text."""
        return value and value.text

    def process_result_value(self, value: str | None, dialect: object) -> Shelfmark | None:  # noqa: ARG002
        """Return the mark."""
        return value and Shelfmark(value)


class Volume(Base):
    """A volume, with its shelfmark as its key."""

    __tablename__ = "kwik_test_again_volume"

    id: Mapped[Shelfmark] = mapped_column(ShelfmarkType, primary_key=True)
    name: Mapped[str] = mapped_column(String(100))


class Word(Base):
    """A word, with a text as its key."""

    __tablename__ = "kwik_test_again_word"

    id: Mapped[str] = mapped_column(String(100), primary_key=True)
    name: Mapped[str] = mapped_column(String(100))


class Plan(Base):
    """A plan, of which the database counts the versions."""

    __tablename__ = "kwik_test_again_plan"

    id: Mapped[int] = mapped_column(primary_key=True)
    name: Mapped[str] = mapped_column(String(100))
    state: Mapped[str] = mapped_column(String(100), default=NEW)
    more: Mapped[str | None] = mapped_column(String(100), deferred=True)
    version: Mapped[int] = mapped_column()
    case_id: Mapped[int | None] = mapped_column(ForeignKey(Case.id))
    case: Mapped[Case | None] = relationship(lazy="raise")

    __mapper_args__: ClassVar = {"version_id_col": version}


class New(BaseModel):
    """What is needed for a row."""

    name: str


class Change(BaseModel):
    """What an update may change."""

    name: str | None = None
    state: str | None = None
    case_id: int | None = None


def crud_of(model: type[Base], *options: ExecutableOption) -> AutoCRUD[Any, Any, Any, Any, Any]:
    """Return an object for the rows of `model` with these `select_options`."""

    class Rows(AutoCRUD[NoUserCtx, model, New, Change, Any]):
        select_options = options

    return Rows()


async def read(operation: str, crud: AutoCRUD[Any, Any, Any, Any, Any], key: object, context: Context) -> Any:  # noqa: ANN401
    """Read the row again, with `get` or with an update that changes nothing."""
    if operation == GET:
        return await crud.get(entity_id=key, context=context)
    return await crud.update(entity_id=key, obj_in=Change(), context=context)


async def write_past(session: KwikAsyncSession, held: Base, **values: object) -> None:
    """Write columns of the row of `held` without the session, as somebody else does."""
    mapper = inspect(held).mapper
    for table in mapper.tables:
        columns = {name: value for name, value in values.items() if name in table.c}
        if columns:
            key = zip(table.primary_key, inspect(held).identity, strict=True)
            await session.execute(update(table).where(*(column == value for column, value in key)).values(columns))


async def in_the_database(session: KwikAsyncSession, held: Base, name: str) -> Any:  # noqa: ANN401
    """Return a column of the row of `held`, whatever the object has."""
    table = inspect(held).mapper.local_table
    return await session.scalar(select(table.c[name]).where(table.c.id == inspect(held).identity[0]))


@pytest.fixture
def context(session: KwikAsyncSession) -> NoUserCtx:
    """Return a context over the test's session, without a user."""
    return Context(session=session, user=None)


@pytest.fixture
async def case(session: KwikAsyncSession) -> Case:
    """Return a bookcase with two boards, a sticker and a hook, as the session holds it with all of them loaded."""
    case = Case(name="A", label=LABEL, boards=[Board(name="top"), Board(name="bottom")])
    case.stickers, case.hooks = [Sticker(text="fragile")], {"left": Hook(name="left")}
    session.add(case)
    await session.flush()
    await session.refresh(case, ["label", "boards", "stickers", "hooks", "state"])
    return case


@pytest.fixture
async def other_case(session: KwikAsyncSession) -> Case:
    """Return another bookcase, without anything in it."""
    other = Case(name="B", boards=[])
    session.add(other)
    await session.flush()
    await session.refresh(other, ["boards"])
    return other


@pytest.fixture
async def listeners(session: KwikAsyncSession) -> AsyncGenerator[Callable[[], int]]:
    """Return how many listeners for statements the session has, which are as many at the end of the test."""

    def count() -> int:
        return len(session.sync_session.dispatch.do_orm_execute)

    before = count()
    yield count
    assert count() == before


class TestOtherRows:
    """Only the row that is read is read again."""

    @BOTH
    @pytest.mark.parametrize("load", [joinedload, selectinload])
    async def test_another_row_keeps_what_it_has_loaded(
        self, session: KwikAsyncSession, context: NoUserCtx, case: Case, operation: str, load: Callable[..., Any]
    ) -> None:
        """The case of a board keeps its boards, and a change of it that nobody has saved."""
        boards = list(case.boards)

        with session.no_autoflush:
            case.name = UNSAVED
            await read(operation, crud_of(Board, load(Board.case)), boards[0].id, context)
            assert case.name == UNSAVED

        assert boards[0].case is case
        assert case.boards == boards
        await session.flush()
        assert await in_the_database(session, case, "name") == UNSAVED

    @BOTH
    async def test_rows_behind_a_cascade_stay_readable(self, context: NoUserCtx, case: Case, operation: str) -> None:
        """The stickers go with the case when it is deleted or refreshed, and not when it is read again."""
        (sticker,) = case.stickers

        await read(operation, crud_of(Case, selectinload(Case.boards)), case.id, context)

        assert sticker.text == "fragile"
        assert "stickers" in inspect(case).unloaded

    async def test_a_creation_leaves_them_alone(self, context: NoUserCtx, case: Case) -> None:
        """The reload of a new row reaches what the options name too."""
        boards = list(case.boards)
        crud = crud_of(Board, joinedload(Board.case))

        made = await crud.create_from_values(values={"name": "middle", "case_id": case.id}, context=context)

        assert made.case is case
        assert case.boards == boards


class ByTheSurname(CRUDUsers[User]):
    """Shows a user only those with their own surname, which it reads before and after the statement."""

    select_options = (selectinload(User.roles),)

    async def _all(self, statement: Select[User], context: MaybeUserCtx) -> list[User]:
        """Run the statement for the rows that the user of the context sees."""
        rows = await super()._all(statement.where(User.surname == context.user.surname), context)
        surname = context.user.surname
        return [row for row in rows if row.surname == surname]


@BOTH
async def test_an_override_of_all_may_read_the_user_who_is_read(
    session: KwikAsyncSession, regular_user: User, operation: str
) -> None:
    """Before its statement, and after it when the row is there."""
    user = await session.get_one(User, regular_user.id)
    context = Context(session=session, user=user)

    if operation == GET:
        found = await ByTheSurname().get(entity_id=user.id, context=context)
    else:
        found = await ByTheSurname().update(entity_id=user.id, obj_in=UserProfileUpdate(name="New"), context=context)

    assert found is user
    assert found.roles == regular_user.roles


async def test_an_override_of_all_cannot_read_the_user_when_no_row_has_come(
    session: KwikAsyncSession, regular_user: User
) -> None:
    """The user has nothing loaded between the statement and its row; after the error everything is there again."""
    user = await session.get_one(User, regular_user.id)
    await write_past(session, user, surname=PAST)

    with pytest.raises(StatementError, match="MissingGreenlet"):
        await ByTheSurname().get(entity_id=user.id, context=Context(session=session, user=user))

    assert user.surname == regular_user.surname


class After(AutoCRUD[NoUserCtx, Case, New, Change, int]):
    """Does something after the statement that has read the case again."""

    select_options = (selectinload(Case.boards),)

    def __init__(self, then: Callable[[], Any]) -> None:
        """Keep what comes after the statement."""
        super().__init__()
        self.then = then

    async def _all(self, statement: Select[Case], context: NoUserCtx) -> list[Case]:
        """Run the statement, and then the rest."""
        rows = await super()._all(statement, context)
        await self.then()
        return rows


@pytest.mark.usefixtures("listeners")
class TestARowThatIsNotFound:
    """Its object has what it had, and the next flush writes what was not saved."""

    # With autoflush a change of a row that is gone is an error of the flush.
    @pytest.mark.parametrize(("why", "autoflush"), [("gone", False), (HIDDEN, False), (HIDDEN, True)])
    async def test_a_row_that_is_not_found_leaves_the_object_as_it_was(
        self, session: KwikAsyncSession, context: NoUserCtx, case: Case, why: str, *, autoflush: bool
    ) -> None:
        """Gone, or hidden by a criteria: a column, a collection and a change that was not saved stay."""
        boards, hooks = list(case.boards), dict(case.hooks)
        if why == HIDDEN:
            await write_past(session, case, state=HIDDEN)
        else:
            for model in (Board, Sticker, Hook):
                await session.execute(delete(model.__table__).where(model.__table__.c.case_id == case.id))
            await session.execute(delete(Case.__table__).where(Case.__table__.c.id == case.id))
        crud = crud_of(Case, selectinload(Case.boards), with_loader_criteria(Case, Case.state != HIDDEN))
        session.sync_session.autoflush = autoflush
        try:
            case.name = UNSAVED
            assert await crud.get(entity_id=case.id, context=context) is None
        finally:
            session.sync_session.autoflush = True

        assert (case.name, case.label, case.state, case.boards, case.hooks) == (UNSAVED, LABEL, NEW, boards, hooks)
        if why == HIDDEN:
            assert session.is_modified(case) is not autoflush
            await session.flush()
            assert await in_the_database(session, case, "name") == UNSAVED
            assert await in_the_database(session, case, "label") == LABEL
        else:
            assert inspect(case).attrs.name.history.deleted == ["A"]
            session.expunge(case)

    @pytest.mark.parametrize("state", [HIDDEN, PAST], ids=["not found", "found"])
    async def test_every_kind_of_unsaved_change_stays(
        self, session: KwikAsyncSession, context: NoUserCtx, case: Case, other_case: Case, state: str
    ) -> None:
        """
        Each one as it was made: nothing is there twice, no validator runs again, and the flush writes it.

        The other values are those of the database, or, if the row is not found, those that the object had.
        """
        top, bottom = case.boards
        spare = Board(name="spare", case=other_case)
        session.add(spare)
        await session.flush()
        crud = crud_of(Case, selectinload(Case.boards), with_loader_criteria(Case, Case.state != HIDDEN))
        boards = crud_of(Board, joinedload(Board.case), with_loader_criteria(Board, Board.name != HIDDEN))
        await write_past(session, case, state=state)
        await write_past(session, bottom, name=state)
        found = (None, None) if state == HIDDEN else (case, bottom)

        with session.no_autoflush:
            case.code = "7"
            case.papers["left"] = NEW
            case.boards.remove(top)
            case.boards.append(spare)
            del case.hooks["left"]
            case.hooks["right"] = Hook(name="right")
            case.visits.add(Visit())
            bottom.case = other_case
            assert await crud.get(entity_id=case.id, context=context) is found[0]
            assert await boards.get(entity_id=bottom.id, context=context) is found[1]

        assert (case.state, bottom.name) == ((NEW, "bottom") if state == HIDDEN else (PAST, PAST))
        assert case.code == f"{PREFIX}7"
        assert case.boards == [spare]
        assert other_case.boards == [bottom]
        assert list(case.hooks) == ["right"]
        await session.flush()
        assert await in_the_database(session, case, "code") == f"{PREFIX}7"
        assert await in_the_database(session, case, "papers") == {"left": NEW}
        stored = {each: await in_the_database(session, each, "case_id") for each in (top, bottom, spare)}
        assert stored == {top: None, bottom: other_case.id, spare: case.id}
        hooks = select(Hook.__table__.c.name).where(Hook.__table__.c.case_id == case.id)
        assert list(await session.scalars(hooks)) == ["right"]
        assert await session.scalar(select(func.count()).where(Visit.__table__.c.case_id == case.id)) == 1

    @pytest.mark.parametrize("error", [LookupError, asyncio.CancelledError])
    async def test_an_error_and_a_cancellation_in_an_override(
        self,
        session: KwikAsyncSession,
        context: NoUserCtx,
        case: Case,
        listeners: Callable[[], int],
        error: type[BaseException],
    ) -> None:
        """The object is as before the call, whatever the statement has read already, and no listener is left."""
        boards, before = list(case.boards), listeners()
        await write_past(session, case, state=PAST)

        async def end() -> None:
            if error is LookupError:
                raise error
            # The next step of the task raises.
            asyncio.current_task().cancel()
            await asyncio.sleep(0)

        with session.no_autoflush:
            case.name = UNSAVED
            with pytest.raises(error):
                await After(end).get(entity_id=case.id, context=context)

        assert listeners() == before
        assert (case.name, case.label, case.state, case.boards) == (UNSAVED, LABEL, NEW, boards)
        await session.flush()
        assert await in_the_database(session, case, "name") == UNSAVED
        assert await in_the_database(session, case, "state") == PAST

    async def test_an_error_that_has_ended_the_transaction(
        self, session: KwikAsyncSession, context: NoUserCtx, case: Case
    ) -> None:
        """A rollback takes the values away, and what the object had may never have been committed: it stays away."""
        await session.commit()
        case.name = UNSAVED
        await session.flush()

        async def roll_back() -> None:
            await session.rollback()
            raise LookupError

        with pytest.raises(LookupError):
            await After(roll_back).get(entity_id=case.id, context=context)

        assert "name" in inspect(case).expired_attributes
        await session.refresh(case)
        assert case.name == "A"

    async def test_a_row_that_the_flush_before_the_read_deletes(
        self, session: KwikAsyncSession, context: NoUserCtx, other_case: Case
    ) -> None:
        """The object is in no session then, and nothing is taken from it."""
        await session.delete(other_case)

        assert await crud_of(Case, selectinload(Case.boards)).get(entity_id=other_case.id, context=context) is None
        assert other_case.name == "B"

    @pytest.mark.parametrize("relationship", ["visits", "letters"])
    async def test_an_object_with_nothing_loaded(
        self, session: KwikAsyncSession, context: NoUserCtx, case: Case, relationship: str
    ) -> None:
        """What was added to a relationship that is never loaded is not taken from it, and is written with its key."""
        case_id = case.id
        await write_past(session, case, state=HIDDEN)
        crud = crud_of(Case, selectinload(Case.boards), with_loader_criteria(Case, Case.state != HIDDEN))
        session.expire(case)
        added = Visit() if relationship == "visits" else Letter()

        with session.no_autoflush:
            getattr(case, relationship).add(added)
            assert await crud.get(entity_id=case_id, context=context) is None

        await session.flush()
        assert await in_the_database(session, added, "case_id") == case_id

    async def test_a_read_in_a_handler_of_a_flush(
        self, session: KwikAsyncSession, context: NoUserCtx, case: Case, other_case: Case
    ) -> None:
        """The session flushes nothing there by itself, and the read does not ask it to."""
        crud, found = crud_of(Case, selectinload(Case.boards)), []

        def handler(*_: object) -> None:
            found.append(await_(crud.get(entity_id=case.id, context=context)))

        event.listen(session.sync_session, "before_flush", handler, once=True)
        other_case.name = "C"
        await session.flush()

        assert found == [case]
        assert await in_the_database(session, other_case, "name") == "C"

    async def test_an_unsaved_change_in_a_handler_of_a_flush(
        self, session: KwikAsyncSession, context: NoUserCtx, case: Case
    ) -> None:
        """It is written by that flush, also when the handler reads the row with options, which load what is missing."""
        crud, (board, *_) = crud_of(Case, undefer(Case.label), selectinload(Case.boards)), case.boards
        session.expire(case, ["label"])

        def handler(*_: object) -> None:
            await_(crud.get(entity_id=case.id, context=context))

        event.listen(session.sync_session, "before_flush", handler, once=True)
        case.name = UNSAVED
        await session.flush()

        assert (case.name, case.label, case.boards[0]) == (UNSAVED, LABEL, board)
        assert await in_the_database(session, case, "name") == UNSAVED

    async def test_a_change_that_only_removes_stays(
        self, session: KwikAsyncSession, context: NoUserCtx, case: Case
    ) -> None:
        """A board that was taken away and not saved stays away, and the flush writes that."""
        top, bottom = case.boards

        with session.no_autoflush:
            case.boards.remove(top)
            assert await crud_of(Case, selectinload(Case.boards)).get(entity_id=case.id, context=context) is case

        assert case.boards == [bottom]
        await session.flush()
        assert await in_the_database(session, top, "case_id") is None

    async def test_the_same_value_again_is_no_change(
        self, session: KwikAsyncSession, context: NoUserCtx, case: Case
    ) -> None:
        """An object with nothing to save is read again whole, and the flush writes nothing over the row."""
        await write_past(session, case, name=PAST, state=PAST)

        with session.no_autoflush:
            case.name = case.name
            case.boards = list(case.boards)
            assert case in session.dirty
            await crud_of(Case, selectinload(Case.boards)).get(entity_id=case.id, context=context)

        assert (case.name, case.state) == (PAST, PAST)
        await session.flush()
        assert await in_the_database(session, case, "name") == PAST

    @pytest.mark.parametrize("name", [UNSAVED, "A"], ids=["a change", "the same value again"])
    async def test_an_unsaved_change_does_not_overwrite_a_newer_version(
        self, session: KwikAsyncSession, context: NoUserCtx, name: str
    ) -> None:
        """The object keeps the version on which the change was made, so the flush refuses it. Only with one."""
        plan = Plan(name="A")
        session.add(plan)
        await session.flush()
        await write_past(session, plan, name=PAST, state=PAST, version=plan.version + 1)

        with session.no_autoflush:
            plan.name = name
            assert await crud_of(Plan, undefer(Plan.more)).get(entity_id=plan.id, context=context) is plan

        assert (plan.name, plan.state) == (UNSAVED if name == UNSAVED else PAST, PAST)
        plan.state = NEW
        with pytest.raises(StaleDataError) if name == UNSAVED else nullcontext():
            await session.flush()

    async def test_an_unsaved_relationship_does_not_overwrite_a_newer_version(
        self, session: KwikAsyncSession, context: NoUserCtx, case: Case
    ) -> None:
        """A many-to-one that was changed alone keeps the version too: the flush writes nothing over the other's."""
        plan = Plan(name="A")
        session.add(plan)
        await session.commit()
        await write_past(session, plan, name=PAST, version=plan.version + 1)
        await session.commit()

        with session.no_autoflush:
            plan.case = case
            assert await crud_of(Plan, undefer(Plan.more)).get(entity_id=plan.id, context=context) is plan

        with pytest.raises(StaleDataError):
            await session.flush()
        await session.rollback()
        assert await in_the_database(session, plan, "name") == PAST
        assert await in_the_database(session, plan, "case_id") is None

    async def test_a_read_inside_of_a_read(self, context: NoUserCtx, case: Case) -> None:
        """An override may read the same row again, before or after the statement, also one that it does not find."""
        boards = list(case.boards)
        hiding = crud_of(Case, with_loader_criteria(Case, Case.state == HIDDEN))
        showing = crud_of(Case, selectinload(Case.boards))

        class Nested(After):
            async def _all(self, statement: Select[Case], context: NoUserCtx) -> list[Case]:
                await self.then()
                return await super()._all(statement, context)

        async def read_both() -> None:
            assert await hiding.get(entity_id=case.id, context=context) is None
            assert await showing.get(entity_id=case.id, context=context) is case

        assert await Nested(read_both).get(entity_id=case.id, context=context) is case
        assert (case.name, case.boards) == ("A", boards)

    async def test_an_update_that_moves_the_row_out_of_sight_raises(
        self, session: KwikAsyncSession, context: NoUserCtx, case: Case
    ) -> None:
        """The update is written, and there is nothing to return; the object can be read."""
        crud = crud_of(Case, selectinload(Case.boards), with_loader_criteria(Case, Case.state != HIDDEN))

        with pytest.raises(NoResultFound):
            await crud.update(entity_id=case.id, obj_in=Change(state=HIDDEN), context=context)

        assert (case.name, case.state) == ("A", HIDDEN)
        assert await in_the_database(session, case, "state") == HIDDEN


class TestTheRowItself:
    """It has the values of the database, whatever the session knew."""

    @BOTH
    async def test_the_row_itself_has_the_values_of_the_database(
        self, session: KwikAsyncSession, context: NoUserCtx, case: Case, other_case: Case, operation: str
    ) -> None:
        """A column and a deferred one that were written past the session, and a board that was moved."""
        (top, _) = case.boards
        await session.refresh(top, ["case"])
        await write_past(session, case, name=PAST, label=PAST)
        await write_past(session, top, case_id=other_case.id)

        await read(operation, crud_of(Case, undefer(Case.label), selectinload(Case.boards)), case.id, context)
        await read(operation, crud_of(Board, selectinload(Board.case)), top.id, context)

        assert (case.name, case.label) == (PAST, PAST)
        assert top not in case.boards
        assert top.case is other_case

    async def test_an_unsaved_change_is_saved_first(
        self, session: KwikAsyncSession, context: NoUserCtx, case: Case
    ) -> None:
        """Where the session flushes by itself, the change does not keep the other values from being read again."""
        await write_past(session, case, state=PAST)
        case.name = UNSAVED

        assert await crud_of(Case, selectinload(Case.boards)).get(entity_id=case.id, context=context) is case

        assert (case.name, case.state) == (UNSAVED, PAST)
        assert await in_the_database(session, case, "name") == UNSAVED

    async def test_what_the_options_do_not_name_is_unloaded(self, context: NoUserCtx, case: Case) -> None:
        """A relationship and a deferred column that were loaded are not left as they were."""
        await crud_of(Case, selectinload(Case.boards)).get(entity_id=case.id, context=context)

        assert {"label", "stickers", "hooks"} <= inspect(case).unloaded

    async def test_what_the_database_fills(self, context: NoUserCtx) -> None:
        """A new row has it, with and without options."""
        for options in ((), (undefer(Case.label),)):
            made = await crud_of(Case, *options).create(obj_in=New(name="C"), context=context)
            assert made.state == NEW

    @BOTH
    @pytest.mark.parametrize("key", [(ROW, NUMBER), [ROW, NUMBER], {"number": NUMBER, "row": ROW}, ("3", "4")])
    async def test_a_key_of_two_columns(
        self, session: KwikAsyncSession, context: NoUserCtx, operation: str, key: object
    ) -> None:
        """In each way in which SQLAlchemy takes one."""
        place = Place(row=ROW, number=NUMBER, name="A")
        session.add(place)
        await session.flush()
        await write_past(session, place, name=PAST)

        assert await read(operation, crud_of(Place, joinedload(Place.board)), key, context) is place
        assert place.name == PAST

    @BOTH
    async def test_a_key_as_a_text(
        self, session: KwikAsyncSession, context: NoUserCtx, case: Case, operation: str
    ) -> None:
        """A number and a UUID, as they come from a path."""
        tag = Tag(id=uuid4(), name="A")
        session.add(tag)
        await session.flush()
        await write_past(session, tag, name=PAST)
        await write_past(session, case, name=PAST)

        assert await read(operation, crud_of(Case, selectinload(Case.boards)), str(case.id), context) is case
        assert await read(operation, crud_of(Tag, joinedload(Tag.board)), str(tag.id), context) is tag
        assert (case.name, tag.name) == (PAST, PAST)

    @BOTH
    async def test_a_key_whose_type_says_it_is_a_text(
        self, session: KwikAsyncSession, context: NoUserCtx, operation: str
    ) -> None:
        """The type of a column may name another class than that of its values: the key counts as the object has it."""
        mark = Shelfmark("A 7")
        volume = Volume(id=mark, name="A")
        session.add(volume)
        await session.flush()
        await session.execute(update(Volume.__table__).values(name=PAST))
        # An update without options reads the row once, after it has written.
        options = (load_only(Volume.name),) if operation == GET else ()

        assert await read(operation, crud_of(Volume, *options), mark, context) is volume
        assert volume.name == PAST

    @BOTH
    async def test_a_subclass_with_a_table_of_its_own(
        self, session: KwikAsyncSession, context: NoUserCtx, operation: str
    ) -> None:
        """Both tables are read again; the class for the other bookcases reads the columns that it knows."""
        glass = GlassCase(name="G", lock=LOCK)
        session.add(glass)
        await session.flush()
        await write_past(session, glass, name=PAST, lock=PAST)

        assert await read(operation, crud_of(GlassCase, selectinload(GlassCase.boards)), glass.id, context) is glass
        assert (glass.name, glass.lock) == (PAST, PAST)
        await write_past(session, glass, name="G")
        assert await read(operation, crud_of(Case, selectinload(Case.boards)), glass.id, context) is glass
        assert glass.name == "G"

    async def test_the_object_of_another_session_is_read_in_this_one(
        self, session: KwikAsyncSession, admin_context: UserCtx, role_factory: RoleFactory
    ) -> None:
        """A role that came from elsewhere has a counterpart here, which is the one that is read again."""
        role = await role_factory(name="readers", permissions=["shelf:read"])
        (permission,) = role.permissions
        session.expunge(role)
        here = await session.get_one(type(role), role.id)
        await write_past(session, here, name=PAST)

        returned = await crud_roles.remove_permission(role=role, permission=permission, context=admin_context)

        assert returned is here
        assert (here.name, role.name) == (PAST, "readers")


class TestTheObjectForAKey:
    """`held_object` finds what the session holds, and has no error for what is no key."""

    async def test_a_value_of_another_type(self, session: KwikAsyncSession, case: Case) -> None:
        """A text is read as the type of the column, and a number as a text where the column has texts."""
        tag, word = Tag(id=uuid4(), name="A"), Word(id="7", name="seven")
        session.add_all([tag, word])
        await session.flush()

        assert held_object(session, Case, (case.id,)) is case
        assert held_object(session, Case, (str(case.id),)) is case
        assert held_object(session, Tag, (str(tag.id),)) is tag
        assert held_object(session, Word, (7,)) is word

    @pytest.mark.parametrize("model", [Case, Tag, Digest])
    @pytest.mark.parametrize("key", ["", "seven", "inf", "\0", "9" * 5_000, None, 2**70, 7.5, float("inf"), [7], {}])
    async def test_what_is_no_key(self, session: KwikAsyncSession, model: type[Base], key: object) -> None:
        """It gives no error, and not the row of the class that the session holds."""
        held = [Case(id=7, name="A"), Tag(id=UUID(int=7), name="A"), Digest(id=b"7")]
        session.add_all(held)
        await session.flush()

        assert any(isinstance(each, model) and each in session for each in held)
        assert held_object(session, model, (key,)) is None

    async def test_an_object_of_another_class(self, session: KwikAsyncSession, case: Case) -> None:
        """The key of a bookcase without doors is none of one that has them."""
        assert held_object(session, GlassCase, (case.id,)) is None
