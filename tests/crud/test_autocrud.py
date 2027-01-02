"""
Tests for `AutoCRUD`: coroutine operations with explicit reload semantics.

Without `select_options`, `get` answers from the identity map. With them, `get` reloads the object with the options,
even when the session already holds it. `create` and `update` flush, then reload what they return with the options,
so database-generated and undeferred columns are loaded. What this does to other objects of the session is in
`test_reading_a_row_again`.
"""

from typing import TYPE_CHECKING, Any, ClassVar

import pytest
from pydantic import BaseModel
from sqlalchemy import BigInteger, Integer, Numeric, SmallInteger, inspect, select, update
from sqlalchemy.orm import joinedload, raiseload, selectinload, undefer

from kwik.crud import ALL_FIELDS, AutoCRUD, Context, NoUserCtx
from kwik.crud._query import is_out_of_range
from kwik.exceptions import BadRequestError, DuplicatedEntityError, EntityNotFoundError
from kwik.models import Base
from kwik.schemas import UserProfileUpdate, UserRegistration
from kwik.testing.query_counting import captured_statements
from tests.app_models import User
from tests.crud.models_for_tests import DEFAULT_NOTES, Book, Child, Parent, Seat, Shelf

if TYPE_CHECKING:
    from collections.abc import Callable, Sequence

    from sqlalchemy import Select
    from sqlalchemy.sql.base import ExecutableOption
    from sqlalchemy.types import TypeEngine

    from kwik.database import KwikAsyncSession

PARENT_NAME = "parent"
NEW_NAME = "renamed"
PENDING_NAME = "pending"
NEW_NOTES = "new notes"
CHILD_NAMES = ["first", "second"]
PARENT_COUNT = 3
NO_LIST = "UnlistedParentCRUD has no list_allowed_fields"
NO_STATEMENTS = 0
# `get_multi` counts the matching rows, then reads the page.
PAGE_STATEMENTS = 2
# `update` with options of a held object: the UPDATE, the reload and its selectin.
UPDATE_WITH_OPTIONS_STATEMENTS = 3
EMPTY_LIMIT = 0
LARGEST_SMALLINT = 2**15 - 1
LARGEST_INTEGER = 2**31 - 1
LARGEST_BIGINT = 2**63 - 1
# The two statements of `get_multi`, as kwik 2.6 sends them.
COUNT_OF_2_6 = (
    "SELECT count(*) AS count_1 \n"
    "FROM (SELECT kwik_test_parent.id AS id, kwik_test_parent.name AS name, kwik_test_parent.notes AS notes, "
    "kwik_test_parent.creation_time AS creation_time, "
    "kwik_test_parent.last_modification_time AS last_modification_time \n"
    "FROM kwik_test_parent{where}) AS anon_1"
)
PAGE_OF_2_6 = (
    "SELECT kwik_test_parent.id, kwik_test_parent.name, {notes}kwik_test_parent.creation_time, "
    "kwik_test_parent.last_modification_time \n"
    "FROM kwik_test_parent{where} ORDER BY {order}kwik_test_parent.id ASC \n"
    " LIMIT %(param_1)s::INTEGER OFFSET %(param_2)s::INTEGER"
)


class ParentCreate(BaseModel):
    """Data to create a parent."""

    name: str


class ParentUpdate(BaseModel):
    """Data to update a parent."""

    name: str | None = None


class ParentCRUD(AutoCRUD[NoUserCtx, Parent, ParentCreate, ParentUpdate, int]):
    """CRUD for parents, without loader options."""

    list_allowed_fields: ClassVar[set[str]] = {"id", "name"}


class UnlistedParentCRUD(AutoCRUD[NoUserCtx, Parent, ParentCreate, ParentUpdate, int]):
    """CRUD for parents that says nothing about the fields for lists."""


class AnyFieldCRUD[Ctx: Context, Model: Base, Create: BaseModel, Update: BaseModel, Pk](
    AutoCRUD[Ctx, Model, Create, Update, Pk]
):
    """The base class of an application that allows every field."""

    list_allowed_fields = ALL_FIELDS


class AccountCRUD(AnyFieldCRUD[NoUserCtx, User, UserRegistration, UserProfileUpdate, int]):
    """CRUD for users, whose table has a column with a secret."""


class LoadedParentCRUD(AutoCRUD[NoUserCtx, Parent, ParentCreate, ParentUpdate, int]):
    """CRUD for parents that loads their notes and children."""

    select_options: ClassVar[tuple[ExecutableOption, ...]] = (undefer(Parent.notes), selectinload(Parent.children))


class ListedLoadedParentCRUD(LoadedParentCRUD):
    """The same, with fields that lists can be filtered and sorted by."""

    list_allowed_fields: ClassVar[set[str]] = {"name"}


class JoinedParentCRUD(AutoCRUD[NoUserCtx, Parent, ParentCreate, ParentUpdate, int]):
    """CRUD for parents that loads their children with a join."""

    select_options: ClassVar[tuple[ExecutableOption, ...]] = (joinedload(Parent.children),)


class ScopedParentCRUD(AutoCRUD[NoUserCtx, Parent, ParentCreate, ParentUpdate, int]):
    """CRUD for parents that scopes its rows by overriding `get_if_exist`: only parents named `PARENT_NAME` exist."""

    async def get_if_exist(
        self, *, entity_id: int, context: NoUserCtx, options: Sequence[ExecutableOption] | None = None
    ) -> Parent:
        """Return the parent with `entity_id` when it is in scope, else raise as for an unknown id."""
        parent = await super().get_if_exist(entity_id=entity_id, context=context, options=options)
        if parent.name != PARENT_NAME:
            raise self.not_found_error(entity_id)
        return parent


class NotesUpdate(BaseModel):
    """Data to update a parent's notes, a column the CRUD class leaves deferred."""

    notes: str | None = None


class NotesParentCRUD(AutoCRUD[NoUserCtx, Parent, ParentCreate, NotesUpdate, int]):
    """CRUD for parents whose update data names the deferred `notes`, which it does not undefer."""


class ShelfCreate(BaseModel):
    """Data to create a shelf."""

    name: str


class ShelfUpdate(BaseModel):
    """Data to update a shelf."""

    name: str | None = None


class ShelfCRUD(AutoCRUD[NoUserCtx, Shelf, ShelfCreate, ShelfUpdate, int]):
    """CRUD for shelves, without loader options: the mapping joins their books."""


class NumberedParentCRUD(AutoCRUD[NoUserCtx, Parent, ParentCreate, ParentUpdate, int]):
    """CRUD for parents that are read by a number that is their name, and not by their key."""

    async def _get(
        self,
        entity_id: int,
        context: NoUserCtx,
        options: Sequence[ExecutableOption] | None = None,  # noqa: ARG002
    ) -> Parent | None:
        """Read the parent whose name is the number."""
        return await context.session.scalar(select(Parent).where(Parent.name == str(entity_id)))


class SeatCRUD(AutoCRUD[NoUserCtx, Seat, ShelfCreate, ShelfUpdate, tuple[int, int]]):
    """CRUD for seats, whose key has two columns."""


@pytest.fixture
def context(session: KwikAsyncSession) -> NoUserCtx:
    """Return a context over the test's session, without a user."""
    return Context(session=session, user=None)


async def _parent_with_children(session: KwikAsyncSession) -> Parent:
    """Add a parent with two children, flush, and empty the session, so nothing about them is held."""
    parent = await _flushed_parent(session)
    session.add_all(Child(name=name, parent_id=parent.id) for name in CHILD_NAMES)
    await session.flush()
    session.expunge_all()
    return parent


async def _flushed_parent(session: KwikAsyncSession, name: str = PARENT_NAME) -> Parent:
    """Add a parent and flush it."""
    parent = Parent(name=name)
    session.add(parent)
    await session.flush()
    return parent


async def test_get_without_options_answers_from_the_identity_map(
    context: NoUserCtx, count_statements: Callable[[], int]
) -> None:
    """`get` returns the object the session holds, without a statement."""
    parent = await _flushed_parent(context.session)
    before = count_statements()

    assert await ParentCRUD().get(entity_id=parent.id, context=context) is parent
    assert count_statements() - before == NO_STATEMENTS


async def test_get_without_options_returns_none_for_an_unknown_id(context: NoUserCtx) -> None:
    """`get` returns None when no row has the id."""
    parent = await _flushed_parent(context.session)

    assert await ParentCRUD().get(entity_id=parent.id + 1, context=context) is None
    assert await LoadedParentCRUD().get(entity_id=parent.id + 1, context=context) is None


async def test_get_with_options_applies_them_to_a_held_object(context: NoUserCtx) -> None:
    """
    `get` with `select_options` reloads an object the session holds.

    The options load what they name, and the attributes that are loaded already are read again: a name changed in the
    database behind the session's back is there.
    """
    parent = await _parent_with_children(context.session)
    held = (await context.session.scalars(select(Parent).where(Parent.id == parent.id))).one()
    assert {"notes", "children"} <= inspect(held).unloaded
    await context.session.execute(update(Parent.__table__).where(Parent.id == parent.id).values(name=NEW_NAME))

    loaded = await LoadedParentCRUD().get(entity_id=parent.id, context=context)

    assert loaded is held
    assert not {"notes", "children", "creation_time"} & inspect(loaded).unloaded
    assert loaded.name == NEW_NAME
    assert loaded.notes == DEFAULT_NOTES
    assert sorted(child.name for child in loaded.children) == CHILD_NAMES


async def test_get_with_options_keeps_a_pending_change_under_autoflush(context: NoUserCtx) -> None:
    """With autoflush on, a pending change on a held object is flushed before the reload, so it survives."""
    parent = await _flushed_parent(context.session)
    parent.name = PENDING_NAME

    loaded = await LoadedParentCRUD().get(entity_id=parent.id, context=context)

    assert loaded is parent
    assert loaded.name == PENDING_NAME


async def test_get_with_options_keeps_a_pending_change_without_autoflush(context: NoUserCtx) -> None:
    """Inside `no_autoflush`, a held object with a pending change is not read again, and the next flush writes it."""
    parent = await _flushed_parent(context.session)
    parent.name = PENDING_NAME

    with context.session.no_autoflush:
        loaded = await LoadedParentCRUD().get(entity_id=parent.id, context=context)

    assert loaded is parent
    assert loaded.name == PENDING_NAME
    await context.session.flush()
    await context.session.refresh(parent)
    assert parent.name == PENDING_NAME


async def test_get_accepts_the_id_as_a_string_like_session_get(context: NoUserCtx) -> None:
    """An integer key given as a string finds the row on both paths, as `AsyncSession.get` does."""
    parent = await _flushed_parent(context.session)

    assert await ParentCRUD().get(entity_id=str(parent.id), context=context) is parent
    assert await LoadedParentCRUD().get(entity_id=str(parent.id), context=context) is parent


async def test_get_if_exist_raises_for_an_unknown_id(context: NoUserCtx) -> None:
    """`get_if_exist` raises `EntityNotFoundError` naming the table and the id."""
    parent = await _flushed_parent(context.session)
    missing = parent.id + 1

    with pytest.raises(EntityNotFoundError) as raised:
        await ParentCRUD().get_if_exist(entity_id=missing, context=context)
    assert raised.value.detail == f"Entity [{Parent.__tablename__}] with id={missing} does not exist"


async def test_create_returns_undeferred_and_server_default_columns(context: NoUserCtx) -> None:
    """`create` returns the object with its server defaults and the columns and relationships the options load."""
    created = await LoadedParentCRUD().create(obj_in=ParentCreate(name=PARENT_NAME), context=context)

    assert not {"notes", "children", "creation_time"} & inspect(created).unloaded
    assert created.name == PARENT_NAME
    assert created.notes == DEFAULT_NOTES
    assert created.creation_time is not None
    assert created.children == []


async def test_create_without_options_loads_the_server_defaults(context: NoUserCtx) -> None:
    """`create` without options still reloads the row: the server-generated timestamp is loaded, the deferred not."""
    created = await ParentCRUD().create(obj_in=ParentCreate(name=PARENT_NAME), context=context)

    assert "creation_time" not in inspect(created).unloaded
    assert created.creation_time is not None
    assert "notes" in inspect(created).unloaded


async def test_update_returns_last_modification_time(context: NoUserCtx) -> None:
    """`update` returns the object with `last_modification_time` and the columns the options load."""
    crud = LoadedParentCRUD()
    created = await crud.create(obj_in=ParentCreate(name=PARENT_NAME), context=context)
    assert created.last_modification_time is None

    updated = await crud.update(entity_id=created.id, obj_in=ParentUpdate(name=NEW_NAME), context=context)

    assert updated is created
    assert not {"notes", "children", "creation_time", "last_modification_time"} & inspect(updated).unloaded
    assert updated.name == NEW_NAME
    assert updated.last_modification_time is not None
    assert updated.notes == DEFAULT_NOTES


async def test_update_raises_for_an_unknown_id(context: NoUserCtx) -> None:
    """`update` raises the `EntityNotFoundError` of `get_if_exist` when no row has the id."""
    parent = await _flushed_parent(context.session)
    missing = parent.id + 1

    with pytest.raises(EntityNotFoundError) as raised:
        await LoadedParentCRUD().update(entity_id=missing, obj_in=ParentUpdate(name=NEW_NAME), context=context)
    assert raised.value.detail == f"Entity [{Parent.__tablename__}] with id={missing} does not exist"


async def test_update_leaves_unset_fields_alone(context: NoUserCtx) -> None:
    """`update` writes only the fields the update data sets."""
    crud = ParentCRUD()
    created = await crud.create(obj_in=ParentCreate(name=PARENT_NAME), context=context)

    updated = await crud.update(entity_id=created.id, obj_in=ParentUpdate(), context=context)

    assert updated.name == PARENT_NAME


async def test_delete_removes_the_row_and_returns_the_object(context: NoUserCtx) -> None:
    """`delete` deletes the row and returns the deleted object."""
    crud = ParentCRUD()
    created = await crud.create(obj_in=ParentCreate(name=PARENT_NAME), context=context)
    parent_id = created.id

    assert await crud.delete(entity_id=parent_id, context=context) is created
    assert await crud.get(entity_id=parent_id, context=context) is None


async def test_create_if_not_exist_returns_the_existing_row(context: NoUserCtx) -> None:
    """`create_if_not_exist` returns the row the filters match, creates one otherwise, or raises when asked to."""
    crud = ParentCRUD()
    filters = {"name": PARENT_NAME}
    created = await crud.create_if_not_exist(obj_in=ParentCreate(name=PARENT_NAME), context=context, filters=filters)
    assert created.creation_time is not None

    again = await crud.create_if_not_exist(obj_in=ParentCreate(name=PARENT_NAME), context=context, filters=filters)
    assert again is created

    with pytest.raises(DuplicatedEntityError):
        await crud.create_if_not_exist(
            obj_in=ParentCreate(name=PARENT_NAME), context=context, filters=filters, raise_on_error=True
        )


async def test_create_if_not_exist_loads_the_options_on_a_found_row(context: NoUserCtx) -> None:
    """A row `create_if_not_exist` finds comes back with what `select_options` loads, like a created one."""
    await _parent_with_children(context.session)

    found = await LoadedParentCRUD().create_if_not_exist(
        obj_in=ParentCreate(name=PARENT_NAME), context=context, filters={"name": PARENT_NAME}
    )

    assert found.notes == DEFAULT_NOTES
    assert sorted(child.name for child in found.children) == CHILD_NAMES


async def test_update_sets_a_column_the_options_leave_deferred(context: NoUserCtx) -> None:
    """`update` writes a field whose column is deferred and unloaded, without loading it first."""
    crud = NotesParentCRUD()
    created = await crud.create(obj_in=ParentCreate(name=PARENT_NAME), context=context)
    assert "notes" in inspect(created).unloaded

    await crud.update(entity_id=created.id, obj_in=NotesUpdate(notes=NEW_NOTES), context=context)

    assert await context.session.scalar(select(Parent.notes).where(Parent.id == created.id)) == NEW_NOTES


async def test_update_with_options_loads_after_the_write(
    context: NoUserCtx, count_statements: Callable[[], int]
) -> None:
    """`update` takes a held object as it is, updates it, and reloads it with the options."""
    crud = LoadedParentCRUD()
    created = await crud.create(obj_in=ParentCreate(name=PARENT_NAME), context=context)
    before = count_statements()

    await crud.update(entity_id=created.id, obj_in=ParentUpdate(name=NEW_NAME), context=context)

    assert count_statements() - before == UPDATE_WITH_OPTIONS_STATEMENTS


async def test_update_goes_through_an_overriding_get_if_exist(context: NoUserCtx) -> None:
    """A subclass that scopes its rows by overriding `get_if_exist` scopes `update` too, as it scopes `delete`."""
    crud = ScopedParentCRUD()
    in_scope = await _flushed_parent(context.session)
    out_of_scope = await _flushed_parent(context.session, name=PENDING_NAME)

    updated = await crud.update(entity_id=in_scope.id, obj_in=ParentUpdate(name=NEW_NAME), context=context)
    assert updated.name == NEW_NAME

    with pytest.raises(EntityNotFoundError):
        await crud.update(entity_id=out_of_scope.id, obj_in=ParentUpdate(name=NEW_NAME), context=context)
    assert await context.session.scalar(select(Parent.name).where(Parent.id == out_of_scope.id)) == PENDING_NAME


async def test_joined_collection_options_work_on_every_path(context: NoUserCtx) -> None:
    """A `joinedload` of a collection in `select_options` leaves every read and write path working."""
    parent = await _parent_with_children(context.session)
    crud = JoinedParentCRUD()

    fetched = await crud.get_if_exist(entity_id=parent.id, context=context)
    assert sorted(child.name for child in fetched.children) == CHILD_NAMES
    updated = await crud.update(entity_id=parent.id, obj_in=ParentUpdate(name=NEW_NAME), context=context)
    assert len(updated.children) == len(CHILD_NAMES)
    created = await crud.create(obj_in=ParentCreate(name=PARENT_NAME), context=context)
    assert created.children == []
    found = await crud.create_if_not_exist(
        obj_in=ParentCreate(name=NEW_NAME), context=context, filters={"name": NEW_NAME}
    )
    assert found is updated
    total, page = await crud.get_multi(context=context)
    assert total == len(page)
    assert [len(item.children) for item in page] == [len(CHILD_NAMES), 0]


async def test_a_mapping_that_joins_a_collection_works_on_every_path(context: NoUserCtx) -> None:
    """A collection the mapping loads with `lazy="joined"` leaves every path working without options."""
    crud = ShelfCRUD()
    shelf = await crud.create(obj_in=ShelfCreate(name=PARENT_NAME), context=context)
    context.session.add_all(Book(title=title, shelf_id=shelf.id) for title in CHILD_NAMES)
    await context.session.flush()
    context.session.expunge_all()

    updated = await crud.update(entity_id=shelf.id, obj_in=ShelfUpdate(name=NEW_NAME), context=context)
    assert sorted(book.title for book in updated.books) == CHILD_NAMES
    total, page = await crud.get_multi(context=context)
    assert (total, page) == (1, [updated])


async def test_get_multi_runs_two_statements(context: NoUserCtx, count_statements: Callable[[], int]) -> None:
    """`get_multi` counts the rows and reads the page, in primary key order: two statements."""
    parents = [await _flushed_parent(context.session, f"{PARENT_NAME}-{index}") for index in range(PARENT_COUNT)]
    before = count_statements()

    total, page = await ParentCRUD().get_multi(context=context)

    assert count_statements() - before == PAGE_STATEMENTS
    assert total == PARENT_COUNT
    assert page == parents


@pytest.mark.parametrize(
    ("query", "added"),
    [
        ({}, {"where": "", "order": ""}),
        ({"name": PARENT_NAME}, {"where": " \nWHERE kwik_test_parent.name = %(name_1)s::VARCHAR", "order": ""}),
        ({"sort": [("name", "desc")]}, {"where": "", "order": "kwik_test_parent.name DESC, "}),
    ],
    ids=["all", "filter", "sort"],
)
@pytest.mark.parametrize(
    ("crud", "notes"),
    [(ParentCRUD(), ""), (ListedLoadedParentCRUD(), "kwik_test_parent.notes, ")],
    ids=["no options", "options"],
)
async def test_get_multi_sends_the_statements_of_2_6(
    context: NoUserCtx, crud: AutoCRUD, notes: str, query: dict[str, Any], added: dict[str, str]
) -> None:
    """What lists can do since then changes nothing for a class that uses none of it."""
    with captured_statements(context.session) as sent:
        await crud.get_multi(context=context, **query)

    assert sent == [COUNT_OF_2_6.format(**added), PAGE_OF_2_6.format(notes=notes, **added)]


async def test_get_multi_applies_the_options(context: NoUserCtx) -> None:
    """`get_multi` loads what `select_options` names on every row of the page."""
    await _flushed_parent(context.session)
    context.session.expunge_all()

    _, page = await LoadedParentCRUD().get_multi(context=context)

    assert [(parent.notes, parent.children) for parent in page] == [(DEFAULT_NOTES, [])]


@pytest.mark.parametrize(("skip", "limit"), [(0, EMPTY_LIMIT), (PARENT_COUNT, PARENT_COUNT)])
async def test_get_multi_empty_page(
    context: NoUserCtx, count_statements: Callable[[], int], skip: int, limit: int
) -> None:
    """A zero limit or a skip past the total gives the total and an empty page, still in two statements."""
    for index in range(PARENT_COUNT):
        await _flushed_parent(context.session, f"{PARENT_NAME}-{index}")
    before = count_statements()

    assert await ParentCRUD().get_multi(skip=skip, limit=limit, context=context) == (PARENT_COUNT, [])
    assert count_statements() - before == PAGE_STATEMENTS


async def test_get_multi_filters_and_sorts(context: NoUserCtx) -> None:
    """`get_multi` coerces filter values to the column type and applies the requested order."""
    first = await _flushed_parent(context.session, f"{PARENT_NAME}-a")
    second = await _flushed_parent(context.session, f"{PARENT_NAME}-b")
    crud = ParentCRUD()

    total, page = await crud.get_multi(context=context, id=str(first.id))
    assert page == [first]
    assert total == len(page)

    total, page = await crud.get_multi(sort=[("name", "desc")], context=context)
    assert page == [second, first]
    assert total == len(page)


@pytest.mark.parametrize(
    ("crud", "column", "warnings"),
    [(ParentCRUD(), "notes", 0), (UnlistedParentCRUD(), "id", 1), (AccountCRUD(), "hashed_password", 0)],
    ids=["listed", "unlisted", "all"],
)
async def test_get_multi_refuses_a_field_that_is_not_allowed(
    context: NoUserCtx, crud: AutoCRUD, column: str, warnings: int, loguru_messages: list[str]
) -> None:
    """The client reads the same for a column as for a name that is none; the log says when a class allows no field."""
    for name in (column, "unknown"):
        for use, query in (("filter", {name: "value"}), ("sort", {"sort": [(name, "asc")]})):
            loguru_messages.clear()
            with pytest.raises(BadRequestError) as refused:
                await crud.get_multi(context=context, **query)

            assert str(refused.value) == refused.value.detail == f"Invalid {use} field '{name}'"
            assert len(loguru_messages) == warnings
            assert all("WARNING" in line and NO_LIST in line for line in loguru_messages)


async def test_all_fields_allows_every_column_that_does_not_look_secret(context: NoUserCtx, regular_user: User) -> None:
    """A common base class can set it for all the classes of an application."""
    crud = AccountCRUD()

    total, page = await crud.get_multi(context=context, sort=[("surname", "asc")], email=regular_user.email)

    assert total == len(page)
    assert [user.id for user in page] == [regular_user.id]


@pytest.mark.parametrize(("field", "value"), [("name", "a\0"), ("name", "\0"), ("id", "1\0")])
async def test_get_multi_refuses_a_value_that_no_text_can_have(context: NoUserCtx, field: str, value: str) -> None:
    """PostgreSQL has no text with a NUL, and an error for a statement with one."""
    with pytest.raises(BadRequestError, match="Invalid filter value"):
        await ParentCRUD().get_multi(context=context, **{field: value})


async def test_get_multi_refuses_a_value_of_another_type(context: NoUserCtx) -> None:
    """A filter value that cannot be read as the type of the column raises `ValueError`."""
    crud = ParentCRUD()

    with pytest.raises(ValueError, match=r"^Invalid filter value 'x': expected int$"):
        await crud.get_multi(context=context, id="x")


@pytest.mark.parametrize("crud", [ParentCRUD(), LoadedParentCRUD()], ids=["without options", "with options"])
@pytest.mark.parametrize("entity_id", [LARGEST_INTEGER + 1, -LARGEST_INTEGER - 2])
async def test_an_id_that_the_column_cannot_hold_has_no_row(
    context: NoUserCtx, crud: AutoCRUD, entity_id: int, count_statements: Callable[[], int]
) -> None:
    """PostgreSQL would refuse the statement, and with it the transaction, so there is none."""
    assert await crud.get(entity_id=entity_id, context=context) is None
    with pytest.raises(EntityNotFoundError):
        await crud.get_if_exist(entity_id=entity_id, context=context)
    with pytest.raises(EntityNotFoundError):
        await crud.update(entity_id=entity_id, obj_in=ParentUpdate(name=NEW_NAME), context=context)
    with pytest.raises(EntityNotFoundError):
        await crud.delete(entity_id=entity_id, context=context)

    assert count_statements() == NO_STATEMENTS


@pytest.mark.parametrize("entity_id", [LARGEST_INTEGER, -LARGEST_INTEGER - 1])
async def test_the_ends_of_the_range_are_looked_up(
    context: NoUserCtx, entity_id: int, count_statements: Callable[[], int]
) -> None:
    """The column can hold them."""
    assert await ParentCRUD().get(entity_id=entity_id, context=context) is None

    assert count_statements() > NO_STATEMENTS


async def test_a_class_that_reads_in_another_way_has_ids_of_its_own(
    session: KwikAsyncSession, context: NoUserCtx
) -> None:
    """The range of the key says nothing about a number that is not compared with it."""
    crud = NumberedParentCRUD()
    number = LARGEST_INTEGER + 1
    parent = await _flushed_parent(session, str(number))

    assert await crud.get(entity_id=number, context=context) is parent
    assert await crud.get_if_exist(entity_id=number, context=context) is parent
    assert await crud.delete(entity_id=number, context=context) is parent


@pytest.mark.parametrize(
    "entity_id",
    [
        [LARGEST_INTEGER, LARGEST_SMALLINT + 1],
        {"row": LARGEST_INTEGER, "number": LARGEST_SMALLINT + 1},
        {"number": LARGEST_SMALLINT, "row": LARGEST_INTEGER + 1},
    ],
)
async def test_a_composite_key_as_the_session_takes_it(
    context: NoUserCtx, entity_id: list[int] | dict[str, int], count_statements: Callable[[], int]
) -> None:
    """`AsyncSession.get` takes a list too, and a dict by the names of the attributes."""
    assert await SeatCRUD().get(entity_id=entity_id, context=context) is None

    assert count_statements() == NO_STATEMENTS


async def test_one_part_of_a_composite_key_out_of_range(session: KwikAsyncSession, context: NoUserCtx) -> None:
    """Each part has the range of its own column."""
    crud = SeatCRUD()
    session.add(Seat(row=LARGEST_SMALLINT + 1, number=LARGEST_SMALLINT))
    await session.flush()

    assert await crud.get(entity_id=(LARGEST_SMALLINT + 1, LARGEST_SMALLINT), context=context) is not None
    assert await crud.get(entity_id=(LARGEST_SMALLINT + 1, LARGEST_SMALLINT + 1), context=context) is None
    assert await crud.get(entity_id=(LARGEST_INTEGER + 1, LARGEST_SMALLINT), context=context) is None


@pytest.mark.parametrize("value", [LARGEST_INTEGER + 1, str(LARGEST_INTEGER + 1), str(-LARGEST_INTEGER - 2)])
async def test_get_multi_refuses_a_value_out_of_range(context: NoUserCtx, value: int | str) -> None:
    """The client gets a 400, whether the value comes as the text of a query or as a number."""
    with pytest.raises(BadRequestError) as refused:
        await ParentCRUD().get_multi(context=context, id=value)

    assert refused.value.detail == f"Invalid filter value {value!r}: out of range"


async def test_get_multi_with_a_page_beyond_all_rows(context: NoUserCtx, session: KwikAsyncSession) -> None:
    """No table has as many rows as the largest number that PostgreSQL takes for a page."""
    crud = ParentCRUD()
    parent = await _flushed_parent(session)

    assert await crud.get_multi(skip=LARGEST_BIGINT + 1, context=context) == (1, [])
    assert await crud.get_multi(limit=LARGEST_BIGINT + 1, context=context) == (1, [parent])
    assert await crud.get_multi(skip=None, limit=None, context=context) == (1, [parent])


@pytest.mark.parametrize(
    ("column_type", "largest"),
    [
        (SmallInteger(), LARGEST_SMALLINT),
        (Integer(), LARGEST_INTEGER),
        (BigInteger(), LARGEST_BIGINT),
        (BigInteger().with_variant(Integer(), "sqlite"), LARGEST_BIGINT),
        (Integer().with_variant(BigInteger(), "postgresql"), LARGEST_BIGINT),
    ],
)
def test_the_range_of_a_type(column_type: TypeEngine[int], largest: int) -> None:
    """The type that the column has on PostgreSQL counts."""
    assert not is_out_of_range(largest, column_type)
    assert not is_out_of_range(-largest - 1, column_type)
    assert is_out_of_range(largest + 1, column_type)
    assert is_out_of_range(-largest - 2, column_type)


@pytest.mark.parametrize(("value", "column_type"), [(LARGEST_BIGINT + 1, Numeric()), (str(LARGEST_BIGINT), Integer())])
def test_only_integers_in_integer_columns_have_a_range(value: object, column_type: TypeEngine) -> None:
    """Whatever else is left to PostgreSQL."""
    assert not is_out_of_range(value, column_type)


async def test_a_sort_ends_with_the_key(context: NoUserCtx) -> None:
    """Rows with the same value have an order too, so that no page repeats or leaves out one of them."""
    ordered: list[str] = []

    class RecordedParentCRUD(ParentCRUD):
        async def _all(self, statement: Select[Parent], context: NoUserCtx) -> list[Parent]:
            ordered.append(str(statement).split("ORDER BY ", 1)[1].splitlines()[0].strip())
            return await super()._all(statement, context)

    for sort in ([("name", "desc")], [("id", "desc")], [("name", "asc"), ("id", "asc")], []):
        await RecordedParentCRUD().get_multi(sort=sort, context=context)

    name, key = f"{Parent.__tablename__}.name", f"{Parent.__tablename__}.id"
    assert ordered == [f"{name} DESC, {key} ASC", f"{key} DESC", f"{name} ASC, {key} ASC", f"{key} ASC"]


async def test_pages_of_equal_values_show_every_row_once(context: NoUserCtx) -> None:
    """All the parents have one name, and the pages together have each of them, wherever the table has them."""
    parents = [await _flushed_parent(context.session) for _ in range(PARENT_COUNT)]
    # A row that is written again moves behind the others.
    parents[0].notes = "moved"
    await context.session.flush()
    crud = ParentCRUD()

    pages = [
        await crud.get_multi(sort=[("name", "desc")], skip=skip, limit=1, context=context)
        for skip in range(PARENT_COUNT)
    ]

    assert [row.id for _, rows in pages for row in rows] == [parent.id for parent in parents]


@pytest.mark.parametrize("entity_id", [(1, 2), [1, 2], {"number": 2, "row": 1}], ids=["tuple", "list", "dict"])
async def test_options_take_every_form_of_a_composite_key(
    context: NoUserCtx, entity_id: tuple[int, int] | list[int] | dict[str, int]
) -> None:
    """A class with `select_options` reads the row by the same keys as one without."""

    class OptionsSeatCRUD(SeatCRUD):
        select_options = (raiseload("*"),)

    context.session.add(Seat(row=1, number=2))
    await context.session.flush()

    for crud in (SeatCRUD(), OptionsSeatCRUD()):
        seat = await crud.get(entity_id=entity_id, context=context)
        assert seat is not None
        assert (seat.row, seat.number) == (1, 2)


class Described:
    """A mixin of an application."""

    description = "described"


class NamedCRUD[Model: Base](AutoCRUD[NoUserCtx, Model, ParentCreate, ParentUpdate, int]):
    """A base class of an application, whose only parameter is not the first of `AutoCRUD`."""


class NamedParentCRUD(NamedCRUD[Parent]):
    """Its class for parents."""


class DescribedParentCRUD(Described, AutoCRUD[NoUserCtx, Parent, ParentCreate, ParentUpdate, int]):
    """A class with a mixin in front."""


class DescribedNamedCRUD(Described, NamedCRUD[Shelf]):
    """A class with a mixin in front of a base class."""


class InheritedCRUD(Described, NamedParentCRUD):
    """A class that names no parameters itself."""


@pytest.mark.parametrize(
    ("crud", "model"),
    [(NamedParentCRUD, Parent), (DescribedParentCRUD, Parent), (DescribedNamedCRUD, Shelf), (InheritedCRUD, Parent)],
)
def test_the_model_is_found_through_other_classes(crud: type[AutoCRUD], model: type[Base]) -> None:
    """Wherever `AutoCRUD` stands among the bases, and whoever gives it its parameters."""
    assert crud().model is model


def test_a_base_class_without_its_model_is_refused() -> None:
    """It has a variable where the model has to be, and the error says so."""
    with pytest.raises(ValueError, match=r"^Model type must be specified via generic type parameters"):
        NamedCRUD()
