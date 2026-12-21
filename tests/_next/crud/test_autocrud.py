"""
Tests for the 2.0 `AutoCRUD`: coroutine operations with explicit reload semantics.

Without `select_options`, `get` answers from the identity map. With them, `get` reloads the object with the options,
even when the session already holds it. `create` and `update` flush, then reload what they return with the options,
so database-generated and undeferred columns are loaded.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, ClassVar

import pytest
from pydantic import BaseModel
from sqlalchemy import inspect, select
from sqlalchemy.orm import selectinload, undefer

from kwik._next.crud import AutoCRUD, Context, NoUserCtx
from kwik.exceptions import DuplicatedEntityError, EntityNotFoundError
from tests._next.crud.models_for_tests import DEFAULT_NOTES, Child, Parent

if TYPE_CHECKING:
    from collections.abc import Callable

    from sqlalchemy.sql.base import ExecutableOption

    from kwik.database import KwikAsyncSession

PARENT_NAME = "parent"
NEW_NAME = "renamed"
PARENT_COUNT = 3
NO_STATEMENTS = 0
ONE_STATEMENT = 1
# `get_multi` counts the matching rows, then reads the page.
PAGE_STATEMENTS = 2
EMPTY_LIMIT = 0


class ParentCreate(BaseModel):
    """Data to create a parent."""

    name: str


class ParentUpdate(BaseModel):
    """Data to update a parent."""

    name: str | None = None


class ParentCRUD(AutoCRUD[NoUserCtx, Parent, ParentCreate, ParentUpdate, int]):
    """CRUD for parents, without loader options."""


class LoadedParentCRUD(AutoCRUD[NoUserCtx, Parent, ParentCreate, ParentUpdate, int]):
    """CRUD for parents that loads their notes and children."""

    select_options: ClassVar[tuple[ExecutableOption, ...]] = (undefer(Parent.notes), selectinload(Parent.children))


@pytest.fixture
def context(session: KwikAsyncSession) -> NoUserCtx:
    """Return a context over the test's session, without a user."""
    return Context(session=session, user=None)


async def _flushed_parent(session: KwikAsyncSession, name: str = PARENT_NAME) -> Parent:
    """Add a parent and flush it; its server-generated columns are left unloaded."""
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
    """`get` with `select_options` reloads an object the session holds, loading what the options name."""
    parent = await _flushed_parent(context.session)
    context.session.add(Child(name="child", parent_id=parent.id))
    await context.session.flush()
    context.session.expunge_all()
    held = (await context.session.scalars(select(Parent).where(Parent.id == parent.id))).one()
    assert {"notes", "children"} <= inspect(held).unloaded

    loaded = await LoadedParentCRUD().get(entity_id=parent.id, context=context)

    assert loaded is held
    assert not {"notes", "children", "creation_time"} & inspect(loaded).unloaded
    assert loaded.notes == DEFAULT_NOTES
    assert [child.name for child in loaded.children] == ["child"]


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


async def test_get_multi_runs_two_statements(context: NoUserCtx, count_statements: Callable[[], int]) -> None:
    """`get_multi` counts the rows and reads the page, in primary key order: two statements."""
    parents = [await _flushed_parent(context.session, f"{PARENT_NAME}-{index}") for index in range(PARENT_COUNT)]
    before = count_statements()

    total, page = await ParentCRUD().get_multi(context=context)

    assert count_statements() - before == PAGE_STATEMENTS
    assert total == PARENT_COUNT
    assert page == parents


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


async def test_get_multi_rejects_unknown_fields_with_the_1x_messages(context: NoUserCtx) -> None:
    """An unknown filter or sort field, or a filter value of the wrong type, raises the `ValueError` 1.x raises."""
    crud = ParentCRUD()

    with pytest.raises(ValueError, match=r"^Invalid filter field 'unknown' for model Parent$"):
        await crud.get_multi(context=context, unknown="value")
    with pytest.raises(ValueError, match=r"^Invalid sort field 'unknown' for model Parent$"):
        await crud.get_multi(sort=[("unknown", "asc")], context=context)
    with pytest.raises(ValueError, match=r"^Invalid filter value 'x': expected int$"):
        await crud.get_multi(context=context, id="x")


async def test_count_statements_leaves_out_refresh_and_savepoint_statements(
    session: KwikAsyncSession, count_statements: Callable[[], int]
) -> None:
    """The counter counts plain statements, not those run with `kwik_refresh` nor SAVEPOINT control."""
    before = count_statements()
    async with session.begin_nested():
        await session.execute(select(Parent.id).execution_options(kwik_refresh=True))
    assert count_statements() - before == NO_STATEMENTS

    await session.execute(select(Parent.id))
    assert count_statements() - before == ONE_STATEMENT
