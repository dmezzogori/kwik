"""
`refresh_held_objects` brings the objects a session holds up to date with the database.

The columns of a held object are read again; a relationship or deferred column that was loaded is unloaded; an object
whose row is gone leaves the session. Its statements carry the option `is_refresh` looks for, and there is one per class
that has objects in the session. The other session of each test stands for the application's.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

import pytest
from sqlalchemy import ForeignKey, String, delete, event, inspect, select, update
from sqlalchemy.exc import InvalidRequestError
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column, relationship, selectinload, undefer
from sqlalchemy.orm.exc import DetachedInstanceError

from kwik._next.testing import is_refresh
from kwik._next.testing.refresh import refresh_held_objects
from kwik.models import Permission, Role
from tests._next import support
from tests._next.crud.models_for_tests import Child, Parent

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator, Generator

    from sqlalchemy.engine import ExecutionContext

    from kwik.database import KwikAsyncSession
    from kwik.models import User

OLD = "old"
NEW = "new"
OTHER = "other"
NOTES = "some notes"
FIRST_ROOM = 1
SECOND_ROOM = 2
NUMBER = 7
OLD_PAGES = 100
NEW_PAGES = 200
SAVEPOINT_WORDS = ("SAVEPOINT", "RELEASE", "ROLLBACK")


class LocalBase(DeclarativeBase):
    """Declarative base of the models below; each test creates their tables in its own, rolled-back transaction."""


class Cabinet(LocalBase):
    """A row whose primary key has two columns."""

    __tablename__ = "kwik_test_next_refresh_cabinet"

    room: Mapped[int] = mapped_column(primary_key=True)
    number: Mapped[int] = mapped_column(primary_key=True)
    label: Mapped[str] = mapped_column(String(20))


class Writer(LocalBase):
    """A row whose works the mapping loads with every select of writers, and that cascades to them."""

    __tablename__ = "kwik_test_next_refresh_writer"

    id: Mapped[int] = mapped_column(primary_key=True)
    name: Mapped[str] = mapped_column(String(20))
    works: Mapped[list[Work]] = relationship(back_populates="writer", lazy="selectin", cascade="all, delete-orphan")


class Work(LocalBase):
    """The base of a joined-table inheritance."""

    __tablename__ = "kwik_test_next_refresh_work"

    id: Mapped[int] = mapped_column(primary_key=True)
    kind: Mapped[str] = mapped_column(String(20))
    title: Mapped[str] = mapped_column(String(20))
    writer_id: Mapped[int | None] = mapped_column(ForeignKey(Writer.id))
    writer: Mapped[Writer | None] = relationship(back_populates="works")

    __mapper_args__ = {"polymorphic_on": "kind", "polymorphic_identity": "work"}  # noqa: RUF012 - as SQLAlchemy reads it


class Novel(Work):
    """A work with a table of its own, whose key column has another name."""

    __tablename__ = "kwik_test_next_refresh_novel"

    novel_id: Mapped[int] = mapped_column(ForeignKey(Work.id), primary_key=True)
    pages: Mapped[int]

    # Loading works also loads the columns of their novels, with a statement of its own.
    __mapper_args__ = {"polymorphic_identity": "novel", "polymorphic_load": "selectin"}  # noqa: RUF012 - see above


@pytest.fixture
async def local_tables(session: KwikAsyncSession) -> None:
    """Create the tables of the local models in the test's transaction, which rolls them back."""
    await (await session.connection()).run_sync(LocalBase.metadata.create_all)


@pytest.fixture
async def app_session(session: KwikAsyncSession) -> AsyncGenerator[KwikAsyncSession, None]:
    """Return a second session on the test's connection, in the place of the application's."""
    async with type(session)(
        bind=session.bind, expire_on_commit=False, join_transaction_mode="create_savepoint"
    ) as other:
        yield other


@pytest.fixture
def statements(session: KwikAsyncSession) -> Generator[list[tuple[str, bool]], None, None]:
    """Record each statement on the test's connection, except SAVEPOINT control, and whether it is a refresh."""
    connection = session.get_bind()
    recorded: list[tuple[str, bool]] = []

    def record(*arguments: object) -> None:
        statement, context = str(arguments[2]), arguments[4]
        if not statement.startswith(SAVEPOINT_WORDS):
            recorded.append((statement, is_refresh(context)))

    event.listen(connection, "before_cursor_execute", record)
    try:
        yield recorded
    finally:
        event.remove(connection, "before_cursor_execute", record)


@pytest.fixture
async def role(session: KwikAsyncSession, admin_user: User) -> Role:
    """Return a role the test's session holds."""
    role = Role(name=OLD, is_active=True, creator_user_id=admin_user.id)
    session.add(role)
    await session.flush()
    return role


async def test_columns_are_read_again(session: KwikAsyncSession, app_session: KwikAsyncSession, role: Role) -> None:
    """A held object shows what another session wrote, primary key and unchanged columns included."""
    role_id = role.id
    await app_session.execute(update(Role).where(Role.id == role_id).values(name=NEW))
    await app_session.commit()
    assert role.name == OLD

    await refresh_held_objects(session)

    assert role.name == NEW
    assert role.id == role_id
    assert role.is_active is True
    assert role in session


async def test_loaded_relationships_and_deferred_columns_are_unloaded(session: KwikAsyncSession) -> None:
    """A collection and a deferred column the test had loaded must be loaded again before they are read."""
    session.add(Parent(name=OLD, notes=NOTES, children=[Child(name=OLD)]))
    await session.flush()
    options = (selectinload(Parent.children), undefer(Parent.notes))
    parent = (await session.scalars(select(Parent).options(*options))).one()
    assert len(parent.children) == 1
    assert parent.notes == NOTES

    await refresh_held_objects(session)

    assert {"children", "notes"} <= inspect(parent).unloaded
    with pytest.raises(InvalidRequestError, match="lazy='raise'"):
        _ = parent.children
    await session.refresh(parent, ["children", "notes"])
    assert [child.name for child in parent.children] == [OLD]
    assert parent.notes == NOTES


async def test_an_object_whose_row_is_gone_leaves_the_session(
    session: KwikAsyncSession, app_session: KwikAsyncSession, role: Role, admin_user: User
) -> None:
    """Its key stays readable, any other read raises, and the other objects stay in the session."""
    kept = Role(name=OTHER, is_active=True, creator_user_id=admin_user.id)
    session.add(kept)
    await session.flush()
    role_id = role.id
    await app_session.execute(delete(Role).where(Role.id == role_id))
    await app_session.commit()

    await refresh_held_objects(session)

    assert role not in session
    assert inspect(role).detached
    assert role.id == role_id
    assert await session.get(Role, role.id) is None
    with pytest.raises(DetachedInstanceError):
        _ = role.name
    assert kept in session
    assert kept.name == OTHER


@pytest.mark.usefixtures("local_tables")
async def test_composite_primary_keys(session: KwikAsyncSession, app_session: KwikAsyncSession) -> None:
    """Rows are matched by their whole key: one of two that share a column changes, the other goes."""
    changed = Cabinet(room=FIRST_ROOM, number=NUMBER, label=OLD)
    gone = Cabinet(room=SECOND_ROOM, number=NUMBER, label=OLD)
    session.add_all([changed, gone])
    await session.flush()
    await app_session.execute(update(Cabinet).where(Cabinet.room == FIRST_ROOM).values(label=NEW))
    await app_session.execute(delete(Cabinet).where(Cabinet.room == SECOND_ROOM))
    await app_session.commit()

    await refresh_held_objects(session)

    assert changed.label == NEW
    assert (gone.room, gone.number) == (SECOND_ROOM, NUMBER)
    with pytest.raises(DetachedInstanceError):
        _ = gone.label


@pytest.mark.usefixtures("local_tables")
async def test_joined_table_inheritance(
    session: KwikAsyncSession, app_session: KwikAsyncSession, statements: list[tuple[str, bool]]
) -> None:
    """Columns of both tables are read again, with one statement for the base class and one for the subclass."""
    work = Work(title=OLD)
    novel = Novel(title=OLD, pages=OLD_PAGES)
    gone = Novel(title=OLD, pages=OLD_PAGES)
    session.add_all([work, novel, gone])
    await session.flush()
    gone_id = gone.id
    works, novels = Work.__table__, Novel.__table__
    await app_session.execute(update(works).where(works.c.id != gone_id).values(title=NEW))
    await app_session.execute(update(novels).values(pages=NEW_PAGES))
    await app_session.execute(delete(novels).where(novels.c.novel_id == gone_id))
    await app_session.execute(delete(works).where(works.c.id == gone_id))
    await app_session.commit()
    statements.clear()

    await refresh_held_objects(session)

    assert [refresh for _, refresh in statements] == [True, True]
    assert work.title == NEW
    assert (novel.title, novel.pages) == (NEW, NEW_PAGES)
    assert (gone.id, gone.novel_id) == (gone_id, gone_id)
    with pytest.raises(DetachedInstanceError):
        _ = gone.pages


@pytest.mark.usefixtures("local_tables")
async def test_a_vanished_parent_does_not_take_its_children_along(
    session: KwikAsyncSession, app_session: KwikAsyncSession
) -> None:
    """A child whose row still exists stays in the session, although the parent's relationship cascades to it."""
    gone, kept = Writer(name=OLD), Writer(name=OTHER)
    work = Work(title=OLD, writer=gone)
    session.add_all([gone, kept, work])
    await session.flush()
    gone_id, kept_id = gone.id, kept.id
    assert gone.works == [work]
    await app_session.execute(update(Work).values(writer_id=kept_id))
    await app_session.execute(delete(Writer).where(Writer.id == gone_id))
    await app_session.commit()

    await refresh_held_objects(session)

    assert gone not in session
    assert work in session
    assert work.writer_id == kept_id


async def test_a_class_without_objects_in_the_session_gets_no_statement(
    session: KwikAsyncSession, role: Role, admin_user: User, statements: list[tuple[str, bool]]
) -> None:
    """Two roles give one statement; a permission the session has seen but no longer holds gives none."""
    other = Role(name=OTHER, is_active=True, creator_user_id=admin_user.id)
    session.add(other)
    await session.flush()
    permission = (await session.scalars(select(Permission).limit(1))).one()
    session.expunge(permission)
    statements.clear()

    await refresh_held_objects(session)

    assert {role, other} == set(session)
    ((statement, refresh),) = statements
    assert refresh
    assert f"FROM {Role.__tablename__}" in statement


async def test_an_empty_session_sends_no_statement(
    session: KwikAsyncSession, statements: list[tuple[str, bool]]
) -> None:
    """Without held objects nothing is sent."""
    session.expunge_all()

    await refresh_held_objects(session)

    assert statements == []


async def test_a_change_that_is_not_flushed_is_kept(session: KwikAsyncSession, role: Role) -> None:
    """The refresh flushes first, also where the session does not on its own, so it reads the change back."""
    with session.no_autoflush:
        role.name = NEW
        await refresh_held_objects(session)

    assert role.name == NEW
    assert await session.scalar(select(Role.name).where(Role.id == role.id)) == NEW


@pytest.mark.usefixtures("local_tables")
async def test_the_statements_of_mapped_eager_loads_count_as_refresh(
    session: KwikAsyncSession,
    app_session: KwikAsyncSession,
    statements: list[tuple[str, bool]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A relationship the mapping itself loads is loaded again, by a statement that is marked too."""
    # The suite makes every relationship a query does not name raise, those the mapping loads included; not here.
    monkeypatch.setattr(support, "_TEST_DATABASE_PORTS", set())
    writer = Writer(name=OLD, works=[Novel(title=OLD, pages=OLD_PAGES)])
    session.add(writer)
    await session.flush()
    await app_session.execute(update(Novel.__table__).values(pages=NEW_PAGES))
    await app_session.commit()
    statements.clear()

    await refresh_held_objects(session)

    assert [work.pages for work in writer.works] == [NEW_PAGES]
    assert len(statements) > len((Writer, Novel))
    assert [statement for statement, refresh in statements if not refresh] == []


def test_is_refresh_reads_the_option_of_the_execution_context() -> None:
    """Without a context, or without the option, a statement is not a refresh."""

    class Context:
        execution_options: dict[str, object] = {}  # noqa: RUF012 - a stand-in for SQLAlchemy's context

    class RefreshContext(Context):
        execution_options = {"kwik_refresh": True}  # noqa: RUF012 - a stand-in for SQLAlchemy's context

    without: ExecutionContext = Context()  # type: ignore[assignment]
    marked: ExecutionContext = RefreshContext()  # type: ignore[assignment]
    assert not is_refresh(None)
    assert not is_refresh(without)
    assert is_refresh(marked)
